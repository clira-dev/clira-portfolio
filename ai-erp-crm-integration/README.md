# AI ERP/CRM Order Integration

**A re-forwarded or corrected purchase order never corrupts your CRM:
content-addressed idempotency replays true duplicates and surfaces real
corrections as a `409 conflict` — 29 tests green offline, stdlib-only, no API
key.**

Incoming purchase orders arrive as messy email — different formats from every
vendor, the same PO forwarded twice, the occasional corrected re-send. Someone
re-keys them into the CRM by hand. It's slow, and it's where duplicate and
wrong-quantity records come from.

This is a production-shaped Python pipeline that does that job: it reads raw
order text, uses an LLM to extract a strict structured order, validates it, then
creates or updates the CRM record over REST — with **content-addressed
idempotency**, **retries that survive both server errors and dropped
connections**, structured logging, and typed errors, so a re-forwarded or
malformed order never corrupts your CRM.

It's the delivery template for the gig: *"connect our ERP/CRM to AI so incoming
orders land as clean records automatically."*

---

## Outcomes it guarantees

| Real-world event | What the pipeline does | Why it matters |
| --- | --- | --- |
| Same PO forwarded twice (identical content) | Same idempotency key → server **replays** the stored record | No duplicate order |
| **Corrected** re-send (qty/price/address changed) | Content hash differs → **different** key → surfaced as a `409 order_conflict`, not silently replayed | The correction is never swallowed — a human/upstream sees the conflict instead of the stale order |
| CRM returns 502/503/504/429 | Retried with exponential backoff + jitter, bounded by attempts **and** a wall-clock deadline | Rides out transient outages without hammering the API |
| Connection reset / DNS failure / read timeout | **Also** retried (raised as a typed `TransportError`, not bypassing the loop) | The most common real failure mode is actually handled |
| Malformed / empty / un-parseable input | Returns `validation_failed`, never touches the CRM, never crashes | Bad input can't write garbage |

The headline fix over a naive integration: idempotency is **content-addressed**.
A key built only from `order_id + email` means a *corrected* re-send replays the
**old** order — a silent data-integrity bug. Here the key includes a hash of the
full normalized payload, so changed content is treated as changed.

---

## Architecture

```mermaid
flowchart TD
    A[Incoming order text<br/>email / EDI / pasted PO] --> B[build_extraction_prompt]
    B --> C{LLMClient}
    C -->|prod| C1[AnthropicClient<br/>claude-opus-4-8]
    C -->|offline / tests| C2[StubClient]
    C1 --> D[_try_parse_json]
    C2 --> D
    D --> E[normalize_extraction<br/>coerce, clamp, lowercase]
    E --> F[validate_extraction<br/>required fields, email, totals]
    F -->|invalid| X[status: validation_failed<br/>CRM untouched]
    F -->|valid| G[compute_idempotency_key<br/>order_id + email + payload hash]
    G --> H[sync_to_crm]
    H --> I[CRMClient._request_with_retry]
    I -->|retry 5xx/429 + TransportError<br/>backoff + jitter + deadline| J{HTTPTransport}
    J -->|prod| J1[UrllibTransport]
    J -->|offline / tests| J2[MockCRMTransport<br/>idempotency store]
    J1 --> K[(ERP / CRM REST API)]
    J2 --> K
    K --> L[status: synced<br/>idempotent_replay<br/>order_conflict<br/>crm_error]
```

Every boundary is an interface (`LLMClient`, `HTTPTransport`) so production and
test wiring are the same code path — the tests exercise the real retry,
idempotency, and validation logic, not stubs.

---

## How to run

The integration itself is **standard-library only** — no install needed to run
it offline or to run the tests.

```bash
python integration.py sample_incoming_order.txt
```

Without `ANTHROPIC_API_KEY` it uses `StubClient` (a reference implementation of
the `LLMClient` interface); without `CRM_API_BASE_URL` it uses an in-memory
`MockCRMTransport`. To go live:

```bash
pip install -r requirements.txt          # only needed for live Claude extraction

export ANTHROPIC_API_KEY="DEMO-PLACEHOLDER"     # real Claude (claude-opus-4-8)
export CRM_API_BASE_URL="https://crm.example.com"
export CRM_API_TOKEN="DEMO-PLACEHOLDER"
export LOG_LEVEL=INFO                            # structured operational logs

python integration.py sample_incoming_order.txt
```

### Run the tests (offline — no API key, no network, no install)

```bash
python -m pytest -q
```

29 tests cover the real logic: content-addressed idempotency (replay vs.
conflict on a changed re-send), HTTP-status retries, **transport-error** retries,
backoff exponent/jitter/cap/deadline math, normalization coercion, and the
end-to-end pipeline statuses.

---

## Retry & idempotency semantics (the important details)

- **Idempotency key** = `idem-sha256(order_id | email | sha256(canonical_payload))`.
  `canonical_payload` is the normalized order fields serialized as canonical JSON
  (sorted keys), so key order doesn't matter but any value change does.
  See `compute_idempotency_key` / `canonical_order_fingerprint`.
- **Retryable HTTP statuses**: `502, 503, 504, 429`. Everything else (incl. 400,
  409, 422) is returned immediately — retrying them would be wrong.
- **Transport errors** (`URLError`, `TimeoutError`, `OSError`) are caught in
  `UrllibTransport` and re-raised as `TransportError`, then retried in the same
  loop. If the budget is exhausted, a typed `RetryBudgetExceeded` is raised and
  the pipeline reports `status: crm_error` (it never crashes).
- **Backoff** = `min(base * factor**(n-1), max_backoff)` with full jitter in
  `[0, delay]`, bounded by `max_attempts` and a wall-clock `deadline_seconds`
  (the deadline can stop retries before attempts run out). See `RetryPolicy`.

---

## Project layout

```
ai-erp-crm-integration/
├── integration.py              # extraction + validation + CRM sync + retry/idempotency + CLI
├── requirements.txt            # stdlib-only runtime; anthropic optional, pytest for tests
├── sample_incoming_order.txt   # realistic B2B purchase order email
├── test_integration.py         # offline pytest suite (29 tests, real-logic assertions)
├── output/
│   └── sample_output.json      # committed demo output (StubClient + MockCRMTransport)
└── README.md
```

---

## Honest scope

- The CRM REST shape (`POST /api/v1/orders`, `PUT /api/v1/contacts/{email}`,
  `Idempotency-Key` header) is a representative convention; the *real* adapter is
  the `HTTPTransport` boundary — point `UrllibTransport` at your CRM, or write a
  thin transport for a non-REST CRM, and the rest is unchanged.
- The committed `output/sample_output.json` is the exact result of running the
  CLI on `sample_incoming_order.txt` offline; its `idempotency_key` is the real
  content-addressed hash of that payload.
- No secrets are committed — credentials are read from environment variables only
  and referenced by name.

---

Built by [clira](https://clira.dev) — production integrations with idempotency,
retries, and validation that survive real traffic.
