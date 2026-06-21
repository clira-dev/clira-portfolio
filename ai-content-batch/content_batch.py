#!/usr/bin/env python3
"""AI content batch generator.

Reads a CSV catalog of products and generates product descriptions plus SEO
metadata from a prompt template using an LLM, then writes an enriched CSV.

Usage
-----
    export ANTHROPIC_API_KEY="sk-ant-..."   # optional; falls back to StubClient
    python content_batch.py sample_items.csv --output output/enriched.csv

Dependencies: anthropic SDK + Python standard library.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"
DEFAULT_MODEL = "claude-opus-4-8"

REQUIRED_INPUT_COLUMNS = (
    "sku",
    "product_name",
    "category",
    "key_features",
    "target_keywords",
)

OUTPUT_COLUMNS = (
    "sku",
    "product_name",
    "category",
    "key_features",
    "target_keywords",
    "brand_tone",
    "product_description",
    "seo_title",
    "seo_meta_description",
    "generation_status",
)

DEFAULT_PROMPT_TEMPLATE = """You are an e-commerce copywriter. Write compelling, accurate product copy.

Product SKU: {sku}
Product name: {product_name}
Category: {category}
Key features: {key_features}
Target keywords: {target_keywords}
Brand tone: {brand_tone}

Return ONLY valid JSON with exactly these keys:
- product_description: 2-3 sentences for the product page (max 320 chars)
- seo_title: page title for search engines (max 60 chars)
- seo_meta_description: meta description (max 155 chars)

Do not invent specs beyond the features listed. Match the brand tone.
"""


# --------------------------------------------------------------------------- #
# LLM client interface
# --------------------------------------------------------------------------- #


class LLMClient(ABC):
    """Pluggable LLM backend for content generation."""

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
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        parts: list[str] = []
        for block in message.content:
            if block.type == "text":
                parts.append(block.text)
        return "".join(parts)


# Deterministic stub payloads keyed by SKU — offline-safe for tests and demos.
STUB_BY_SKU: dict[str, dict[str, str]] = {
    "CLIRA-001": {
        "product_description": (
            "Atlas Wireless Earbuds deliver 30 hours of battery life with active "
            "noise cancellation and an IPX7 waterproof rating. Designed for commuters "
            "who need reliable wireless audio in any weather."
        ),
        "seo_title": "Atlas Wireless Earbuds | ANC & 30h Battery",
        "seo_meta_description": (
            "Shop Atlas Wireless Earbuds with ANC, 30-hour battery, and IPX7 "
            "waterproof protection. Premium wireless earbuds for everyday listening."
        ),
    },
    "CLIRA-002": {
        "product_description": (
            "The Summit Steel Water Bottle keeps drinks cold for 24 hours in a "
            "32oz double-wall vacuum design. BPA-free steel makes it a friendly, "
            "reusable choice for hikes, commutes, and the office."
        ),
        "seo_title": "Summit 32oz Insulated Steel Water Bottle",
        "seo_meta_description": (
            "Summit Steel Water Bottle: 32oz, double-wall vacuum insulated, "
            "BPA-free. Your reusable bottle for work, gym, and travel."
        ),
    },
    "CLIRA-003": {
        "product_description": (
            "The Lumen Desk Lamp offers touch dimming and a warm LED glow for "
            "focused desk work. A built-in USB-C charging port keeps your devices "
            "powered without cluttering your workspace."
        ),
        "seo_title": "Lumen LED Desk Lamp with USB-C Charging",
        "seo_meta_description": (
            "Lumen Desk Lamp with touch dimmer, warm LED light, and USB-C port. "
            "Professional lighting for home and office desks."
        ),
    },
}


class StubClient(LLMClient):
    """Deterministic offline client for tests and demos without an API key."""

    def __init__(self, *, canned: dict[str, dict[str, str]] | None = None) -> None:
        self._canned = canned if canned is not None else STUB_BY_SKU.copy()
        self.calls: list[str] = []

    def complete(self, prompt: str) -> str:
        self.calls.append(prompt)
        for sku, payload in self._canned.items():
            if sku in prompt:
                return json.dumps(payload)
        return json.dumps(
            {
                "product_description": "",
                "seo_title": "",
                "seo_meta_description": "",
            }
        )


# --------------------------------------------------------------------------- #
# Prompt + parsing
# --------------------------------------------------------------------------- #


def split_features(raw: str) -> str:
    """Turn pipe- or comma-separated features into a readable bullet list."""
    text = (raw or "").strip()
    if not text:
        return "none listed"
    parts = [p.strip() for p in re.split(r"[|,]", text) if p.strip()]
    return "; ".join(parts) if parts else "none listed"


def build_content_prompt(item: dict[str, str], template: str) -> str:
    """Fill *template* with catalog row fields."""
    return template.format(
        sku=item.get("sku", "").strip(),
        product_name=item.get("product_name", "").strip(),
        category=item.get("category", "").strip(),
        key_features=split_features(item.get("key_features", "")),
        target_keywords=(item.get("target_keywords", "") or "").replace(",", ", "),
        brand_tone=(item.get("brand_tone", "") or "professional").strip() or "professional",
    )


_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def _strip_fences(text: str) -> str:
    return _FENCE_RE.sub("", text).strip()


def _heuristic_json_fix(text: str) -> str:
    """Fix common LLM JSON mistakes before parsing."""
    fixed = text.strip()
    fixed = _strip_fences(fixed)
    fixed = re.sub(r",\s*}", "}", fixed)
    fixed = re.sub(r",\s*]", "]", fixed)
    return fixed


def parse_llm_json(
    raw: str,
    client: LLMClient | None = None,
    *,
    allow_repair: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Parse model JSON; optionally retry once via the LLM on hard failure."""
    repaired = False
    candidates = [raw, _heuristic_json_fix(raw)]

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                if candidate != raw:
                    repaired = True
                return parsed, repaired
        except json.JSONDecodeError:
            continue

    if allow_repair and client is not None:
        repair_prompt = (
            "The following text was meant to be JSON but is invalid. "
            "Return ONLY corrected JSON with keys product_description, "
            "seo_title, seo_meta_description.\n\n"
            f"BROKEN TEXT:\n{raw}"
        )
        retry_raw = client.complete(repair_prompt)
        return parse_llm_json(retry_raw, client=None, allow_repair=False)

    return {}, True


