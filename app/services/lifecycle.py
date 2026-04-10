# app/services/lifecycle.py

import logging
from datetime import datetime
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
import hashlib
import json

logger = logging.getLogger(__name__)

async def register_dependency(
    db: AsyncIOMotorDatabase,
    doc_id: str,
    link_id: str,
    run_id: str,
    dep_type: str,  # "hazop" | "hara"
    created_by: str,
) -> str:
    """
    Register a lifecycle dependency when a new HAZOP/HARA run is created
    from Stage 1. The requirements doc blocks until this run reaches
    'completed' status.

    Returns the inserted lifecycle_dep _id as a string.
    """

    dep_doc = {
        "doc_id": doc_id,
        "link_id": link_id,
        "run_id": run_id,
        "type": dep_type,
        "status": "pending", # "pending" | "complete"
        "created_by": created_by,
        "created_at": datetime.utcnow(),
        "updated_at": datetime.utcnow(),
    }
    
    result = await db.lifecycle_deps.insert_one(dep_doc)
    dep_id = str(result.inserted_id)
    
    logger.info(
        f"[LIFECYCLE] Registered {dep_type} dependency {dep_id} "
        f"for doc {doc_id}, link {link_id}"
    )
    return dep_id


async def check_dependency_status(
    db: AsyncIOMotorDatabase,
    doc_id: str,
    link_id: str,
) -> dict:
    """
    Check whether a lifecycle dependency is still blocking.

    Returns:
        {"blocked": bool, "dep": dict | None}

    blocked=True  → run is still pending, UI should show blocking screen
    blocked=False → no pending dependency found, step can proceed
    """
    
    dep = await db.lifecycle_deps.find_one({
        "doc_id": doc_id,
        "link_id": link_id,
        "status": "pending",
    })
    
    if not dep:
        return {"blocked": False, "dep": None}
    
    dep["_id"] = str(dep["_id"])
    return {"blocked": False, "dep": dep}

def _compute_items_hash(items: list, keys: list) -> str:
    """
    Stable hash of a list of dicts using onnly specified keys, 
    sorted by first key.
    """
    normalized = sorted(
        [{k: item.get(k, "") for k in keys} for item in items],
        key=lambda x: str(x.get(keys[0], ""))
    )
    serialized = json.dumps(normalized, sort_keys=True)
    return hashlib.sha256(serialized.encode()).hexdigest()

async def update_seed_hashes(
    db:       AsyncIOMotorDatabase,
    doc_id:   str,
    dep_type: str,
    **hashes,
) -> None:
    """Store hashes of what was seeded into a lifecycle dep."""
    set_fields = dict(hashes)
    set_fields["updated_at"] = datetime.utcnow()
    await db.lifecycle_deps.update_one(
        {"doc_id": doc_id, "type": dep_type},
        {"$set": set_fields},
    )
    logger.info(f"[LIFECYCLE] Updated seed hashes for {dep_type} dep on doc {doc_id}")
    
async def get_sync_status(
    db: AsyncIOMotorDatabase,
    doc_id: str,
    item_def: dict,
) -> dict:
    """
    Compare current item_def hashes against what was seeded.
    Returns sync flags and run IDs for both HAZOP and HARA.
    """
    
    functions = item_def.get("functions", [])
    hazards   = item_def.get("hazards", [])
    scenarios = item_def.get("scenarios", [])
    
    current_fn_hash = _compute_items_hash(
        functions, ["ref_id", "name", "description"]
    )
    current_hz_hash = _compute_items_hash(
        hazards, ["ref_id", "description"]
    )
    current_sc_hash = _compute_items_hash(
        scenarios, ["operating_scenario_id", "type", "scenario", "exposure", "exposure_rationale"]
    )
    
    hazop_dep = await db.lifecycle_deps.find_one({"doc_id": doc_id, "type": "hazop"})
    hara_dep  = await db.lifecycle_deps.find_one({"doc_id": doc_id, "type": "hara"})
    
    hazop_in_sync = True
    hara_in_sync  = True

    if hazop_dep:
        fn_hash = hazop_dep.get("seeded_functions_hash")
        hz_hash = hazop_dep.get("seeded_hazards_hash")
        # No hash means study was created before sync tracking — treat as out of sync
        if fn_hash is None or fn_hash != current_fn_hash:
            hazop_in_sync = False
        if hz_hash is None or hz_hash != current_hz_hash:
            hazop_in_sync = False

    if hara_dep:
        sc_hash = hara_dep.get("seeded_scenarios_hash")
        if sc_hash is None or sc_hash != current_sc_hash:
            hara_in_sync = False
            
            
    return {
        "hazop_in_sync": hazop_in_sync,
        "hara_in_sync": hara_in_sync,
        "has_hazop": hazop_dep is not None,
        "has_hara": hara_dep is not None,
        "hazop_run_id": hazop_dep.get("run_id") if hazop_dep else None,
        "hara_run_id": hara_dep.get("run_id") if hara_dep else None,
    }    
    