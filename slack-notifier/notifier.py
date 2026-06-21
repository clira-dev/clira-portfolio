#!/usr/bin/env python3
"""Slack / Discord webhook alert notifier.

Formats operational events into templated, severity-colored webhook payloads
and posts them to an incoming webhook URL. Supports Slack attachments and
Discord embeds from the same event schema.

Optional LLM enhancement polishes alert copy via Anthropic Claude when
``ANTHROPIC_API_KEY`` is set; tests use a deterministic ``StubClient``.

Usage
-----
    export WEBHOOK_URL="https://hooks.slack.com/services/..."
    python notifier.py sample_events.json

    # Dry-run (format only, no HTTP):
    python notifier.py sample_events.json --dry-run

Dependencies: anthropic SDK (optional at runtime) + Python standard library.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from string import Template
from typing import Any, Callable

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

WEBHOOK_URL_ENV = "WEBHOOK_URL"
SLACK_WEBHOOK_URL_ENV = "SLACK_WEBHOOK_URL"
DISCORD_WEBHOOK_URL_ENV = "DISCORD_WEBHOOK_URL"
ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"
DEFAULT_MODEL = "claude-opus-4-8"

TITLE_TEMPLATE = Template("[$severity] $title")
BODY_TEMPLATE = Template(
    "$message\n\n"
    "_Source:_ `$source`  |  _Time:_ `$timestamp`"
)


class Severity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


# Slack attachment sidebar colors (hex).
SLACK_COLORS: dict[Severity, str] = {
    Severity.INFO: "#36a64f",
    Severity.WARNING: "#daa038",
    Severity.ERROR: "#e01e5a",
    Severity.CRITICAL: "#8b0000",
}

# Discord embed colors (decimal RGB).
DISCORD_COLORS: dict[Severity, int] = {
    Severity.INFO: 3_447_003,
    Severity.WARNING: 16_776_960,
    Severity.ERROR: 15_158_332,
    Severity.CRITICAL: 9_109_504,
}

SEVERITY_EMOJI: dict[Severity, str] = {
    Severity.INFO: ":information_source:",
    Severity.WARNING: ":warning:",
    Severity.ERROR: ":x:",
    Severity.CRITICAL: ":rotating_light:",
}


# --------------------------------------------------------------------------- #
# Event model
# --------------------------------------------------------------------------- #


@dataclass
class AlertEvent:
    """Normalized operational event destined for a webhook."""

    title: str
    message: str
    severity: Severity = Severity.INFO
    source: str = "unknown"
    timestamp: str = ""
    event_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AlertEvent:
        sev_raw = str(raw.get("severity", "info")).lower()
        try:
            severity = Severity(sev_raw)
        except ValueError:
            severity = Severity.INFO

        metadata = raw.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}

        return cls(
            title=str(raw.get("title", "Untitled alert")).strip() or "Untitled alert",
            message=str(raw.get("message", "")).strip(),
            severity=severity,
            source=str(raw.get("source", "unknown")).strip() or "unknown",
            timestamp=str(raw.get("timestamp", "")).strip(),
            event_id=str(raw.get("id", raw.get("event_id", ""))).strip(),
            metadata=metadata,
        )


# --------------------------------------------------------------------------- #
# LLM enhancement (optional)
# --------------------------------------------------------------------------- #


class LLMClient(ABC):
    @abstractmethod
    def complete(self, prompt: str) -> str:
        """Return raw model text for *prompt*."""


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
                "anthropic package is required for AnthropicClient; pip install anthropic"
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
        return "".join(parts).strip()


_STUB_ENHANCEMENTS: dict[str, str] = {
    "evt-001": (
        "Primary Postgres is at connection capacity — 47 handshakes were rejected "
        "in the last minute. Check pool sizing and long-running queries on db-primary-01."
    ),
    "evt-002": (
        "Checkout latency crossed the 2s SLO (p95 at 2.4s). Traffic is elevated "
        "but within capacity; monitor payment-provider callbacks."
    ),
    "evt-003": (
        "Nightly backup finished successfully. Archive size 12.4 GB, checksum verified."
    ),
}


class StubClient(LLMClient):
    """Deterministic offline client for tests and demos without an API key."""

    def __init__(self, *, canned: dict[str, str] | None = None) -> None:
        self._canned = canned if canned is not None else _STUB_ENHANCEMENTS.copy()
        self.calls: list[str] = []

    def complete(self, prompt: str) -> str:
        self.calls.append(prompt)
        for event_id, text in self._canned.items():
            if event_id in prompt:
                return text
        return "Automated alert summary unavailable in stub mode."


def default_llm_client() -> LLMClient:
    if os.environ.get(ANTHROPIC_API_KEY_ENV):
        return AnthropicClient()
    return StubClient()


def build_enhancement_prompt(event: AlertEvent) -> str:
    meta = json.dumps(event.metadata, ensure_ascii=False) if event.metadata else "{}"
    return (
        f"Write one concise on-call alert sentence (max 240 chars) for event {event.event_id}.\n"
        f"Severity: {event.severity.value}\n"
        f"Title: {event.title}\n"
        f"Message: {event.message}\n"
        f"Source: {event.source}\n"
        f"Metadata: {meta}\n"
        "Return plain text only — no markdown fences."
    )


def enhance_message(event: AlertEvent, client: LLMClient | None = None) -> str:
    """Optionally rewrite *event.message* with an LLM; falls back on errors."""
    llm = client if client is not None else default_llm_client()
    try:
        enhanced = llm.complete(build_enhancement_prompt(event))
        return enhanced.strip() or event.message
    except Exception:
        return event.message


# --------------------------------------------------------------------------- #
# Formatting
# --------------------------------------------------------------------------- #


def _metadata_fields(metadata: dict[str, Any]) -> list[dict[str, str]]:
    fields: list[dict[str, str]] = []
    for key, value in metadata.items():
        fields.append(
            {
                "title": str(key).replace("_", " ").title(),
                "value": str(value),
                "short": len(str(value)) < 40,
            }
        )
    return fields


def format_slack_payload(event: AlertEvent, *, enhanced_message: str | None = None) -> dict[str, Any]:
    """Build a Slack incoming-webhook JSON body with a colored attachment."""
    body = enhanced_message if enhanced_message is not None else event.message
    title = TITLE_TEMPLATE.substitute(
        severity=event.severity.value.upper(),
        title=event.title,
    )
    text = BODY_TEMPLATE.substitute(
        message=body,
        source=event.source,
        timestamp=event.timestamp or "n/a",
    )
    attachment: dict[str, Any] = {
        "color": SLACK_COLORS[event.severity],
        "title": f"{SEVERITY_EMOJI[event.severity]} {title}",
        "text": text,
        "footer": "clira alerts",
        "ts": event.timestamp,
    }
    if event.event_id:
        attachment["footer"] = f"clira alerts | {event.event_id}"
    fields = _metadata_fields(event.metadata)
    if fields:
        attachment["fields"] = fields

    return {"attachments": [attachment]}


def format_discord_payload(event: AlertEvent, *, enhanced_message: str | None = None) -> dict[str, Any]:
    """Build a Discord webhook JSON body with a colored embed."""
    body = enhanced_message if enhanced_message is not None else event.message
    title = TITLE_TEMPLATE.substitute(
        severity=event.severity.value.upper(),
        title=event.title,
    )
    description = BODY_TEMPLATE.substitute(
        message=body,
        source=event.source,
        timestamp=event.timestamp or "n/a",
    )
    embed: dict[str, Any] = {
        "title": title,
        "description": description,
        "color": DISCORD_COLORS[event.severity],
    }
    if event.timestamp:
        embed["timestamp"] = event.timestamp
    if event.metadata:
        embed["fields"] = [
            {"name": str(k).replace("_", " ").title(), "value": str(v), "inline": True}
            for k, v in event.metadata.items()
        ]
    return {"embeds": [embed]}


class WebhookPlatform(str, Enum):
    SLACK = "slack"
    DISCORD = "discord"


def detect_platform(webhook_url: str, explicit: str | None = None) -> WebhookPlatform:
    """Infer Slack vs Discord from URL or an explicit hint."""
    if explicit:
        hint = explicit.lower().strip()
        if hint in ("slack", "discord"):
            return WebhookPlatform(hint)
    url = webhook_url.lower()
    if "discord.com/api/webhooks" in url or "discordapp.com/api/webhooks" in url:
        return WebhookPlatform.DISCORD
    return WebhookPlatform.SLACK


def format_payload(
    event: AlertEvent,
    platform: WebhookPlatform,
    *,
    enhanced_message: str | None = None,
) -> dict[str, Any]:
    if platform is WebhookPlatform.DISCORD:
        return format_discord_payload(event, enhanced_message=enhanced_message)
    return format_slack_payload(event, enhanced_message=enhanced_message)


# --------------------------------------------------------------------------- #
# HTTP delivery
# --------------------------------------------------------------------------- #


@dataclass
class SendResult:
    event_id: str
    platform: str
    status_code: int
    ok: bool
    error: str | None = None


HttpPoster = Callable[[str, dict[str, Any]], tuple[int, str]]


def _urllib_post(url: str, payload: dict[str, Any]) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "clira-slack-notifier/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8", errors="replace")
            return response.status, body
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        return exc.code, err_body


def resolve_webhook_url(explicit: str | None = None) -> str:
    """Return webhook URL from argument or environment (never hardcoded)."""
    if explicit:
        return explicit
    for env_name in (WEBHOOK_URL_ENV, SLACK_WEBHOOK_URL_ENV, DISCORD_WEBHOOK_URL_ENV):
        value = os.environ.get(env_name)
        if value:
            return value
    raise ValueError(
        f"No webhook URL provided. Set {WEBHOOK_URL_ENV}, "
        f"{SLACK_WEBHOOK_URL_ENV}, or {DISCORD_WEBHOOK_URL_ENV}."
    )


def send_alert(
    event: AlertEvent,
    webhook_url: str,
    *,
    platform: WebhookPlatform | None = None,
    poster: HttpPoster | None = None,
    enhance: bool = False,
    llm_client: LLMClient | None = None,
) -> SendResult:
    """Format *event* and POST it to *webhook_url*."""
    resolved_platform = platform or detect_platform(webhook_url)
    enhanced = enhance_message(event, llm_client) if enhance else None
    payload = format_payload(event, resolved_platform, enhanced_message=enhanced)
    post = poster or _urllib_post

    try:
        status, _body = post(webhook_url, payload)
        ok = 200 <= status < 300
        return SendResult(
            event_id=event.event_id,
            platform=resolved_platform.value,
            status_code=status,
            ok=ok,
            error=None if ok else f"HTTP {status}",
        )
    except Exception as exc:  # pragma: no cover - urllib path covered via poster
        return SendResult(
            event_id=event.event_id,
            platform=resolved_platform.value,
            status_code=0,
            ok=False,
            error=str(exc),
        )


def process_events(
    events: list[AlertEvent],
    webhook_url: str,
    *,
    platform: WebhookPlatform | None = None,
    poster: HttpPoster | None = None,
    enhance: bool = False,
    llm_client: LLMClient | None = None,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Format (and optionally send) a batch of events; returns a result ledger."""
    resolved_platform = platform or detect_platform(webhook_url)
    ledger: list[dict[str, Any]] = []

    for event in events:
        enhanced = enhance_message(event, llm_client) if enhance else None
        payload = format_payload(event, resolved_platform, enhanced_message=enhanced)
        entry: dict[str, Any] = {
            "event_id": event.event_id,
            "severity": event.severity.value,
            "platform": resolved_platform.value,
            "payload": payload,
        }
        if enhanced is not None:
            entry["enhanced_message"] = enhanced

        if dry_run:
            entry["sent"] = False
            entry["dry_run"] = True
        else:
            result = send_alert(
                event,
                webhook_url,
                platform=resolved_platform,
                poster=poster,
                enhance=enhance,
                llm_client=llm_client,
            )
            entry["sent"] = result.ok
            entry["status_code"] = result.status_code
            if result.error:
                entry["error"] = result.error

        ledger.append(entry)

    return ledger


