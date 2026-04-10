# app/api/v1/hazop.py — Step 2

from fastapi import APIRouter, Depends, HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel
from typing import Optional
from datetime import datetime
from bson import ObjectId
import logging

from app.deps import get_db, get_mongo_user_id, get_raw_token
from app.adapters.hazop_adapter import HazopAdapter
from app.services.snapshot import pull_and_snapshot, store_hazards_from_hazop
from app.services.lifecycle import (
    register_dependency, check_dependency_status,
    update_seed_hashes, _compute_items_hash, get_sync_status,
)

logger = logging.getLogger(__name__)

router = APIRouter()


class LinkHazopRequest(BaseModel):
    action:  str
    run_id:  Optional[str] = None
    name:    Optional[str] = None


class SwitchRunRequest(BaseModel):
    run_id: str


class RenameHazopLinkRequest(BaseModel):
    name: str


# ==============================================================================
# SYNC STATUS
# ==============================================================================

@router.get("/{doc_id}/sync-status")
async def get_sync_status_endpoint(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    return await get_sync_status(db, doc_id, doc.get("item_def", {}))


# ==============================================================================
# LIST AVAILABLE RUNS (from HAZOP backend)
# ==============================================================================

@router.get("/{doc_id}/hazop/runs")
async def list_hazop_runs(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    adapter = HazopAdapter(token=token)
    runs    = await adapter.list_runs(doc["project_id"])
    return {"runs": runs}


# ==============================================================================
# LINK OR CREATE
# ==============================================================================

@router.post("/{doc_id}/hazop/link")
async def link_hazop(
    doc_id:  str,
    body:    LinkHazopRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc["gates"]["2"]["status"] == "approved":
        raise HTTPException(status_code=409, detail="HAZOP step is locked after Gate 2 approval")

    # --------------------------------------------------------------------------
    # LINK existing run
    # --------------------------------------------------------------------------
    if body.action == "link":
        if not body.run_id:
            raise HTTPException(status_code=400, detail="run_id is required when action is 'link'")

        adapter = HazopAdapter(token=token)
        run     = await adapter.get_run(body.run_id)

        if not adapter.is_completed(run):
            raise HTTPException(
                status_code=409,
                detail=f"Cannot link a study with status '{run.get('status')}'. Only completed studies can be linked."
            )

        already = await db.analysis_links.find_one({"doc_id": doc_id, "type": "hazop", "run_id": body.run_id})
        if already:
            raise HTTPException(status_code=409, detail="This study is already linked.")

        await db.analysis_links.update_many(
            {"doc_id": doc_id, "type": "hazop"},
            {"$set": {"is_active": False, "updated_at": datetime.utcnow()}}
        )

        link_doc = {
            "doc_id":     doc_id,
            "type":       "hazop",
            "run_id":     body.run_id,
            "snap_hash":  None,
            "snap_at":    None,
            "status":     "pending",
            "is_active":  True,
            "created_at": datetime.utcnow(),
            "updated_at": datetime.utcnow(),
        }
        result  = await db.analysis_links.insert_one(link_doc)
        link_id = str(result.inserted_id)

        snap = await pull_and_snapshot(db, link_id, adapter)
        await store_hazards_from_hazop(db, doc_id, link_id, snap["payload"])

        return {"link_id": link_id, "action": "linked", "snap_hash": snap["snap_hash"]}

    # --------------------------------------------------------------------------
    # CREATE new run
    # --------------------------------------------------------------------------
    elif body.action == "create_new":
        item_name  = (doc.get("item_def") or {}).get("name") or "Untitled"
        count      = await db.analysis_links.count_documents({"doc_id": doc_id, "type": "hazop"})
        study_name = f"HAZOP - {item_name} {count + 1}"

        adapter   = HazopAdapter(token=token)
        new_run   = await adapter.create_run(doc["project_id"], study_name)
        run_id    = new_run["id"]
        functions = (doc.get("item_def") or {}).get("functions", [])
        hazards   = (doc.get("item_def") or {}).get("hazards", [])

        if functions:
            try:
                await adapter.seed_functions(doc["project_id"], run_id, functions, user_id)
            except Exception as e:
                logger.warning(f"[REQUIREMENTS] Function seeding failed for run {run_id}: {e}")

        if hazards:
            try:
                await adapter.seed_hazards(doc["project_id"], run_id, hazards, user_id)
            except Exception as e:
                logger.warning(f"[REQUIREMENTS] Hazard seeding failed for run {run_id}: {e}")

        await db.analysis_links.update_many(
            {"doc_id": doc_id, "type": "hazop"},
            {"$set": {"is_active": False, "updated_at": datetime.utcnow()}}
        )

        link_doc = {
            "doc_id":     doc_id,
            "type":       "hazop",
            "run_id":     run_id,
            "snap_hash":  None,
            "snap_at":    None,
            "status":     "in_progress",
            "is_active":  True,
            "created_at": datetime.utcnow(),
            "updated_at": datetime.utcnow(),
        }
        result  = await db.analysis_links.insert_one(link_doc)
        link_id = str(result.inserted_id)

        existing_dep = await db.lifecycle_deps.find_one({"doc_id": doc_id, "type": "hazop"})
        if existing_dep:
            await db.lifecycle_deps.update_one(
                {"_id": existing_dep["_id"]},
                {"$set": {
                    "run_id":     run_id,
                    "link_id":    link_id,
                    "status":     "pending",
                    "updated_at": datetime.utcnow(),
                }}
            )
        else:
            await register_dependency(
                db=db, doc_id=doc_id, link_id=link_id,
                run_id=run_id, dep_type="hazop", created_by=user_id,
            )

        # Store initial seed hashes after confirmed creation
        await update_seed_hashes(
            db, doc_id, "hazop",
            seeded_functions_hash=_compute_items_hash(functions, ["ref_id", "name", "description"]),
            seeded_hazards_hash=_compute_items_hash(hazards, ["ref_id", "description"]),
        )

        return {"link_id": link_id, "run_id": run_id, "action": "created_new", "status": "in_progress"}

    raise HTTPException(status_code=400, detail="action must be 'link' or 'create_new'")


# ==============================================================================
# RESYNC — clear, reseed, verify, then update hash
# ==============================================================================

@router.post("/{doc_id}/hazop/resync")
async def resync_hazop(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    hazop_dep = await db.lifecycle_deps.find_one({"doc_id": doc_id, "type": "hazop"})
    if not hazop_dep:
        raise HTTPException(status_code=404, detail="No HAZOP dependency found")

    run_id     = hazop_dep["run_id"]
    item_def   = doc.get("item_def", {})
    functions  = item_def.get("functions", [])
    hazards    = item_def.get("hazards",   [])
    project_id = doc["project_id"]

    adapter = HazopAdapter(token=token)

    # ── Step 1: Invalidate hashes immediately so banner stays visible if
    #            anything below fails ──────────────────────────────────────────
    await update_seed_hashes(
        db, doc_id, "hazop",
        seeded_functions_hash=None,
        seeded_hazards_hash=None,
    )

    # ── Step 2: Clear existing seeded data ────────────────────────────────────
    try:
        cleared = await adapter.clear_seeded_functions(run_id)
        logger.info(f"[REQUIREMENTS] Cleared {cleared.get('deleted', '?')} seeded functions for {run_id}")
    except Exception as e:
        logger.error(f"[REQUIREMENTS] Clear seeded functions FAILED for {run_id}: {e}")
        raise HTTPException(status_code=502, detail=f"Failed to clear existing functions: {e}")

    try:
        cleared = await adapter.clear_seeded_hazards(run_id)
        logger.info(f"[REQUIREMENTS] Cleared {cleared.get('deleted', '?')} seeded hazards for {run_id}")
    except Exception as e:
        logger.error(f"[REQUIREMENTS] Clear seeded hazards FAILED for {run_id}: {e}")
        raise HTTPException(status_code=502, detail=f"Failed to clear existing hazards: {e}")

    # ── Step 3: Re-seed and verify counts ────────────────────────────────────
    if functions:
        try:
            result = await adapter.seed_functions(project_id, run_id, functions, user_id)
            seeded_count = result.get("count", result.get("seeded", 0))
            logger.info(f"[REQUIREMENTS] Seeded {seeded_count}/{len(functions)} functions for {run_id}")
        except Exception as e:
            logger.error(f"[REQUIREMENTS] Seed functions FAILED for {run_id}: {e}")
            raise HTTPException(status_code=502, detail=f"Failed to seed functions: {e}")

    if hazards:
        try:
            result = await adapter.seed_hazards(project_id, run_id, hazards, user_id)
            seeded_count = result.get("count", result.get("seeded", 0))
            logger.info(f"[REQUIREMENTS] Seeded {seeded_count}/{len(hazards)} hazards for {run_id}")
        except Exception as e:
            logger.error(f"[REQUIREMENTS] Seed hazards FAILED for {run_id}: {e}")
            raise HTTPException(status_code=502, detail=f"Failed to seed hazards: {e}")

    # ── Step 4: Only update hashes after confirmed success ────────────────────
    await update_seed_hashes(
        db, doc_id, "hazop",
        seeded_functions_hash=_compute_items_hash(functions, ["ref_id", "name", "description"]),
        seeded_hazards_hash=_compute_items_hash(hazards, ["ref_id", "description"]),
    )

    logger.info(f"[REQUIREMENTS] HAZOP resync complete for doc {doc_id}, run {run_id}")
    return {"success": True, "run_id": run_id}


# ==============================================================================
# GET ALL LINKED RUNS WITH RUN DETAILS
# ==============================================================================

@router.get("/{doc_id}/hazop/linked-runs")
async def get_all_linked_runs(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    links = await db.analysis_links.find(
        {"doc_id": doc_id, "type": "hazop"}
    ).sort("created_at", -1).to_list(None)

    if not links:
        return {"links": []}

    has_active = any(l.get("is_active") for l in links)
    if not has_active:
        await db.analysis_links.update_one(
            {"_id": links[0]["_id"]},
            {"$set": {"is_active": True, "updated_at": datetime.utcnow()}}
        )
        links[0]["is_active"] = True

    adapter = HazopAdapter(token=token)
    result  = []

    for link in links:
        run_name   = None
        run_status = None
        try:
            run        = await adapter.get_run(link["run_id"])
            run_name   = run.get("name")
            run_status = run.get("status")
        except Exception as e:
            logger.warning(f"[REQUIREMENTS] Failed to fetch run {link['run_id']}: {e}")

        result.append({
            "link_id":    str(link["_id"]),
            "run_id":     link["run_id"],
            "is_active":  link.get("is_active", False),
            "snap_hash":  link.get("snap_hash"),
            "snap_at":    str(link["snap_at"]) if link.get("snap_at") else None,
            "link_status": link.get("status"),
            "run_name":   run_name,
            "run_status": run_status,
            "created_at": str(link.get("created_at", "")),
            "updated_at": str(link.get("updated_at", "")),
        })

    return {"links": result}


# ==============================================================================
# SET ACTIVE LINK
# ==============================================================================

@router.patch("/{doc_id}/hazop/link/{link_id}/set-active")
async def set_active_hazop_link(
    doc_id:  str,
    link_id: str,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    link = await db.analysis_links.find_one({"_id": ObjectId(link_id), "doc_id": doc_id, "type": "hazop"})
    if not link:
        raise HTTPException(status_code=404, detail="Link not found")

    await db.analysis_links.update_many(
        {"doc_id": doc_id, "type": "hazop"},
        {"$set": {"is_active": False, "updated_at": datetime.utcnow()}}
    )
    await db.analysis_links.update_one(
        {"_id": ObjectId(link_id)},
        {"$set": {"is_active": True, "updated_at": datetime.utcnow()}}
    )

    snap_hash = None
    adapter   = HazopAdapter(token=token)
    try:
        run = await adapter.get_run(link["run_id"])
        if adapter.is_completed(run):
            snap      = await pull_and_snapshot(db, link_id, adapter)
            await store_hazards_from_hazop(db, doc_id, link_id, snap["payload"])
            snap_hash = snap["snap_hash"]
    except Exception as e:
        logger.warning(f"[REQUIREMENTS] Re-snapshot failed on set-active for link {link_id}: {e}")

    return {"link_id": link_id, "active": True, "snap_hash": snap_hash}


# ==============================================================================
# REFRESH SNAPSHOT FOR SPECIFIC LINK
# ==============================================================================

@router.post("/{doc_id}/hazop/link/{link_id}/refresh")
async def refresh_hazop_snapshot(
    doc_id:  str,
    link_id: str,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    link = await db.analysis_links.find_one({"_id": ObjectId(link_id), "doc_id": doc_id, "type": "hazop"})
    if not link:
        raise HTTPException(status_code=404, detail="Link not found")

    adapter = HazopAdapter(token=token)
    snap    = await pull_and_snapshot(db, link_id, adapter)
    await store_hazards_from_hazop(db, doc_id, link_id, snap["payload"])

    return {"link_id": link_id, "snap_hash": snap["snap_hash"]}


# ==============================================================================
# RENAME SPECIFIC LINK'S STUDY
# ==============================================================================

@router.patch("/{doc_id}/hazop/link/{link_id}/rename")
async def rename_hazop_link(
    doc_id:  str,
    link_id: str,
    body:    RenameHazopLinkRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    link = await db.analysis_links.find_one({"_id": ObjectId(link_id), "doc_id": doc_id, "type": "hazop"})
    if not link:
        raise HTTPException(status_code=404, detail="Link not found")

    adapter = HazopAdapter(token=token)
    result  = await adapter.rename_run(link["run_id"], body.name)
    return {"success": True, "name": result.get("name")}


# ==============================================================================
# DELETE SPECIFIC LINK
# ==============================================================================

@router.delete("/{doc_id}/hazop/link/{link_id}")
async def delete_hazop_link(
    doc_id:  str,
    link_id: str,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    link = await db.analysis_links.find_one({"_id": ObjectId(link_id), "doc_id": doc_id, "type": "hazop"})
    if not link:
        raise HTTPException(status_code=404, detail="Link not found")

    adapter = HazopAdapter(token=token)
    try:
        await adapter.delete_run(link["run_id"])
    except Exception as e:
        logger.warning(f"[REQUIREMENTS] Failed to delete HAZOP run {link['run_id']}: {e}")

    was_active = link.get("is_active", False)
    await db.analysis_links.delete_one({"_id": ObjectId(link_id)})
    await db.lifecycle_deps.delete_many({"doc_id": doc_id, "link_id": link_id})

    if was_active:
        remaining = await db.analysis_links.find_one(
            {"doc_id": doc_id, "type": "hazop"},
            sort=[("created_at", -1)]
        )
        if remaining:
            await db.analysis_links.update_one(
                {"_id": remaining["_id"]},
                {"$set": {"is_active": True, "updated_at": datetime.utcnow()}}
            )

    return {"success": True}


# ==============================================================================
# SWITCH RUN (for existing active link)
# ==============================================================================

@router.patch("/{doc_id}/hazop/link/{link_id}")
async def switch_hazop_run(
    doc_id:  str,
    link_id: str,
    body:    SwitchRunRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    adapter = HazopAdapter(token=token)
    run     = await adapter.get_run(body.run_id)

    if not adapter.is_completed(run):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot switch to a study with status '{run.get('status')}'."
        )

    await db.analysis_links.update_one(
        {"_id": ObjectId(link_id)},
        {"$set": {
            "run_id":     body.run_id,
            "snap_hash":  None,
            "status":     "pending",
            "updated_at": datetime.utcnow(),
        }}
    )

    snap = await pull_and_snapshot(db, link_id, adapter)
    await store_hazards_from_hazop(db, doc_id, link_id, snap["payload"])

    return {"link_id": link_id, "switched_to": body.run_id, "snap_hash": snap["snap_hash"]}


# ==============================================================================
# GET LINK STATUS (active link — for gate/blocked check)
# ==============================================================================

@router.get("/{doc_id}/hazop/link")
async def get_hazop_link(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    link = await db.analysis_links.find_one({"doc_id": doc_id, "type": "hazop", "is_active": True})

    if not link:
        link = await db.analysis_links.find_one(
            {"doc_id": doc_id, "type": "hazop"},
            sort=[("created_at", -1)]
        )
        if link:
            await db.analysis_links.update_one(
                {"_id": link["_id"]},
                {"$set": {"is_active": True, "updated_at": datetime.utcnow()}}
            )
            link["is_active"] = True

    if not link:
        return {"linked": False}

    link_id   = str(link["_id"])
    dep_check = await check_dependency_status(db, doc_id, link_id)

    link["_id"] = link_id
    return {
        "linked":  True,
        "link":    link,
        "blocked": dep_check["blocked"],
    }


# ==============================================================================
# GET SNAPSHOT CONTENTS FOR PREVIEW
# ==============================================================================

@router.get("/{doc_id}/hazop/link/{link_id}/snapshot")
async def get_hazop_snapshot(
    doc_id:  str,
    link_id: str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    link = await db.analysis_links.find_one(
        {"_id": ObjectId(link_id), "doc_id": doc_id, "type": "hazop"}
    )
    if not link:
        raise HTTPException(status_code=404, detail="Link not found")

    snap = await db.hazop_snapshots.find_one({"link_id": link_id})
    if not snap:
        raise HTTPException(status_code=404, detail="No snapshot found — refresh to pull latest data")

    return {
        "link_id":    link_id,
        "study_id":   snap.get("study_id"),
        "study_name": snap.get("study_name"),
        "status":     snap.get("status"),
        "version":    snap.get("version", 1),
        "snap_hash":  link.get("snap_hash"),
        "snapped_at": snap.get("snapped_at"),
        "functions":  snap.get("functions",  []),
        "guidewords": snap.get("guidewords", []),
        "hazards":    snap.get("hazards",    []),
        "mappings":   snap.get("mappings",   []),
    }


# ==============================================================================
# GET LINKED RUN (active only — backward compat)
# ==============================================================================

@router.get("/{doc_id}/hazop/linked-run")
async def get_linked_run(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    link = await db.analysis_links.find_one({"doc_id": doc_id, "type": "hazop", "is_active": True})
    if not link:
        link = await db.analysis_links.find_one(
            {"doc_id": doc_id, "type": "hazop"},
            sort=[("created_at", -1)]
        )
    if not link or not link.get("run_id"):
        raise HTTPException(status_code=404, detail="No linked run")

    adapter = HazopAdapter(token=token)
    run     = await adapter.get_run(link["run_id"])
    return run