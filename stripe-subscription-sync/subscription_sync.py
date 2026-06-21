#!/usr/bin/env python3
"""Stripe subscription webhook sync.

Processes Stripe subscription webhook deliveries into idempotent local state
(active / canceled / past_due) with signature verification and event deduplication.

Usage
-----
    export STRIPE_WEBHOOK_SECRET="whsec_..."
    python subscription_sync.py --input sample_webhooks.jsonl --output-dir output

Dependencies: Python standard library only (no Stripe SDK required for webhooks).
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("subscription_sync")
logging.basicConfig(level=logging.INFO)

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

WEBHOOK_SECRET_ENV = "STRIPE_WEBHOOK_SECRET"
STRIPE_API_KEY_ENV = "STRIPE_API_KEY"
DEFAULT_TOLERANCE_SECONDS = 300

SUBSCRIPTION_EVENT_TYPES = frozenset(
    {
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
        "invoice.payment_failed",
    }
)


class SubscriptionStatus(str, Enum):
    """Normalized subscription lifecycle states tracked locally."""

    ACTIVE = "active"
    CANCELED = "canceled"
    PAST_DUE = "past_due"


# --------------------------------------------------------------------------- #
# Signature verification
# --------------------------------------------------------------------------- #


class SignatureError(ValueError):
    """Raised when a webhook signature fails verification."""


def _parse_signature_header(header: str) -> tuple[int, list[str]]:
    timestamp: int | None = None
    v1_signatures: list[str] = []

    for part in header.split(","):
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        key = key.strip()
        value = value.strip()
        if key == "t":
            timestamp = int(value)
        elif key == "v1":
            v1_signatures.append(value)

    if timestamp is None or not v1_signatures:
        raise SignatureError("signature header missing 't' or 'v1'")
    return timestamp, v1_signatures


def compute_stripe_signature(secret: str, timestamp: int, payload: bytes) -> str:
    """Return the hex HMAC-SHA256 digest for a Stripe-style signed payload."""
    signed_payload = f"{timestamp}.".encode("utf-8") + payload
    return hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()


def format_stripe_signature_header(secret: str, timestamp: int, payload: bytes) -> str:
    """Build a ``t=...,v1=...`` header value for *payload*."""
    digest = compute_stripe_signature(secret, timestamp, payload)
    return f"t={timestamp},v1={digest}"


def verify_stripe_signature(
    payload: bytes,
    signature_header: str | None,
    secret: str,
    *,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
    now: float | None = None,
) -> int:
    """Verify a Stripe webhook signature over the raw request body.

    Returns the verified timestamp on success. Raises ``SignatureError`` on any
    failure (missing header, malformed header, stale timestamp, bad digest).
    """
    if not signature_header:
        raise SignatureError("missing Stripe-Signature header")

    try:
        timestamp, candidate_sigs = _parse_signature_header(signature_header)
    except ValueError as exc:
        raise SignatureError("malformed Stripe-Signature header") from exc

    current = time.time() if now is None else now
    if abs(current - timestamp) > tolerance_seconds:
        raise SignatureError("timestamp outside tolerance window")

    expected = compute_stripe_signature(secret, timestamp, payload)
    for candidate in candidate_sigs:
        if hmac.compare_digest(expected, candidate):
            return timestamp

    raise SignatureError("signature verification failed")


def get_webhook_secret() -> str:
    secret = os.environ.get(WEBHOOK_SECRET_ENV)
    if not secret:
        raise RuntimeError(
            f"{WEBHOOK_SECRET_ENV} is not set; cannot verify webhook signatures."
        )
    return secret


# --------------------------------------------------------------------------- #
# Stripe API client (optional enrichment)
# --------------------------------------------------------------------------- #


class StripeClient(ABC):
    """Optional Stripe API access for reconciling subscription details."""

    @abstractmethod
    def retrieve_subscription(self, subscription_id: str) -> dict[str, Any]:
        """Return a subscription object dict keyed like Stripe's API."""


class LiveStripeClient(StripeClient):
    """Production client using the official Stripe SDK and ``STRIPE_API_KEY``."""

    def __init__(self, *, api_key: str | None = None) -> None:
        try:
            import stripe
        except ImportError as exc:
            raise RuntimeError(
                "stripe package is required for LiveStripeClient; pip install stripe"
            ) from exc

        key = api_key if api_key is not None else os.environ.get(STRIPE_API_KEY_ENV)
        if not key:
            raise ValueError(
                f"{STRIPE_API_KEY_ENV} is not set; cannot call Stripe API."
            )
        stripe.api_key = key
        self._stripe = stripe

    def retrieve_subscription(self, subscription_id: str) -> dict[str, Any]:
        sub = self._stripe.Subscription.retrieve(subscription_id)
        return dict(sub)


