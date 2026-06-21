#!/usr/bin/env python3
"""PDF table extractor.

Parses PDF-extracted plain text (the kind produced by pdftotext, PyMuPDF, or
cloud OCR) into structured JSON: header fields plus line-item tables, with
validation and optional Claude refinement.

Usage
-----
    export ANTHROPIC_API_KEY="sk-ant-..."   # optional; falls back to StubClient
    python pdf_table_extractor.py sample_purchase_order.txt

Dependencies: anthropic SDK + Python standard library.
"""

from __future__ import annotations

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

TOTAL_TOLERANCE = 0.02

HEADER_FIELD_KEYS = (
    "document_type",
    "document_number",
    "vendor",
    "buyer",
    "order_date",
    "required_by",
    "currency",
    "terms",
)

LINE_ITEM_KEYS = ("sku", "description", "qty", "unit_price", "line_total")

# Marker in the bundled sample — StubClient keys off this.
_STUB_MARKER = "PO-2025-4421"

STUB_SAMPLE_OUTPUT: dict[str, Any] = {
    "document_type": "purchase_order",
    "document_number": "PO-2025-4421",
    "vendor": "Northwind Industrial Supply",
    "buyer": "Clira Workshop",
    "order_date": "2025-04-22",
    "required_by": "2025-05-06",
    "currency": "USD",
    "terms": "Net 30",
    "line_items": [
        {
            "sku": "NW-ALU-01",
            "description": "Aluminum extrusion 40mm",
            "qty": 12,
            "unit_price": 18.50,
            "line_total": 222.00,
        },
        {
            "sku": "NW-BRG-22",
            "description": "Sealed ball bearing kit",
            "qty": 4,
            "unit_price": 42.00,
            "line_total": 168.00,
        },
        {
            "sku": "NW-FST-09",
            "description": "M6 stainless fastener (100pk)",
            "qty": 10,
            "unit_price": 8.75,
            "line_total": 87.50,
        },
        {
            "sku": "NW-GLV-15",
            "description": "Cut-resistant gloves (pair)",
            "qty": 6,
            "unit_price": 14.25,
            "line_total": 85.50,
        },
    ],
    "subtotal": 563.00,
    "tax": 47.86,
    "shipping": 25.00,
    "total": 635.86,
}


# --------------------------------------------------------------------------- #
# LLM client interface
# --------------------------------------------------------------------------- #


class LLMClient(ABC):
    """Pluggable LLM backend for field refinement."""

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
            max_tokens=2048,
            messages=[{"role": "user", "content": prompt}],
        )
        parts: list[str] = []
        for block in message.content:
            if block.type == "text":
                parts.append(block.text)
        return "".join(parts)


class StubClient(LLMClient):
    """Deterministic offline client for tests and demos without an API key."""

    def __init__(self, *, canned: dict[str, Any] | None = None) -> None:
        self._canned = canned if canned is not None else STUB_SAMPLE_OUTPUT.copy()
        self.calls: list[str] = []

    def complete(self, prompt: str) -> str:
        self.calls.append(prompt)
        if _STUB_MARKER in prompt:
            return json.dumps(self._canned)
        return json.dumps(
            {
                "document_type": None,
                "document_number": None,
                "vendor": None,
                "buyer": None,
                "order_date": None,
                "required_by": None,
                "currency": None,
                "terms": None,
                "line_items": [],
                "subtotal": None,
                "tax": None,
                "shipping": None,
                "total": None,
            }
        )


class MalformedThenFixedClient(LLMClient):
    """Test helper: first response is invalid JSON; repair returns valid payload."""

    def __init__(self, fixed_payload: dict[str, Any]) -> None:
        self._fixed = fixed_payload
        self.call_count = 0

    def complete(self, prompt: str) -> str:
        self.call_count += 1
        if "BROKEN TEXT" in prompt:
            return json.dumps(self._fixed)
        if self.call_count == 1:
            return "<<<not valid json>>>"
        return json.dumps(self._fixed)


# --------------------------------------------------------------------------- #
# PDF text cleanup
# --------------------------------------------------------------------------- #

