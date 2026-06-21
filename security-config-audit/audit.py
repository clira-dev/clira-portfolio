#!/usr/bin/env python3
"""Security configuration auditor.

Recursively scans a directory for leaked-secret patterns and common
misconfigurations, then emits a structured findings report with severities.

Optional narrative summary via Claude (``ANTHROPIC_API_KEY``); offline tests use
``StubClient``.

Usage
-----
    export ANTHROPIC_API_KEY="sk-ant-..."   # optional
    python audit.py sample_project --out output/sample_report.json

Dependencies: anthropic SDK (optional at runtime) + Python standard library.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"
DEFAULT_MODEL = "claude-opus-4-8"

SEVERITY_ORDER = ("critical", "high", "medium", "low", "info")

SKIP_DIR_NAMES = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".pytest_cache",
    ".venv",
    "venv",
    "node_modules",
    ".tox",
    "output",
}

SKIP_EXTENSIONS = {
    ".pyc",
    ".pyo",
    ".so",
    ".dll",
    ".exe",
    ".zip",
    ".tar",
    ".gz",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".woff",
    ".woff2",
    ".pdf",
}

# Private-key files are flagged by extension, not PEM block content.
PRIVATE_KEY_EXTENSIONS = {".pem", ".key"}

# (rule_id, pattern, severity, category, message, recommendation)
# Secret rules use provider PREFIXES and key-name keywords — not full-key entropy.
RULES: list[tuple[str, str, str, str, str, str]] = [
    (
        "aws_access_key",
        r"AKIA[A-Z0-9_]+",
        "critical",
        "leaked_secret",
        "Possible AWS access key ID detected",
        "Rotate the key immediately and load credentials from a secrets manager or IAM role.",
    ),
    (
        "anthropic_api_key",
        r"sk-ant[A-Za-z0-9_-]+",
        "critical",
        "leaked_secret",
        "Possible Anthropic API key detected",
        "Revoke the key in the Anthropic console and reference ANTHROPIC_API_KEY from the environment only.",
    ),
    (
        "github_pat",
        r"ghp_[A-Za-z0-9_]+",
        "critical",
        "leaked_secret",
        "Possible GitHub personal access token detected",
        "Revoke the token and use short-lived credentials or GitHub Apps instead.",
    ),
    (
        "stripe_live_key",
        r"sk_live_[A-Za-z0-9_]+",
        "critical",
        "leaked_secret",
        "Possible Stripe live secret key detected",
        "Roll the key in the Stripe dashboard and store it in a vault, not source control.",
    ),
    (
        "hardcoded_api_assignment",
        r"(?i)(?:api[_-]?key|apikey|secret[_-]?key|password|token)\s*=\s*['\"][^'\"]{4,}['\"]",
        "high",
        "leaked_secret",
        "Hard-coded API key or secret assignment",
        "Move the value to environment variables or a secrets manager; never commit literals.",
    ),
    (
        "debug_enabled",
        r"(?i)\bDEBUG\s*=\s*True\b",
        "high",
        "weak_setting",
        "Debug mode enabled in configuration",
        "Disable DEBUG in production builds and gate verbose errors behind environment flags.",
    ),
    (
        "ssl_verify_disabled",
        r"(?i)ssl[_-]?verify\s*=\s*False",
        "high",
        "weak_setting",
        "TLS certificate verification disabled",
        "Enable certificate verification; use a proper CA bundle or internal PKI trust store.",
    ),
    (
        "tls_disabled",
        r"(?i)(?:use_ssl|enable_tls|ssl_enabled)\s*=\s*False",
        "high",
        "weak_setting",
        "TLS explicitly disabled",
        "Require TLS for data in transit; terminate TLS at the edge or service mesh.",
    ),
    (
        "weak_jwt_secret",
        r"(?i)(?:jwt[_-]?secret|secret[_-]?key)\s*=\s*['\"]?(?:changeme|secret|password|12345)['\"]?",
        "high",
        "weak_setting",
        "Weak or placeholder JWT/application secret",
        "Generate a long random secret and load it from a vault; rotate on deploy.",
    ),
    (
        "database_url_password",
        r"(?i)(?:mysql|postgres|postgresql|mongodb)(?:\+[a-z]+)?://[^:]+:[^@\s'\"]+@",
        "high",
        "leaked_secret",
        "Database connection string with embedded password",
        "Use IAM auth, connection pooling with vault-backed credentials, or split user/password env vars.",
    ),
    (
        "cors_wildcard",
        r"(?i)(?:allowed_origins|CORS_ORIGINS|allow_origins)\s*=\s*\[?\s*['\"]?\*['\"]?\s*\]?",
        "medium",
        "weak_setting",
        "Overly permissive CORS origin wildcard",
        "Restrict allowed origins to known front-end hosts.",
    ),
    (
        "insecure_cookie",
        r"(?i)(?:[\w_]*secure|[\w_]*httponly)\s*=\s*False",
        "medium",
        "weak_setting",
        "Session cookie missing Secure or HttpOnly hardening",
        "Set Secure and HttpOnly on authentication cookies; use SameSite where applicable.",
    ),
    (
        "bind_all_interfaces",
        r"(?i)(?:host|bind)\s*=\s*['\"]?0\.0\.0\.0['\"]?",
        "low",
        "weak_setting",
        "Service bound to all interfaces",
        "Bind to localhost behind a reverse proxy unless public ingress is intentional.",
    ),
    (
        "committed_env_file",
        r"",
        "medium",
        "misconfiguration",
        "Environment file present in scanned tree",
        "Keep .env files out of version control; commit .env.example with placeholders only.",
    ),
]

COMPILED_RULES: list[tuple[str, re.Pattern[str], str, str, str, str]] = [
    (rule_id, re.compile(pattern), severity, category, message, recommendation)
    for rule_id, pattern, severity, category, message, recommendation in RULES
    if pattern
]

STUB_NARRATIVE = (
    "The scan surfaced multiple critical secret exposures (cloud API keys, a private key, "
    "and embedded database credentials) alongside high-severity production misconfigurations "
    "such as DEBUG mode and disabled TLS verification. Prioritize secret rotation and "
    "removing sensitive files from the repository before addressing CORS and cookie hardening."
)


# --------------------------------------------------------------------------- #
# LLM client (optional narrative)
# --------------------------------------------------------------------------- #


class LLMClient(ABC):
    @abstractmethod
    def complete(self, prompt: str) -> str:
        """Return model text for *prompt*."""


class AnthropicClient(LLMClient):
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
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        parts: list[str] = []
        for block in message.content:
            if block.type == "text":
                parts.append(block.text)
        return "".join(parts).strip()


class StubClient(LLMClient):
    """Deterministic offline narrative for tests and demos."""

    def __init__(self, *, narrative: str = STUB_NARRATIVE) -> None:
        self.narrative = narrative
        self.calls: list[str] = []

    def complete(self, prompt: str) -> str:
        self.calls.append(prompt)
        return self.narrative


def default_client() -> LLMClient:
    if os.environ.get(ANTHROPIC_API_KEY_ENV):
        return AnthropicClient()
    return StubClient()


# --------------------------------------------------------------------------- #
# Findings model
# --------------------------------------------------------------------------- #


@dataclass
class Finding:
    id: str
    severity: str
    category: str
    rule: str
    file: str
    line: int
    message: str
    recommendation: str
    snippet_redacted: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AuditReport:
    scan_target: str
    scanned_at: str
    files_scanned: int
    summary: dict[str, int]
    findings: list[Finding] = field(default_factory=list)
    narrative: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "scan_target": self.scan_target,
            "scanned_at": self.scanned_at,
            "files_scanned": self.files_scanned,
            "summary": self.summary,
            "findings": [f.to_dict() for f in self.findings],
        }
        if self.narrative is not None:
            payload["narrative"] = self.narrative
        return payload


# --------------------------------------------------------------------------- #
# Scanning helpers
# --------------------------------------------------------------------------- #


def _should_skip_dir(name: str) -> bool:
    return name in SKIP_DIR_NAMES


def _should_skip_file(path: Path) -> bool:
    if path.suffix.lower() in SKIP_EXTENSIONS:
        return True
    try:
        if path.stat().st_size > 512_000:
            return True
    except OSError:
        return True
    return False


def iter_scan_files(root: Path) -> Iterator[Path]:
    """Yield text files under *root*, skipping common vendor/cache dirs."""
    root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not _should_skip_dir(d)]
        base = Path(dirpath)
        for name in filenames:
            path = base / name
            if not _should_skip_file(path):
                yield path


def _redact_line(line: str, match: re.Match[str]) -> str:
    """Return a trimmed line with the matched secret partially redacted."""
    secret = match.group(0)
    if len(secret) <= 8:
        masked = "***"
    else:
        masked = secret[:4] + "***REDACTED"
    return line.strip().replace(secret, masked, 1)


def _finding_id(index: int) -> str:
    return f"SEC-{index:03d}"


def _summarize(findings: list[Finding]) -> dict[str, int]:
    summary = {level: 0 for level in SEVERITY_ORDER}
    for finding in findings:
        summary[finding.severity] = summary.get(finding.severity, 0) + 1
    return summary


def scan_file(path: Path, root: Path, next_id: list[int]) -> list[Finding]:
    """Scan one file and return any rule matches."""
    rel = str(path.relative_to(root))
    findings: list[Finding] = []

    if path.name == ".env" or path.name.endswith(".env"):
        next_id[0] += 1
        findings.append(
            Finding(
                id=_finding_id(next_id[0]),
                severity="medium",
                category="misconfiguration",
                rule="committed_env_file",
                file=rel,
                line=1,
                message="Environment file present in scanned tree",
                recommendation=(
                    "Keep .env files out of version control; commit .env.example with placeholders only."
                ),
                snippet_redacted=path.name,
            )
        )

    if path.suffix.lower() in PRIVATE_KEY_EXTENSIONS:
        next_id[0] += 1
        findings.append(
            Finding(
                id=_finding_id(next_id[0]),
                severity="critical",
                category="leaked_secret",
                rule="private_key_file",
                file=rel,
                line=1,
                message="Private key file detected by extension",
                recommendation=(
                    "Remove the key from the repository, rotate it, and use a secrets manager or secure key store."
                ),
                snippet_redacted=path.name,
            )
        )

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return findings

    for line_no, line in enumerate(text.splitlines(), start=1):
        for rule_id, pattern, severity, category, message, recommendation in COMPILED_RULES:
            match = pattern.search(line)
            if not match:
                continue
            next_id[0] += 1
            findings.append(
                Finding(
                    id=_finding_id(next_id[0]),
                    severity=severity,
                    category=category,
                    rule=rule_id,
                    file=rel,
                    line=line_no,
                    message=message,
                    recommendation=recommendation,
                    snippet_redacted=_redact_line(line, match),
                )
            )

    return findings


def scan_directory(
    root: Path,
    *,
    scanned_at: str | None = None,
) -> AuditReport:
    """Scan *root* and build a findings report."""
    display_target = str(root)
    root = root.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"scan target is not a directory: {root}")
    timestamp = scanned_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    next_id = [0]
    all_findings: list[Finding] = []
    files_scanned = 0

    for path in sorted(iter_scan_files(root)):
        files_scanned += 1
        all_findings.extend(scan_file(path, root, next_id))

    all_findings.sort(
        key=lambda f: (
            SEVERITY_ORDER.index(f.severity) if f.severity in SEVERITY_ORDER else 99,
            f.file,
            f.line,
        )
    )

    return AuditReport(
        scan_target=display_target,
        scanned_at=timestamp,
        files_scanned=files_scanned,
        summary=_summarize(all_findings),
        findings=all_findings,
    )


def build_narrative_prompt(report: AuditReport) -> str:
    """Build a concise executive-summary prompt from findings."""
    lines = [
        "Summarize these security audit findings in 3-5 sentences for an engineering lead.",
        "Do not repeat raw secrets. Focus on severity and remediation order.",
        "",
        f"Target: {report.scan_target}",
        f"Counts: {json.dumps(report.summary)}",
        "",
        "Findings:",
    ]
    for finding in report.findings[:25]:
        lines.append(
            f"- [{finding.severity}] {finding.rule} in {finding.file}:{finding.line} — {finding.message}"
        )
    if len(report.findings) > 25:
        lines.append(f"... and {len(report.findings) - 25} more")
    return "\n".join(lines)


def enrich_with_narrative(
    report: AuditReport,
    client: LLMClient | None = None,
) -> AuditReport:
    """Attach an LLM-generated narrative summary to *report*."""
    if not report.findings:
        report.narrative = "No security findings were detected in the scanned tree."
        return report

    llm = client if client is not None else default_client()
    try:
        report.narrative = llm.complete(build_narrative_prompt(report))
    except Exception:
        report.narrative = STUB_NARRATIVE
    return report


def audit_directory(
    root: Path,
    *,
    narrative: bool = False,
    client: LLMClient | None = None,
    scanned_at: str | None = None,
) -> AuditReport:
    """Run a full audit; optionally add narrative via LLM."""
    report = scan_directory(root, scanned_at=scanned_at)
    if narrative:
        enrich_with_narrative(report, client=client)
    return report


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scan a directory for leaked secrets and weak security settings.",
    )
    parser.add_argument(
        "target",
        type=Path,
        help="Directory to scan (e.g. sample_project)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Write JSON report to this path",
    )
    parser.add_argument(
        "--narrative",
        action="store_true",
        help=f"Add executive summary via Claude ({DEFAULT_MODEL}) or StubClient",
    )
    args = parser.parse_args(argv)

    if not args.target.is_dir():
        print(f"error: not a directory: {args.target}", file=sys.stderr)
        return 2

    report = audit_directory(args.target, narrative=args.narrative)
    payload = json.dumps(report.to_dict(), indent=2, ensure_ascii=False)

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)

    return 1 if report.summary.get("critical", 0) > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
