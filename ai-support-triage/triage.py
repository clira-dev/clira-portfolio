#!/usr/bin/env python3
"""AI support ticket triage.

Classifies and prioritizes support tickets/emails (category, urgency,
sentiment) and drafts a suggested reply using an LLM, with defensive JSON
parsing and schema validation.

Usage
-----
    export ANTHROPIC_API_KEY="sk-ant-..."   # optional; falls back to StubClient
    python triage.py sample_ticket.txt

Dependencies: anthropic SDK + Python standard library.
"""

from __future__ import annotations

import json
import os
import re
import sys
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"
DEFAULT_MODEL = "claude-opus-4-8"

VALID_CATEGORIES = frozenset(
    {
        "billing",
        "technical",
        "account",
        "feature_request",
        "onboarding",
        "security",
        "general",
    }
)

VALID_URGENCY = frozenset({"critical", "high", "medium", "low"})

VALID_SENTIMENT = frozenset(
    {
        "positive",
        "neutral",
        "negative",
        "frustrated",
        "angry",
    }
)

TRIAGE_SCHEMA: dict[str, Any] = {
    "category": None,
    "urgency": None,
    "sentiment": None,
    "priority_score": None,
    "summary": None,
    "key_issues": [],
    "suggested_reply": None,
    "routing": {
        "team": None,
        "sla_hours": None,
        "escalate": False,
    },
}

# Urgency → default SLA hours and routing team.
URGENCY_DEFAULTS: dict[str, dict[str, Any]] = {
    "critical": {"sla_hours": 1, "team": "on-call", "escalate": True},
    "high": {"sla_hours": 4, "team": "tier-2", "escalate": False},
    "medium": {"sla_hours": 24, "team": "tier-1", "escalate": False},
    "low": {"sla_hours": 72, "team": "tier-1", "escalate": False},
}

CATEGORY_TEAM_HINTS: dict[str, str] = {
    "billing": "billing",
    "technical": "engineering",
    "account": "customer-success",
    "feature_request": "product",
    "onboarding": "customer-success",
    "security": "security",
    "general": "tier-1",
}


# --------------------------------------------------------------------------- #
# LLM client interface
# --------------------------------------------------------------------------- #


class LLMClient(ABC):
    """Pluggable LLM backend for ticket triage."""

    @abstractmethod
    def complete(self, prompt: str) -> str:
        """Return the model's raw text response to *prompt*."""


class AnthropicClient(LLMClient):
    """Production client using the official Anthropic SDK."""

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        api_key: str | None = None,
    ) -> None:
        try:
            import anthropic
        except ImportError as exc:
            raise RuntimeError(
                "anthropic package is required for AnthropicClient; "
                "pip install anthropic"
            ) from exc

        key = api_key if api_key is not None else os.environ.get(ANTHROPIC_API_KEY_ENV)
        if not key:
            raise ValueError(
                f"{ANTHROPIC_API_KEY_ENV} is not set; cannot call Anthropic API."
            )

        self._client = anthropic.Anthropic(api_key=key)
        self._model = model

    def complete(self, prompt: str) -> str:
        message = self._client.messages.create(
            model=self._model,
            max_tokens=2048,
            messages=[{"role": "user", "content": prompt}],
        )
        parts: list[str] = []
        for block in message.content:
            if block.type == "text":
                parts.append(block.text)
        return "".join(parts)


