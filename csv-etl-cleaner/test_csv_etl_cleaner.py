"""Tests for the CSV ETL cleaner.

Run with:  pytest -q

All tests are offline — no API keys or network required.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest
from csv_etl_cleaner import (
    build_quality_report,
    normalize_columns,
    parse_amount,
    parse_date,
    parse_email,
    parse_name,
    parse_phone,
    parse_plan,
    run_etl,
    write_outputs,
)

SAMPLE_INPUT = Path("sample_messy_input.csv")


# --------------------------------------------------------------------------- #
# Parsers
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("alice@acme.io", "alice@acme.io"),
        ("  BOB@Beta.COM ", "bob@beta.com"),
        ("carol@gamma.org", "carol@gamma.org"),
    ],
)
def test_parse_email_valid(raw, expected):
    assert parse_email(raw) == expected


@pytest.mark.parametrize("raw", ["not-an-email", "", "gina@invalid", None, "nan"])
def test_parse_email_invalid(raw):
    assert parse_email(raw) is None


@pytest.mark.parametrize(
    "raw",
    ["2024-01-03", "01/15/2024", "15-Feb-2024", "Mar 20, 2024", "2024/04/01", "April 25 2024"],
)
def test_parse_date_valid(raw):
    assert parse_date(raw) is not None


@pytest.mark.parametrize("raw", ["not-a-date", "", None, "13/40/2024"])
def test_parse_date_invalid(raw):
    assert parse_date(raw) is None


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("(415) 555-0101", "+14155550101"),
        ("415.555.0102", "+14155550102"),
        ("+1-628-555-0103", "+16285550103"),
        ("6285550104", "+16285550104"),
        ("510-555-0106", "+15105550106"),
    ],
)
def test_parse_phone_valid(raw, expected):
    assert parse_phone(raw) == expected


def test_parse_phone_invalid():
    assert parse_phone("not-a-phone") is None


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("$49.00", 49.0),
        ("1,200.00", 1200.0),
        ("(45.00)", -45.0),
        ("49.00-", -49.0),
        ("USD 55.00", 55.0),
        ("bananas", 0.0),
    ],
)
def test_parse_amount(raw, expected):
    assert parse_amount(raw) == pytest.approx(expected)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Pro", "pro"),
        ("Enterprise", "enterprise"),
        ("Professional", "pro"),
        ("Starter", "free"),
        ("Business", "enterprise"),
        ("Premium", "pro"),
        ("", "free"),
    ],
)
def test_parse_plan(raw, expected):
    assert parse_plan(raw) == expected


def test_parse_name_title_cases_all_lower():
    assert parse_name("alice johnson") == "Alice Johnson"


def test_parse_name_preserves_mixed_case():
    assert parse_name("McDonald") == "McDonald"


def test_normalize_columns_handles_aliases():
    df = pd.DataFrame(
        columns=["Customer ID", "FULL NAME", "Email Address", "Join Date", "Subscription", "MRR"]
    )
    out = normalize_columns(df)
    assert set(out.columns) >= {
        "record_id",
        "full_name",
        "email",
        "signup_date",
        "plan",
        "monthly_spend",
    }


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #


@pytest.fixture
def messy_df() -> pd.DataFrame:
    return pd.read_csv(SAMPLE_INPUT, dtype=str, keep_default_na=False)


def test_pipeline_row_accounting(messy_df):
    result = run_etl(messy_df)

    assert result.rows_in == 21
    assert result.rejected_rows == 5
    assert result.duplicates_removed == 2
    assert result.rows_out == 14
    assert result.rows_out + result.rejected_rows + result.duplicates_removed == result.rows_in


def test_pipeline_rejects_expected_fields(messy_df):
    result = run_etl(messy_df)
    fields = {issue.field for issue in result.row_issues}
    assert "full_name" in fields
    assert "email" in fields
    assert "signup_date" in fields
    assert "phone" in fields


def test_pipeline_dedupes_on_email(messy_df):
    result = run_etl(messy_df)
    emails = result.cleaned["email"].tolist()
    assert emails.count("alice@acme.io") == 1
    assert emails.count("pat@peak.io") == 1


def test_pipeline_normalizes_types(messy_df):
    result = run_etl(messy_df)
    bob = result.cleaned[result.cleaned["email"] == "bob.smith@beta.com"].iloc[0]
    assert bob["monthly_spend"] == pytest.approx(1200.0)
    assert bob["plan"] == "enterprise"

    jack = result.cleaned[result.cleaned["email"] == "jack@jade.com"].iloc[0]
    assert jack["monthly_spend"] == pytest.approx(-45.0)


def test_quality_report_reconciliation(messy_df, tmp_path):
    result = run_etl(messy_df)
    report = build_quality_report(result, SAMPLE_INPUT)
    assert report["summary"]["reconciliation_ok"] is True
    assert report["plan_distribution"]["pro"] >= 1


def test_write_outputs_creates_files(messy_df, tmp_path):
    result = run_etl(messy_df)
    outdir = tmp_path / "out"
    write_outputs(result, outdir, SAMPLE_INPUT)

    assert (outdir / "cleaned.csv").exists()
    assert (outdir / "data_quality_report.json").exists()
    assert (outdir / "data_quality_report.txt").exists()

    payload = json.loads((outdir / "data_quality_report.json").read_text(encoding="utf-8"))
    assert payload["summary"]["rows_out"] == 14
    assert "spend_stats" in payload

    cleaned = pd.read_csv(outdir / "cleaned.csv")
    assert len(cleaned) == 14
    assert "signup_date" in cleaned.columns
