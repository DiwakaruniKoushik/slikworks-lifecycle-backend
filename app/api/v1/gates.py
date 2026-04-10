# app/api/v1/gates.py

from fastapi import APIRouter, Depends, HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel
from typing import Optional
from datetime import datetime
from bson import ObjectId
        
from app.deps import get_db, get_mongo_user_id
from app.services.approval import approve_gate

router = APIRouter()


class ApproveGateRequest(BaseModel):
    approved_by: str
    note:        Optional[str] = ""


@router.post("/{doc_id}/gates/{gate_num}/approve")
async def approve_gate_endpoint(
    doc_id:   str,
    gate_num: int,
    body:     ApproveGateRequest,
    user_id:  str                  = Depends(get_mongo_user_id),
    db:       AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Approve a gate and unlock the next step.

    Gate 1 — locks item definition
    Gate 2 — locks HAZOP results
    Gate 3 — locks HARA / safety goals
    Gate 4 — locks mechanism selection, triggers FSR generation availability
    Gate 5 — locks all FSRs, marks Stage 1 complete, unlocks Stage 2
    """
    if gate_num not in (1, 2, 3, 4, 5):
        raise HTTPException(status_code=400, detail="gate_num must be 1–5")

    try:
        result = await approve_gate(
            db=db,
            doc_id=doc_id,
            gate_num=gate_num,
            approved_by=body.approved_by,
            note=body.note or "",
        )
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    # Gate 5 = Stage 1 complete
    if gate_num == 5:
        await db.requirement_docs.update_one(
            {"_id": ObjectId(doc_id)},
            {"$set": {"status": "complete"}}
        )
        result["stage_1_complete"] = True

    return result

@router.delete("/{doc_id}/gates/{gate_num}/approve")
async def unapprove_gate_endpoint(
    doc_id:   str,
    gate_num: int,
    user_id:  str                  = Depends(get_mongo_user_id),
    db:       AsyncIOMotorDatabase = Depends(get_db),
):
    if gate_num not in (1, 2, 3, 4, 5):
        raise HTTPException(status_code=400, detail="gate_num must be 1–5")

    from app.services.approval import unapprove_gate
    try:
        result = await unapprove_gate(db=db, doc_id=doc_id, gate_num=gate_num)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    return result