# AI Support Ticket Triage

**Every inbound ticket comes out tagged (category, urgency, sentiment, priority
score), routed to a team with an SLA, and pre-loaded with a draft reply — schema
validation means bad model output never breaks the queue. `pytest` green offline,
no API key.** This is the delivery template for the gig: *"use AI to triage
support tickets and draft first responses."*

It classifies and prioritizes support tickets and emails, then drafts a suggested
customer reply using an LLM, with defensive JSON parsing and schema validation so
a malformed model response degrades to a low-confidence result instead of a
crash.

---

## What it does

Given raw ticket text (forwarded emails, helpdesk exports, or pasted chat
transcripts), the tool:

1. **Builds a strict triage prompt** — asks the model for a fixed JSON schema:
   `category`, `urgency`, `sentiment`, `priority_score`, `summary`,
   `key_issues[]`, `suggested_reply`, and `routing` (team, SLA, escalate).
2. **Calls an LLM** — `AnthropicClient` (Claude) in production, or a
   deterministic `StubClient` when no API key is set.
3. **Parses defensively** — strips markdown fences, repairs common JSON
   mistakes, and retries once if the response is malformed.
4. **Normalizes enums and routing** — coerces categories/urgency/sentiment to
   allowed values and fills sensible SLA defaults per urgency level.
5. **Validates the result** — checks schema constraints and flags thin replies
   or missing routing metadata.
6. **Returns confidence + validation** — a simple score so downstream code can
   route low-confidence triage to human review.

**Business value:** cut first-response time, keep queues prioritized correctly,
and give agents a solid draft reply before they open the ticket — without
manual tagging or copy-paste templates.

---

## How to run

```bash
pip install -r requirements.txt

# Optional: use real Claude triage (claude-opus-4-8)
export ANTHROPIC_API_KEY="sk-ant-..."

python triage.py sample_ticket.txt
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
- `python triage.py sample_ticket.txt` prints valid structured JSON.
- The sample classifies as `billing` / `high` / `frustrated` with a non-empty
  `suggested_reply`.
- No secrets are committed; the API key is read from `ANTHROPIC_API_KEY` only.

The committed `output/sample_output.json` is the exact result of running the
triage tool on `sample_ticket.txt` via `StubClient`.

---

## Project layout

```
ai-support-triage/
├── triage.py              # triage pipeline + CLI
├── requirements.txt       # anthropic + pytest
├── sample_ticket.txt      # realistic billing escalation input
├── test_triage.py         # offline pytest suite
├── output/
│   └── sample_output.json # committed before/after demo output
└── README.md
```

---

## Architecture notes

- **`LLMClient`** — pluggable interface; swap `AnthropicClient` for OpenAI,
  a local model, or a mock in tests.
- **`StubClient`** — a reference implementation that returns fixed JSON for the
  bundled sample so tests and a local run never need network access.
- **Repair path** — heuristic fixes (trailing commas, fence stripping) first;
  one LLM repair call if still unparseable.
- **Never crashes on bad input** — empty text, garbage JSON, and API errors
  degrade to safe defaults with a low confidence score.

---

## Sample input → output

**Input** (`sample_ticket.txt`): a frustrated customer email about a duplicate
Pro plan charge, unanswered in-app chat, and a chargeback threat.

**Output** (`output/sample_output.json`): structured triage with
`category: billing`, `urgency: high`, `sentiment: frustrated`,
`priority_score: 82`, three extracted key issues, routing to the billing team
with a 4-hour SLA, and a professional draft reply addressing refund and
escalation.

---

Built by [clira](https://clira.dev) — triage that routes, scores, and drafts the reply.
