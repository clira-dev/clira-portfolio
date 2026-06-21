# Resilient API Client

**Keeps a flaky integration alive: exponential backoff with jitter on
429/5xx, `Retry-After`-aware rate-limit waits, a TTL cache that serves repeat
GETs from one transport call, and a pagination iterator — all covered by tests
that record backoff without sleeping. `pytest` green offline, no API key.** This
is the delivery template for the gig: *"wrap our REST API with retries, caching,
and pagination so the integration doesn't fall over in production."*

It is a REST client wrapper that adds the reliability features every integration
needs, behind a pluggable transport layer so production and tests share one code
path.

---

## What it does

Given any HTTP JSON API, the client:

1. **Retries transient failures** — exponential backoff with jitter on `429`,
   `500`, `502`, `503`, and `504` responses (configurable).
2. **Handles rate limits** — on HTTP 429, waits for the server-provided
   `Retry-After` header before retrying.
3. **Caches GET responses** — in-memory TTL cache keyed by method, URL, and
   query parameters so repeated reads don't hammer the API.
4. **Paginates cleanly** — `paginate()` yields individual records across
   page-based list endpoints as a Python iterator.
5. **Keeps secrets out of code** — `API_BASE_URL` and `API_BEARER_TOKEN` are
   read from the environment only; nothing is hardcoded or logged.

**Business value:** ship integrations that survive flaky networks, rate limits,
and paginated list endpoints without reinventing backoff logic on every project.

---

## How to run

```bash
pip install -r requirements.txt

# Optional: point at a real API
export API_BASE_URL="https://api.example.com"
export API_BEARER_TOKEN="your-token-here"

python api_client.py sample_requests.json
```

Without `API_BASE_URL`, the CLI uses `StubTransport` (a reference implementation
of the `HTTPTransport` interface) — deterministic canned responses, no network,
no API keys. Results are written to `output/sample_output.json`.

### Run the tests (offline — no network or API keys)

```bash
pip install -r requirements.txt
python -m pytest -q
```

---

## Acceptance / "done"

A run is considered correct when:

- `python -m pytest -q` passes offline using mock and stub transports.
- `python api_client.py sample_requests.json` prints structured JSON and writes
  `output/sample_output.json`.
- Retries, rate-limit waits, cache hits, and pagination are covered by tests.
- No secrets are committed; credentials are env-only (`API_BASE_URL`,
  `API_BEARER_TOKEN`).

The committed `output/sample_output.json` is the exact result of running the
client on `sample_requests.json` via `StubTransport`.

---

## Project layout

```
resilient-api-client/
├── api_client.py           # client, transports, cache, retry logic, CLI
├── requirements.txt        # pytest only (runtime = stdlib)
├── sample_requests.json    # demo request plan (health, user, pagination)
├── test_api_client.py      # offline pytest suite with mock transport
├── output/
│   └── sample_output.json  # committed demo output
└── README.md
```

---

## Architecture notes

- **`HTTPTransport`** — pluggable interface; swap `UrllibTransport` for httpx,
  aiohttp, or a mock in tests.
- **`StubTransport`** — a reference implementation that returns fixed JSON for
  the bundled sample so a local run and CI never need network access.
- **`RetryConfig`** — tune max attempts, base delay, cap, jitter, and which
  status codes trigger a retry.
- **`ResponseCache`** — simple TTL cache for idempotent GETs; bypass with
  `use_cache=False` on individual calls.
- **`paginate()`** — walks `page` / `total_pages` style APIs; yields dict items
  one at a time so callers never manage page cursors manually.
- **Injectable `sleep_fn` and `rng`** — tests record backoff delays without
  waiting real time and without flaky jitter.

---

## Sample input → output

**Input** (`sample_requests.json`): a plan that fetches `/health`, loads user
`42`, demonstrates a cache hit on a repeated GET, and paginates `/products` with
`limit=2` across three pages.

**Output** (`output/sample_output.json`): structured JSON with single-request
responses, five paginated product records (`WGT-001` … `WGT-005`), and cache
stats showing one transport call served two identical GETs.

---

Built by [clira](https://clira.dev) — production integrations for teams that need reliability, not retry spaghetti.
