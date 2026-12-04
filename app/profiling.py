"""Per-turn LLM extraction of node/capability hints from user free text.

Design:
    The LLM maps free text to controlled-vocabulary codes. Every extracted
    code is validated against the real seeded vocabulary BEFORE being applied.
    Unknown or invented codes are dropped and logged. If extraction fails
    entirely, an empty result is returned — the recommendation still runs.

Fail-closed invariant:
    No code outside KNOWN_NODE_CODES or KNOWN_CAPABILITY_CODES ever enters
    a UserContext via this path.

Prompt hygiene (AGENTS.md invariant 4):
    The known vocabulary is in the system message (fixed instructions).
    The user's message is in the user-role message as data.
"""

from __future__ import annotations

import logging
from typing import TypedDict

from app.llm import LLMMessage, LLMProvider, parse_json_reply

logger = logging.getLogger(__name__)

# Controlled vocabularies — must match alembic/versions/0002_seed_vocab.py
KNOWN_NODE_CODES: frozenset[str] = frozenset({"DSO", "TSO", "EV", "RES", "BUILD", "H2", "IND", "DHN"})
KNOWN_CAPABILITY_CODES: frozenset[str] = frozenset(
    {
        "MONITORING_ANOMALY",
        "PREDICTIVE_PRESCRIPTIVE",
        "OPTIMIZATION_DECISION",
        "AUTOMATION_CONTROL",
        "DATA_INTEGRATION",
        "REGULATORY_COMPLIANCE",
        "UI_VISUALIZATION",
    }
)

_EXTRACT_SYSTEM = (
    "You are a structured classifier for the EnerTEF energy AI service catalogue. "
    "Given the user's message, identify which energy sector node and service "
    "capabilities are relevant.\n\n"
    "Respond ONLY with valid JSON on a single line:\n"
    '{"node_code": "<code or null>", "capability_codes": ["<code>", ...]}\n\n'
    "Use ONLY codes from the lists below. "
    "If nothing clearly matches, use null or [].\n"
    "Do NOT invent codes outside these lists.\n\n"
    f"NODE CODES: {', '.join(sorted(KNOWN_NODE_CODES))}\n"
    f"CAPABILITY CODES: {', '.join(sorted(KNOWN_CAPABILITY_CODES))}"
)


class Hints(TypedDict):
    node_code: str | None
    capability_codes: list[str]


def extract_context(message: str, provider: LLMProvider) -> Hints:
    """Extract node/capability hints from user text via the LLM.

    Returns a dict with keys ``node_code`` (str | None) and
    ``capability_codes`` (list[str]). All returned codes are guaranteed to
    be in the known vocabularies. Fails closed on any error.
    """
    messages = [
        LLMMessage(role="system", content=_EXTRACT_SYSTEM),
        LLMMessage(role="user", content=f"User's message:\n{message}"),
    ]
    try:
        response = provider.complete(messages, temperature=0.0, max_tokens=128)
        data = parse_json_reply(response.text)
    except Exception:
        logger.debug("Context extraction failed; using empty hints", exc_info=True)
        return {"node_code": None, "capability_codes": []}
    if not isinstance(data, dict):
        logger.debug("Extractor reply is not a JSON object; using empty hints")
        return {"node_code": None, "capability_codes": []}

    raw_node = data.get("node_code")
    raw_caps = data.get("capability_codes") or []

    if raw_node and raw_node not in KNOWN_NODE_CODES:
        logger.debug("Extractor returned unknown node_code %r — dropped", raw_node)
        raw_node = None

    validated_caps: list[str] = []
    for code in raw_caps:
        if code in KNOWN_CAPABILITY_CODES:
            validated_caps.append(code)
        else:
            logger.debug("Extractor returned unknown capability_code %r — dropped", code)

    return {"node_code": raw_node or None, "capability_codes": validated_caps}


def merge_extraction(
    existing_node: str | None,
    existing_caps: list[str],
    extracted: Hints,
) -> tuple[str | None, list[str]]:
    """Merge extracted hints into the existing context.

    node_code: new value overrides the existing one; null keeps the existing.
    capability_codes: accumulate across turns (union, insertion order).
    """
    new_node = extracted.get("node_code") or existing_node
    new_caps = list(existing_caps)
    for cap in extracted["capability_codes"]:
        if cap not in new_caps:
            new_caps.append(cap)
    return new_node, new_caps
