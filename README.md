# clira — portfolio structure

This portfolio is organized in two tiers. Read the **flagships** first: they are
the deepest, most rigorously measured deliverables and the best signal of how
clira works. The **reference index** below them is a broad library of tested
delivery templates spanning AI, automation, integration, and security — each one
runnable offline in one command (`pip install -r requirements.txt && pytest`).

Every project in both tiers ships with a real test suite, a reproducible
before/after on bundled inputs, and honest scoping (where the code uses an
offline stub or fixture, it is described as a reference implementation, not a
production claim).

---

## Flagships — start here

The four deliverables that show the security + AI-build-rescue wedge end to end,
each with a measured outcome:

| Flagship | The wedge | Proof point |
|---|---|---|
| [`llm-security-audit`](./llm-security-audit) | LLM/AI security — OWASP LLM Top 10 (2025) black-box red-team | 11 findings at 100% ASR vs a vulnerable target, 0 vs a hardened one; ships a Markdown + SARIF 2.1.0 deliverable; 22 tests, offline |
| [`vibe-code-rescue`](./vibe-code-rescue) | Rescue broken AI-generated apps | Finds 7 classes of dangerous AI-emitted bugs and applies surgical, line-level fixes to *your* source; exits non-zero until clean; stdlib-only, offline |
| [`ai-doc-extractor`](./ai-doc-extractor) | AI document extraction with a measured eval harness | 100% field accuracy on the 8-doc gold set, 87.5% arithmetic-reconciliation pass-rate; reproduce with `python3 evaluator.py` in under a second |
| [`ai-erp-crm-integration`](./ai-erp-crm-integration) | Production AI integration that survives real traffic | Content-addressed idempotency replays true duplicates and surfaces real corrections as a `409 conflict`; 29 tests, stdlib-only, offline |

---

## Reference index

Tested delivery templates covering the common gigs. Browse by the outcome you
need; each README leads with that project's specific result.

**AI delivery & extraction**
- [`ai-content-batch`](./ai-content-batch) — catalog CSV → product copy + SEO metadata at scale
- [`ai-invoice-ap-automation`](./ai-invoice-ap-automation) — invoices → approval-ready AP records + exceptions report
- [`ai-leadgen-pipeline`](./ai-leadgen-pipeline) — scraped company data → ranked leads + personalized outreach
- [`ai-meeting-notes-actions`](./ai-meeting-notes-actions) — transcripts → brief + action items with owners and due dates
- [`ai-support-triage`](./ai-support-triage) — tickets → tagged, routed, with a draft reply
- [`email-parser-classifier`](./email-parser-classifier) — `.eml` → one JSON record + intent (lead/support/spam/invoice)
- [`pdf-table-extractor`](./pdf-table-extractor) — PDF text → structured JSON with arithmetic validation
- [`rag-knowledge-qa`](./rag-knowledge-qa) — docs → cited, auditable answers

**Data engineering**
- [`csv-etl-cleaner`](./csv-etl-cleaner) — messy customer export → schema-validated, deduplicated dataset + quality report
- [`financial-data-cleaner`](./financial-data-cleaner) — transactions CSV → reconciled dataset; near-dups flagged, never deleted
- [`web-scraper-to-csv`](./web-scraper-to-csv) — listing HTML → clean, deduplicated CSV

**Integration & backend reliability**
- [`resilient-api-client`](./resilient-api-client) — REST wrapper: retries, rate limits, caching, pagination
- [`slack-notifier`](./slack-notifier) — monitoring events → color-coded Slack/Discord alerts
- [`stripe-subscription-sync`](./stripe-subscription-sync) — Stripe webhooks → idempotent local subscription state
- [`stripe-webhook-handler`](./stripe-webhook-handler) — FastAPI webhook receiver: verified, replay-protected, idempotent

**Security**
- [`security-config-audit`](./security-config-audit) — repo scan for leaked secrets + misconfigs; fails the build on a critical

---

🌐 [clira.dev](https://clira.dev) · ✉️ peter@clira.dev
