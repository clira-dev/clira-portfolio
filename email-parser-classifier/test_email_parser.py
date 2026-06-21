"""Tests for the email parser and intent classifier.

Run with:  pytest -q

All tests use StubClient or small test doubles — no API key or network required.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from email_parser import (
    FixedIntentClient,
    StubClient,
    build_classification_prompt,
    classify_email,
    extract_links,
    normalize_classification,
    parse_email,
    parse_sender,
    process_email,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SAMPLE_EMAIL = Path(__file__).resolve().parent / "sample_email.eml"


def _read(path: Path) -> bytes:
    return path.read_bytes()


@pytest.fixture
def sample_raw() -> bytes:
    return _read(SAMPLE_EMAIL)


@pytest.fixture
def support_raw() -> bytes:
    return _read(FIXTURES / "support_ticket.eml")


@pytest.fixture
def spam_raw() -> bytes:
    return _read(FIXTURES / "spam_offer.eml")


@pytest.fixture
def invoice_raw() -> bytes:
    return _read(FIXTURES / "invoice_notice.eml")


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def test_parse_sample_sender_and_subject(sample_raw):
    parsed = parse_email(sample_raw)

    assert parsed["sender"]["email"] == "jordan.lee@northwind-analytics.com"
    assert parsed["sender"]["name"] == "Jordan Lee"
    assert "Partnership inquiry" in (parsed["subject"] or "")


def test_parse_sample_links(sample_raw):
    parsed = parse_email(sample_raw)
    links = parsed["links"]

    assert "https://northwind-analytics.com/platform" in links
    assert "https://calendly.com/jordan-lee-northwind/30min" in links
    assert len(links) == 2


def test_parse_sample_attachment_meta(sample_raw):
    parsed = parse_email(sample_raw)
    attachments = parsed["attachments"]

    assert len(attachments) == 1
    assert attachments[0]["filename"] == "northwind-rfp-summary.pdf"
    assert attachments[0]["content_type"] == "application/pdf"
    assert attachments[0]["size_bytes"] is not None
    assert attachments[0]["size_bytes"] > 0


def test_parse_invoice_attachment(invoice_raw):
    parsed = parse_email(invoice_raw)

    assert len(parsed["attachments"]) == 1
    assert parsed["attachments"][0]["filename"] == "INV-2025-0847.pdf"


def test_extract_links_deduplicates_and_strips_punctuation():
    text = (
        "See https://example.com/a and https://example.com/a. "
        "Also https://example.com/b)."
    )
    links = extract_links(text)

    assert links == ["https://example.com/a", "https://example.com/b"]


def test_parse_sender_handles_empty():
    sender = parse_sender(None)

    assert sender["email"] is None
    assert sender["name"] is None
    assert sender["raw"] is None


def test_malformed_email_does_not_crash():
    result = process_email(b"this is not a valid email at all", client=StubClient())

    assert "classification" in result
    assert result["classification"]["intent"] in {
        "lead",
        "support",
        "spam",
        "invoice",
    }


# --------------------------------------------------------------------------- #
# Classification (StubClient)
# --------------------------------------------------------------------------- #


def test_classify_sample_as_lead(sample_raw):
    result = process_email(sample_raw, client=StubClient())

    assert result["classification"]["intent"] == "lead"
    assert result["classification"]["confidence"] >= 0.9
    assert "partnership" in result["classification"]["reasoning"].lower()


def test_classify_support_fixture(support_raw):
    result = process_email(support_raw, client=StubClient())

    assert result["classification"]["intent"] == "support"
    assert "ticket" in result["classification"]["reasoning"].lower()


def test_classify_spam_fixture(spam_raw):
    result = process_email(spam_raw, client=StubClient())

    assert result["classification"]["intent"] == "spam"
    assert result["classification"]["confidence"] >= 0.9


def test_classify_invoice_fixture(invoice_raw):
    result = process_email(invoice_raw, client=StubClient())

    assert result["classification"]["intent"] == "invoice"
    assert "invoice" in result["classification"]["reasoning"].lower()


def test_build_classification_prompt_includes_metadata(sample_raw):
    parsed = parse_email(sample_raw)
    prompt = build_classification_prompt(parsed)

    assert "jordan.lee@northwind-analytics.com" in prompt.lower()
    assert "northwind-rfp-summary.pdf" in prompt
    assert "lead" in prompt


def test_stub_client_records_calls(sample_raw):
    client = StubClient()
    parsed = parse_email(sample_raw)
    classify_email(parsed, client=client)

    assert len(client.calls) == 1
    assert "partnership inquiry" in client.calls[0].lower()


# --------------------------------------------------------------------------- #
# Normalization
# --------------------------------------------------------------------------- #


def test_normalize_classification_coerces_invalid_intent():
    result = normalize_classification(
        {"intent": "newsletter", "confidence": "0.88", "reasoning": "test"}
    )

    assert result["intent"] == "support"
    assert result["confidence"] == pytest.approx(0.88)


def test_normalize_classification_clamps_confidence():
    result = normalize_classification(
        {"intent": "spam", "confidence": 1.5, "reasoning": "obvious spam"}
    )

    assert result["confidence"] == 1.0


def test_fixed_intent_client_end_to_end(sample_raw):
    client = FixedIntentClient(
        {
            "intent": "lead",
            "confidence": 0.99,
            "reasoning": "Forced for unit test.",
        }
    )
    result = process_email(sample_raw, client=client)

    assert result["classification"]["intent"] == "lead"
    assert result["classification"]["confidence"] == pytest.approx(0.99)


def test_empty_bytes_never_crashes():
    result = process_email(b"", client=StubClient())

    assert result["subject"] is None
    assert result["links"] == []
    assert "classification" in result
