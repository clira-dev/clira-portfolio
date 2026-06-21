#!/usr/bin/env python3
"""AI-powered ERP/CRM order integration.

Ingests incoming order emails or free-text purchase requests, uses an LLM to
extract and validate structured order data, then creates or updates CRM records
via a REST API client with content-addressed idempotency keys, transport-aware
retries, structured logging, and defensive error handling.

Design highlights
-----------------
* **Content-addressed idempotency** — the key hashes the *full normalized order
  payload*, not just ``order_id|email``. A duplicate forward of the same PO is a
  safe replay; a corrected re-send (changed quantity, price, address…) produces a
  *different* key, so the correction is never silently swallowed as a replay.
* **Transport-aware retries** — both HTTP 5xx responses *and* transport-level
  failures (connection reset, DNS error, read timeout) are retried with
  exponential backoff + jitter, bounded by a max-attempts budget and a wall-clock
  deadline.
* **Typed errors + structured logging** — every retry, give-up, and replay is
  logged as a structured event; failures surface as typed exceptions.

Usage
-----
    export ANTHROPIC_API_KEY="DEMO-PLACEHOLDER"   # optional; falls back to StubClient
    export CRM_API_BASE_URL="https://crm.example.com"
    export CRM_API_TOKEN="DEMO-PLACEHOLDER"

    python integration.py sample_incoming_order.txt

Dependencies: Python standard library only. (The optional ``anthropic`` SDK is
imported lazily and only required if you actually use ``AnthropicClient``.)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"
CRM_BASE_URL_ENV = "CRM_API_BASE_URL"
CRM_TOKEN_ENV = "CRM_API_TOKEN"
DEFAULT_MODEL = "claude-opus-4-8"

VALID_RECORD_ACTIONS = frozenset({"create", "update"})
VALID_CURRENCIES = frozenset({"USD", "EUR", "GBP", "CAD", "AUD"})

# HTTP statuses that are safe to retry (server-side, transient).
RETRYABLE_STATUS = frozenset({502, 503, 504, 429})

_STUB_MARKER = "ORD-2025-7841"

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

logger = logging.getLogger("erp_crm_integration")


# --------------------------------------------------------------------------- #
# Typed errors
# --------------------------------------------------------------------------- #


class IntegrationError(Exception):
    """Base class for all integration errors."""


class TransportError(IntegrationError):
    """A transport-level failure (connection reset, DNS error, timeout).

    Distinct from an HTTP error response: here we never reached a complete
    HTTP round-trip, so a retry is generally safe for idempotent requests.
    """


class RetryBudgetExceeded(IntegrationError):
    """All retry attempts (or the deadline) were exhausted before success."""

    def __init__(self, message: str, *, attempts: int, last_status: int | None) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.last_status = last_status


# --------------------------------------------------------------------------- #
# LLM client interface
# --------------------------------------------------------------------------- #


class LLMClient(ABC):
    """Pluggable LLM backend for order extraction."""

    @abstractmethod
    def complete(self, prompt: str) -> str:
        """Return the model's raw text response to *prompt*."""


class AnthropicClient(LLMClient):
    """Production client using the official Anthropic SDK."""

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        api_key: str | None = None,
    ) -> None:
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - exercised only with the SDK
            raise RuntimeError(
                "anthropic package is required for AnthropicClient; pip install anthropic"
            ) from exc

        key = api_key if api_key is not None else os.environ.get(ANTHROPIC_API_KEY_ENV)
        if not key:
            raise ValueError(f"{ANTHROPIC_API_KEY_ENV} is not set; cannot call Anthropic API.")

        self._client = anthropic.Anthropic(api_key=key)
        self._model = model

    def complete(self, prompt: str) -> str:  # pragma: no cover - needs live SDK
        message = self._client.messages.create(
            model=self._model,
            max_tokens=2048,
            messages=[{"role": "user", "content": prompt}],
        )
        parts: list[str] = []
        for block in message.content:
            if block.type == "text":
                parts.append(block.text)
        return "".join(parts)


