#!/usr/bin/env python3
"""Email parser and intent classifier.

Parses raw .eml / RFC 822 email text, extracts sender, subject, links, and
attachment metadata, then classifies intent (lead / support / spam / invoice)
using an LLM with a deterministic offline stub for tests.

Usage
-----
    export ANTHROPIC_API_KEY="sk-ant-..."   # optional; falls back to StubClient
    python email_parser.py sample_email.eml

Dependencies: anthropic SDK + Python standard library.
"""

from __future__ import annotations

import json
import os
import re
import sys
from abc import ABC, abstractmethod
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"
DEFAULT_MODEL = "claude-opus-4-8"

VALID_INTENTS = frozenset({"lead", "support", "spam", "invoice"})

URL_RE = re.compile(
    r"https?://[^\s<>\"')\]]+",
    re.IGNORECASE,
)

# Markers in bundled fixtures — used by StubClient for deterministic classification.
MARKER_LEAD = "partnership inquiry"
MARKER_SUPPORT = "ticket #8842"
MARKER_SPAM = "claim your prize"
MARKER_INVOICE = "inv-2025-0847"

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


# --------------------------------------------------------------------------- #
# LLM client interface
# --------------------------------------------------------------------------- #


class LLMClient(ABC):
    """Pluggable LLM backend for intent classification."""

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
        except ImportError as exc:
            raise RuntimeError(
                "anthropic package is required for AnthropicClient; "
                "pip install anthropic"
            ) from exc

        key = api_key if api_key is not None else os.environ.get(ANTHROPIC_API_KEY_ENV)
        if not key:
            raise ValueError(
                f"{ANTHROPIC_API_KEY_ENV} is not set; cannot call Anthropic API."
            )

        self._client = anthropic.Anthropic(api_key=key)
        self._model = model

    def complete(self, prompt: str) -> str:
        message = self._client.messages.create(
            model=self._model,
            max_tokens=512,
            messages=[{"role": "user", "content": prompt}],
        )
        parts: list[str] = []
        for block in message.content:
            if block.type == "text":
                parts.append(block.text)
        return "".join(parts)


STUB_CLASSIFICATIONS: dict[str, dict[str, Any]] = {
    "lead": {
        "intent": "lead",
        "confidence": 0.93,
        "reasoning": (
            "Sender asks about pricing and integration for a new business "
            "partnership — typical inbound sales lead."
        ),
    },
    "support": {
        "intent": "support",
        "confidence": 0.91,
        "reasoning": (
            "Customer reports a login failure and references an existing "
            "support ticket — needs product assistance."
        ),
    },
    "spam": {
        "intent": "spam",
        "confidence": 0.97,
        "reasoning": (
            "Unsolicited promotional language, suspicious link, and urgency "
            "tactics match common spam patterns."
        ),
    },
    "invoice": {
        "intent": "invoice",
        "confidence": 0.95,
        "reasoning": (
            "Message includes an invoice number, amount due, and payment "
            "deadline from a known vendor domain."
        ),
    },
}


class StubClient(LLMClient):
    """Deterministic offline client for tests and demos without an API key."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def complete(self, prompt: str) -> str:
        self.calls.append(prompt)
        lower = prompt.lower()
        if MARKER_SPAM in lower:
            payload = STUB_CLASSIFICATIONS["spam"]
        elif MARKER_INVOICE in lower:
            payload = STUB_CLASSIFICATIONS["invoice"]
        elif MARKER_SUPPORT in lower:
            payload = STUB_CLASSIFICATIONS["support"]
        elif MARKER_LEAD in lower:
            payload = STUB_CLASSIFICATIONS["lead"]
        else:
            payload = {
                "intent": "support",
                "confidence": 0.55,
                "reasoning": "Ambiguous message; defaulting to support for human triage.",
            }
        return json.dumps(payload)


class FixedIntentClient(LLMClient):
    """Test helper that always returns a fixed classification payload."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def complete(self, prompt: str) -> str:
        return json.dumps(self._payload)


