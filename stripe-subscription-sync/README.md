# Stripe Subscription Webhook Sync

**Keeps local subscription state true to Stripe without double-granting:
HMAC-SHA256 signature verification over the raw body, a replay window, and
per-event-id deduplication mean a retried delivery is applied exactly once.
`pytest` green offline, no live keys.** This is the delivery template for the gig:
*"keep our local subscription database in sync with Stripe webhooks, safely."*

It turns Stripe subscription webhook deliveries into **idempotent local state** —
tracking each subscription as `active`, `canceled`, or `past_due` — with signature
verification and event deduplication.

---

## What it does

Given a stream of Stripe webhook deliveries (the kind you receive at
`/webhooks/stripe` in production), the tool:

1. **Verifies signatures** — checks `Stripe-Signature: t=<ts>,v1=<hmac>` over
   the *raw* JSON body using HMAC-SHA256 and a shared secret from the
   environment. Rejects missing, malformed, stale, or invalid signatures.
2. **Deduplicates on event id** — the same `evt_...` id is applied **exactly
   once**, even when Stripe retries delivery.
3. **Normalizes subscription state** — maps Stripe lifecycle events onto three
   local states:
   - `active` — created/updated subscriptions in good standing (`active`,
     `trialing`, …)
   - `past_due` — `invoice.payment_failed` for a subscription, or Stripe
     `past_due` / `unpaid` status
   - `canceled` — `customer.subscription.deleted` or Stripe `canceled` status
4. **Persists JSON state** — writes `subscriptions_state.json` with
   per-subscription records and the processed-event ledger for auditability.
5. **Optional API enrichment** — `LiveStripeClient` can re-fetch a subscription
   from Stripe when `STRIPE_API_KEY` is set; tests use a deterministic
   `StubStripeClient` (a reference implementation of the same interface) instead.

**Business value:** your app, CRM, or access-control layer always reflects the
true subscription status — without double-granting on webhook retries or
trusting unsigned payloads.

---

## How to run

```bash
pip install -r requirements.txt

export STRIPE_WEBHOOK_SECRET="whsec_your_signing_secret"
python subscription_sync.py --input sample_webhooks.jsonl --output-dir output
```

The CLI reads webhook deliveries from the JSONL file, verifies signatures,
updates local state, and writes `output/subscriptions_state.json`.

Optional: install `stripe` and set `STRIPE_API_KEY` if you wire in
`LiveStripeClient` for API reconciliation in your own integration layer.

### Run the tests (offline — no API key or network)

```bash
pip install -r requirements.txt
python -m pytest -q
```

---

## Acceptance / "done"

A run is considered correct when:

- `python -m pytest -q` passes offline with mocked signatures and
  `StubStripeClient`.
- `python subscription_sync.py` with `STRIPE_WEBHOOK_SECRET` set processes
  `sample_webhooks.jsonl` and writes `output/subscriptions_state.json`.
- Re-delivered event ids do not change state twice.
- No secrets are committed; signing secrets and API keys are read from
  environment variables only.

The committed `output/subscriptions_state.json` is the exact result of processing
`sample_webhooks.jsonl` with the test signing secret used in the pytest suite.

---

## Project layout

```
stripe-subscription-sync/
├── subscription_sync.py      # sync pipeline, signature helper, CLI
├── test_subscription_sync.py # pytest suite (offline stubs/mocks)
├── requirements.txt
├── sample_webhooks.jsonl     # bundled webhook delivery replay file
├── output/
│   └── subscriptions_state.json
└── README.md
```

---

## Environment variables

| Variable | Purpose |
| --- | --- |
| `STRIPE_WEBHOOK_SECRET` | Webhook signing secret (`whsec_...`) for signature verification |
| `STRIPE_API_KEY` | Optional; only needed for `LiveStripeClient` API calls |

Secrets are never hardcoded or printed.

---

## Security notes

- **Verify before parse.** Signatures are computed over the exact raw bytes
  received. Re-serializing JSON changes the digest.
- **Constant-time compare.** `hmac.compare_digest` prevents timing probes.
- **Replay window.** Signed timestamps must fall within a tolerance window
  (default 5 minutes, matching Stripe).
- **Idempotency.** Processed event ids are recorded before mutating
  subscription rows so retries are safe.

---

## Sample scenario

`sample_webhooks.jsonl` replays six deliveries:

1. Create `sub_001` → **active**
2. Create `sub_002` → **active** (trialing normalized to active)
3. Update `sub_001` period end
4. `invoice.payment_failed` for `sub_001` → **past_due**
5. Duplicate create for `sub_001` → ignored
6. Delete `sub_002` → **canceled**

---

*Portfolio sample by [Clira](https://clira.dev) — integration engineering for webhooks, billing sync, and reliable backend automation.*
