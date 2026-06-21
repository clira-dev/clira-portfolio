#!/usr/bin/env python3
"""Financial data cleaner.

Reads a raw, messy financial-transactions CSV and produces a normalized,
de-duplicated dataset plus summary tables and a validation report.

Design goals
------------
- **Robust parsing.** Real-world exports have inconsistent header casing,
  mixed date formats, and amounts written as ``$1,234.56`` or ``(45.00)``
  (parentheses = negative). We normalize all of these.
- **Safe de-duplication.** Exact duplicates (same date, amount, description,
  account) are removed. *Near*-duplicates (same key but, e.g., a slightly
  different amount or same amount/description on adjacent days) are never
  silently deleted -- they are FLAGGED for human review instead.
- **Auditability.** Every rejected row is reported with a reason, and a
  validation report records counts in/out, duplicates removed, and a simple
  balance check.

Usage
-----
    python clean_financials.py --input sample_messy_input.csv --outdir output

Dependencies: pandas + the Python standard library only.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pandas as pd

# --------------------------------------------------------------------------- #
# Column normalization
# --------------------------------------------------------------------------- #

# Map of canonical column name -> set of accepted aliases (compared lowercased,
# stripped, with spaces/underscores collapsed).
COLUMN_ALIASES: dict[str, set[str]] = {
    "date": {"date", "transaction date", "txn date", "posted", "posting date"},
    "description": {"description", "desc", "memo", "details", "narrative"},
    "amount": {"amount", "amt", "value", "transaction amount"},
    "category": {"category", "cat", "type", "classification"},
    "account": {"account", "acct", "account name", "account id"},
}


def _canonical_key(raw: str) -> str:
    """Reduce a header to a comparison key: lowercase, collapsed whitespace."""
    return re.sub(r"[\s_]+", " ", raw.strip().lower())


def normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Rename incoming columns to the canonical schema where recognized.

    Unrecognized columns are kept as-is (lowercased) so no data is lost.
    """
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
# Value parsing
# --------------------------------------------------------------------------- #

# Date formats we attempt, in priority order. pandas' generic parser is a final
# fallback but we prefer explicit formats for predictable behavior.
_DATE_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%d/%m/%Y",
    "%m-%d-%Y",
    "%d-%b-%Y",
    "%B %d, %Y",
    "%b %d, %Y",
    "%Y/%m/%d",
)


def parse_date(value: object) -> pd.Timestamp | None:
    """Parse a single date cell into a Timestamp, or None if unparseable."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null"}:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return pd.Timestamp(datetime.strptime(text, fmt))
        except ValueError:
            continue
    # Last resort: let pandas try, but suppress its dayfirst ambiguity warnings
    # by only accepting a clean parse.
    try:
        parsed = pd.to_datetime(text, errors="raise")
        return pd.Timestamp(parsed)
    except (ValueError, TypeError):
        return None


# Matches an optional currency symbol, digits/commas/dot, optionally wrapped in
# parentheses (accounting-style negative) and/or with a trailing/leading sign.
_AMOUNT_CLEAN_RE = re.compile(r"[^0-9.\-]")


def parse_amount(value: object) -> float | None:
    """Parse a monetary cell into a float, or None if unparseable.

    Handles: ``$1,234.56``, ``1,234.56``, ``(45.00)`` -> -45.00,
    ``-45.00``, ``USD 12.00``, trailing minus ``45.00-``.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Already numeric (and not a NaN float).
        return None if value != value else float(value)

    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null"}:
        return None

    negative = False
    # Accounting parentheses => negative.
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1]
    # Trailing minus (some exports do "45.00-").
    if text.endswith("-"):
        negative = True
        text = text[:-1]
    if text.startswith("-"):
        negative = True

    cleaned = _AMOUNT_CLEAN_RE.sub("", text)
    # Strip any stray internal minus signs now that sign is captured.
    cleaned = cleaned.replace("-", "")
    if cleaned in {"", "."}:
        return None
    try:
        amount = float(cleaned)
    except ValueError:
        return None
    return -amount if negative else amount


