# AI Invoice AP Automation

**Catches the total mismatch before you pay it: messy vendor invoices come out
as an approval-ready payment record plus a coded exceptions report, with
`subtotal + tax ≈ total` enforced to the cent — `pytest` green offline, no API
key.** This is the delivery template for the gig: *"use AI to automate invoice
processing and AP approval workflows."*

It automates accounts-payable intake — invoice text is extracted with an LLM,
validated for arithmetic and required AP fields, then emitted as an
`approved_for_payment` / `needs_review` / `rejected` record alongside a
structured exceptions report for anything a human must see.

---

## What it does

Given raw invoice text (email forwards, OCR dumps, or pasted PDF content), the
tool:

1. **Builds a strict extraction prompt** — asks the model for AP fields:
   `invoice_number`, `vendor_name`, `invoice_date`, `due_date`, `currency`,
   `po_reference`, `payment_terms`, `line_items[]`, `subtotal`, `tax`, `total`.
2. **Calls an LLM** — `AnthropicClient` (Claude `claude-opus-4-8`) in production,
   or a deterministic `StubClient` when no API key is set.
3. **Parses defensively** — strips markdown fences, repairs common JSON mistakes,
   and retries once if the response is malformed.
4. **Validates AP rules** — checks required fields, line-item sums, and
   `subtotal + tax ≈ total` (within one cent); flags negative amounts and
   date inconsistencies.
5. **Emits an approval record** — status `approved_for_payment`, `needs_review`,
   or `rejected` with amounts, line items, and confidence metadata.
6. **Emits an exceptions report** — coded exceptions (`TOTAL_MISMATCH`,
   `MISSING_REQUIRED_FIELD`, etc.) with severity for AP clerks and auditors.

**Business value:** cut manual invoice entry, catch total mismatches before
payment, and route only exceptions to reviewers — ready for ERP import or
approval queues.

---

## How to run

```bash
pip install -r requirements.txt

# Optional: use real Claude extraction (claude-opus-4-8)
export ANTHROPIC_API_KEY="DEMO-PLACEHOLDER"

python invoice_ap.py sample_invoice.txt
```

Without `ANTHROPIC_API_KEY`, the CLI uses `StubClient` (a reference
implementation of the `LLMClient` interface) and prints deterministic sample
output — so the run is reproducible offline and in CI.

### Run the tests (offline — no API key or network)

```bash
pip install -r requirements.txt
python -m pytest -q
```

---

## Acceptance / "done"

A run is considered correct when:

- `python -m pytest -q` passes offline using `StubClient`.
- `python invoice_ap.py sample_invoice.txt` prints valid JSON with
  `approval_record` and `exceptions_report`.
- The sample approval record is `approved_for_payment` with `total_adds_up: true`.
- No secrets are committed; the API key is read from `ANTHROPIC_API_KEY` only.

The committed `output/` files are the exact approval record and exceptions
report from running on `sample_invoice.txt` via `StubClient`.

---

## Project layout

```
ai-invoice-ap-automation/
├── invoice_ap.py          # AP pipeline + CLI
├── requirements.txt       # anthropic + pytest
├── sample_invoice.txt     # realistic messy vendor invoice
├── test_invoice_ap.py     # offline pytest suite
├── output/
│   ├── sample_approval_record.json
│   └── sample_exceptions_report.json
└── README.md
```

---

## Architecture notes

- **`LLMClient`** — pluggable interface; swap `AnthropicClient` for another
  provider or a mock in tests.
- **`StubClient`** — a reference implementation that returns fixed JSON keyed on
  invoice markers so tests and a local run never need network access.
- **Two-artifact output** — `approval_record` for payment systems;
  `exceptions_report` for exception queues and audit trails.
- **Never crashes on bad input** — empty text degrades to null-filled extraction
  with blocking validation exceptions.

---

## Sample input → output

**Input** (`sample_invoice.txt`): a Harborline Office Supply invoice with mixed
formatting, PO reference, and tax line ($2,587.00 + $206.96 = $2,793.96).

**Output** (`output/sample_approval_record.json`): structured AP record with
four line items, `approved_for_payment` status, and validated totals.

**Output** (`output/sample_exceptions_report.json`): empty exceptions list when
validation passes.

---

Built by [clira](https://clira.dev) — AP automation that validates the money before it moves.
