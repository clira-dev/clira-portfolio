"""Tests for the financial data cleaner.

Run with:  pytest -q
"""

from __future__ import annotations

import pandas as pd
import pytest

from clean_financials import (
    clean,
    normalize_columns,
    parse_amount,
    parse_date,
)


# --------------------------------------------------------------------------- #
# Amount parsing
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("$1,234.56", 1234.56),
        ("1,234.56", 1234.56),
        ("(45.00)", -45.00),       # accounting-style negative
        ("-45.00", -45.00),
        ("45.00-", -45.00),        # trailing minus
        ("$0.00", 0.0),
        ("USD 12.00", 12.0),
        ("  78.50 ", 78.5),
    ],
)
def test_parse_amount_valid(raw, expected):
    assert parse_amount(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw", ["bananas", "", "   ", "nan", None, "$-"])
def test_parse_amount_invalid(raw):
    assert parse_amount(raw) is None


def test_parse_amount_negative_via_parentheses_is_truly_negative():
    assert parse_amount("(100.00)") < 0


# --------------------------------------------------------------------------- #
# Date parsing
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw",
    ["2025-01-03", "01/05/2025", "Jan 06, 2025", "10-Jan-2025", "2025/01/16",
     "February 02, 2025"],
)
def test_parse_date_valid(raw):
    assert parse_date(raw) is not None


@pytest.mark.parametrize("raw", ["not a date", "", None, "13/40/2025"])
def test_parse_date_invalid(raw):
    assert parse_date(raw) is None


# --------------------------------------------------------------------------- #
# Column normalization
# --------------------------------------------------------------------------- #


def test_normalize_columns_handles_casing_and_aliases():
    df = pd.DataFrame(
        columns=["Transaction Date", "DESCRIPTION", "Amount", "Category", "Acct"]
    )
    out = normalize_columns(df)
    assert set(out.columns) == {"date", "description", "amount", "category", "account"}


# --------------------------------------------------------------------------- #
# End-to-end pipeline behavior
# --------------------------------------------------------------------------- #


@pytest.fixture
def raw_df() -> pd.DataFrame:
    rows = [
        # date, description, amount, category, account
        ("2025-01-03", "Opening Balance", "$5,000.00", "Transfer", "Checking"),
        ("2025-01-03", "Opening Balance", "$5,000.00", "Transfer", "Checking"),  # exact dup
        ("2025-01-05", "Coffee Shop", "(4.75)", "Dining", "Checking"),
        ("2025-01-05", "Payroll", "3,200.00", "Income", "Checking"),
        ("not a date", "Mystery", "(12.00)", "Misc", "Checking"),               # bad date
        ("2025-01-06", "Hardware", "bananas", "Shopping", "Credit Card"),       # bad amount
        ("2025-01-07", "", "$50.00", "Shopping", "Credit Card"),                # empty desc
    ]
    return pd.DataFrame(
        rows, columns=["date", "description", "amount", "category", "account"]
    )


def test_pipeline_dedup_and_rejections(raw_df):
    result = clean(raw_df)

    # 7 rows in.
    assert result.rows_in == 7
    # 3 rejected: bad date, bad amount, empty description.
    assert len(result.rejected) == 3
    # 1 exact duplicate removed (the repeated Opening Balance).
    assert result.exact_duplicates_removed == 1
    # 7 in = out + rejected + dupes  ->  out = 7 - 3 - 1 = 3
    assert result.rows_out == 3
    assert result.rows_out + len(result.rejected) + result.exact_duplicates_removed == 7


def test_pipeline_rejection_reasons(raw_df):
    result = clean(raw_df)
    reasons = " ".join(r for _, r in result.rejected)
    assert "unparseable date" in reasons
    assert "unparseable amount" in reasons
    assert "empty description" in reasons


def test_pipeline_negative_amount_preserved(raw_df):
    result = clean(raw_df)
    coffee = result.cleaned[result.cleaned["description"] == "Coffee Shop"]
    assert len(coffee) == 1
    assert coffee.iloc[0]["amount"] == pytest.approx(-4.75)


def test_pipeline_summaries_exist(raw_df):
    result = clean(raw_df)
    assert not result.summary_by_month.empty
    assert not result.summary_by_category.empty
    # Net total of the 3 valid rows: 5000 - 4.75 + 3200 = 8195.25
    assert result.cleaned["amount"].sum() == pytest.approx(8195.25)


def test_near_duplicate_flagged_not_deleted():
    # Same description/account, amounts differ by < 1% on the same date.
    rows = [
        ("2025-03-01", "Subscription", "100.00", "Software", "Card"),
        ("2025-03-01", "Subscription", "100.50", "Software", "Card"),
    ]
    df = pd.DataFrame(
        rows, columns=["date", "description", "amount", "category", "account"]
    )
    result = clean(df)
    # Both rows kept (nothing silently deleted).
    assert result.rows_out == 2
    assert result.exact_duplicates_removed == 0
    # Both flagged for review.
    assert result.near_duplicates_flagged == 2
    assert (result.cleaned["review_flag"] != "").all()
