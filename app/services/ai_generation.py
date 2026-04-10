# app/services/ai_generation.py

import json
import logging
from anthropic import AsyncAnthropic
from app.config import settings
logger = logging.getLogger(__name__)
client = AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY)

# ============================================================================
# MECHANISM GENERATION
# ============================================================================

MECHANISM_SYSTEM = """You are a functional safety engineer working to ISO 26262.
Your task is to generate safety mechanisms for a given safety goal.

A safety mechanism is a technical measure (hardware or software) that either:
- Detects a fault and brings the item to a safe state, or
- Prevents a fault from causing a hazardous event.

Rules:
- Each mechanism must be concrete and implementation-specific (not abstract)
- Each mechanism must be traceable to the safety goal and ASIL level
- Higher ASIL levels require more rigorous mechanisms (e.g. ASIL D → redundancy, monitoring, diverse implementation)
- Do not suggest QM-level measures for ASIL B/C/D goals
- Mechanisms must be solution-agnostic at the architecture level (no vendor names)

Respond ONLY with a valid JSON array. No preamble, no markdown, no explanation.
Format:
[
  {"name": "...", "description": "..."},
  ...
]"""

MECHANISM_USER = """Item: {item_name}
Safety Goal: {safety_goal}
ASIL: {asil}
Safe State: {safe_state}
Hazardous Event: {hazardous_event}

Generate exactly 5 safety mechanisms for this safety goal."""


async def generate_mechanisms(
    safety_goal:     str,
    asil:            str,
    safe_state:      str,
    hazardous_event: str,
    item_name:       str,
) -> list[dict]:
    """
    Generate 5 safety mechanisms for a safety goal.
    Returns list of {"name": str, "description": str}.
    Raises on API error or malformed response.
    """
    prompt = MECHANISM_USER.format(
        item_name=item_name,
        safety_goal=safety_goal,
        asil=asil,
        safe_state=safe_state or "Not specified",
        hazardous_event=hazardous_event or "Not specified",
    )

    message = await client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=1000,
        system=MECHANISM_SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )

    raw = message.content[0].text.strip()

    try:
        mechanisms = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.error(f"[AI] Mechanism generation returned invalid JSON: {e}\nRaw: {raw}")
        raise ValueError(f"AI returned malformed JSON: {e}")

    if not isinstance(mechanisms, list):
        raise ValueError(f"AI returned unexpected type: {type(mechanisms)}")

    # Normalise and validate each entry
    result = []
    for m in mechanisms:
        if not isinstance(m, dict):
            continue
        name = (m.get("name") or "").strip()
        desc = (m.get("description") or "").strip()
        if not name:
            continue
        result.append({"name": name, "description": desc})

    if not result:
        raise ValueError("AI returned zero valid mechanisms")

    logger.info(f"[AI] Generated {len(result)} mechanisms for goal: {safety_goal[:60]}")
    return result


# ============================================================================
# FSR TEXT GENERATION
# ============================================================================

FSR_SYSTEM = """You are a functional safety engineer writing Functional Safety Requirements (FSRs) to ISO 26262.

An FSR must:
- Be written as a single, verifiable requirement statement
- Start with "The system shall..." or "The {item} shall..."
- Be unambiguous, testable, and implementation-neutral
- Reference the safety mechanism it implements
- Be consistent with the ASIL level (stricter language for higher ASIL)
- Not contain conjunctions (no "and/or" joining two requirements — split if needed)

Respond ONLY with the requirement text string. No JSON, no preamble, no explanation."""

FSR_USER = """Item: {item_name}
Safety Goal: {safety_goal}
ASIL: {asil}
Safe State: {safe_state}
Hazardous Event: {hazardous_event}
Safety Mechanism: {mechanism_name}
Mechanism Description: {mechanism_desc}

Write a single Functional Safety Requirement (FSR) that implements this safety mechanism in service of the safety goal."""


async def generate_fsr_text(
    safety_goal:     str,
    asil:            str,
    safe_state:      str,
    hazardous_event: str,
    mechanism_name:  str,
    mechanism_desc:  str,
    item_name:       str,
) -> str:
    """
    Generate a single FSR requirement text string.
    Raises on API error or empty response.
    """
    prompt = FSR_USER.format(
        item_name=item_name,
        safety_goal=safety_goal,
        asil=asil,
        safe_state=safe_state or "Not specified",
        hazardous_event=hazardous_event or "Not specified",
        mechanism_name=mechanism_name,
        mechanism_desc=mechanism_desc or "Not specified",
    )

    message = await client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=1000,
        system=FSR_SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )

    text = message.content[0].text.strip()

    if not text:
        raise ValueError("AI returned empty FSR text")

    logger.info(f"[AI] Generated FSR for mechanism: {mechanism_name[:60]}")
    return text