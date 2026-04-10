"""
Extraction Service

Handles AI-powered extraction from uploaded files:
- CSV / Excel  → parse rows directly
- Image / PDF  → OCR + LLM to extract structured rows

Called by the item_def route when user uploads a file
instead of entering functions or scenarios manually.
"""

import csv
import io
import logging
from typing import List
import anthropic
import base64
import json

from app.config import settings

logger = logging.getLogger(__name__)


class ExtractionService:

    async def extract(
        self,
        file_data:       bytes,
        content_type:    str,
        extraction_type: str,           # "functions" | "scenarios"
    ) -> List[dict]:
        """
        Route to the correct extractor based on content type.

        Returns a list of dicts ready to populate the frontend table inline.
        For functions:  [{ref_id, name, description, source}]
        For scenarios:  [{operating_scenario_id, type, scenario, exposure, exposure_rationale, source}]
        """
        if content_type in ("text/csv", "application/vnd.ms-excel",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"):
                return await self._extract_from_csv(file_data, content_type, extraction_type)

        if content_type in ("image/png", "image/jpeg", "application/pdf"):
            return await self._extract_from_image(file_data, extraction_type, content_type)

        raise ValueError(f"Unsupported content type for extraction: {content_type}")

    # --------------------------------------------------------------------------

    async def _extract_from_csv(self, file_data: bytes, content_type: str, extraction_type: str) -> List[dict]:
        """Parse CSV or XLSX rows and map to the expected schema."""
        if "spreadsheetml" in content_type:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(file_data))
            ws = wb.active
            headers = [cell.value for cell in next(ws.iter_rows(max_row=1))]
            reader = [
            dict(zip(headers, [cell.value for cell in row]))
            for row in ws.iter_rows(min_row=2)
            ]
        else:
            reader = list(csv.DictReader(io.StringIO(file_data.decode("utf-8"))))

        rows = []
        for i, row in enumerate(reader, start=1):
            if extraction_type == "functions":
                rows.append({
                "ref_id":      row.get("ID") or f"F{i}",
                "name":        row.get("Function") or row.get("Name") or "",
                "description": row.get("Description") or "",
                "source":      "csv",
                })
            else:
                rows.append({
                    "operating_scenario_id": row.get("operating_scenario_id") or row.get("ID") or f"OS{i}",
                    "type":                  row.get("type") or row.get("Type") or "",
                    "scenario":              row.get("scenario") or row.get("Scenario") or row.get("Name") or "",
                    "exposure":              row.get("exposure") or row.get("Exposure") or "E1",
                    "exposure_rationale":    row.get("exposure_rationale") or row.get("Exposure Rationale") or "",
                    "source":                "csv",
                })

        logger.info(f"[EXTRACTION] CSV/XLSX extracted {len(rows)} {extraction_type}")
        return rows

    async def _extract_from_image(self, file_data: bytes, extraction_type: str, content_type: str) -> List[dict]:
        """
        Use LLM to extract structured rows from an image or scanned PDF.

        Sends the image to Claude with a prompt asking for a JSON list
        matching the functions or scenarios schema.
        """

        client = anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY)

        prompt = self._build_extraction_prompt(extraction_type)

        message = await client.messages.create(
            model=settings.LLM_MODEL,
            max_tokens=2000,
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type":   "image",
                        "source": {
                            "type":       "base64",
                            "media_type": content_type,
                            "data":       base64.standard_b64encode(file_data).decode("utf-8"),
                        },
                    },
                    {"type": "text", "text": prompt},
                ],
            }],
        )

        raw = message.content[0].text.strip()

        # Strip markdown fences if present
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        raw = raw.strip()

        rows = json.loads(raw)

        # Tag source
        for row in rows:
            row["source"] = "image"

        logger.info(f"[EXTRACTION] Image extracted {len(rows)} {extraction_type}")
        return rows

    @staticmethod
    def _build_extraction_prompt(extraction_type: str) -> str:
        if extraction_type == "functions":
            return (
                "Extract all functions from this image. "
                "Return ONLY a JSON array with no markdown, no explanation. "
                "Each object must have exactly these keys: "
                '{"ref_id": "F1", "name": "...", "description": "..."}. '
                "Number the ref_ids sequentially starting from F1."
            )
        return (
                "Extract all operating scenarios from this image. "
                "Return ONLY a JSON array with no markdown, no explanation. "
                "Each object must have exactly these keys: "
                '{"operating_scenario_id": "OS1", "type": "...", "scenario": "...", "exposure": "E0|E1|E2|E3|E4", "exposure_rationale": "..."}. '
                "exposure must be one of E0, E1, E2, E3, E4 based on context. "
                "Number the operating_scenario_ids sequentially starting from OS1."
            )