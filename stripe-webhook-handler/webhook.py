"""
Stripe-style webhook receiver.

A small, production-shaped FastAPI service that accepts webhook deliveries from a
Stripe-compatible sender and processes them safely. It demonstrates the parts of
webhook handling that are easy to get wrong:

  * Signature verification over the *raw* request body (HMAC-SHA256), using a
    constant-time comparison so the endpoint can't be probed with timing attacks.
  * Replay protection via a signed timestamp and a tolerance window.
  * Idempotent event processing — the same event id is only acted on once, even
    if the sender retries delivery (which Stripe does, aggressively).
  * Fast acknowledgement — we persist + dispatch, then return 200 immediately so
    the sender doesn't time out and retry unnecessarily.

The signature scheme is the same one Stripe uses on the wire:

    Stripe-Signature: t=<unix_ts>,v1=<hex_hmac_sha256>

where the signed payload is ``f"{t}.{raw_body}"``. We implement this directly
with the standard library (``hmac`` / ``hashlib``) so the service has no hard
dependency on the Stripe SDK.

Configuration is entirely via environment variables — no secret is ever
hardcoded.

Run it with::

    export STRIPE_WEBHOOK_SECRET="whsec_test_..."
    uvicorn webhook:app --reload
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import sqlite3
import time
from typing import Callable

from fastapi import FastAPI, Header, HTTPException, Request, status

logger = logging.getLogger("stripe_webhook")
logging.basicConfig(level=logging.INFO)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

#: Name of the env var holding the shared signing secret. Stripe calls this the
#: "webhook signing secret" and prefixes it with ``whsec_``.
SECRET_ENV_VAR = "STRIPE_WEBHOOK_SECRET"

#: How far (in seconds) a delivery's timestamp may drift from "now" before we
#: treat it as a replay / stale request and reject it. Stripe's own default is
#: five minutes; we mirror that.
DEFAULT_TOLERANCE_SECONDS = 300

#: Path to the SQLite file used for the idempotency ledger. ``:memory:`` keeps it
#: process-local, which is fine for a single-instance demo. In production you'd
#: point this at a shared, durable store so dedupe holds across replicas.
DEDUPE_DB_PATH = os.environ.get("WEBHOOK_DEDUPE_DB", ":memory:")


def _get_signing_secret() -> str:
    """Return the configured signing secret, or fail loudly if it's missing.

    We resolve this lazily (per request) rather than at import time so the app
    can be imported in tests and tooling without the env var being set, and so a
    rotated secret is picked up without a restart.
    """
    secret = os.environ.get(SECRET_ENV_VAR)
    if not secret:
        # A misconfigured secret is an operator error, not a client error.
        logger.error("%s is not set; refusing to verify signatures", SECRET_ENV_VAR)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Webhook secret is not configured.",
        )
    return secret


# --------------------------------------------------------------------------- #
# Idempotency ledger
# --------------------------------------------------------------------------- #


class EventLedger:
    """Tiny SQLite-backed record of which event ids we've already processed.

    Stripe retries deliveries until it gets a 2xx, so the *same* event id can
    arrive multiple times. We record each id the first time we see it and use
    that to make handlers run exactly once.
    """

    def __init__(self, db_path: str = DEDUPE_DB_PATH) -> None:
        # ``check_same_thread=False`` lets the single connection be shared across
        # FastAPI's worker threads; all writes go through one short transaction.
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS processed_events (
                event_id   TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                seen_at    REAL NOT NULL
            )
            """
        )
        self._conn.commit()

    def mark_if_new(self, event_id: str, event_type: str) -> bool:
        """Atomically record ``event_id``.

        Returns ``True`` if this is the first time we've seen the id (caller
        should process it), or ``False`` if it's a duplicate (caller should skip
        the handler but still return 200 — the work is already done).
        """
        try:
            self._conn.execute(
                "INSERT INTO processed_events (event_id, event_type, seen_at) "
                "VALUES (?, ?, ?)",
                (event_id, event_type, time.time()),
            )
            self._conn.commit()
            return True
        except sqlite3.IntegrityError:
            # PRIMARY KEY collision -> we've processed this event before.
            return False

    def has_seen(self, event_id: str) -> bool:
        """Return whether ``event_id`` has already been recorded."""
        cur = self._conn.execute(
            "SELECT 1 FROM processed_events WHERE event_id = ?", (event_id,)
        )
        return cur.fetchone() is not None


# --------------------------------------------------------------------------- #
# Signature verification
# --------------------------------------------------------------------------- #


def _parse_signature_header(header: str) -> tuple[int, list[str]]:
    """Parse a ``t=...,v1=...`` Stripe-Signature header.

    Returns the timestamp and *all* v1 signatures present (Stripe may include
    more than one during secret rotation). Raises ``ValueError`` if the header
    is malformed or missing required fields.
    """
    timestamp: int | None = None
    v1_signatures: list[str] = []

    for part in header.split(","):
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        key = key.strip()
        value = value.strip()
        if key == "t":
            timestamp = int(value)  # raises ValueError on garbage -> rejected
        elif key == "v1":
            v1_signatures.append(value)

    if timestamp is None or not v1_signatures:
        raise ValueError("signature header missing 't' or 'v1'")
    return timestamp, v1_signatures


def _compute_signature(secret: str, timestamp: int, payload: bytes) -> str:
    """Compute the expected hex HMAC-SHA256 for a given timestamp + raw body.

    The signed message is exactly ``"{timestamp}.{raw_body}"`` — the same
    construction Stripe documents. Using the raw bytes (not a re-serialized JSON
    object) is essential: any reformatting would change the digest and break
    verification.
    """
    signed_payload = f"{timestamp}.".encode("utf-8") + payload
    return hmac.new(
        secret.encode("utf-8"), signed_payload, hashlib.sha256
    ).hexdigest()


