#!/usr/bin/env python3
"""CSV ETL cleaner.

Reads a messy customer/subscription export CSV, validates against a fixed schema,
cleans and normalizes values, removes exact duplicates, and writes a cleaned CSV
plus a structured data-quality report.

Usage
-----
    python csv_etl_cleaner.py --input sample_messy_input.csv --outdir output

Dependencies: pandas + the Python standard library only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

# --------------------------------------------------------------------------- #
# Schema
# --------------------------------------------------------------------------- #

COLUMN_ALIASES: dict[str, set[str]] = {
    "record_id": {"record_id", "id", "customer id", "customer_id", "cust id"},
    "full_name": {"full_name", "name", "full name", "customer name", "contact"},
    "email": {"email", "e-mail", "email address", "mail"},
    "phone": {"phone", "phone number", "tel", "mobile", "cell"},
    "signup_date": {
        "signup_date",
        "signup date",
        "created",
        "created_at",
        "join date",
        "registered",
    },
    "plan": {"plan", "tier", "subscription", "package"},
    "monthly_spend": {
        "monthly_spend",
        "monthly spend",
        "mrr",
        "spend",
        "amount",
        "revenue",
    },
}

VALID_PLANS = frozenset({"free", "pro", "enterprise"})

DATE_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%d/%m/%Y",
    "%m-%d-%Y",
    "%d-%b-%Y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%Y/%m/%d",
)

EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$")
_PHONE_DIGITS_RE = re.compile(r"\D")
_AMOUNT_CLEAN_RE = re.compile(r"[^0-9.\-]")

DEDUP_KEY = ["email"]


def _canonical_key(raw: str) -> str:
    return re.sub(r"[\s_]+", " ", raw.strip().lower())


def normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Map messy headers onto the canonical schema."""
    rename: dict[str, str] = {}
    for col in df.columns:
        key = _canonical_key(str(col))
        matched = None
        for canonical, aliases in COLUMN_ALIASES.items():
            if key in aliases:
                matched = canonical
                break
        rename[col] = matched if matched else key
    return df.rename(columns=rename)


# --------------------------------------------------------------------------- #
# Value parsers
# --------------------------------------------------------------------------- #


def parse_date(value: object) -> pd.Timestamp | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null", ""}:
        return None
    for fmt in DATE_FORMATS:
        try:
            return pd.Timestamp(datetime.strptime(text, fmt))
        except ValueError:
            continue
    try:
        return pd.Timestamp(pd.to_datetime(text, errors="raise"))
    except (ValueError, TypeError):
        return None


