#!/usr/bin/env python3
"""Web scraper to CSV.

Parses product listing HTML into a clean, deduplicated CSV. Includes retry/backoff
and rate-limit helpers for resilient live fetching.

Usage
-----
    python scraper.py sample_listings.html
    python scraper.py --url https://example.com/catalog   # live fetch (needs network)

Dependencies: Python standard library only (plus pytest for tests).
"""

from __future__ import annotations

import csv
import re
import sys
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urljoin, urlparse

# --------------------------------------------------------------------------- #
# Resilience helpers — retry, backoff, rate limiting
# --------------------------------------------------------------------------- #

T = TypeVar("T")


class RateLimiter:
    """Token-bucket style limiter: at most *max_calls* within *period* seconds."""

    def __init__(self, max_calls: int, period: float) -> None:
        if max_calls < 1:
            raise ValueError("max_calls must be >= 1")
        if period <= 0:
            raise ValueError("period must be positive")
        self._max_calls = max_calls
        self._period = period
        self._timestamps: list[float] = []

    def wait(self) -> None:
        """Block until another call is allowed under the limit."""
        now = time.monotonic()
        cutoff = now - self._period
        self._timestamps = [t for t in self._timestamps if t > cutoff]
        if len(self._timestamps) >= self._max_calls:
            sleep_for = self._period - (now - self._timestamps[0])
            if sleep_for > 0:
                time.sleep(sleep_for)
            now = time.monotonic()
            cutoff = now - self._period
            self._timestamps = [t for t in self._timestamps if t > cutoff]
        self._timestamps.append(time.monotonic())


def retry_with_backoff(
    func: Callable[[], T],
    *,
    max_attempts: int = 3,
    base_delay: float = 0.25,
    max_delay: float = 8.0,
    retryable: Callable[[Exception], bool] | None = None,
) -> T:
    """Call *func* with exponential backoff on retryable failures."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")

    def _is_retryable(exc: Exception) -> bool:
        if retryable is not None:
            return retryable(exc)
        return True

    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            return func()
        except Exception as exc:
            last_exc = exc
            if attempt == max_attempts - 1 or not _is_retryable(exc):
                raise
            delay = min(base_delay * (2**attempt), max_delay)
            time.sleep(delay)

    assert last_exc is not None
    raise last_exc


# --------------------------------------------------------------------------- #
# Page fetching
# --------------------------------------------------------------------------- #


class PageFetcher(ABC):
    """Pluggable HTML source for scraping."""

    @abstractmethod
    def fetch(self, source: str) -> str:
        """Return raw HTML for *source* (URL or file path)."""


class FixtureFetcher(PageFetcher):
    """Read HTML from a local file — offline-safe for tests and demos."""

    def fetch(self, source: str) -> str:
        path = Path(source)
        if not path.exists():
            raise FileNotFoundError(f"fixture not found: {path}")
        return path.read_text(encoding="utf-8")


class HttpFetcher(PageFetcher):
    """HTTP fetcher with rate limiting and retry/backoff (stdlib urllib)."""

    def __init__(
        self,
        *,
        rate_limiter: RateLimiter | None = None,
        max_attempts: int = 3,
        timeout: float = 30.0,
        session: Any | None = None,
    ) -> None:
        self._session = session
        self._rate_limiter = rate_limiter or RateLimiter(max_calls=2, period=1.0)
        self._max_attempts = max_attempts
        self._timeout = timeout

    def fetch(self, source: str) -> str:
        headers = {"User-Agent": "clira-scraper/1.0 (+https://clira.dev)"}

        def _do_fetch() -> str:
            self._rate_limiter.wait()
            if self._session is not None:
                response = self._session.get(
                    source,
                    timeout=self._timeout,
                    headers=headers,
                )
                response.raise_for_status()
                return response.text

            request = urllib.request.Request(source, headers=headers)
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                charset = response.headers.get_content_charset() or "utf-8"
                return response.read().decode(charset)

        def _retryable(exc: Exception) -> bool:
            if isinstance(exc, urllib.error.HTTPError):
                return exc.code == 429 or exc.code >= 500
            response = getattr(exc, "response", None)
            if response is not None:
                status = getattr(response, "status_code", 0)
                return status == 429 or status >= 500
            return isinstance(
                exc,
                (
                    urllib.error.URLError,
                    TimeoutError,
                    OSError,
                    ConnectionError,
                ),
            )

        return retry_with_backoff(
            _do_fetch,
            max_attempts=self._max_attempts,
            retryable=_retryable,
        )


# --------------------------------------------------------------------------- #
# HTML parsing (stdlib html.parser)
# --------------------------------------------------------------------------- #


def _class_set(attrs: list[tuple[str, str | None]]) -> set[str]:
    for name, value in attrs:
        if name == "class" and value:
            return set(value.split())
    return set()


def _attr(attrs: list[tuple[str, str | None]], name: str) -> str | None:
    for key, value in attrs:
        if key == name:
            return value
    return None


@dataclass
class _ArticleData:
    """Parsed fields from a single <article class="product">."""

    sku: str | None = None
    title: str | None = None
    price_text: str | None = None
    rating_text: str | None = None
    link_href: str | None = None


class _ListingsHTMLParser(HTMLParser):
    """Extract product articles from listing HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.articles: list[_ArticleData] = []
        self._article: _ArticleData | None = None
        self._capture: str | None = None
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = _class_set(attrs)

        if tag == "article" and "product" in classes:
            self._article = _ArticleData(sku=_attr(attrs, "data-sku"))
            return

        if self._article is None or self._capture is not None:
            return

        if tag == "a" and "link" in classes:
            self._article.link_href = _attr(attrs, "href")
            return

        if tag in ("h2", "span"):
            if "title" in classes:
                self._capture = "title"
                self._buf = []
            elif "price" in classes:
                self._capture = "price"
                self._buf = []
            elif "rating" in classes:
                self._capture = "rating"
                self._buf = []

    def handle_endtag(self, tag: str) -> None:
        if self._capture is not None and tag in ("h2", "span"):
            text = "".join(self._buf)
            if self._article is not None:
                if self._capture == "title":
                    self._article.title = text
                elif self._capture == "price":
                    self._article.price_text = text
                elif self._capture == "rating":
                    self._article.rating_text = text
            self._capture = None
            self._buf = []
            return

        if tag == "article" and self._article is not None:
            self.articles.append(self._article)
            self._article = None

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._buf.append(data)