_PAGE_HEADER_RE = re.compile(
    r"^Page\s+\d+\s+of\s+\d+.*$", re.IGNORECASE | re.MULTILINE
)
_FORM_FEED_RE = re.compile(r"\f")


def clean_pdf_text(text: str) -> str:
    """Normalize common PDF-extraction artifacts."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _FORM_FEED_RE.sub("\n", text)
    # Collapse runs of spaces that are not meaningful column gaps.
    lines: list[str] = []
    for line in text.split("\n"):
        stripped = line.rstrip()
        if _PAGE_HEADER_RE.match(stripped):
            continue
        lines.append(stripped)
    return "\n".join(lines).strip()


# --------------------------------------------------------------------------- #
# Rule-based field extraction
# --------------------------------------------------------------------------- #

_ISO_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_PO_NUMBER_RE = re.compile(r"\b(PO-\d{4}-\d+)\b", re.IGNORECASE)
_CURRENCY_RE = re.compile(r"\bCurrency:\s*([A-Z]{3})\b", re.IGNORECASE)
_TERMS_RE = re.compile(r"\bTerms:\s*(.+?)\s{2,}", re.IGNORECASE)
_ORDER_DATE_RE = re.compile(
    r"Order\s+Date:\s*(\d{4}-\d{2}-\d{2}|\w+\s+\d{1,2},?\s+\d{4})",
    re.IGNORECASE,
)
_REQUIRED_BY_RE = re.compile(
    r"Required\s+By:\s*(\d{4}-\d{2}-\d{2}|\w+\s+\d{1,2},?\s+\d{4})",
    re.IGNORECASE,
)
_VENDOR_RE = re.compile(r"Vendor:\s*(.+)", re.IGNORECASE)
_BUYER_RE = re.compile(r"Ship\s+To:\s*(.+)", re.IGNORECASE)
_DOC_TYPE_RE = re.compile(r"(PURCHASE\s+ORDER|INVOICE|PACKING\s+SLIP)", re.IGNORECASE)

_SEPARATOR_RE = re.compile(r"^-{5,}\s*$")
_TABLE_HEADER_RE = re.compile(
    r"^\s*SKU\s+DESCRIPTION\s+QTY\s+UNIT\s+EXT\s*$", re.IGNORECASE
)

_MONEY_RE = re.compile(r"[\$,\s]")


def _parse_money_token(token: str) -> float | None:
    text = token.strip()
    if not text:
        return None
    cleaned = _MONEY_RE.sub("", text)
    if not cleaned or cleaned in {".", "-"}:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _normalize_date(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if _ISO_DATE_RE.fullmatch(text):
        return text
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y"):
        try:
            from datetime import datetime

            return datetime.strptime(text.replace(",", ""), fmt.replace(",", "")).strftime(
                "%Y-%m-%d"
            )
        except ValueError:
            continue
    return text


def extract_header_fields(text: str) -> dict[str, Any]:
    """Pull structured header fields from PDF-extracted text via regex."""
    fields: dict[str, Any] = {key: None for key in HEADER_FIELD_KEYS}

    doc_match = _DOC_TYPE_RE.search(text)
    if doc_match:
        fields["document_type"] = doc_match.group(1).lower().replace(" ", "_")

    po_match = _PO_NUMBER_RE.search(text)
    if po_match:
        fields["document_number"] = po_match.group(1).upper()

    vendor_match = _VENDOR_RE.search(text)
    if vendor_match:
        fields["vendor"] = vendor_match.group(1).strip()

    buyer_match = _BUYER_RE.search(text)
    if buyer_match:
        fields["buyer"] = buyer_match.group(1).strip()

    order_match = _ORDER_DATE_RE.search(text)
    if order_match:
        fields["order_date"] = _normalize_date(order_match.group(1))

    required_match = _REQUIRED_BY_RE.search(text)
    if required_match:
        fields["required_by"] = _normalize_date(required_match.group(1))

    currency_match = _CURRENCY_RE.search(text)
    if currency_match:
        fields["currency"] = currency_match.group(1).upper()

    terms_match = _TERMS_RE.search(text)
    if terms_match:
        fields["terms"] = terms_match.group(1).strip()

    return fields


# --------------------------------------------------------------------------- #
# Table parsing
# --------------------------------------------------------------------------- #


def _split_columns(line: str) -> list[str]:
    """Split a fixed-width table row on runs of two or more spaces."""
    parts = re.split(r"\s{2,}", line.strip())
    return [p.strip() for p in parts if p.strip()]


def find_table_lines(text: str) -> list[str]:
    """Return data rows between the table header and closing separator."""
    lines = text.split("\n")
    in_table = False
    data_rows: list[str] = []

    for line in lines:
        if _TABLE_HEADER_RE.match(line):
            in_table = True
            continue
        if in_table and _SEPARATOR_RE.match(line):
            if data_rows:
                break
            continue
        if in_table:
            if not line.strip():
                continue
            # Totals block ends the table.
            if re.search(r"\bSubtotal\b", line, re.IGNORECASE):
                break
            data_rows.append(line)

    return data_rows


def parse_line_item_row(line: str) -> dict[str, Any] | None:
    """Parse one SKU table row into a line-item dict."""
    cols = _split_columns(line)
    if len(cols) < 5:
        return None

    sku, description, qty_raw, unit_raw, total_raw = (
        cols[0],
        cols[1],
        cols[2],
        cols[3],
        cols[4],
    )

    qty = _coerce_int(qty_raw)
    unit_price = _parse_money_token(unit_raw)
    line_total = _parse_money_token(total_raw)

    if qty is None or unit_price is None or line_total is None:
        return None

    return {
        "sku": sku,
        "description": description,
        "qty": qty,
        "unit_price": unit_price,
        "line_total": line_total,
    }


def parse_line_items(text: str) -> list[dict[str, Any]]:
    """Extract all line items from the SKU table region."""
    items: list[dict[str, Any]] = []
    for line in find_table_lines(text):
        row = parse_line_item_row(line)
        if row is not None:
            items.append(row)
    return items


def extract_totals(text: str) -> dict[str, float | None]:
    """Parse subtotal, tax, shipping, and total from the footer block."""

    def _find(label: str, *, word_boundary: bool = True) -> float | None:
        prefix = rf"\b{label}\b" if word_boundary else label
        match = re.search(
            rf"{prefix}[^:\n]*:\s*([\$\s]?[\d,]+\.\d{{2}})",
            text,
            re.IGNORECASE,
        )
        return _parse_money_token(match.group(1)) if match else None

    return {
        "subtotal": _find("Subtotal"),
        "tax": _find("Sales Tax"),
        "shipping": _find("Shipping"),
        "total": _find("TOTAL"),
    }


# --------------------------------------------------------------------------- #
# LLM refinement
# --------------------------------------------------------------------------- #

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)

REPAIR_PROMPT_TEMPLATE = """The following text was supposed to be valid JSON but failed to parse.
Fix it and return ONLY the corrected JSON object (no markdown, no explanation).

