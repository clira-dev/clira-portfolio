"""
Tests for the Stripe-style webhook receiver.

These prove the four behaviours that matter for a webhook endpoint:

  1. A correctly signed request is accepted (200) and the handler runs.
  2. A request with a bad signature is rejected (400).
  3. A replayed event id is processed exactly once (idempotency).
  4. A request with a stale timestamp is rejected (400).

Signatures are generated in-test from the same secret the app uses, so the
tests exercise the real verification path end to end — no mocking of crypto.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import time

import pytest
from fastapi.testclient import TestClient

TEST_SECRET = "whsec_test_secret_value_for_unit_tests"


@pytest.fixture()
def webhook_module(monkeypatch):
    """Import the app fresh with the test secret + an isolated dedupe ledger.

    Reloading the module per test gives each test a clean in-memory SQLite
    ledger, so idempotency state from one test can't leak into another.
    """
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", TEST_SECRET)
    monkeypatch.setenv("WEBHOOK_DEDUPE_DB", ":memory:")

    import webhook

    importlib.reload(webhook)
    return webhook


@pytest.fixture()
def client(webhook_module):
    return TestClient(webhook_module.app)


def _sign(payload: bytes, secret: str, timestamp: int | None = None) -> str:
    """Build a valid ``t=...,v1=...`` Stripe-Signature header for a body."""
    if timestamp is None:
        timestamp = int(time.time())
    signed_payload = f"{timestamp}.".encode("utf-8") + payload
    signature = hmac.new(
        secret.encode("utf-8"), signed_payload, hashlib.sha256
    ).hexdigest()
    return f"t={timestamp},v1={signature}"


def _event(event_id: str = "evt_test_001", event_type: str = "checkout.session.completed") -> bytes:
    """Return a realistic event body as raw bytes (what would arrive on the wire)."""
    return json.dumps(
        {
            "id": event_id,
            "type": event_type,
            "data": {
                "object": {
                    "id": "cs_test_abc",
                    "amount_total": 4200,
                    "currency": "usd",
                }
            },
        }
    ).encode("utf-8")


def _post(client, body: bytes, signature: str | None):
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["Stripe-Signature"] = signature
    return client.post("/webhooks/stripe", content=body, headers=headers)


# --------------------------------------------------------------------------- #
# 1. Valid signature -> 200 and handler ran
# --------------------------------------------------------------------------- #


def test_valid_signature_accepts_and_handles(client, webhook_module, monkeypatch):
    calls = []
    monkeypatch.setitem(
        webhook_module.EVENT_HANDLERS,
        "checkout.session.completed",
        lambda event: calls.append(event["id"]),
    )

    body = _event(event_id="evt_valid_1")
    resp = _post(client, body, _sign(body, TEST_SECRET))

    assert resp.status_code == 200
    data = resp.json()
    assert data["received"] is True
    assert data["handled"] is True
    assert data["event_id"] == "evt_valid_1"
    assert calls == ["evt_valid_1"], "handler should have run exactly once"


# --------------------------------------------------------------------------- #
# 2. Bad signature -> 400
# --------------------------------------------------------------------------- #


def test_bad_signature_rejected(client):
    body = _event(event_id="evt_bad_sig")
    ts = int(time.time())
    bogus = f"t={ts},v1={'0' * 64}"  # right shape, wrong digest

    resp = _post(client, body, bogus)
    assert resp.status_code == 400


def test_missing_signature_rejected(client):
    body = _event(event_id="evt_no_sig")
    resp = _post(client, body, None)
    assert resp.status_code == 400


def test_tampered_body_rejected(client):
    """Signature is computed over the original body; mutating the body must fail."""
    body = _event(event_id="evt_tamper")
    signature = _sign(body, TEST_SECRET)
    tampered = body.replace(b"4200", b"9999")

    resp = _post(client, tampered, signature)
    assert resp.status_code == 400


# --------------------------------------------------------------------------- #
# 3. Replayed event id -> processed once (idempotent)
# --------------------------------------------------------------------------- #


def test_replayed_event_processed_once(client, webhook_module, monkeypatch):
    calls = []
    monkeypatch.setitem(
        webhook_module.EVENT_HANDLERS,
        "checkout.session.completed",
        lambda event: calls.append(event["id"]),
    )

    body = _event(event_id="evt_replay_1")
    signature = _sign(body, TEST_SECRET)

    first = _post(client, body, signature)
    second = _post(client, body, _sign(body, TEST_SECRET))  # re-signed retry

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["handled"] is True
    assert second.json().get("duplicate") is True
    assert calls == ["evt_replay_1"], "handler must run only once across retries"


# --------------------------------------------------------------------------- #
# 4. Stale timestamp -> 400
# --------------------------------------------------------------------------- #


def test_stale_timestamp_rejected(client, webhook_module):
    body = _event(event_id="evt_stale")
    stale_ts = int(time.time()) - (webhook_module.DEFAULT_TOLERANCE_SECONDS + 60)
    signature = _sign(body, TEST_SECRET, timestamp=stale_ts)

    resp = _post(client, body, signature)
    assert resp.status_code == 400


def test_future_timestamp_rejected(client, webhook_module):
    body = _event(event_id="evt_future")
    future_ts = int(time.time()) + (webhook_module.DEFAULT_TOLERANCE_SECONDS + 60)
    signature = _sign(body, TEST_SECRET, timestamp=future_ts)

    resp = _post(client, body, signature)
    assert resp.status_code == 400


# --------------------------------------------------------------------------- #
# Extras: unit-level verification + unknown event handling
# --------------------------------------------------------------------------- #


def test_unknown_event_acknowledged_but_not_handled(client):
    body = _event(event_id="evt_unknown", event_type="customer.created")
    resp = _post(client, body, _sign(body, TEST_SECRET))

    assert resp.status_code == 200
    assert resp.json()["handled"] is False


def test_verify_signature_unit(webhook_module):
    body = b'{"hello":"world"}'
    ts = int(time.time())
    header = _sign(body, TEST_SECRET, timestamp=ts)

    verified_ts = webhook_module.verify_signature(body, header, TEST_SECRET)
    assert verified_ts == ts


def test_healthz(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
