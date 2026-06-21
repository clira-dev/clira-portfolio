#!/usr/bin/env python3
"""AI meeting notes and action-item processor.

Turns raw meeting transcripts into structured summaries, decisions, and
action items (owner + due date) using an LLM, with defensive JSON parsing and
a human-readable markdown brief.

Usage
-----
    export ANTHROPIC_API_KEY="DEMO-PLACEHOLDER"   # optional; falls back to StubClient
    python meeting_notes.py sample_transcript.txt

Dependencies: anthropic SDK + Python standard library.
"""

from __future__ import annotations

import json
import os
import re
import sys
from abc import ABC, abstractmethod
from datetime import date
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"
DEFAULT_MODEL = "claude-opus-4-8"

VALID_PRIORITIES = frozenset({"critical", "high", "medium", "low"})

MEETING_SCHEMA: dict[str, Any] = {
    "meeting_title": None,
    "meeting_date": None,
    "duration_minutes": None,
    "attendees": [],
    "summary": None,
    "topics_discussed": [],
    "decisions": [],
    "action_items": [],
}

ACTION_ITEM_KEYS = ("task", "owner", "due", "priority")
DECISION_KEYS = ("text", "context")


# --------------------------------------------------------------------------- #
# LLM client interface
# --------------------------------------------------------------------------- #


class LLMClient(ABC):
    """Pluggable LLM backend for meeting-note extraction."""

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
            max_tokens=4096,
            messages=[{"role": "user", "content": prompt}],
        )
        parts: list[str] = []
        for block in message.content:
            if block.type == "text":
                parts.append(block.text)
        return "".join(parts)


_STUB_MARKER = "MTG-2025-0318-Q1-PLAN"

STUB_SAMPLE_OUTPUT: dict[str, Any] = {
    "meeting_title": "Q1 Product Planning — Mobile Onboarding",
    "meeting_date": "2025-03-18",
    "duration_minutes": 45,
    "attendees": [
        "Jordan Lee (Product)",
        "Samira Patel (Engineering)",
        "Chris Nguyen (Design)",
        "Taylor Brooks (Customer Success)",
    ],
    "summary": (
        "The team aligned on shipping a simplified mobile onboarding flow by "
        "April 15, 2025. Engineering will prototype the guided checklist first; "
        "design refreshes the welcome screens; CS will draft in-app tooltips "
        "from top support themes. Analytics events and a beta cohort of 50 "
        "accounts were agreed as launch gates."
    ),
    "topics_discussed": [
        "Mobile signup drop-off at step 2 (workspace creation)",
        "Guided checklist vs. video walkthrough",
        "Beta rollout criteria and success metrics",
        "Support themes driving tooltip copy",
    ],
    "decisions": [
        {
            "text": "Ship guided checklist onboarding for mobile web by April 15, 2025.",
            "context": "Video walkthrough deferred to Q2; checklist tested better in prior A/B.",
        },
        {
            "text": "Limit beta to 50 existing accounts with mobile-heavy usage.",
            "context": "Taylor proposed 200; team chose smaller cohort for faster feedback.",
        },
        {
            "text": "Require analytics events for each onboarding step before beta launch.",
            "context": "Samira blocked beta without funnel instrumentation.",
        },
    ],
    "action_items": [
        {
            "task": "Deliver clickable Figma prototype for the guided checklist flow",
            "owner": "Chris Nguyen",
            "due": "2025-03-25",
            "priority": "high",
        },
        {
            "task": "Spike technical approach for checklist state persistence on mobile web",
            "owner": "Samira Patel",
            "due": "2025-03-22",
            "priority": "high",
        },
        {
            "task": "Compile top 10 onboarding-related support tickets for tooltip copy",
            "owner": "Taylor Brooks",
            "due": "2025-03-20",
            "priority": "medium",
        },
        {
            "task": "Define funnel events and naming convention for onboarding analytics",
            "owner": "Jordan Lee",
            "due": "2025-03-21",
            "priority": "high",
        },
        {
            "task": "Identify 50 beta accounts from mobile usage report",
            "owner": "Taylor Brooks",
            "due": "2025-04-01",
            "priority": "medium",
        },
    ],
}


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
                "meeting_title": "Team Sync",
                "meeting_date": None,
                "duration_minutes": None,
                "attendees": [],
                "summary": "Meeting notes captured from transcript.",
                "topics_discussed": [],
                "decisions": [],
                "action_items": [],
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


