"""Tests for the AI meeting notes and action-item processor.

Run with:  pytest -q

All tests use StubClient or small test doubles — no API key or network required.
"""

from __future__ import annotations

import json

import pytest

from meeting_notes import (
    STUB_SAMPLE_OUTPUT,
    MalformedThenFixedClient,
    StubClient,
    build_meeting_prompt,
    normalize_meeting_notes,
    parse_llm_json,
    process_meeting,
    process_meeting_with_brief,
    render_markdown_brief,
    validate_meeting_notes,
)


SAMPLE_TRANSCRIPT_PATH = "sample_transcript.txt"


@pytest.fixture
def sample_text() -> str:
    with open(SAMPLE_TRANSCRIPT_PATH, encoding="utf-8") as f:
        return f.read()


# --------------------------------------------------------------------------- #
# Summary structure + extraction (StubClient)
# --------------------------------------------------------------------------- #


def test_process_sample_transcript_summary_structure(sample_text):
    result = process_meeting(sample_text, client=StubClient())

    assert result["meeting_title"] == "Q1 Product Planning — Mobile Onboarding"
    assert result["meeting_date"] == "2025-03-18"
    assert result["duration_minutes"] == 45
    assert len(result["attendees"]) == 4
    assert "Jordan Lee" in result["attendees"][0]
    assert len(result["summary"]) > 50
    assert "April 15" in result["summary"] or "onboarding" in result["summary"].lower()


def test_process_sample_transcript_topics(sample_text):
    result = process_meeting(sample_text, client=StubClient())

    assert len(result["topics_discussed"]) >= 3
    assert any("onboarding" in t.lower() or "mobile" in t.lower() for t in result["topics_discussed"])


def test_process_sample_transcript_decisions(sample_text):
    result = process_meeting(sample_text, client=StubClient())

    assert len(result["decisions"]) == 3
    texts = [d["text"] for d in result["decisions"]]
    assert any("checklist" in t.lower() for t in texts)
    assert any("beta" in t.lower() or "50" in t for t in texts)
    assert any("analytics" in t.lower() for t in texts)


def test_process_sample_transcript_action_items(sample_text):
    result = process_meeting(sample_text, client=StubClient())

    items = result["action_items"]
    assert len(items) == 5

    owners = {item["owner"] for item in items}
    assert "Chris Nguyen" in owners
    assert "Samira Patel" in owners
    assert "Taylor Brooks" in owners
    assert "Jordan Lee" in owners

    chris_task = next(i for i in items if i["owner"] == "Chris Nguyen")
    assert chris_task["due"] == "2025-03-25"
    assert chris_task["priority"] == "high"
    assert "figma" in chris_task["task"].lower() or "prototype" in chris_task["task"].lower()

    samira_task = next(i for i in items if i["owner"] == "Samira Patel")
    assert samira_task["due"] == "2025-03-22"

    taylor_tasks = [i for i in items if i["owner"] == "Taylor Brooks"]
    assert len(taylor_tasks) == 2
    dues = {t["due"] for t in taylor_tasks}
    assert "2025-03-20" in dues
    assert "2025-04-01" in dues


def test_process_includes_confidence_and_validation(sample_text):
    result = process_meeting(sample_text, client=StubClient())

    assert "confidence" in result
    assert "validation" in result
    assert result["confidence"]["level"] in ("high", "medium", "low")
    assert result["validation"]["schema_valid"] is True
    assert result["validation"]["action_item_count"] == 5
    assert result["validation"]["decision_count"] == 3


def test_build_meeting_prompt_includes_transcript(sample_text):
    prompt = build_meeting_prompt(sample_text)
    assert "MTG-2025-0318-Q1-PLAN" in prompt
    assert "action_items" in prompt
    assert "decisions" in prompt


# --------------------------------------------------------------------------- #
# Markdown brief
# --------------------------------------------------------------------------- #


def test_render_markdown_brief_structure(sample_text):
    result, brief = process_meeting_with_brief(sample_text, client=StubClient())

    assert brief.startswith("# Meeting Brief:")
    assert "## Summary" in brief
    assert "## Decisions" in brief
    assert "## Action Items" in brief
    assert "| Task | Owner | Due | Priority |" in brief
    assert "Chris Nguyen" in brief
    assert "2025-03-25" in brief
    assert result["meeting_title"] in brief