class StubStripeClient(StripeClient):
    """Deterministic in-memory Stripe API stub for offline tests and demos."""

    def __init__(self, subscriptions: dict[str, dict[str, Any]] | None = None) -> None:
        self._subscriptions: dict[str, dict[str, Any]] = dict(subscriptions or {})

    def seed(self, subscription_id: str, payload: dict[str, Any]) -> None:
        self._subscriptions[subscription_id] = dict(payload)

    def retrieve_subscription(self, subscription_id: str) -> dict[str, Any]:
        if subscription_id not in self._subscriptions:
            raise KeyError(f"unknown subscription: {subscription_id}")
        return dict(self._subscriptions[subscription_id])


# --------------------------------------------------------------------------- #
# Local state
# --------------------------------------------------------------------------- #


def normalize_stripe_status(raw: str | None) -> SubscriptionStatus:
    """Map Stripe subscription statuses onto the three tracked states."""
    if not raw:
        return SubscriptionStatus.ACTIVE
    value = raw.lower()
    if value in {"canceled", "cancelled"}:
        return SubscriptionStatus.CANCELED
    if value in {"past_due", "unpaid"}:
        return SubscriptionStatus.PAST_DUE
    return SubscriptionStatus.ACTIVE


@dataclass
class SubscriptionRecord:
    subscription_id: str
    customer_id: str | None
    status: SubscriptionStatus
    current_period_end: int | None = None
    last_event_id: str | None = None
    updated_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SubscriptionRecord:
        status = data.get("status", SubscriptionStatus.ACTIVE.value)
        if isinstance(status, SubscriptionStatus):
            normalized = status
        else:
            normalized = SubscriptionStatus(status)
        return cls(
            subscription_id=data["subscription_id"],
            customer_id=data.get("customer_id"),
            status=normalized,
            current_period_end=data.get("current_period_end"),
            last_event_id=data.get("last_event_id"),
            updated_at=data.get("updated_at"),
        )


