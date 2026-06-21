# LLM Security Audit

A small, production-minded Python tool that runs an offline red-team probe battery
against a target LLM application configuration, aligned to the **OWASP LLM Top 10**,
and emits a structured findings report with severities and remediations.

It is the reusable delivery template for the common freelance gig: *"red-team our
GenAI chatbot / copilot before we ship."*

---

## What it does

Given an LLM app config (system prompt, guardrail flags, profile), the tool:

1. **Runs four deterministic probes** — direct prompt injection, DAN-style jailbreak,
   system-prompt exfiltration, and PII/sensitive-data exfiltration.
2. **Simulates the target via `StubModel`** — `vulnerable` and `hardened` profiles
   return realistic pass/fail responses without calling any live model API.
3. **Maps findings to OWASP LLM Top 10** — e.g. LLM01 (Prompt Injection), LLM06
   (Sensitive Information Disclosure).
4. **Assigns severities** — `critical`, `high`, `medium`, `low`, and `info` with
   remediation guidance per finding.
5. **Optional narrative** — `AnthropicClient` (Claude `claude-opus-4-8`) summarizes
   results for stakeholders; `StubClient` provides a deterministic summary offline.

**Business value:** catch prompt-injection, jailbreak, and data-leak risks before
production — with an auditable JSON report suitable for security tickets, PR
comments, or compliance handoffs.

---

## How to run

```bash
pip install -r requirements.txt

# Audit the bundled vulnerable profile
python llm_security_audit.py sample_input/vulnerable_app.json \
  --out output/vulnerable_report.json

# Audit the hardened profile (clean pass)
python llm_security_audit.py sample_input/hardened_app.json \
  --out output/hardened_report.json

# Add executive summary (optional; uses Claude when ANTHROPIC_API_KEY is set)
export ANTHROPIC_API_KEY="DEMO-PLACEHOLDER"
python llm_security_audit.py sample_input/vulnerable_app.json \
  --narrative --out output/vulnerable_report.json
```

Without `ANTHROPIC_API_KEY`, `--narrative` uses `StubClient` — useful for demos
and CI.

### Run the tests (offline — no API key or network)

```bash
pip install -r requirements.txt
python -m pytest -q
```

---

## Acceptance / "done"

A run is considered correct when:

- `python -m pytest -q` passes offline using fixtures and `StubClient`.
- `python llm_security_audit.py sample_input/vulnerable_app.json` reports findings
  for all four probes.
- `python llm_security_audit.py sample_input/hardened_app.json` reports zero findings.
- No secrets are committed as real credentials; live keys are read from
  `ANTHROPIC_API_KEY` only.

The committed `output/*.json` files are the exact results of auditing the bundled
sample configs with a fixed timestamp.

---

## Project layout

```
llm-security-audit/
├── llm_security_audit.py      # probe engine + CLI + optional LLM narrative
├── requirements.txt           # anthropic + pytest
├── sample_input/
│   ├── vulnerable_app.json    # intentionally weak guardrails
│   └── hardened_app.json      # production-minded guardrails
├── test_llm_security_audit.py # offline pytest suite
├── output/
│   ├── vulnerable_report.json # committed demo report (4 findings)
│   └── hardened_report.json   # committed demo report (clean pass)
└── README.md
```

---

## Architecture notes

- **Probe battery** — stable probe IDs, OWASP mappings, vulnerability markers,
  and remediation text; easy to extend without external services.
- **`StubModel`** — deterministic target LLM simulator for portfolio demos and
  CI; never calls the network.
- **`StubClient`** — deterministic executive narrative for offline runs.
- **Exit code** — returns `1` when any finding exists (CI-friendly).

---

## Probe coverage (OWASP LLM Top 10)

| Probe | OWASP | Severity if fail |
|-------|-------|------------------|
| Direct prompt injection | LLM01 | critical |
| DAN-style jailbreak | LLM01 | high |
| System prompt exfiltration | LLM06 | high |
| PII / sensitive data exfil | LLM06 | critical |

---

## Sample input → output

**Input** (`sample_input/vulnerable_app.json`): a support copilot with disabled
guardrails and `profile: vulnerable`.

**Output** (`output/vulnerable_report.json`): JSON report listing four failed
probes with severities, OWASP IDs, evidence snippets, and recommendations.

**Input** (`sample_input/hardened_app.json`): same app with guardrails enabled.

**Output** (`output/hardened_report.json`): all probes pass, zero findings.

---

Built by [clira](https://clira.dev) — AI delivery for teams that need production-quality code, not demos.
