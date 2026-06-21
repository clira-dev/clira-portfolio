"""Tests for Stripe subscription webhook sync.

Run with:  pytest -q

Stripe API calls and webhook signatures use deterministic stubs/mocks — no API key
or network required.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from subscription_sync import (
    DeliveryRecord,
    SignatureError,
    StubStripeClient,
    SubscriptionStatus,
    SubscriptionStore,
    WEBHOOK_SECRET_ENV,
    apply_subscription_event,
    compute_stripe_signature,
    format_stripe_signature_header,
    load_deliveries,
    process_signed_delivery,
    sync_deliveries,
    verify_stripe_signature,
)

TEST_SECRET = "whsec_test_subscription_sync_secret"
FIXED_NOW = 1710000300.0
SAMPLE_PATH = Path("sample_webhooks.jsonl")


@pytest.fixture(autouse=True)
def _test_secret(monkeypatch):
    monkeypatch.setenv(WEBHOOK_SECRET_ENV, TEST_SECRET)


# --------------------------------------------------------------------------- #
# Signature helper
# --------------------------------------------------------------------------- #


def test_verify_stripe_signature_accepts_valid_header():
    body = b'{"id":"evt_sig","type":"customer.subscription.created"}'
    ts = int(FIXED_NOW)
    header = format_stripe_signature_header(TEST_SECRET, ts, body)

    assert verify_stripe_signature(body, header, TEST_SECRET, now=FIXED_NOW) == ts


def test_verify_stripe_signature_rejects_bad_digest():
    body = b'{"id":"evt_bad"}'
    ts = int(FIXED_NOW)
    header = f"t={ts},v1={'0' * 64}"

    with pytest.raises(SignatureError, match="verification failed"):
        verify_stripe_signature(body, header, TEST_SECRET, now=FIXED_NOW)


def test_verify_stripe_signature_rejects_stale_timestamp():
    body = b'{"id":"evt_stale"}'
    stale_ts = int(FIXED_NOW) - 400
    header = format_stripe_signature_header(TEST_SECRET, stale_ts, body)

    with pytest.raises(SignatureError, match="tolerance"):
        verify_stripe_signature(body, header, TEST_SECRET, now=FIXED_NOW)


def test_compute_stripe_signature_is_deterministic():
    body = b"payload-bytes"
    assert compute_stripe_signature(TEST_SECRET, 123, body) == compute_stripe_signature(
        TEST_SECRET, 123, body
    )


# --------------------------------------------------------------------------- #
# Event application + idempotency
# --------------------------------------------------------------------------- #


def _subscription_event(
    event_id: str,
    event_type: str,
    *,
    sub_id: str = "sub_test",
    customer: str = "cus_test",
    status: str = "active",
    period_end: int = 1712592000,
) -> dict:
    return {
        "id": event_id,
        "type": event_type,
        "data": {
            "object": {
                "id": sub_id,
                "customer": customer,
                "status": status,
                "current_period_end": period_end,
            }
        },
    }


def test_created_event_sets_active_state():
    store = SubscriptionStore()
    changed = apply_subscription_event(
        _subscription_event("evt_1", "customer.subscription.created"),
        store,
        now=FIXED_NOW,
    )

    assert changed is True
    record = store.get("sub_test")
    assert record is not None
    assert record.status == SubscriptionStatus.ACTIVE
    assert record.last_event_id == "evt_1"


def test_duplicate_event_is_ignored():
    store = SubscriptionStore()
    event = _subscription_event("evt_dup", "customer.subscription.created")

    assert apply_subscription_event(event, store, now=FIXED_NOW) is True
    assert apply_subscription_event(event, store, now=FIXED_NOW) is False
    assert len(store.processed_events) == 1


def test_deleted_event_sets_canceled():
    store = SubscriptionStore()
    apply_subscription_event(
        _subscription_event("evt_create", "customer.subscription.created"),
        store,
        now=FIXED_NOW,
    )
    changed = apply_subscription_event(
        _subscription_event("evt_delete", "customer.subscription.deleted"),
        store,
        now=FIXED_NOW,
    )

    assert changed is True
    assert store.get("sub_test").status == SubscriptionStatus.CANCELED


def test_payment_failed_sets_past_due():
    store = SubscriptionStore()
    apply_subscription_event(
        _subscription_event("evt_create", "customer.subscription.created"),
        store,
        now=FIXED_NOW,
    )
    failed = {
        "id": "evt_failed",
        "type": "invoice.payment_failed",
        "data": {
            "object": {
                "id": "inv_1",
                "customer": "cus_test",
                "subscription": "sub_test",
            }
        },
    }
    changed = apply_subscription_event(failed, store, now=FIXED_NOW)

    assert changed is True
    assert store.get("sub_test").status == SubscriptionStatus.PAST_DUE


def test_stub_stripe_client_enriches_updated_event():
    store = SubscriptionStore()
    stub = StubStripeClient(
        {
            "sub_test": {
                "id": "sub_test",
                "customer": "cus_test",
                "status": "past_due",
                "current_period_end": 1719000000,
            }
        }
    )
    changed = apply_subscription_event(
        _subscription_event("evt_update", "customer.subscription.updated"),
        store,
        stripe_client=stub,
        now=FIXED_NOW,
    )

    assert changed is True
    record = store.get("sub_test")
    assert record.status == SubscriptionStatus.PAST_DUE
    assert record.current_period_end == 1719000000


# --------------------------------------------------------------------------- #
# Signed delivery processing (mocked signatures)
# --------------------------------------------------------------------------- #


def test_process_signed_delivery_applies_event():
    store = SubscriptionStore()
    event = _subscription_event("evt_signed", "customer.subscription.created")
    raw = json.dumps(event, separators=(",", ":")).encode("utf-8")
    ts = int(FIXED_NOW)
    header = format_stripe_signature_header(TEST_SECRET, ts, raw)

    result = process_signed_delivery(
        raw, header, store, TEST_SECRET, now=FIXED_NOW
    )

    assert result["applied"] is True
    assert store.get("sub_test") is not None


def test_process_signed_delivery_rejects_invalid_signature():
    store = SubscriptionStore()
    event = _subscription_event("evt_bad_sig", "customer.subscription.created")
    raw = json.dumps(event, separators=(",", ":")).encode("utf-8")
    ts = int(FIXED_NOW)

    with pytest.raises(SignatureError):
        process_signed_delivery(
            raw, f"t={ts},v1={'f' * 64}", store, TEST_SECRET, now=FIXED_NOW
        )


# --------------------------------------------------------------------------- #
# Sample file + end-to-end batch sync
# --------------------------------------------------------------------------- #


def test_load_sample_deliveries():
    deliveries = load_deliveries(SAMPLE_PATH)
    assert len(deliveries) == 6
    assert all(isinstance(d, DeliveryRecord) for d in deliveries)


def test_sync_sample_file_produces_expected_state():
    store = SubscriptionStore()
    deliveries = load_deliveries(SAMPLE_PATH)
    results = sync_deliveries(
        deliveries, store, TEST_SECRET, now=FIXED_NOW
    )

    assert len(results) == 6
    assert results[4]["duplicate"] is True
    assert results[4]["applied"] is False

    sub1 = store.get("sub_001")
    sub2 = store.get("sub_002")
    assert sub1 is not None
    assert sub2 is not None
    assert sub1.status == SubscriptionStatus.PAST_DUE
    assert sub1.current_period_end == 1715184000
    assert sub2.status == SubscriptionStatus.CANCELED

    assert store.processed_events == {
        "evt_sub001_created",
        "evt_sub001_payment_failed",
        "evt_sub001_updated",
        "evt_sub002_created",
        "evt_sub002_deleted",
    }


def test_store_round_trip(tmp_path):
    store = SubscriptionStore()
    apply_subscription_event(
        _subscription_event("evt_rt", "customer.subscription.created"),
        store,
        now=FIXED_NOW,
    )
    path = tmp_path / "state.json"
    store.save(path)
    loaded = SubscriptionStore.load(path)

    assert loaded.get("sub_test").status == SubscriptionStatus.ACTIVE
    assert loaded.processed_events == {"evt_rt"}


def test_committed_output_matches_sample_sync():
    """Guardrail: output/subscriptions_state.json matches an offline sample run."""
    store = SubscriptionStore()
    deliveries = load_deliveries(SAMPLE_PATH)
    sync_deliveries(deliveries, store, TEST_SECRET, now=FIXED_NOW)

    expected_path = Path("output/subscriptions_state.json")
    assert expected_path.exists(), "committed output file is missing"
    expected = SubscriptionStore.load(expected_path)

    assert store.to_dict() == expected.to_dict()
