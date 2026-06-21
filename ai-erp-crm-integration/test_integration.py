"""Tests for the AI ERP/CRM order integration pipeline.

Run with:  python -m pytest -q

All tests use StubClient and MockCRMTransport — no API key or network required.
These tests exercise the *real logic* (content-addressed idempotency, transport
+ status retries, backoff math, conflict on changed re-send), not stub echoes.
"""

from __future__ import annotations

import random

import pytest
from integration import (
    STUB_SAMPLE_EXTRACTION,
    CRMClient,
    FixedExtractionClient,
    HTTPTransport,
    MockCRMTransport,
    RetryBudgetExceeded,
    RetryPolicy,
    ScriptedTransport,
    StubClient,
    TransportError,
    build_extraction_prompt,
    canonical_order_fingerprint,
    compute_idempotency_key,
    extract_order,
    normalize_extraction,
    process_incoming_order,
    sync_to_crm,
    validate_extraction,
)

SAMPLE_PATH = "sample_incoming_order.txt"


@pytest.fixture
def sample_text() -> str:
    with open(SAMPLE_PATH, encoding="utf-8") as f:
        return f.read()


def _no_sleep(_seconds: float) -> None:
    """sleep stub so retry tests don't actually wait."""


def _fast_client(transport: HTTPTransport, **kw) -> CRMClient:
    """A CRMClient whose backoff never actually sleeps, with deterministic rng."""
    policy = kw.pop("retry_policy", RetryPolicy(max_attempts=4, base_backoff=0.5))
    return CRMClient(
        transport,
        retry_policy=policy,
        sleep=_no_sleep,
        rng=random.Random(1234),
        **kw,
    )


@pytest.fixture
def crm_setup() -> tuple[CRMClient, MockCRMTransport]:
    transport = MockCRMTransport()
    client = _fast_client(transport, base_url="https://crm.example.com")
    return client, transport


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #


def test_extract_sample_order_fields(sample_text):
    data = extract_order(sample_text, client=StubClient())
    assert data["order_id"] == "ORD-2025-7841"
    assert data["customer"]["email"] == "priya@brightline-supply.example"
    assert data["total_amount"] == 2050.0


def test_extract_normalizes_messy_payload():
    """Real normalization: stringy/decimal/negative inputs are coerced + clamped."""
    client = FixedExtractionClient(
        {
            "order_id": "  ORD-9  ",
            "customer": {"name": " Sam ", "email": "SAM@EXAMPLE.COM", "company": ""},
            "line_items": [
                {
                    "sku": "a",
                    "description": "x",
                    "quantity": "3",
                    "unit_price": "1,250.50",
                },
                {"sku": "b", "description": "y", "quantity": -5, "unit_price": -9.0},
            ],
            "currency": "xyz",
            "total_amount": "1,251.50",
            "record_action": "REPLACE",  # invalid -> create
        }
    )
    data = extract_order("generic", client=client)

    assert data["order_id"] == "ORD-9"
    assert data["customer"]["email"] == "sam@example.com"  # lowercased
    assert data["customer"]["company"] is None  # empty -> None
    assert data["line_items"][0]["quantity"] == 3  # str -> int
    assert data["line_items"][0]["unit_price"] == 1250.5  # "1,250.50" -> float
    assert data["line_items"][1]["quantity"] == 0  # negative clamped
    assert data["line_items"][1]["unit_price"] == 0.0  # negative clamped
    assert data["currency"] == "USD"  # unknown -> default
    assert data["record_action"] == "create"  # invalid -> default


def test_build_extraction_prompt_includes_schema_and_text(sample_text):
    prompt = build_extraction_prompt(sample_text)
    assert "ORD-2025-7841" in prompt
    assert "line_items" in prompt
    assert "record_action" in prompt


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


def test_validation_passes_for_stub_output():
    data = normalize_extraction(STUB_SAMPLE_EXTRACTION.copy())
    validation = validate_extraction(data)
    assert validation["valid"] is True
    assert validation["issues"] == []


