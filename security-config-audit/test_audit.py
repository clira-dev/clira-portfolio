"""Tests for the security configuration auditor.

Run with:  pytest -q

All tests use local fixtures and StubClient — no API key or network required.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from audit import (
    STUB_NARRATIVE,
    Finding,
    StubClient,
    audit_directory,
    enrich_with_narrative,
    scan_directory,
    scan_file,
)

FIXTURE_ROOT = Path("sample_project")


@pytest.fixture
def fixture_root() -> Path:
    assert FIXTURE_ROOT.is_dir(), "sample_project fixture directory is required"
    return FIXTURE_ROOT


# --------------------------------------------------------------------------- #
# Core scan
# --------------------------------------------------------------------------- #


def test_scan_finds_critical_secrets(fixture_root):
    report = scan_directory(fixture_root, scanned_at="2025-06-21T12:00:00Z")
    rules = {f.rule for f in report.findings}

    assert "aws_access_key" in rules
    assert "anthropic_api_key" in rules
    assert "stripe_live_key" in rules
    assert "private_key_file" in rules
    assert report.summary["critical"] >= 4


def test_scan_finds_weak_settings(fixture_root):
    report = scan_directory(fixture_root, scanned_at="2025-06-21T12:00:00Z")
    rules = {f.rule for f in report.findings}

    assert "debug_enabled" in rules
    assert "ssl_verify_disabled" in rules
    assert "tls_disabled" in rules
    assert "cors_wildcard" in rules
    assert "weak_jwt_secret" in rules


def test_scan_flags_committed_env_file(fixture_root):
    report = scan_directory(fixture_root, scanned_at="2025-06-21T12:00:00Z")
    env_findings = [f for f in report.findings if f.rule == "committed_env_file"]

    assert len(env_findings) == 1
    assert env_findings[0].file == ".env"
    assert env_findings[0].severity == "medium"


def test_findings_include_redacted_snippets(fixture_root):
    report = scan_directory(fixture_root, scanned_at="2025-06-21T12:00:00Z")
    aws = next(f for f in report.findings if f.rule == "aws_access_key")

    assert "AKIA" in aws.snippet_redacted
    assert "REDACTED" in aws.snippet_redacted
    assert "AKIA_DEMO_PLACEHOLDER" not in aws.snippet_redacted


def test_findings_sorted_by_severity(fixture_root):
    report = scan_directory(fixture_root, scanned_at="2025-06-21T12:00:00Z")
    severities = [f.severity for f in report.findings]
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}

    assert severities == sorted(severities, key=lambda s: order.get(s, 99))


def test_scan_counts_files(fixture_root):
    report = scan_directory(fixture_root, scanned_at="2025-06-21T12:00:00Z")

    assert report.files_scanned >= 4
    assert report.scan_target == "sample_project"


# --------------------------------------------------------------------------- #
# Narrative (StubClient)
# --------------------------------------------------------------------------- #


def test_narrative_uses_stub_client_offline(fixture_root):
    report = scan_directory(fixture_root, scanned_at="2025-06-21T12:00:00Z")
    client = StubClient()
    enrich_with_narrative(report, client=client)

    assert report.narrative == STUB_NARRATIVE
    assert len(client.calls) == 1
    assert "critical" in client.calls[0]


def test_audit_directory_with_narrative(fixture_root):
    report = audit_directory(
        fixture_root,
        narrative=True,
        client=StubClient(),
        scanned_at="2025-06-21T12:00:00Z",
    )

    assert report.narrative is not None
    assert report.summary["critical"] >= 1


def test_empty_findings_narrative_is_informational(tmp_path):
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "readme.txt").write_text("no secrets here\n", encoding="utf-8")

    report = scan_directory(clean, scanned_at="2025-06-21T12:00:00Z")
    enrich_with_narrative(report, client=StubClient())

    assert "No security findings" in (report.narrative or "")


# --------------------------------------------------------------------------- #
# Report serialization
# --------------------------------------------------------------------------- #


def test_report_serializes_to_json(fixture_root):
    report = audit_directory(
        fixture_root,
        narrative=True,
        client=StubClient(),
        scanned_at="2025-06-21T12:00:00Z",
    )
    payload = report.to_dict()

    text = json.dumps(payload)
    parsed = json.loads(text)

    assert parsed["scanned_at"] == "2025-06-21T12:00:00Z"
    assert isinstance(parsed["findings"], list)
    assert parsed["findings"][0]["id"].startswith("SEC-")


# --------------------------------------------------------------------------- #
# Unit helpers
# --------------------------------------------------------------------------- #


def test_scan_file_assigns_incremental_ids(tmp_path):
    sample = tmp_path / "secrets.txt"
    sample.write_text("AWS_ACCESS_KEY_ID=AKIA_DEMO_PLACEHOLDER\n", encoding="utf-8")
    counter = [0]

    findings = scan_file(sample, tmp_path, counter)

    assert len(findings) == 1
    assert findings[0].id == "SEC-001"
    assert findings[0].line == 1


def test_missing_directory_raises(tmp_path):
    missing = tmp_path / "nope"
    with pytest.raises(FileNotFoundError):
        scan_directory(missing)