# --------------------------------------------------------------------------- #
# Email parsing
# --------------------------------------------------------------------------- #


def _to_bytes(raw: str | bytes) -> bytes:
    if isinstance(raw, bytes):
        return raw
    return raw.encode("utf-8", errors="replace")


def _extract_body_text(message: Any) -> str:
    """Return best-effort plain-text body from a parsed message."""
    if message.is_multipart():
        parts: list[str] = []
        for part in message.walk():
            if part.get_content_maintype() == "multipart":
                continue
            if part.get_content_disposition() == "attachment":
                continue
            if part.get_content_type() == "text/plain":
                try:
                    parts.append(part.get_content())
                except Exception:
                    continue
        if parts:
            return "\n".join(parts)
        for part in message.walk():
            if part.get_content_maintype() == "multipart":
                continue
            if part.get_content_disposition() == "attachment":
                continue
            if part.get_content_type() == "text/html":
                try:
                    parts.append(part.get_content())
                except Exception:
                    continue
        return "\n".join(parts)

    try:
        return message.get_content()
    except Exception:
        payload = message.get_payload(decode=True)
        if isinstance(payload, bytes):
            return payload.decode("utf-8", errors="replace")
        if isinstance(payload, str):
            return payload
        return ""


def parse_sender(from_header: str | None) -> dict[str, Any]:
    """Parse a From header into name, email, and raw string."""
    raw = (from_header or "").strip()
    name, addr = parseaddr(raw)
    return {
        "name": name.strip() if name and name.strip() else None,
        "email": addr.strip().lower() if addr and addr.strip() else None,
        "raw": raw or None,
    }


def extract_links(text: str) -> list[str]:
    """Extract unique HTTP(S) links from *text*, preserving first-seen order."""
    if not text:
        return []
    seen: set[str] = set()
    links: list[str] = []
    for match in URL_RE.finditer(text):
        url = match.group(0).rstrip(".,;)")
        if url not in seen:
            seen.add(url)
            links.append(url)
    return links


def extract_attachments_meta(message: Any) -> list[dict[str, Any]]:
    """Collect filename, content type, and size metadata for attachments."""
    attachments: list[dict[str, Any]] = []
    for part in message.walk():
        if part.get_content_maintype() == "multipart":
            continue
        filename = part.get_filename()
        disposition = part.get_content_disposition()
        if not filename and disposition != "attachment":
            continue
        if not filename:
            continue

        payload = part.get_payload(decode=True)
        size_bytes: int | None
        if isinstance(payload, bytes):
            size_bytes = len(payload)
        elif payload is None:
            size_bytes = None
        else:
            size_bytes = len(str(payload).encode("utf-8", errors="replace"))

        attachments.append(
            {
                "filename": filename,
                "content_type": part.get_content_type(),
                "size_bytes": size_bytes,
            }
        )
    return attachments


def parse_email(raw: str | bytes) -> dict[str, Any]:
    """Parse raw .eml / RFC 822 text into structured fields."""
    message = BytesParser(policy=policy.default).parsebytes(_to_bytes(raw))

    subject = message.get("Subject")
    if subject is not None:
        subject = str(subject).strip() or None

    body_text = _extract_body_text(message)
    body_preview = body_text.strip()[:500] if body_text else ""

    return {
        "sender": parse_sender(message.get("From")),
        "subject": subject,
        "links": extract_links(body_text),
        "attachments": extract_attachments_meta(message),
        "body_preview": body_preview,
        "date": str(message.get("Date")).strip() if message.get("Date") else None,
        "message_id": str(message.get("Message-ID")).strip()
        if message.get("Message-ID")
        else None,
    }


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #


