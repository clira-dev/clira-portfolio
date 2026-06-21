# PDF Table Extractor

A production-minded Python tool that turns PDF-extracted plain text into
structured JSON — header fields plus line-item tables — with deterministic
table parsing, optional Claude refinement, and arithmetic validation so bad
extractions are caught before they reach your database.

It is the reusable delivery template for the common freelance gig: *"extract
tables and key fields from PDF documents into clean JSON."*

---

## What it does

Given text extracted from a PDF (the column-aligned, whitespace-heavy output
you get from `pdftotext`, PyMuPDF, or cloud OCR), the tool:

1. **Cleans PDF artifacts** — strips page headers (`Page 1 of 2`), form feeds,
   and trailing whitespace common in text-layer exports.
2. **Parses tables deterministically** — locates SKU/line-item tables between
   separator rows and splits fixed-width columns on multi-space gaps.
3. **Extracts header fields** — pulls PO number, vendor, buyer, dates,
   currency, and terms via targeted regex patterns.
4. **Refines with an LLM (optional)** — `AnthropicClient` (Claude) merges and
   corrects the rule-based result; `StubClient` provides deterministic output
   when no API key is set.
5. **Validates arithmetic** — checks that line items sum to subtotal and
   `subtotal + tax + shipping ≈ total` (within one cent).
6. **Returns confidence + validation** — a simple score and issue list so
   downstream code can route low-confidence extractions to human review.

**Business value:** automate purchase-order intake, invoice processing, and
packing-slip reconciliation — turn PDF exports into ERP-ready JSON without
manual re-keying.

---

## How to run

```bash
pip install -r requirements.txt

# Optional: use real Claude extraction (claude-opus-4-8)
export ANTHROPIC_API_KEY="sk-ant-..."

python pdf_table_extractor.py sample_purchase_order.txt
```

Without `ANTHROPIC_API_KEY`, the CLI uses `StubClient` and prints the
deterministic sample output — useful for demos and CI.

### Run the tests (offline — no API key or network)

```bash
pip install -r requirements.txt
python -m pytest -q
```

---

## Acceptance / "done"

A run is considered correct when:

- `python -m pytest -q` passes offline using `StubClient` and rule-based parsing.
- `python pdf_table_extractor.py sample_purchase_order.txt` prints valid structured JSON.
- The validation block reports `total_adds_up: true` on the bundled sample.
- No secrets are committed; the API key is read from `ANTHROPIC_API_KEY` only.

The committed `output/sample_output.json` is the exact result of running the
extractor on `sample_purchase_order.txt` via `StubClient`.

---

## Project layout

```
pdf-table-extractor/
├── pdf_table_extractor.py      # extraction pipeline + CLI
├── requirements.txt            # anthropic + pytest
├── sample_purchase_order.txt     # realistic PDF-extracted PO input
├── test_pdf_table_extractor.py   # offline pytest suite
├── output/
│   └── sample_output.json      # committed demo output
└── README.md
```

---

## Architecture notes

- **Rule-based first** — table rows and totals are parsed without network
  access; the LLM pass only refines ambiguous fields.
- **`LLMClient`** — pluggable interface; swap `AnthropicClient` for another
  provider or a mock in tests.
- **`StubClient`** — returns fixed JSON for the bundled sample so tests and
  portfolio demos never need network access.
- **Repair path** — heuristic JSON fixes (trailing commas, fence stripping)
  first; one LLM repair call if still unparseable.
- **Never crashes on bad input** — empty text and garbage JSON degrade to
  null-filled output with a low confidence score.

---

## Sample input → output

**Input** (`sample_purchase_order.txt`): a purchase order as plain text from a
PDF export — fixed-width SKU table, page header, and footer totals.

**Output** (`output/sample_output.json`): structured JSON with four line items,
validated totals (`$563.00 + $47.86 + $25.00 = $635.86`), and confidence
metadata.

---

Built by [clira](https://clira.dev) — AI delivery for teams that need production-quality code, not demos.
