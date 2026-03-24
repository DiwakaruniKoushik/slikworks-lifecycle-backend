# app/services/snapshot.py
#
# Owns all snapshot logic:
# 1. Pull output from HAZOP or HARA adapter
# 2. Compute SHA-256 hash
# 3. Compare with stored snap_hash on AnalysisLink
# 4. If changed — store new snapshot, mark downstream FSRs stale
# 5. If unchanged — update check timestamp only

import hashlib
import json
import logging
from datetime import datetime
from bson import ObjectId

from motor.motor_asyncio import AsyncIOMotorDatabase

logger = logging.getLogger(__name__)

def _compute_hash(payload: dict) -> str:
    """
    Compute SHA-256 of a JSON payload.
    Keys are sorted so field ordering never triggers a false diff.
    """
    serialized = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(serialized.encode()).hexdigest()

async def pull_and_snapshot(
    db: AsyncIOMotorDatabase,
    link_id: str,
    adapter,
) -> dict:
    """
    Pull the latest output from HAZOP or HARA, hash it, and detect staleness.
 
    Returns:
        {
            "changed":   bool,
            "snap_hash": str,
            "payload":   dict,   # the raw output (used by caller to update goals/hazards)
        }
    """
    
    link = await db.analysis_links.find_one({"_id": ObjectId(link_id)})
    if not link:
        raise ValueError(f"AnalysisLinnk {link_id} not found")
    
    run_id = link["run_id"]
    
    # Pull latest outpput from the external backend
    payload = await adapter.get_run_output(run_id)
    
    new_hash = _compute_hash(payload)
    old_hash = link.get("snap_hash")
    
    changed = new_hash != old_hash
    
    if changed:
        logger.info(f"[SNAPSHOT] Link {link_id} hash changed — marking downstream FSRs stale")
 
        # Update the link with new hash + timestamp
        await db.analysis_links.update_one(
            {"_id": ObjectId(link_id)},
            {"$set": {
                "snap_hash":  new_hash,
                "snap_at":    datetime.utcnow(),
                "status":     "complete",
                "updated_at": datetime.utcnow(),
            }}
        )
 
        # Mark all FSRs that were generated from this link's goals as stale
        # FSRs → goal_id → safety goals where link_id matches
        goal_ids = await db.safety_goals.distinct(
            "_id",
            {"link_id": link_id}
        )
        goal_id_strings = [str(g) for g in goal_ids]
 
        if goal_id_strings:
            result = await db.fsrs.update_many(
                {
                    "goal_id": {"$in": goal_id_strings},
                    "status":  {"$ne": "approved"},   # don't touch already-approved FSRs
                },
                {"$set": {
                    "staleness":  "stale",
                    "updated_at": datetime.utcnow(),
                }}
            )
            logger.info(
                f"[SNAPSHOT] Marked {result.modified_count} FSRs stale for link {link_id}"
            )
 
    else:
        # Hash unchanged — just update the check timestamp
        await db.analysis_links.update_one(
            {"_id": ObjectId(link_id)},
            {"$set": {
                "snap_at":    datetime.utcnow(),
                "updated_at": datetime.utcnow(),
            }}
        )
        logger.info(f"[SNAPSHOT] Link {link_id} hash unchanged")
 
    return {
        "changed":   changed,
        "snap_hash": new_hash,
        "payload":   payload,
    }