BROKEN TEXT:
---
{broken}
---
"""


def build_refinement_prompt(text: str, partial: dict[str, Any]) -> str:
    """Ask the model to fill gaps in a partial rule-based extraction."""
    return f"""You are a precise document parser for PDF-extracted purchase orders and invoices.

The text below was extracted from a PDF. A rule-based parser already produced partial JSON.
Return ONLY a single JSON object (no markdown fences) merging and correcting the partial result.

Required keys:
- document_type, document_number, vendor, buyer, order_date, required_by, currency, terms
- line_items (array of: sku, description, qty, unit_price, line_total)
- subtotal, tax, shipping, total

Use null for unknown fields. Numbers must be JSON numbers.

PARTIAL JSON:
{json.dumps(partial, indent=2)}

PDF TEXT:
---
{text.strip()}
---
"""


def _strip_fences(raw: str) -> str:
    match = _FENCE_RE.search(raw)
    return match.group(1).strip() if match else raw.strip()


def _try_parse_json(raw: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _heuristic_repair(raw: str) -> str:
    text = _strip_fences(raw)
    text = re.sub(r",(\s*[}\]])", r"\1", text)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]
    return text


def parse_llm_json(
    raw: str,
    client: LLMClient,
    *,
    allow_repair: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Parse LLM output as JSON, optionally repairing once via the client."""
    cleaned = _strip_fences(raw)
    parsed = _try_parse_json(cleaned)
    if parsed is not None:
        return parsed, False

    repaired_locally = _heuristic_repair(raw)
    parsed = _try_parse_json(repaired_locally)
    if parsed is not None:
        return parsed, True

    if not allow_repair:
        return {}, True

    repair_prompt = REPAIR_PROMPT_TEMPLATE.format(broken=raw[:4000])
    repaired_raw = client.complete(repair_prompt)
    cleaned = _heuristic_repair(repaired_raw)
    parsed = _try_parse_json(cleaned)
    return (parsed if parsed is not None else {}), True


