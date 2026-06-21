#!/usr/bin/env python3
"""AI lead-generation pipeline.

Reads a CSV of raw company/site leads, enriches and structures each row, generates
personalized outreach drafts via an LLM, and writes a leads-plus-drafts CSV.

Usage
-----
    export ANTHROPIC_API_KEY="DEMO-PLACEHOLDER"   # optional; falls back to StubClient
    python leadgen.py sample_leads.csv --output output/leads_with_drafts.csv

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
from urllib.parse import urlparse

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"
DEFAULT_MODEL = "claude-opus-4-8"

REQUIRED_INPUT_COLUMNS = (
    "lead_id",
    "company_name",
    "website",
    "raw_notes",
)

ENRICHED_COLUMNS = (
    "domain",
    "industry",
    "employee_band",
    "tech_signals",
    "priority_score",
)

OUTPUT_COLUMNS = (
    *REQUIRED_INPUT_COLUMNS,
    "contact_name",
    "contact_title",
    *ENRICHED_COLUMNS,
    "subject_line",
    "email_body",
    "linkedin_opener",
    "generation_status",
)

DEFAULT_PROMPT_TEMPLATE = """You are a B2B sales copywriter. Write concise, personalized cold outreach.

Lead ID: {lead_id}
Company: {company_name}
Website: {website}
Domain: {domain}
Industry: {industry}
Employee band: {employee_band}
Tech signals: {tech_signals}
Priority score: {priority_score}
Contact name: {contact_name}
Contact title: {contact_title}
Research notes:
{raw_notes}

Return ONLY valid JSON with exactly these keys:
- subject_line: email subject (max 80 chars)
- email_body: 3-4 sentence cold email body (max 480 chars)
- linkedin_opener: 1-2 sentence LinkedIn connection note (max 280 chars)

