# AI Lead-Gen Pipeline

**Turns raw scraped company data into ranked leads with a personalized email,
subject line, and LinkedIn opener per row — enrichment and priority scoring run
before any LLM call, `pytest` green offline, no API key.** This is the delivery
template for the gig: *"build an AI pipeline that turns scraped company data into
personalized outreach at scale."*

It reads raw B2B lead data (company, website, research notes), enriches each row
with structured fields (domain, industry, employee band, tech signals, priority
score), then generates personalized cold-outreach drafts via an LLM — with
defensive JSON parsing, field normalization, and a deterministic offline client
so the test suite never touches the network.

---

## What it does

Given a CSV of raw leads (company name, website, notes, optional contact), the
tool:

1. **Reads and validates the input CSV** — required columns are checked per row
   before any API calls are made.
2. **Enriches each lead** — extracts domain, infers industry and employee band,
   detects tech-stack signals, and computes a priority score.
3. **Builds prompts from a template** — fills placeholders with enriched facts
   and contact context.
4. **Calls an LLM per lead** — `AnthropicClient` (Claude) in production, or a
   deterministic `StubClient` when no API key is set.
5. **Parses defensively** — strips markdown fences, repairs common JSON
   mistakes, and retries once if the response is malformed.
6. **Writes an enriched CSV** — original columns plus structured fields,
   `subject_line`, `email_body`, `linkedin_opener`, and `generation_status`.

**Business value:** turn messy site-scrape or list-buy data into ranked,
personalized outreach drafts — without manual research for every prospect.

---

## How to run

```bash
pip install -r requirements.txt

# Optional: use real Claude generation (claude-opus-4-8)
export ANTHROPIC_API_KEY="DEMO-PLACEHOLDER"

python leadgen.py sample_leads.csv --output output/leads_with_drafts.csv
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
- `python leadgen.py sample_leads.csv` writes `output/leads_with_drafts.csv` with
  three rows and `generation_status=ok` on each.
- No secrets are committed; the API key is read from `ANTHROPIC_API_KEY` only.

The committed `output/sample_output.csv` is the exact result of running the
pipeline on `sample_leads.csv` via `StubClient`.

---

## Project layout

```
ai-leadgen-pipeline/
├── leadgen.py             # enrichment + draft pipeline + CLI
├── requirements.txt       # anthropic + pytest
├── sample_leads.csv       # realistic lead input
├── test_leadgen.py        # offline pytest suite
├── output/
│   └── sample_output.csv  # committed before/after demo output
└── README.md
```

---

## Architecture notes

- **`LLMClient`** — pluggable interface; swap `AnthropicClient` for another
  provider or a mock in tests.
- **`StubClient`** — a reference implementation that returns fixed JSON per lead
  ID so tests and a local run never need network access.
- **Rule-based enrichment** — stdlib-only parsing for domain, industry, tech
  signals, and priority scoring before the LLM call.
- **Template-driven prompts** — pass `--template` for client-specific voice
  rules while keeping the same CSV contract.
- **Row-level status** — failed generations are marked `error` instead of
  aborting the whole batch.

---

## Input / output schema

**Input columns** (required unless noted):

| Column | Description |
|--------|-------------|
| `lead_id` | Unique lead identifier |
| `company_name` | Target company |
| `website` | URL or bare domain |
| `raw_notes` | Free-text research / scrape notes |
| `contact_name` | Optional recipient name |
| `contact_title` | Optional recipient title |

**Enriched columns:**

| Column | Description |
|--------|-------------|
| `domain` | Normalized website host |
| `industry` | Inferred vertical (logistics, healthcare, retail, …) |
| `employee_band` | Size band parsed from notes |
| `tech_signals` | Detected stack keywords |
| `priority_score` | 0–100 outreach priority |

**Generated columns:**

| Column | Description |
|--------|-------------|
| `subject_line` | Email subject (max 80 chars) |
| `email_body` | Cold email body (max 480 chars) |
| `linkedin_opener` | Connection note (max 280 chars) |
| `generation_status` | `ok` or `error` |

---

## Sample input → output

**Input** (`sample_leads.csv`): three B2B leads — a logistics SaaS, a health-tech
clinic network, and a DTC retailer — with website URLs and research notes.

**Output** (`output/sample_output.csv`): the same rows enriched with structured
fields and personalized outreach drafts generated from the stub payloads.

---

Built by [clira](https://clira.dev) — outreach pipelines that rank before they write.
