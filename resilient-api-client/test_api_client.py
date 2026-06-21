"""Tests for the resilient API client.

All tests run offline with deterministic mock transports — no network or API keys.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from api_client import (
    HTTPResponse,
    HTTPTransport,
    ResilientAPIClient,
    ResponseCache,
    RetryConfig,
    StubTransport,
    build_client,
    compute_backoff_delay,
    parse_retry_after,
    run_sample_plan,
)


# --------------------------------------------------------------------------- #
# Mock transport helpers
# --------------------------------------------------------------------------- #


class MockTransport(HTTPTransport):
    """Scriptable transport for retry, cache, and pagination tests."""

    def __init__(self, responses: list[HTTPResponse | Exception] | None = None) -> None:
        self._queue: list[HTTPResponse | Exception] = list(responses or [])
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def enqueue(self, item: HTTPResponse | Exception) -> None:
        self._queue.append(item)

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
        self.calls.append((method.upper(), url, params))
        if not self._queue:
            return HTTPResponse(404, {}, b"{}", url)
        item = self._queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _json_response(
    status: int,
    payload: Any,
    url: str = "https://api.example.com/test",
    headers: dict[str, str] | None = None,
) -> HTTPResponse:
    hdrs = {"content-type": "application/json"}
    if headers:
        hdrs.update(headers)
    return HTTPResponse(
        status_code=status,
        headers=hdrs,
        body=json.dumps(payload).encode("utf-8"),
        url=url,
    )


class RecordingSleep:
    """Capture sleep delays for deterministic retry assertions."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


# --------------------------------------------------------------------------- #
# Backoff + Retry-After parsing
# --------------------------------------------------------------------------- #


def test_compute_backoff_exponential_with_jitter():
    rng = __import__("random").Random(0)
    d0 = compute_backoff_delay(0, base_delay=1.0, jitter=0.0, rng=rng)
    d1 = compute_backoff_delay(1, base_delay=1.0, jitter=0.0, rng=rng)
    d2 = compute_backoff_delay(2, base_delay=1.0, jitter=0.0, rng=rng)
    assert d0 == pytest.approx(1.0)
    assert d1 == pytest.approx(2.0)
    assert d2 == pytest.approx(4.0)


def test_compute_backoff_respects_max_delay():
    rng = __import__("random").Random(0)
    delay = compute_backoff_delay(10, base_delay=1.0, max_delay=5.0, jitter=0.0, rng=rng)
    assert delay == pytest.approx(5.0)


def test_compute_backoff_adds_jitter():
    rng = __import__("random").Random(42)
    delay = compute_backoff_delay(0, base_delay=1.0, jitter=0.5, rng=rng)
    assert 1.0 <= delay <= 1.5


def test_parse_retry_after_seconds():
    assert parse_retry_after({"retry-after": "3"}) == pytest.approx(3.0)


def test_parse_retry_after_missing():
    assert parse_retry_after({}) is None


# --------------------------------------------------------------------------- #
# Response cache
# --------------------------------------------------------------------------- #


def test_cache_hit_within_ttl():
    cache = ResponseCache(ttl_seconds=60.0)
    resp = _json_response(200, {"ok": True})
    cache.set("GET", "https://api.example.com/x", None, resp, now=1000.0)
    hit = cache.get("GET", "https://api.example.com/x", None, now=1010.0)
    assert hit is resp


def test_cache_miss_after_ttl():
    cache = ResponseCache(ttl_seconds=10.0)
    resp = _json_response(200, {"ok": True})
    cache.set("GET", "https://api.example.com/x", None, resp, now=1000.0)
    assert cache.get("GET", "https://api.example.com/x", None, now=1011.0) is None


def test_cache_ignores_non_get():
    cache = ResponseCache()
    resp = _json_response(200, {"ok": True})
    cache.set("POST", "https://api.example.com/x", None, resp)
    assert cache.get("POST", "https://api.example.com/x", None) is None


# --------------------------------------------------------------------------- #
# Retries
# --------------------------------------------------------------------------- #


def test_retries_transient_503_then_succeeds():
    transport = MockTransport(
        [
            _json_response(503, {"error": "unavailable"}),
            _json_response(503, {"error": "unavailable"}),
            _json_response(200, {"ok": True}),
        ]
    )
    sleeper = RecordingSleep()
    client = ResilientAPIClient(
        transport,
        base_url="https://api.example.com",
        retry=RetryConfig(max_attempts=5, base_delay=0.1, jitter=0.0),
        sleep_fn=sleeper,
        rng=__import__("random").Random(0),
    )

    response = client.get("/widgets")

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert len(transport.calls) == 3
    assert len(sleeper.delays) == 2
    assert sleeper.delays[0] == pytest.approx(0.1)
    assert sleeper.delays[1] == pytest.approx(0.2)


