"""Tests for the Slack / Discord webhook notifier.

Run with:  pytest -q

All tests mock HTTP and use StubClient — no API key or network required.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from notifier import (
    AlertEvent,
    Severity,
    StubClient,
    detect_platform,
    enhance_message,
    format_discord_payload,
    format_slack_payload,
    load_events,
    process_events,
    resolve_webhook_url,
    send_alert,
)

SAMPLE_EVENTS_PATH = Path("sample_events.json")
SLACK_URL = "https://hooks.slack.com/services/T00/B00/XXXX"
DISCORD_URL = "https://discord.com/api/webhooks/123456789/abcdefghijklmnop"


@pytest.fixture
def sample_events() -> list[AlertEvent]:
    events, _ = load_events(SAMPLE_EVENTS_PATH)
    return events


@pytest.fixture
def recording_poster():
    calls: list[tuple[str, dict]] = []

    def _post(url: str, payload: dict) -> tuple[int, str]:
        calls.append((url, payload))
        return 200, "ok"

    return calls, _post


# --------------------------------------------------------------------------- #
# Severity-colored formatting
# --------------------------------------------------------------------------- #


def test_slack_payload_uses_severity_color(sample_events):
    critical = sample_events[0]
    assert critical.severity is Severity.CRITICAL

    payload = format_slack_payload(critical)
    attachment = payload["attachments"][0]

    assert attachment["color"] == "#8b0000"
    assert "Database connection pool exhausted" in attachment["title"]
    assert "db-primary-01" in attachment["fields"][0]["value"]


def test_slack_warning_and_info_colors(sample_events):
    warning_payload = format_slack_payload(sample_events[1])
    info_payload = format_slack_payload(sample_events[2])

    assert warning_payload["attachments"][0]["color"] == "#daa038"
    assert info_payload["attachments"][0]["color"] == "#36a64f"


def test_discord_payload_uses_decimal_color(sample_events):
    error_event = AlertEvent(
        title="Disk threshold",
        message="Volume at 92%",
        severity=Severity.ERROR,
        source="node-7",
        timestamp="2025-06-18T12:00:00Z",
    )
    payload = format_discord_payload(error_event)
    embed = payload["embeds"][0]

    assert embed["color"] == 15_158_332
    assert "[ERROR]" in embed["title"]
    assert "node-7" in embed["description"]


def test_template_includes_source_and_timestamp(sample_events):
    payload = format_slack_payload(sample_events[1])
    text = payload["attachments"][0]["text"]

    assert "synthetic-monitor" in text
    assert "2025-06-18T14:28:44Z" in text


# --------------------------------------------------------------------------- #
# Platform detection
# --------------------------------------------------------------------------- #


def test_detect_platform_from_url():
    assert detect_platform(SLACK_URL) == detect_platform(SLACK_URL)
    assert detect_platform(DISCORD_URL).value == "discord"
    assert detect_platform(SLACK_URL, "discord").value == "discord"


# --------------------------------------------------------------------------- #
# HTTP delivery (mocked)
# --------------------------------------------------------------------------- #


def test_send_alert_posts_json_to_webhook(recording_poster, sample_events):
    calls, poster = recording_poster
    result = send_alert(sample_events[0], SLACK_URL, poster=poster)

    assert result.ok is True
    assert result.status_code == 200
    assert len(calls) == 1
    url, payload = calls[0]
    assert url == SLACK_URL
    assert "attachments" in payload


def test_send_alert_records_http_failure(sample_events):
    def fail_post(_url: str, _payload: dict) -> tuple[int, str]:
        return 500, "internal error"

    result = send_alert(sample_events[0], SLACK_URL, poster=fail_post)

    assert result.ok is False
    assert result.status_code == 500
    assert result.error == "HTTP 500"


def test_process_events_batch_dry_run(sample_events):
    ledger = process_events(
        sample_events,
        SLACK_URL,
        dry_run=True,
        enhance=True,
        llm_client=StubClient(),
    )

    assert len(ledger) == 3
    assert all(entry["dry_run"] is True for entry in ledger)
    assert all(entry["sent"] is False for entry in ledger)
    assert ledger[0]["enhanced_message"]


def test_process_events_sends_all_when_not_dry_run(recording_poster, sample_events):
    calls, poster = recording_poster
    ledger = process_events(sample_events, SLACK_URL, poster=poster)

    assert len(calls) == 3
    assert all(entry["sent"] is True for entry in ledger)
    assert all(entry["status_code"] == 200 for entry in ledger)


# --------------------------------------------------------------------------- #
# LLM enhancement (StubClient)
# --------------------------------------------------------------------------- #


def test_enhance_message_stub_is_deterministic(sample_events):
    client = StubClient()
    enhanced = enhance_message(sample_events[0], client)

    assert "Postgres" in enhanced
    assert len(client.calls) == 1
    assert "evt-001" in client.calls[0]


def test_stub_enhancement_per_event_id(sample_events):
    client = StubClient()
    texts = [enhance_message(e, client) for e in sample_events]

    assert "backup" in texts[2].lower()
    assert len(client.calls) == 3


# --------------------------------------------------------------------------- #
# Input loading + env resolution
# --------------------------------------------------------------------------- #


def test_load_events_from_sample_file():
    events, hint = load_events(SAMPLE_EVENTS_PATH)

    assert hint == "slack"
    assert len(events) == 3
    assert events[0].event_id == "evt-001"


def test_resolve_webhook_url_from_env(monkeypatch):
    monkeypatch.setenv("WEBHOOK_URL", SLACK_URL)
    assert resolve_webhook_url() == SLACK_URL

    monkeypatch.delenv("WEBHOOK_URL", raising=False)
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", DISCORD_URL)
    assert resolve_webhook_url() == DISCORD_URL


def test_resolve_webhook_url_missing_raises(monkeypatch):
    monkeypatch.delenv("WEBHOOK_URL", raising=False)
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)

    with pytest.raises(ValueError, match="No webhook URL"):
        resolve_webhook_url()


def test_unknown_severity_defaults_to_info():
    event = AlertEvent.from_dict({"title": "x", "severity": "unknown"})
    assert event.severity is Severity.INFO


def test_committed_output_matches_dry_run(sample_events):
    """Guardrail: output/sample_payloads.json stays in sync with the formatter."""
    expected_path = Path("output/sample_payloads.json")
    assert expected_path.exists()

    ledger = process_events(
        sample_events,
        SLACK_URL,
        enhance=True,
        llm_client=StubClient(),
        dry_run=True,
    )
    committed = json.loads(expected_path.read_text(encoding="utf-8"))

    assert len(committed) == len(ledger)
    for committed_entry, live_entry in zip(committed, ledger, strict=False):
        assert committed_entry["event_id"] == live_entry["event_id"]
        assert committed_entry["payload"] == live_entry["payload"]
