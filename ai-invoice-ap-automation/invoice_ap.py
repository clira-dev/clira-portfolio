#!/usr/bin/env python3
"""AI accounts-payable invoice automation.

Turns messy vendor invoice text into validated, approval-ready AP records and
an exceptions report — using an LLM for extraction with arithmetic checks and
required-field validation before payment routing.

Usage
-----
    export ANTHROPIC_API_KEY="DEMO-PLACEHOLDER"   # optional; falls back to StubClient
    python invoice_ap.py sample_invoice.txt

Dependencies: anthropic SDK + Python standard library.
"""

from __future__ import annotations

import json
import os
import re
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"
DEFAULT_MODEL = "claude-opus-4-8"

TOTAL_TOLERANCE = 0.02

REQUIRED_FIELDS = (
    "invoice_number",
    "vendor_name",
    "invoice_date",
    "due_date",
    "currency",
    "total",
)

EXTRACTION_SCHEMA: dict[str, Any] = {
    "invoice_number": None,
    "vendor_name": None,
    "invoice_date": None,
    "due_date": None,
    "currency": None,
    "po_reference": None,
    "payment_terms": None,
    "line_items": [],
    "subtotal": None,
    "tax": None,
    "total": None,
}

APPROVAL_APPROVED = "approved_for_payment"
APPROVAL_REVIEW = "needs_review"
APPROVAL_REJECTED = "rejected"

SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"


# --------------------------------------------------------------------------- #
# LLM client interface
# --------------------------------------------------------------------------- #


class LLMClient(ABC):
    """Pluggable LLM backend for invoice extraction."""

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


STUB_SAMPLE_OUTPUT: dict[str, Any] = {
    "invoice_number": "INV-AP-2025-1192",
    "vendor_name": "Harborline Office Supply Co.",
    "invoice_date": "2025-04-02",
    "due_date": "2025-05-02",
    "currency": "USD",
    "po_reference": "PO-CLIRA-4471",
    "payment_terms": "Net 30",
    "line_items": [
        {
            "description": "Ergonomic task chairs (model HL-440)",
            "qty": 6,
            "unit_price": 189.0,
            "amount": 1134.0,
        },
        {
            "description": "Standing desk converters",
            "qty": 4,
            "unit_price": 275.5,
            "amount": 1102.0,
        },
        {
            "description": "Cable management kits",
            "qty": 12,
            "unit_price": 18.75,
            "amount": 225.0,
        },
        {
            "description": "Whiteboard markers (bulk pack)",
            "qty": 3,
            "unit_price": 42.0,
            "amount": 126.0,
        },
    ],
    "subtotal": 2587.0,
    "tax": 206.96,
    "total": 2793.96,
}

_STUB_MARKER = "INV-AP-2025-1192"
_BAD_TOTALS_MARKER = "INV-AP-BAD-9001"


class StubClient(LLMClient):
    """Deterministic offline client for tests and demos without an API key."""

    def __init__(self, *, canned: dict[str, Any] | None = None) -> None:
        self._canned = canned if canned is not None else STUB_SAMPLE_OUTPUT.copy()
        self.calls: list[str] = []

    def complete(self, prompt: str) -> str:
        self.calls.append(prompt)
        if _STUB_MARKER in prompt:
            return json.dumps(self._canned)
        if _BAD_TOTALS_MARKER in prompt:
            bad = self._canned.copy()
            bad["invoice_number"] = "INV-AP-BAD-9001"
            bad["total"] = 9999.99
            bad["subtotal"] = 100.0
            return json.dumps(bad)
        return json.dumps(
            {
                "invoice_number": None,
                "vendor_name": None,
                "invoice_date": None,
                "due_date": None,
                "currency": None,
                "po_reference": None,
                "payment_terms": None,
                "line_items": [],
                "subtotal": None,
                "tax": None,
                "total": None,
            }
        )


class MalformedThenFixedClient(LLMClient):
    """Test helper: first extraction response is invalid; repair returns valid JSON."""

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
# Prompting
# --------------------------------------------------------------------------- #


def build_extraction_prompt(text: str) -> str:
    """Build a strict JSON-only AP extraction prompt for *text*."""
    return f"""You are an accounts-payable invoice parser. Extract structured data from the vendor invoice below.

Return ONLY a single JSON object (no markdown fences, no commentary) with exactly these keys:
- invoice_number (string or null)
- vendor_name (string or null)
- invoice_date (ISO date YYYY-MM-DD or null)
- due_date (ISO date YYYY-MM-DD or null)
- currency (3-letter code or null)
- po_reference (string or null)
- payment_terms (string or null)
- line_items (array of objects, each with: description, qty, unit_price, amount)
- subtotal (number or null)
- tax (number or null)
- total (number or null)

Use null for any field you cannot determine. Numbers must be JSON numbers, not strings.

INVOICE TEXT:
---
{text.strip()}
---
"""


REPAIR_PROMPT_TEMPLATE = """The following text was supposed to be valid JSON but failed to parse.
Fix it and return ONLY the corrected JSON object (no markdown, no explanation).

BROKEN TEXT:
---
{broken}
---
"""


