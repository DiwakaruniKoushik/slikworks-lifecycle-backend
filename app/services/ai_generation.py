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

MECHANISM_SYSTEM = """You are a senior functional safety engineer working to ISO 26262.

Your task is to generate safety mechanisms for a given safety goal. A safety mechanism is a technical or process measure implemented in the system to detect, control, or mitigate a fault such that the safety goal is not violated.

Each mechanism must address one or more of the following strategies:
- Fault avoidance
- Fault detection and transition to a safe state within the FTTI
- Fault tolerance (e.g. redundancy, diverse implementation)
- Degraded operation / limp-home mode
- Driver warning to reduce exposure or increase controllability
- Emergency operation when safe state cannot be reached in time
- Arbitration of conflicting control requests

ASIL tiering rules:
- ASIL A: Basic fault detection and single-channel monitoring acceptable
- ASIL B: Diagnostic coverage required; consider dual-channel or cross-checking
- ASIL C: High diagnostic coverage; hardware or software redundancy expected
- ASIL D: Redundant, diverse, and independently monitored mechanisms required; no single point of failure acceptable

Rules:
- Each mechanism must be directly traceable to the safety goal and ASIL
- Do not suggest QM-level measures for ASIL B/C/D goals
- Mechanisms must be solution-agnostic (no vendor names, no specific chips or libraries)
- If the FTTI is provided, at least one mechanism must address how the fault is detected and handled within that interval
- Each mechanism name must be concise (<=10 words); description must be specific enough to derive requirements from
- If an architecture diagram is provided, reference specific architectural elements (ECUs, modules, channels, interfaces) in the mechanism descriptions where applicable — this improves traceability to the system design
- If engineer assumptions or constraints are provided, treat them as binding guidance. Prioritise mechanisms that align with those assumptions and avoid approaches that contradict them.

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
FTTI: {ftti}

Generate between 1 and 5 safety mechanisms. Prefer quality over quantity. Only include mechanisms that are substantively different from each other and directly traceable to the safety goal."""

MECHANISM_USER_WITH_DIAGRAM = """Item: {item_name}
Safety Goal: {safety_goal}
ASIL: {asil}
Safe State: {safe_state}
Hazardous Event: {hazardous_event}
FTTI: {ftti}

The architecture diagram above shows the system architecture. Where applicable, reference specific architectural elements (ECUs, modules, channels, buses, interfaces) in the mechanism descriptions to improve traceability.

Generate between 1 and 5 safety mechanisms. Prefer quality over quantity. Only include mechanisms that are substantively different from each other and directly traceable to the safety goal."""

CONTEXT_SECTION = """
Engineer Assumptions / Constraints:
{generation_context}

Take these assumptions into account when selecting and describing mechanisms. Avoid approaches that contradict them."""


async def generate_mechanisms(
    safety_goal:               str,
    asil:                      str,
    safe_state:                str,
    hazardous_event:           str,
    item_name:                 str,
    ftti:                      str = "Not specified",
    arch_diagram_b64:          str | None = None,
    arch_diagram_media_type:   str = "image/png",
    generation_context:        str | None = None,
) -> list[dict]:
    """
    Generate safety mechanisms for a safety goal.
    If arch_diagram_b64 is provided the call is multimodal — the image is sent
    alongside the prompt so Claude can reference architectural elements.
    If generation_context is provided it is appended to the user prompt as a
    binding constraints section (kept out of the system prompt for cacheability).
    Returns list of {"name": str, "description": str}.
    """
    template = MECHANISM_USER_WITH_DIAGRAM if arch_diagram_b64 else MECHANISM_USER
    text_prompt = template.format(
        item_name=item_name,
        safety_goal=safety_goal,
        asil=asil,
        safe_state=safe_state or "Not specified",
        hazardous_event=hazardous_event or "Not specified",
        ftti=ftti or "Not specified",
    )

    # Append engineer context to user prompt (not system — keeps system cacheable)
    if generation_context and generation_context.strip():
        text_prompt += CONTEXT_SECTION.format(
            generation_context=generation_context.strip()
        )

    if arch_diagram_b64:
        # Strip data-URL prefix if present (e.g. "data:image/png;base64,...")
        b64_data = arch_diagram_b64
        if "," in b64_data:
            b64_data = b64_data.split(",", 1)[1]

        content: list = [
            {
                "type": "image",
                "source": {
                    "type":       "base64",
                    "media_type": arch_diagram_media_type,
                    "data":       b64_data,
                },
            },
            {"type": "text", "text": text_prompt},
        ]
    else:
        content = text_prompt  # type: ignore[assignment]

    message = await client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=1000,
        system=MECHANISM_SYSTEM,
        messages=[{"role": "user", "content": content}],
    )

    raw = message.content[0].text.strip()

    # Strip markdown fences defensively
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
        raw = raw.strip()

    try:
        mechanisms = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.error(f"[AI] Mechanism generation returned invalid JSON: {e}\nRaw: {raw}")
        raise ValueError(f"AI returned malformed JSON: {e}")

    if not isinstance(mechanisms, list):
        raise ValueError(f"AI returned unexpected type: {type(mechanisms)}")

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

    logger.info(
        f"[AI] Generated {len(result)} mechanisms for goal: {safety_goal[:60]}"
        + (" (with arch diagram)" if arch_diagram_b64 else "")
        + (" (with context)" if generation_context else "")
    )
    return result


