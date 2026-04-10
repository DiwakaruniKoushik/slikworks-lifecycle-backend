# app/services/approval.py

import logging 
from datetime import datetime
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

logger = logging.getLogger(__name__)

async def approve_gate(
    db: AsyncIOMotorDatabase,
    doc_id: str,
    gate_num: int,
    approved_by: str,
    note: str = ""
) -> dict:
    """
    Approve a gate. Locks the corresponding step's data from further edits.
    Bumps current_step to gate_num + 1 so the next step unlocks.
    """
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc: 
        raise ValueError(f"Document {doc_id} not found")
    
    gate_key = str(gate_num)
    if doc["gates"][gate_key]["status"] == "approved":
        raise ValueError(f" Gate {gate_num} is already approved")
    
    await db.requirement_docs.update_one(
        {"_id": ObjectId(doc_id)},
        {"$set" : {
            f"gates.{gate_key}.status":      "approved",
            f"gates.{gate_key}.approved_by": approved_by,
            f"gates.{gate_key}.approved_at": datetime.utcnow(),
            f"gates.{gate_key}.note":        note,
            "current_step":                  gate_num + 1,
            "updated_at":                    datetime.utcnow(),                
            }}
    )
    
    logger.info(f"[APPROVAL] Gate {gate_num} approved on doc {doc_id} by {approved_by}")
    return {"gate": gate_num, "status": "approved"}


async def approve_fsr(
    db: AsyncIOMotorDatabase,
    fsr_id: str,
    approved_by: str,
) -> dict:
    """Approve an individual FSR."""
    result = await db.fsrs.update_one(
        {"_id": ObjectId(fsr_id)},
        {"$set": {
            "status": "approved",
            "approved_by": approved_by,
            "approved_at": datetime.utcnow(),
            "updated_at": datetime.utcnow(),
        }}
    )
    if result.matched_count == 0:
        raise ValueError(f"FSR {fsr_id} not found")
    
    logging.info(f"[APPROVAL] FSR {fsr_id} approved by {approved_by}")
    return {"fsr_id": fsr_id, "status": "approved"}

async def approve_goal_group(
    db: AsyncIOMotorDatabase,
    doc_id: str,
    goal_id: str,
    approved_by: str,
) -> dict:
    """
    Approve alll FSRs under a safety goal group at once.
    Used for per-goal-group approval inn the FSR view.
    """
    result = await db.fsrs.update_many(
        {"doc_id": doc_id, "goal_id": goal_id},
        {"$set": {
            "status": "approved",
            "approved_by": approved_by,
            "approved_at": datetime.utcnow(),
            "updated_at": datetime.utcnow(),
        }}
    )
    
    logger.info(
        f"[APPROVAL] Goal group {goal_id} approved — {result.modified_count} FSRs updated"
    )
    return {"goal_id": goal_id, "fsrs_approved": result.modified_count}

async def unapprove_gate(
    db:       AsyncIOMotorDatabase,
    doc_id:   str,
    gate_num: int,
) -> dict:
    """Remove gate approval — resets status to pending and steps back current_step."""
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise ValueError(f"Document {doc_id} not found")

    gate_key = str(gate_num)
    if doc["gates"][gate_key]["status"] != "approved":
        raise ValueError(f"Gate {gate_num} is not approved")

    await db.requirement_docs.update_one(
        {"_id": ObjectId(doc_id)},
        {"$set": {
            f"gates.{gate_key}.status":      "pending",
            f"gates.{gate_key}.approved_by": None,
            f"gates.{gate_key}.approved_at": None,
            f"gates.{gate_key}.note":        "",
            "current_step":                  gate_num,
            "updated_at":                    datetime.utcnow(),
        }}
    )

    logger.info(f"[APPROVAL] Gate {gate_num} unapproved on doc {doc_id}")
    return {"gate": gate_num, "status": "pending"}