def load_events(path: Path) -> tuple[list[AlertEvent], str | None]:
    """Load events from a JSON file; returns (events, optional platform hint)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    platform_hint = data.get("webhook_type") or data.get("platform")
    raw_events = data.get("events", data if isinstance(data, list) else [])
    if not isinstance(raw_events, list):
        raise ValueError("Expected 'events' to be a JSON array.")
    return [AlertEvent.from_dict(item) for item in raw_events], platform_hint


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(
            "usage: python notifier.py <events.json> [--dry-run] [--enhance]\n"
            f"       set {WEBHOOK_URL_ENV} (or {SLACK_WEBHOOK_URL_ENV} / "
            f"{DISCORD_WEBHOOK_URL_ENV}) to deliver alerts.\n"
            f"       optional {ANTHROPIC_API_KEY_ENV} enables Claude ({DEFAULT_MODEL}) "
            "message enhancement.",
            file=sys.stderr,
        )
        return 2 if args else 0

    dry_run = "--dry-run" in args
    enhance = "--enhance" in args
    positional = [a for a in args if not a.startswith("-")]

    path = Path(positional[0])
    if not path.exists():
        print(f"error: file not found: {path}", file=sys.stderr)
        return 2

    events, platform_hint = load_events(path)

    try:
        webhook_url = resolve_webhook_url()
    except ValueError as exc:
        if dry_run:
            webhook_url = "https://hooks.slack.com/services/DRY/RUN/PLACEHOLDER"
        else:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    platform = (
        detect_platform(webhook_url, platform_hint)
        if platform_hint
        else detect_platform(webhook_url)
    )

    ledger = process_events(
        events,
        webhook_url,
        platform=platform,
        enhance=enhance,
        dry_run=dry_run,
    )
    print(json.dumps(ledger, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
