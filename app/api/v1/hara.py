# app/api/v1/hara.py — Step 3 HARA Linking

from fastapi import APIRouter, Depends, HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel
from typing import Optional
from datetime import datetime
from bson import ObjectId
import logging

from app import db
from app.deps import get_db, get_mongo_user_id, get_raw_token
from app.adapters.hara_adapter import HaraAdapter
from app.services.snapshot import pull_and_snapshot, store_hara_snapshot, store_safety_goals_from_hara
from app.services.lifecycle import (
    register_dependency, check_dependency_status,
    update_seed_hashes, _compute_items_hash, get_sync_status,
)

logger = logging.getLogger(__name__)
router = APIRouter()


class LinkHaraRequest(BaseModel):
    action: str
    run_id: Optional[str] = None
    name:   Optional[str] = None


class SwitchRunRequest(BaseModel):
    run_id: str


class RenameHaraLinkRequest(BaseModel):
    name: str


# ==============================================================================
# LIST AVAILABLE RUNS
# ==============================================================================

@router.get("/{doc_id}/hara/runs")
async def list_hara_runs(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    adapter = HaraAdapter(token=token)
    runs    = await adapter.list_runs(doc["project_id"])
    return {"runs": runs}


# ==============================================================================
# LINK OR CREATE
# ==============================================================================

@router.post("/{doc_id}/hara/link")
async def link_hara(
    doc_id:  str,
    body:    LinkHaraRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc["gates"]["3"]["status"] == "approved":
        raise HTTPException(status_code=409, detail="HARA step is locked after Gate 3 approval")

    # --------------------------------------------------------------------------
    # LINK existing run
    # --------------------------------------------------------------------------
    if body.action == "link":
        if not body.run_id:
            raise HTTPException(status_code=400, detail="run_id required when action is 'link'")

        adapter = HaraAdapter(token=token)
        run     = await adapter.get_run(body.run_id)

        if not adapter.is_completed(run):
            raise HTTPException(
                status_code=409,
                detail=f"Cannot link a study with status '{run.get('status')}'. Only completed studies can be linked."
            )

        already = await db.analysis_links.find_one(
            {"doc_id": doc_id, "type": "hara", "run_id": body.run_id}
        )
        if already:
            raise HTTPException(status_code=409, detail="This study is already linked.")

        await db.analysis_links.update_many(
            {"doc_id": doc_id, "type": "hara"},
            {"$set": {"is_active": False, "updated_at": datetime.utcnow()}}
        )

        link_doc = {
            "doc_id":     doc_id,
            "type":       "hara",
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
        await store_hara_snapshot(db, doc_id, link_id, snap["payload"])
        await store_safety_goals_from_hara(db, doc_id, link_id, snap["payload"])
        return {"link_id": link_id, "action": "linked", "snap_hash": snap["snap_hash"]}

    # --------------------------------------------------------------------------
    # CREATE new run
    # --------------------------------------------------------------------------
    elif body.action == "create_new":
        item_name  = (doc.get("item_def") or {}).get("name") or "Untitled"
        count      = await db.analysis_links.count_documents({"doc_id": doc_id, "type": "hara"})
        study_name = f"HARA - {item_name} {count + 1}"

        # ── Require active HAZOP link ─────────────────────────────────────
        hazop_link = await db.analysis_links.find_one(
            {"doc_id": doc_id, "type": "hazop", "is_active": True}
        )
        if not hazop_link:
            raise HTTPException(
                status_code=409,
                detail="No active HAZOP study found. Complete and link a HAZOP study before creating a HARA study."
            )

        adapter   = HaraAdapter(token=token)
        new_run   = await adapter.create_run(doc["project_id"], study_name)
        run_id    = new_run["id"]
        scenarios = (doc.get("item_def") or {}).get("scenarios", [])

        # ── Seed operating scenarios ──────────────────────────────────────
        if scenarios:
            try:
                await adapter.seed_scenarios(doc["project_id"], run_id, scenarios, user_id)
            except Exception as e:
                logger.warning(f"[REQUIREMENTS] Scenario seeding failed for HARA run {run_id}: {e}")

        # ── Seed hazards from active HAZOP study ──────────────────────────
        try:
            await adapter.seed_hazards_from_hazop(
                project_id=doc["project_id"],
                hara_id=run_id,
                hazop_study_id=hazop_link["run_id"],
                uploaded_by=user_id,
            )
        except Exception as e:
            logger.warning(f"[REQUIREMENTS] Hazard seeding from HAZOP failed for HARA run {run_id}: {e}")

        await db.analysis_links.update_many(
            {"doc_id": doc_id, "type": "hara"},
            {"$set": {"is_active": False, "updated_at": datetime.utcnow()}}
        )

        link_doc = {
            "doc_id":     doc_id,
            "type":       "hara",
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

        existing_dep = await db.lifecycle_deps.find_one({"doc_id": doc_id, "type": "hara"})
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
                run_id=run_id, dep_type="hara", created_by=user_id,
            )

        # Store initial seed hashes after confirmed creation
        await update_seed_hashes(
            db, doc_id, "hara",
            seeded_scenarios_hash=_compute_items_hash(  # ← fixed typo (was seeded_scenario_hash)
                scenarios,
                ["operating_scenario_id", "type", "scenario", "exposure", "exposure_rationale"]
            ),
        )

        return {"link_id": link_id, "run_id": run_id, "action": "created_new", "status": "in_progress"}

    raise HTTPException(status_code=400, detail="action must be 'link' or 'create_new'")


# ==============================================================================
# RESYNC — clear, reseed, verify, then update hash
# ==============================================================================

@router.post("/{doc_id}/hara/resync")
async def resync_hara(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    hara_dep = await db.lifecycle_deps.find_one({"doc_id": doc_id, "type": "hara"})
    if not hara_dep:
        raise HTTPException(status_code=404, detail="No HARA dependency found")

    run_id     = hara_dep["run_id"]
    item_def   = doc.get("item_def", {})
    scenarios  = item_def.get("scenarios", [])
    project_id = doc["project_id"]

    adapter = HaraAdapter(token=token)

    # ── Step 1: Invalidate hash immediately ───────────────────────────────────
    await update_seed_hashes(
        db, doc_id, "hara",
        seeded_scenarios_hash=None,
    )

    # ── Step 2: Clear existing seeded scenarios ───────────────────────────────
    try:
        cleared = await adapter.clear_seeded_scenarios(run_id)
        logger.info(f"[REQUIREMENTS] Cleared {cleared.get('deleted', '?')} seeded scenarios for {run_id}")
    except Exception as e:
        logger.error(f"[REQUIREMENTS] Clear seeded scenarios FAILED for {run_id}: {e}")
        raise HTTPException(status_code=502, detail=f"Failed to clear existing scenarios: {e}")

    # ── Step 3: Re-seed and verify ────────────────────────────────────────────
    if scenarios:
        try:
            result = await adapter.seed_scenarios(project_id, run_id, scenarios, user_id)
            seeded_count = result.get("count", result.get("seeded", 0))
            logger.info(f"[REQUIREMENTS] Seeded {seeded_count}/{len(scenarios)} scenarios for {run_id}")
        except Exception as e:
            logger.error(f"[REQUIREMENTS] Seed scenarios FAILED for {run_id}: {e}")
            raise HTTPException(status_code=502, detail=f"Failed to seed scenarios: {e}")

    # ── Step 4: Only update hash after confirmed success ──────────────────────
    await update_seed_hashes(
        db, doc_id, "hara",
        seeded_scenarios_hash=_compute_items_hash(
            scenarios,
            ["operating_scenario_id", "type", "scenario", "exposure", "exposure_rationale"]
        ),
    )

    logger.info(f"[REQUIREMENTS] HARA resync complete for doc {doc_id}, run {run_id}")
    return {"success": True, "run_id": run_id}


# ==============================================================================
# GET ALL LINKED RUNS
# ==============================================================================

@router.get("/{doc_id}/hara/linked-runs")
async def get_all_linked_hara_runs(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    links = await db.analysis_links.find(
        {"doc_id": doc_id, "type": "hara"}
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

    adapter = HaraAdapter(token=token)
    result  = []

    for link in links:
        run_name   = None
        run_status = None
        try:
            run        = await adapter.get_run(link["run_id"])
            run_name   = run.get("name")
            run_status = run.get("status")
        except Exception as e:
            logger.warning(f"[REQUIREMENTS] Failed to fetch HARA run {link['run_id']}: {e}")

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

@router.patch("/{doc_id}/hara/link/{link_id}/set-active")
async def set_active_hara_link(
    doc_id:  str,
    link_id: str,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    link = await db.analysis_links.find_one(
        {"_id": ObjectId(link_id), "doc_id": doc_id, "type": "hara"}
    )
    if not link:
        raise HTTPException(status_code=404, detail="Link not found")

    await db.analysis_links.update_many(
        {"doc_id": doc_id, "type": "hara"},
        {"$set": {"is_active": False, "updated_at": datetime.utcnow()}}
    )
    await db.analysis_links.update_one(
        {"_id": ObjectId(link_id)},
        {"$set": {"is_active": True, "updated_at": datetime.utcnow()}}
    )

    snap_hash = None
    adapter   = HaraAdapter(token=token)
    try:
        run = await adapter.get_run(link["run_id"])
        if adapter.is_completed(run):
            snap      = await pull_and_snapshot(db, link_id, adapter)
            await store_hara_snapshot(db, doc_id, link_id, snap["payload"])
            await store_safety_goals_from_hara(db, doc_id, link_id, snap["payload"])
            snap_hash = snap["snap_hash"]
    except Exception as e:
        logger.warning(f"[REQUIREMENTS] Re-snapshot failed on set-active for HARA link {link_id}: {e}")

    return {"link_id": link_id, "active": True, "snap_hash": snap_hash}


# ==============================================================================
# REFRESH SNAPSHOT
# ==============================================================================

@router.post("/{doc_id}/hara/link/{link_id}/refresh")
async def refresh_hara_snapshot(
    doc_id:  str,
    link_id: str,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    link = await db.analysis_links.find_one(
        {"_id": ObjectId(link_id), "doc_id": doc_id, "type": "hara"}
    )
    if not link:
        raise HTTPException(status_code=404, detail="Link not found")

    adapter = HaraAdapter(token=token)
    snap    = await pull_and_snapshot(db, link_id, adapter)
    await store_hara_snapshot(db, doc_id, link_id, snap["payload"])
    await store_safety_goals_from_hara(db, doc_id, link_id, snap["payload"])
    return {"link_id": link_id, "snap_hash": snap["snap_hash"]}


# ==============================================================================
# RENAME
# ==============================================================================

@router.patch("/{doc_id}/hara/link/{link_id}/rename")
async def rename_hara_link(
    doc_id:  str,
    link_id: str,
    body:    RenameHaraLinkRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    link = await db.analysis_links.find_one(
        {"_id": ObjectId(link_id), "doc_id": doc_id, "type": "hara"}
    )
    if not link:
        raise HTTPException(status_code=404, detail="Link not found")

    adapter = HaraAdapter(token=token)
    result  = await adapter.rename_run(link["run_id"], body.name)
    return {"success": True, "name": result.get("name")}


# ==============================================================================
# DELETE
# ==============================================================================

@router.delete("/{doc_id}/hara/link/{link_id}")
async def delete_hara_link(
    doc_id:  str,
    link_id: str,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    link = await db.analysis_links.find_one(
        {"_id": ObjectId(link_id), "doc_id": doc_id, "type": "hara"}
    )
    if not link:
        raise HTTPException(status_code=404, detail="Link not found")

    adapter = HaraAdapter(token=token)
    try:
        await adapter.delete_run(link["run_id"])
    except Exception as e:
        logger.warning(f"[REQUIREMENTS] Failed to delete HARA run {link['run_id']}: {e}")

    was_active = link.get("is_active", False)
    await db.analysis_links.delete_one({"_id": ObjectId(link_id)})
    await db.lifecycle_deps.delete_many({"doc_id": doc_id, "link_id": link_id})

    if was_active:
        remaining = await db.analysis_links.find_one(
            {"doc_id": doc_id, "type": "hara"},
            sort=[("created_at", -1)]
        )
        if remaining:
            await db.analysis_links.update_one(
                {"_id": remaining["_id"]},
                {"$set": {"is_active": True, "updated_at": datetime.utcnow()}}
            )

    return {"success": True}


# ==============================================================================
# GET LINK STATUS
# ==============================================================================

@router.get("/{doc_id}/hara/link")
async def get_hara_link(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    link = await db.analysis_links.find_one(
        {"doc_id": doc_id, "type": "hara", "is_active": True}
    )

    if not link:
        link = await db.analysis_links.find_one(
            {"doc_id": doc_id, "type": "hara"},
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
    return {"linked": True, "link": link, "blocked": dep_check["blocked"]}


# ==============================================================================
# GET SNAPSHOT CONTENTS FOR PREVIEW
# ==============================================================================

@router.get("/{doc_id}/hara/link/{link_id}/snapshot")
async def get_hara_snapshot(
    doc_id:  str,
    link_id: str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    link = await db.analysis_links.find_one(
        {"_id": ObjectId(link_id), "doc_id": doc_id, "type": "hara"}
    )
    if not link:
        raise HTTPException(status_code=404, detail="Link not found")

    snap = await db.hara_snapshots.find_one({"link_id": link_id})
    if not snap:
        raise HTTPException(
            status_code=404,
            detail="No snapshot found — refresh to pull latest data"
        )

    return {
        "link_id":          link_id,
        "study_id":         snap.get("study_id"),
        "study_name":       snap.get("study_name"),
        "status":           snap.get("status"),
        "version":          snap.get("version", 1),
        "snap_hash":        link.get("snap_hash"),
        "snapped_at":       snap.get("snapped_at"),
        "hazards":          snap.get("hazards",          []),
        "scenarios":        snap.get("scenarios",        []),
        "mappings":         snap.get("mappings",         []),
        "risk_assessments": snap.get("risk_assessments", []),
    }