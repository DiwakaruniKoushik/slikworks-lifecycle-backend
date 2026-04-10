# app/api/v1/staleness.py

from fastapi import APIRouter, Depends, HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel
from typing import Optional

from app.deps import get_db, get_mongo_user_id, get_raw_token
from app.adapters.hazop_adapter import HazopAdapter
from app.adapters.hara_adapter import HaraAdapter
from app.services.snapshot import pull_and_snapshot, store_safety_goals_from_hara, store_hazards_from_hazop
#from app.services.staleness import get_staleness_report, acknowledge_staleness
from bson import ObjectId

router = APIRouter()


class AcknowledgeRequest(BaseModel):
    acknowledged_by: str
    note:            Optional[str] = ""


# ==============================================================================
# GET STALENESS REPORT
# ==============================================================================

@router.get("/{doc_id}/staleness")
async def staleness_report(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Get staleness status for all linked runs in this document.
    Returns which links are stale and how many FSRs are affected.
    """
    report = await get_staleness_report(db, doc_id)
    return {"doc_id": doc_id, "links": report}


# ==============================================================================
# ACKNOWLEDGE — leave FSRs as-is but record the decision
# ==============================================================================

@router.post("/{doc_id}/staleness/{link_id}/acknowledge")
async def acknowledge(
    doc_id:  str,
    link_id: str,
    body:    AcknowledgeRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """
    User acknowledges staleness and decides to keep FSRs unchanged.
    Recorded in audit trail as 'acknowledged' — ISO 26262 compliant.
    """
    result = await acknowledge_staleness(
        db=db,
        doc_id=doc_id,
        link_id=link_id,
        acknowledged_by=body.acknowledged_by,
        note=body.note or "",
    )
    return result


# ==============================================================================
# REFRESH — re-pull snapshot and re-generate affected FSRs
# ==============================================================================

@router.post("/{doc_id}/staleness/{link_id}/refresh")
async def refresh(
    doc_id:  str,
    link_id: str,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Pull updated snapshot from HAZOP or HARA and refresh affected FSRs.
    Stale FSRs are marked for regeneration — existing text is preserved
    until the user explicitly regenerates.
    """
    link = await db.analysis_links.find_one({"_id": ObjectId(link_id)})
    if not link:
        raise HTTPException(status_code=404, detail="Analysis link not found")

    link_type = link["type"]

    if link_type == "hazop":
        adapter = HazopAdapter(token=token)
        snap    = await pull_and_snapshot(db, link_id, adapter)
        await store_hazards_from_hazop(db, doc_id, link_id, snap["payload"])
    elif link_type == "hara":
        adapter = HaraAdapter(token=token)
        snap    = await pull_and_snapshot(db, link_id, adapter)
        await store_safety_goals_from_hara(db, doc_id, link_id, snap["payload"])
    else:
        raise HTTPException(status_code=400, detail=f"Unknown link type: {link_type}")

    return {
        "refreshed": True,
        "changed":   snap["changed"],
        "snap_hash": snap["snap_hash"],
    }