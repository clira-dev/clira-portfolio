# RAG Knowledge Q&A

A small, production-minded Python pipeline that indexes a folder of Markdown and
plain-text documents, retrieves the most relevant chunks, and answers questions
with citations using an LLM.

It is the reusable delivery template for the common freelance gig: *"build a
mini RAG over our docs so the team can ask questions and get cited answers."*

---

## What it does

Given a directory of `.md` and `.txt` files and a natural-language question,
the tool:

1. **Loads and chunks documents** — splits on paragraphs with configurable
   size and overlap so long pages are searchable.
2. **Embeds chunks** — uses a deterministic hash-based embedder for offline
   demos and tests (swap in a hosted embedding API in production).
3. **Retrieves top-k** — ranks chunks by cosine similarity to the question.
4. **Generates a grounded answer** — `AnthropicClient` (Claude) in production,
   or a deterministic `StubClient` when no API key is set.
5. **Returns citations** — source file, chunk id, excerpt, and similarity
   score for every chunk used in context.

**Business value:** turn scattered product docs, runbooks, and FAQs into a
queryable knowledge base — with traceable citations so answers can be audited
before they reach customers or internal teams.

---

## How to run

```bash
pip install -r requirements.txt

# Optional: use real Claude answers (claude-opus-4-8)
export ANTHROPIC_API_KEY="sk-ant-..."

python rag_qa.py sample_docs "What is the refund policy?"
```

Without `ANTHROPIC_API_KEY`, the CLI uses `StubClient` and prints a
deterministic sample answer — useful for demos and CI.

### Run the tests (offline — no API key or network)

```bash
pip install -r requirements.txt
python -m pytest -q
```

---

## Acceptance / "done"

A run is considered correct when:

- `python -m pytest -q` passes offline using `StubClient` and `StubEmbedder`.
- `python rag_qa.py sample_docs "What is the refund policy?"` prints valid JSON
  with an answer and at least one citation from `faq.md`.
- No secrets are committed; the API key is read from `ANTHROPIC_API_KEY` only.

The committed `output/sample_output.json` is the exact result of running the
pipeline on `sample_docs` with the bundled refund-policy question via
`StubClient`.

---

## Project layout

```
rag-knowledge-qa/
├── rag_qa.py              # indexing, retrieval, Q&A pipeline + CLI
├── requirements.txt       # anthropic + pytest
├── sample_docs/           # realistic .md/.txt knowledge-base input
│   ├── product_overview.md
│   ├── api_guide.txt
│   └── faq.md
├── test_rag_qa.py         # offline pytest suite
├── output/
│   └── sample_output.json # committed demo output
└── README.md
```

---

## Architecture notes

- **`Embedder`** — pluggable interface; `HashEmbedder` is deterministic and
  needs no network. Replace with Voyage, OpenAI, or a local model in production.
- **`LLMClient`** — swap `AnthropicClient` for another provider or a mock in
  tests.
- **`StubClient`** — returns fixed answers for the bundled sample questions so
  tests and portfolio demos never need network access.
- **Citations first** — every answer includes structured citations with source
  paths and similarity scores for auditability.

---

## Sample input → output

**Input** (`sample_docs/`): three documents covering product overview, API
usage, and FAQs — including a 14-day refund policy.

**Question:** `What is the refund policy?`

**Output** (`output/sample_output.json`): a grounded answer citing `faq.md`
with retrieved chunk scores and excerpts.

---

Built by [clira](https://clira.dev) — AI delivery for teams that need production-quality code, not demos.