# --------------------------------------------------------------------------- #
# Normalization + validation
# --------------------------------------------------------------------------- #


def _coerce_number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        return _parse_money_token(value)
    return None


def _coerce_int(value: Any) -> int | None:
    num = _coerce_number(value)
    if num is None:
        return None
    return int(round(num))


def normalize_extraction(raw: dict[str, Any]) -> dict[str, Any]:
    """Coerce types and ensure a stable output schema."""
    out: dict[str, Any] = {}

    for key in HEADER_FIELD_KEYS:
        val = raw.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            out[key] = None
        else:
            out[key] = str(val).strip()

    items = raw.get("line_items")
    normalized_items: list[dict[str, Any]] = []
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            normalized_items.append(
                {
                    "sku": (
                        str(item["sku"]).strip()
                        if item.get("sku") not in (None, "")
                        else None
                    ),
                    "description": (
                        str(item["description"]).strip()
                        if item.get("description") not in (None, "")
                        else None
                    ),
                    "qty": _coerce_int(item.get("qty")),
                    "unit_price": _coerce_number(item.get("unit_price")),
                    "line_total": _coerce_number(item.get("line_total")),
                }
            )
    out["line_items"] = normalized_items

    for key in ("subtotal", "tax", "shipping", "total"):
        out[key] = _coerce_number(raw.get(key))

    return out


def validate_extraction(data: dict[str, Any]) -> dict[str, Any]:
    """Run arithmetic checks and return a validation summary."""
    issues: list[str] = []
    warnings: list[str] = []

    line_items = data.get("line_items") or []
    subtotal = data.get("subtotal")
    tax = data.get("tax")
    shipping = data.get("shipping")
    total = data.get("total")

    line_sum = 0.0
    line_sum_known = True
    for i, item in enumerate(line_items):
        qty = item.get("qty")
        unit_price = item.get("unit_price")
        line_total = item.get("line_total")
        if line_total is None:
            line_sum_known = False
            warnings.append(f"line_items[{i}].line_total is null")
            continue
        line_sum += line_total
        if qty is not None and unit_price is not None:
            expected = round(qty * unit_price, 2)
            if abs(expected - line_total) > TOTAL_TOLERANCE:
                warnings.append(
                    f"line_items[{i}]: qty*unit_price ({expected}) != line_total ({line_total})"
                )

    subtotal_ok: bool | None = None
    if subtotal is not None and line_sum_known:
        subtotal_ok = abs(line_sum - subtotal) <= TOTAL_TOLERANCE
        if not subtotal_ok:
            issues.append(
                f"line_items sum ({line_sum:.2f}) != subtotal ({subtotal:.2f})"
            )

    total_ok: bool | None = None
    if subtotal is not None and total is not None:
        components = [subtotal]
        if tax is not None:
            components.append(tax)
        if shipping is not None:
            components.append(shipping)
        expected_total = round(sum(components), 2)
        total_ok = abs(expected_total - total) <= TOTAL_TOLERANCE
        if not total_ok:
            issues.append(
                f"subtotal+tax+shipping ({expected_total:.2f}) != total ({total:.2f})"
            )

    required_present = sum(
        1
        for k in ("document_number", "vendor", "order_date", "currency", "total")
        if data.get(k) not in (None, "")
    )

    return {
        "line_items_sum": round(line_sum, 2) if line_sum_known else None,
        "subtotal_matches_lines": subtotal_ok,
        "total_adds_up": total_ok,
        "issues": issues,
        "warnings": warnings,
        "fields_present": required_present,
        "fields_expected": 5,
    }


