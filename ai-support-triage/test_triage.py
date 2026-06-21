"""Tests for the AI support ticket triage tool.

Run with:  pytest -q

All tests use StubClient or small test doubles — no API key or network required.
"""

from __future__ import annotations

import pytest

from triage import (
    MalformedThenFixedClient,
    STUB_SAMPLE_OUTPUT,
    StubClient,
    build_triage_prompt,
    normalize_triage,
    parse_llm_json,
    triage_ticket,
    validate_triage,
)


SAMPLE_TICKET_PATH = "sample_ticket.txt"


@pytest.fixture
def sample_text() -> str:
    with open(SAMPLE_TICKET_PATH, encoding="utf-8") as f:
        return f.read()


# --------------------------------------------------------------------------- #
# Classification + prioritization (StubClient)
# --------------------------------------------------------------------------- #


def test_triage_sample_ticket_classification(sample_text):
    result = triage_ticket(sample_text, client=StubClient())

    assert result["category"] == "billing"
    assert result["urgency"] == "high"
    assert result["sentiment"] == "frustrated"
    assert result["priority_score"] == 82


def test_triage_sample_ticket_key_issues(sample_text):
    result = triage_ticket(sample_text, client=StubClient())

    assert len(result["key_issues"]) == 3
    assert any("duplicate" in issue.lower() for issue in result["key_issues"])
    assert any("chat" in issue.lower() for issue in result["key_issues"])


def test_triage_sample_ticket_suggested_reply(sample_text):
    result = triage_ticket(sample_text, client=StubClient())

    reply = result["suggested_reply"]
    assert "Alex" in reply
    assert "refund" in reply.lower()
    assert "northwind-prod" in reply


def test_triage_sample_ticket_routing(sample_text):
    result = triage_ticket(sample_text, client=StubClient())

    routing = result["routing"]
    assert routing["team"] == "billing"
    assert routing["sla_hours"] == 4
    assert routing["escalate"] is True


def test_triage_includes_confidence_and_validation(sample_text):
    result = triage_ticket(sample_text, client=StubClient())

    assert "confidence" in result
    assert "validation" in result
    assert result["confidence"]["level"] in ("high", "medium", "low")
    assert result["validation"]["schema_valid"] is True


def test_build_triage_prompt_includes_ticket(sample_text):
    prompt = build_triage_prompt(sample_text)
    assert "SUP-2025-4421" in prompt
    assert "category" in prompt
    assert "suggested_reply" in prompt


# --------------------------------------------------------------------------- #
# Validation logic
# --------------------------------------------------------------------------- #


def test_validation_passes_for_stub_output():
    data = normalize_triage(STUB_SAMPLE_OUTPUT.copy())
    validation = validate_triage(data)

    assert validation["schema_valid"] is True
    assert validation["issues"] == []


def test_validation_flags_invalid_category():
    bad = STUB_SAMPLE_OUTPUT.copy()
    bad["category"] = "not_a_real_category"
    data = normalize_triage(bad)

    assert data["category"] == "general"
    validation = validate_triage(
        {**data, "category": "not_a_real_category"}
    )
    assert validation["schema_valid"] is False


def test_normalize_applies_urgency_defaults():
    data = normalize_triage({"urgency": "critical", "category": "technical"})

    assert data["urgency"] == "critical"
    assert data["routing"]["sla_hours"] == 1
    assert data["routing"]["escalate"] is True
    assert data["routing"]["team"] == "engineering"


# --------------------------------------------------------------------------- #
# Malformed JSON repair
# --------------------------------------------------------------------------- #


def test_parse_llm_json_heuristic_repair_trailing_comma():
    client = StubClient()
    raw = '{"category": "billing", "urgency": "high",}'

    parsed, repaired = parse_llm_json(raw, client, allow_repair=False)

    assert repaired is True
    assert parsed["category"] == "billing"
    assert parsed["urgency"] == "high"


def test_parse_llm_json_retries_via_client_on_hard_failure():
    fixed = {
        "category": "general",
        "urgency": "low",
        "sentiment": "neutral",
        "priority_score": 20,
        "summary": "Test ticket",
        "key_issues": [],
        "suggested_reply": "Thanks for writing in.",
        "routing": {"team": "tier-1", "sla_hours": 72, "escalate": False},
    }
    client = MalformedThenFixedClient(fixed)

    parsed, repaired = parse_llm_json("not json at all", client)

    assert repaired is True
    assert client.call_count == 1
    assert parsed["category"] == "general"


def test_malformed_then_fixed_client_end_to_end():
    fixed = {
        "category": "account",
        "urgency": "medium",
        "sentiment": "neutral",
        "priority_score": 45,
        "summary": "Password reset request",
        "key_issues": ["Cannot log in"],
        "suggested_reply": "We sent a reset link.",
        "routing": {"team": "customer-success", "sla_hours": 24, "escalate": False},
    }
    client = MalformedThenFixedClient(fixed)
    result = triage_ticket("ticket SUP-TEST about login", client=client)

    assert result["category"] == "account"
    assert client.call_count >= 2


# --------------------------------------------------------------------------- #
# Defensive behavior
# --------------------------------------------------------------------------- #


def test_empty_input_never_crashes():
    result = triage_ticket("", client=StubClient())

    assert result["category"] == "general"
    assert result["key_issues"] == []
    assert "confidence" in result


def test_whitespace_only_input_never_crashes():
    result = triage_ticket("   \n\t  ", client=StubClient())

    assert result["urgency"] == "medium"
    assert result["validation"]["fields_present"] >= 3


def test_stub_client_generic_fallback():
    client = StubClient()
    result = triage_ticket("unrelated ticket without marker", client=client)

    assert result["category"] == "general"
    assert result["urgency"] == "medium"
    assert "suggested_reply" in result
    assert len(client.calls) == 1