async def store_safety_goals_from_hara(
    db:      AsyncIOMotorDatabase,
    doc_id:  str,
    link_id: str,
    payload: dict,
) -> int:
    """
    Parse HARA output payload and upsert safety goals into the local collection.
 
    Maps HARA's RiskAssessmentResponse fields 1:1 — no renaming.
    Existing goals for this link are replaced on re-snapshot.
 
    Returns count of goals stored.
    """
    # HARA returns a list of risk assessments under "results" or as a top-level list
    assessments = payload.get("results", payload) if isinstance(payload, dict) else payload
 
    if not isinstance(assessments, list):
        logger.warning(f"[SNAPSHOT] Unexpected HARA payload shape for link {link_id}")
        return 0
 
    # Delete existing snapshotted goals for this link (will be replaced)
    await db.safety_goals.delete_many({"link_id": link_id, "local_edit": False})
 
    now   = datetime.utcnow()
    count = 0
 
    for assessment in assessments:
        # Skip QM — no safety goal needed
        if assessment.get("asil") == "QM":
            continue
 
        goal_doc = {
            "doc_id":          doc_id,
            "link_id":         link_id,
            "hara_study_id":   assessment.get("haraStudyId")    or assessment.get("hara_study_id"),
            "safety_goal_id":  assessment.get("safetyGoalId")   or assessment.get("safety_goal_id"),
            "hazard_id":       assessment.get("hazardId")        or assessment.get("hazard_id"),
            "scenario_id":     assessment.get("scenarioId")      or assessment.get("scenario_id"),
            "hazardous_event": assessment.get("hazardousEvent")  or assessment.get("hazardous_event"),
            "asil":            assessment.get("asil"),
            "safety_goal":     assessment.get("safetyGoal")      or assessment.get("safety_goal"),
            "safe_state":      assessment.get("safeState")       or assessment.get("safe_state"),
            "exposure":        assessment.get("exposure"),
            "severity":        assessment.get("severity"),
            "controllability": assessment.get("controllability"),
            "is_generated":    assessment.get("isGenerated")     or assessment.get("is_generated", False),
            "local_edit":      False,
            "snapped_at":      now,
            "created_at":      now,
            "updated_at":      now,
        }
 
        await db.safety_goals.insert_one(goal_doc)
        count += 1
 
    logger.info(f"[SNAPSHOT] Stored {count} safety goals from HARA link {link_id}")
    return count
 
 
async def store_hazards_from_hazop(
    db:      AsyncIOMotorDatabase,
    doc_id:  str,
    link_id: str,
    payload: dict,
) -> int:
    """
    Parse HAZOP full study payload and store functions + hazards for traceability.
 
    Actual HAZOP GET /hazop/{id} response shape (confirmed from hazop.py):
    {
        "id":        str,
        "projectId": str,
        "name":      str,
        "status":    str,
        "dataSetup": {
            "functions":  [{functionId, name, description, order, ...}],
            "guidewords": [{guidewordId, name, ...}],
            "hazards":    [{hazardId, name, description, severity, ...}]
        },
        "architecture": {...},
        "worksheet":    {...},
    }
 
    We store one snapshot doc per link containing the full dataSetup
    so the requirements backend can reference functions and hazards
    for FSR traceability chains without re-calling HAZOP.
 
    Returns 1 if stored successfully, 0 if payload shape unexpected.
    """
    if not isinstance(payload, dict):
        logger.warning(f"[SNAPSHOT] Unexpected HAZOP payload type for link {link_id}")
        return 0
 
    data_setup = payload.get("dataSetup", {})
    functions  = data_setup.get("functions",  [])
    guidewords = data_setup.get("guidewords", [])
    hazards    = data_setup.get("hazards",    [])
 
    if not functions and not hazards:
        logger.warning(f"[SNAPSHOT] HAZOP payload has no functions or hazards for link {link_id}")
 
    # Delete existing snapshot for this link and replace
    await db.hazop_snapshots.delete_many({"link_id": link_id})
 
    now = datetime.utcnow()
 
    snapshot_doc = {
        "doc_id":     doc_id,
        "link_id":    link_id,
        "study_id":   payload.get("id"),
        "study_name": payload.get("name"),
        "status":     payload.get("status"),
        "version":    payload.get("version", 1),
        "functions":  functions,    # full list from dataSetup
        "guidewords": guidewords,
        "hazards":    hazards,      # full list from dataSetup
        "snapped_at": now,
        "created_at": now,
    }
 
    await db.hazop_snapshots.insert_one(snapshot_doc)
 
    logger.info(
        f"[SNAPSHOT] Stored HAZOP snapshot for link {link_id} — "
        f"{len(functions)} functions, {len(hazards)} hazards"
    )
    return 1
 