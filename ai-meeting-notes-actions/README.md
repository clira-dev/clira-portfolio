# AI Meeting Notes & Action Items

**Turns an hour-long transcript into a one-page brief plus a task table where
every action item carries an owner, an ISO due date, and a priority — `pytest`
green offline, no API key.** This is the delivery template for the gig: *"use AI
to process meeting recordings/transcripts and extract action items."*

It turns raw meeting transcripts into structured summaries, decisions, and action
items using an LLM, with defensive JSON parsing and a shareable markdown brief
rendered deterministically (no second model call).

---

## What it does

Given raw transcript text (Zoom exports, Otter.ai dumps, or pasted notes), the
tool:

1. **Builds a strict extraction prompt** — asks the model for a fixed JSON
   schema: `meeting_title`, `meeting_date`, `attendees`, `summary`,
   `topics_discussed`, `decisions[]`, and `action_items[]` (task, owner, due,
   priority).
2. **Calls an LLM** — `AnthropicClient` (Claude) in production, or a
   deterministic `StubClient` when no API key is set.
3. **Parses defensively** — strips markdown fences, repairs common JSON
   mistakes, and retries once if the response is malformed.
4. **Normalizes fields** — coerces dates, priorities, and owner names; fills
   sensible defaults for missing values.
5. **Validates the result** — checks schema constraints and flags unassigned
   owners or missing due dates.
6. **Renders a markdown brief** — a one-page summary stakeholders can paste
   into Slack, Notion, or email without touching the JSON.

**Business value:** stop re-reading hour-long transcripts, never lose a
commitment buried in chat, and give every attendee a clear action list with
owners and deadlines — before the meeting room clears.

---

## How to run

```bash
pip install -r requirements.txt

# Optional: use real Claude extraction (claude-opus-4-8)
export ANTHROPIC_API_KEY="DEMO-PLACEHOLDER"

python meeting_notes.py sample_transcript.txt

# Write JSON + markdown brief to output/
python meeting_notes.py sample_transcript.txt --output-dir output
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
- `python meeting_notes.py sample_transcript.txt` prints valid structured JSON.
- The sample extracts five action items with owners and ISO due dates.
- `output/sample_brief.md` renders a readable brief with decisions and a task table.
- No secrets are committed; the API key is read from `ANTHROPIC_API_KEY` only.

The committed `output/sample_output.json` and `output/sample_brief.md` are the
exact result of running the processor on `sample_transcript.txt` via
`StubClient`.

---

## Project layout

```
ai-meeting-notes-actions/
├── meeting_notes.py         # processor pipeline + CLI
├── requirements.txt         # anthropic + pytest
├── sample_transcript.txt    # realistic product-planning transcript
├── test_meeting_notes.py    # offline pytest suite
├── output/
│   ├── sample_output.json   # structured meeting notes
│   └── sample_brief.md      # human-readable brief
└── README.md
```

---

## Architecture notes

- **`LLMClient`** — pluggable interface; swap `AnthropicClient` for OpenAI,
  a local model, or a mock in tests.
- **`StubClient`** — a reference implementation that returns fixed JSON for the
  bundled sample so tests and a local run never need network access.
- **`render_markdown_brief`** — deterministic markdown from normalized JSON;
  no second LLM call required.
- **Repair path** — heuristic fixes (trailing commas, fence stripping) first;
  one LLM repair call if still unparseable.
- **Never crashes on bad input** — empty text, garbage JSON, and API errors
  degrade to safe defaults with a low confidence score.

---

## Sample input → output

**Input** (`sample_transcript.txt`): a 45-minute Q1 product planning call
about mobile onboarding drop-off, with explicit decisions on checklist vs.
video, beta cohort size, and analytics gates.

**Output** (`output/sample_output.json`): structured notes with a four-sentence
summary, three decisions, and five action items — each with owner, due date,
and priority.

**Brief** (`output/sample_brief.md`): a one-page markdown summary with a task
table ready to paste into your team's wiki.

---

Built by [clira](https://clira.dev) — meeting notes that ship with owners and due dates.
