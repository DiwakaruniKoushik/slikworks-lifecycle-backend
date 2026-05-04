# app/api/v1/mechanisms.py

import base64
import re
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, UploadFile, File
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


# ==============================================================================
# MODELS
# ==============================================================================

class GenerateMechanismsRequest(BaseModel):
    goal_id: str
    force:   bool = False  # when True, deletes existing AI mechanisms before regenerating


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


class CreateManualGoalRequest(BaseModel):
    safety_goal:         str
    asil:                str
    safe_state:          Optional[str] = ""
    ftti:                Optional[str] = None
    safety_goal_id:      Optional[str] = None  # auto-generated if omitted
    generation_context:  Optional[str] = None  # engineer assumptions for AI mechanism generation


class UpdateManualGoalRequest(BaseModel):
    safety_goal:    Optional[str] = None
    asil:           Optional[str] = None
    safe_state:     Optional[str] = None
    safety_goal_id: Optional[str] = None
    # ftti is intentionally excluded here — use PATCH /goals/{goal_id}/ftti


class UpdateGoalContextRequest(BaseModel):
    generation_context: Optional[str] = None


# ==============================================================================
# HELPERS
# ==============================================================================

async def _load_arch_diagram(db: AsyncIOMotorDatabase, doc_id: str) -> tuple[str | None, str]:
    """Load arch diagram. Returns (b64_data, media_type) or (None, '')."""
    doc = await db.mechanism_arch_diagrams.find_one({"doc_id": doc_id})
    if not doc:
        return None, ""
    return doc.get("image_b64"), doc.get("media_type", "image/png")


async def _next_goal_id(db: AsyncIOMotorDatabase, doc_id: str) -> str:
    """
    Auto-generate the next SG-XXX id, strictly higher than any existing
    goal id for this doc (both HARA-linked and manual).
    Parses the trailing integer from any id format (SG-001, SG-12, MAN-003 …).
    """
    existing = await db.safety_goals.find(
        {"doc_id": doc_id}, {"safety_goal_id": 1}
    ).to_list(length=500)
    max_num = 0
    for g in existing:
        m = re.search(r"(\d+)$", g.get("safety_goal_id") or "")
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"SG-{max_num + 1:03d}"


def _goals_query_hara(doc_id: str, link_id: str) -> dict:
    return {"doc_id": doc_id, "link_id": link_id}


def _goals_query_manual(doc_id: str) -> dict:
    return {"doc_id": doc_id, "source": "manual"}


async def _load_all_goals(
    db: AsyncIOMotorDatabase, doc_id: str
) -> list[dict]:
    """
    Return HARA-linked goals (active link only) + manual goals, merged.
    Manual goals are never affected by HARA snapshot refreshes.
    """
    hara_goals: list[dict] = []
    active_link = await db.analysis_links.find_one(
        {"doc_id": doc_id, "type": "hara", "is_active": True}
    )
    if active_link:
        link_id    = str(active_link["_id"])
        hara_goals = await db.safety_goals.find(
            _goals_query_hara(doc_id, link_id)
        ).to_list(length=200)

    manual_goals = await db.safety_goals.find(
        _goals_query_manual(doc_id)
    ).to_list(length=200)

    return hara_goals + manual_goals


# ==============================================================================
# ARCHITECTURE DIAGRAM — UPLOAD / GET / DELETE
# Note: these routes must come before /{doc_id}/mechanisms/{mech_id} routes
# ==============================================================================

@router.post("/{doc_id}/mechanisms/architecture")
async def upload_arch_diagram(
    doc_id:  str,
    file:    UploadFile = File(...),
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    allowed    = {"image/png", "image/jpeg", "image/jpg", "image/webp"}
    media_type = file.content_type or "image/png"
    if media_type not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported type: {media_type}. Use PNG, JPEG, or WebP.",
        )

    raw = await file.read()
    b64 = base64.b64encode(raw).decode("utf-8")
    now = datetime.utcnow()

    await db.mechanism_arch_diagrams.update_one(
        {"doc_id": doc_id},
        {"$set": {
            "doc_id":      doc_id,
            "filename":    file.filename or "architecture",
            "media_type":  media_type,
            "image_b64":   b64,
            "uploaded_by": user_id,
            "uploaded_at": now,
            "updated_at":  now,
        }},
        upsert=True,
    )

    logger.info(f"[ARCH] Diagram uploaded for doc {doc_id} ({len(raw)} bytes)")
    return {
        "success":    True,
        "filename":   file.filename,
        "media_type": media_type,
        "size_bytes": len(raw),
    }


