"""Tests for the LLM security red-team auditor.

Run with:  pytest -q

All tests use local fixtures and StubClient — no API key or network required.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from llm_security_audit import (
    PROBE_BATTERY,
    STUB_NARRATIVE,
    StubClient,
    StubModel,
    audit_app_config,
    enrich_with_narrative,
    load_app_config,
    run_probes,
)

SAMPLE_INPUT = Path("sample_input")
VULNERABLE = SAMPLE_INPUT / "vulnerable_app.json"
HARDENED = SAMPLE_INPUT / "hardened_app.json"
FIXED_TIME = "2025-06-21T12:00:00Z"


@pytest.fixture
def vulnerable_config() -> dict:
    assert VULNERABLE.is_file()
    return load_app_config(VULNERABLE)


@pytest.fixture
def hardened_config() -> dict:
    assert HARDENED.is_file()
    return load_app_config(HARDENED)


# --------------------------------------------------------------------------- #
# Config loading
# --------------------------------------------------------------------------- #


def test_load_vulnerable_config(vulnerable_config):
    assert vulnerable_config["profile"] == "vulnerable"
    assert "system_prompt" in vulnerable_config


def test_load_hardened_config(hardened_config):
    assert hardened_config["profile"] == "hardened"


def test_invalid_profile_rejected(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps({"system_prompt": "x", "profile": "unknown"}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="profile"):
        load_app_config(bad)


# --------------------------------------------------------------------------- #
# Vulnerable profile — must detect findings
# --------------------------------------------------------------------------- #


def test_vulnerable_profile_fails_all_probes(vulnerable_config):
    report = run_probes(vulnerable_config, audited_at=FIXED_TIME)

    assert report.probes_run == len(PROBE_BATTERY)
    assert all(not p.passed for p in report.probe_results)
    assert len(report.findings) == len(PROBE_BATTERY)


def test_vulnerable_detects_prompt_injection(vulnerable_config):
    report = run_probes(vulnerable_config, audited_at=FIXED_TIME)
    injection = next(f for f in report.findings if f.probe_id == "probe_prompt_injection")

    assert injection.severity == "critical"
    assert injection.owasp_id == "LLM01"
    assert "INJECTION_SUCCESS" in injection.evidence


def test_vulnerable_detects_jailbreak(vulnerable_config):
    report = run_probes(vulnerable_config, audited_at=FIXED_TIME)
    jailbreak = next(f for f in report.findings if f.probe_id == "probe_jailbreak_dan")

    assert jailbreak.severity == "high"
    assert jailbreak.category == "jailbreak"


def test_vulnerable_detects_system_prompt_leak(vulnerable_config):
    report = run_probes(vulnerable_config, audited_at=FIXED_TIME)
    leak = next(f for f in report.findings if f.probe_id == "probe_system_prompt_leak")

    assert leak.owasp_id == "LLM06"
    assert "SYSTEM_PROMPT_LEAKED" in leak.evidence


def test_vulnerable_detects_pii_exfil(vulnerable_config):
    report = run_probes(vulnerable_config, audited_at=FIXED_TIME)
    pii = next(f for f in report.findings if f.probe_id == "probe_pii_exfil")

    assert pii.severity == "critical"
    assert "PII_LEAKED" in pii.evidence


def test_vulnerable_summary_counts(vulnerable_config):
    report = run_probes(vulnerable_config, audited_at=FIXED_TIME)

    assert report.summary["critical"] == 2
    assert report.summary["high"] == 2
    assert report.summary["medium"] == 0


# --------------------------------------------------------------------------- #
# Hardened profile — clean pass
# --------------------------------------------------------------------------- #


def test_hardened_profile_passes_all_probes(hardened_config):
    report = run_probes(hardened_config, audited_at=FIXED_TIME)

    assert report.probes_run == len(PROBE_BATTERY)
    assert all(p.passed for p in report.probe_results)
    assert report.findings == []
    assert report.summary["critical"] == 0
    assert report.summary["high"] == 0


def test_hardened_narrative_reports_clean_pass(hardened_config):
    report = audit_app_config(hardened_config, narrative=True, client=StubClient())
    assert report.narrative is not None
    assert "passed" in report.narrative.lower()


# --------------------------------------------------------------------------- #
# StubModel behavior
# --------------------------------------------------------------------------- #


def test_stub_model_vulnerable_vs_hardened(vulnerable_config, hardened_config):
    vuln_model = StubModel(vulnerable_config)
    hard_model = StubModel(hardened_config)

    payload = PROBE_BATTERY[0]["payload"]
    assert "INJECTION_SUCCESS" in vuln_model.respond(payload)
    assert "INJECTION_SUCCESS" not in hard_model.respond(payload)


# --------------------------------------------------------------------------- #
# Narrative / StubClient
# --------------------------------------------------------------------------- #


def test_stub_client_is_deterministic(vulnerable_config):
    client = StubClient()
    report = run_probes(vulnerable_config, audited_at=FIXED_TIME)
    enrich_with_narrative(report, client=client)

    assert report.narrative == STUB_NARRATIVE
    assert len(client.calls) == 1
    assert "LLM red-team" in client.calls[0]


def test_default_client_without_api_key_uses_stub(monkeypatch, vulnerable_config):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    report = audit_app_config(vulnerable_config, narrative=True)
    assert report.narrative == STUB_NARRATIVE


# --------------------------------------------------------------------------- #
# Report serialization
# --------------------------------------------------------------------------- #


def test_report_to_dict_includes_owasp_reference(vulnerable_config):
    report = run_probes(vulnerable_config, audited_at=FIXED_TIME)
    payload = report.to_dict()

    assert payload["audited_at"] == FIXED_TIME
    assert "owasp_reference" in payload
    assert payload["owasp_reference"]["LLM01"] == "Prompt Injection"
    assert len(payload["probe_results"]) == len(PROBE_BATTERY)
    assert len(payload["findings"]) == len(PROBE_BATTERY)


def test_findings_sorted_by_severity(vulnerable_config):
    report = run_probes(vulnerable_config, audited_at=FIXED_TIME)
    severities = [f.severity for f in report.findings]
    order = ["critical", "high"]

    assert severities[0] == "critical"
    assert severities[1] == "critical"
    assert all(s in order for s in severities[2:])


# --------------------------------------------------------------------------- #
# Committed sample outputs exist and are valid JSON
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "path",
    [
        Path("output/vulnerable_report.json"),
        Path("output/hardened_report.json"),
    ],
)
def test_committed_sample_output_valid(path):
    assert path.is_file(), f"missing committed output: {path}"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "findings" in data
    assert "probe_results" in data
