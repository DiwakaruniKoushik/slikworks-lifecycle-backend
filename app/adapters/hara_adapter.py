"""
HARA Backend Adapter

Wraps all outbound HTTP calls to the HARA backend.
Forwards the user's Supabase token on every request — HARA verifies it
the same way it does for direct frontend calls.

Usage:
    adapter = HaraAdapter(token=token)
    goals   = await adapter.get_safety_goals(run_id)
"""
"""
HARA Backend Adapter

Wraps all outbound HTTP calls to the HARA backend.
Forwards the user's Supabase token on every request.

Actual HARA endpoints (confirmed from hara/app/api/v1/hara.py):
  GET  /api/v1/projects/{project_id}/hara   → list studies
  GET  /api/v1/hara/{hara_id}               → full study (architecture)
  POST /api/v1/projects/{project_id}/hara   → create study
  PATCH /api/v1/hara/{hara_id}              → update status / name

Risk assessments (safety goals) live on risk_assessment_router:
  GET  /api/v1/hara/{hara_id}/risk-assessments  → all risk assessments for a study

Status values: draft | in_progress | in_review | completed
Only "completed" studies can be linked to a requirements document.

NOTE: The HARA study itself does not embed risk assessments —
get_run_output calls both endpoints and merges them into one payload
so the snapshot service can hash and store the full picture.
"""

import httpx
import logging

from app.config import settings

logger  = logging.getLogger(__name__)
TIMEOUT = 30.0


class HaraAdapter:

    def __init__(self, token: str):
        self.base_url = settings.HARA_BACKEND_URL
        self.headers  = {
            "Authorization": f"Bearer {token}",
            "Content-Type":  "application/json",
        }

    # --------------------------------------------------------------------------
    # LIST RUNS
    # --------------------------------------------------------------------------

    async def list_runs(self, project_id: str) -> list:
        """
        List all HARA studies for a project.
        Returns: [{id, name, status, version, updatedAt}]
        """
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{self.base_url}/api/v1/projects/{project_id}/hara",
                headers=self.headers,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()

    # --------------------------------------------------------------------------
    # GET SINGLE RUN — metadata check before linking
    # --------------------------------------------------------------------------

    async def get_run(self, run_id: str) -> dict:
        """
        Get a single HARA study — top-level fields for status checks.
        Returns: {id, projectId, name, status, version, ...}
        """
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{self.base_url}/api/v1/hara/{run_id}",
                headers=self.headers,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            data = r.json()
            return {
                "id":        data.get("id"),
                "projectId": data.get("projectId"),
                "name":      data.get("name"),
                "status":    data.get("status", "draft"),
                "version":   data.get("version", 1),
                "updatedAt": data.get("updatedAt"),
            }

    # --------------------------------------------------------------------------
    # GET RISK ASSESSMENTS — safety goals for snapshotting
    # --------------------------------------------------------------------------

    async def get_risk_assessments(self, run_id: str) -> list:
        """
        Get all risk assessments for a HARA study.

        Confirmed endpoint (from hara/app/api/v1/risk_assessment_router.py):
          GET /api/v1/hara/{hara_study_id}/risk-assessments
        Mounted at prefix="/api/v1/hara" in HARA main.py.

        Note: this endpoint has no auth dependency in HARA — only Depends(get_db).
        Token is still forwarded for consistency but won't be verified on this call.

        Returns a list of RiskAssessmentResponse objects containing:
          asil, safety_goal, safe_state, hazard_id, scenario_id,
          safety_goal_id, exposure, severity, controllability,
          hazardous_event, is_generated
        """
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{self.base_url}/api/v1/hara/{run_id}/risk-assessments",
                headers=self.headers,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()

    # --------------------------------------------------------------------------
    # GET FULL OUTPUT — merged payload for snapshotting
    # --------------------------------------------------------------------------

    async def get_run_output(self, run_id: str) -> dict:
        """
        Build the full snapshot payload by merging study metadata
        and risk assessments into one dict.

        The snapshot service SHA-256 hashes this entire payload.
        store_safety_goals_from_hara then extracts "results" for storage.

        Returns:
        {
            "id":        str,
            "name":      str,
            "status":    str,
            "version":   int,
            "results":   [RiskAssessmentResponse, ...]   ← safety goals
        }
        """
        study        = await self.get_run(run_id)
        assessments  = await self.get_risk_assessments(run_id)

        return {
            "id":      study.get("id"),
            "name":    study.get("name"),
            "status":  study.get("status"),
            "version": study.get("version"),
            "results": assessments,
        }

    # --------------------------------------------------------------------------
    # CREATE — called from Stage 1 "create new HARA" flow
    # --------------------------------------------------------------------------

    async def create_run(self, project_id: str, name: str) -> dict:
        """
        Create a new HARA study linked to a project.
        Returns: {id, projectId, name, status, version, createdAt, updatedAt}
        """
        async with httpx.AsyncClient() as client:
            r = await client.post(
                f"{self.base_url}/api/v1/projects/{project_id}/hara",
                headers=self.headers,
                json={"name": name},
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()

    # --------------------------------------------------------------------------
    # HELPERS
    # --------------------------------------------------------------------------

    @staticmethod
    def is_completed(run: dict) -> bool:
        """
        Only "completed" studies can be linked.
        Status values: draft | in_progress | in_review | completed
        """
        return run.get("status") == "completed"
import httpx
import logging

from app.config import settings

logger = logging.getLogger(__name__)

TIMEOUT = 30.0


class HaraAdapter:

    def __init__(self, token: str):
        self.base_url = settings.HARA_BACKEND_URL
        self.headers  = {
            "Authorization": f"Bearer {token}",
            "Content-Type":  "application/json",
        }

    # --------------------------------------------------------------------------
    # RUNS
    # --------------------------------------------------------------------------

    async def list_runs(self, project_id: str) -> list:
        """List all HARA runs for a project."""
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{self.base_url}/api/v1/hara",
                headers=self.headers,
                params={"project_id": project_id},
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()

    async def get_run(self, run_id: str) -> dict:
        """Get a single HARA run by ID — status, metadata."""
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{self.base_url}/api/v1/hara/{run_id}",
                headers=self.headers,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()

    async def get_run_output(self, run_id: str) -> dict:
        """
        Pull the full output payload of a completed HARA run.

        This is the payload that gets hashed and stored as a snapshot
        in the requirements backend. Called by the snapshot service.
        """
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{self.base_url}/api/v1/hara/{run_id}/output",
                headers=self.headers,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()

    async def get_safety_goals(self, run_id: str) -> list:
        """
        Get the safety goals from a completed HARA run.

        Returns list of safety goals with ASIL ratings and safe states.
        These are snapshotted locally and used for mechanism + FSR generation.
        """
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{self.base_url}/api/v1/hara/{run_id}/safety-goals",
                headers=self.headers,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()

    async def get_risk_assessments(self, run_id: str) -> list:
        """Get risk assessment results — severity, exposure, controllability."""
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{self.base_url}/api/v1/hara/{run_id}/risk-assessments",
                headers=self.headers,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()