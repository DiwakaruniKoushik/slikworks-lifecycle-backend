# app/api/v1/mechanisms.py

from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel
from typing import Optional
from datetime import datetime
from bson import ObjectId
import logging

from app.deps import get_db, get_mongo_user_id
from app.services.ai_generation import generate_mechanisms

logger = logging.getLogger(__name__)
router = APIRouter()


class GenerateMechanismsRequest(BaseModel):
    goal_id: str


class AddMechanismRequest(BaseModel):
    goal_id:     str
    name:        str
    description: Optional[str] = ""


class UpdateMechanismRequest(BaseModel):
    name:        Optional[str] = None
    description: Optional[str] = None


class SelectMechanismRequest(BaseModel):
    selected: bool


class UpdateGoalFttiRequest(BaseModel):
    ftti: Optional[str] = None


# ==============================================================================
# LIST
# ==============================================================================

@router.get("/{doc_id}/mechanisms")
async def list_mechanisms(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """List all mechanisms grouped by safety goal — active HARA link only."""
    active_link = await db.analysis_links.find_one(
        {"doc_id": doc_id, "type": "hara", "is_active": True}
    )
    if not active_link:
        return {"goals": []}

    link_id = str(active_link["_id"])
    goals   = await db.safety_goals.find({"doc_id": doc_id, "link_id": link_id}).to_list(length=200)
    result  = []

    for goal in goals:
        goal_id  = str(goal["_id"])
        mechs    = await db.mechanisms.find({"goal_id": goal_id}).to_list(length=50)
        for m in mechs:
            m["_id"] = str(m["_id"])

        goal["_id"]        = goal_id
        goal["mechanisms"] = mechs
        result.append(goal)

    return {"goals": result}


# ==============================================================================
# UPDATE FTTI PER GOAL
# ==============================================================================

@router.patch("/{doc_id}/goals/{goal_id}/ftti")
async def update_goal_ftti(
    doc_id:  str,
    goal_id: str,
    body:    UpdateGoalFttiRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """Set or clear the FTTI for a safety goal."""
    result = await db.safety_goals.update_one(
        {"_id": ObjectId(goal_id)},
        {"$set": {"ftti": body.ftti, "updated_at": datetime.utcnow()}}
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Safety goal not found")
    return {"success": True, "ftti": body.ftti}


# ==============================================================================
# GENERATE (async — returns immediately, generation runs in background)
# ==============================================================================

@router.post("/{doc_id}/mechanisms/generate")
async def generate_for_goal(
    doc_id:           str,
    body:             GenerateMechanismsRequest,
    background_tasks: BackgroundTasks,
    user_id:          str                  = Depends(get_mongo_user_id),
    db:               AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Trigger AI mechanism generation for one safety goal.
    Runs in background — returns a job_id to poll.
    """
    goal = await db.safety_goals.find_one({"_id": ObjectId(body.goal_id)})
    if not goal:
        raise HTTPException(status_code=404, detail="Safety goal not found")

    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    job = {
        "doc_id":     doc_id,
        "goal_id":    body.goal_id,
        "status":     "pending",
        "result":     [],
        "error":      None,
        "created_at": datetime.utcnow(),
        "updated_at": datetime.utcnow(),
    }
    result = await db.generation_jobs.insert_one(job)
    job_id = str(result.inserted_id)

    background_tasks.add_task(
        _run_generation,
        db=db,
        job_id=job_id,
        doc_id=doc_id,
        goal=goal,
        item_name=doc["item_def"].get("name", ""),
    )

    return {"job_id": job_id, "status": "pending"}


async def _run_generation(db, job_id: str, doc_id: str, goal: dict, item_name: str):
    """Background task — calls LLM and stores mechanisms."""
    try:
        mechanisms = await generate_mechanisms(
            safety_goal=goal.get("safety_goal", ""),
            asil=goal.get("asil", ""),
            safe_state=goal.get("safe_state", ""),
            hazardous_event=goal.get("hazardous_event", ""),
            item_name=item_name,
            ftti=goal.get("ftti") or "Not specified",
        )

        now      = datetime.utcnow()
        goal_id  = str(goal["_id"])
        inserted = []

        for mech in mechanisms:
            doc = {
                "doc_id":      doc_id,
                "goal_id":     goal_id,
                "name":        mech["name"],
                "description": mech.get("description", ""),
                "source":      "ai",
                "selected":    False,
                "created_at":  now,
                "updated_at":  now,
            }
            r = await db.mechanisms.insert_one(doc)
            doc["_id"] = str(r.inserted_id)
            inserted.append(doc)

        await db.generation_jobs.update_one(
            {"_id": ObjectId(job_id)},
            {"$set": {"status": "complete", "result": inserted, "updated_at": datetime.utcnow()}}
        )
        logger.info(f"[MECHANISMS] Generated {len(inserted)} mechanisms for goal {goal_id}")

    except Exception as e:
        logger.error(f"[MECHANISMS] Generation failed for job {job_id}: {e}")
        await db.generation_jobs.update_one(
            {"_id": ObjectId(job_id)},
            {"$set": {"status": "failed", "error": str(e), "updated_at": datetime.utcnow()}}
        )


@router.get("/{doc_id}/mechanisms/generate/{job_id}")
async def poll_generation(
    doc_id:  str,
    job_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """Poll mechanism generation job status."""
    job = await db.generation_jobs.find_one({"_id": ObjectId(job_id)})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    job["_id"] = str(job["_id"])
    return job


# ==============================================================================
# ADD / EDIT / DELETE / SELECT
# ==============================================================================

@router.post("/{doc_id}/mechanisms")
async def add_mechanism(
    doc_id:  str,
    body:    AddMechanismRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """Add a user-authored mechanism."""
    doc = {
        "doc_id":      doc_id,
        "goal_id":     body.goal_id,
        "name":        body.name,
        "description": body.description,
        "source":      "user",
        "selected":    False,
        "created_at":  datetime.utcnow(),
        "updated_at":  datetime.utcnow(),
    }
    result = await db.mechanisms.insert_one(doc)
    return {"mechanism_id": str(result.inserted_id), "source": "user"}


@router.put("/{doc_id}/mechanisms/{mech_id}")
async def update_mechanism(
    doc_id:  str,
    mech_id: str,
    body:    UpdateMechanismRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Edit mechanism name or description.
    Flips source to "user" if it was "ai" — preserved in audit trail.
    """
    update = {"source": "user", "updated_at": datetime.utcnow()}
    if body.name        is not None: update["name"]        = body.name
    if body.description is not None: update["description"] = body.description

    result = await db.mechanisms.update_one({"_id": ObjectId(mech_id)}, {"$set": update})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Mechanism not found")
    return {"success": True, "source": "user"}


@router.delete("/{doc_id}/mechanisms/{mech_id}")
async def delete_mechanism(
    doc_id:  str,
    mech_id: str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    await db.mechanisms.delete_one({"_id": ObjectId(mech_id)})
    return {"success": True}


@router.patch("/{doc_id}/mechanisms/{mech_id}/select")
async def select_mechanism(
    doc_id:  str,
    mech_id: str,
    body:    SelectMechanismRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """Toggle mechanism selection. Separate from edit — no audit log noise."""
    result = await db.mechanisms.update_one(
        {"_id": ObjectId(mech_id)},
        {"$set": {"selected": body.selected, "updated_at": datetime.utcnow()}}
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Mechanism not found")
    return {"success": True, "selected": body.selected}


@router.post("/{doc_id}/mechanisms/generate-all")
async def generate_for_all_goals(
    doc_id:           str,
    background_tasks: BackgroundTasks,
    user_id:          str                  = Depends(get_mongo_user_id),
    db:               AsyncIOMotorDatabase = Depends(get_db),
):
    """Trigger AI mechanism generation for all safety goals at once."""
    active_link = await db.analysis_links.find_one(
        {"doc_id": doc_id, "type": "hara", "is_active": True}
    )
    if not active_link:
        raise HTTPException(status_code=404, detail="No active HARA link found")

    link_id = str(active_link["_id"])
    goals   = await db.safety_goals.find({"doc_id": doc_id, "link_id": link_id}).to_list(length=200)

    if not goals:
        raise HTTPException(status_code=404, detail="No safety goals found")

    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    job = {
        "doc_id":     doc_id,
        "type":       "mechanisms_all",
        "status":     "pending",
        "result":     [],
        "error":      None,
        "created_at": datetime.utcnow(),
        "updated_at": datetime.utcnow(),
    }
    result = await db.generation_jobs.insert_one(job)
    job_id = str(result.inserted_id)

    background_tasks.add_task(
        _run_generation_all,
        db=db,
        job_id=job_id,
        doc_id=doc_id,
        goals=goals,
        item_name=doc["item_def"].get("name", ""),
    )

    return {"job_id": job_id, "status": "pending"}


async def _run_generation_all(db, job_id: str, doc_id: str, goals: list, item_name: str):
    """Generate mechanisms for all goals in parallel."""
    try:
        async def _generate_for_goal(goal: dict) -> list:
            goal_id = str(goal["_id"])
            existing = await db.mechanisms.count_documents({"goal_id": goal_id})
            if existing > 0:
                return []
            try:
                mechanisms = await generate_mechanisms(
                    safety_goal=goal.get("safety_goal", ""),
                    asil=goal.get("asil", ""),
                    safe_state=goal.get("safe_state", ""),
                    hazardous_event=goal.get("hazardous_event", ""),
                    item_name=item_name,
                    ftti=goal.get("ftti") or "Not specified",
                )
                now      = datetime.utcnow()
                inserted = []
                for mech in mechanisms:
                    doc = {
                        "doc_id":      doc_id,
                        "goal_id":     goal_id,
                        "name":        mech["name"],
                        "description": mech.get("description", ""),
                        "source":      "ai",
                        "selected":    False,
                        "created_at":  now,
                        "updated_at":  now,
                    }
                    r = await db.mechanisms.insert_one(doc)
                    doc["_id"] = str(r.inserted_id)
                    inserted.append(doc)
                return inserted
            except Exception as e:
                logger.warning(f"[MECHANISMS] Failed for goal {goal_id}: {e}")
                return []

        import asyncio
        results   = await asyncio.gather(*[_generate_for_goal(g) for g in goals])
        all_mechs = [m for group in results for m in group]

        await db.generation_jobs.update_one(
            {"_id": ObjectId(job_id)},
            {"$set": {
                "status":     "complete",
                "result":     all_mechs,
                "updated_at": datetime.utcnow(),
            }}
        )
        logger.info(f"[MECHANISMS] Generated {len(all_mechs)} mechanisms across {len(goals)} goals")

    except Exception as e:
        logger.error(f"[MECHANISMS] Bulk generation failed for job {job_id}: {e}")
        await db.generation_jobs.update_one(
            {"_id": ObjectId(job_id)},
            {"$set": {"status": "failed", "error": str(e), "updated_at": datetime.utcnow()}}
        )