# app/services/staleness.py
#
# Staleness tracking for FSRs across HAZOP and HARA links.
#
# FSRs are marked stale by pull_and_snapshot (snapshot.py) when the upstream
# study hash changes. This service provides:
#   get_staleness_report  — per-link stale FSR counts for the UI banner
#   acknowledge_staleness — user decision to keep existing FSRs as-is (ISO 26262
#                           compliant: decision is recorded, not silently dropped)

from datetime import datetime
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
import logging

logger = logging.getLogger(__name__)


async def get_staleness_report(
    db:     AsyncIOMotorDatabase,
    doc_id: str,
) -> list[dict]:
    """
    Return one entry per analysis link for this doc, with stale FSR counts.

    Each entry:
        link_id    — str
        type       — "hazop" | "hara"
        run_id     — str
        is_active  — bool
        snap_hash  — str | None
        snap_at    — datetime | None
        is_stale   — bool  (true if any FSRs under this link are stale)
        stale_fsrs — int
        total_fsrs — int
    """
    links = await db.analysis_links.find({"doc_id": doc_id}).to_list(length=None)
    report = []

    for link in links:
        link_id = str(link["_id"])

        # Goals are keyed by link_id (HARA links only — HAZOP has no goals)
        goal_ids = await db.safety_goals.distinct("_id", {"link_id": link_id})
        goal_id_strings = [str(g) for g in goal_ids]

        stale_count = 0
        total_count = 0
        if goal_id_strings:
            stale_count = await db.fsrs.count_documents({
                "goal_id":   {"$in": goal_id_strings},
                "staleness": "stale",
            })
            total_count = await db.fsrs.count_documents({
                "goal_id": {"$in": goal_id_strings},
            })

        report.append({
            "link_id":   link_id,
            "type":      link.get("type"),
            "run_id":    link.get("run_id"),
            "is_active": link.get("is_active", False),
            "snap_hash": link.get("snap_hash"),
            "snap_at":   link.get("snap_at"),
            "is_stale":  stale_count > 0,
            "stale_fsrs": stale_count,
            "total_fsrs": total_count,
        })

    return report


async def acknowledge_staleness(
    db:               AsyncIOMotorDatabase,
    doc_id:           str,
    link_id:          str,
    acknowledged_by:  str,
    note:             str = "",
) -> dict:
    """
    User acknowledges that upstream changes exist but chooses to keep
    existing FSR text unchanged.

    Action:
      - FSRs under this link's goals: staleness → "current",
        acknowledged_by/at recorded on each FSR for audit trail
      - analysis_links: last_acknowledged_by/at updated

    Returns count of FSRs acknowledged.
    """
    now = datetime.utcnow()

    # Resolve goals for this HARA link
    goal_ids = await db.safety_goals.distinct("_id", {"link_id": link_id})
    goal_id_strings = [str(g) for g in goal_ids]

    modified = 0
    if goal_id_strings:
        result = await db.fsrs.update_many(
            {
                "goal_id":   {"$in": goal_id_strings},
                "staleness": "stale",
            },
            {"$set": {
                "staleness":            "current",
                "acknowledged_by":      acknowledged_by,
                "acknowledged_at":      now,
                "acknowledgement_note": note,
                "updated_at":           now,
            }}
        )
        modified = result.modified_count
        logger.info(
            f"[STALENESS] {modified} FSRs acknowledged for link {link_id} by {acknowledged_by}"
        )

    # Record decision on the link for audit
    await db.analysis_links.update_one(
        {"_id": ObjectId(link_id)},
        {"$set": {
            "last_acknowledged_by": acknowledged_by,
            "last_acknowledged_at": now,
            "updated_at":           now,
        }}
    )

    return {
        "success":           True,
        "link_id":           link_id,
        "fsrs_acknowledged": modified,
    }