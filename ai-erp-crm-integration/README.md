# AI ERP/CRM Order Integration

A production-minded Python pipeline that ingests incoming purchase orders or
order emails, uses an LLM to extract and validate structured order data, then
creates or updates CRM records through a REST API client — with idempotency
keys, retries on transient failures, and defensive error handling so duplicate
or malformed orders never corrupt your CRM.

It is the reusable delivery template for the common freelance gig: *"connect our
ERP/CRM to AI so incoming orders land as clean records automatically."*

---

## What it does

Given raw order text (forwarded emails, EDI exports, or pasted PO details), the
tool:

1. **Builds a strict extraction prompt** — asks the model for a fixed JSON
   schema: `order_id`, `customer`, `line_items[]`, `currency`, `total_amount`,
   `shipping_address`, `notes`, and `record_action`.
2. **Calls an LLM** — `AnthropicClient` (Claude `claude-opus-4-8`) in
   production, or a deterministic `StubClient` when no API key is set.
3. **Validates the extraction** — checks required fields, email format, line
   items, and flags total/line-item mismatches as warnings.
4. **Syncs to CRM via REST** — upserts the contact (`PUT /api/v1/contacts/{email}`)
   then creates the order (`POST /api/v1/orders`) with an `Idempotency-Key`
   header derived from order ID + customer email.
5. **Handles failures gracefully** — retries 502/503/504 responses, returns
   `idempotent_replay` on duplicate submissions, and never crashes on bad input.

**Business value:** eliminate manual order entry, keep CRM data consistent, and
prevent duplicate records when the same PO is forwarded twice — without
building a custom integration for every vendor format.

---

## How to run

```bash
pip install -r requirements.txt

# Optional: use real Claude extraction (claude-opus-4-8)
export ANTHROPIC_API_KEY="DEMO-PLACEHOLDER"

# Optional: point at a live CRM API
export CRM_API_BASE_URL="https://crm.example.com"
export CRM_API_TOKEN="DEMO-PLACEHOLDER"

python integration.py sample_incoming_order.txt
```

Without `ANTHROPIC_API_KEY`, the CLI uses `StubClient`. Without CRM env vars,
it uses `MockCRMTransport` (in-memory, no network).

### Run the tests (offline — no API key or network)

```bash
pip install -r requirements.txt
python -m pytest -q
```

---

## Acceptance / "done"

A run is considered correct when:

- `python -m pytest -q` passes offline using `StubClient` + `MockCRMTransport`.
- `python integration.py sample_incoming_order.txt` prints valid structured JSON.
- The sample extracts `ORD-2025-7841` with two line items and syncs to CRM.
- Re-running the same input returns `idempotent_replay` (no duplicate order).
- No secrets are committed; credentials are read from environment variables only.

The committed `output/sample_output.json` is the exact result of running the
integration on `sample_incoming_order.txt` via `StubClient` + `MockCRMTransport`.

---

## Project layout

```
ai-erp-crm-integration/
├── integration.py              # extraction + CRM sync pipeline + CLI
├── requirements.txt            # anthropic + pytest
├── sample_incoming_order.txt   # realistic B2B purchase order email
├── test_integration.py         # offline pytest suite
├── output/
│   └── sample_output.json      # committed demo output
└── README.md
```

---

## Architecture notes

- **`LLMClient`** — pluggable interface; swap `AnthropicClient` for another
  provider or a mock in tests.
- **`StubClient`** — returns fixed JSON when the bundled sample marker
  `ORD-2025-7841` appears in the prompt.
- **`MockCRMTransport`** — in-memory REST mock with idempotency store, 409 on
  duplicate order IDs, and contact upsert.
- **`FailingOnceTransport`** — test wrapper that simulates a single 503 before
  succeeding (retry path).
- **Idempotency** — `compute_idempotency_key(order_id, email)` hashes a stable
  key sent as `Idempotency-Key` on order creation.
- **Never crashes on bad input** — empty text or failed validation returns
  `validation_failed` without touching the CRM.

---

## Sample input → output

**Input** (`sample_incoming_order.txt`): a B2B purchase order email from Priya
Sharma at Brightline Supply Co for two SKUs totaling USD $2,050.00 with rush
delivery requested.

**Output** (`output/sample_output.json`): structured extraction with validated
fields, CRM contact upsert (`contact_action: created`), and order creation
(`crm_order_id: CRM-ORD-2025-7841`, `status: received`).

---

Built by [clira](https://clira.dev) — AI delivery for teams that need production-quality code, not demos.
