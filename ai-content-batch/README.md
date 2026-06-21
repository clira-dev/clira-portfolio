# AI Content Batch Generator

**Turns a sparse product catalog CSV into publish-ready descriptions and SEO
metadata for every SKU in one pass — length-capped to storefront limits, with a
reproducible offline run (`pytest` green, no API key).** This is the delivery
template for the gig: *"use AI to generate product copy and SEO fields for our
whole catalog."*

It reads a product catalog CSV and batch-generates descriptions and SEO metadata
from a prompt template using an LLM, with defensive JSON parsing, field
normalization, and a deterministic offline client (`StubClient`) so the test
suite and a quick local run never touch the network — the same client doubles as
a reference implementation of the `LLMClient` interface you swap for production
Claude.

---

## What it does

Given a CSV of catalog items (SKU, name, category, features, keywords), the
tool:

1. **Reads and validates the input CSV** — required columns are checked per row
   before any API calls are made.
2. **Builds prompts from a template** — fills placeholders for product facts,
   tone, and target keywords.
3. **Calls an LLM per row** — `AnthropicClient` (Claude) in production, or a
   deterministic `StubClient` when no API key is set.
4. **Parses defensively** — strips markdown fences, repairs common JSON
   mistakes, and retries once if the response is malformed.
5. **Normalizes output** — trims and caps description/title/meta lengths for
   storefront and SEO limits.
6. **Writes an enriched CSV** — original columns plus `product_description`,
   `seo_title`, `seo_meta_description`, and `generation_status`.

**Business value:** turn a sparse product feed into publish-ready copy and SEO
metadata at scale — without manual rewrites for every SKU.

---

## How to run

```bash
pip install -r requirements.txt

# Optional: use real Claude generation (claude-opus-4-8)
export ANTHROPIC_API_KEY="sk-ant-..."

python content_batch.py sample_items.csv --output output/enriched.csv
```

Without `ANTHROPIC_API_KEY`, the CLI uses `StubClient` (a reference
implementation of the `LLMClient` interface) and writes deterministic sample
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
- `python content_batch.py sample_items.csv` writes `output/enriched.csv` with
  three rows and `generation_status=ok` on each.
- No secrets are committed; the API key is read from `ANTHROPIC_API_KEY` only.

The committed `output/sample_output.csv` is the exact result of running the
batch generator on `sample_items.csv` via `StubClient`.

---

## Project layout

```
ai-content-batch/
├── content_batch.py       # batch pipeline + CLI
├── requirements.txt       # anthropic + pytest
├── sample_items.csv       # realistic catalog input
├── test_content_batch.py  # offline pytest suite
├── output/
│   └── sample_output.csv  # committed before/after demo output
└── README.md
```

---

## Architecture notes

- **`LLMClient`** — pluggable interface; swap `AnthropicClient` for another
  provider or a mock in tests.
- **`StubClient`** — a reference implementation that returns fixed JSON per SKU
  so tests and a local run never need network access.
- **Template-driven prompts** — pass `--template` for client-specific copy
  rules while keeping the same CSV contract.
- **Row-level status** — failed generations are marked `error` instead of
  aborting the whole batch.

---

## Input / output schema

**Input columns** (required unless noted):

| Column | Description |
|--------|-------------|
| `sku` | Unique product identifier |
| `product_name` | Display name |
| `category` | Store category |
| `key_features` | Pipe- or comma-separated feature list |
| `target_keywords` | Comma-separated SEO keywords |
| `brand_tone` | Optional voice hint (defaults to `professional`) |

**Generated columns:**

| Column | Description |
|--------|-------------|
| `product_description` | 2–3 sentence product page copy (max 320 chars) |
| `seo_title` | Search title (max 60 chars) |
| `seo_meta_description` | Meta description (max 155 chars) |
| `generation_status` | `ok` or `error` |

---

## Sample input → output

**Input** (`sample_items.csv`): three catalog rows — earbuds, water bottle,
and desk lamp — with features and keywords.

**Output** (`output/sample_output.csv`): the same rows enriched with
descriptions and SEO fields generated from the stub payloads.

---

Built by [clira](https://clira.dev) — production-quality AI delivery, tested and reproducible.
