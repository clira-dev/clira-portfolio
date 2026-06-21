#!/usr/bin/env python3
"""Production REST client wrapper.

A small, dependency-light HTTP client that wraps any transport with the
behaviours production integrations need:

  * Retries with exponential backoff and jitter on transient failures.
  * Rate-limit handling (HTTP 429 + ``Retry-After`` header).
  * In-memory response caching with a configurable TTL.
  * Cursor/page pagination as a Python iterator.

The transport layer is pluggable — pass a real ``UrllibTransport`` in production
or a deterministic ``StubTransport`` for demos and tests. No secrets are
hardcoded; credentials are read from environment variables only.

Usage
-----
    export API_BASE_URL="https://api.example.com"
    export API_BEARER_TOKEN="..."          # optional

    python api_client.py sample_requests.json

Without network credentials the CLI uses ``StubTransport`` and writes results
to ``output/``.

Dependencies: Python standard library only at runtime.
"""

from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterator

# --------------------------------------------------------------------------- #
# Configuration (secrets by env reference only)
# --------------------------------------------------------------------------- #

BASE_URL_ENV = "API_BASE_URL"
BEARER_TOKEN_ENV = "API_BEARER_TOKEN"

DEFAULT_RETRY_ATTEMPTS = 5
DEFAULT_BASE_DELAY = 0.5
DEFAULT_MAX_DELAY = 60.0
DEFAULT_JITTER = 0.25
DEFAULT_CACHE_TTL = 300.0

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


# --------------------------------------------------------------------------- #
# HTTP primitives
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class HTTPResponse:
    """Normalized HTTP response returned by every transport."""

    status_code: int
    headers: dict[str, str]
    body: bytes
    url: str

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8"))

    def text(self) -> str:
        return self.body.decode("utf-8")


class HTTPTransport(ABC):
    """Low-level HTTP adapter — swap for mocks in tests."""

    @abstractmethod
    def send(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        timeout: float = 30.0,
    ) -> HTTPResponse:
        """Execute one HTTP round-trip and return the response."""


class UrllibTransport(HTTPTransport):
    """Production transport using :mod:`urllib.request` (no extra deps)."""

    def send(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        timeout: float = 30.0,
    ) -> HTTPResponse:
        if params:
            query = urllib.parse.urlencode(params, doseq=True)
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{query}"

        data: bytes | None = None
        req_headers = dict(headers or {})
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")

        request = urllib.request.Request(
            url, data=data, headers=req_headers, method=method.upper()
        )

        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                body = resp.read()
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return HTTPResponse(
                    status_code=resp.status,
                    headers=hdrs,
                    body=body,
                    url=url,
                )
        except urllib.error.HTTPError as exc:
            body = exc.read()
            hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            return HTTPResponse(
                status_code=exc.code,
                headers=hdrs,
                body=body,
                url=url,
            )


# --------------------------------------------------------------------------- #
# Stub transport (offline demo + portfolio runs)
# --------------------------------------------------------------------------- #

_STUB_HEALTH = {"status": "ok", "service": "inventory-api", "version": "2.4.1"}
_STUB_USER = {
    "id": 42,
    "name": "Jordan Lee",
    "email": "jordan@example.com",
    "plan": "pro",
}
_STUB_PRODUCT_PAGES: dict[int, dict[str, Any]] = {
    1: {
        "items": [
            {"sku": "WGT-001", "name": "Widget A", "price": 19.99},
            {"sku": "WGT-002", "name": "Widget B", "price": 24.5},
        ],
        "page": 1,
        "total_pages": 3,
    },
    2: {
        "items": [
            {"sku": "WGT-003", "name": "Widget C", "price": 12.0},
            {"sku": "WGT-004", "name": "Widget D", "price": 8.75},
        ],
        "page": 2,
        "total_pages": 3,
    },
    3: {
        "items": [{"sku": "WGT-005", "name": "Widget E", "price": 31.25}],
        "page": 3,
        "total_pages": 3,
    },
}


class StubTransport(HTTPTransport):
    """Deterministic canned responses — no network, no API keys."""

    def __init__(self) -> None:
        self.call_log: list[tuple[str, str, dict[str, Any] | None]] = []

    def send(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        timeout: float = 30.0,
    ) -> HTTPResponse:
        self.call_log.append((method.upper(), url, params))
        path = urllib.parse.urlparse(url).path

        if path == "/health":
            payload = _STUB_HEALTH
        elif path == "/users/42":
            payload = _STUB_USER
        elif path == "/products":
            page = int((params or {}).get("page", 1))
            payload = _STUB_PRODUCT_PAGES.get(
                page,
                {"items": [], "page": page, "total_pages": 3},
            )
        else:
            payload = {"error": "not_found", "path": path}

        body = json.dumps(payload).encode("utf-8")
        return HTTPResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=body,
            url=url,
        )


# --------------------------------------------------------------------------- #
# Retry / backoff helpers
# --------------------------------------------------------------------------- #


