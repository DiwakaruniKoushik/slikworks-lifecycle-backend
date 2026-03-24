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
from app.services.lifecycle import register_dependency, check_dependency_status

logger = logging.getLogger(__name__)

router = APIRouter()


class LinkHazopRequest(BaseModel):
    action:  str            # "link" | "create_new"
    run_id:  Optional[str] = None   # required when action = "link"


class SwitchRunRequest(BaseModel):
    run_id: str


# ==============================================================================
# LIST AVAILABLE RUNS
# ==============================================================================

@router.get("/{doc_id}/hazop/runs")
async def list_hazop_runs(
    doc_id:   str,
    user_id:  str                  = Depends(get_mongo_user_id),
    token:    str                  = Depends(get_raw_token),
    db:       AsyncIOMotorDatabase = Depends(get_db),
):
    """
    List all HAZOP runs available in the project.
    Used to populate the run selector in the Step 2 UI.
    In-progress runs are included but flagged — they cannot be linked.
    """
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
    """
    Link an existing HAZOP run or register a new one created from Stage 1.

    action = "link":       links a completed run, pulls snapshot immediately
    action = "create_new": registers lifecycle dependency, blocks until complete
    """
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc["gates"]["2"]["status"] == "approved":
        raise HTTPException(status_code=409, detail="HAZOP step is locked after Gate 2 approval")

    if body.action == "link":
        if not body.run_id:
            raise HTTPException(status_code=400, detail="run_id is required when action is 'link'")

        # Verify run exists and is complete — in-progress runs cannot be linked
        adapter = HazopAdapter(token=token)
        run     = await adapter.get_run(body.run_id)

        if not adapter.is_completed(run):
            raise HTTPException(
                status_code=409,
                detail=f"Cannot link a study with status '{run.get('status')}'. Only completed studies can be linked."
            )

        # Upsert the analysis link
        existing = await db.analysis_links.find_one({"doc_id": doc_id, "type": "hazop"})

        if existing:
            await db.analysis_links.update_one(
                {"_id": existing["_id"]},
                {"$set": {
                    "run_id":     body.run_id,
                    "status":     "pending",
                    "snap_hash":  None,
                    "updated_at": datetime.utcnow(),
                }}
            )
            link_id = str(existing["_id"])
        else:
            link_doc = {
                "doc_id":     doc_id,
                "type":       "hazop",
                "run_id":     body.run_id,
                "snap_hash":  None,
                "snap_at":    None,
                "status":     "pending",
                "created_at": datetime.utcnow(),
                "updated_at": datetime.utcnow(),
            }
            result  = await db.analysis_links.insert_one(link_doc)
            link_id = str(result.inserted_id)

        # Pull snapshot immediately for a completed run
        snap = await pull_and_snapshot(db, link_id, adapter)
        await store_hazards_from_hazop(db, doc_id, link_id, snap["payload"])

        return {"link_id": link_id, "action": "linked", "snap_hash": snap["snap_hash"]}

    elif body.action == "create_new":
        # Register a pending link — no run_id yet
        # The user will be redirected to the HAZOP module to complete the study
        link_doc = {
            "doc_id":     doc_id,
            "type":       "hazop",
            "run_id":     "",         # will be filled when lifecycle resolves
            "snap_hash":  None,
            "snap_at":    None,
            "status":     "in_progress",
            "created_at": datetime.utcnow(),
            "updated_at": datetime.utcnow(),
        }
        result  = await db.analysis_links.insert_one(link_doc)
        link_id = str(result.inserted_id)

        await register_dependency(
            db=db,
            doc_id=doc_id,
            link_id=link_id,
            run_id="",
            dep_type="hazop",
            created_by=user_id,
        )

        return {"link_id": link_id, "action": "created_new", "status": "in_progress"}

    raise HTTPException(status_code=400, detail="action must be 'link' or 'create_new'")


# ==============================================================================
# SWITCH RUN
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
    """
    Switch to a different HAZOP run.
    In-progress runs are rejected. Switching re-snapshots immediately.
    Does NOT auto-swap — user must explicitly call this endpoint.
    """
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
# GET LINK STATUS
# ==============================================================================

@router.get("/{doc_id}/hazop/link")
async def get_hazop_link(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """Get current HAZOP link status and snapshot summary for the Step 2 UI."""
    link = await db.analysis_links.find_one({"doc_id": doc_id, "type": "hazop"})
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