def parse_email(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or text in {"nan", "none", "null"}:
        return None
    text = text.replace(" ", "")
    if EMAIL_RE.match(text):
        return text
    return None


def parse_phone(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null"}:
        return None
    digits = _PHONE_DIGITS_RE.sub("", text)
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    if 7 <= len(digits) <= 15:
        return f"+{digits}"
    return None


def parse_plan(value: object) -> str:
    if value is None:
        return "free"
    text = str(value).strip().lower()
    if not text or text in {"nan", "none", "null"}:
        return "free"
    aliases = {
        "starter": "free",
        "basic": "free",
        "professional": "pro",
        "premium": "pro",
        "business": "enterprise",
        "ent": "enterprise",
    }
    normalized = aliases.get(text, text)
    return normalized if normalized in VALID_PLANS else "free"


def parse_amount(value: object) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return 0.0 if value != value else round(float(value), 2)

    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null"}:
        return 0.0

    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1]
    if text.endswith("-"):
        negative = True
        text = text[:-1]
    if text.startswith("-"):
        negative = True

    cleaned = _AMOUNT_CLEAN_RE.sub("", text).replace("-", "")
    if cleaned in {"", "."}:
        return 0.0
    try:
        amount = float(cleaned)
    except ValueError:
        return 0.0
    return round(-amount if negative else amount, 2)


def parse_name(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null"}:
        return None
    collapsed = re.sub(r"\s+", " ", text)
    return collapsed.title() if collapsed.isupper() or collapsed.islower() else collapsed


def parse_record_id(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null"}:
        return ""
    return text


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #


@dataclass
class RowIssue:
    row_index: int
    field: str
    reason: str
    raw_value: str = ""


@dataclass
class ETLResult:
    cleaned: pd.DataFrame
    rows_in: int = 0
    rows_out: int = 0
    duplicates_removed: int = 0
    rejected_rows: int = 0
    row_issues: list[RowIssue] = field(default_factory=list)
    field_null_counts: dict[str, int] = field(default_factory=dict)
    plan_distribution: dict[str, int] = field(default_factory=dict)


def _is_blank(value: object) -> bool:
    if value is None or value is pd.NA:
        return True
    text = str(value).strip()
    return not text or text.lower() in {"nan", "none", "null"}


def _validate_row(idx: int, row: pd.Series) -> tuple[dict[str, Any] | None, list[RowIssue]]:
    issues: list[RowIssue] = []

    full_name = parse_name(row.get("full_name"))
    if not full_name:
        issues.append(
            RowIssue(idx, "full_name", "missing or empty name", str(row.get("full_name", "")))
        )

    email = parse_email(row.get("email"))
    if email is None:
        issues.append(
            RowIssue(idx, "email", "invalid or missing email", str(row.get("email", "")))
        )

    signup_date = parse_date(row.get("signup_date"))
    if signup_date is None:
        issues.append(
            RowIssue(
                idx,
                "signup_date",
                "unparseable signup date",
                str(row.get("signup_date", "")),
            )
        )

    if issues:
        return None, issues

    phone = parse_phone(row.get("phone"))
    if not _is_blank(row.get("phone")) and phone is None:
        issues.append(
            RowIssue(idx, "phone", "unparseable phone", str(row.get("phone", "")))
        )

    if issues:
        return None, issues

    return {
        "record_id": parse_record_id(row.get("record_id")),
        "full_name": full_name,
        "email": email,
        "phone": phone or "",
        "signup_date": signup_date.normalize(),
        "plan": parse_plan(row.get("plan")),
        "monthly_spend": parse_amount(row.get("monthly_spend")),
    }, []


def run_etl(df: pd.DataFrame) -> ETLResult:
    """Validate, clean, dedupe, and summarize a messy customer CSV."""
    df = normalize_columns(df)
    rows_in = len(df)

    for col in ("record_id", "full_name", "email", "phone", "signup_date", "plan", "monthly_spend"):
        if col not in df.columns:
            df[col] = pd.NA

    records: list[dict[str, Any]] = []
    all_issues: list[RowIssue] = []

    for idx, row in df.iterrows():
        row_idx = int(idx) if isinstance(idx, int) else idx
        parsed, issues = _validate_row(row_idx, row)
        if parsed is None:
            all_issues.extend(issues)
            continue
        records.append(parsed)

    valid = pd.DataFrame.from_records(
        records,
        columns=[
            "record_id",
            "full_name",
            "email",
            "phone",
            "signup_date",
            "plan",
            "monthly_spend",
        ],
    )

    duplicates_removed = 0
    if not valid.empty:
        dup_mask = valid.duplicated(subset=DEDUP_KEY, keep="first")
        duplicates_removed = int(dup_mask.sum())
        valid = valid[~dup_mask].reset_index(drop=True)
        valid = valid.sort_values(["signup_date", "email"]).reset_index(drop=True)

    field_null_counts = {
        "record_id": int((valid["record_id"] == "").sum()) if not valid.empty else 0,
        "phone": int((valid["phone"] == "").sum()) if not valid.empty else 0,
    }
    plan_distribution: dict[str, int] = {}
    if not valid.empty:
        plan_distribution = valid["plan"].value_counts().to_dict()

    return ETLResult(
        cleaned=valid,
        rows_in=rows_in,
        rows_out=len(valid),
        duplicates_removed=duplicates_removed,
        rejected_rows=len({issue.row_index for issue in all_issues}),
        row_issues=all_issues,
        field_null_counts=field_null_counts,
        plan_distribution=plan_distribution,
    )


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #


def build_quality_report(result: ETLResult, input_path: Path) -> dict[str, Any]:
    """Build a structured data-quality report."""
    issues_by_field: dict[str, int] = {}
    for issue in result.row_issues:
        issues_by_field[issue.field] = issues_by_field.get(issue.field, 0) + 1

    expected_out = result.rows_out + result.rejected_rows + result.duplicates_removed
    reconciliation_ok = expected_out == result.rows_in

    report: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "input_file": str(input_path),
        "summary": {
            "rows_in": result.rows_in,
            "rows_out": result.rows_out,
            "rejected_rows": result.rejected_rows,
            "duplicates_removed": result.duplicates_removed,
            "reconciliation_ok": reconciliation_ok,
            "reconciliation_detail": (
                f"{result.rows_out} + {result.rejected_rows} + "
                f"{result.duplicates_removed} = {expected_out} vs {result.rows_in}"
            ),
        },
        "issues_by_field": issues_by_field,
        "field_null_counts": result.field_null_counts,
        "plan_distribution": result.plan_distribution,
        "rejected_details": [
            {
                "row_index": issue.row_index,
                "field": issue.field,
                "reason": issue.reason,
                "raw_value": issue.raw_value,
            }
            for issue in result.row_issues
        ],
    }

    if not result.cleaned.empty:
        report["spend_stats"] = {
            "total_monthly_spend": round(float(result.cleaned["monthly_spend"].sum()), 2),
            "avg_monthly_spend": round(float(result.cleaned["monthly_spend"].mean()), 2),
            "max_monthly_spend": round(float(result.cleaned["monthly_spend"].max()), 2),
        }

    return report


def format_quality_report_text(report: dict[str, Any]) -> str:
    """Render the quality report as human-readable text."""
    lines: list[str] = []
    lines.append("CSV ETL CLEANER — DATA QUALITY REPORT")
    lines.append("=" * 50)
    lines.append(f"Generated:   {report['generated_at']}")
    lines.append(f"Input file:  {report['input_file']}")
    lines.append("")
    summary = report["summary"]
    lines.append("ROW ACCOUNTING")
    lines.append("-" * 50)
    lines.append(f"Rows read (in):           {summary['rows_in']}")
    lines.append(f"Rows rejected:            {summary['rejected_rows']}")
    lines.append(f"Duplicates removed:       {summary['duplicates_removed']}")
    lines.append(f"Rows written (out):       {summary['rows_out']}")
    status = "OK" if summary["reconciliation_ok"] else "MISMATCH"
    lines.append(f"Reconciliation:           {status} ({summary['reconciliation_detail']})")
    lines.append("")

    lines.append("ISSUES BY FIELD")
    lines.append("-" * 50)
    if report["issues_by_field"]:
        for field_name, count in sorted(report["issues_by_field"].items()):
            lines.append(f"  {field_name}: {count}")
    else:
        lines.append("  (none)")
    lines.append("")

    lines.append("NULL / EMPTY OPTIONAL FIELDS (in cleaned output)")
    lines.append("-" * 50)
    for field_name, count in report["field_null_counts"].items():
        lines.append(f"  {field_name}: {count}")
    lines.append("")

    lines.append("PLAN DISTRIBUTION")
    lines.append("-" * 50)
    if report["plan_distribution"]:
        for plan, count in sorted(report["plan_distribution"].items()):
            lines.append(f"  {plan}: {count}")
    else:
        lines.append("  (no valid rows)")
    lines.append("")

    if "spend_stats" in report:
        stats = report["spend_stats"]
        lines.append("MONTHLY SPEND (cleaned rows)")
        lines.append("-" * 50)
        lines.append(f"  Total:   {stats['total_monthly_spend']:>12,.2f}")
        lines.append(f"  Average: {stats['avg_monthly_spend']:>12,.2f}")
        lines.append(f"  Max:     {stats['max_monthly_spend']:>12,.2f}")
        lines.append("")

    lines.append("REJECTED ROW DETAILS")
    lines.append("-" * 50)
    if report["rejected_details"]:
        for detail in report["rejected_details"]:
            lines.append(
                f"  row {detail['row_index']} | {detail['field']}: "
                f"{detail['reason']} (raw={detail['raw_value']!r})"
            )
    else:
        lines.append("  (none)")
    lines.append("")
    lines.append("=" * 50)
    lines.append("END OF REPORT")
    return "\n".join(lines) + "\n"


def write_outputs(result: ETLResult, outdir: Path, input_path: Path) -> None:
    outdir.mkdir(parents=True, exist_ok=True)

    cleaned = result.cleaned.copy()
    if not cleaned.empty:
        cleaned["signup_date"] = cleaned["signup_date"].dt.strftime("%Y-%m-%d")
    cleaned.to_csv(outdir / "cleaned.csv", index=False)

    report = build_quality_report(result, input_path)
    (outdir / "data_quality_report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (outdir / "data_quality_report.txt").write_text(
        format_quality_report_text(report),
        encoding="utf-8",
    )


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Clean, validate, dedupe, and report on a messy customer CSV."
    )
    parser.add_argument("--input", required=True, type=Path, help="Path to the raw input CSV.")
    parser.add_argument(
        "--outdir",
        required=True,
        type=Path,
        help="Directory for cleaned.csv and data-quality reports.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.input.exists():
        print(f"error: input file not found: {args.input}", file=sys.stderr)
        return 2

    raw = pd.read_csv(args.input, dtype=str, keep_default_na=False)
    result = run_etl(raw)
    write_outputs(result, args.outdir, args.input)

    print(f"Read {result.rows_in} rows -> wrote {result.rows_out} cleaned rows.")
    print(f"  duplicates removed: {result.duplicates_removed}")
    print(f"  rows rejected:      {result.rejected_rows}")
    print(f"Outputs written to: {args.outdir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