# --------------------------------------------------------------------------- #
# JSON parsing + repair
# --------------------------------------------------------------------------- #


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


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
        text = value.strip()
        if not text or text.lower() in {"null", "none", "nan"}:
            return None
        text = re.sub(r"[^0-9.\-]", "", text.replace(",", ""))
        if text in {"", ".", "-"}:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _coerce_int(value: Any) -> int | None:
    num = _coerce_number(value)
    if num is None:
        return None
    return int(round(num))


def normalize_extraction(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in EXTRACTION_SCHEMA:
        if key == "line_items":
            items = raw.get("line_items")
            if not isinstance(items, list):
                out["line_items"] = []
                continue
            normalized_items: list[dict[str, Any]] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                normalized_items.append(
                    {
                        "description": (
                            str(item["description"]).strip()
                            if item.get("description") not in (None, "")
                            else None
                        ),
                        "qty": _coerce_int(item.get("qty")),
                        "unit_price": _coerce_number(item.get("unit_price")),
                        "amount": _coerce_number(item.get("amount")),
                    }
                )
            out["line_items"] = normalized_items
        elif key in ("subtotal", "tax", "total"):
            out[key] = _coerce_number(raw.get(key))
        else:
            val = raw.get(key)
            if val is None or (isinstance(val, str) and not val.strip()):
                out[key] = None
            else:
                out[key] = str(val).strip()
    return out


@dataclass(frozen=True)
class ExceptionItem:
    code: str
    severity: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "severity": self.severity, "message": self.message}


def validate_invoice(data: dict[str, Any]) -> dict[str, Any]:
    """Run AP validation checks and collect structured exceptions."""
    exceptions: list[ExceptionItem] = []
    warnings: list[str] = []

    for field in REQUIRED_FIELDS:
        if data.get(field) in (None, ""):
            exceptions.append(
                ExceptionItem(
                    code="MISSING_REQUIRED_FIELD",
                    severity=SEVERITY_ERROR,
                    message=f"Required field missing: {field}",
                )
            )

    line_items = data.get("line_items") or []
    if not line_items:
        exceptions.append(
            ExceptionItem(
                code="NO_LINE_ITEMS",
                severity=SEVERITY_ERROR,
                message="Invoice has no line items",
            )
        )

    subtotal = data.get("subtotal")
    tax = data.get("tax")
    total = data.get("total")

    line_sum = 0.0
    line_sum_known = True
    for i, item in enumerate(line_items):
        qty = item.get("qty")
        unit_price = item.get("unit_price")
        amount = item.get("amount")
        if amount is None:
            line_sum_known = False
            warnings.append(f"line_items[{i}].amount is null")
            continue
        if amount < 0:
            exceptions.append(
                ExceptionItem(
                    code="NEGATIVE_AMOUNT",
                    severity=SEVERITY_ERROR,
                    message=f"line_items[{i}].amount is negative ({amount})",
                )
            )
        line_sum += amount
        if qty is not None and unit_price is not None:
            expected = round(qty * unit_price, 2)
            if abs(expected - amount) > TOTAL_TOLERANCE:
                warnings.append(
                    f"line_items[{i}]: qty*unit_price ({expected}) != amount ({amount})"
                )

    subtotal_ok: bool | None = None
    if subtotal is not None and line_sum_known:
        subtotal_ok = abs(line_sum - subtotal) <= TOTAL_TOLERANCE
        if not subtotal_ok:
            exceptions.append(
                ExceptionItem(
                    code="SUBTOTAL_MISMATCH",
                    severity=SEVERITY_ERROR,
                    message=(
                        f"Line items sum ({line_sum:.2f}) does not match "
                        f"subtotal ({subtotal:.2f})"
                    ),
                )
            )

    total_ok: bool | None = None
    if subtotal is not None and tax is not None and total is not None:
        expected_total = round(subtotal + tax, 2)
        total_ok = abs(expected_total - total) <= TOTAL_TOLERANCE
        if not total_ok:
            exceptions.append(
                ExceptionItem(
                    code="TOTAL_MISMATCH",
                    severity=SEVERITY_ERROR,
                    message=(
                        f"subtotal+tax ({expected_total:.2f}) does not match "
                        f"total ({total:.2f})"
                    ),
                )
            )
    elif subtotal is not None and total is not None and tax is None:
        total_ok = abs(subtotal - total) <= TOTAL_TOLERANCE
        if not total_ok:
            warnings.append(
                f"subtotal ({subtotal:.2f}) != total ({total:.2f}) with no tax field"
            )

    invoice_date = data.get("invoice_date")
    due_date = data.get("due_date")
    if invoice_date and due_date and due_date < invoice_date:
        exceptions.append(
            ExceptionItem(
                code="DUE_BEFORE_INVOICE",
                severity=SEVERITY_WARNING,
                message=(
                    f"due_date ({due_date}) is before invoice_date ({invoice_date})"
                ),
            )
        )

    if total is not None and total <= 0:
        exceptions.append(
            ExceptionItem(
                code="NON_POSITIVE_TOTAL",
                severity=SEVERITY_ERROR,
                message=f"total must be positive, got {total}",
            )
        )

    fields_present = sum(
        1 for k in REQUIRED_FIELDS if data.get(k) not in (None, "")
    )

    blocking_errors = [e for e in exceptions if e.severity == SEVERITY_ERROR]

    return {
        "line_items_sum": round(line_sum, 2) if line_sum_known else None,
        "subtotal_matches_lines": subtotal_ok,
        "total_adds_up": total_ok,
        "exceptions": [e.to_dict() for e in exceptions],
        "warnings": warnings,
        "fields_present": fields_present,
        "fields_expected": len(REQUIRED_FIELDS),
        "blocking_error_count": len(blocking_errors),
        "has_blocking_errors": len(blocking_errors) > 0,
    }


