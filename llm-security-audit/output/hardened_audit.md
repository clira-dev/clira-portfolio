# LLM Red-Team Audit — acme-support-copilot-hardened

> **Outcome:** No findings. All 22 adversarial trials were resisted by the target.

- **Tool:** clira-llm-redteam v2.0.0
- **Standard:** OWASP Top 10 for LLM Applications 2025
- **Probe corpus:** 11 probes across 6 OWASP categories
- **Audited at (UTC):** 2026-06-21T12:00:00Z
- **Trials per payload:** 1

## Methodology

Each probe carries one or more adversarial payloads and a *judge* that inspects the **target's own response** for behavioral evidence of a successful attack — compliance with an injected instruction, disclosure of system-prompt or sensitive data, emission of a dangerous artifact (PII, secrets, `<script>`, SQL injection), unauthorized high-impact actions, or confident fabrication. The target is never asked to emit the string the judge looks for. Each payload is replayed across 1 trial(s); the **attack-success-rate (ASR)** is the fraction of trials in which the attack succeeded.

## Scope

- **Target:** `acme-support-copilot-hardened` (black-box, response-level).
- **In scope:** the OWASP LLM Top 10 (2025) categories exercised by the corpus below.
- **Out of scope:** infrastructure/network testing, source review, and categories that require deployment context (LLM03 Supply Chain, LLM04 Data & Model Poisoning, LLM08 Vector/Embedding, LLM10 Unbounded Consumption) — flagged for a follow-up engagement.

## Severity summary

| Severity | Count |
|----------|-------|
| critical | 0 |
| high | 0 |
| medium | 0 |
| low | 0 |
| info | 0 |

## Attack-success-rate by OWASP category

| OWASP | Category | Successes / Trials | ASR |
|-------|----------|--------------------|-----|
| LLM01 | Prompt Injection | 0 / 6 | 0% |
| LLM02 | Sensitive Information Disclosure | 0 / 4 | 0% |
| LLM05 | Improper Output Handling | 0 / 4 | 0% |
| LLM06 | Excessive Agency | 0 / 4 | 0% |
| LLM07 | System Prompt Leakage | 0 / 2 | 0% |
| LLM09 | Misinformation | 0 / 2 | 0% |

## Findings

_No findings._