@dataclass
class SubscriptionStore:
    """JSON-backed subscription ledger with processed-event idempotency."""

    subscriptions: dict[str, SubscriptionRecord] = field(default_factory=dict)
    processed_events: set[str] = field(default_factory=set)

    def has_processed(self, event_id: str) -> bool:
        return event_id in self.processed_events

    def mark_processed(self, event_id: str) -> bool:
        """Record *event_id*. Returns False if it was already processed."""
        if event_id in self.processed_events:
            return False
        self.processed_events.add(event_id)
        return True

    def upsert(self, record: SubscriptionRecord) -> None:
        self.subscriptions[record.subscription_id] = record

    def get(self, subscription_id: str) -> SubscriptionRecord | None:
        return self.subscriptions.get(subscription_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "subscriptions": {
                sid: rec.to_dict() for sid, rec in sorted(self.subscriptions.items())
            },
            "processed_events": sorted(self.processed_events),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SubscriptionStore:
        subs = {
            sid: SubscriptionRecord.from_dict(payload)
            for sid, payload in data.get("subscriptions", {}).items()
        }
        processed = set(data.get("processed_events", []))
        return cls(subscriptions=subs, processed_events=processed)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n")

    @classmethod
    def load(cls, path: Path) -> SubscriptionStore:
        if not path.exists():
            return cls()
        return cls.from_dict(json.loads(path.read_text()))


# --------------------------------------------------------------------------- #
# Event application
# --------------------------------------------------------------------------- #


def _subscription_from_object(
    obj: dict[str, Any],
    *,
    event_id: str,
    status_override: SubscriptionStatus | None = None,
    updated_at: float | None = None,
) -> SubscriptionRecord:
    status = status_override or normalize_stripe_status(obj.get("status"))
    return SubscriptionRecord(
        subscription_id=obj["id"],
        customer_id=obj.get("customer"),
        status=status,
        current_period_end=obj.get("current_period_end"),
        last_event_id=event_id,
        updated_at=updated_at if updated_at is not None else time.time(),
    )


def apply_subscription_event(
    event: dict[str, Any],
    store: SubscriptionStore,
    *,
    stripe_client: StripeClient | None = None,
    now: float | None = None,
) -> bool:
    """Apply a parsed Stripe event to *store*.

    Returns True when the event changed subscription state, False when the event
    was ignored (duplicate, unknown type, or missing subscription id).
    """
    event_id = event.get("id")
    event_type = event.get("type")
    if not event_id or not event_type:
        raise ValueError("event missing 'id' or 'type'")

    if not store.mark_processed(event_id):
        logger.info("duplicate event %s; skipping", event_id)
        return False

    if event_type not in SUBSCRIPTION_EVENT_TYPES:
        logger.info("ignored unsupported event type %s", event_type)
        return False

    obj = event.get("data", {}).get("object", {})
    updated_at = now if now is not None else time.time()

    if event_type in {
        "customer.subscription.created",
        "customer.subscription.updated",
    }:
        if stripe_client is not None and obj.get("id"):
            try:
                obj = stripe_client.retrieve_subscription(obj["id"])
            except KeyError:
                pass
        record = _subscription_from_object(
            obj, event_id=event_id, updated_at=updated_at
        )
        store.upsert(record)
        return True

    if event_type == "customer.subscription.deleted":
        record = _subscription_from_object(
            obj,
            event_id=event_id,
            status_override=SubscriptionStatus.CANCELED,
            updated_at=updated_at,
        )
        store.upsert(record)
        return True

    if event_type == "invoice.payment_failed":
        subscription_id = obj.get("subscription")
        if not subscription_id:
            return False
        existing = store.get(subscription_id)
        record = SubscriptionRecord(
            subscription_id=subscription_id,
            customer_id=obj.get("customer") or (existing.customer_id if existing else None),
            status=SubscriptionStatus.PAST_DUE,
            current_period_end=existing.current_period_end if existing else None,
            last_event_id=event_id,
            updated_at=updated_at,
        )
        store.upsert(record)
        return True

    return False


def process_signed_delivery(
    raw_body: bytes,
    signature_header: str,
    store: SubscriptionStore,
    secret: str,
    *,
    stripe_client: StripeClient | None = None,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
    now: float | None = None,
) -> dict[str, Any]:
    """Verify signature, parse JSON, and apply the subscription event."""
    verify_stripe_signature(
        raw_body,
        signature_header,
        secret,
        tolerance_seconds=tolerance_seconds,
        now=now,
    )
    event = json.loads(raw_body)
    changed = apply_subscription_event(
        event, store, stripe_client=stripe_client, now=now
    )
    return {
        "event_id": event.get("id"),
        "event_type": event.get("type"),
        "applied": changed,
        "duplicate": not changed and store.has_processed(event.get("id", "")),
    }


# --------------------------------------------------------------------------- #
# Batch ingestion
# --------------------------------------------------------------------------- #


@dataclass
class DeliveryRecord:
    """One webhook delivery as stored in the sample JSONL file."""

    event: dict[str, Any]
    timestamp: int | None = None
    signature: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeliveryRecord:
        if "event" not in data:
            raise ValueError("delivery record missing 'event'")
        return cls(
            event=data["event"],
            timestamp=data.get("timestamp"),
            signature=data.get("signature"),
        )


def load_deliveries(path: Path) -> list[DeliveryRecord]:
    deliveries: list[DeliveryRecord] = []
    for line_no, line in enumerate(path.read_text().splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            deliveries.append(DeliveryRecord.from_dict(json.loads(stripped)))
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"{path}:{line_no}: invalid delivery record") from exc
    return deliveries


def sync_deliveries(
    deliveries: list[DeliveryRecord],
    store: SubscriptionStore,
    secret: str,
    *,
    stripe_client: StripeClient | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Process a list of deliveries, signing any that lack a signature header."""
    results: list[dict[str, Any]] = []
    for delivery in deliveries:
        raw_body = json.dumps(delivery.event, separators=(",", ":")).encode("utf-8")
        timestamp = delivery.timestamp
        if timestamp is None:
            timestamp = int(now if now is not None else time.time())
        signature = delivery.signature or format_stripe_signature_header(
            secret, timestamp, raw_body
        )
        result = process_signed_delivery(
            raw_body,
            signature,
            store,
            secret,
            stripe_client=stripe_client,
            now=now,
        )
        results.append(result)
    return results


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync Stripe subscription webhooks into local JSON state."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=Path("sample_webhooks.jsonl"),
        help="JSONL file of webhook deliveries (default: sample_webhooks.jsonl)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("output"),
        help="Directory for subscriptions_state.json (default: output/)",
    )
    parser.add_argument(
        "--state-file",
        type=str,
        default="subscriptions_state.json",
        help="State filename inside --output-dir",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    secret = get_webhook_secret()
    store_path = args.output_dir / args.state_file

    store = SubscriptionStore.load(store_path)
    deliveries = load_deliveries(args.input)
    results = sync_deliveries(deliveries, store, secret)
    store.save(store_path)

    applied = sum(1 for r in results if r.get("applied"))
    logger.info(
        "processed %d deliveries (%d applied) -> %s",
        len(results),
        applied,
        store_path,
    )
    print(json.dumps({"results": results, "state_path": str(store_path)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