def verify_signature(
    payload: bytes,
    signature_header: str | None,
    secret: str,
    *,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
    now: float | None = None,
) -> int:
    """Verify a webhook signature, Stripe-style.

    Args:
        payload: the *raw* request body bytes, exactly as received.
        signature_header: the value of the ``Stripe-Signature`` header.
        secret: the shared signing secret.
        tolerance_seconds: max allowed drift between the signed timestamp and
            now, in seconds. Guards against replay of an old, captured request.
        now: override for the current unix time (used in tests).

    Returns:
        The verified timestamp on success.

    Raises:
        HTTPException(400): missing header, malformed header, bad signature, or
            a timestamp outside the tolerance window.
    """
    if not signature_header:
        raise HTTPException(status_code=400, detail="Missing Stripe-Signature header.")

    try:
        timestamp, candidate_sigs = _parse_signature_header(signature_header)
    except ValueError:
        raise HTTPException(status_code=400, detail="Malformed Stripe-Signature header.")

    # Reject stale / future-dated deliveries before doing crypto work.
    current = time.time() if now is None else now
    if abs(current - timestamp) > tolerance_seconds:
        raise HTTPException(
            status_code=400,
            detail="Timestamp outside of tolerance window (possible replay).",
        )

    expected = _compute_signature(secret, timestamp, payload)

    # Constant-time compare against every provided v1 signature. Using
    # ``hmac.compare_digest`` avoids leaking, via response timing, how much of
    # the signature a probe got right.
    for candidate in candidate_sigs:
        if hmac.compare_digest(expected, candidate):
            return timestamp

    raise HTTPException(status_code=400, detail="Signature verification failed.")


# --------------------------------------------------------------------------- #
# Event handlers
# --------------------------------------------------------------------------- #
#
# Each handler is a plain function taking the parsed event dict. They're kept
# free of HTTP and crypto concerns so they're trivially unit-testable and could
# be moved behind a queue later without changes. Handlers must be idempotent at
# the business level too — the ledger guarantees we *call* them once per event,
# but a robust handler also tolerates being retried.


def handle_checkout_completed(event: dict) -> None:
    """Fulfil an order once checkout succeeds."""
    session = event.get("data", {}).get("object", {})
    logger.info(
        "checkout.session.completed: session=%s amount_total=%s currency=%s",
        session.get("id"),
        session.get("amount_total"),
        session.get("currency"),
    )
    # Real implementation: mark the order paid, grant access, send a receipt, etc.


def handle_payment_failed(event: dict) -> None:
    """React to a failed invoice payment (dunning, notify the customer, ...)."""
    invoice = event.get("data", {}).get("object", {})
    logger.info(
        "invoice.payment_failed: invoice=%s customer=%s amount_due=%s",
        invoice.get("id"),
        invoice.get("customer"),
        invoice.get("amount_due"),
    )
    # Real implementation: flag the subscription past_due, schedule a retry, etc.


#: Dispatch table mapping Stripe event types to handlers. Unknown event types
#: are acknowledged with 200 (so Stripe stops retrying) but otherwise ignored.
EVENT_HANDLERS: dict[str, Callable[[dict], None]] = {
    "checkout.session.completed": handle_checkout_completed,
    "invoice.payment_failed": handle_payment_failed,
}


# --------------------------------------------------------------------------- #
# Application
# --------------------------------------------------------------------------- #

app = FastAPI(title="Stripe-style Webhook Receiver", version="1.0.0")

#: Module-level ledger. Recreated on import; pointed at a durable DB in prod.
ledger = EventLedger()


@app.get("/healthz")
def healthz() -> dict[str, str]:
    """Liveness probe for load balancers / orchestrators."""
    return {"status": "ok"}


@app.post("/webhooks/stripe")
async def stripe_webhook(
    request: Request,
    stripe_signature: str | None = Header(default=None, alias="Stripe-Signature"),
) -> dict[str, object]:
    """Receive, verify, and dispatch a Stripe webhook event.

    Flow:
        1. Read the raw body (needed verbatim for signature verification).
        2. Verify the signature + timestamp; reject with 400 if invalid/stale.
        3. Parse JSON and pull out the event id + type.
        4. Dedupe on event id — skip the handler if we've processed it before.
        5. Dispatch to the matching handler and return 200.
    """
    # 1. Raw body — do NOT use request.json() for verification; re-serialization
    #    would change the bytes and invalidate the signature.
    raw_body = await request.body()

    secret = _get_signing_secret()

    # 2. Verify (raises HTTPException(400) on any failure).
    verify_signature(raw_body, stripe_signature, secret)

    # 3. Parse. The body is trusted only *after* signature verification.
    import json

    try:
        event = json.loads(raw_body)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Body is not valid JSON.")

    event_id = event.get("id")
    event_type = event.get("type")
    if not event_id or not event_type:
        raise HTTPException(status_code=400, detail="Event missing 'id' or 'type'.")

    # 4. Idempotency: record-then-act. If the id is already known, this is a
    #    retry of work we've already done — acknowledge without re-running.
    is_new = ledger.mark_if_new(event_id, event_type)
    if not is_new:
        logger.info("Duplicate event %s (%s); skipping handler.", event_id, event_type)
        return {"received": True, "duplicate": True, "event_id": event_id}

    # 5. Dispatch. Unknown types are acknowledged but not processed.
    handler = EVENT_HANDLERS.get(event_type)
    if handler is None:
        logger.info("No handler for event type %s; acknowledging.", event_type)
        return {"received": True, "handled": False, "event_id": event_id}

    handler(event)
    return {"received": True, "handled": True, "event_id": event_id}