# --------------------------------------------------------------------------- #
# Cleaning pipeline
# --------------------------------------------------------------------------- #


@dataclass
class CleanResult:
    """Container for everything the pipeline produces."""

    cleaned: pd.DataFrame
    summary_by_month: pd.DataFrame
    summary_by_category: pd.DataFrame
    rows_in: int = 0
    rows_out: int = 0
    exact_duplicates_removed: int = 0
    near_duplicates_flagged: int = 0
    rejected: list[tuple[int, str]] = field(default_factory=list)


# Columns that together define an exact transaction identity.
_DEDUP_KEY = ["date", "amount", "description", "account"]


def clean(df: pd.DataFrame) -> CleanResult:
    """Run the full normalize -> parse -> validate -> dedup pipeline."""
    df = normalize_columns(df)
    rows_in = len(df)

    # Ensure expected columns exist so downstream access is safe.
    for col in ("date", "description", "amount"):
        if col not in df.columns:
            df[col] = pd.NA
    if "category" not in df.columns:
        df["category"] = "Uncategorized"
    if "account" not in df.columns:
        df["account"] = "Unknown"

    rejected: list[tuple[int, str]] = []
    records: list[dict[str, object]] = []

    for idx, row in df.iterrows():
        raw_date = row.get("date")
        raw_amount = row.get("amount")
        raw_desc = row.get("description")

        parsed_date = parse_date(raw_date)
        parsed_amount = parse_amount(raw_amount)

        reasons: list[str] = []
        if parsed_date is None:
            reasons.append(f"unparseable date {raw_date!r}")
        if parsed_amount is None:
            reasons.append(f"unparseable amount {raw_amount!r}")
        desc = (
            ""
            if raw_desc is None
            or str(raw_desc).strip().lower()
            in {
                "nan",
                "none",
                "null",
            }
            else str(raw_desc).strip()
        )
        if not desc:
            reasons.append("empty description")

        if reasons:
            rejected.append((int(idx) if isinstance(idx, int) else idx, "; ".join(reasons)))
            continue

        category = str(row.get("category") or "Uncategorized").strip() or "Uncategorized"
        account = str(row.get("account") or "Unknown").strip() or "Unknown"

        records.append(
            {
                "date": parsed_date.normalize(),
                "description": desc,
                "amount": round(parsed_amount, 2),
                "category": category,
                "account": account,
            }
        )

    valid = pd.DataFrame.from_records(
        records, columns=["date", "description", "amount", "category", "account"]
    )

    exact_removed = 0
    near_flagged = 0

    if not valid.empty:
        # Exact duplicates: identical across the full dedup key.
        dup_mask = valid.duplicated(subset=_DEDUP_KEY, keep="first")
        exact_removed = int(dup_mask.sum())
        valid = valid[~dup_mask].reset_index(drop=True)

        # Near-duplicates: same description + account + amount but a DIFFERENT
        # date within 3 days, OR same date + description + account but a small
        # amount difference. These are ambiguous, so flag rather than delete.
        valid["review_flag"] = ""
        valid = _flag_near_duplicates(valid)
        near_flagged = int((valid["review_flag"] != "").sum())

    cleaned = (
        valid.sort_values(["date", "description"]).reset_index(drop=True)
        if not valid.empty
        else valid
    )

    return CleanResult(
        cleaned=cleaned,
        summary_by_month=_summary_by_month(cleaned),
        summary_by_category=_summary_by_category(cleaned),
        rows_in=rows_in,
        rows_out=len(cleaned),
        exact_duplicates_removed=exact_removed,
        near_duplicates_flagged=near_flagged,
        rejected=rejected,
    )


