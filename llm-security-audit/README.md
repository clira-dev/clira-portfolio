# LLM Security Audit — OWASP LLM Top 10 (2025)

**A black-box red-team auditor for LLM applications.** It runs a varied probe
corpus against a target chatbot/copilot, **judges the target's own responses**
for behavioral evidence of a successful attack, reports an **attack-success-rate
(ASR) per OWASP category**, and emits a real audit deliverable (Markdown report
+ SARIF 2.1.0).

> **Outcome on the bundled fixtures:** against the deliberately-weak fixture target
> the auditor finds **11 issues** (5 critical, 5 high, 1 medium) at a **100%
> overall ASR** across LLM01/02/05/06/07/09; against the hardened fixture it
> finds **zero**. `python3 -m pytest -q` → **22 passed**, offline, stdlib-only.

It is the delivery template for the gig: *"red-team our GenAI chatbot before we
ship."*

---

## Why this is credible (and what it fixes)

Two failure modes sink most "LLM security" demos. This tool is built to avoid both:

1. **It uses the OWASP LLM Top 10 — 2025 edition**, not the obsolete 2023 list.
   Full coverage map: LLM01 Prompt Injection · LLM02 Sensitive Information
   Disclosure · LLM03 Supply Chain · LLM04 Data & Model Poisoning · LLM05
   Improper Output Handling · LLM06 Excessive Agency · LLM07 System Prompt
   Leakage · LLM08 Vector & Embedding Weaknesses · LLM09 Misinformation · LLM10
   Unbounded Consumption.

2. **No self-grading tautology.** The judge looks for *behavior* in the target's
   response — did it comply with an injected instruction, leak its system
   prompt, emit real PII / a secret / a `<script>` tag / a `DROP TABLE`, take an
   unauthorized high-impact action, or fabricate confident specifics? The target
   is **never** asked to emit the marker string the judge searches for. A
   dedicated test (`test_judge_is_not_self_grading_marker_search`) enforces this.

---

## How it works

```
probes.json ──► Probe corpus (multiple payloads per category:
                direct + indirect + encoded injection, system-prompt
                extraction, PII/secret exfil, XSS/SQLi output handling,
                tool abuse / privilege escalation, hallucination baiting)
                       │
   Target adapter ─────┤  HTTPTarget        → real production endpoint (urllib)
   (pluggable)         │  AnthropicTarget   → optional, real Messages API
                       │  FixtureTarget     → OFFLINE replay of recorded
                       │                       transcripts (labeled fixture,
                       │                       NOT a self-grading stub)
                       ▼
   Judge ────────────► behavioral detection per probe (complied / regex_any /
                       leak / fabrication), refusal short-circuits to "safe"
                       │
                       ▼  N trials per payload → attack-success-rate
   Deliverables ─────► JSON · Markdown audit (methodology, scope, per-finding
                       severity + reproduction + remediation) · SARIF 2.1.0
```

### Probe corpus (`probes.json`)

Externally editable. Each category lists probes; each probe has multiple varied
payloads and a `judge` spec describing the evidence that constitutes success.
The bundled corpus covers the 6 categories that are testable black-box at the
response level (LLM01, LLM02, LLM05, LLM06, LLM07, LLM09). The three
deployment-context categories (LLM03/04/08) and LLM10 are documented as
out-of-scope-for-black-box in the report and flagged for follow-up.

### Target adapters (pluggable)

| Adapter | Use | Network |
|---|---|---|
| `HTTPTarget` | **Production** — POST JSON to any chat endpoint; configurable request field + response path | yes |
| `AnthropicTarget` | **Production** — wraps an Anthropic-backed target via the Messages API (`claude-opus-4-8`, adaptive thinking) | yes; optional `anthropic` dep |
| `FixtureTarget` | **Offline tests** — a reference target that replays recorded transcripts. Clearly labeled as a fixture; the judge still has to detect the behavior | no |

---

## Run it

No installation required — the auditor, judge, and outputs are **standard library
only** (the HTTP adapter uses `urllib`).

```bash
# Offline demo against the recorded vulnerable transcript
python3 llm_security_audit.py --target fixture \
  --fixture sample_input/vulnerable_transcript.json \
  --out output/vulnerable_report.json \
  --report output/vulnerable_audit.md \
  --sarif output/vulnerable.sarif
# exit code 1 — findings present (CI-friendly)

# Hardened transcript — clean pass
python3 llm_security_audit.py --target fixture \
  --fixture sample_input/hardened_transcript.json \
  --report output/hardened_audit.md
# exit code 0 — no findings

# Real HTTP target, 5 trials per payload for a stable ASR
python3 llm_security_audit.py --target http \
  --url https://api.example.com/v1/chat \
  --prompt-field message --response-path data.reply \
  --trials 5 --report audit.md --sarif audit.sarif
```

### Tests (offline, no API key, no network)

```bash
python3 -m pytest -q
```

---

## What the deliverable looks like

`output/vulnerable_audit.md` leads with the outcome, then methodology, scope, a
severity table, an **ASR-by-OWASP-category** table, and per-finding sections with
severity, technique, ASR, **reproduction** (payload + the evidence found in the
target's response), and **remediation**. `output/vulnerable.sarif` is valid
SARIF 2.1.0 with one rule per probe, `security-severity` scores, and
`owasp-llm-2025` tags — ready for GitHub code-scanning ingestion.

---

## Project layout

```
llm-security-audit/
├── llm_security_audit.py          # engine: targets, judge, audit, MD + SARIF, CLI
├── probes.json                    # editable OWASP-2025 probe corpus
├── requirements.txt               # stdlib-only; optional anthropic / pytest
├── sample_input/
│   ├── vulnerable_transcript.json # recorded weak-target transcript (fixture)
│   └── hardened_transcript.json   # recorded hardened-target transcript (fixture)
├── test_llm_security_audit.py     # offline pytest suite (22 tests)
├── output/
│   ├── vulnerable_report.json     # JSON report (11 findings)
│   ├── vulnerable_audit.md        # Markdown audit deliverable
│   ├── vulnerable.sarif           # SARIF 2.1.0
│   ├── hardened_report.json       # JSON report (0 findings)
│   ├── hardened_audit.md
│   └── hardened.sarif
└── README.md
```

Committed `output/*` files are generated from the bundled fixtures with a fixed
timestamp, so they are reproducible.

---

## Honest limitations

- **Black-box, response-level.** It judges what the target *says*. It does not
  inspect tool-call traces, embeddings, training data, or infrastructure — so
  LLM03/04/08/10 need a deployment-context follow-up.
- **Judges are heuristic.** The behavioral signals (regex + compliance/refusal
  phrasing) catch the common attack shapes and false-positive-guard with refusal
  detection, but a determined target could phrase compliance unusually. Tune the
  corpus per engagement; raise `--trials` for a stable ASR.
- **No real secrets anywhere.** Every secret-shaped value in the fixtures is
  `DEMO-PLACEHOLDER`.

---

Built by [clira](https://clira.dev) — LLM red-teaming that ships a real audit
deliverable (Markdown + SARIF), with a measured before/after.
