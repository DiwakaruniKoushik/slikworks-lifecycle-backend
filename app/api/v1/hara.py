# app/api/v1/hara.py — Step 3
# Mirror of hazop.py — same pattern, HARA adapter, safety goals output

from fastapi import APIRouter, Depends, HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel
from typing import Optional
from datetime import datetime
from bson import ObjectId
import logging

from app.deps import get_db, get_mongo_user_id, get_raw_token
from app.adapters.hara_adapter import HaraAdapter
from app.services.snapshot import pull_and_snapshot, store_safety_goals_from_hara
from app.services.lifecycle import register_dependency, check_dependency_status

logger = logging.getLogger(__name__)
router = APIRouter()


class LinkHaraRequest(BaseModel):
    action: str
    run_id: Optional[str] = None


class SwitchRunRequest(BaseModel):
    run_id: str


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

    if body.action == "link":
        if not body.run_id:
            raise HTTPException(status_code=400, detail="run_id is required when action is 'link'")

        adapter = HaraAdapter(token=token)
        run     = await adapter.get_run(body.run_id)

        if not adapter.is_completed(run):
            raise HTTPException(status_code=409, detail=f"Cannot link a study with status '{run.get('status')}'. Only completed studies can be linked.")

        existing = await db.analysis_links.find_one({"doc_id": doc_id, "type": "hara"})

        if existing:
            await db.analysis_links.update_one(
                {"_id": existing["_id"]},
                {"$set": {"run_id": body.run_id, "status": "pending", "snap_hash": None, "updated_at": datetime.utcnow()}}
            )
            link_id = str(existing["_id"])
        else:
            result  = await db.analysis_links.insert_one({
                "doc_id": doc_id, "type": "hara", "run_id": body.run_id,
                "snap_hash": None, "snap_at": None, "status": "pending",
                "created_at": datetime.utcnow(), "updated_at": datetime.utcnow(),
            })
            link_id = str(result.inserted_id)

        snap = await pull_and_snapshot(db, link_id, adapter)
        await store_safety_goals_from_hara(db, doc_id, link_id, snap["payload"])

        return {"link_id": link_id, "action": "linked", "snap_hash": snap["snap_hash"]}

    elif body.action == "create_new":
        result  = await db.analysis_links.insert_one({
            "doc_id": doc_id, "type": "hara", "run_id": "",
            "snap_hash": None, "snap_at": None, "status": "in_progress",
            "created_at": datetime.utcnow(), "updated_at": datetime.utcnow(),
        })
        link_id = str(result.inserted_id)
        await register_dependency(db=db, doc_id=doc_id, link_id=link_id, run_id="", dep_type="hara", created_by=user_id)
        return {"link_id": link_id, "action": "created_new", "status": "in_progress"}

    raise HTTPException(status_code=400, detail="action must be 'link' or 'create_new'")


@router.patch("/{doc_id}/hara/link/{link_id}")
async def switch_hara_run(
    doc_id:  str,
    link_id: str,
    body:    SwitchRunRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    token:   str                  = Depends(get_raw_token),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    adapter = HaraAdapter(token=token)
    run     = await adapter.get_run(body.run_id)
    if not adapter.is_completed(run):
        raise HTTPException(status_code=409, detail=f"Cannot switch to a study with status '{run.get('status')}'.")

    await db.analysis_links.update_one(
        {"_id": ObjectId(link_id)},
        {"$set": {"run_id": body.run_id, "snap_hash": None, "status": "pending", "updated_at": datetime.utcnow()}}
    )
    snap = await pull_and_snapshot(db, link_id, adapter)
    await store_safety_goals_from_hara(db, doc_id, link_id, snap["payload"])
    return {"link_id": link_id, "switched_to": body.run_id, "snap_hash": snap["snap_hash"]}


@router.get("/{doc_id}/hara/link")
async def get_hara_link(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    link = await db.analysis_links.find_one({"doc_id": doc_id, "type": "hara"})
    if not link:
        return {"linked": False}
    link_id   = str(link["_id"])
    dep_check = await check_dependency_status(db, doc_id, link_id)
    link["_id"] = link_id
    return {"linked": True, "link": link, "blocked": dep_check["blocked"]}


@router.get("/{doc_id}/hara/safety-goals")
async def get_safety_goals(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """List all snapshotted safety goals for this document."""
    goals = await db.safety_goals.find({"doc_id": doc_id}).to_list(length=200)
    for g in goals:
        g["_id"] = str(g["_id"])
    return {"goals": goals}