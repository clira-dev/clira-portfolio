# Slack / Discord Webhook Notifier

**Turns raw monitoring events into color-coded, severity-templated alerts and
auto-detects Slack vs Discord from the webhook URL — `--dry-run` formats every
payload with no network, `pytest` green offline with HTTP mocked, no API key.**
This is the delivery template for the gig: *"wire our monitoring events into Slack
(or Discord) with readable, color-coded alerts."*

It formats operational events into templated, severity-colored alerts and
delivers them to Slack or Discord incoming webhooks, with optional Claude
enhancement to polish on-call copy when an API key is available.

---

## What it does

Given a JSON batch of operational events (the kind emitted by cron jobs,
synthetic monitors, and application health checks), the tool:

1. **Normalizes events** — title, message, severity, source, timestamp, and
   arbitrary metadata fields.
2. **Applies templates** — consistent title/body layout with source and time
   stamped into every alert.
3. **Colors by severity** — Slack attachment sidebars and Discord embed colors
   for `info`, `warning`, `error`, and `critical`.
4. **Detects platform** — Slack vs Discord from the webhook URL (or an explicit
   hint in the input file).
5. **Posts to the webhook** — JSON `POST` with a pluggable HTTP layer for tests.
6. **Optionally enhances copy** — `AnthropicClient` (Claude `claude-opus-4-8`)
   when `ANTHROPIC_API_KEY` is set; deterministic `StubClient` otherwise.

**Business value:** turn raw monitoring events into actionable, consistently
formatted channel alerts — without bespoke formatting code in every service.

---

## How to run

```bash
pip install -r requirements.txt

# Format only (no network) — uses a placeholder URL internally
python notifier.py sample_events.json --dry-run

# Deliver to Slack
export WEBHOOK_URL="https://hooks.slack.com/services/..."
python notifier.py sample_events.json

# Deliver to Discord
export WEBHOOK_URL="https://discord.com/api/webhooks/..."
python notifier.py sample_events.json

# Polish messages with Claude before sending
export ANTHROPIC_API_KEY="sk-ant-..."
python notifier.py sample_events.json --enhance
```

Webhook URLs are read from environment variables only — never hardcoded:

| Variable | Purpose |
|----------|---------|
| `WEBHOOK_URL` | Primary webhook (Slack or Discord) |
| `SLACK_WEBHOOK_URL` | Slack-specific fallback |
| `DISCORD_WEBHOOK_URL` | Discord-specific fallback |
| `ANTHROPIC_API_KEY` | Optional Claude enhancement |

### Run the tests (offline — no API key or network)

```bash
pip install -r requirements.txt
python -m pytest -q
```

---

## Acceptance / "done"

A run is considered correct when:

- `python -m pytest -q` passes offline with HTTP mocked and `StubClient`.
- `python notifier.py sample_events.json --dry-run` prints three formatted payloads.
- Critical events render with dark-red coloring; warnings and info use distinct hues.
- No secrets are committed; webhook URLs and API keys come from env vars only.

The committed `output/sample_payloads.json` is the exact dry-run ledger for
`sample_events.json` with stub-enhanced messages.

---

## Project layout

```
slack-notifier/
├── notifier.py           # formatting, delivery, optional LLM enhancement, CLI
├── requirements.txt      # anthropic (optional) + pytest
├── sample_events.json    # three realistic monitoring events
├── test_notifier.py      # offline pytest suite (HTTP mocked)
├── output/
│   └── sample_payloads.json
└── README.md
```

---

## Architecture notes

- **`AlertEvent`** — single schema for both Slack attachments and Discord embeds.
- **`format_slack_payload` / `format_discord_payload`** — platform-specific
  JSON bodies sharing the same templates and severity map.
- **`HttpPoster` injection** — production uses `urllib`; tests pass a recorder
  so no network calls occur.
- **`StubClient`** — a reference implementation that returns fixed enhancement
  text per event id for offline CI.
- **`--dry-run`** — formats (and optionally enhances) without POSTing — safe
  for a local run and CI fixtures.

---

## Sample input → output

**Input** (`sample_events.json`): a critical database alert, a warning latency
SLO breach, and an informational backup completion — each with metadata fields.

**Output** (`output/sample_payloads.json`): three Slack attachment payloads with
severity colors, templated bodies, metadata fields, and stub-enhanced summaries.

---

Built by [clira](https://clira.dev) — operational alerting that's readable and color-coded by severity.