def test_validation_flags_missing_order_id():
    bad = normalize_extraction({"customer": {"email": "a@b.example"}})
    validation = validate_extraction(bad)
    assert validation["valid"] is False
    assert any("order_id" in issue for issue in validation["issues"])


def test_validation_flags_invalid_email():
    bad = STUB_SAMPLE_EXTRACTION.copy()
    bad["customer"] = {**bad["customer"], "email": "not-an-email"}
    validation = validate_extraction(normalize_extraction(bad))
    assert validation["valid"] is False


def test_validation_warns_on_total_mismatch():
    bad = {**STUB_SAMPLE_EXTRACTION, "total_amount": 9999.0}
    validation = validate_extraction(normalize_extraction(bad))
    assert validation["valid"] is True  # mismatch is a warning, not a hard fail
    assert any("differs from line items" in w for w in validation["warnings"])


# --------------------------------------------------------------------------- #
# Idempotency — the core data-integrity logic
# --------------------------------------------------------------------------- #


def test_idempotency_key_stable_for_identical_payload():
    e = normalize_extraction(STUB_SAMPLE_EXTRACTION.copy())
    k1 = compute_idempotency_key(e["order_id"], e["customer"]["email"], e)
    k2 = compute_idempotency_key(e["order_id"], e["customer"]["email"], e)
    assert k1 == k2
    assert k1.startswith("idem-")


def test_idempotency_key_changes_when_payload_changes():
    """The bug fix: a corrected re-send must NOT collide with the original key."""
    e1 = normalize_extraction(STUB_SAMPLE_EXTRACTION.copy())
    changed = STUB_SAMPLE_EXTRACTION.copy()
    changed_items = [dict(it) for it in changed["line_items"]]
    changed_items[0]["quantity"] = 75  # was 50 — a real correction
    changed = {**changed, "line_items": changed_items}
    e2 = normalize_extraction(changed)

    k1 = compute_idempotency_key(e1["order_id"], e1["customer"]["email"], e1)
    k2 = compute_idempotency_key(e2["order_id"], e2["customer"]["email"], e2)
    assert k1 != k2, "changed quantity must produce a different idempotency key"


def test_idempotency_fingerprint_ignores_key_order():
    a = {"order_id": "X", "customer": {"name": "A", "email": "a@b.c"}}
    b = {"customer": {"email": "a@b.c", "name": "A"}, "order_id": "X"}
    assert canonical_order_fingerprint(a) == canonical_order_fingerprint(b)


def test_changed_resend_is_conflict_not_replay(crm_setup):
    """End-to-end: a corrected order_id re-send hits 409, not idempotent_replay."""
    client, transport = crm_setup
    original = normalize_extraction(STUB_SAMPLE_EXTRACTION.copy())
    first = sync_to_crm(original, client)
    assert first["order"]["status_code"] == 201

    corrected = STUB_SAMPLE_EXTRACTION.copy()
    items = [dict(it) for it in corrected["line_items"]]
    items[0]["quantity"] = 75
    corrected = normalize_extraction({**corrected, "line_items": items})
    second = sync_to_crm(corrected, client)

    assert second["idempotency_key"] != first["idempotency_key"]
    assert second["order"]["status_code"] == 409  # detected, not silently replayed
    assert len(transport.store.orders) == 1


def test_identical_resend_is_idempotent_replay(crm_setup):
    client, transport = crm_setup
    e = normalize_extraction(STUB_SAMPLE_EXTRACTION.copy())
    first = sync_to_crm(e, client)
    second = sync_to_crm(normalize_extraction(STUB_SAMPLE_EXTRACTION.copy()), client)

    assert first["order"]["status_code"] == 201
    assert second["order"]["status_code"] == 200
    assert second["order"]["body"].get("idempotent_replay") is True
    assert first["idempotency_key"] == second["idempotency_key"]
    assert len(transport.store.orders) == 1


# --------------------------------------------------------------------------- #
# Retry logic — HTTP statuses
# --------------------------------------------------------------------------- #