def build_meeting_prompt(transcript: str) -> str:
    """Build a strict JSON-only meeting-notes prompt for *transcript*."""
    priorities = ", ".join(sorted(VALID_PRIORITIES))

    return f"""You are an expert executive assistant. Analyze the meeting transcript below.

Return ONLY a single JSON object (no markdown fences, no commentary) with exactly these keys:
- meeting_title (string)
- meeting_date (ISO date YYYY-MM-DD if known, else null)
- duration_minutes (integer or null)
- attendees (array of strings: "Name (Role)" format when possible)
- summary (2-4 sentence executive summary)
- topics_discussed (array of short topic strings)
- decisions (array of objects with: text string, context string or null)
- action_items (array of objects with: task string, owner string, due ISO date or null, priority one of: {priorities})

Extract every explicit commitment, assignment, and decision. Use null only where a field truly cannot be determined.

TRANSCRIPT:
---
{transcript.strip()}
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
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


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


def _coerce_int(value: Any, *, low: int, high: int) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return max(low, min(high, value))
    if isinstance(value, float):
        return max(low, min(high, int(round(value))))
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return max(low, min(high, int(text)))
    return None


def _normalize_priority(value: Any) -> str:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in VALID_PRIORITIES:
            return lowered
    return "medium"


def _normalize_date(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if _ISO_DATE_RE.match(text):
        return text
    return None


def _normalize_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if item is None:
            continue
        text = str(item).strip()
        if text:
            out.append(text)
    return out


def _normalize_decisions(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    out: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        text_val = item.get("text")
        text = str(text_val).strip() if text_val not in (None, "") else ""
        if not text:
            continue
        context_val = item.get("context")
        context = (
            str(context_val).strip()
            if context_val not in (None, "")
            else None
        )
        out.append({"text": text, "context": context})
    return out


def _normalize_action_items(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    out: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        task_val = item.get("task")
        task = str(task_val).strip() if task_val not in (None, "") else ""
        if not task:
            continue
        owner_val = item.get("owner")
        owner = (
            str(owner_val).strip()
            if owner_val not in (None, "")
            else "Unassigned"
        )
        due = _normalize_date(item.get("due"))
        priority = _normalize_priority(item.get("priority"))
        out.append(
            {
                "task": task,
                "owner": owner,
                "due": due,
                "priority": priority,
            }
        )
    return out


def normalize_meeting_notes(raw: dict[str, Any]) -> dict[str, Any]:
    """Coerce types, fill missing keys, and normalize nested lists."""
    title_val = raw.get("meeting_title")
    meeting_title = (
        str(title_val).strip()
        if title_val not in (None, "")
        else "Meeting Notes"
    )

    summary_val = raw.get("summary")
    summary = (
        str(summary_val).strip()
        if summary_val not in (None, "")
        else "No summary available."
    )

    return {
        "meeting_title": meeting_title,
        "meeting_date": _normalize_date(raw.get("meeting_date")),
        "duration_minutes": _coerce_int(
            raw.get("duration_minutes"), low=1, high=480
        ),
        "attendees": _normalize_string_list(raw.get("attendees")),
        "summary": summary,
        "topics_discussed": _normalize_string_list(raw.get("topics_discussed")),
        "decisions": _normalize_decisions(raw.get("decisions")),
        "action_items": _normalize_action_items(raw.get("action_items")),
    }


def validate_meeting_notes(data: dict[str, Any]) -> dict[str, Any]:
    """Validate meeting output and return a summary block."""
    issues: list[str] = []
    warnings: list[str] = []

    if not data.get("meeting_title"):
        warnings.append("meeting_title is empty")

    if not data.get("summary") or len(data.get("summary", "")) < 20:
        warnings.append("summary is very short")

    if not data.get("attendees"):
        warnings.append("no attendees listed")

    decisions = data.get("decisions") or []
    if not decisions:
        warnings.append("no decisions extracted")

    action_items = data.get("action_items") or []
    if not action_items:
        warnings.append("no action_items extracted")
    else:
        for idx, item in enumerate(action_items):
            if not item.get("owner") or item.get("owner") == "Unassigned":
                warnings.append(f"action_items[{idx}].owner is unassigned")
            if not item.get("due"):
                warnings.append(f"action_items[{idx}].due is missing")
            prio = item.get("priority")
            if prio not in VALID_PRIORITIES:
                issues.append(f"action_items[{idx}].invalid priority: {prio!r}")

    meeting_date = data.get("meeting_date")
    if meeting_date and not _ISO_DATE_RE.match(str(meeting_date)):
        issues.append(f"invalid meeting_date: {meeting_date!r}")

    fields_present = sum(
        1
        for k in ("meeting_title", "summary", "decisions", "action_items")
        if data.get(k) not in (None, "", [])
    )

    return {
        "schema_valid": len(issues) == 0,
        "issues": issues,
        "warnings": warnings,
        "fields_present": fields_present,
        "fields_expected": 4,
        "action_item_count": len(action_items),
        "decision_count": len(decisions),
    }


def compute_confidence(data: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
    """Derive a simple confidence score from completeness and validation."""
    fields_score = validation["fields_present"] / validation["fields_expected"]
    schema_score = 1.0 if validation["schema_valid"] else 0.4
    action_bonus = min(0.15, 0.03 * validation.get("action_item_count", 0))
    warning_penalty = min(0.3, 0.05 * len(validation.get("warnings", [])))
    overall = round(
        max(
            0.0,
            0.5 * fields_score + 0.35 * schema_score + action_bonus - warning_penalty,
        ),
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
# Markdown brief
# --------------------------------------------------------------------------- #


def render_markdown_brief(data: dict[str, Any]) -> str:
    """Render a human-readable meeting brief from normalized meeting data."""
    title = data.get("meeting_title") or "Meeting Notes"
    lines: list[str] = [f"# Meeting Brief: {title}", ""]

    meta: list[str] = []
    if data.get("meeting_date"):
        meta.append(f"**Date:** {data['meeting_date']}")
    if data.get("duration_minutes"):
        meta.append(f"**Duration:** {data['duration_minutes']} min")
    attendees = data.get("attendees") or []
    if attendees:
        meta.append(f"**Attendees:** {', '.join(attendees)}")
    if meta:
        lines.append(" | ".join(meta))
        lines.append("")

    lines.extend(["## Summary", "", data.get("summary") or "", ""])

    topics = data.get("topics_discussed") or []
    if topics:
        lines.extend(["## Topics Discussed", ""])
        for topic in topics:
            lines.append(f"- {topic}")
        lines.append("")

    decisions = data.get("decisions") or []
    if decisions:
        lines.extend(["## Decisions", ""])
        for idx, decision in enumerate(decisions, start=1):
            lines.append(f"{idx}. **{decision['text']}**")
            if decision.get("context"):
                lines.append(f"   _{decision['context']}_")
        lines.append("")

    action_items = data.get("action_items") or []
    if action_items:
        lines.extend(
            [
                "## Action Items",
                "",
                "| Task | Owner | Due | Priority |",
                "| --- | --- | --- | --- |",
            ]
        )
        for item in action_items:
            due = item.get("due") or "—"
            lines.append(
                f"| {item['task']} | {item['owner']} | {due} | {item['priority']} |"
            )
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append(
        f"_Generated {date.today().isoformat()} — Clira meeting notes processor._"
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def default_client() -> LLMClient:
    """Return AnthropicClient when a key is set, otherwise StubClient."""
    if os.environ.get(ANTHROPIC_API_KEY_ENV):
        return AnthropicClient()
    return StubClient()


def process_meeting(
    transcript: str,
    client: LLMClient | None = None,
) -> dict[str, Any]:
    """Extract summary, decisions, and action items from a meeting transcript.

    Returns normalized JSON fields plus ``confidence`` and ``validation`` blocks.
    Never raises on bad input — returns best-effort defaults.
    """
    if not transcript or not str(transcript).strip():
        empty = normalize_meeting_notes({})
        validation = validate_meeting_notes(empty)
        return {
            **empty,
            "confidence": compute_confidence(empty, validation),
            "validation": validation,
        }

    llm = client if client is not None else default_client()

    try:
        prompt = build_meeting_prompt(transcript)
        raw_response = llm.complete(prompt)
        parsed, _repaired = parse_llm_json(raw_response, llm)
        normalized = normalize_meeting_notes(parsed)
    except Exception:
        normalized = normalize_meeting_notes({})

    validation = validate_meeting_notes(normalized)
    confidence = compute_confidence(normalized, validation)

    return {
        **normalized,
        "confidence": confidence,
        "validation": validation,
    }


def process_meeting_with_brief(
    transcript: str,
    client: LLMClient | None = None,
) -> tuple[dict[str, Any], str]:
    """Process transcript and return (structured JSON dict, markdown brief)."""
    result = process_meeting(transcript, client=client)
    brief = render_markdown_brief(result)
    return result, brief


def write_outputs(
    result: dict[str, Any],
    brief: str,
    output_dir: Path,
    *,
    json_name: str = "sample_output.json",
    brief_name: str = "sample_brief.md",
) -> tuple[Path, Path]:
    """Write JSON and markdown brief to *output_dir*."""
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / json_name
    brief_path = output_dir / brief_name

    json_path.write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    brief_path.write_text(brief, encoding="utf-8")
    return json_path, brief_path


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(
            "usage: python meeting_notes.py <transcript.txt> [--output-dir DIR]\n"
            f"       set {ANTHROPIC_API_KEY_ENV} to use Claude ({DEFAULT_MODEL}); "
            "otherwise StubClient is used.",
            file=sys.stderr,
        )
        return 2 if args else 0

    path = Path(args[0])
    if not path.exists():
        print(f"error: file not found: {path}", file=sys.stderr)
        return 2

    output_dir: Path | None = None
    if "--output-dir" in args:
        idx = args.index("--output-dir")
        if idx + 1 >= len(args):
            print("error: --output-dir requires a path", file=sys.stderr)
            return 2
        output_dir = Path(args[idx + 1])

    transcript = path.read_text(encoding="utf-8")
    result, brief = process_meeting_with_brief(transcript)

    if output_dir is not None:
        json_path, brief_path = write_outputs(result, brief, output_dir)
        print(f"wrote {json_path}", file=sys.stderr)
        print(f"wrote {brief_path}", file=sys.stderr)

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