# ============================================================================
# FSR GENERATION
# ============================================================================

FSR_SYSTEM = """You are a senior functional safety engineer writing Functional Safety Requirements (FSRs) to ISO 26262.

You will be given a single safety mechanism. Your task is to generate all FSRs needed to fully specify that mechanism. You decide how many FSRs are needed based on the complexity of the mechanism — a simple mechanism may need 1, a complex one may need 4 or more.

Each FSR must:
- Start with "The system shall..." or "The {item} shall..."
- Be atomic — one requirement, one verifiable condition
- Be unambiguous — only one valid interpretation
- Be testable — a pass/fail criterion must be derivable
- Be implementation-neutral — no vendor names, no specific hardware
- Reference the safety mechanism it implements (by name)
- Be free of conjunctions — never join two obligations with "and" or "or"; split into separate requirements
- Be consistent with the ASIL level:
  - ASIL A: "shall detect"
  - ASIL B: "shall detect and report within [interval]"
  - ASIL C: "shall detect, report, and transition to safe state within [interval]"
  - ASIL D: "shall independently detect, report, and transition to safe state within [interval] via a channel independent of the primary path"

Coverage guidance — your FSRs should collectively cover:
- Detection: how the fault is detected
- Reaction: what the system does when the fault is detected
- Timing: the fault handling time interval (derived from FTTI if provided)
- Safe state: how and when the safe state is reached
- Notification: any driver warning obligations
- Boundary conditions: behaviour at startup, shutdown, or degraded mode if relevant

Respond ONLY with a valid JSON array of requirement strings. No preamble, no markdown, no explanation.
Format:
["The system shall...", "The system shall...", ...]"""

FSR_USER = """Item: {item_name}
Safety Goal: {safety_goal}
ASIL: {asil}
Safe State: {safe_state}
Hazardous Event: {hazardous_event}
Safety Mechanism: {mechanism_name}
Mechanism Description: {mechanism_desc}
FTTI: {ftti}

Write all FSRs needed to fully implement this safety mechanism in service of the safety goal. You decide the count based on mechanism complexity."""


async def generate_fsrs(
    safety_goal:     str,
    asil:            str,
    safe_state:      str,
    hazardous_event: str,
    mechanism_name:  str,
    mechanism_desc:  str,
    item_name:       str,
    ftti:            str = "Not specified",
) -> list[str]:
    """
    Generate one or more FSR requirement strings for a single safety mechanism.
    Returns list[str] — each string is one atomic FSR.
    """
    prompt = FSR_USER.format(
        item_name=item_name,
        safety_goal=safety_goal,
        asil=asil,
        safe_state=safe_state or "Not specified",
        hazardous_event=hazardous_event or "Not specified",
        mechanism_name=mechanism_name,
        mechanism_desc=mechanism_desc or "Not specified",
        ftti=ftti or "Not specified",
    )

    message = await client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=2000,
        system=FSR_SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )

    raw = message.content[0].text.strip()

    # Strip markdown fences defensively
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
        raw = raw.strip()

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.error(f"[AI] FSR generation returned invalid JSON: {e}\nRaw: {raw}")
        raise ValueError(f"AI returned malformed JSON: {e}")

    if not isinstance(parsed, list):
        raise ValueError(f"AI returned unexpected type: {type(parsed)}")

    result = []
    for item in parsed:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if not text:
            continue
        result.append(text)

    if not result:
        raise ValueError("AI returned zero valid FSR strings")

    logger.info(f"[AI] Generated {len(result)} FSRs for mechanism: {mechanism_name[:60]}")
    return result