def _parse_product_articles(html: str) -> list[_ArticleData]:
    parser = _ListingsHTMLParser()
    parser.feed(html)
    parser.close()
    return parser.articles


# --------------------------------------------------------------------------- #
# Parsing, cleaning, deduplication
# --------------------------------------------------------------------------- #

CSV_COLUMNS = ("sku", "title", "price", "currency", "rating", "url")

_PRICE_RE = re.compile(
    r"(?P<currency>USD|EUR|GBP|\$|€|£)?\s*"
    r"(?P<amount>\d+(?:\.\d{2})?)",
    re.IGNORECASE,
)
_RATING_RE = re.compile(r"(\d+(?:\.\d+)?)")


@dataclass(frozen=True)
class Product:
    """Normalized product listing row."""

    sku: str | None
    title: str
    price: float
    currency: str
    rating: float | None
    url: str | None
    dedupe_key: str = field(repr=False, compare=False)

    def to_row(self) -> dict[str, Any]:
        row = asdict(self)
        row.pop("dedupe_key", None)
        return row


def _normalize_whitespace(text: str) -> str:
    return " ".join(text.split())


def parse_price(raw: str | None) -> tuple[float | None, str]:
    """Parse a price string into (amount, currency_code). Defaults currency to USD."""
    if not raw or not str(raw).strip():
        return None, "USD"

    text = str(raw).strip()
    match = _PRICE_RE.search(text.replace(",", ""))
    if not match:
        return None, "USD"

    amount_text = match.group("amount").replace(",", "")
    try:
        amount = float(amount_text)
    except ValueError:
        return None, "USD"

    symbol = (match.group("currency") or "").upper()
    currency_map = {"$": "USD", "€": "EUR", "£": "GBP"}
    currency = currency_map.get(symbol, symbol if symbol in {"USD", "EUR", "GBP"} else "USD")
    return amount, currency


def parse_rating(raw: str | None) -> float | None:
    """Extract a numeric rating from messy text like '4.8 stars'."""
    if raw is None or not str(raw).strip():
        return None
    match = _RATING_RE.search(str(raw))
    if not match:
        return None
    value = float(match.group(1))
    if value < 0 or value > 5:
        return None
    return round(value, 2)


def normalize_url(raw: str | None, base_url: str | None = None) -> str | None:
    """Normalize relative URLs and strip tracking query params."""
    if not raw or not str(raw).strip():
        return None
    href = str(raw).strip()
    if base_url and not urlparse(href).netloc:
        href = urljoin(base_url, href)
    parsed = urlparse(href)
    # Drop common tracking params for dedup-friendly canonical URLs.
    return parsed._replace(query="", fragment="").geturl()


def make_dedupe_key(
    *,
    sku: str | None,
    title: str,
    price: float,
    currency: str,
) -> str:
    """Stable deduplication key: prefer SKU, else title+price+currency."""
    if sku:
        return f"sku:{sku.strip().upper()}"
    normalized_title = _normalize_whitespace(title).casefold()
    return f"title:{normalized_title}|{currency}:{price:.2f}"