def compute_backoff_delay(
    attempt: int,
    *,
    base_delay: float = DEFAULT_BASE_DELAY,
    max_delay: float = DEFAULT_MAX_DELAY,
    jitter: float = DEFAULT_JITTER,
    rng: random.Random | None = None,
) -> float:
    """Exponential backoff with capped jitter: base * 2**attempt + U(0, jitter)."""
    rng = rng or random.Random()
    exponential = base_delay * (2**attempt)
    delay = min(exponential, max_delay) + rng.uniform(0, jitter)
    return min(delay, max_delay)


def parse_retry_after(headers: dict[str, str], now: float | None = None) -> float | None:
    """Parse ``Retry-After`` as seconds or HTTP-date; return wait seconds or None."""
    value = headers.get("retry-after")
    if not value:
        return None
    value = value.strip()
    try:
        return float(value)
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(value)
        current = time.time() if now is None else now
        return max(0.0, retry_at.timestamp() - current)
    except (TypeError, ValueError, OverflowError):
        return None


# --------------------------------------------------------------------------- #
# Response cache
# --------------------------------------------------------------------------- #


@dataclass
class ResponseCache:
    """Simple in-memory GET cache keyed by URL + sorted query params."""

    ttl_seconds: float = DEFAULT_CACHE_TTL
    _entries: dict[str, tuple[float, HTTPResponse]] = field(default_factory=dict)

    def _cache_key(self, method: str, url: str, params: dict[str, Any] | None) -> str:
        if params:
            query = urllib.parse.urlencode(sorted(params.items()), doseq=True)
            return f"{method.upper()} {url}?{query}"
        return f"{method.upper()} {url}"

    def get(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        *,
        now: float | None = None,
    ) -> HTTPResponse | None:
        if method.upper() != "GET":
            return None
        key = self._cache_key(method, url, params)
        entry = self._entries.get(key)
        if entry is None:
            return None
        stored_at, response = entry
        current = time.time() if now is None else now
        if current - stored_at > self.ttl_seconds:
            del self._entries[key]
            return None
        return response

    def set(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        response: HTTPResponse,
        *,
        now: float | None = None,
    ) -> None:
        if method.upper() != "GET" or response.status_code != 200:
            return
        key = self._cache_key(method, url, params)
        current = time.time() if now is None else now
        self._entries[key] = (current, response)

    def clear(self) -> None:
        self._entries.clear()


# --------------------------------------------------------------------------- #
# Resilient client
# --------------------------------------------------------------------------- #


@dataclass
class RetryConfig:
    max_attempts: int = DEFAULT_RETRY_ATTEMPTS
    base_delay: float = DEFAULT_BASE_DELAY
    max_delay: float = DEFAULT_MAX_DELAY
    jitter: float = DEFAULT_JITTER
    retry_statuses: frozenset[int] = RETRYABLE_STATUS_CODES


class ResilientAPIClient:
    """REST wrapper with retries, caching, pagination, and rate-limit handling."""

    def __init__(
        self,
        transport: HTTPTransport,
        *,
        base_url: str = "",
        default_headers: dict[str, str] | None = None,
        retry: RetryConfig | None = None,
        cache: ResponseCache | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._transport = transport
        self._base_url = base_url.rstrip("/")
        self._default_headers = dict(default_headers or {})
        self._retry = retry or RetryConfig()
        self._cache = cache if cache is not None else ResponseCache()
        self._sleep = sleep_fn
        self._rng = rng or random.Random()

    def _full_url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        if not path.startswith("/"):
            path = f"/{path}"
        return f"{self._base_url}{path}"

    def _merge_headers(self, headers: dict[str, str] | None) -> dict[str, str]:
        merged = dict(self._default_headers)
        if headers:
            merged.update(headers)
        return merged

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        headers: dict[str, str] | None = None,
        use_cache: bool = True,
        timeout: float = 30.0,
    ) -> HTTPResponse:
        """Send a request with retries, optional caching, and rate-limit waits."""
        url = self._full_url(path)
        method_upper = method.upper()
        hdrs = self._merge_headers(headers)

        if use_cache and method_upper == "GET":
            cached = self._cache.get(method_upper, url, params)
            if cached is not None:
                return cached

        last_response: HTTPResponse | None = None
        for attempt in range(self._retry.max_attempts):
            response = self._transport.send(
                method_upper,
                url,
                headers=hdrs,
                params=params,
                json_body=json_body,
                timeout=timeout,
            )
            last_response = response

            if response.status_code not in self._retry.retry_statuses:
                if (
                    use_cache
                    and method_upper == "GET"
                    and 200 <= response.status_code < 300
                ):
                    self._cache.set(method_upper, url, params, response)
                return response

            if attempt >= self._retry.max_attempts - 1:
                break

            retry_after = parse_retry_after(response.headers)
            if response.status_code == 429 and retry_after is not None:
                delay = min(retry_after, self._retry.max_delay)
            else:
                delay = compute_backoff_delay(
                    attempt,
                    base_delay=self._retry.base_delay,
                    max_delay=self._retry.max_delay,
                    jitter=self._retry.jitter,
                    rng=self._rng,
                )
            self._sleep(delay)

        assert last_response is not None
        return last_response

    def get(self, path: str, **kwargs: Any) -> HTTPResponse:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> HTTPResponse:
        kwargs.setdefault("use_cache", False)
        return self.request("POST", path, **kwargs)

    def paginate(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        items_key: str = "items",
        page_param: str = "page",
        total_pages_key: str = "total_pages",
        start_page: int = 1,
        max_pages: int | None = None,
        use_cache: bool = False,
    ) -> Iterator[dict[str, Any]]:
        """Yield individual records across paginated list endpoints."""
        page = start_page
        pages_fetched = 0

        while True:
            if max_pages is not None and pages_fetched >= max_pages:
                return

            page_params = dict(params or {})
            page_params[page_param] = page
            response = self.get(path, params=page_params, use_cache=use_cache)

            if response.status_code != 200:
                return

            data = response.json()
            if not isinstance(data, dict):
                return

            items = data.get(items_key) or []
            if not isinstance(items, list):
                return

            for item in items:
                if isinstance(item, dict):
                    yield item

            pages_fetched += 1
            total_pages = data.get(total_pages_key)
            if isinstance(total_pages, int):
                if page >= total_pages:
                    return
            elif not items:
                return

            page += 1


