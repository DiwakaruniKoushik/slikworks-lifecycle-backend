"""
HARA Backend Adapter

Wraps all outbound HTTP calls to the HARA backend.
Mirrors HazopAdapter interface so pull_and_snapshot is reusable.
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

    async def list_runs(self, project_id: str) -> list:
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{self.base_url}/api/v1/projects/{project_id}/hara",
                headers=self.headers,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()

    async def get_run(self, run_id: str) -> dict:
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

    async def get_run_output(self, run_id: str) -> dict:
        """Pull full HARA payload for snapshotting — parallel fetch."""
        async with httpx.AsyncClient() as client:
            # Base study info
            r = await client.get(
                f"{self.base_url}/api/v1/hara/{run_id}",
                headers=self.headers,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            payload = r.json()

            # Parallel fetch of hazards, scenarios, mappings, risk assessments
            endpoints = {
                "hazards":           f"{self.base_url}/api/v1/hara/{run_id}/hazards",
                "scenarios":         f"{self.base_url}/api/v1/hara/{run_id}/operating-scenarios",
                "mappings":          f"{self.base_url}/api/v1/hara/{run_id}/mappings",
                "riskAssessments":   f"{self.base_url}/api/v1/hara/{run_id}/risk-assessments",
            }

            import asyncio

            async def _fetch(key, url):
                try:
                    resp = await client.get(url, headers=self.headers, timeout=TIMEOUT)
                    resp.raise_for_status()
                    data = resp.json()
                    # mappings returns {hara_study_id, mappings: [...]}
                    return key, data.get("mappings", data) if isinstance(data, dict) and "mappings" in data else data
                except Exception as e:
                    logger.warning(f"[HARA ADAPTER] Failed to fetch {key} for {run_id}: {e}")
                    return key, []

            results = await asyncio.gather(*[_fetch(k, u) for k, u in endpoints.items()])
            for key, data in results:
                payload[key] = data

            return payload

    async def create_run(self, project_id: str, name: str) -> dict:
        async with httpx.AsyncClient() as client:
            r = await client.post(
                f"{self.base_url}/api/v1/projects/{project_id}/hara",
                headers=self.headers,
                json={"name": name, "origin": "requirements"},
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()

    async def seed_scenarios(
        self, project_id: str, hara_id: str, scenarios: list, uploaded_by: str
    ) -> dict:
        payload = {
            "projectId":  project_id,
            "uploadedBy": uploaded_by,
            "scenarios": [
                {
                    "operatingScenarioId": s["operating_scenario_id"],
                    "type":                s.get("type", ""),
                    "scenario":            s.get("scenario", ""),
                    "exposure":            s.get("exposure", "E1"),
                    "exposureRationale":   s.get("exposure_rationale", ""),
                }
                for s in scenarios if s.get("operating_scenario_id")
            ],
        }
        if not payload["scenarios"]:
            return {"seeded": 0}
        async with httpx.AsyncClient() as client:
            r = await client.post(
                f"{self.base_url}/api/v1/hara/{hara_id}/operating-scenarios/manual",
                headers=self.headers,
                json=payload,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()

    async def delete_run(self, run_id: str) -> dict:
        async with httpx.AsyncClient() as client:
            r = await client.delete(
                f"{self.base_url}/api/v1/hara/{run_id}",
                headers=self.headers,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()

    async def rename_run(self, run_id: str, name: str) -> dict:
        async with httpx.AsyncClient() as client:
            r = await client.patch(
                f"{self.base_url}/api/v1/hara/{run_id}/rename",
                headers=self.headers,
                json={"name": name},
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()
        
    async def seed_hazards_from_hazop(
        self, project_id: str, hara_id: str, hazop_study_id: str, uploaded_by: str
        ) -> dict:
        payload = {
            "projectId":           project_id,
            "haraStudyId":         hara_id,
            "sourceHazopStudyId":  hazop_study_id,
            "uploadedBy":          uploaded_by,
        }
        async with httpx.AsyncClient() as client:
            r = await client.post(
                f"{self.base_url}/api/v1/hara/{hara_id}/hazards/from-hazop",
                headers=self.headers,
                json=payload,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()


    async def clear_seeded_scenarios(self, hara_id: str) -> dict:
        """Delete all seeded operating scenarios for a HARA study."""
        async with httpx.AsyncClient() as client:
            r = await client.delete(
                f"{self.base_url}/api/v1/hara/{hara_id}/operating-scenarios/seeded",
                headers=self.headers,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            return r.json()

    @staticmethod
    def is_completed(run: dict) -> bool:
        return run.get("status") == "completed"