def parse_product_article(article: Any, *, base_url: str | None = None) -> Product | None:
    """Parse a single <article class="product"> into a Product, or None if invalid."""
    title_raw = getattr(article, "title", None)
    if title_raw is None:
        return None
    title = _normalize_whitespace(title_raw)
    if not title:
        return None

    sku_raw = getattr(article, "sku", None)
    sku = _normalize_whitespace(sku_raw) if sku_raw else None
    if sku == "":
        sku = None

    price_text = getattr(article, "price_text", None)
    price, currency = parse_price(price_text)

    if price is None:
        return None

    rating_text = getattr(article, "rating_text", None)
    rating = parse_rating(rating_text)

    link_href = getattr(article, "link_href", None)
    url = normalize_url(link_href, base_url=base_url)

    dedupe_key = make_dedupe_key(sku=sku, title=title, price=price, currency=currency)

    return Product(
        sku=sku,
        title=title,
        price=round(price, 2),
        currency=currency,
        rating=rating,
        url=url,
        dedupe_key=dedupe_key,
    )


def parse_listings_html(html: str, *, base_url: str | None = None) -> list[Product]:
    """Extract all product articles from listing HTML."""
    products: list[Product] = []
    for article in _parse_product_articles(html):
        product = parse_product_article(article, base_url=base_url)
        if product is not None:
            products.append(product)
    return products


def _product_identity_keys(product: Product) -> set[str]:
    """All keys that should identify the same listing for deduplication."""
    keys = {
        product.dedupe_key,
        make_dedupe_key(
            sku=None,
            title=product.title,
            price=product.price,
            currency=product.currency,
        ),
    }
    if product.sku:
        keys.add(f"sku:{product.sku.strip().upper()}")
    return keys


def dedupe_products(products: list[Product]) -> list[Product]:
    """Remove duplicate listings, keeping the first occurrence of each key."""
    seen: set[str] = set()
    unique: list[Product] = []
    for product in products:
        keys = _product_identity_keys(product)
        if keys & seen:
            continue
        seen.update(keys)
        unique.append(product)
    return unique


def sort_products(products: list[Product]) -> list[Product]:
    """Stable sort by SKU (if present) then title for deterministic CSV output."""
    return sorted(
        products,
        key=lambda p: (
            p.sku is None,
            (p.sku or "").upper(),
            p.title.casefold(),
        ),
    )


def products_to_csv_rows(products: list[Product]) -> list[dict[str, Any]]:
    """Convert products to CSV-ready dict rows."""
    return [p.to_row() for p in products]


def write_csv(products: list[Product], path: Path | str) -> None:
    """Write *products* to a CSV file with a fixed column order."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    rows = products_to_csv_rows(products)
    with out.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


# --------------------------------------------------------------------------- #
# Public pipeline
# --------------------------------------------------------------------------- #


def scrape_to_products(
    source: str,
    fetcher: PageFetcher | None = None,
    *,
    base_url: str | None = None,
) -> list[Product]:
    """Fetch HTML from *source*, parse listings, dedupe, and return sorted products."""
    page_fetcher = fetcher if fetcher is not None else _default_fetcher(source)
    html = page_fetcher.fetch(source)
    resolved_base = base_url
    if resolved_base is None and source.startswith(("http://", "https://")):
        parsed = urlparse(source)
        resolved_base = f"{parsed.scheme}://{parsed.netloc}"
    parsed = parse_listings_html(html, base_url=resolved_base)
    return sort_products(dedupe_products(parsed))


def scrape_to_csv(
    source: str,
    output_path: Path | str,
    fetcher: PageFetcher | None = None,
    *,
    base_url: str | None = None,
) -> list[Product]:
    """End-to-end: scrape *source* and write deduplicated CSV to *output_path*."""
    products = scrape_to_products(source, fetcher, base_url=base_url)
    write_csv(products, output_path)
    return products


def _default_fetcher(source: str) -> PageFetcher:
    """Choose FixtureFetcher for paths, HttpFetcher for URLs."""
    if source.startswith(("http://", "https://")):
        return HttpFetcher()
    return FixtureFetcher()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(
            "usage: python scraper.py <file.html | --url URL> [-o output.csv]\n"
            "       Parses product listings into a clean deduplicated CSV.",
            file=sys.stderr,
        )
        return 2 if args else 0

    source = args[0]
    output = Path("output/products.csv")
    idx = 1
    if source == "--url":
        if len(args) < 2:
            print("error: --url requires a URL argument", file=sys.stderr)
            return 2
        source = args[1]
        idx = 2

    while idx < len(args):
        if args[idx] in ("-o", "--output") and idx + 1 < len(args):
            output = Path(args[idx + 1])
            idx += 2
        else:
            print(f"error: unknown argument: {args[idx]}", file=sys.stderr)
            return 2

    products = scrape_to_csv(source, output)
    print(f"Wrote {len(products)} products to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