def _flag_near_duplicates(df: pd.DataFrame) -> pd.DataFrame:
    """Annotate (never delete) rows that look like possible duplicates.

    Two heuristics, both conservative:
      1. Same (description, account, amount) on dates within 3 calendar days.
      2. Same (date, description, account) with amounts that differ by <= 1% .
    """
    df = df.copy()
    # Heuristic 1: same desc/account/amount, near-in-time.
    grp = df.groupby(["description", "account", "amount"], sort=False)
    for _, g in grp:
        if len(g) < 2:
            continue
        dates = g["date"].sort_values()
        spans = dates.diff().dropna()
        if any(span.days <= 3 for span in spans):
            df.loc[g.index, "review_flag"] = _append_flag(
                df.loc[g.index, "review_flag"], "possible-dup:near-date"
            )

    # Heuristic 2: same date/desc/account, near-equal amount.
    grp2 = df.groupby(["date", "description", "account"], sort=False)
    for _, g in grp2:
        if len(g) < 2:
            continue
        amounts = g["amount"].abs()
        lo, hi = amounts.min(), amounts.max()
        if lo > 0 and (hi - lo) / lo <= 0.01 and hi != lo:
            df.loc[g.index, "review_flag"] = _append_flag(
                df.loc[g.index, "review_flag"], "possible-dup:near-amount"
            )
    return df


def _append_flag(series: pd.Series, flag: str) -> pd.Series:
    """Append a flag token to each non-empty-aware cell in a flag series."""

    def _add(existing: str) -> str:
        if not existing:
            return flag
        tokens = set(existing.split("|"))
        tokens.add(flag)
        return "|".join(sorted(tokens))

    return series.map(_add)


def _summary_by_month(df: pd.DataFrame) -> pd.DataFrame:
    """Total/credit/debit/count per calendar month."""
    if df.empty:
        return pd.DataFrame(columns=["month", "total_amount", "credits", "debits", "transactions"])
    work = df.copy()
    work["month"] = work["date"].dt.strftime("%Y-%m")
    out = (
        work.groupby("month")
        .agg(
            total_amount=("amount", "sum"),
            credits=("amount", lambda s: s[s > 0].sum()),
            debits=("amount", lambda s: s[s < 0].sum()),
            transactions=("amount", "size"),
        )
        .reset_index()
    )
    out["total_amount"] = out["total_amount"].round(2)
    out["credits"] = out["credits"].round(2)
    out["debits"] = out["debits"].round(2)
    return out.sort_values("month").reset_index(drop=True)


def _summary_by_category(df: pd.DataFrame) -> pd.DataFrame:
    """Total/count per category, ordered by absolute magnitude."""
    if df.empty:
        return pd.DataFrame(columns=["category", "total_amount", "transactions"])
    out = (
        df.groupby("category")
        .agg(
            total_amount=("amount", "sum"),
            transactions=("amount", "size"),
        )
        .reset_index()
    )
    out["total_amount"] = out["total_amount"].round(2)
    return out.sort_values("total_amount", key=lambda s: s.abs(), ascending=False).reset_index(
        drop=True
    )


# --------------------------------------------------------------------------- #
# Reporting / output
# --------------------------------------------------------------------------- #


