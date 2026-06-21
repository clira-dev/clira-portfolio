"""Tests for the PDF table extractor.

Run with:  pytest -q

All tests use StubClient or rule-based parsing — no API key or network required.
"""

from __future__ import annotations

import pytest

from pdf_table_extractor import (
    STUB_SAMPLE_OUTPUT,
    MalformedThenFixedClient,
    StubClient,
    build_refinement_prompt,
    clean_pdf_text,
    extract_header_fields,
    extract_tables,
    extract_totals,
    find_table_lines,
    normalize_extraction,
    parse_line_item_row,
    parse_line_items,
    parse_llm_json,
    validate_extraction,
)


SAMPLE_PATH = "sample_purchase_order.txt"


@pytest.fixture
def sample_text() -> str:
    with open(SAMPLE_PATH, encoding="utf-8") as f:
        return f.read()


# --------------------------------------------------------------------------- #
# Rule-based table parsing (no LLM)
# --------------------------------------------------------------------------- #


def test_clean_pdf_text_strips_page_header(sample_text):
    cleaned = clean_pdf_text(sample_text)
    assert "Page 1 of 1" not in cleaned
    assert "PO-2025-4421" in cleaned


def test_extract_header_fields_from_sample(sample_text):
    cleaned = clean_pdf_text(sample_text)
    fields = extract_header_fields(cleaned)

    assert fields["document_type"] == "purchase_order"
    assert fields["document_number"] == "PO-2025-4421"
    assert fields["vendor"] == "Northwind Industrial Supply"
    assert fields["buyer"] == "Clira Workshop"
    assert fields["order_date"] == "2025-04-22"
    assert fields["required_by"] == "2025-05-06"
    assert fields["currency"] == "USD"
    assert fields["terms"] == "Net 30"


def test_find_table_lines_returns_four_rows(sample_text):
    lines = find_table_lines(clean_pdf_text(sample_text))
    assert len(lines) == 4


def test_parse_line_item_row():
    line = "NW-ALU-01  Aluminum extrusion 40mm        12    18.50    222.00"
    row = parse_line_item_row(line)

    assert row is not None
    assert row["sku"] == "NW-ALU-01"
    assert row["description"] == "Aluminum extrusion 40mm"
    assert row["qty"] == 12
    assert row["unit_price"] == pytest.approx(18.50)
    assert row["line_total"] == pytest.approx(222.00)


def test_parse_line_items_from_sample(sample_text):
    items = parse_line_items(clean_pdf_text(sample_text))

    assert len(items) == 4
    assert items[0]["sku"] == "NW-ALU-01"
    assert items[-1]["sku"] == "NW-GLV-15"
    assert sum(i["line_total"] for i in items) == pytest.approx(563.00)


def test_extract_totals_from_sample(sample_text):
    totals = extract_totals(clean_pdf_text(sample_text))

    assert totals["subtotal"] == pytest.approx(563.00)
    assert totals["tax"] == pytest.approx(47.86)
    assert totals["shipping"] == pytest.approx(25.00)
    assert totals["total"] == pytest.approx(635.86)


# --------------------------------------------------------------------------- #
# Full pipeline (StubClient)
# --------------------------------------------------------------------------- #


def test_extract_sample_purchase_order_fields(sample_text):
    result = extract_tables(sample_text, client=StubClient())

    assert result["document_number"] == "PO-2025-4421"
    assert result["vendor"] == "Northwind Industrial Supply"
    assert result["buyer"] == "Clira Workshop"
    assert result["currency"] == "USD"
    assert result["subtotal"] == pytest.approx(563.00)
    assert result["tax"] == pytest.approx(47.86)
    assert result["shipping"] == pytest.approx(25.00)
    assert result["total"] == pytest.approx(635.86)
    assert len(result["line_items"]) == 4


def test_extract_includes_confidence_and_validation(sample_text):
    result = extract_tables(sample_text, client=StubClient())

    assert "confidence" in result
    assert "validation" in result
    assert result["confidence"]["level"] in ("high", "medium", "low")
    assert result["validation"]["total_adds_up"] is True
    assert result["validation"]["subtotal_matches_lines"] is True


def test_build_refinement_prompt_includes_document(sample_text):
    prompt = build_refinement_prompt(sample_text, {"document_number": "PO-2025-4421"})
    assert "PO-2025-4421" in prompt
    assert "JSON" in prompt


def test_rule_only_mode_without_llm(sample_text):
    result = extract_tables(sample_text, use_llm=False)

    assert result["document_number"] == "PO-2025-4421"
    assert len(result["line_items"]) == 4
    assert result["total"] == pytest.approx(635.86)


# --------------------------------------------------------------------------- #
# Validation logic
# --------------------------------------------------------------------------- #


def test_validation_passes_when_totals_add_up():
    data = normalize_extraction(STUB_SAMPLE_OUTPUT.copy())
    validation = validate_extraction(data)

    assert validation["subtotal_matches_lines"] is True
    assert validation["total_adds_up"] is True
    assert validation["issues"] == []


def test_validation_flags_mismatched_total():
    bad = STUB_SAMPLE_OUTPUT.copy()
    bad["total"] = 999.99
    data = normalize_extraction(bad)
    validation = validate_extraction(data)

    assert validation["total_adds_up"] is False
    assert any("subtotal+tax+shipping" in issue for issue in validation["issues"])


def test_validation_flags_line_sum_mismatch():
    bad = STUB_SAMPLE_OUTPUT.copy()
    bad["subtotal"] = 100.0
    data = normalize_extraction(bad)
    validation = validate_extraction(data)

    assert validation["subtotal_matches_lines"] is False


# --------------------------------------------------------------------------- #
# Malformed JSON repair
# --------------------------------------------------------------------------- #


def test_parse_llm_json_heuristic_repair_trailing_comma():
    client = StubClient()
    raw = '{"document_number": "PO-1", "total": 10.00,}'

    parsed, repaired = parse_llm_json(raw, client, allow_repair=False)

    assert repaired is True
    assert parsed["document_number"] == "PO-1"
    assert parsed["total"] == pytest.approx(10.0)


def test_parse_llm_json_retries_via_client_on_hard_failure():
    fixed = {"document_number": "PO-TEST", "total": 10.0, "line_items": []}
    client = MalformedThenFixedClient(fixed)

    parsed, repaired = parse_llm_json("not json at all", client)

    assert repaired is True
    assert client.call_count == 1
    assert parsed["document_number"] == "PO-TEST"


# --------------------------------------------------------------------------- #
# Defensive behavior
# --------------------------------------------------------------------------- #


def test_empty_input_never_crashes():
    result = extract_tables("", client=StubClient())

    assert result["document_number"] is None
    assert result["line_items"] == []
    assert "confidence" in result


def test_whitespace_only_input_never_crashes():
    result = extract_tables("   \n\t  ", client=StubClient())

    assert result["total"] is None
    assert result["validation"]["fields_present"] == 0