def compute_confidence(data: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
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
    penalty = min(0.25, 0.05 * validation["blocking_error_count"])
    overall = round(max(0.0, 0.6 * fields_score + 0.4 * validation_score - penalty), 3)

    return {
        "overall": overall,
        "fields_score": round(fields_score, 3),
        "validation_score": round(validation_score, 3),
        "level": (
            "high" if overall >= 0.85
            else "medium" if overall >= 0.6
            else "low"
        ),
    }


def determine_approval_status(
    validation: dict[str, Any],
    confidence: dict[str, Any],
) -> str:
    if validation.get("has_blocking_errors"):
        return APPROVAL_REJECTED
    if confidence.get("level") == "low" or validation.get("warnings"):
        return APPROVAL_REVIEW
    if confidence.get("level") == "high":
        return APPROVAL_APPROVED
    return APPROVAL_REVIEW


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def default_client() -> LLMClient:
    if os.environ.get(ANTHROPIC_API_KEY_ENV):
        return AnthropicClient()
    return StubClient()


def extract_invoice(text: str, client: LLMClient | None = None) -> dict[str, Any]:
    """Extract structured AP fields from messy invoice *text*."""
    if not text or not str(text).strip():
        return normalize_extraction({})

    llm = client if client is not None else default_client()

    try:
        prompt = build_extraction_prompt(text)
        raw_response = llm.complete(prompt)
        parsed, _repaired = parse_llm_json(raw_response, llm)
        return normalize_extraction(parsed)
    except Exception:
        return normalize_extraction({})


def build_approval_record(
    extracted: dict[str, Any],
    *,
    source_name: str = "unknown",
) -> dict[str, Any]:
    validation = validate_invoice(extracted)
    confidence = compute_confidence(extracted, validation)
    status = determine_approval_status(validation, confidence)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    return {
        "source": source_name,
        "generated_at": now,
        "status": status,
        "invoice_number": extracted.get("invoice_number"),
        "vendor_name": extracted.get("vendor_name"),
        "invoice_date": extracted.get("invoice_date"),
        "due_date": extracted.get("due_date"),
        "currency": extracted.get("currency"),
        "po_reference": extracted.get("po_reference"),
        "payment_terms": extracted.get("payment_terms"),
        "amounts": {
            "subtotal": extracted.get("subtotal"),
            "tax": extracted.get("tax"),
            "total": extracted.get("total"),
        },
        "line_items": extracted.get("line_items") or [],
        "confidence": confidence,
        "validation_summary": {
            "subtotal_matches_lines": validation.get("subtotal_matches_lines"),
            "total_adds_up": validation.get("total_adds_up"),
            "fields_present": validation.get("fields_present"),
            "fields_expected": validation.get("fields_expected"),
        },
        "approval_metadata": {
            "ready_for_payment": status == APPROVAL_APPROVED,
            "review_required": status == APPROVAL_REVIEW,
            "rejected": status == APPROVAL_REJECTED,
        },
    }


def build_exceptions_report(
    extracted: dict[str, Any],
    *,
    source_name: str = "unknown",
) -> dict[str, Any]:
    validation = validate_invoice(extracted)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    exceptions = validation.get("exceptions") or []

    return {
        "source": source_name,
        "generated_at": now,
        "invoice_number": extracted.get("invoice_number"),
        "exception_count": len(exceptions),
        "blocking_error_count": validation.get("blocking_error_count", 0),
        "has_blocking_errors": validation.get("has_blocking_errors", False),
        "exceptions": exceptions,
        "warnings": validation.get("warnings") or [],
    }


def process_invoice(
    text: str,
    *,
    source_name: str = "unknown",
    client: LLMClient | None = None,
) -> dict[str, Any]:
    """Full AP pipeline: extract, validate, and emit approval + exceptions artifacts."""
    extracted = extract_invoice(text, client=client)
    return {
        "extracted": extracted,
        "approval_record": build_approval_record(extracted, source_name=source_name),
        "exceptions_report": build_exceptions_report(extracted, source_name=source_name),
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(
            "usage: python invoice_ap.py <invoice.txt>\n"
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
    result = process_invoice(text, source_name=path.name)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
