"""Tests for AI accounts-payable invoice automation.

Run with:  pytest -q

All tests use StubClient or small test doubles — no API key or network required.
"""

from __future__ import annotations

import pytest

from invoice_ap import (
    APPROVAL_APPROVED,
    APPROVAL_REJECTED,
    APPROVAL_REVIEW,
    STUB_SAMPLE_OUTPUT,
    MalformedThenFixedClient,
    StubClient,
    build_approval_record,
    build_exceptions_report,
    build_extraction_prompt,
    extract_invoice,
    normalize_extraction,
    parse_llm_json,
    process_invoice,
    validate_invoice,
)


SAMPLE_INVOICE_PATH = "sample_invoice.txt"


@pytest.fixture
def sample_text() -> str:
    with open(SAMPLE_INVOICE_PATH, encoding="utf-8") as f:
        return f.read()


# --------------------------------------------------------------------------- #
# Extraction (StubClient)
# --------------------------------------------------------------------------- #


def test_extract_sample_invoice_fields(sample_text):
    result = extract_invoice(sample_text, client=StubClient())

    assert result["invoice_number"] == "INV-AP-2025-1192"
    assert result["vendor_name"] == "Harborline Office Supply Co."
    assert result["invoice_date"] == "2025-04-02"
    assert result["due_date"] == "2025-05-02"
    assert result["currency"] == "USD"
    assert result["po_reference"] == "PO-CLIRA-4471"
    assert result["payment_terms"] == "Net 30"
    assert result["subtotal"] == pytest.approx(2587.0)
    assert result["tax"] == pytest.approx(206.96)
    assert result["total"] == pytest.approx(2793.96)
    assert len(result["line_items"]) == 4


def test_build_extraction_prompt_includes_invoice_marker(sample_text):
    prompt = build_extraction_prompt(sample_text)
    assert "INV-AP-2025-1192" in prompt
    assert "JSON" in prompt


def test_extract_empty_input_returns_null_shell():
    result = extract_invoice("", client=StubClient())
    assert result["invoice_number"] is None
    assert result["line_items"] == []


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


def test_validation_passes_for_sample_data():
    data = normalize_extraction(STUB_SAMPLE_OUTPUT.copy())
    validation = validate_invoice(data)

    assert validation["subtotal_matches_lines"] is True
    assert validation["total_adds_up"] is True
    assert validation["has_blocking_errors"] is False
    assert validation["blocking_error_count"] == 0


def test_validation_flags_total_mismatch():
    bad = STUB_SAMPLE_OUTPUT.copy()
    bad["total"] = 9999.99
    data = normalize_extraction(bad)
    validation = validate_invoice(data)

    assert validation["total_adds_up"] is False
    assert validation["has_blocking_errors"] is True
    codes = {e["code"] for e in validation["exceptions"]}
    assert "TOTAL_MISMATCH" in codes


def test_validation_flags_missing_required_fields():
    data = normalize_extraction({})
    validation = validate_invoice(data)

    assert validation["has_blocking_errors"] is True
    assert validation["fields_present"] == 0
    missing = [
        e for e in validation["exceptions"] if e["code"] == "MISSING_REQUIRED_FIELD"
    ]
    assert len(missing) >= 6


def test_validation_flags_subtotal_mismatch():
    bad = STUB_SAMPLE_OUTPUT.copy()
    bad["subtotal"] = 100.0
    data = normalize_extraction(bad)
    validation = validate_invoice(data)

    assert validation["subtotal_matches_lines"] is False
    assert any(e["code"] == "SUBTOTAL_MISMATCH" for e in validation["exceptions"])


# --------------------------------------------------------------------------- #
# Approval record + exceptions report
# --------------------------------------------------------------------------- #


def test_approval_record_approved_for_clean_sample(sample_text):
    extracted = extract_invoice(sample_text, client=StubClient())
    record = build_approval_record(extracted, source_name="sample_invoice.txt")

    assert record["status"] == APPROVAL_APPROVED
    assert record["approval_metadata"]["ready_for_payment"] is True
    assert record["validation_summary"]["total_adds_up"] is True
    assert record["amounts"]["total"] == pytest.approx(2793.96)


def test_exceptions_report_clean_for_sample(sample_text):
    extracted = extract_invoice(sample_text, client=StubClient())
    report = build_exceptions_report(extracted, source_name="sample_invoice.txt")

    assert report["exception_count"] == 0
    assert report["has_blocking_errors"] is False
    assert report["exceptions"] == []


def test_exceptions_report_flags_bad_totals():
    text = "Invoice INV-AP-BAD-9001 from Bad Vendor total mismatch"
    extracted = extract_invoice(text, client=StubClient())
    report = build_exceptions_report(extracted, source_name="bad.txt")

    assert report["has_blocking_errors"] is True
    assert report["blocking_error_count"] >= 1
    codes = {e["code"] for e in report["exceptions"]}
    assert "TOTAL_MISMATCH" in codes or "SUBTOTAL_MISMATCH" in codes


def test_approval_record_rejected_when_totals_bad():
    text = "Invoice INV-AP-BAD-9001 totals do not add up"
    extracted = extract_invoice(text, client=StubClient())
    record = build_approval_record(extracted, source_name="bad.txt")

    assert record["status"] == APPROVAL_REJECTED
    assert record["approval_metadata"]["rejected"] is True


def test_process_invoice_end_to_end(sample_text):
    result = process_invoice(sample_text, source_name="sample_invoice.txt", client=StubClient())

    assert "extracted" in result
    assert "approval_record" in result
    assert "exceptions_report" in result
    assert result["approval_record"]["status"] == APPROVAL_APPROVED
    assert result["exceptions_report"]["exception_count"] == 0


# --------------------------------------------------------------------------- #
# JSON repair
# --------------------------------------------------------------------------- #


def test_parse_llm_json_heuristic_repair_trailing_comma():
    client = StubClient()
    raw = '{"vendor_name": "Acme", "total": 10.00,}'

    parsed, repaired = parse_llm_json(raw, client, allow_repair=False)

    assert repaired is True
    assert parsed["vendor_name"] == "Acme"
    assert parsed["total"] == pytest.approx(10.0)


def test_malformed_then_fixed_client_end_to_end():
    fixed = {
        "invoice_number": "INV-TEST-1",
        "vendor_name": "Retry LLC",
        "invoice_date": "2025-06-01",
        "due_date": "2025-07-01",
        "currency": "USD",
        "line_items": [],
        "subtotal": None,
        "tax": None,
        "total": 50.0,
    }
    client = MalformedThenFixedClient(fixed)
    extracted = extract_invoice("invoice from Retry LLC", client=client)
    record = build_approval_record(extracted)

    assert extracted["vendor_name"] == "Retry LLC"
    assert record["status"] in (APPROVAL_REVIEW, APPROVAL_REJECTED)
    assert client.call_count >= 2
