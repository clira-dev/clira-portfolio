# Email Parser & Intent Classifier

**Routes a shared inbox automatically: each `.eml` comes out as one JSON document
with sender, links, and attachment metadata plus an intent of **lead /
support / spam / invoice** — RFC 822 parsing is stdlib-only, `pytest` green
offline, no API key.** This is the delivery template for the gig: *"parse
incoming email and route it to the right queue automatically."*

It parses raw `.eml` / RFC 822 messages, extracts structured metadata (sender,
subject, links, attachment info), and classifies intent via an LLM — with a
deterministic offline client so the test suite never touches the network.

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
- **`StubClient`** — a reference implementation that maps known fixture markers
  to fixed classifications so tests and a local run never need network access.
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

Built by [clira](https://clira.dev) — inbox routing that turns email into one clean JSON record.
