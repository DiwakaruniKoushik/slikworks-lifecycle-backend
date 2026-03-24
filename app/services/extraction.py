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
        For scenarios:  [{ref_id, name, conditions, source}]
        """
        if content_type in ("text/csv", "application/vnd.ms-excel",
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"):
            return await self._extract_from_csv(file_data, extraction_type)

        if content_type in ("image/png", "image/jpeg", "application/pdf"):
            return await self._extract_from_image(file_data, extraction_type)

        raise ValueError(f"Unsupported content type for extraction: {content_type}")

    # --------------------------------------------------------------------------

    async def _extract_from_csv(self, file_data: bytes, extraction_type: str) -> List[dict]:
        """Parse CSV rows and map to the expected schema."""
        rows   = []
        reader = csv.DictReader(io.StringIO(file_data.decode("utf-8")))

        for i, row in enumerate(reader, start=1):
            if extraction_type == "functions":
                rows.append({
                    "ref_id":      row.get("ID", f"F{i}"),
                    "name":        row.get("Function", row.get("Name", "")),
                    "description": row.get("Description", ""),
                    "source":      "csv",
                })
            else:
                rows.append({
                    "ref_id":     row.get("ID", f"OS{i}"),
                    "name":       row.get("Scenario", row.get("Name", "")),
                    "conditions": row.get("Conditions", ""),
                    "source":     "csv",
                })

        logger.info(f"[EXTRACTION] CSV extracted {len(rows)} {extraction_type}")
        return rows

    async def _extract_from_image(self, file_data: bytes, extraction_type: str) -> List[dict]:
        """
        Use LLM to extract structured rows from an image or scanned PDF.

        Sends the image to Claude with a prompt asking for a JSON list
        matching the functions or scenarios schema.
        """

        client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)

        prompt = self._build_extraction_prompt(extraction_type)

        message = client.messages.create(
            model=settings.LLM_MODEL,
            max_tokens=2000,
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type":   "image",
                        "source": {
                            "type":       "base64",
                            "media_type": "image/png",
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
            '{"ref_id": "OS1", "name": "...", "conditions": "..."}. '
            "Number the ref_ids sequentially starting from OS1."
        )