"""Tests for the AI ERP/CRM order integration pipeline.

Run with:  pytest -q

All tests use StubClient and MockCRMTransport — no API key or network required.
"""

from __future__ import annotations

import pytest

from integration import (
    FailingOnceTransport,
    FixedExtractionClient,
    MockCRMStore,
    MockCRMTransport,
    STUB_SAMPLE_EXTRACTION,
    StubClient,
    build_extraction_prompt,
    compute_idempotency_key,
    extract_order,
    normalize_extraction,
    process_incoming_order,
    sync_to_crm,
    validate_extraction,
    CRMClient,
)


SAMPLE_PATH = "sample_incoming_order.txt"


@pytest.fixture
def sample_text() -> str:
    with open(SAMPLE_PATH, encoding="utf-8") as f:
        return f.read()


@pytest.fixture
def crm_setup() -> tuple[CRMClient, MockCRMTransport]:
    transport = MockCRMTransport()
    client = CRMClient(transport, base_url="https://crm.example.com")
    return client, transport


# --------------------------------------------------------------------------- #
# Extraction (StubClient)
# --------------------------------------------------------------------------- #


def test_extract_sample_order_fields(sample_text):
    data = extract_order(sample_text, client=StubClient())

    assert data["order_id"] == "ORD-2025-7841"
    assert data["customer"]["name"] == "Priya Sharma"
    assert data["customer"]["email"] == "priya@brightline-supply.example"
    assert data["customer"]["company"] == "Brightline Supply Co"
    assert data["currency"] == "USD"
    assert data["total_amount"] == 2050.0


def test_extract_sample_line_items(sample_text):
    data = extract_order(sample_text, client=StubClient())

    assert len(data["line_items"]) == 2
    assert data["line_items"][0]["sku"] == "CLK-200"
    assert data["line_items"][0]["quantity"] == 50
    assert data["line_items"][1]["sku"] == "DSK-PAD-A"
    assert data["line_items"][1]["quantity"] == 100


def test_extract_sample_shipping_address(sample_text):
    data = extract_order(sample_text, client=StubClient())

    addr = data["shipping_address"]
    assert addr is not None
    assert addr["city"] == "Portland"
    assert addr["state"] == "OR"
    assert addr["postal_code"] == "97209"


def test_build_extraction_prompt_includes_marker(sample_text):
    prompt = build_extraction_prompt(sample_text)
    assert "ORD-2025-7841" in prompt
    assert "line_items" in prompt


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
    data = normalize_extraction(bad)
    validation = validate_extraction(data)

    assert validation["valid"] is False


def test_idempotency_key_is_deterministic():
    k1 = compute_idempotency_key("ORD-1", "buyer@example.com")
    k2 = compute_idempotency_key("ORD-1", "buyer@example.com")
    k3 = compute_idempotency_key("ORD-2", "buyer@example.com")

    assert k1 == k2
    assert k1 != k3
    assert k1.startswith("idem-")


# --------------------------------------------------------------------------- #
# CRM mock transport
# --------------------------------------------------------------------------- #


def test_crm_creates_contact_and_order(crm_setup):
    client, transport = crm_setup
    extraction = normalize_extraction(STUB_SAMPLE_EXTRACTION.copy())

    result = sync_to_crm(extraction, client)

    assert result["success"] is True
    assert result["contact"]["status_code"] == 200
    assert result["order"]["status_code"] == 201
    assert result["order"]["body"]["crm_order_id"] == "CRM-ORD-2025-7841"
    assert "priya@brightline-supply.example" in transport.store.contacts


def test_crm_idempotent_replay_does_not_duplicate(crm_setup):
    client, transport = crm_setup
    extraction = normalize_extraction(STUB_SAMPLE_EXTRACTION.copy())

    first = sync_to_crm(extraction, client)
    second = sync_to_crm(extraction, client)

    assert first["order"]["status_code"] == 201
    assert second["order"]["status_code"] == 200
    assert second["order"]["body"].get("idempotent_replay") is True
    assert len(transport.store.orders) == 1


def test_crm_rejects_duplicate_without_idempotency_header():
    store = MockCRMStore()
    transport = MockCRMTransport(store)
    client = CRMClient(transport)

    extraction = normalize_extraction(STUB_SAMPLE_EXTRACTION.copy())
    sync_to_crm(extraction, client)

    # Simulate a second create with a different idempotency key (new hash).
    extraction2 = normalize_extraction(STUB_SAMPLE_EXTRACTION.copy())
    key2 = "idem-different-key-on-purpose"
    resp = client.create_order(
        {
            "order_id": extraction2["order_id"],
            "customer": extraction2["customer"],
            "line_items": extraction2["line_items"],
            "total_amount": extraction2["total_amount"],
            "currency": extraction2["currency"],
        },
        idempotency_key=key2,
    )

    assert resp.status_code == 409


def test_crm_retries_transient_failure():
    inner = MockCRMTransport()
    transport = FailingOnceTransport(inner)
    client = CRMClient(transport, max_retries=2)
    extraction = normalize_extraction(STUB_SAMPLE_EXTRACTION.copy())

    result = sync_to_crm(extraction, client)

    assert transport.fail_count == 1
    assert result["success"] is True
    assert result["order"]["status_code"] == 201


# --------------------------------------------------------------------------- #
# End-to-end pipeline
# --------------------------------------------------------------------------- #


def test_process_incoming_order_end_to_end(sample_text, crm_setup):
    crm, _transport = crm_setup
    result = process_incoming_order(
        sample_text,
        llm_client=StubClient(),
        crm_client=crm,
    )

    assert result["status"] == "synced"
    assert result["validation"]["valid"] is True
    assert result["crm_sync"]["success"] is True
    assert result["extraction"]["order_id"] == "ORD-2025-7841"


def test_process_incoming_order_idempotent_on_repeat(sample_text, crm_setup):
    crm, _transport = crm_setup
    first = process_incoming_order(
        sample_text, llm_client=StubClient(), crm_client=crm
    )
    second = process_incoming_order(
        sample_text, llm_client=StubClient(), crm_client=crm
    )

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
        "generic text without marker",
        llm_client=client,
        crm_client=crm,
    )

    assert result["status"] == "validation_failed"
    assert result["crm_sync"] is None
    assert len(transport.call_log) == 0


def test_stub_client_records_llm_calls(sample_text):
    client = StubClient()
    extract_order(sample_text, client=client)
    assert len(client.calls) == 1
