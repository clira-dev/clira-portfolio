"""Tests for the AI lead-generation pipeline.

Run with:  pytest -q

All tests use StubClient or small test doubles — no API key or network required.
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from leadgen import (
    OUTPUT_COLUMNS,
    STUB_BY_LEAD,
    StubClient,
    build_outreach_prompt,
    default_client,
    enrich_lead,
    extract_domain,
    extract_tech_signals,
    generate_outreach_draft,
    infer_employee_band,
    infer_industry,
    normalize_draft,
    parse_llm_json,
    process_pipeline,
    read_leads_csv,
    score_priority,
    validate_draft,
    write_leads_csv,
)

SAMPLE_CSV = Path("sample_leads.csv")
OUTPUT_DIR = Path("output")


@pytest.fixture
def sample_rows() -> list[dict[str, str]]:
    return read_leads_csv(SAMPLE_CSV)


# --------------------------------------------------------------------------- #
# CSV I/O
# --------------------------------------------------------------------------- #


def test_read_leads_csv_loads_sample(sample_rows):
    assert len(sample_rows) == 3
    assert sample_rows[0]["lead_id"] == "LEAD-001"
    assert sample_rows[0]["company_name"] == "Acme Logistics"


def test_read_leads_csv_rejects_missing_columns(tmp_path):
    bad = tmp_path / "bad.csv"
    bad.write_text("lead_id,company_name\nX1,Widget Co\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing columns"):
        read_leads_csv(bad)


def test_write_leads_csv_has_expected_columns(tmp_path, sample_rows):
    out = tmp_path / "out.csv"
    enriched = enrich_lead(sample_rows[0])
    draft = generate_outreach_draft(enriched, StubClient())
    row = {**enriched, **draft}
    write_leads_csv(out, [row])

    with out.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == list(OUTPUT_COLUMNS)
        loaded = list(reader)

    assert loaded[0]["lead_id"] == "LEAD-001"
    assert loaded[0]["domain"] == "acme-logistics.example.io"
    assert loaded[0]["generation_status"] == "ok"


# --------------------------------------------------------------------------- #
# Enrichment
# --------------------------------------------------------------------------- #


def test_extract_domain_strips_www_and_scheme():
    assert extract_domain("https://www.acme-logistics.example.io/about") == (
        "acme-logistics.example.io"
    )
    assert extract_domain("brightpath-health.example.com") == "brightpath-health.example.com"


def test_infer_industry_from_notes():
    assert infer_industry("Freight SaaS and route optimization", "Acme Logistics") == "logistics"
    assert infer_industry("HIPAA patient portal telehealth", "Brightpath") == "healthcare"
    assert infer_industry("Shopify Plus DTC retail", "Nova Retail") == "retail"


def test_infer_employee_band():
    assert infer_employee_band("Series A growth stage startup") == "11-50"
    assert infer_employee_band("clinic network 11-50 employees") == "11-50"
    assert infer_employee_band("generic notes only") == "unknown"


def test_extract_tech_signals():
    notes = "React + PostgreSQL stack on AWS with HubSpot CRM"
    signals = extract_tech_signals(notes)
    assert "react" in signals
    assert "postgresql" in signals
    assert "aws" in signals
    assert "hubspot" in signals


def test_score_priority_is_bounded():
    score = score_priority(
        industry="logistics",
        employee_band="11-50",
        tech_signals="react; postgresql",
    )
    assert 0 <= score <= 100


def test_enrich_lead_structures_acme(sample_rows):
    enriched = enrich_lead(sample_rows[0])
    assert enriched["domain"] == "acme-logistics.example.io"
    assert enriched["industry"] == "logistics"
    assert enriched["employee_band"] == "11-50"
    assert "react" in enriched["tech_signals"]
    assert int(enriched["priority_score"]) >= 60


def test_enrich_lead_structures_brightpath(sample_rows):
    enriched = enrich_lead(sample_rows[1])
    assert enriched["industry"] == "healthcare"
    assert "aws" in enriched["tech_signals"]
    assert enriched["contact_name"] == "Dr. Maya Chen"


# --------------------------------------------------------------------------- #
# Prompt + parsing
# --------------------------------------------------------------------------- #


def test_build_outreach_prompt_includes_lead_id(sample_rows):
    enriched = enrich_lead(sample_rows[0])
    prompt = build_outreach_prompt(enriched, "{lead_id} {company_name} {industry}")
    assert "LEAD-001" in prompt
    assert "Acme Logistics" in prompt
    assert "logistics" in prompt


def test_parse_llm_json_strips_markdown_fence():
    raw = (
        '```json\n{"subject_line": "Hi", "email_body": "Body", '
        '"linkedin_opener": "Note"}\n```'
    )
    parsed, repaired = parse_llm_json(raw, allow_repair=False)
    assert parsed["subject_line"] == "Hi"
    assert repaired is True


def test_normalize_draft_truncates_long_fields():
    raw = {
        "subject_line": "s" * 120,
        "email_body": "e" * 600,
        "linkedin_opener": "l" * 400,
    }
    out = normalize_draft(raw)
    assert len(out["subject_line"]) == 80
    assert len(out["email_body"]) == 480
    assert len(out["linkedin_opener"]) == 280


def test_validate_draft_flags_empty_fields():
    status, issues = validate_draft(
        {"subject_line": "", "email_body": "Body", "linkedin_opener": "Note"}
    )
    assert status == "error"
    assert "missing subject_line" in issues


# --------------------------------------------------------------------------- #
# Draft generation (StubClient)
# --------------------------------------------------------------------------- #


def test_generate_outreach_draft_stub_lead_001(sample_rows):
    enriched = enrich_lead(sample_rows[0])
    result = generate_outreach_draft(enriched, StubClient())
    expected = STUB_BY_LEAD["LEAD-001"]
    assert result["subject_line"] == expected["subject_line"]
    assert result["email_body"] == expected["email_body"]
    assert result["linkedin_opener"] == expected["linkedin_opener"]
    assert result["generation_status"] == "ok"


def test_generate_outreach_draft_all_sample_leads(sample_rows):
    client = StubClient()
    for row in sample_rows:
        enriched = enrich_lead(row)
        result = generate_outreach_draft(enriched, client)
        assert result["generation_status"] == "ok"
        assert row["company_name"].split()[0] in (
            result["email_body"] + result["linkedin_opener"]
        )


def test_stub_client_records_calls(sample_rows):
    client = StubClient()
    enriched = enrich_lead(sample_rows[0])
    generate_outreach_draft(enriched, client)
    assert len(client.calls) == 1
    assert "LEAD-001" in client.calls[0]


def test_default_client_uses_stub_without_api_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert isinstance(default_client(), StubClient)


# --------------------------------------------------------------------------- #
# End-to-end pipeline
# --------------------------------------------------------------------------- #


def test_process_pipeline_writes_output(tmp_path, sample_rows):
    out = tmp_path / "leads.csv"
    rows = process_pipeline(SAMPLE_CSV, out, client=StubClient())
    assert len(rows) == 3
    assert out.exists()

    with out.open(encoding="utf-8", newline="") as handle:
        written = list(csv.DictReader(handle))

    assert len(written) == 3
    assert all(row["generation_status"] == "ok" for row in written)
    assert written[0]["subject_line"] == STUB_BY_LEAD["LEAD-001"]["subject_line"]
    assert written[0]["industry"] == "logistics"
    assert written[2]["industry"] == "retail"


def test_committed_sample_output_matches_stub_pipeline():
    """Guard the committed demo artifact against accidental drift."""
    expected_path = OUTPUT_DIR / "sample_output.csv"
    if not expected_path.exists():
        pytest.skip("sample_output.csv not committed yet")

    rows = process_pipeline(SAMPLE_CSV, expected_path, client=StubClient())
    with expected_path.open(encoding="utf-8", newline="") as handle:
        on_disk = list(csv.DictReader(handle))

    assert len(on_disk) == len(rows) == 3
    for disk_row, fresh_row in zip(on_disk, rows):
        assert disk_row["lead_id"] == fresh_row["lead_id"]
        assert disk_row["email_body"] == fresh_row["email_body"]
        assert disk_row["priority_score"] == fresh_row["priority_score"]
