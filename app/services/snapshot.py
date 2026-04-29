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
        raise ValueError(f"AnalysisLink {link_id} not found")
    
    run_id = link["run_id"]
    
    # Pull latest output from the external backend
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
        goal_ids = await db.safety_goals.distinct(
            "_id",
            {"link_id": link_id}
        )
        goal_id_strings = [str(g) for g in goal_ids]
 
        if goal_id_strings:
            result = await db.fsrs.update_many(
                {
                    "goal_id": {"$in": goal_id_strings},
                    "status":  {"$ne": "approved"},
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
    assessments = payload.get("riskAssessments", [])

    if not isinstance(assessments, list):
        logger.warning(f"[SNAPSHOT] Unexpected riskAssessments shape for link {link_id}")
        return 0

    # Group all hazard×scenario pairs by safety_goal_id
    grouped: dict[str, dict] = {}

    for assessment in assessments:
        sg_id = assessment.get("safetyGoalId") or assessment.get("safety_goal_id")
        asil  = assessment.get("asil")

        if not sg_id or asil == "QM" or assessment.get("not_applicable"):
            continue

        if sg_id not in grouped:
            grouped[sg_id] = {
                "safety_goal_id":  sg_id,
                "hara_study_id":   assessment.get("haraStudyId")   or assessment.get("hara_study_id"),
                "asil":            asil,
                "safety_goal":     assessment.get("safetyGoal")    or assessment.get("safety_goal"),
                "safe_state":      assessment.get("safeState")      or assessment.get("safe_state"),
                "is_generated":    assessment.get("isGenerated")    or assessment.get("is_generated", False),
                "hazard_scenario_pairs": [],
            }

        # Append this hazard×scenario pair
        grouped[sg_id]["hazard_scenario_pairs"].append({
            "hazard_id":       assessment.get("hazardId")       or assessment.get("hazard_id"),
            "scenario_id":     assessment.get("scenarioId")     or assessment.get("scenario_id"),
            "hazardous_event": assessment.get("hazardousEvent") or assessment.get("hazardous_event"),
            "scenario_ref":    assessment.get("scenarioRef"),
            "exposure":        assessment.get("exposure"),
            "severity":        assessment.get("severity"),
            "controllability": assessment.get("controllability"),
        })

    await db.safety_goals.delete_many({"link_id": link_id})

    now   = datetime.utcnow()
    count = 0

    for sg_id, goal_data in grouped.items():
        goal_doc = {
            "doc_id":                doc_id,
            "link_id":               link_id,
            "hara_study_id":         goal_data["hara_study_id"],
            "safety_goal_id":        goal_data["safety_goal_id"],
            "asil":                  goal_data["asil"],
            "safety_goal":           goal_data["safety_goal"],
            "safe_state":            goal_data["safe_state"],
            "is_generated":          goal_data["is_generated"],
            "ftti":                  None,
            "hazard_scenario_pairs": goal_data["hazard_scenario_pairs"],
            # Keep first pair's fields at top level for backwards compat
            "hazard_id":       goal_data["hazard_scenario_pairs"][0]["hazard_id"],
            "scenario_id":     goal_data["hazard_scenario_pairs"][0]["scenario_id"],
            "hazardous_event": goal_data["hazard_scenario_pairs"][0]["hazardous_event"],
            "snapped_at":      now,
            "created_at":      now,
            "updated_at":      now,
        }
        await db.safety_goals.insert_one(goal_doc)
        count += 1

    logger.info(f"[SNAPSHOT] Stored {count} unique safety goals (with hazard×scenario pairs) for link {link_id}")
    return count
 
async def store_hazards_from_hazop(
    db:      AsyncIOMotorDatabase,
    doc_id:  str,
    link_id: str,
    payload: dict,
) -> int:
    """
    Parse HAZOP full study payload and store functions, guidewords, hazards,
    and enriched mappings for preview and traceability.
    """
    if not isinstance(payload, dict):
        logger.warning(f"[SNAPSHOT] Unexpected HAZOP payload type for link {link_id}")
        return 0
 
    data_setup = payload.get("dataSetup", {})
    functions  = data_setup.get("functions",  [])
    guidewords = data_setup.get("guidewords", [])
    hazards    = data_setup.get("hazards",    [])
    mappings   = payload.get("mappings", [])

    # Build lookup maps keyed by MongoDB _id
    func_map = {f["id"]: f["name"] for f in functions if "id" in f}
    gw_map   = {g["id"]: g["name"] for g in guidewords if "id" in g}
    hz_map   = {h["hazardId"]: h["name"] for h in hazards if "hazardId" in h}

    enriched_mappings = []
    for m in mappings:
        fid = m.get("functionId")
        if fid and fid not in func_map:
            # Orphaned mapping — function was deleted from HAZOP study, skip it
            continue
        enriched_mappings.append({
            "functionId":    fid,
            "functionName":  func_map.get(fid, fid),
            "guidewordId":   m.get("guidewordId"),
            "guidewordName": gw_map.get(m.get("guidewordId"), m.get("guidewordId")),
            "hazardIds":     m.get("hazardIds", []),
            "hazardNames":   [hz_map.get(hid, hid) for hid in m.get("hazardIds", [])],
            "hazardDetails": m.get("hazardDetails", []),
            "malfunction":   m.get("malfunction"),
            "status":        m.get("status"),
        })

    await db.hazop_snapshots.delete_many({"link_id": link_id})
 
    now = datetime.utcnow()
    snapshot_doc = {
        "doc_id":     doc_id,
        "link_id":    link_id,
        "study_id":   payload.get("id"),
        "study_name": payload.get("name"),
        "status":     payload.get("status"),
        "version":    payload.get("version", 1),
        "functions":  functions,
        "guidewords": guidewords,
        "hazards":    hazards,
        "mappings":   enriched_mappings,
        "snapped_at": now,
        "created_at": now,
    }
 
    await db.hazop_snapshots.insert_one(snapshot_doc)
 
    logger.info(
        f"[SNAPSHOT] Stored HAZOP snapshot for link {link_id} — "
        f"{len(functions)} functions, {len(hazards)} hazards, {len(enriched_mappings)} mappings"
    )
    return 1


async def store_hara_snapshot(
    db:      AsyncIOMotorDatabase,
    doc_id:  str,
    link_id: str,
    payload: dict,
) -> int:
    """
    Parse HARA full payload and store hazards, scenarios, enriched mappings,
    and enriched risk assessments for preview.

    Enrichments applied:
    - Mappings: hazard name + scenario description resolved from lookup maps.
                Deleted scenarios (not in scenario_map) are filtered out.
    - Risk assessments: scenarioRef resolved from MongoDB _id to human-readable OS ID.
    """
    if not isinstance(payload, dict):
        logger.warning(f"[SNAPSHOT] Unexpected HARA payload type for link {link_id}")
        return 0

    hazards          = payload.get("hazards",          [])
    scenarios        = payload.get("scenarios",        [])
    mappings         = payload.get("mappings",         [])
    risk_assessments = payload.get("riskAssessments",  [])

    # Build lookup maps
    scenario_map = {
        s.get("id"): s for s in scenarios if s.get("id")
    }
    scenario_ref_map = {
        s.get("id"): (
            s.get("operatingScenarioId")
            or s.get("operating_scenario_id")
            or s.get("id")
        )
        for s in scenarios if s.get("id")
    }
    hazard_map = {
        h.get("id"): h for h in hazards if h.get("id")
    }

    # Enrich mappings — skip deleted scenarios (not in scenario_map)
    enriched_mappings = []
    for m in mappings:
        hid = m.get("hazardId")
        hz  = hazard_map.get(hid, {})
        enriched_os = []
        for sid in m.get("operatingScenarioIds", []):
            sc = scenario_map.get(sid)
            if not sc:
                continue
            enriched_os.append({
                "scenarioId":  sid,
                "scenarioRef": scenario_ref_map.get(sid, sid),
                "type":        sc.get("type", ""),
                "scenario":    sc.get("scenario", ""),
                "exposure":    sc.get("exposure", ""),
            })
        enriched_mappings.append({
            "hazardId":   hid,
            "hazardName": hz.get("name", hid),
            "hazardRef":  hz.get("hazardId", hid),
            "scenarios":  enriched_os,
        })

    # Enrich risk assessments with resolved scenarioRef
    enriched_assessments = []
    for ra in risk_assessments:
        sid = ra.get("scenarioId") or ra.get("scenario_id")
        enriched_assessments.append({
            **ra,
            "scenarioRef": scenario_ref_map.get(sid, sid),
        })

    await db.hara_snapshots.delete_many({"link_id": link_id})

    now = datetime.utcnow()
    snapshot_doc = {
        "doc_id":           doc_id,
        "link_id":          link_id,
        "study_id":         payload.get("id"),
        "study_name":       payload.get("name"),
        "status":           payload.get("status"),
        "version":          payload.get("version", 1),
        "hazards":          hazards,
        "scenarios":        scenarios,
        "mappings":         enriched_mappings,
        "risk_assessments": enriched_assessments,
        "snapped_at":       now,
        "created_at":       now,
    }

    await db.hara_snapshots.insert_one(snapshot_doc)

    logger.info(
        f"[SNAPSHOT] Stored HARA snapshot for link {link_id} — "
        f"{len(hazards)} hazards, {len(scenarios)} scenarios, "
        f"{len(enriched_mappings)} mappings, {len(enriched_assessments)} risk assessments"
    )
    return 1