STUB_SAMPLE_EXTRACTION: dict[str, Any] = {
    "order_id": "ORD-2025-7841",
    "customer": {
        "name": "Priya Sharma",
        "email": "priya@brightline-supply.example",
        "company": "Brightline Supply Co",
    },
    "line_items": [
        {
            "sku": "CLK-200",
            "description": "Industrial wall clock",
            "quantity": 50,
            "unit_price": 24.0,
        },
        {
            "sku": "DSK-PAD-A",
            "description": "Desk pad bundle",
            "quantity": 100,
            "unit_price": 8.5,
        },
    ],
    "currency": "USD",
    "total_amount": 2050.0,
    "shipping_address": {
        "line1": "410 Harbor Way",
        "city": "Portland",
        "state": "OR",
        "postal_code": "97209",
        "country": "US",
    },
    "notes": "Rush delivery requested by April 2",
    "record_action": "create",
}


class FixedExtractionClient(LLMClient):
    """Test helper that always returns a fixed extraction payload."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def complete(self, prompt: str) -> str:
        return json.dumps(self._payload)


class StubClient(LLMClient):
    """Deterministic offline client for tests and demos without an API key."""

    def __init__(self, *, canned: dict[str, Any] | None = None) -> None:
        self._canned = canned if canned is not None else STUB_SAMPLE_EXTRACTION.copy()
        self.calls: list[str] = []

    def complete(self, prompt: str) -> str:
        self.calls.append(prompt)
        if _STUB_MARKER in prompt:
            return json.dumps(self._canned)
        return json.dumps(
            {
                "order_id": "ORD-GENERIC-001",
                "customer": {
                    "name": "Unknown Buyer",
                    "email": "buyer@example.com",
                    "company": None,
                },
                "line_items": [
                    {
                        "sku": "MISC-001",
                        "description": "Unspecified item",
                        "quantity": 1,
                        "unit_price": 0.0,
                    }
                ],
                "currency": "USD",
                "total_amount": 0.0,
                "shipping_address": None,
                "notes": None,
                "record_action": "create",
            }
        )


# --------------------------------------------------------------------------- #
# CRM REST transport + client
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class HTTPResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes
    url: str

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8"))


class HTTPTransport(ABC):
    @abstractmethod
    def send(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any | None = None,
    ) -> HTTPResponse:
        """Execute one HTTP round-trip.

        Implementations MUST raise :class:`TransportError` for failures where no
        complete HTTP response was received (connection reset, DNS failure, read
        timeout). HTTP error *responses* (4xx/5xx) must be returned as a normal
        :class:`HTTPResponse`, not raised.
        """


class UrllibTransport(HTTPTransport):
    """Production transport using :mod:`urllib.request`."""

    def __init__(self, *, timeout: float = 30.0) -> None:
        self._timeout = timeout

    def send(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any | None = None,
    ) -> HTTPResponse:
        data: bytes | None = None
        req_headers = dict(headers or {})
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")

        request = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as resp:
                body = resp.read()
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return HTTPResponse(resp.status, hdrs, body, url)
        except urllib.error.HTTPError as exc:
            # A complete HTTP response with an error status — NOT a transport error.
            body = exc.read()
            hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            return HTTPResponse(exc.code, hdrs, body, url)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # No complete round-trip: DNS failure, connection reset, timeout, etc.
            raise TransportError(f"{method.upper()} {url} failed: {exc}") from exc


@dataclass
class MockCRMStore:
    """In-memory CRM state for offline tests and demos."""

    contacts: dict[str, dict[str, Any]] = field(default_factory=dict)
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    # idempotency-key -> stored record (for content-addressed replay).
    idempotency: dict[str, dict[str, Any]] = field(default_factory=dict)


class MockCRMTransport(HTTPTransport):
    """Deterministic mock ERP/CRM REST API — no network required.

    Models a server that honors the ``Idempotency-Key`` header: an identical key
    replays the stored record; a *different* key for the same ``order_id`` is a
    conflict (409), because the order already exists with different content.
    """

    def __init__(self, store: MockCRMStore | None = None) -> None:
        self.store = store if store is not None else MockCRMStore()
        self.call_log: list[tuple[str, str, dict[str, str] | None]] = []

    def send(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any | None = None,
    ) -> HTTPResponse:
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        self.call_log.append((method.upper(), url, hdrs))
        path = urllib.parse.urlparse(url).path.rstrip("/") or "/"

        if method.upper() == "POST" and path == "/api/v1/orders":
            return self._create_order(hdrs, json_body)
        if method.upper() == "PUT" and path.startswith("/api/v1/contacts/"):
            email = urllib.parse.unquote(path.split("/")[-1])
            return self._upsert_contact(email, json_body)
        if method.upper() == "GET" and path.startswith("/api/v1/orders/"):
            order_id = path.split("/")[-1]
            return self._get_order(order_id)

        body = json.dumps({"error": "not_found", "path": path}).encode("utf-8")
        return HTTPResponse(404, {"content-type": "application/json"}, body, url)

    def _create_order(
        self,
        headers: dict[str, str],
        payload: Any | None,
    ) -> HTTPResponse:
        if not isinstance(payload, dict):
            return self._json_response(400, {"error": "invalid_body"})

        idem_key = headers.get("idempotency-key")
        if idem_key and idem_key in self.store.idempotency:
            cached = self.store.idempotency[idem_key]
            return self._json_response(200, {**cached, "idempotent_replay": True})

        order_id = str(payload.get("order_id", "")).strip()
        if not order_id:
            return self._json_response(422, {"error": "missing_order_id"})

        if order_id in self.store.orders:
            # Same order_id but a different idempotency key => content changed.
            return self._json_response(
                409,
                {"error": "order_exists", "order_id": order_id},
            )

        record = {
            "crm_order_id": f"CRM-{order_id}",
            "order_id": order_id,
            "status": "received",
            "customer": payload.get("customer"),
            "line_items": payload.get("line_items"),
            "total_amount": payload.get("total_amount"),
            "currency": payload.get("currency"),
            "shipping_address": payload.get("shipping_address"),
            "notes": payload.get("notes"),
        }
        self.store.orders[order_id] = record
        if idem_key:
            self.store.idempotency[idem_key] = record
        return self._json_response(201, record)

    def _upsert_contact(self, email: str, payload: Any | None) -> HTTPResponse:
        if not isinstance(payload, dict):
            return self._json_response(400, {"error": "invalid_body"})
        existing = self.store.contacts.get(email)
        merged = {**(existing or {}), **payload, "email": email}
        action = "updated" if existing else "created"
        self.store.contacts[email] = merged
        return self._json_response(200, {**merged, "contact_action": action})

    def _get_order(self, order_id: str) -> HTTPResponse:
        record = self.store.orders.get(order_id)
        if record is None:
            return self._json_response(404, {"error": "not_found"})
        return self._json_response(200, record)

    @staticmethod
    def _json_response(status: int, payload: dict[str, Any]) -> HTTPResponse:
        body = json.dumps(payload).encode("utf-8")
        return HTTPResponse(status, {"content-type": "application/json"}, body, "")


class ScriptedTransport(HTTPTransport):
    """Test helper: replays a scripted sequence of outcomes, then delegates.

    Each scripted step is either:
      * an ``int`` HTTP status -> returns a synthetic response with that status, or
      * an ``Exception`` instance -> raised (to simulate a transport failure).

    Once the script is exhausted, calls delegate to *inner* (e.g. a working
    :class:`MockCRMTransport`). ``attempts`` counts every ``send`` invocation.
    """

    def __init__(
        self,
        script: list[int | Exception],
        inner: HTTPTransport | None = None,
    ) -> None:
        self._script = list(script)
        self._inner = inner if inner is not None else MockCRMTransport()
        self.attempts = 0
        self._step = 0

    def send(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any | None = None,
    ) -> HTTPResponse:
        self.attempts += 1
        if self._step < len(self._script):
            outcome = self._script[self._step]
            self._step += 1
            if isinstance(outcome, Exception):
                raise outcome
            body = json.dumps({"error": "scripted", "status": outcome}).encode("utf-8")
            return HTTPResponse(outcome, {"content-type": "application/json"}, body, url)
        return self._inner.send(method, url, headers=headers, json_body=json_body)


# --------------------------------------------------------------------------- #
# Retry policy
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RetryPolicy:
    """Exponential backoff with jitter, bounded by attempts and a deadline.

    ``backoff_seconds(attempt)`` returns the delay *before* the given retry
    attempt (1-indexed: attempt 1 is the first retry, after the initial try).
    Delay = min(base * factor**(attempt-1), max_backoff), then full jitter in
    ``[0, delay]`` is applied. Jitter spreads retries to avoid thundering herds.
    """

    max_attempts: int = 3  # total tries, including the first
    base_backoff: float = 0.5
    factor: float = 2.0
    max_backoff: float = 8.0
    deadline_seconds: float = 30.0
    jitter: bool = True

    def base_delay(self, attempt: int) -> float:
        """Un-jittered exponential delay for a 1-indexed retry attempt."""
        if attempt < 1:
            return 0.0
        return min(self.base_backoff * (self.factor ** (attempt - 1)), self.max_backoff)

    def backoff_seconds(self, attempt: int, rng: random.Random | None = None) -> float:
        delay = self.base_delay(attempt)
        if not self.jitter:
            return delay
        r = rng if rng is not None else random
        return r.uniform(0.0, delay)


# --------------------------------------------------------------------------- #
# CRM client
# --------------------------------------------------------------------------- #


class CRMClient:
    """Thin REST client for order + contact sync with robust retries.

    Retries cover BOTH retryable HTTP statuses (5xx/429) and transport errors
    (connection reset, DNS failure, timeout), bounded by ``RetryPolicy``.
    """

    def __init__(
        self,
        transport: HTTPTransport,
        *,
        base_url: str = "https://crm.example.com",
        token: str | None = None,
        retry_policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
        # Backwards-compatible knob: max_retries == max_attempts - 1.
        max_retries: int | None = None,
    ) -> None:
        self._transport = transport
        self._base_url = base_url.rstrip("/")
        self._token = token
        if retry_policy is None:
            attempts = (max_retries + 1) if max_retries is not None else 3
            retry_policy = RetryPolicy(max_attempts=attempts)
        self._retry = retry_policy
        self._sleep = sleep
        self._monotonic = monotonic
        self._rng = rng

    def _url(self, path: str) -> str:
        if not path.startswith("/"):
            path = f"/{path}"
        return f"{self._base_url}{path}"

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        if extra:
            headers.update(extra)
        return headers

    def _request_with_retry(
        self,
        method: str,
        path: str,
        *,
        json_body: Any | None = None,
        headers: dict[str, str] | None = None,
    ) -> HTTPResponse:
        url = self._url(path)
        policy = self._retry
        start = self._monotonic()
        attempt = 0
        last_status: int | None = None
        last_exc: Exception | None = None

        while attempt < policy.max_attempts:
            attempt += 1
            try:
                response = self._transport.send(
                    method, url, headers=self._headers(headers), json_body=json_body
                )
            except TransportError as exc:
                last_exc = exc
                last_status = None
                logger.warning(
                    "transport_error",
                    extra={
                        "event": "transport_error",
                        "method": method,
                        "url": url,
                        "attempt": attempt,
                        "error": str(exc),
                    },
                )
                if not self._should_retry(attempt, start):
                    raise RetryBudgetExceeded(
                        f"{method} {url}: transport failed after {attempt} attempt(s)",
                        attempts=attempt,
                        last_status=None,
                    ) from exc
                self._wait(attempt)
                continue

            last_status = response.status_code
            if response.status_code not in RETRYABLE_STATUS:
                if attempt > 1:
                    logger.info(
                        "request_recovered",
                        extra={
                            "event": "request_recovered",
                            "method": method,
                            "url": url,
                            "attempt": attempt,
                            "status": response.status_code,
                        },
                    )
                return response

            logger.warning(
                "retryable_status",
                extra={
                    "event": "retryable_status",
                    "method": method,
                    "url": url,
                    "attempt": attempt,
                    "status": response.status_code,
                },
            )
            if not self._should_retry(attempt, start):
                logger.error(
                    "retry_budget_exceeded",
                    extra={
                        "event": "retry_budget_exceeded",
                        "method": method,
                        "url": url,
                        "attempts": attempt,
                        "status": response.status_code,
                    },
                )
                return response  # surface the last (retryable) response to caller
            self._wait(attempt)

        # Loop fell through on attempts; reachable only via transport errors that
        # ran out of attempts without tripping the deadline check above.
        raise RetryBudgetExceeded(
            f"{method} {url}: exhausted {policy.max_attempts} attempt(s)",
            attempts=attempt,
            last_status=last_status,
        ) from last_exc

    def _should_retry(self, attempt: int, start: float) -> bool:
        if attempt >= self._retry.max_attempts:
            return False
        elapsed = self._monotonic() - start
        # Don't sleep past the deadline; budget the next backoff too.
        next_delay = self._retry.base_delay(attempt)
        return (elapsed + next_delay) < self._retry.deadline_seconds

    def _wait(self, attempt: int) -> None:
        delay = self._retry.backoff_seconds(attempt, self._rng)
        if delay > 0:
            logger.debug(
                "retry_backoff",
                extra={"event": "retry_backoff", "attempt": attempt, "delay": delay},
            )
            self._sleep(delay)

    def upsert_contact(self, contact: dict[str, Any]) -> HTTPResponse:
        email = str(contact.get("email", "")).strip().lower()
        return self._request_with_retry(
            "PUT",
            f"/api/v1/contacts/{urllib.parse.quote(email)}",
            json_body=contact,
        )

    def create_order(
        self,
        order: dict[str, Any],
        *,
        idempotency_key: str,
    ) -> HTTPResponse:
        return self._request_with_retry(
            "POST",
            "/api/v1/orders",
            json_body=order,
            headers={"Idempotency-Key": idempotency_key},
        )


def default_llm_client() -> LLMClient:
    if os.environ.get(ANTHROPIC_API_KEY_ENV):
        return AnthropicClient()
    return StubClient()


def default_crm_client(transport: HTTPTransport | None = None) -> CRMClient:
    if transport is None:
        if os.environ.get(CRM_BASE_URL_ENV):
            transport = UrllibTransport()
        else:
            transport = MockCRMTransport()
    base_url = os.environ.get(CRM_BASE_URL_ENV, "https://crm.example.com")
    token = os.environ.get(CRM_TOKEN_ENV)
    return CRMClient(transport, base_url=base_url, token=token)


# --------------------------------------------------------------------------- #
# Extraction prompt + parsing
# --------------------------------------------------------------------------- #


def build_extraction_prompt(text: str) -> str:
    return f"""You are an order-processing analyst. Extract structured order data from the message below.