def test_markdown_brief_lists_all_action_items(sample_text):
    _, brief = process_meeting_with_brief(sample_text, client=StubClient())

    for task_fragment in ("Figma", "spike", "support tickets", "funnel events", "beta"):
        assert task_fragment.lower() in brief.lower() or "analytics" in brief.lower()


# --------------------------------------------------------------------------- #
# Validation logic
# --------------------------------------------------------------------------- #


def test_validation_passes_for_stub_output():
    data = normalize_meeting_notes(STUB_SAMPLE_OUTPUT.copy())
    validation = validate_meeting_notes(data)

    assert validation["schema_valid"] is True
    assert validation["issues"] == []
    assert validation["action_item_count"] == 5


def test_normalize_applies_defaults_for_missing_owner():
    raw = {
        "action_items": [{"task": "Follow up on budget", "owner": None, "due": "2025-04-01"}],
    }
    data = normalize_meeting_notes(raw)

    assert data["action_items"][0]["owner"] == "Unassigned"
    assert data["action_items"][0]["priority"] == "medium"


def test_normalize_coerces_invalid_priority():
    raw = {
        "action_items": [
            {
                "task": "Ship feature",
                "owner": "Alex",
                "due": "2025-04-01",
                "priority": "urgent-not-valid",
            }
        ],
    }
    data = normalize_meeting_notes(raw)
    assert data["action_items"][0]["priority"] == "medium"


# --------------------------------------------------------------------------- #
# Malformed JSON repair
# --------------------------------------------------------------------------- #


def test_parse_llm_json_heuristic_repair_trailing_comma():
    client = StubClient()
    raw = '{"meeting_title": "Sync", "summary": "Done",}'

    parsed, repaired = parse_llm_json(raw, client, allow_repair=False)

    assert repaired is True
    assert parsed["meeting_title"] == "Sync"


def test_parse_llm_json_retries_via_client_on_hard_failure():
    fixed = {
        "meeting_title": "Standup",
        "meeting_date": "2025-03-18",
        "summary": "Quick sync.",
        "decisions": [],
        "action_items": [
            {
                "task": "Send notes",
                "owner": "Pat",
                "due": "2025-03-19",
                "priority": "low",
            }
        ],
    }
    client = MalformedThenFixedClient(fixed)

    parsed, repaired = parse_llm_json("not json at all", client)

    assert repaired is True
    assert client.call_count == 1
    assert parsed["meeting_title"] == "Standup"


def test_malformed_then_fixed_client_end_to_end():
    fixed = {
        "meeting_title": "Retro",
        "summary": "Sprint retro notes.",
        "decisions": [{"text": "Try pair programming", "context": None}],
        "action_items": [
            {
                "task": "Schedule pairs",
                "owner": "Lee",
                "due": "2025-03-20",
                "priority": "medium",
            }
        ],
    }
    client = MalformedThenFixedClient(fixed)
    result = process_meeting("transcript MTG-TEST retro", client=client)

    assert result["meeting_title"] == "Retro"
    assert client.call_count >= 2


# --------------------------------------------------------------------------- #
# Defensive behavior
# --------------------------------------------------------------------------- #


def test_empty_input_never_crashes():
    result = process_meeting("", client=StubClient())

    assert result["meeting_title"] == "Meeting Notes"
    assert result["action_items"] == []
    assert "confidence" in result


def test_whitespace_only_input_never_crashes():
    result = process_meeting("   \n\t  ", client=StubClient())

    assert result["decisions"] == []
    assert result["validation"]["fields_present"] >= 1


def test_stub_client_generic_fallback():
    client = StubClient()
    result = process_meeting("short sync without marker", client=client)

    assert result["meeting_title"] == "Team Sync"
    assert result["action_items"] == []
    assert len(client.calls) == 1


def test_stub_output_is_valid_json():
    client = StubClient()
    raw = client.complete(build_meeting_prompt("MTG-2025-0318-Q1-PLAN"))
    parsed = json.loads(raw)
    assert parsed["action_items"]
    assert parsed["decisions"]
