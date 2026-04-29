# app/api/v1/fsr.py

from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel
from typing import Optional
from datetime import datetime
from bson import ObjectId
import logging
from fastapi.responses import Response

from app.deps import get_db, get_mongo_user_id
from app.services.ai_generation import generate_fsrs
from app.services.approval import approve_fsr, approve_goal_group

logger = logging.getLogger(__name__)
router = APIRouter()


class UpdateFSRRequest(BaseModel):
    req_text: str


class AddCommentRequest(BaseModel):
    content: str


class ApproveFSRRequest(BaseModel):
    approved_by: str


class ApproveGroupRequest(BaseModel):
    approved_by: str


class UnapproveFSRRequest(BaseModel):
    note: Optional[str] = ""


# ==============================================================================
# HELPERS
# ==============================================================================

async def _load_all_goals_for_fsr(
    db: AsyncIOMotorDatabase, doc_id: str
) -> list[dict]:
    """
    Return HARA-linked goals (active link only) + manual goals, merged.
    Mirrors the same helper in mechanisms.py — both endpoints must see
    the same goal universe.
    """
    hara_goals: list[dict] = []
    active_link = await db.analysis_links.find_one(
        {"doc_id": doc_id, "type": "hara", "is_active": True}
    )
    if active_link:
        link_id    = str(active_link["_id"])
        hara_goals = await db.safety_goals.find(
            {"doc_id": doc_id, "link_id": link_id}
        ).to_list(length=200)

    manual_goals = await db.safety_goals.find(
        {"doc_id": doc_id, "source": "manual"}
    ).to_list(length=200)

    return hara_goals + manual_goals


# ==============================================================================
# LIST — full traceability chain
# ==============================================================================

