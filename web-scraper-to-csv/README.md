# Web Scraper to CSV

**On the bundled fixture: nine product cards in (including duplicate SKUs, a
title+price duplicate, and one broken card) → six clean, deduplicated rows out,
prices normalized and tracking params stripped — with retry/backoff and polite
rate limiting on live fetches. `pytest` green offline.** This is the delivery
template for the gig: *"scrape this catalog and give me a spreadsheet I can
import."*

It turns messy product-listing HTML into a clean, deduplicated CSV, with defensive
parsing so flaky pages and broken cards do not corrupt your dataset.

---

## What it does

Given HTML containing product cards (the kind you get from e-commerce category
pages, marketplace search results, or saved fixtures), the tool:

1. **Fetches HTML** — from a local fixture file (offline) or a live URL via
   `HttpFetcher` with polite rate limiting.
2. **Parses product cards** — extracts SKU, title, price, currency, rating, and
   URL from `<article class="product">` elements.
3. **Cleans values** — normalizes whitespace, parses prices like `$24.99` and
   `USD 89.00`, and strips tracking query params from URLs.
4. **Deduplicates** — keeps the first occurrence per SKU, or per
   title+price+currency when SKU is missing.
5. **Writes sorted CSV** — deterministic column order for repeatable imports.

**Business value:** turn catalog HTML into analysis-ready CSV automatically —
ready for pricing dashboards, competitor tracking, or PIM imports — without
manual copy-paste.

---

## How to run

```bash
pip install -r requirements.txt

# Offline demo on the bundled fixture (no network)
python scraper.py sample_listings.html -o output/products.csv

# Live URL (requires network; uses retry + rate limiting)
python scraper.py --url https://example.com/catalog -o output/products.csv
```

### Run the tests (offline — no network required)

```bash
pip install -r requirements.txt
python -m pytest -q
```

---

## Acceptance / "done"

A run is considered correct when:

- `python -m pytest -q` passes offline using the local HTML fixture.
- `python scraper.py sample_listings.html` writes six deduplicated product rows.
- Duplicate SKUs and title+price duplicates from the sample are removed.
- No secrets are committed; live fetches use standard HTTP only.

The committed `output/sample_output.csv` is the exact result of running the
scraper on `sample_listings.html` via `FixtureFetcher`.

---

## Project layout

```
web-scraper-to-csv/
├── scraper.py              # scraping pipeline + CLI
├── requirements.txt        # beautifulsoup4, requests, pytest
├── sample_listings.html    # realistic product listing fixture
├── test_scraper.py         # offline pytest suite
├── output/
│   └── sample_output.csv   # committed before/after demo output
└── README.md
```

---

## Architecture notes

- **`PageFetcher`** — pluggable HTML source; `FixtureFetcher` is a reference
  implementation for offline runs — swap in `HttpFetcher` for production.
- **`retry_with_backoff`** — exponential backoff for transient HTTP failures
  (429, 5xx, timeouts).
- **`RateLimiter`** — token-bucket limiter so live scrapes stay polite.
- **Dedup strategy** — SKU-first; falls back to normalized title + price +
  currency for listings without SKUs.
- **Never crashes on bad cards** — articles missing a title or price are skipped;
  the rest of the catalog still exports.

---

## Sample input → output

**Input** (`sample_listings.html`): nine product cards including duplicate SKUs,
a title+price duplicate without SKU, and one broken card with no title.

**Output** (`output/sample_output.csv`): six unique products sorted by SKU, with
normalized prices and canonical URLs.

---

Built by [clira](https://clira.dev) — scrapers that dedupe and normalize so broken cards don't corrupt the export.