def build_classification_prompt(parsed: dict[str, Any]) -> str:
    """Build a strict JSON-only classification prompt."""
    attachment_lines = [
        f"- {item['filename']} ({item['content_type']}, {item['size_bytes']} bytes)"
        for item in parsed.get("attachments") or []
    ]
    attachments_block = (
        "\n".join(attachment_lines) if attachment_lines else "(none)"
    )
    links_block = (
        "\n".join(f"- {url}" for url in parsed.get("links") or [])
        if parsed.get("links")
        else "(none)"
    )

    sender = parsed.get("sender") or {}
    sender_display = sender.get("raw") or sender.get("email") or "(unknown)"

    return f"""You are an email triage assistant. Classify the intent of this email.

Return ONLY a single JSON object (no markdown fences, no commentary) with exactly:
- intent: one of "lead", "support", "spam", "invoice"
- confidence: number between 0 and 1
- reasoning: one short sentence explaining the classification

Definitions:
- lead: sales inquiry, demo request, partnership, pricing question
- support: product help, bug report, account issue, existing customer question
- spam: unsolicited bulk mail, scams, phishing, irrelevant promotions
- invoice: billing, payment due, receipt, accounts payable

EMAIL METADATA
From: {sender_display}
Subject: {parsed.get('subject') or '(none)'}

Links:
{links_block}

Attachments:
{attachments_block}

Body preview:
---
{parsed.get('body_preview') or ''}
---
"""


def _strip_fences(raw: str) -> str:
    match = _FENCE_RE.search(raw)
    return match.group(1).strip() if match else raw.strip()


def _parse_classification_json(raw: str) -> dict[str, Any]:
    text = _strip_fences(raw)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def normalize_classification(raw: dict[str, Any]) -> dict[str, Any]:
    """Coerce model output to a safe classification dict."""
    intent = str(raw.get("intent", "")).strip().lower()
    if intent not in VALID_INTENTS:
        intent = "support"

    confidence_raw = raw.get("confidence")
    confidence: float
    if isinstance(confidence_raw, (int, float)):
        confidence = float(confidence_raw)
    elif isinstance(confidence_raw, str):
        try:
            confidence = float(confidence_raw.strip())
        except ValueError:
            confidence = 0.5
    else:
        confidence = 0.5
    confidence = max(0.0, min(1.0, confidence))

    reasoning = raw.get("reasoning")
    if reasoning is None or not str(reasoning).strip():
        reasoning = f"Classified as {intent}."
    else:
        reasoning = str(reasoning).strip()

    return {
        "intent": intent,
        "confidence": round(confidence, 3),
        "reasoning": reasoning,
    }


def classify_email(
    parsed: dict[str, Any],
    client: LLMClient | None = None,
) -> dict[str, Any]:
    """Classify parsed email intent using the LLM client."""
    llm = client if client is not None else default_client()
    prompt = build_classification_prompt(parsed)
    try:
        raw = llm.complete(prompt)
        normalized = normalize_classification(_parse_classification_json(raw))
    except Exception:
        normalized = normalize_classification({})
    return normalized


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def default_client() -> LLMClient:
    """Return AnthropicClient when a key is set, otherwise StubClient."""
    if os.environ.get(ANTHROPIC_API_KEY_ENV):
        return AnthropicClient()
    return StubClient()


def process_email(
    raw: str | bytes,
    client: LLMClient | None = None,
) -> dict[str, Any]:
    """Parse and classify a raw email. Never raises on malformed input."""
    try:
        parsed = parse_email(raw)
    except Exception:
        parsed = {
            "sender": parse_sender(None),
            "subject": None,
            "links": [],
            "attachments": [],
            "body_preview": "",
            "date": None,
            "message_id": None,
        }

    classification = classify_email(parsed, client=client)
    return {
        **parsed,
        "classification": classification,
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(
            "usage: python email_parser.py <email.eml>\n"
            f"       set {ANTHROPIC_API_KEY_ENV} to use Claude ({DEFAULT_MODEL}); "
            "otherwise StubClient is used.",
            file=sys.stderr,
        )
        return 2 if args else 0

    path = Path(args[0])
    if not path.exists():
        print(f"error: file not found: {path}", file=sys.stderr)
        return 2

    raw = path.read_bytes()
    result = process_email(raw)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
