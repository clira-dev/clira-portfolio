"""Tests for the web scraper to CSV pipeline.

Run with:  pytest -q

All tests use local fixtures and mocks — no API key or network required.
"""

from __future__ import annotations

import csv
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from scraper import (
    FixtureFetcher,
    HttpFetcher,
    Product,
    RateLimiter,
    dedupe_products,
    make_dedupe_key,
    parse_listings_html,
    parse_price,
    parse_rating,
    retry_with_backoff,
    scrape_to_csv,
    scrape_to_products,
    sort_products,
    write_csv,
)

SAMPLE_HTML_PATH = "sample_listings.html"
EXPECTED_OUTPUT_PATH = Path("output/sample_output.csv")


@pytest.fixture
def sample_html() -> str:
    return Path(SAMPLE_HTML_PATH).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# Resilience helpers
# --------------------------------------------------------------------------- #


def test_rate_limiter_enforces_spacing(monkeypatch):
    clock = [0.0]
    slept: list[float] = []

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))

    limiter = RateLimiter(max_calls=2, period=1.0)
    limiter.wait()
    clock[0] = 0.1
    limiter.wait()
    clock[0] = 0.2
    limiter.wait()

    assert slept, "third call should block when over the limit"


def test_retry_with_backoff_succeeds_after_transient_failure():
    attempts = {"count": 0}

    def flaky() -> str:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise ConnectionError("transient")
        return "ok"

    result = retry_with_backoff(flaky, max_attempts=4, base_delay=0.0, max_delay=0.0)

    assert result == "ok"
    assert attempts["count"] == 3


def test_retry_with_backoff_raises_after_max_attempts():
    def always_fail() -> None:
        raise ValueError("permanent")

    with pytest.raises(ValueError, match="permanent"):
        retry_with_backoff(always_fail, max_attempts=2, base_delay=0.0)


def test_http_fetcher_retries_on_429(monkeypatch):
    import requests

    session = MagicMock()
    responses = [
        MagicMock(status_code=429, ok=False),
        MagicMock(status_code=200, ok=True, text="<html>ok</html>"),
    ]
    for resp in responses:
        resp.raise_for_status.side_effect = (
            requests.HTTPError(response=resp) if resp.status_code == 429 else None
        )
    session.get.side_effect = responses

    fetcher = HttpFetcher(session=session, max_attempts=3)
    monkeypatch.setattr(time, "sleep", lambda _: None)

    html = fetcher.fetch("https://example.com/listings")

    assert html == "<html>ok</html>"
    assert session.get.call_count == 2


# --------------------------------------------------------------------------- #
# Parsing and cleaning
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw,amount,currency",
    [
        ("$24.99", 24.99, "USD"),
        ("USD 89.00", 89.0, "USD"),
        ("45.50", 45.5, "USD"),
        ("$1,299.00", 1299.0, "USD"),
    ],
)
def test_parse_price(raw, amount, currency):
    parsed_amount, parsed_currency = parse_price(raw)
    assert parsed_amount == pytest.approx(amount)
    assert parsed_currency == currency


@pytest.mark.parametrize(
    "raw,rating",
    [
        ("4.5", 4.5),
        ("4.8 stars", 4.8),
        ("Rating: 3.75 / 5", 3.75),
        ("n/a", None),
    ],
)
def test_parse_rating(raw, rating):
    assert parse_rating(raw) == rating


def test_parse_listings_html_extracts_all_valid_products(sample_html):
    products = parse_listings_html(sample_html)

    assert len(products) == 9
    titles = {p.title for p in products}
    assert "Wireless Mouse Pro" in titles
    assert '27" 4K Monitor' in titles


def test_dedupe_removes_sku_and_title_price_duplicates(sample_html):
    parsed = parse_listings_html(sample_html)
    unique = dedupe_products(parsed)

    assert len(unique) == 6
    skus = [p.sku for p in unique if p.sku]
    assert len(skus) == len(set(skus))


def test_make_dedupe_key_prefers_sku():
    key = make_dedupe_key(sku="SKU-001", title="Widget", price=10.0, currency="USD")
    assert key == "sku:SKU-001"


def test_sort_products_is_deterministic():
    products = [
        Product("SKU-B", "Beta", 2.0, "USD", None, None, "sku:SKU-B"),
        Product("SKU-A", "Alpha", 1.0, "USD", None, None, "sku:SKU-A"),
    ]
    sorted_products = sort_products(products)

    assert [p.sku for p in sorted_products] == ["SKU-A", "SKU-B"]


# --------------------------------------------------------------------------- #
# End-to-end pipeline (fixture only)
# --------------------------------------------------------------------------- #


def test_scrape_to_products_matches_expected_count():
    products = scrape_to_products(SAMPLE_HTML_PATH, FixtureFetcher())

    assert len(products) == 6
    assert products[0].sku == "SKU-HD-003"
    assert products[-1].sku == "SKU-WM-001"


def test_scrape_to_csv_writes_expected_columns(tmp_path):
    out = tmp_path / "products.csv"
    products = scrape_to_csv(SAMPLE_HTML_PATH, out, FixtureFetcher())

    assert len(products) == 6
    with out.open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))

    assert rows[0]["sku"] == "SKU-HD-003"
    assert float(rows[0]["price"]) == pytest.approx(45.5)
    assert set(rows[0].keys()) == {"sku", "title", "price", "currency", "rating", "url"}


def test_committed_sample_output_matches_pipeline(tmp_path):
    """Golden-file check against output/sample_output.csv."""
    generated = tmp_path / "generated.csv"
    scrape_to_csv(SAMPLE_HTML_PATH, generated, FixtureFetcher())

    expected_rows = list(csv.DictReader(EXPECTED_OUTPUT_PATH.open(encoding="utf-8")))
    actual_rows = list(csv.DictReader(generated.open(encoding="utf-8")))

    assert len(actual_rows) == len(expected_rows)
    for actual, expected in zip(actual_rows, expected_rows, strict=True):
        assert actual["sku"] == expected["sku"]
        assert actual["title"] == expected["title"]
        assert float(actual["price"]) == pytest.approx(float(expected["price"]))
        assert actual["currency"] == expected["currency"]
        assert actual["rating"] == expected["rating"]
        assert actual["url"] == expected["url"]


def test_write_csv_creates_parent_dirs(tmp_path):
    out = tmp_path / "nested" / "out.csv"
    product = Product(
        sku="SKU-X",
        title="Test Item",
        price=9.99,
        currency="USD",
        rating=4.0,
        url="/x",
        dedupe_key="sku:SKU-X",
    )
    write_csv([product], out)

    assert out.exists()
    rows = list(csv.DictReader(out.open(encoding="utf-8")))
    assert rows[0]["title"] == "Test Item"
