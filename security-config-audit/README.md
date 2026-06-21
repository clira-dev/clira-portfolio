# Security Config Audit

**Catches the credential leak before it ships: scans a repo for AWS / Anthropic /
GitHub / Stripe tokens, PEM keys, and DB URLs with embedded passwords plus unsafe
defaults (DEBUG, disabled TLS, wildcard CORS), severity-rates each finding, and
redacts the matched secret in the report. Exits non-zero on any critical for CI.
`pytest` green offline, no API key.** This is the delivery template for the gig:
*"audit our repo/config for security issues before we ship."*

It scans a project directory for leaked secrets and common security
misconfigurations, then emits a structured findings report with severities and an
optional executive narrative via Claude.

---

## What it does

Given a directory tree (configs, env files, YAML, Python settings modules, key
material, etc.), the tool:

1. **Walks the tree safely** — skips caches, virtualenvs, `node_modules`, binaries,
   and oversized files.
2. **Detects leaked-secret patterns** — AWS key IDs, Anthropic/GitHub/Stripe
   tokens, PEM private keys, hard-coded API assignments, and database URLs with
   embedded passwords.
3. **Flags weak settings** — `DEBUG=True`, disabled TLS verification, wildcard
   CORS, insecure cookies, placeholder JWT secrets, and bind-all-interfaces.
4. **Assigns severities** — `critical`, `high`, `medium`, `low`, and `info` with
   remediation guidance per finding.
5. **Redacts snippets** — matched secrets are masked in the report (`AKIA***REDACTED`).
6. **Optional narrative** — `AnthropicClient` (Claude `claude-opus-4-8`) summarizes
   findings for stakeholders; `StubClient` provides a deterministic summary offline.

**Business value:** catch credential leaks and unsafe defaults before they reach
production — with an auditable JSON report suitable for tickets, PR comments, or
compliance handoffs.

---

## How to run

```bash
pip install -r requirements.txt

# Scan the bundled fixture directory
python audit.py sample_project --out output/sample_report.json

# Add executive summary (optional; uses Claude when ANTHROPIC_API_KEY is set)
export ANTHROPIC_API_KEY="sk-ant-..."
python audit.py sample_project --narrative --out output/sample_report.json
```

Without `ANTHROPIC_API_KEY`, `--narrative` uses `StubClient` (a reference
implementation) — reproducible offline and in CI.

### Run the tests (offline — no API key or network)

```bash
pip install -r requirements.txt
python -m pytest -q
```

---

## Acceptance / "done"

A run is considered correct when:

- `python -m pytest -q` passes offline using fixtures and `StubClient`.
- `python audit.py sample_project --out output/sample_report.json` writes valid JSON.
- Critical findings are reported for the bundled fake AWS key, API keys, Stripe
  key, and PEM material in `sample_project/`.
- No secrets are committed as real credentials; live keys are read from
  `ANTHROPIC_API_KEY` only.

The committed `output/sample_report.json` is the exact result of scanning
`sample_project/` with a fixed timestamp.

---

## Project layout

```
security-config-audit/
├── audit.py                 # scanner + CLI + optional LLM narrative
├── requirements.txt         # anthropic + pytest
├── sample_project/          # fixture tree with intentional misconfigurations
│   ├── .env
│   ├── config.py
│   ├── settings.yaml
│   └── keys/deploy.pem
├── test_audit.py            # offline pytest suite
├── output/
│   └── sample_report.json   # committed demo report
└── README.md
```

---

## Architecture notes

- **Rule engine** — compiled regex rules with stable IDs, categories, and
  remediation text; easy to extend without external services.
- **`StubClient`** — a reference implementation that produces a deterministic
  narrative for a local run and CI; never calls the network.
- **Safe output** — snippets redact matched secret material; the CLI never prints
  environment variable values.
- **Exit code** — returns `1` when any `critical` finding exists (CI-friendly).

---

## Sample input → output

**Input** (`sample_project/`): a miniature app tree with a committed `.env`, weak
`config.py`, permissive YAML, and a PEM private key.

**Output** (`output/sample_report.json`): JSON report listing each finding with
severity, file/line, redacted snippet, and recommendation.

---

Built by [clira](https://clira.dev) — secret-and-misconfig scanning that fails the build on a critical.
