# CSV ETL Cleaner

**On the bundled 21-row export: 14 clean rows out, 2 exact duplicates removed, 5
rows rejected with a reason — and a reconciliation flag that proves `rows_in ==
rows_out + rejected + duplicates`. `pytest` green offline.** This is the delivery
template for the gig: *"clean and normalize this CSV so we can load it into our
database."*

It turns a messy customer or subscription export into a schema-validated,
de-duplicated dataset plus a structured data-quality report — rejecting bad rows
with explicit reasons instead of silently guessing.

---

## What it does

Given a raw export (the kind you actually get from CRMs, billing tools, and
spreadsheet handoffs), the pipeline:

1. **Normalizes the schema** — maps inconsistent headers (`Customer ID`,
   `FULL NAME`, `Email Address`, `Join Date`, `MRR`, …) onto a canonical set:
   `record_id`, `full_name`, `email`, `phone`, `signup_date`, `plan`,
   `monthly_spend`.
2. **Validates required fields** — rejects rows with missing names, invalid
   emails, or unparseable signup dates instead of silently guessing.
3. **Normalizes types** — emails lowercased, names title-cased, phones in E.164,
   plans mapped to `free` / `pro` / `enterprise`, amounts parsed from `$1,200.00`,
   `(45.00)`, `49.00-`, and `USD 55.00`.
4. **De-duplicates** — exact duplicates on normalized `email` are removed,
   keeping the first occurrence.
5. **Reports data quality** — row counts in/out, issues by field, optional-field
   null counts, plan distribution, spend stats, and per-row rejection details.

Rows that fail validation are **rejected with a reason** in the quality report
rather than silently dropped or coerced beyond safe defaults.

---

## How to run

```bash
pip install -r requirements.txt
python csv_etl_cleaner.py --input sample_messy_input.csv --outdir output
```

Outputs are written to `--outdir`:

| File | Contents |
| --- | --- |
| `cleaned.csv` | Normalized, de-duplicated customer records. |
| `data_quality_report.json` | Machine-readable quality metrics and rejection details. |
| `data_quality_report.txt` | Human-readable audit of the run. |

### Run the tests (offline — no API key or network)

```bash
pip install -r requirements.txt
python -m pytest -q
```

---

## Acceptance / "done"

A run is considered correct when:

- The script exits 0 and writes all three output files.
- The quality report's reconciliation flag is **true**
  (`rows_in == rows_out + rejected_rows + duplicates_removed`).
- `python -m pytest -q` passes offline on the bundled fixture.
- No secrets are committed; any future API integrations should read keys from
  environment variables only.

On the bundled `sample_messy_input.csv` (21 rows): **14 cleaned rows, 2 exact
duplicates removed, 5 rows rejected.** The committed `output/` directory
contains that exact run.

---

## Safety note — validate, don't guess

Bad customer data is expensive to fix downstream. Unparseable dates, malformed
emails, and invalid phone numbers are **rejected with explicit reasons** so
import jobs can route them to human review. Optional fields (`record_id`,
`phone`) may be empty in the cleaned output; required fields must pass
validation or the row is excluded.

Duplicate removal uses a single, auditable key (`email` after normalization).
Near-duplicates with different emails are never silently merged.

---

## Project layout

```
csv-etl-cleaner/
├── csv_etl_cleaner.py         # ETL pipeline + CLI (--input, --outdir)
├── requirements.txt           # pandas + pytest
├── sample_messy_input.csv     # realistic messy sample (21 rows)
├── test_csv_etl_cleaner.py    # offline pytest suite
├── output/                    # committed real outputs from the sample run
│   ├── cleaned.csv
│   ├── data_quality_report.json
│   └── data_quality_report.txt
└── README.md
```

---

## Sample input → output

**Input** (`sample_messy_input.csv`): mixed header casing, duplicate customers,
invalid emails, bad dates, accounting-style amounts, and plan alias values
(`Professional`, `Business`, `Starter`).

**Output** (`output/cleaned.csv`): 14 validated rows with ISO dates, normalized
emails, E.164 phones, and canonical plan tiers — plus a quality report
documenting every rejection and duplicate removal.

---

Built by [clira](https://clira.dev) — data pipelines that reject bad rows instead of guessing.