@router.get("/{doc_id}/fsrs")
async def list_fsrs(
    doc_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """
    List all FSRs with full traceability chain.
    Returns both HARA-linked goals and manually created goals.
    Works even when no HARA link exists.
    """
    goals  = await _load_all_goals_for_fsr(db, doc_id)
    result = []

    for goal in goals:
        goal_id  = str(goal["_id"])
        mechs    = await db.mechanisms.find({"goal_id": goal_id, "selected": True}).to_list(length=50)
        mech_data = []

        for mech in mechs:
            mech_id = str(mech["_id"])
            fsrs    = await db.fsrs.find({"mechanism_id": mech_id}).to_list(length=20)
            for f in fsrs:
                f["_id"] = str(f["_id"])
            mech["_id"]  = mech_id
            mech["fsrs"] = fsrs
            mech_data.append(mech)

        goal["_id"]        = goal_id
        goal["mechanisms"] = mech_data
        result.append(goal)

    return {"goals": result}


# ==============================================================================
# GENERATE FSRs (N per selected mechanism)
# ==============================================================================

@router.post("/{doc_id}/fsrs/generate")
async def generate_fsrs_endpoint(
    doc_id:           str,
    background_tasks: BackgroundTasks,
    user_id:          str                  = Depends(get_mongo_user_id),
    db:               AsyncIOMotorDatabase = Depends(get_db),
):
    """Generate FSRs for all selected mechanisms. 1 mechanism = N FSRs. Runs in background."""
    doc = await db.requirement_docs.find_one({"_id": ObjectId(doc_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    job = {
        "doc_id":     doc_id,
        "type":       "fsr_generation",
        "status":     "pending",
        "count":      0,
        "error":      None,
        "created_at": datetime.utcnow(),
        "updated_at": datetime.utcnow(),
    }
    result = await db.generation_jobs.insert_one(job)
    job_id = str(result.inserted_id)

    background_tasks.add_task(
        _run_fsr_generation,
        db=db,
        job_id=job_id,
        doc_id=doc_id,
        item_name=doc["item_def"].get("name", ""),
    )

    return {"job_id": job_id, "status": "pending"}


async def _run_fsr_generation(db, job_id: str, doc_id: str, item_name: str):
    """
    Generate N FSRs per selected mechanism.
    Queries all goals for the doc (no link_id filter) so manual goals
    are already included — this was correct before and remains correct.
    """
    try:
        goals = await db.safety_goals.find({"doc_id": doc_id}).to_list(length=200)
        count = 0
        now   = datetime.utcnow()

        existing_count = await db.fsrs.count_documents({"doc_id": doc_id})
        fsr_counter    = existing_count + 1

        for goal in goals:
            goal_id  = str(goal["_id"])
            ftti     = goal.get("ftti") or "Not specified"
            selected = await db.mechanisms.find({"goal_id": goal_id, "selected": True}).to_list(length=50)

            for mech in selected:
                mech_id  = str(mech["_id"])
                existing = await db.fsrs.find_one({"goal_id": goal_id, "mechanism_id": mech_id})
                if existing:
                    continue

                req_texts = await generate_fsrs(
                    safety_goal=goal.get("safety_goal", ""),
                    asil=goal.get("asil", ""),
                    safe_state=goal.get("safe_state", ""),
                    hazardous_event=goal.get("hazardous_event", ""),
                    mechanism_name=mech["name"],
                    mechanism_desc=mech.get("description", ""),
                    item_name=item_name,
                    ftti=ftti,
                )

                for req_text in req_texts:
                    fsr_doc = {
                        "doc_id":        doc_id,
                        "goal_id":       goal_id,
                        "mechanism_id":  mech_id,
                        "ref_id":        f"FSR-{fsr_counter:02d}",
                        "function_ref":  None,
                        "hazard_ref":    goal.get("hazardous_event"),
                        "scenario_ref":  goal.get("scenario_id"),
                        "goal_ref":      f"{goal.get('safety_goal_id', '')} {goal.get('asil', '')}".strip(),
                        "mechanism_ref": mech["name"],
                        "req_text":      req_text,
                        "status":        "draft",
                        "staleness":     "current",
                        "version":       1,
                        "approved_by":   None,
                        "approved_at":   None,
                        "comments":      [],
                        "created_at":    now,
                        "updated_at":    now,
                    }
                    await db.fsrs.insert_one(fsr_doc)
                    fsr_counter += 1
                    count       += 1

        await db.generation_jobs.update_one(
            {"_id": ObjectId(job_id)},
            {"$set": {"status": "complete", "count": count, "updated_at": datetime.utcnow()}}
        )
        logger.info(f"[FSR] Generated {count} FSRs for doc {doc_id}")

    except Exception as e:
        logger.error(f"[FSR] Generation failed for job {job_id}: {e}")
        await db.generation_jobs.update_one(
            {"_id": ObjectId(job_id)},
            {"$set": {"status": "failed", "error": str(e), "updated_at": datetime.utcnow()}}
        )


@router.get("/{doc_id}/fsrs/generate/{job_id}")
async def poll_fsr_generation(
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
# EDIT
# ==============================================================================

@router.put("/{doc_id}/fsrs/{fsr_id}")
async def update_fsr(
    doc_id:  str,
    fsr_id:  str,
    body:    UpdateFSRRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """Edit FSR text. Bumps version — does NOT change status."""
    fsr = await db.fsrs.find_one({"_id": ObjectId(fsr_id)})
    if not fsr:
        raise HTTPException(status_code=404, detail="FSR not found")

    new_version = fsr.get("version", 1) + 1
    await db.fsrs.update_one(
        {"_id": ObjectId(fsr_id)},
        {"$set": {
            "req_text":   body.req_text,
            "version":    new_version,
            "updated_at": datetime.utcnow(),
        }}
    )
    return {"success": True, "version": new_version}


# ==============================================================================
# STATUS TRANSITIONS
# ==============================================================================

@router.patch("/{doc_id}/fsrs/{fsr_id}/submit-review")
async def submit_for_review(
    doc_id:  str,
    fsr_id:  str,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """Transition FSR draft → in_review."""
    fsr = await db.fsrs.find_one({"_id": ObjectId(fsr_id)})
    if not fsr:
        raise HTTPException(status_code=404, detail="FSR not found")
    if fsr.get("status") == "approved":
        raise HTTPException(status_code=409, detail="Approved FSRs cannot be sent for review")

    await db.fsrs.update_one(
        {"_id": ObjectId(fsr_id)},
        {"$set": {"status": "in_review", "updated_at": datetime.utcnow()}}
    )
    return {"fsr_id": fsr_id, "status": "in_review"}


@router.post("/{doc_id}/fsrs/{fsr_id}/comments")
async def add_comment(
    doc_id:  str,
    fsr_id:  str,
    body:    AddCommentRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    comment = {
        "id":         str(ObjectId()),
        "content":    body.content,
        "author_id":  user_id,
        "created_at": datetime.utcnow(),
    }
    await db.fsrs.update_one({"_id": ObjectId(fsr_id)}, {"$push": {"comments": comment}})
    return {"success": True, "comment_id": comment["id"]}


@router.post("/{doc_id}/fsrs/{fsr_id}/approve")
async def approve_single_fsr(
    doc_id:  str,
    fsr_id:  str,
    body:    ApproveFSRRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    return await approve_fsr(db, fsr_id, body.approved_by)


@router.post("/{doc_id}/goals/{goal_id}/approve-group")
async def approve_group(
    doc_id:  str,
    goal_id: str,
    body:    ApproveGroupRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    return await approve_goal_group(db, doc_id, goal_id, body.approved_by)


@router.delete("/{doc_id}/fsrs/{fsr_id}/approve")
async def unapprove_single_fsr(
    doc_id:  str,
    fsr_id:  str,
    body:    UnapproveFSRRequest,
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    """Unapprove → goes back to in_review, not draft."""
    fsr = await db.fsrs.find_one({"_id": ObjectId(fsr_id)})
    if not fsr:
        raise HTTPException(status_code=404, detail="FSR not found")
    if fsr.get("status") != "approved":
        raise HTTPException(status_code=409, detail="FSR is not approved")

    await db.fsrs.update_one(
        {"_id": ObjectId(fsr_id)},
        {"$set": {
            "status":          "in_review",
            "approved_by":     None,
            "approved_at":     None,
            "unapproval_note": body.note or "",
            "unapproved_by":   user_id,
            "unapproved_at":   datetime.utcnow(),
            "updated_at":      datetime.utcnow(),
        }}
    )
    logger.info(f"[FSR] {fsr_id} unapproved by {user_id} → in_review")
    return {"fsr_id": fsr_id, "status": "in_review"}


@router.get("/{doc_id}/fsrs/export")
async def export_fsrs(
    doc_id:  str,
    format:  str                  = "csv",
    user_id: str                  = Depends(get_mongo_user_id),
    db:      AsyncIOMotorDatabase = Depends(get_db),
):
    if format not in ("csv", "pdf"):
        raise HTTPException(status_code=400, detail="format must be 'csv' or 'pdf'")

    fsrs = await db.fsrs.find({"doc_id": doc_id}).to_list(length=500)

    if format == "csv":
        import csv, io
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=[
            "ref_id", "goal_ref", "mechanism_ref", "hazard_ref", "scenario_ref",
            "req_text", "status", "version",
        ])
        writer.writeheader()
        for f in fsrs:
            writer.writerow({
                "ref_id":        f.get("ref_id", ""),
                "goal_ref":      f.get("goal_ref", ""),
                "mechanism_ref": f.get("mechanism_ref", ""),
                "hazard_ref":    f.get("hazard_ref", ""),
                "scenario_ref":  f.get("scenario_ref", ""),
                "req_text":      f.get("req_text", ""),
                "status":        f.get("status", ""),
                "version":       f.get("version", 1),
            })

        return Response(
            content=output.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename=fsrs_{doc_id}.csv"},
        )

    raise HTTPException(status_code=501, detail="PDF export not yet implemented")