def test_rate_limit_429_honors_retry_after():
    transport = MockTransport(
        [
            _json_response(429, {"error": "rate_limited"}, headers={"retry-after": "2"}),
            _json_response(200, {"ok": True}),
        ]
    )
    sleeper = RecordingSleep()
    client = ResilientAPIClient(
        transport,
        base_url="https://api.example.com",
        retry=RetryConfig(max_attempts=3, base_delay=0.1, jitter=0.0),
        sleep_fn=sleeper,
    )

    response = client.get("/limited")

    assert response.status_code == 200
    assert sleeper.delays == [pytest.approx(2.0)]


def test_exhausted_retries_returns_last_response():
    transport = MockTransport(
        [
            _json_response(503, {"n": 1}),
            _json_response(503, {"n": 2}),
            _json_response(503, {"n": 3}),
        ]
    )
    sleeper = RecordingSleep()
    client = ResilientAPIClient(
        transport,
        base_url="https://api.example.com",
        retry=RetryConfig(max_attempts=3, base_delay=0.0, jitter=0.0),
        sleep_fn=sleeper,
    )

    response = client.get("/fail")

    assert response.status_code == 503
    assert response.json() == {"n": 3}
    assert len(transport.calls) == 3


# --------------------------------------------------------------------------- #
# Caching through client
# --------------------------------------------------------------------------- #


def test_client_serves_cached_get_without_second_transport_call():
    transport = MockTransport([_json_response(200, {"v": 1})])
    client = ResilientAPIClient(transport, base_url="https://api.example.com")

    first = client.get("/cached")
    second = client.get("/cached")

    assert first.json() == second.json() == {"v": 1}
    assert len(transport.calls) == 1


def test_post_bypasses_cache():
    transport = MockTransport(
        [
            _json_response(200, {"created": True}),
            _json_response(200, {"created": True}),
        ]
    )
    client = ResilientAPIClient(transport, base_url="https://api.example.com")

    client.post("/items", json_body={"name": "a"})
    client.post("/items", json_body={"name": "a"})

    assert len(transport.calls) == 2


# --------------------------------------------------------------------------- #
# Pagination
# --------------------------------------------------------------------------- #


def test_paginate_yields_all_items_across_pages():
    def page_response(page: int) -> HTTPResponse:
        pages = {
            1: {"items": [{"id": 1}, {"id": 2}], "page": 1, "total_pages": 2},
            2: {"items": [{"id": 3}], "page": 2, "total_pages": 2},
        }
        return _json_response(200, pages[page], url=f"https://api.example.com/items?page={page}")

    transport = MockTransport([page_response(1), page_response(2)])
    client = ResilientAPIClient(transport, base_url="https://api.example.com")

    ids = [item["id"] for item in client.paginate("/items", params={"limit": 2})]

    assert ids == [1, 2, 3]
    assert len(transport.calls) == 2
    assert transport.calls[0][2] == {"limit": 2, "page": 1}
    assert transport.calls[1][2] == {"limit": 2, "page": 2}


def test_paginate_stops_on_empty_page():
    transport = MockTransport(
        [
            _json_response(200, {"items": [], "page": 1}),
        ]
    )
    client = ResilientAPIClient(transport, base_url="https://api.example.com")

    items = list(client.paginate("/empty"))

    assert items == []
    assert len(transport.calls) == 1


# --------------------------------------------------------------------------- #
# Stub transport + sample plan (offline demo)
# --------------------------------------------------------------------------- #


def test_stub_transport_health_and_user():
    transport = StubTransport()
    client = ResilientAPIClient(transport, base_url="https://api.example.com")

    health = client.get("/health").json()
    user = client.get("/users/42").json()

    assert health["status"] == "ok"
    assert user["id"] == 42
    assert user["name"] == "Jordan Lee"


def test_run_sample_plan_offline():
    plan = json.loads(
        (__import__("pathlib").Path(__file__).parent / "sample_requests.json").read_text()
    )
    client = ResilientAPIClient(StubTransport(), base_url="https://api.example.com")
    result = run_sample_plan(plan, client)

    assert result["transport"] == "StubTransport"
    assert len(result["single_requests"]) == 2
    assert result["single_requests"][0]["body"]["status"] == "ok"
    assert result["single_requests"][1]["body"]["email"] == "jordan@example.com"
    assert len(result["paginated_items"]) == 5
    assert result["paginated_items"][0]["sku"] == "WGT-001"
    assert result["paginated_items"][-1]["sku"] == "WGT-005"
    assert result["cache_stats"]["first_status"] == 200
    assert result["cache_stats"]["second_status"] == 200


def test_build_client_uses_stub_without_base_url_env(monkeypatch):
    monkeypatch.delenv("API_BASE_URL", raising=False)
    client = build_client()
    assert isinstance(client._transport, StubTransport)


def test_build_client_adds_bearer_header(monkeypatch):
    monkeypatch.setenv("API_BASE_URL", "https://api.example.com")
    monkeypatch.setenv("API_BEARER_TOKEN", "test-token-value")
    client = build_client(StubTransport())
    assert client._default_headers["Authorization"] == "Bearer test-token-value"