STUB_SAMPLE_OUTPUT: dict[str, Any] = {
    "category": "billing",
    "urgency": "high",
    "sentiment": "frustrated",
    "priority_score": 82,
    "summary": (
        "Customer reports a duplicate $49.00 Pro plan renewal charge and "
        "requests an immediate refund after failing to reach support via chat."
    ),
    "key_issues": [
        "Duplicate $49.00 charge on March 18, 2025 (card ending 4421)",
        "In-app chat unanswered for over one hour",
        "Customer threatens bank dispute if unresolved today",
    ],
    "suggested_reply": (
        "Hi Alex,\n\n"
        "Thank you for reaching out, and I'm sorry for the duplicate charge and "
        "the delay getting help through chat — that's not the experience we want "
        "you to have.\n\n"
        "I've located workspace northwind-prod and invoice INV-CLIRA-9182. I'm "
        "escalating this to our billing team now to verify the duplicate "
        "$49.00 charge and process a refund for the extra payment. You should "
        "see confirmation within 4 business hours, and the refund typically "
        "posts to your card within 3–5 business days.\n\n"
        "Your subscription remains active and in good standing. If you don't "
        "hear back by end of day, reply to this thread and we'll prioritize it "
        "immediately.\n\n"
        "Best regards,\n"
        "Clira Support"
    ),
    "routing": {
        "team": "billing",
        "sla_hours": 4,
        "escalate": True,
    },
}

_STUB_MARKER = "SUP-2025-4421"


class StubClient(LLMClient):
    """Deterministic offline client for tests and demos without an API key."""

    def __init__(self, *, canned: dict[str, Any] | None = None) -> None:
        self._canned = canned if canned is not None else STUB_SAMPLE_OUTPUT.copy()
        self.calls: list[str] = []

    def complete(self, prompt: str) -> str:
        self.calls.append(prompt)
        if _STUB_MARKER in prompt:
            return json.dumps(self._canned)
        return json.dumps(
            {
                "category": "general",
                "urgency": "medium",
                "sentiment": "neutral",
                "priority_score": 50,
                "summary": "Support request received.",
                "key_issues": [],
                "suggested_reply": (
                    "Hi there,\n\nThank you for contacting support. "
                    "We're reviewing your message and will follow up shortly.\n\n"
                    "Best regards,\nClira Support"
                ),
                "routing": {
                    "team": "tier-1",
                    "sla_hours": 24,
                    "escalate": False,
                },
            }
        )


class MalformedThenFixedClient(LLMClient):
    """Test helper: first response is invalid; repair returns valid JSON."""

    def __init__(self, fixed_payload: dict[str, Any]) -> None:
        self._fixed = fixed_payload
        self.call_count = 0

    def complete(self, prompt: str) -> str:
        self.call_count += 1
        if "BROKEN TEXT" in prompt:
            return json.dumps(self._fixed)
        if self.call_count == 1:
            return "<<<not valid json>>>"
        return json.dumps(self._fixed)


# --------------------------------------------------------------------------- #
# Prompting
# --------------------------------------------------------------------------- #


def build_triage_prompt(text: str) -> str:
    """Build a strict JSON-only triage prompt for *text*."""
    categories = ", ".join(sorted(VALID_CATEGORIES))
    urgency_levels = ", ".join(sorted(VALID_URGENCY))
    sentiments = ", ".join(sorted(VALID_SENTIMENT))

    return f"""You are an expert support operations analyst. Analyze the support ticket or email below.

Return ONLY a single JSON object (no markdown fences, no commentary) with exactly these keys:
- category (one of: {categories})
- urgency (one of: {urgency_levels})
- sentiment (one of: {sentiments})
- priority_score (integer 0-100; higher = more urgent)
- summary (one concise sentence)
- key_issues (array of short strings listing distinct problems or requests)
- suggested_reply (professional draft reply to the customer, plain text with newlines)
- routing (object with: team string, sla_hours number, escalate boolean)

Use null only where a scalar field truly cannot be determined. key_issues may be an empty array.

TICKET TEXT:
---
{text.strip()}
---
"""


REPAIR_PROMPT_TEMPLATE = """The following text was supposed to be valid JSON but failed to parse.
Fix it and return ONLY the corrected JSON object (no markdown, no explanation).

BROKEN TEXT:
---
{broken}
---
"""


# --------------------------------------------------------------------------- #
# JSON parsing + repair
# --------------------------------------------------------------------------- #

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


def _strip_fences(raw: str) -> str:
    match = _FENCE_RE.search(raw)
    return match.group(1).strip() if match else raw.strip()


def _try_parse_json(raw: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _heuristic_repair(raw: str) -> str:
    text = _strip_fences(raw)
    text = re.sub(r",(\s*[}\]])", r"\1", text)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]
    return text