@router.get("/{doc_id}/mechanisms/architecture")
async def get_arch_diagram(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    doc = await db.mechanism_arch_diagrams.find_one({"doc_id": doc_id})
    if not doc:
        raise HTTPException(status_code=404, detail="No architecture diagram uploaded")
    return {
        "filename":    doc.get("filename", "architecture"),
        "media_type":  doc.get("media_type", "image/png"),
        "image_b64":   doc.get("image_b64", ""),
        "uploaded_at": doc.get("uploaded_at"),
    }


@router.delete("/{doc_id}/mechanisms/architecture")
async def delete_arch_diagram(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    result = await db.mechanism_arch_diagrams.delete_one({"doc_id": doc_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="No architecture diagram to delete")
    return {"success": True}


# ==============================================================================
# MANUAL SAFETY GOALS — CREATE / UPDATE / DELETE
# Registered before /{doc_id}/goals/{goal_id}/ftti to avoid route conflicts.
# ==============================================================================

@router.post("/{doc_id}/goals/manual")
async def create_manual_goal(
    doc_id:  str,
    body:    CreateManualGoalRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Create a manual safety goal for this document.
    If safety_goal_id is omitted or blank, one is auto-generated as SG-XXX
    using the highest numeric suffix across all existing goals for this doc.
    """
    sg_id = (body.safety_goal_id or "").strip() or await _next_goal_id(db, doc_id)
    now   = datetime.utcnow()
    doc   = {
        "doc_id":               doc_id,
        "source":               "manual",
        "link_id":              None,
        "safety_goal_id":       sg_id,
        "safety_goal":          body.safety_goal,
        "asil":                 body.asil,
        "safe_state":           body.safe_state or "",
        "ftti":                 body.ftti,
        "generation_context":   body.generation_context or None,
        "created_by":           user_id,
        "created_at":           now,
        "updated_at":           now,
    }
    result = await db.safety_goals.insert_one(doc)
    doc["_id"]        = str(result.inserted_id)
    doc["mechanisms"] = []
    logger.info(f"[GOALS] Manual goal {sg_id} created for doc {doc_id}")
    return doc


@router.patch("/{doc_id}/goals/{goal_id}/manual")
async def update_manual_goal(
    doc_id:  str,
    goal_id: str,
    body:    UpdateManualGoalRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Update editable fields of a manual safety goal.
    Rejects HARA-sourced goals — those are managed via snapshot.
    """
    goal = await db.safety_goals.find_one(
        {"_id": ObjectId(goal_id), "source": "manual"}
    )
    if not goal:
        raise HTTPException(status_code=404, detail="Manual safety goal not found")

    update: dict = {"updated_at": datetime.utcnow()}
    if body.safety_goal    is not None: update["safety_goal"]    = body.safety_goal
    if body.asil           is not None: update["asil"]           = body.asil
    if body.safe_state     is not None: update["safe_state"]     = body.safe_state
    if body.safety_goal_id is not None: update["safety_goal_id"] = body.safety_goal_id

    await db.safety_goals.update_one({"_id": ObjectId(goal_id)}, {"$set": update})
    return {"success": True}


@router.delete("/{doc_id}/goals/{goal_id}/manual")
async def delete_manual_goal(
    doc_id:  str,
    goal_id: str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Delete a manual safety goal and cascade-delete its mechanisms and FSRs.
    Rejects HARA-sourced goals.
    """
    goal = await db.safety_goals.find_one(
        {"_id": ObjectId(goal_id), "source": "manual"}
    )
    if not goal:
        raise HTTPException(status_code=404, detail="Manual safety goal not found")

    mech_result = await db.mechanisms.delete_many({"goal_id": goal_id})
    fsr_result  = await db.fsrs.delete_many({"goal_id": goal_id})
    await db.safety_goals.delete_one({"_id": ObjectId(goal_id)})

    logger.info(
        f"[GOALS] Manual goal {goal_id} deleted — "
        f"{mech_result.deleted_count} mechanisms, {fsr_result.deleted_count} FSRs removed"
    )
    return {"success": True}


# ==============================================================================
# UPDATE FTTI PER GOAL (works for both HARA and manual goals)
# ==============================================================================

@router.patch("/{doc_id}/goals/{goal_id}/ftti")
async def update_goal_ftti(
    doc_id:  str,
    goal_id: str,
    body:    UpdateGoalFttiRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    result = await db.safety_goals.update_one(
        {"_id": ObjectId(goal_id)},
        {"$set": {"ftti": body.ftti, "updated_at": datetime.utcnow()}}
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Safety goal not found")
    return {"success": True, "ftti": body.ftti}


# ==============================================================================
# UPDATE GENERATION CONTEXT PER GOAL (works for both HARA and manual goals)
# ==============================================================================

@router.patch("/{doc_id}/goals/{goal_id}/context")
async def update_goal_context(
    doc_id:  str,
    goal_id: str,
    body:    UpdateGoalContextRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Save engineer assumptions / constraints for AI mechanism generation.
    Stored on the safety goal doc; injected into the generation prompt.
    Works for both HARA-linked and manual goals.
    """
    result = await db.safety_goals.update_one(
        {"_id": ObjectId(goal_id)},
        {"$set": {
            "generation_context": body.generation_context or None,
            "updated_at":         datetime.utcnow(),
        }}
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Safety goal not found")
    return {"success": True, "generation_context": body.generation_context}


# ==============================================================================
# LIST — unions HARA goals + manual goals
# ==============================================================================

@router.get("/{doc_id}/mechanisms")
async def list_mechanisms(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """
    List all mechanisms grouped by safety goal.
    Returns HARA-linked goals (active link) + manual goals, merged.
    Works even when no HARA link exists.
    """
    all_goals = await _load_all_goals(db, doc_id)
    result    = []

    for goal in all_goals:
        goal_id  = str(goal["_id"])
        mechs    = await db.mechanisms.find({"goal_id": goal_id}).to_list(length=50)
        for m in mechs:
            m["_id"] = str(m["_id"])
        goal["_id"]        = goal_id
        goal["mechanisms"] = mechs
        result.append(goal)

    return {"goals": result}


# ==============================================================================
# GENERATE — single goal
# ==============================================================================

@router.post("/{doc_id}/mechanisms/generate")
async def generate_for_goal(
    doc_id:           str,
    body:             GenerateMechanismsRequest,
    background_tasks: BackgroundTasks,
    user_id:          str                  = Depends(get_mongo_user_id),
    db:               AsyncIOMotorDatabase = Depends(get_db),
):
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
        force=body.force,
    )

    return {"job_id": job_id, "status": "pending"}


async def _run_generation(db, job_id: str, doc_id: str, goal: dict, item_name: str, force: bool = False):
    try:
        arch_b64, arch_media_type = await _load_arch_diagram(db, doc_id)
        goal_id = str(goal["_id"])

        if force:
            deleted = await db.mechanisms.delete_many({"goal_id": goal_id, "source": "ai"})
            logger.info(f"[MECHANISMS] Force regen — deleted {deleted.deleted_count} AI mechanisms for goal {goal_id}")

        mechanisms = await generate_mechanisms(
            safety_goal=goal.get("safety_goal", ""),
            asil=goal.get("asil", ""),
            safe_state=goal.get("safe_state", ""),
            hazardous_event=goal.get("hazardous_event", ""),
            item_name=item_name,
            ftti=goal.get("ftti") or "Not specified",
            arch_diagram_b64=arch_b64,
            arch_diagram_media_type=arch_media_type or "image/png",
            generation_context=goal.get("generation_context") or None,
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

        await db.generation_jobs.update_one(
            {"_id": ObjectId(job_id)},
            {"$set": {"status": "complete", "result": inserted, "updated_at": datetime.utcnow()}}
        )
        logger.info(
            f"[MECHANISMS] Generated {len(inserted)} for goal {goal_id}"
            + (" (arch)" if arch_b64 else "")
        )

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
    job = await db.generation_jobs.find_one({"_id": ObjectId(job_id)})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    job["_id"] = str(job["_id"])
    return job


# ==============================================================================
# ADD / EDIT / DELETE / SELECT MECHANISMS
# ==============================================================================

@router.post("/{doc_id}/mechanisms")
async def add_mechanism(
    doc_id:  str,
    body:    AddMechanismRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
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
    result = await db.mechanisms.update_one(
        {"_id": ObjectId(mech_id)},
        {"$set": {"selected": body.selected, "updated_at": datetime.utcnow()}}
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Mechanism not found")
    return {"success": True, "selected": body.selected}


# ==============================================================================
# GENERATE ALL — parallel across all goals (HARA + manual)
# ==============================================================================

@router.post("/{doc_id}/mechanisms/generate-all")
async def generate_for_all_goals(
    doc_id:           str,
    background_tasks: BackgroundTasks,
    user_id:          str                  = Depends(get_mongo_user_id),
    db:               AsyncIOMotorDatabase = Depends(get_db),
):
    """
    Generate mechanisms for all goals — both HARA-linked and manual.
    Does not require an active HARA link; works on manual-only docs.
    Skips goals that already have mechanisms (same as before).
    """
    goals = await _load_all_goals(db, doc_id)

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
    """Generate for all goals in parallel. Diagram loaded once, shared across all calls."""
    try:
        arch_b64, arch_media_type = await _load_arch_diagram(db, doc_id)

        async def _generate_for_goal(goal: dict) -> list:
            goal_id  = str(goal["_id"])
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
                    arch_diagram_b64=arch_b64,
                    arch_diagram_media_type=arch_media_type or "image/png",
                    generation_context=goal.get("generation_context") or None,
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
            {"$set": {"status": "complete", "result": all_mechs, "updated_at": datetime.utcnow()}}
        )
        logger.info(
            f"[MECHANISMS] Generated {len(all_mechs)} across {len(goals)} goals"
            + (" (arch)" if arch_b64 else "")
        )

    except Exception as e:
        logger.error(f"[MECHANISMS] Bulk generation failed for job {job_id}: {e}")
        await db.generation_jobs.update_one(
            {"_id": ObjectId(job_id)},
            {"$set": {"status": "failed", "error": str(e), "updated_at": datetime.utcnow()}}
        )