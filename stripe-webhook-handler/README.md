# Stripe-style Webhook Receiver

**A FastAPI webhook endpoint that gets the dangerous parts right: HMAC-SHA256
signature verification over the raw body (constant-time), a replay window, and a
SQLite-backed dedupe ledger so a retried delivery runs the handler exactly once —
bad/missing signatures and stale timestamps return `400`. `pytest` green, crypto
not mocked.** This is the delivery template for the gig: *"accept and process our
payment webhooks safely."*

It accepts webhook deliveries from a Stripe-compatible sender and processes the
parts of payment-webhook handling that are easy to get wrong — signature
verification, replay protection, and idempotent processing — implemented with the
Python standard library for the crypto (no Stripe SDK required).

## What it does

`POST /webhooks/stripe` accepts a webhook event and:

1. **Verifies the signature** over the *raw* request body using HMAC-SHA256 and a
   shared signing secret, with a constant-time comparison.
2. **Rejects** missing/invalid signatures and stale (or future-dated) timestamps
   with `400`.
3. **Parses** the event and **dispatches** known types to clean handler
   functions:
   - `checkout.session.completed`
   - `invoice.payment_failed`
4. **Deduplicates** on the event id (SQLite-backed ledger) so retried deliveries
   run the handler **exactly once**.
5. **Returns `200` quickly** so the sender doesn't time out and retry.

`GET /healthz` is a liveness probe.

## Security notes

- **Signature verification.** The endpoint trusts a body only after verifying
  `Stripe-Signature: t=<ts>,v1=<hmac>`. The signed message is `"{t}.{raw_body}"`
  hashed with HMAC-SHA256 under the shared secret. This is the same scheme Stripe
  uses, implemented directly so there's no SDK dependency.
- **Why the raw body matters.** The signature is computed over the exact bytes
  received. If you parse the JSON and re-serialize it, the bytes change and the
  digest no longer matches. This service reads `request.body()` and verifies
  *before* parsing — never `request.json()` first.
- **Constant-time comparison.** Signatures are compared with
  `hmac.compare_digest`, so an attacker can't use response timing to brute-force
  a valid signature byte by byte.
- **Replay protection.** The signed timestamp must be within a tolerance window
  (default 5 minutes, matching Stripe). A captured-and-replayed old request is
  rejected.
- **Idempotency.** Stripe retries a delivery until it receives a `2xx`, so the
  same event id can arrive many times. The service records each id the first time
  it sees it and skips the handler on duplicates — the business action happens
  once.
- **No hardcoded secrets.** The signing secret is read from the
  `STRIPE_WEBHOOK_SECRET` environment variable and resolved per request (so a
  rotated secret is picked up without a restart). A missing secret returns `500`,
  not a silent pass.

## Project layout

```
stripe-webhook-handler/
├── webhook.py          # FastAPI app: verification, dedupe ledger, handlers
├── test_webhook.py     # pytest suite (TestClient) covering the core guarantees
├── requirements.txt
└── README.md
```

## How to run

```bash
pip install fastapi uvicorn httpx pytest      # or: pip install -r requirements.txt

export STRIPE_WEBHOOK_SECRET="whsec_test_your_secret"
uvicorn webhook:app --reload
```

The endpoint is then live at `http://127.0.0.1:8000/webhooks/stripe`.

Send a signed test request (this mirrors what a real sender does):

```bash
python - <<'PY'
import hmac, hashlib, json, time, urllib.request

secret = "whsec_test_your_secret"
body = json.dumps({
    "id": "evt_demo_1",
    "type": "checkout.session.completed",
    "data": {"object": {"id": "cs_demo", "amount_total": 4200, "currency": "usd"}},
}).encode()

ts = int(time.time())
sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

req = urllib.request.Request(
    "http://127.0.0.1:8000/webhooks/stripe",
    data=body,
    headers={"Content-Type": "application/json", "Stripe-Signature": f"t={ts},v1={sig}"},
)
print(urllib.request.urlopen(req).read().decode())
PY
```

## How to test

```bash
pytest
```

The suite generates its own signatures from the test secret, so it exercises the
real verification path end to end (no crypto is mocked).

## What "done" / acceptance looks like

- `pytest` passes with all tests green.
- A correctly signed, fresh event returns `200` and runs the matching handler.
- A request with a bad or missing signature returns `400`.
- A tampered body (signature no longer matches) returns `400`.
- A re-delivered event id runs the handler **once**; the duplicate returns `200`
  with `"duplicate": true`.
- A stale or future-dated timestamp returns `400`.
- An unknown event type returns `200` and is acknowledged without being handled
  (so the sender stops retrying).

## Notes for production

- Point the dedupe ledger at a shared, durable store (`WEBHOOK_DEDUPE_DB`) so
  idempotency holds across multiple replicas.
- For slow side effects, enqueue work after verification and return `200`
  immediately — the handler functions are deliberately HTTP/crypto-free so they
  can be moved behind a queue without changes.
- Rotate the signing secret periodically; the verifier already accepts multiple
  `v1` signatures, which is how Stripe ships overlapping secrets during rotation.

---

Built by [clira](https://clira.dev) — payment webhooks verified, replay-protected, and idempotent.
