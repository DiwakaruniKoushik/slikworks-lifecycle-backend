"""
HAZOP Backend Adapter

Wraps all outbound HTTP calls to the HAZOP backend.
Forwards the user's Supabase token on every request.

Actual HAZOP endpoints (confirmed from hazop/app/api/v1/hazop.py):
  GET  /api/v1/projects/{project_id}/hazop   → list studies
  GET  /api/v1/hazop/{hazop_id}              → full study (functions + hazards)
  POST /api/v1/projects/{project_id}/hazop   → create study
  PATCH /api/v1/hazop/{hazop_id}             → update status / name

The full GET /hazop/{hazop_id} response IS the snapshot payload —
there is no separate /output endpoint.

Status values: draft | in_progress | in_review | completed
Only "completed" studies can be linked to a requirements document.
"""

import httpx
import logging

from app.config import settings

logger  = logging.getLogger(__name__)
TIMEOUT = 30.0


class HazopAdapter:

    def __init__(self, token: str):
        self.base_url = settings.HAZOP_BACKEND_URL
        self.headers  = {
            "Authorization": f"Bearer {token}",
            "Content-Type":  "application/json",
        }

    # --------------------------------------------------------------------------
    # LIST RUNS
    # --------------------------------------------------------------------------

    async def list_runs(self, project_id: str) -> list:
        """
        List all HAZOP studies for a project.
        Returns: [{id, name, status, version, updatedAt}]
        """
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{self.base_url}/api/v1/projects/{project_id}/hazop",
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
        Get a single HAZOP study.
        Returns top-level fields only: {id, projectId, name, status, version, ...}
        Used to check status before linking — is it completed?
        """
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{self.base_url}/api/v1/hazop/{run_id}",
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
    # GET FULL OUTPUT — for snapshotting
    # --------------------------------------------------------------------------

    async def get_run_output(self, run_id: str) -> dict:
        """
        Pull the full HAZOP study payload for snapshotting.

        Same endpoint as get_run but returns the complete response including:
          dataSetup.functions  → [{functionId, name, description, order, ...}]
          dataSetup.guidewords → [{guidewordId, name, ...}]
          dataSetup.hazards    → [{hazardId, name, description, severity, ...}]
          architecture.diagrams
          worksheet / status / version

        The snapshot service SHA-256 hashes this payload.
        store_hazards_from_hazop then extracts dataSetup for traceability.
        """
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{self.base_url}/api/v1/hazop/{run_id}",
                headers=self.headers,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()

    # --------------------------------------------------------------------------
    # CREATE — called from Stage 1 "create new HAZOP" flow
    # --------------------------------------------------------------------------

    async def create_run(self, project_id: str, name: str) -> dict:
        """
        Create a new HAZOP study linked to a project.
        Returns: {id, projectId, name, status, version, createdAt, updatedAt}
        """
        async with httpx.AsyncClient() as client:
            r = await client.post(
                f"{self.base_url}/api/v1/projects/{project_id}/hazop",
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