# --------------------------------------------------------------------------- #
# Factory helpers
# --------------------------------------------------------------------------- #


def default_transport() -> HTTPTransport:
    """Return UrllibTransport when a base URL is configured, else StubTransport."""
    if os.environ.get(BASE_URL_ENV):
        return UrllibTransport()
    return StubTransport()


def build_client(transport: HTTPTransport | None = None) -> ResilientAPIClient:
    """Construct a client with env-derived base URL and bearer token."""
    transport = transport if transport is not None else default_transport()
    base_url = os.environ.get(BASE_URL_ENV, "https://api.example.com")
    headers: dict[str, str] = {}
    token = os.environ.get(BEARER_TOKEN_ENV)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return ResilientAPIClient(transport, base_url=base_url, default_headers=headers)


# --------------------------------------------------------------------------- #
# Demo runner (reads sample_requests.json)
# --------------------------------------------------------------------------- #


def run_sample_plan(plan: dict[str, Any], client: ResilientAPIClient) -> dict[str, Any]:
    """Execute a sample request plan and return a structured result dict."""
    results: dict[str, Any] = {
        "transport": type(client._transport).__name__,
        "base_url": client._base_url,
        "single_requests": [],
        "paginated_items": [],
        "cache_stats": {},
    }

    for spec in plan.get("single_requests", []):
        method = spec.get("method", "GET")
        path = spec["path"]
        params = spec.get("params")
        use_cache = spec.get("use_cache", True)
        response = client.request(
            method,
            path,
            params=params,
            use_cache=use_cache,
        )
        results["single_requests"].append(
            {
                "method": method,
                "path": path,
                "status_code": response.status_code,
                "body": response.json(),
                "cached_on_repeat": False,
            }
        )

    # Demonstrate cache hit on a repeated GET.
    repeat = plan.get("cache_demo")
    if repeat:
        first = client.get(repeat["path"], params=repeat.get("params"), use_cache=True)
        second = client.get(repeat["path"], params=repeat.get("params"), use_cache=True)
        transport_calls = len(getattr(client._transport, "call_log", []))
        results["cache_stats"] = {
            "path": repeat["path"],
            "first_status": first.status_code,
            "second_status": second.status_code,
            "transport_calls_after_demo": transport_calls,
        }

    paginate_spec = plan.get("paginate")
    if paginate_spec:
        items = list(
            client.paginate(
                paginate_spec["path"],
                params=paginate_spec.get("params"),
                items_key=paginate_spec.get("items_key", "items"),
                page_param=paginate_spec.get("page_param", "page"),
                total_pages_key=paginate_spec.get("total_pages_key", "total_pages"),
            )
        )
        results["paginated_items"] = items

    return results


def write_output(result: dict[str, Any], outdir: Path) -> Path:
    outdir.mkdir(parents=True, exist_ok=True)
    out_path = outdir / "sample_output.json"
    out_path.write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return out_path


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        description="Run the resilient API client against a sample request plan."
    )
    parser.add_argument(
        "input",
        nargs="?",
        default="sample_requests.json",
        type=Path,
        help="Path to the JSON request plan (default: sample_requests.json).",
    )
    parser.add_argument(
        "--outdir",
        type=Path,
        default=Path("output"),
        help="Directory for JSON output (default: output/).",
    )
    args = parser.parse_args(argv)

    if not args.input.exists():
        print(f"error: input file not found: {args.input}", file=sys.stderr)
        return 2

    plan = json.loads(args.input.read_text(encoding="utf-8"))
    client = build_client()
    result = run_sample_plan(plan, client)
    out_path = write_output(result, args.outdir)

    print(json.dumps(result, indent=2, ensure_ascii=False))
    print(f"\nWrote {out_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