def compute_confidence(data: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
    """Derive a simple confidence score from completeness and validation."""
    fields_score = validation["fields_present"] / validation["fields_expected"]
    checks_passed = 0
    checks_total = 0
    for key in ("subtotal_matches_lines", "total_adds_up"):
        val = validation.get(key)
        if val is not None:
            checks_total += 1
            if val:
                checks_passed += 1

    validation_score = checks_passed / checks_total if checks_total else 1.0
    overall = round(0.6 * fields_score + 0.4 * validation_score, 3)

    return {
        "overall": overall,
        "fields_score": round(fields_score, 3),
        "validation_score": round(validation_score, 3),
        "level": (
            "high" if overall >= 0.85 else "medium" if overall >= 0.6 else "low"
        ),
    }


def merge_extractions(rule_based: dict[str, Any], llm: dict[str, Any]) -> dict[str, Any]:
    """Prefer LLM values when present; fall back to rule-based."""
    merged: dict[str, Any] = {}
    all_keys = set(rule_based) | set(llm)
    for key in all_keys:
        llm_val = llm.get(key)
        rule_val = rule_based.get(key)
        if key == "line_items":
            merged[key] = llm_val if llm_val else rule_val
            continue
        if llm_val not in (None, "", []):
            merged[key] = llm_val
        else:
            merged[key] = rule_val
    return merged


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def default_client() -> LLMClient:
    """Return AnthropicClient when a key is set, otherwise StubClient."""
    if os.environ.get(ANTHROPIC_API_KEY_ENV):
        return AnthropicClient()
    return StubClient()


def extract_tables(
    text: str,
    client: LLMClient | None = None,
    *,
    use_llm: bool = True,
) -> dict[str, Any]:
    """Extract structured fields and line-item tables from PDF-extracted *text*.

    Runs a deterministic rule-based pass first, optionally refines via LLM,
    normalizes output, and attaches validation + confidence metadata.
    """
    if not text or not str(text).strip():
        empty = normalize_extraction({})
        validation = validate_extraction(empty)
        return {
            **empty,
            "confidence": compute_confidence(empty, validation),
            "validation": validation,
        }

    cleaned = clean_pdf_text(text)

    rule_fields = extract_header_fields(cleaned)
    rule_items = parse_line_items(cleaned)
    rule_totals = extract_totals(cleaned)

    rule_based: dict[str, Any] = {**rule_fields, "line_items": rule_items, **rule_totals}

    llm_payload: dict[str, Any] = {}
    if use_llm:
        llm = client if client is not None else default_client()
        try:
            prompt = build_refinement_prompt(cleaned, rule_based)
            raw_response = llm.complete(prompt)
            llm_payload, _repaired = parse_llm_json(raw_response, llm)
        except Exception:
            llm_payload = {}

    merged = merge_extractions(rule_based, llm_payload)
    normalized = normalize_extraction(merged)
    validation = validate_extraction(normalized)
    confidence = compute_confidence(normalized, validation)

    return {
        **normalized,
        "confidence": confidence,
        "validation": validation,
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(
            "usage: python pdf_table_extractor.py <document.txt>\n"
            f"       set {ANTHROPIC_API_KEY_ENV} to use Claude ({DEFAULT_MODEL}); "
            "otherwise StubClient is used.",
            file=sys.stderr,
        )
        return 2 if args else 0

    path = Path(args[0])
    if not path.exists():
        print(f"error: file not found: {path}", file=sys.stderr)
        return 2

    text = path.read_text(encoding="utf-8")
    result = extract_tables(text)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