def test_retries_transient_5xx_then_succeeds():
    inner = MockCRMTransport()
    transport = ScriptedTransport([503, 502], inner=inner)
    client = _fast_client(transport)
    result = sync_to_crm(normalize_extraction(STUB_SAMPLE_EXTRACTION.copy()), client)

    # contact PUT: 503,502 then 200 (3 sends); order POST: 201 (1 send) = 4 total.
    assert transport.attempts == 4
    assert result["success"] is True
    assert result["order"]["status_code"] == 201


def test_retries_429_rate_limit():
    inner = MockCRMTransport()
    transport = ScriptedTransport([429], inner=inner)
    client = _fast_client(transport)
    result = sync_to_crm(normalize_extraction(STUB_SAMPLE_EXTRACTION.copy()), client)
    assert result["success"] is True


def test_gives_up_after_max_attempts_returns_last_status():
    # Always 503 -> never delegates to a working inner.
    transport = ScriptedTransport([503, 503, 503, 503, 503])
    client = _fast_client(transport, retry_policy=RetryPolicy(max_attempts=3))
    resp = client.upsert_contact({"email": "a@b.example"})
    assert transport.attempts == 3  # exactly max_attempts, then surfaces last
    assert resp.status_code == 503


def test_non_retryable_status_is_not_retried():
    transport = ScriptedTransport([400, 201])  # 400 must NOT be retried
    client = _fast_client(transport)
    resp = client.upsert_contact({"email": "a@b.example"})
    assert transport.attempts == 1
    assert resp.status_code == 400


# --------------------------------------------------------------------------- #
# Retry logic — TRANSPORT errors (the bypass bug)
# --------------------------------------------------------------------------- #


def test_retries_transport_error_then_succeeds():
    """Connection reset / timeout must be retried, not bypass the loop."""
    inner = MockCRMTransport()
    transport = ScriptedTransport([TransportError("connection reset by peer")], inner=inner)
    client = _fast_client(transport)
    result = sync_to_crm(normalize_extraction(STUB_SAMPLE_EXTRACTION.copy()), client)

    assert transport.attempts >= 2  # at least one retry happened
    assert result["success"] is True
    assert result["order"]["status_code"] == 201


def test_transport_error_exhausts_budget_raises_typed_error():
    transport = ScriptedTransport(
        [
            TransportError("timeout"),
            TransportError("timeout"),
            TransportError("timeout"),
        ]
    )
    client = _fast_client(transport, retry_policy=RetryPolicy(max_attempts=3))
    with pytest.raises(RetryBudgetExceeded) as excinfo:
        client.upsert_contact({"email": "a@b.example"})
    assert excinfo.value.attempts == 3
    assert transport.attempts == 3


def test_pipeline_surfaces_transport_failure_as_crm_error(sample_text):
    transport = ScriptedTransport([TransportError("dns failure")] * 5)
    client = _fast_client(transport, retry_policy=RetryPolicy(max_attempts=2))
    result = process_incoming_order(sample_text, llm_client=StubClient(), crm_client=client)
    assert result["status"] == "crm_error"
    assert result["crm_sync"]["success"] is False
    assert "failed" in result["crm_sync"]["error"]


def test_mixed_transport_then_status_then_success():
    inner = MockCRMTransport()
    transport = ScriptedTransport([TransportError("reset"), 503], inner=inner)
    client = _fast_client(transport, retry_policy=RetryPolicy(max_attempts=5))
    resp = client.upsert_contact({"email": "a@b.example"})
    assert transport.attempts == 3  # transport-err, 503, then 200
    assert resp.status_code == 200


# --------------------------------------------------------------------------- #
# Backoff math
# --------------------------------------------------------------------------- #


