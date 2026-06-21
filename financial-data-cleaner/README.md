# Financial Data Cleaner

**On the bundled 26-row export: 22 clean rows out, 1 exact duplicate removed, 3
rows rejected, 6 near-duplicates flagged for review (never silently deleted) — a
reconciliation line and a balance check both read OK.** It turns a messy
financial-transactions CSV into a clean, de-duplicated dataset with summary tables
and an auditable validation report.

It is intentionally dependency-light: **pandas + the Python standard library only.**

---

## What it does

Given a raw export (the kind you actually get from banks, accounting tools, and
spreadsheets), the tool:

1. **Normalizes the schema** — maps inconsistent headers (`Transaction Date`,
   `DESCRIPTION`, `Acct`, …) onto a canonical set: `date`, `description`,
   `amount`, `category`, `account`. Unrecognized columns are preserved, not dropped.
2. **Parses dates** across mixed formats — `2025-01-03`, `01/05/2025`,
   `Jan 06, 2025`, `10-Jan-2025`, `2025/01/16`, and more.
3. **Parses amounts** robustly — handles `$1,234.56`, `1,234.56`, thousands
   separators, currency symbols, trailing-minus (`85.20-`), and accounting-style
   parentheses negatives (`(45.00)` → `-45.00`).
4. **De-duplicates safely:**
   - **Exact duplicates** (identical `date` + `amount` + `description` + `account`)
     are removed, keeping the first occurrence.
   - **Near-duplicates** (e.g. the same charge a day apart, or two same-day charges
     whose amounts differ by ≤ 1%) are **flagged for manual review, never deleted.**
     See the safety note below.
5. **Summarizes** — totals, credits, debits, and transaction counts **by month**
   and **by category**.
6. **Validates and reports** — row counts in/out, exact duplicates removed,
   near-duplicates flagged, every rejected row with its reason, a reconciliation
   check (`in == out + rejected + duplicates`), and basic balance checks.

Rows that cannot be cleaned (unparseable date, unparseable amount, or empty
description) are **rejected with a reason** rather than silently dropped or
guessed at.

---

## How to run

```bash
pip install pandas
python clean_financials.py --input sample_messy_input.csv --outdir output
```

Outputs are written to `--outdir`:

| File | Contents |
| --- | --- |
| `cleaned.csv` | Normalized, de-duplicated transactions (with a `review_flag` column). |
| `summary_by_month.csv` | Total / credits / debits / count per calendar month. |
| `summary_by_category.csv` | Total / count per category, ranked by magnitude. |
| `validation_report.txt` | Human-readable audit of the run. |

### Run the tests

```bash
pip install pandas pytest
pytest -q
```

---

## Acceptance / "done"

A run is considered correct when:

- The script exits 0 and writes all four output files.
- The validation report's reconciliation line reads **OK**
  (`rows_in == rows_out + rejected + exact_duplicates_removed`).
- The balance check reads **OK** (`credits + debits == net total`).
- `pytest` passes — covering amount parsing (incl. negatives), date parsing,
  dedup counts, rejected-row handling, and the "flag, don't delete" near-duplicate
  behavior.

On the bundled `sample_messy_input.csv` (26 rows): **22 cleaned rows, 1 exact
duplicate removed, 3 rows rejected, 6 near-duplicates flagged.** The committed
`output/` directory contains that exact run.

---

## Safety note — why near-duplicates are flagged, not deleted

Silent de-duplication is dangerous with money. Two coffee purchases of the same
amount on adjacent days, or two same-day charges that differ by a cent, are often
**legitimate distinct transactions** — but sometimes a double-post. The tool cannot
know which without context it does not have.

So the rule is: **only remove rows that are byte-for-byte identical on the full
key; everything merely *similar* is kept and flagged** in the `review_flag` column
(`possible-dup:near-date`, `possible-dup:near-amount`). A human reviews the short
flagged list in the validation report. This keeps the cleaning lossless and
auditable — no money silently disappears, and no real transaction is destroyed on
a guess.

---

## Project layout

```
financial-data-cleaner/
├── clean_financials.py        # the tool (CLI: --input, --outdir)
├── sample_messy_input.csv     # realistic messy sample (~25 rows)
├── test_clean_financials.py   # pytest suite
├── output/                    # committed real outputs from the sample run
│   ├── cleaned.csv
│   ├── summary_by_month.csv
│   ├── summary_by_category.csv
│   └── validation_report.txt
└── README.md
```

---

Built by [clira](https://clira.dev) — financial data cleaning that flags, never silently deletes.