Return ONLY a single JSON object (no markdown fences, no commentary) with exactly:
- order_id (string purchase order or reference number)
- customer (object: name, email, company — company may be null)
- line_items (array of objects: sku, description, quantity, unit_price)
- currency (ISO 4217 code, e.g. USD)
- total_amount (number)
- shipping_address (object with line1, city, state, postal_code, country — or null)
- notes (string or null)
- record_action ("create" for new orders, "update" for amendments)

Tie line item quantities and prices to what the customer requested. Use null only when truly unknown.

INCOMING MESSAGE:
---
{text.strip()}
---
"""


def _strip_fences(raw: str) -> str:
    match = _FENCE_RE.search(raw)
    return match.group(1).strip() if match else raw.strip()


def _try_parse_json(raw: str) -> dict[str, Any] | None:
    text = _strip_fences(raw)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def extract_order(text: str, client: LLMClient | None = None) -> dict[str, Any]:
    """Call the LLM and return normalized extracted order data."""
    llm = client if client is not None else default_llm_client()
    if not text or not str(text).strip():
        return normalize_extraction({})

    try:
        prompt = build_extraction_prompt(text)
        raw = llm.complete(prompt)
        parsed = _try_parse_json(raw) or {}
    except Exception:
        logger.exception("extraction_failed", extra={"event": "extraction_failed"})
        parsed = {}
    return normalize_extraction(parsed)


# --------------------------------------------------------------------------- #
# Validation + normalization
# --------------------------------------------------------------------------- #


def _coerce_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "").replace("$", "")
        try:
            return float(cleaned)
        except ValueError:
            return default
    return default


def _coerce_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return default


def normalize_extraction(raw: dict[str, Any]) -> dict[str, Any]:
    customer_raw = raw.get("customer")
    customer_in: dict[str, Any] = customer_raw if isinstance(customer_raw, dict) else {}
    customer = {
        "name": str(customer_in.get("name") or "").strip() or None,
        "email": str(customer_in.get("email") or "").strip().lower() or None,
        "company": str(customer_in.get("company") or "").strip() or None,
    }

    line_items: list[dict[str, Any]] = []
    items_raw = raw.get("line_items")
    if isinstance(items_raw, list):
        for item in items_raw:
            if not isinstance(item, dict):
                continue
            line_items.append(
                {
                    "sku": str(item.get("sku") or "").strip() or "UNKNOWN",
                    "description": str(item.get("description") or "").strip() or "",
                    "quantity": max(0, _coerce_int(item.get("quantity"), 0)),
                    "unit_price": max(0.0, _coerce_float(item.get("unit_price"), 0.0)),
                }
            )

    addr_raw = raw.get("shipping_address")
    shipping_address: dict[str, Any] | None
    if isinstance(addr_raw, dict) and any(addr_raw.values()):
        shipping_address = {
            "line1": str(addr_raw.get("line1") or "").strip() or None,
            "city": str(addr_raw.get("city") or "").strip() or None,
            "state": str(addr_raw.get("state") or "").strip() or None,
            "postal_code": str(addr_raw.get("postal_code") or "").strip() or None,
            "country": str(addr_raw.get("country") or "").strip() or None,
        }
    else:
        shipping_address = None

    currency = str(raw.get("currency") or "USD").strip().upper()
    if currency not in VALID_CURRENCIES:
        currency = "USD"

    action = str(raw.get("record_action") or "create").strip().lower()
    if action not in VALID_RECORD_ACTIONS:
        action = "create"

    notes_val = raw.get("notes")
    notes = str(notes_val).strip() if notes_val not in (None, "") else None

    return {
        "order_id": str(raw.get("order_id") or "").strip() or None,
        "customer": customer,
        "line_items": line_items,
        "currency": currency,
        "total_amount": max(0.0, _coerce_float(raw.get("total_amount"), 0.0)),
        "shipping_address": shipping_address,
        "notes": notes,
        "record_action": action,
    }


def validate_extraction(data: dict[str, Any]) -> dict[str, Any]:
    issues: list[str] = []
    warnings: list[str] = []

    order_id = data.get("order_id")
    if not order_id:
        issues.append("missing order_id")

    customer = data.get("customer") or {}
    email = customer.get("email")
    if not email:
        issues.append("missing customer.email")
    elif not _EMAIL_RE.match(email):
        issues.append(f"invalid customer.email: {email!r}")

    if not customer.get("name"):
        warnings.append("customer.name is empty")

    if not data.get("line_items"):
        issues.append("line_items is empty")

    total = data.get("total_amount")
    if not isinstance(total, (int, float)) or total <= 0:
        warnings.append("total_amount is zero or missing")

    if data.get("record_action") not in VALID_RECORD_ACTIONS:
        issues.append("invalid record_action")

    computed = sum(
        item["quantity"] * item["unit_price"]
        for item in data.get("line_items") or []
        if isinstance(item, dict)
    )
    if total and computed and abs(computed - float(total)) > 0.02:
        warnings.append(f"total_amount ({total}) differs from line items sum ({computed:.2f})")

    return {
        "valid": len(issues) == 0,
        "issues": issues,
        "warnings": warnings,
    }


# --------------------------------------------------------------------------- #
# Idempotency (content-addressed)
# --------------------------------------------------------------------------- #

# Fields that, if changed, mean "this is a corrected/different order" and so MUST
# produce a different idempotency key. order_id + email scope the key; the content
# hash makes a changed re-send a NON-replay.
_IDEMPOTENT_PAYLOAD_FIELDS = (
    "order_id",
    "customer",
    "line_items",
    "currency",
    "total_amount",
    "shipping_address",
    "notes",
    "record_action",
)


def canonical_order_fingerprint(extraction: dict[str, Any]) -> str:
    """Stable hash of the order-affecting content of *extraction*.

    Uses canonical JSON (sorted keys, no whitespace) over the normalized
    order fields so logically-identical payloads hash identically regardless of
    key order, while ANY meaningful change (quantity, price, address, notes…)
    changes the hash.
    """
    subset = {k: extraction.get(k) for k in _IDEMPOTENT_PAYLOAD_FIELDS}
    canonical = json.dumps(subset, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_idempotency_key(
    order_id: str,
    email: str,
    extraction: dict[str, Any] | None = None,
) -> str:
    """Content-addressed idempotency key for CRM order creation.

    Semantics
    ---------
    * **Same order, forwarded twice** -> identical key -> server replays the
      stored record (no duplicate). This is the safe, common case.
    * **Corrected re-send** (e.g. a quantity fixed, an address changed) -> the
      content fingerprint differs -> a *different* key -> the server does NOT
      treat it as a replay. The correction is surfaced (here, as a 409 conflict
      against the existing order_id) instead of being silently dropped.

    Passing only ``order_id``/``email`` (legacy 2-arg form) still yields a stable
    key, but WITHOUT change-detection — always pass ``extraction`` in production.
    """
    if extraction is not None:
        content = canonical_order_fingerprint(extraction)
        material = f"{order_id}|{email}|{content}"
    else:
        material = f"{order_id}|{email}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
    return f"idem-{digest}"


# --------------------------------------------------------------------------- #
# Integration pipeline
# --------------------------------------------------------------------------- #


def sync_to_crm(
    extraction: dict[str, Any],
    crm: CRMClient,
) -> dict[str, Any]:
    """Push validated extraction to CRM; returns per-step API results."""
    customer = extraction.get("customer") or {}
    order_id = str(extraction.get("order_id") or "")
    logger.info(
        "sync_start",
        extra={
            "event": "sync_start",
            "order_id": order_id,
            "email": customer.get("email"),
        },
    )

    contact_resp = crm.upsert_contact(customer)
    contact_body = contact_resp.json() if contact_resp.body else {}

    order_payload = {
        "order_id": extraction.get("order_id"),
        "customer": customer,
        "line_items": extraction.get("line_items"),
        "total_amount": extraction.get("total_amount"),
        "currency": extraction.get("currency"),
        "shipping_address": extraction.get("shipping_address"),
        "notes": extraction.get("notes"),
        "record_action": extraction.get("record_action"),
    }
    idem_key = compute_idempotency_key(
        order_id,
        str(customer.get("email") or ""),
        extraction,
    )
    order_resp = crm.create_order(order_payload, idempotency_key=idem_key)
    order_body = order_resp.json() if order_resp.body else {}

    success = order_resp.status_code in (200, 201)
    logger.info(
        "sync_done",
        extra={
            "event": "sync_done",
            "order_id": order_id,
            "idempotency_key": idem_key,
            "status_code": order_resp.status_code,
            "success": success,
        },
    )

    return {
        "idempotency_key": idem_key,
        "contact": {
            "status_code": contact_resp.status_code,
            "body": contact_body,
        },
        "order": {
            "status_code": order_resp.status_code,
            "body": order_body,
        },
        "success": success,
    }


def process_incoming_order(
    text: str,
    *,
    llm_client: LLMClient | None = None,
    crm_client: CRMClient | None = None,
    sync: bool = True,
) -> dict[str, Any]:
    """End-to-end: extract, validate, optionally sync to CRM.

    Never raises on bad input — returns structured status either way.
    """
    extraction = extract_order(text, client=llm_client)
    validation = validate_extraction(extraction)

    result: dict[str, Any] = {
        "extraction": extraction,
        "validation": validation,
        "crm_sync": None,
        "status": "pending",
    }

    if not validation["valid"]:
        result["status"] = "validation_failed"
        return result

    if not sync:
        result["status"] = "validated"
        return result

    crm = crm_client if crm_client is not None else default_crm_client()
    try:
        sync_result = sync_to_crm(extraction, crm)
    except IntegrationError as exc:
        logger.error("crm_error", extra={"event": "crm_error", "error": str(exc)})
        result["status"] = "crm_error"
        result["crm_sync"] = {"success": False, "error": str(exc)}
        return result
    except Exception as exc:  # defensive: never crash the pipeline
        logger.exception("crm_unexpected_error", extra={"event": "crm_unexpected_error"})
        result["status"] = "crm_error"
        result["crm_sync"] = {"success": False, "error": str(exc)}
        return result

    result["crm_sync"] = sync_result
    if sync_result.get("success"):
        replay = (sync_result.get("order") or {}).get("body") or {}
        if replay.get("idempotent_replay"):
            result["status"] = "idempotent_replay"
        else:
            result["status"] = "synced"
    else:
        # A 409 here means the same order_id arrived with different content
        # (a correction): not a replay, and not a fresh create.
        order_status = (sync_result.get("order") or {}).get("status_code")
        result["status"] = "order_conflict" if order_status == 409 else "crm_rejected"
    return result


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _configure_logging() -> None:
    level_name = os.environ.get("LOG_LEVEL", "WARNING").upper()
    level = getattr(logging, level_name, logging.WARNING)
    if not logger.handlers:
        handler = logging.StreamHandler(stream=sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logger.addHandler(handler)
    logger.setLevel(level)


def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(
            "usage: python integration.py <incoming_order.txt>\n"
            f"       set {ANTHROPIC_API_KEY_ENV} to use Claude ({DEFAULT_MODEL}); "
            "otherwise StubClient is used.\n"
            f"       set {CRM_BASE_URL_ENV} + {CRM_TOKEN_ENV} for a live CRM API; "
            "otherwise MockCRMTransport is used.\n"
            "       set LOG_LEVEL=INFO|DEBUG for structured operational logs.",
            file=sys.stderr,
        )
        return 2 if args else 0

    path = Path(args[0])
    if not path.exists():
        print(f"error: file not found: {path}", file=sys.stderr)
        return 2

    text = path.read_text(encoding="utf-8")
    result = process_incoming_order(text)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["status"] in ("synced", "idempotent_replay", "validated") else 1


if __name__ == "__main__":
    raise SystemExit(main())