def build_validation_report(result: CleanResult, input_path: Path) -> str:
    """Render a human-readable validation report."""
    lines: list[str] = []
    lines.append("FINANCIAL DATA CLEANER — VALIDATION REPORT")
    lines.append("=" * 50)
    lines.append(f"Generated:        {datetime.now().isoformat(timespec='seconds')}")
    lines.append(f"Input file:       {input_path}")
    lines.append("")
    lines.append("ROW ACCOUNTING")
    lines.append("-" * 50)
    lines.append(f"Rows read (in):              {result.rows_in}")
    lines.append(f"Rows rejected:               {len(result.rejected)}")
    lines.append(f"Exact duplicates removed:    {result.exact_duplicates_removed}")
    lines.append(f"Rows written (out):          {result.rows_out}")
    lines.append(f"Near-duplicates flagged:     {result.near_duplicates_flagged}")
    # Reconciliation: in == out + rejected + exact_dupes_removed.
    expected = result.rows_out + len(result.rejected) + result.exact_duplicates_removed
    balanced = "OK" if expected == result.rows_in else "MISMATCH"
    lines.append(
        f"Reconciliation (in = out + rejected + dupes): {balanced} "
        f"({result.rows_out} + {len(result.rejected)} + "
        f"{result.exact_duplicates_removed} = {expected} vs {result.rows_in})"
    )
    lines.append("")

    lines.append("REJECTED ROWS (with reasons)")
    lines.append("-" * 50)
    if result.rejected:
        for idx, reason in result.rejected:
            lines.append(f"  row {idx}: {reason}")
    else:
        lines.append("  (none)")
    lines.append("")

    lines.append("BASIC BALANCE CHECKS")
    lines.append("-" * 50)
    if not result.cleaned.empty:
        total = result.cleaned["amount"].sum()
        credits = result.cleaned.loc[result.cleaned["amount"] > 0, "amount"].sum()
        debits = result.cleaned.loc[result.cleaned["amount"] < 0, "amount"].sum()
        lines.append(f"Total credits:   {credits:>14,.2f}")
        lines.append(f"Total debits:    {debits:>14,.2f}")
        lines.append(f"Net total:       {total:>14,.2f}")
        # Sanity: credits + debits should equal net.
        check = "OK" if abs((credits + debits) - total) < 0.005 else "MISMATCH"
        lines.append(f"Credits + debits = net total: {check}")
    else:
        lines.append("  (no valid rows to balance)")
    lines.append("")

    if result.near_duplicates_flagged:
        lines.append("ROWS FLAGGED FOR MANUAL REVIEW")
        lines.append("-" * 50)
        flagged = result.cleaned[result.cleaned["review_flag"] != ""]
        for _, r in flagged.iterrows():
            lines.append(
                f"  {r['date'].date()} | {r['amount']:>10,.2f} | "
                f"{r['description']} | {r['review_flag']}"
            )
        lines.append("")

    lines.append("=" * 50)
    lines.append("END OF REPORT")
    return "\n".join(lines) + "\n"


def write_outputs(result: CleanResult, outdir: Path, input_path: Path) -> None:
    """Write all output artifacts to *outdir*."""
    outdir.mkdir(parents=True, exist_ok=True)

    # cleaned.csv — dates as ISO strings for portability.
    cleaned = result.cleaned.copy()
    if not cleaned.empty:
        cleaned["date"] = cleaned["date"].dt.strftime("%Y-%m-%d")
    cleaned.to_csv(outdir / "cleaned.csv", index=False)

    result.summary_by_month.to_csv(outdir / "summary_by_month.csv", index=False)
    result.summary_by_category.to_csv(outdir / "summary_by_category.csv", index=False)

    report = build_validation_report(result, input_path)
    (outdir / "validation_report.txt").write_text(report, encoding="utf-8")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Clean, de-duplicate, and summarize a messy financial CSV."
    )
    parser.add_argument("--input", required=True, type=Path, help="Path to the raw input CSV.")
    parser.add_argument(
        "--outdir",
        required=True,
        type=Path,
        help="Directory to write cleaned data, summaries, and the report.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.input.exists():
        print(f"error: input file not found: {args.input}", file=sys.stderr)
        return 2

    # keep_default_na=False so we control NA handling explicitly; everything
    # comes in as strings for predictable parsing.
    raw = pd.read_csv(args.input, dtype=str, keep_default_na=False)
    result = clean(raw)
    write_outputs(result, args.outdir, args.input)

    print(f"Read {result.rows_in} rows -> wrote {result.rows_out} cleaned rows.")
    print(f"  exact duplicates removed: {result.exact_duplicates_removed}")
    print(f"  near-duplicates flagged:  {result.near_duplicates_flagged}")
    print(f"  rows rejected:            {len(result.rejected)}")
    print(f"Outputs written to: {args.outdir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
