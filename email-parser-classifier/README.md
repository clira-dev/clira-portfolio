# Email Parser & Intent Classifier

A small, production-minded Python tool that parses raw `.eml` / RFC 822 email
messages, extracts structured metadata (sender, subject, links, attachment info),
and classifies intent into **lead**, **support**, **spam**, or **invoice** using
an LLM — with a deterministic offline stub so tests and portfolio demos never
need network access.

It is the reusable delivery template for the common freelance gig: *"parse
incoming email and route it to the right queue automatically."*

---

## What it does

Given a raw email file (the kind you get from maildir exports, SES/SendGrid
webhooks, or `.eml` attachments), the tool:

1. **Parses RFC 822 structure** — reads headers and multipart bodies with the
   Python standard library `email` module.
2. **Extracts sender metadata** — display name, normalized email address, and
   the raw `From` header.
3. **Collects links** — unique HTTP(S) URLs from the plain-text or HTML body.
4. **Surfaces attachment metadata** — filename, MIME type, and decoded byte
   size (without writing files to disk).
5. **Classifies intent via LLM** — `AnthropicClient` (Claude) in production,
   or a deterministic `StubClient` when no API key is set.
6. **Returns a single JSON document** — parsed fields plus a
   `classification` block (`intent`, `confidence`, `reasoning`).

**Business value:** triage shared inboxes, support queues, and lead capture
forms automatically — route sales inquiries to CRM, tickets to Zendesk, spam to
quarantine, and invoices to accounts payable without manual sorting.

---

## How to run

```bash
pip install -r requirements.txt

# Optional: use real Claude classification (claude-opus-4-8)
export ANTHROPIC_API_KEY="sk-ant-..."

python email_parser.py sample_email.eml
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

- `python -m pytest -q` passes offline using `StubClient`.
- `python email_parser.py sample_email.eml` prints valid structured JSON.
- The bundled sample classifies as `lead` with attachment and link metadata present.
- No secrets are committed; the API key is read from `ANTHROPIC_API_KEY` only.

The committed `output/sample_output.json` is the exact result of running the
parser on `sample_email.eml` via `StubClient`.

---

## Project layout

```
email-parser-classifier/
├── email_parser.py        # parse + classify pipeline + CLI
├── requirements.txt       # anthropic + pytest
├── sample_email.eml       # realistic inbound lead email
├── fixtures/              # support, spam, and invoice .eml fixtures for tests
├── test_email_parser.py   # offline pytest suite
├── output/
│   └── sample_output.json # committed before/after demo output
└── README.md
```

---

## Architecture notes

- **`parse_email`** — stdlib-only parsing; no external MIME libraries required.
- **`LLMClient`** — pluggable interface; swap `AnthropicClient` for another
  provider or a mock in tests.
- **`StubClient`** — maps known fixture markers to fixed classifications so
  tests and portfolio demos never need network access.
- **Intent taxonomy** — four queues (`lead`, `support`, `spam`, `invoice`)
  cover the majority of shared-inbox routing rules; extend via prompt or
  post-processing.
- **Never crashes on bad input** — malformed bytes degrade to empty fields with
  a low-confidence fallback classification.

---

## Sample input → output

**Input** (`sample_email.eml`): a multipart lead email with plain-text body,
two scheduling links, and a PDF attachment.

**Output** (`output/sample_output.json`): structured JSON with sender
`jordan.lee@northwind-analytics.com`, extracted links, attachment metadata, and
`classification.intent: "lead"`.

---

Built by [clira](https://clira.dev) — AI delivery for teams that need production-quality code, not demos.