def test_backoff_base_delay_is_exponential_and_capped():
    p = RetryPolicy(base_backoff=0.5, factor=2.0, max_backoff=4.0)
    assert p.base_delay(1) == 0.5  # 0.5 * 2**0
    assert p.base_delay(2) == 1.0  # 0.5 * 2**1
    assert p.base_delay(3) == 2.0  # 0.5 * 2**2
    assert p.base_delay(4) == 4.0  # 0.5 * 2**3 = 4.0 (cap)
    assert p.base_delay(5) == 4.0  # capped


def test_backoff_jitter_within_bounds():
    p = RetryPolicy(base_backoff=1.0, factor=2.0, max_backoff=100.0)
    rng = random.Random(42)
    for attempt in range(1, 6):
        ceiling = p.base_delay(attempt)
        for _ in range(50):
            d = p.backoff_seconds(attempt, rng)
            assert 0.0 <= d <= ceiling


def test_backoff_no_jitter_returns_exact_delay():
    p = RetryPolicy(base_backoff=0.25, factor=3.0, max_backoff=10.0, jitter=False)
    assert p.backoff_seconds(1) == 0.25
    assert p.backoff_seconds(2) == 0.75


def test_deadline_stops_retries_before_max_attempts():
    """A tight deadline must stop retrying even if attempts remain."""
    # base_delay(1)=5.0 but deadline=1.0 -> _should_retry is False after attempt 1.
    transport = ScriptedTransport([503, 503, 503])
    policy = RetryPolicy(max_attempts=5, base_backoff=5.0, deadline_seconds=1.0)
    client = _fast_client(transport, retry_policy=policy)
    resp = client.upsert_contact({"email": "a@b.example"})
    assert transport.attempts == 1  # deadline blocked the first retry
    assert resp.status_code == 503


# --------------------------------------------------------------------------- #
# End-to-end pipeline
# --------------------------------------------------------------------------- #


def test_process_incoming_order_end_to_end(sample_text, crm_setup):
    crm, _transport = crm_setup
    result = process_incoming_order(sample_text, llm_client=StubClient(), crm_client=crm)
    assert result["status"] == "synced"
    assert result["validation"]["valid"] is True
    assert result["crm_sync"]["success"] is True
    assert result["extraction"]["order_id"] == "ORD-2025-7841"


def test_process_incoming_order_idempotent_on_repeat(sample_text, crm_setup):
    crm, _transport = crm_setup
    first = process_incoming_order(sample_text, llm_client=StubClient(), crm_client=crm)
    second = process_incoming_order(sample_text, llm_client=StubClient(), crm_client=crm)
    assert first["status"] == "synced"
    assert second["status"] == "idempotent_replay"


def test_process_empty_input_never_crashes(crm_setup):
    crm, _transport = crm_setup
    result = process_incoming_order("", llm_client=StubClient(), crm_client=crm)
    assert result["status"] == "validation_failed"
    assert result["validation"]["valid"] is False


def test_process_validation_failed_skips_crm(crm_setup):
    crm, transport = crm_setup
    client = FixedExtractionClient(
        {
            "order_id": None,
            "customer": {"name": "X", "email": "bad", "company": None},
            "line_items": [],
            "currency": "USD",
            "total_amount": 0,
            "shipping_address": None,
            "notes": None,
            "record_action": "create",
        }
    )
    result = process_incoming_order(
        "generic text without marker", llm_client=client, crm_client=crm
    )
    assert result["status"] == "validation_failed"
    assert result["crm_sync"] is None
    assert len(transport.call_log) == 0


def test_corrected_resend_status_is_order_conflict(sample_text, crm_setup):
    """Pipeline maps a 409 (changed re-send) to the explicit order_conflict status."""
    crm, _transport = crm_setup
    process_incoming_order(sample_text, llm_client=StubClient(), crm_client=crm)

    corrected = STUB_SAMPLE_EXTRACTION.copy()
    items = [dict(it) for it in corrected["line_items"]]
    items[0]["quantity"] = 60
    client = FixedExtractionClient({**corrected, "line_items": items})
    result = process_incoming_order("anything", llm_client=client, crm_client=crm)
    assert result["status"] == "order_conflict"
