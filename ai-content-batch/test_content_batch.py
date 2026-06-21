"""Tests for the AI content batch generator.

Run with:  pytest -q

All tests use StubClient or small test doubles — no API key or network required.
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
from content_batch import (
    STUB_BY_SKU,
    StubClient,
    build_content_prompt,
    default_client,
    generate_item_content,
    normalize_content,
    parse_llm_json,
    process_batch,
    read_items_csv,
    split_features,
    validate_content,
    write_enriched_csv,
)

SAMPLE_CSV = Path("sample_items.csv")
OUTPUT_DIR = Path("output")


@pytest.fixture
def sample_rows() -> list[dict[str, str]]:
    return read_items_csv(SAMPLE_CSV)


# --------------------------------------------------------------------------- #
# CSV I/O
# --------------------------------------------------------------------------- #


def test_read_items_csv_loads_sample(sample_rows):
    assert len(sample_rows) == 3
    assert sample_rows[0]["sku"] == "CLIRA-001"
    assert "ANC" in sample_rows[0]["key_features"]


def test_read_items_csv_rejects_missing_columns(tmp_path):
    bad = tmp_path / "bad.csv"
    bad.write_text("sku,product_name\nX1,Widget\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing columns"):
        read_items_csv(bad)


def test_write_enriched_csv_roundtrip(tmp_path, sample_rows):
    out = tmp_path / "out.csv"
    row = {
        **sample_rows[0],
        "product_description": "Test description.",
        "seo_title": "Test Title",
        "seo_meta_description": "Test meta.",
        "generation_status": "ok",
    }
    write_enriched_csv(out, [row])

    with out.open(encoding="utf-8", newline="") as handle:
        loaded = list(csv.DictReader(handle))

    assert loaded[0]["sku"] == "CLIRA-001"
    assert loaded[0]["product_description"] == "Test description."
    assert loaded[0]["generation_status"] == "ok"


# --------------------------------------------------------------------------- #
# Prompt + parsing
# --------------------------------------------------------------------------- #


def test_split_features_pipe_separated():
    assert "30h battery" in split_features("30h battery|IPX7 waterproof")


def test_build_content_prompt_includes_sku(sample_rows):
    prompt = build_content_prompt(sample_rows[0], "{sku} {product_name}")
    assert "CLIRA-001" in prompt
    assert "Atlas Wireless Earbuds" in prompt


def test_parse_llm_json_strips_markdown_fence():
    raw = (
        '```json\n{"product_description": "Hi", "seo_title": "T", "seo_meta_description": "M"}\n```'
    )
    parsed, repaired = parse_llm_json(raw, allow_repair=False)
    assert parsed["product_description"] == "Hi"
    assert repaired is True


def test_parse_llm_json_heuristic_trailing_comma():
    raw = '{"product_description": "Hi", "seo_title": "T", "seo_meta_description": "M",}'
    parsed, repaired = parse_llm_json(raw, allow_repair=False)
    assert parsed["seo_title"] == "T"
    assert repaired is True


def test_normalize_content_truncates_long_fields():
    raw = {
        "product_description": "x" * 400,
        "seo_title": "y" * 80,
        "seo_meta_description": "z" * 200,
    }
    out = normalize_content(raw)
    assert len(out["product_description"]) == 320
    assert len(out["seo_title"]) == 60
    assert len(out["seo_meta_description"]) == 155


def test_validate_content_flags_empty_fields():
    status, issues = validate_content(
        {"product_description": "", "seo_title": "T", "seo_meta_description": "M"}
    )
    assert status == "error"
    assert "missing product_description" in issues


# --------------------------------------------------------------------------- #
# Generation (StubClient)
# --------------------------------------------------------------------------- #


def test_generate_item_content_stub_clira_001(sample_rows):
    result = generate_item_content(sample_rows[0], StubClient())
    expected = STUB_BY_SKU["CLIRA-001"]
    assert result["product_description"] == expected["product_description"]
    assert result["seo_title"] == expected["seo_title"]
    assert result["seo_meta_description"] == expected["seo_meta_description"]
    assert result["generation_status"] == "ok"


def test_generate_item_content_all_sample_skus(sample_rows):
    client = StubClient()
    for row in sample_rows:
        result = generate_item_content(row, client)
        assert result["generation_status"] == "ok"
        assert row["sku"] in result["product_description"] or row["product_name"] in (
            result["product_description"] + result["seo_title"]
        )


def test_stub_client_records_calls(sample_rows):
    client = StubClient()
    generate_item_content(sample_rows[0], client)
    assert len(client.calls) == 1
    assert "CLIRA-001" in client.calls[0]


def test_default_client_uses_stub_without_api_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert isinstance(default_client(), StubClient)


# --------------------------------------------------------------------------- #
# End-to-end batch
# --------------------------------------------------------------------------- #


def test_process_batch_writes_output(tmp_path, sample_rows):
    out = tmp_path / "enriched.csv"
    rows = process_batch(SAMPLE_CSV, out, client=StubClient())
    assert len(rows) == 3
    assert out.exists()

    with out.open(encoding="utf-8", newline="") as handle:
        written = list(csv.DictReader(handle))

    assert len(written) == 3
    assert all(row["generation_status"] == "ok" for row in written)
    assert written[0]["seo_title"] == STUB_BY_SKU["CLIRA-001"]["seo_title"]


def test_committed_sample_output_matches_stub_batch():
    """Guard the committed demo artifact against accidental drift."""
    expected_path = OUTPUT_DIR / "sample_output.csv"
    if not expected_path.exists():
        pytest.skip("sample_output.csv not committed yet")

    rows = process_batch(SAMPLE_CSV, expected_path, client=StubClient())
    with expected_path.open(encoding="utf-8", newline="") as handle:
        on_disk = list(csv.DictReader(handle))

    assert len(on_disk) == len(rows) == 3
    for disk_row, fresh_row in zip(on_disk, rows, strict=False):
        assert disk_row["sku"] == fresh_row["sku"]
        assert disk_row["product_description"] == fresh_row["product_description"]
        assert disk_row["seo_title"] == fresh_row["seo_title"]