def normalize_content(raw: dict[str, Any]) -> dict[str, str]:
    """Coerce LLM output to trimmed strings with length caps."""
    desc = str(raw.get("product_description") or "").strip()[:320]
    title = str(raw.get("seo_title") or "").strip()[:60]
    meta = str(raw.get("seo_meta_description") or "").strip()[:155]
    return {
        "product_description": desc,
        "seo_title": title,
        "seo_meta_description": meta,
    }


def validate_content(content: dict[str, str]) -> tuple[str, list[str]]:
    """Return generation_status and a list of validation issues."""
    issues: list[str] = []
    if not content["product_description"]:
        issues.append("missing product_description")
    if not content["seo_title"]:
        issues.append("missing seo_title")
    if not content["seo_meta_description"]:
        issues.append("missing seo_meta_description")
    status = "ok" if not issues else "error"
    return status, issues


# --------------------------------------------------------------------------- #
# CSV I/O
# --------------------------------------------------------------------------- #


def read_items_csv(path: Path) -> list[dict[str, str]]:
    """Read catalog rows; normalizes headers to lowercase."""
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError(f"CSV has no header row: {path}")

        rows: list[dict[str, str]] = []
        for raw_row in reader:
            row = {
                (key or "").strip().lower(): (value or "").strip()
                for key, value in raw_row.items()
            }
            if not any(row.values()):
                continue
            missing = [col for col in REQUIRED_INPUT_COLUMNS if not row.get(col)]
            if missing:
                raise ValueError(
                    f"row {row.get('sku') or len(rows) + 1} missing columns: "
                    f"{', '.join(missing)}"
                )
            rows.append(row)
        return rows


def write_enriched_csv(path: Path, rows: list[dict[str, str]]) -> None:
    """Write enriched catalog rows to *path*."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=OUTPUT_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({col: row.get(col, "") for col in OUTPUT_COLUMNS})


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def default_client() -> LLMClient:
    """Return AnthropicClient when a key is set, otherwise StubClient."""
    if os.environ.get(ANTHROPIC_API_KEY_ENV):
        return AnthropicClient()
    return StubClient()


def generate_item_content(
    item: dict[str, str],
    client: LLMClient,
    *,
    template: str = DEFAULT_PROMPT_TEMPLATE,
) -> dict[str, str]:
    """Generate description and SEO fields for a single catalog row."""
    prompt = build_content_prompt(item, template)
    try:
        raw_response = client.complete(prompt)
        parsed, _repaired = parse_llm_json(raw_response, client)
        content = normalize_content(parsed)
    except Exception:
        content = normalize_content({})

    status, _issues = validate_content(content)
    return {**content, "generation_status": status}


def process_batch(
    input_path: Path,
    output_path: Path,
    *,
    client: LLMClient | None = None,
    template: str = DEFAULT_PROMPT_TEMPLATE,
) -> list[dict[str, str]]:
    """Read *input_path*, enrich each row via the LLM, write *output_path*."""
    llm = client if client is not None else default_client()
    items = read_items_csv(input_path)

    enriched: list[dict[str, str]] = []
    for item in items:
        generated = generate_item_content(item, llm, template=template)
        enriched.append({**item, **generated})

    write_enriched_csv(output_path, enriched)
    return enriched


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Batch-generate product descriptions and SEO metadata from a CSV."
    )
    parser.add_argument("input_csv", type=Path, help="Input catalog CSV")
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=Path("output/enriched.csv"),
        help="Output enriched CSV (default: output/enriched.csv)",
    )
    parser.add_argument(
        "--template",
        type=Path,
        default=None,
        help="Optional prompt template file (Python format placeholders)",
    )
    args = parser.parse_args(argv)

    if not args.input_csv.exists():
        print(f"error: file not found: {args.input_csv}", file=sys.stderr)
        return 2

    template = DEFAULT_PROMPT_TEMPLATE
    if args.template is not None:
        if not args.template.exists():
            print(f"error: template not found: {args.template}", file=sys.stderr)
            return 2
        template = args.template.read_text(encoding="utf-8")

    rows = process_batch(args.input_csv, args.output, template=template)
    ok = sum(1 for row in rows if row.get("generation_status") == "ok")
    print(
        f"wrote {len(rows)} rows to {args.output} ({ok} ok, {len(rows) - ok} error)",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