def parse_llm_json(
    raw: str,
    client: LLMClient,
    *,
    allow_repair: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Parse LLM output as JSON, optionally repairing once via the client."""
    cleaned = _strip_fences(raw)
    parsed = _try_parse_json(cleaned)
    if parsed is not None:
        return parsed, False

    repaired_locally = _heuristic_repair(raw)
    parsed = _try_parse_json(repaired_locally)
    if parsed is not None:
        return parsed, True

    if not allow_repair:
        return {}, True

    repair_prompt = REPAIR_PROMPT_TEMPLATE.format(broken=raw[:4000])
    repaired_raw = client.complete(repair_prompt)
    cleaned = _heuristic_repair(repaired_raw)
    parsed = _try_parse_json(cleaned)
    return (parsed if parsed is not None else {}), True


# --------------------------------------------------------------------------- #
# Normalization + validation
# --------------------------------------------------------------------------- #


def _coerce_int(value: Any, *, low: int, high: int, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return max(low, min(high, value))
    if isinstance(value, float):
        return max(low, min(high, int(round(value))))
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return max(low, min(high, int(text)))
    return default


def _normalize_enum(value: Any, valid: frozenset[str], default: str) -> str:
    if isinstance(value, str):
        lowered = value.strip().lower().replace(" ", "_").replace("-", "_")
        if lowered in valid:
            return lowered
    return default


def normalize_triage(raw: dict[str, Any]) -> dict[str, Any]:
    """Coerce types, fill missing keys, and apply routing defaults."""
    category = _normalize_enum(raw.get("category"), VALID_CATEGORIES, "general")
    urgency = _normalize_enum(raw.get("urgency"), VALID_URGENCY, "medium")
    sentiment = _normalize_enum(raw.get("sentiment"), VALID_SENTIMENT, "neutral")

    priority_score = _coerce_int(
        raw.get("priority_score"), low=0, high=100, default=50
    )

    summary_val = raw.get("summary")
    summary = (
        str(summary_val).strip()
        if summary_val not in (None, "")
        else "Support request received."
    )

    key_issues_raw = raw.get("key_issues")
    key_issues: list[str] = []
    if isinstance(key_issues_raw, list):
        for item in key_issues_raw:
            if item is None:
                continue
            text = str(item).strip()
            if text:
                key_issues.append(text)

    reply_val = raw.get("suggested_reply")
    suggested_reply = (
        str(reply_val).strip()
        if reply_val not in (None, "")
        else (
            "Hi there,\n\nThank you for contacting support. "
            "We're reviewing your message and will follow up shortly.\n\n"
            "Best regards,\nClira Support"
        )
    )

    routing_raw = raw.get("routing")
    routing_in: dict[str, Any] = routing_raw if isinstance(routing_raw, dict) else {}
    defaults = URGENCY_DEFAULTS.get(urgency, URGENCY_DEFAULTS["medium"])
    team_hint = CATEGORY_TEAM_HINTS.get(category, defaults["team"])

    team_val = routing_in.get("team")
    team = (
        str(team_val).strip()
        if team_val not in (None, "")
        else team_hint
    )

    sla = routing_in.get("sla_hours")
    sla_hours = (
        _coerce_int(sla, low=1, high=168, default=defaults["sla_hours"])
        if sla is not None
        else defaults["sla_hours"]
    )

    escalate_val = routing_in.get("escalate")
    escalate = (
        bool(escalate_val)
        if escalate_val is not None
        else bool(defaults["escalate"])
    )

    return {
        "category": category,
        "urgency": urgency,
        "sentiment": sentiment,
        "priority_score": priority_score,
        "summary": summary,
        "key_issues": key_issues,
        "suggested_reply": suggested_reply,
        "routing": {
            "team": team,
            "sla_hours": sla_hours,
            "escalate": escalate,
        },
    }


def validate_triage(data: dict[str, Any]) -> dict[str, Any]:
    """Validate triage output and return a summary block."""
    issues: list[str] = []
    warnings: list[str] = []

    if data.get("category") not in VALID_CATEGORIES:
        issues.append(f"invalid category: {data.get('category')!r}")

    if data.get("urgency") not in VALID_URGENCY:
        issues.append(f"invalid urgency: {data.get('urgency')!r}")

    if data.get("sentiment") not in VALID_SENTIMENT:
        issues.append(f"invalid sentiment: {data.get('sentiment')!r}")

    score = data.get("priority_score")
    if not isinstance(score, int) or score < 0 or score > 100:
        issues.append(f"priority_score out of range: {score!r}")

    if not data.get("summary"):
        warnings.append("summary is empty")

    if not data.get("key_issues"):
        warnings.append("no key_issues extracted")

    reply = data.get("suggested_reply") or ""
    if len(reply) < 40:
        warnings.append("suggested_reply is very short")

    routing = data.get("routing") or {}
    if not routing.get("team"):
        warnings.append("routing.team is missing")

    urgency = data.get("urgency")
    sla = routing.get("sla_hours")
    expected_sla = URGENCY_DEFAULTS.get(str(urgency), {}).get("sla_hours")
    if expected_sla is not None and sla is not None and sla > expected_sla * 2:
        warnings.append(
            f"sla_hours ({sla}) seems loose for urgency={urgency}"
        )

    fields_present = sum(
        1
        for k in ("category", "urgency", "sentiment", "summary", "suggested_reply")
        if data.get(k) not in (None, "")
    )

    return {
        "schema_valid": len(issues) == 0,
        "issues": issues,
        "warnings": warnings,
        "fields_present": fields_present,
        "fields_expected": 5,
    }


def compute_confidence(data: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
    """Derive a simple confidence score from completeness and validation."""
    fields_score = validation["fields_present"] / validation["fields_expected"]
    schema_score = 1.0 if validation["schema_valid"] else 0.4
    warning_penalty = min(0.3, 0.05 * len(validation.get("warnings", [])))
    overall = round(
        max(0.0, 0.55 * fields_score + 0.45 * schema_score - warning_penalty),
        3,
    )

    return {
        "overall": overall,
        "fields_score": round(fields_score, 3),
        "schema_score": round(schema_score, 3),
        "level": (
            "high" if overall >= 0.85
            else "medium" if overall >= 0.6
            else "low"
        ),
    }


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def default_client() -> LLMClient:
    """Return AnthropicClient when a key is set, otherwise StubClient."""
    if os.environ.get(ANTHROPIC_API_KEY_ENV):
        return AnthropicClient()
    return StubClient()


def triage_ticket(text: str, client: LLMClient | None = None) -> dict[str, Any]:
    """Classify, prioritize, and draft a reply for a support ticket.

    Builds a strict triage prompt, calls the LLM, parses and validates the
    JSON, and returns normalized output plus ``confidence`` and ``validation``
    blocks. Never raises on bad input — returns best-effort defaults.
    """
    if not text or not str(text).strip():
        empty = normalize_triage({})
        validation = validate_triage(empty)
        return {
            **empty,
            "confidence": compute_confidence(empty, validation),
            "validation": validation,
        }

    llm = client if client is not None else default_client()

    try:
        prompt = build_triage_prompt(text)
        raw_response = llm.complete(prompt)
        parsed, _repaired = parse_llm_json(raw_response, llm)
        normalized = normalize_triage(parsed)
    except Exception:
        normalized = normalize_triage({})

    validation = validate_triage(normalized)
    confidence = compute_confidence(normalized, validation)

    return {
        **normalized,
        "confidence": confidence,
        "validation": validation,
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(
            "usage: python triage.py <ticket.txt>\n"
            f"       set {ANTHROPIC_API_KEY_ENV} to use Claude ({DEFAULT_MODEL}); "
            "otherwise StubClient is used.",
            file=sys.stderr,
        )
        return 2 if args else 0

    path = Path(args[0])
    if not path.exists():
        print(f"error: file not found: {path}", file=sys.stderr)
        return 2

    text = path.read_text(encoding="utf-8")
    result = triage_ticket(text)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