Reference the company's industry and tech signals. Do not invent facts beyond the notes.
"""


# --------------------------------------------------------------------------- #
# LLM client interface
# --------------------------------------------------------------------------- #


class LLMClient(ABC):
    """Pluggable LLM backend for outreach draft generation."""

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


# Deterministic stub payloads keyed by lead_id — offline-safe for tests and demos.
STUB_BY_LEAD: dict[str, dict[str, str]] = {
    "LEAD-001": {
        "subject_line": "Cutting dispatch time at Acme Logistics",
        "email_body": (
            "Hi Jordan — Acme Logistics' freight SaaS stack (React + PostgreSQL) "
            "suggests you're scaling route optimization fast. We help logistics teams "
            "automate lead enrichment and personalized outreach without adding headcount. "
            "Would a 15-minute walkthrough of our pipeline template be useful this week?"
        ),
        "linkedin_opener": (
            "Jordan — saw Acme is investing in freight SaaS and route optimization. "
            "We built an AI lead-gen pipeline for ops-heavy B2B teams; happy to share notes."
        ),
    },
    "LEAD-002": {
        "subject_line": "Patient intake automation for Brightpath Health",
        "email_body": (
            "Hi Dr. Chen — Brightpath's HIPAA-compliant patient portal and AWS-hosted "
            "stack point to growth-stage clinical workflows. We help health-tech teams "
            "turn inbound site traffic into structured, compliant outreach drafts. "
            "Open to a brief call on how similar clinics reduced manual follow-up?"
        ),
        "linkedin_opener": (
            "Dr. Chen — Brightpath's telehealth expansion caught my eye. "
            "We automate lead enrichment and draft outreach for regulated health-tech teams."
        ),
    },
    "LEAD-003": {
        "subject_line": "Personalized outreach at Nova Retail scale",
        "email_body": (
            "Hi Alex — Nova Retail's Shopify Plus migration and Klaviyo stack signal "
            "a DTC team ready for sharper outbound. We batch-enrich retailer leads and "
            "generate on-brand email plus LinkedIn drafts from site data. "
            "Worth comparing notes on your Q4 acquisition workflow?"
        ),
        "linkedin_opener": (
            "Alex — Nova's Shopify Plus + Klaviyo setup is a strong signal for "
            "personalized outbound. We ship AI lead-gen pipelines for retail growth teams."
        ),
    },
}


class StubClient(LLMClient):
    """Deterministic offline client for tests and demos without an API key."""

    def __init__(self, *, canned: dict[str, dict[str, str]] | None = None) -> None:
        self._canned = canned if canned is not None else STUB_BY_LEAD.copy()
        self.calls: list[str] = []

    def complete(self, prompt: str) -> str:
        self.calls.append(prompt)
        for lead_id, payload in self._canned.items():
            if lead_id in prompt:
                return json.dumps(payload)
        return json.dumps(
            {
                "subject_line": "",
                "email_body": "",
                "linkedin_opener": "",
            }
        )


# --------------------------------------------------------------------------- #
# Enrichment
# --------------------------------------------------------------------------- #

_INDUSTRY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("logistics", re.compile(r"\b(logistics|freight|dispatch|route optim)", re.I)),
    ("healthcare", re.compile(r"\b(health|clinic|patient|hipaa|telehealth)", re.I)),
    ("retail", re.compile(r"\b(retail|e-?commerce|shopify|dtc|merchandis)", re.I)),
    ("saas", re.compile(r"\b(saas|b2b software|subscription platform)", re.I)),
)

_EMPLOYEE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("201+", re.compile(r"\b(enterprise|201\+|500\+|global team)\b", re.I)),
    ("51-200", re.compile(r"\b(51-200|mid-market|series b)\b", re.I)),
    ("11-50", re.compile(r"\b(11-50|growth stage|series a)\b", re.I)),
    ("1-10", re.compile(r"\b(startup|seed|1-10|under 10)\b", re.I)),
)

_TECH_KEYWORDS = (
    "react",
    "postgresql",
    "aws",
    "shopify",
    "klaviyo",
    "python",
    "kubernetes",
    "salesforce",
    "hubspot",
    "stripe",
)


def extract_domain(website: str) -> str:
    """Normalize a website URL or bare domain to a lowercase host."""
    text = (website or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"https://{text}"
    parsed = urlparse(text)
    host = (parsed.netloc or parsed.path or "").lower()
    return host.removeprefix("www.")


def infer_industry(notes: str, company_name: str) -> str:
    """Guess industry from notes and company name."""
    haystack = f"{company_name} {notes}"
    for label, pattern in _INDUSTRY_RULES:
        if pattern.search(haystack):
            return label
    return "general"


def infer_employee_band(notes: str) -> str:
    """Extract an employee-size band from free-text notes."""
    for band, pattern in _EMPLOYEE_RULES:
        if pattern.search(notes):
            return band
    return "unknown"


def extract_tech_signals(notes: str) -> str:
    """Return semicolon-separated tech mentions found in notes."""
    lower = notes.lower()
    hits = [kw for kw in _TECH_KEYWORDS if kw in lower]
    return "; ".join(hits) if hits else "none detected"


def score_priority(
    *,
    industry: str,
    employee_band: str,
    tech_signals: str,
) -> int:
    """Simple deterministic priority score (0-100) for outreach ordering."""
    score = 40
    if industry != "general":
        score += 15
    if employee_band in {"11-50", "51-200"}:
        score += 20
    elif employee_band == "201+":
        score += 10
    signal_count = 0 if tech_signals == "none detected" else tech_signals.count(";") + 1
    score += min(signal_count * 5, 25)
    return min(score, 100)


def enrich_lead(row: dict[str, str]) -> dict[str, str]:
    """Parse and structure a raw lead row."""
    notes = row.get("raw_notes", "")
    company = row.get("company_name", "")
    domain = extract_domain(row.get("website", ""))
    industry = infer_industry(notes, company)
    employee_band = infer_employee_band(notes)
    tech_signals = extract_tech_signals(notes)
    priority = score_priority(
        industry=industry,
        employee_band=employee_band,
        tech_signals=tech_signals,
    )
    return {
        **row,
        "contact_name": (row.get("contact_name") or "").strip(),
        "contact_title": (row.get("contact_title") or "").strip(),
        "domain": domain,
        "industry": industry,
        "employee_band": employee_band,
        "tech_signals": tech_signals,
        "priority_score": str(priority),
    }


# --------------------------------------------------------------------------- #
# Prompt + parsing
# --------------------------------------------------------------------------- #


def build_outreach_prompt(lead: dict[str, str], template: str) -> str:
    """Fill *template* with enriched lead fields."""
    return template.format(
        lead_id=lead.get("lead_id", "").strip(),
        company_name=lead.get("company_name", "").strip(),
        website=lead.get("website", "").strip(),
        domain=lead.get("domain", "").strip(),
        industry=lead.get("industry", "").strip(),
        employee_band=lead.get("employee_band", "").strip(),
        tech_signals=lead.get("tech_signals", "").strip(),
        priority_score=lead.get("priority_score", "").strip(),
        contact_name=lead.get("contact_name", "").strip() or "there",
        contact_title=lead.get("contact_title", "").strip() or "team",
        raw_notes=lead.get("raw_notes", "").strip(),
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
            "Return ONLY corrected JSON with keys subject_line, email_body, "
            "linkedin_opener.\n\n"
            f"BROKEN TEXT:\n{raw}"
        )
        retry_raw = client.complete(repair_prompt)
        return parse_llm_json(retry_raw, client=None, allow_repair=False)

    return {}, True


def normalize_draft(raw: dict[str, Any]) -> dict[str, str]:
    """Coerce LLM output to trimmed strings with length caps."""
    return {
        "subject_line": str(raw.get("subject_line") or "").strip()[:80],
        "email_body": str(raw.get("email_body") or "").strip()[:480],
        "linkedin_opener": str(raw.get("linkedin_opener") or "").strip()[:280],
    }


def validate_draft(draft: dict[str, str]) -> tuple[str, list[str]]:
    """Return generation_status and a list of validation issues."""
    issues: list[str] = []
    if not draft["subject_line"]:
        issues.append("missing subject_line")
    if not draft["email_body"]:
        issues.append("missing email_body")
    if not draft["linkedin_opener"]:
        issues.append("missing linkedin_opener")
    status = "ok" if not issues else "error"
    return status, issues


# --------------------------------------------------------------------------- #
# CSV I/O
# --------------------------------------------------------------------------- #


def read_leads_csv(path: Path) -> list[dict[str, str]]:
    """Read lead rows; normalizes headers to lowercase."""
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
                    f"row {row.get('lead_id') or len(rows) + 1} missing columns: "
                    f"{', '.join(missing)}"
                )
            rows.append(row)
        return rows


def write_leads_csv(path: Path, rows: list[dict[str, str]]) -> None:
    """Write enriched leads with outreach drafts to *path*."""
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


def generate_outreach_draft(
    lead: dict[str, str],
    client: LLMClient,
    *,
    template: str = DEFAULT_PROMPT_TEMPLATE,
) -> dict[str, str]:
    """Generate outreach copy for a single enriched lead."""
    prompt = build_outreach_prompt(lead, template)
    try:
        raw_response = client.complete(prompt)
        parsed, _repaired = parse_llm_json(raw_response, client)
        draft = normalize_draft(parsed)
    except Exception:
        draft = normalize_draft({})

    status, _issues = validate_draft(draft)
    return {**draft, "generation_status": status}


def process_pipeline(
    input_path: Path,
    output_path: Path,
    *,
    client: LLMClient | None = None,
    template: str = DEFAULT_PROMPT_TEMPLATE,
) -> list[dict[str, str]]:
    """Read *input_path*, enrich leads, generate drafts, write *output_path*."""
    llm = client if client is not None else default_client()
    raw_leads = read_leads_csv(input_path)

    results: list[dict[str, str]] = []
    for raw in raw_leads:
        enriched = enrich_lead(raw)
        draft = generate_outreach_draft(enriched, llm, template=template)
        results.append({**enriched, **draft})

    write_leads_csv(output_path, results)
    return results


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Enrich B2B leads and generate personalized outreach drafts."
    )
    parser.add_argument("input_csv", type=Path, help="Input leads CSV")
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=Path("output/leads_with_drafts.csv"),
        help="Output CSV (default: output/leads_with_drafts.csv)",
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

    rows = process_pipeline(args.input_csv, args.output, template=template)
    ok = sum(1 for row in rows if row.get("generation_status") == "ok")
    print(
        f"wrote {len(rows)} leads to {args.output} ({ok} ok, {len(rows) - ok} error)",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
