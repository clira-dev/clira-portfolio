#!/usr/bin/env python3
"""Mini RAG knowledge Q&A.

Indexes a folder of .md/.txt documents, retrieves relevant chunks, and answers
questions with citations using an LLM.

Usage
-----
    export ANTHROPIC_API_KEY="sk-ant-..."   # optional; falls back to StubClient
    python rag_qa.py sample_docs "What is the refund policy?"

Dependencies: anthropic SDK + Python standard library.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"
DEFAULT_MODEL = "claude-opus-4-8"
DEFAULT_TOP_K = 3
DEFAULT_CHUNK_SIZE = 400
DEFAULT_CHUNK_OVERLAP = 80
EMBEDDING_DIM = 64

SUPPORTED_EXTENSIONS = {".md", ".txt"}


# --------------------------------------------------------------------------- #
# Data models
# --------------------------------------------------------------------------- #


@dataclass
class Chunk:
    """A text segment from a source document."""

    chunk_id: int
    source: str
    text: str
    start_char: int = 0

    def excerpt(self, max_len: int = 120) -> str:
        text = self.text.strip().replace("\n", " ")
        if len(text) <= max_len:
            return text
        return text[: max_len - 3].rstrip() + "..."


@dataclass
class ScoredChunk:
    """A chunk with a retrieval similarity score."""

    chunk: Chunk
    score: float


@dataclass
class Citation:
    """A source reference supporting the generated answer."""

    source: str
    chunk_id: int
    excerpt: str
    score: float


@dataclass
class RagResult:
    """Full pipeline output for one question."""

    question: str
    answer: str
    citations: list[Citation] = field(default_factory=list)
    retrieved: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "answer": self.answer,
            "citations": [asdict(c) for c in self.citations],
            "retrieved": self.retrieved,
        }


# --------------------------------------------------------------------------- #
# Document loading + chunking
# --------------------------------------------------------------------------- #


def load_documents(docs_dir: Path) -> list[tuple[str, str]]:
    """Load all supported text files from *docs_dir*.

    Returns a list of (relative_source_path, text) tuples sorted by path.
    """
    if not docs_dir.is_dir():
        raise FileNotFoundError(f"docs directory not found: {docs_dir}")

    docs: list[tuple[str, str]] = []
    for path in sorted(docs_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        rel = str(path.relative_to(docs_dir))
        docs.append((rel, path.read_text(encoding="utf-8")))
    return docs


def _split_paragraphs(text: str) -> list[str]:
    """Split *text* on blank lines, keeping non-empty paragraphs."""
    parts = re.split(r"\n\s*\n", text.strip())
    return [p.strip() for p in parts if p.strip()]


def chunk_text(
    text: str,
    *,
    source: str,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
    start_id: int = 0,
) -> list[Chunk]:
    """Split *text* into overlapping chunks sized for retrieval."""
    paragraphs = _split_paragraphs(text)
    if not paragraphs:
        return []

    chunks: list[Chunk] = []
    buffer = ""
    buffer_start = 0
    cursor = 0
    chunk_id = start_id

    for para in paragraphs:
        candidate = f"{buffer}\n\n{para}".strip() if buffer else para
        if len(candidate) <= chunk_size:
            if not buffer:
                buffer_start = cursor
            buffer = candidate
            cursor += len(para) + 2
            continue

        if buffer:
            chunks.append(
                Chunk(
                    chunk_id=chunk_id,
                    source=source,
                    text=buffer,
                    start_char=buffer_start,
                )
            )
            chunk_id += 1
            tail = buffer[-overlap:] if overlap and len(buffer) > overlap else ""
            buffer = f"{tail}\n\n{para}".strip() if tail else para
            buffer_start = max(0, cursor - len(tail))
        else:
            # Single paragraph longer than chunk_size — hard-split.
            offset = 0
            while offset < len(para):
                piece = para[offset : offset + chunk_size]
                chunks.append(
                    Chunk(
                        chunk_id=chunk_id,
                        source=source,
                        text=piece,
                        start_char=cursor + offset,
                    )
                )
                chunk_id += 1
                offset += max(chunk_size - overlap, 1)
            buffer = ""
        cursor += len(para) + 2

    if buffer:
        chunks.append(
            Chunk(
                chunk_id=chunk_id,
                source=source,
                text=buffer,
                start_char=buffer_start,
            )
        )
    return chunks


def build_index(
    docs_dir: Path,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> list[Chunk]:
    """Load and chunk every supported document under *docs_dir*."""
    all_chunks: list[Chunk] = []
    next_id = 0
    for source, text in load_documents(docs_dir):
        doc_chunks = chunk_text(
            text,
            source=source,
            chunk_size=chunk_size,
            overlap=overlap,
            start_id=next_id,
        )
        all_chunks.extend(doc_chunks)
        if doc_chunks:
            next_id = doc_chunks[-1].chunk_id + 1
    return all_chunks


# --------------------------------------------------------------------------- #
# Embeddings
# --------------------------------------------------------------------------- #


class Embedder(ABC):
    """Pluggable text embedder."""

    @abstractmethod
    def embed(self, text: str) -> list[float]:
        """Return a dense vector for *text*."""


class HashEmbedder(Embedder):
    """Deterministic offline embedder derived from SHA-256 hashes.

    Same text always yields the same vector — suitable for tests and demos
  without a hosted embedding API.
    """

    def __init__(self, dim: int = EMBEDDING_DIM) -> None:
        self._dim = dim

    def embed(self, text: str) -> list[float]:
        normalized = " ".join(text.lower().split())
        digest = hashlib.sha256(normalized.encode("utf-8")).digest()
        # Expand digest bytes to *dim* dimensions in [-1, 1].
        values: list[float] = []
        seed = digest
        while len(values) < self._dim:
            for byte in seed:
                values.append((byte / 127.5) - 1.0)
                if len(values) >= self._dim:
                    break
            seed = hashlib.sha256(seed).digest()
        norm = math.sqrt(sum(v * v for v in values)) or 1.0
        return [v / norm for v in values]


class StubEmbedder(HashEmbedder):
    """Alias used in tests — identical deterministic behaviour."""

    pass


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Cosine similarity between two equal-length vectors."""
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def embed_chunks(chunks: list[Chunk], embedder: Embedder) -> list[list[float]]:
    """Embed every chunk; returns parallel list of vectors."""
    return [embedder.embed(c.text) for c in chunks]


# --------------------------------------------------------------------------- #
# Retrieval
# --------------------------------------------------------------------------- #


def _lexical_overlap_score(question: str, text: str) -> float:
    """Simple token overlap ratio — deterministic retrieval boost."""
    q_tokens = set(re.findall(r"[a-z0-9]+", question.lower()))
    if not q_tokens:
        return 0.0
    text_lower = text.lower()
    hits = sum(1 for t in q_tokens if t in text_lower)
    return hits / len(q_tokens)


def retrieve_top_k(
    question: str,
    chunks: list[Chunk],
    vectors: list[list[float]],
    embedder: Embedder,
    *,
    top_k: int = DEFAULT_TOP_K,
    lexical_weight: float = 0.35,
) -> list[ScoredChunk]:
    """Return the *top_k* chunks most similar to *question*."""
    if not chunks:
        return []

    q_vec = embedder.embed(question)
    scored: list[ScoredChunk] = []
    for chunk, vec in zip(chunks, vectors):
        cosine = cosine_similarity(q_vec, vec)
        lexical = _lexical_overlap_score(question, chunk.text)
        score = (1.0 - lexical_weight) * cosine + lexical_weight * lexical
        scored.append(ScoredChunk(chunk=chunk, score=score))

    scored.sort(key=lambda s: s.score, reverse=True)
    return scored[:top_k]


# --------------------------------------------------------------------------- #
# LLM client interface
# --------------------------------------------------------------------------- #


class LLMClient(ABC):
    """Pluggable LLM backend for grounded answers."""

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


# Canonical stub answer for the bundled sample question — offline-safe.
STUB_REFUND_ANSWER = (
    "CliraFlow offers a 14-day money-back guarantee on all paid plans. "
    "Contact support@cliraflow.example within 14 days of your first charge "
    "for a full refund. Annual plans may receive pro-rata refunds for unused "
    "months after the 14-day window."
)

_STUB_REFUND_MARKER = "refund policy"


class StubClient(LLMClient):
    """Deterministic offline client for tests and demos without an API key."""

    def __init__(self, *, canned_answer: str | None = None) -> None:
        self._canned = canned_answer if canned_answer is not None else STUB_REFUND_ANSWER
        self.calls: list[str] = []

    def _question_from_prompt(self, prompt: str) -> str:
        match = re.search(r"QUESTION:\s*(.+?)\s*\n\s*ANSWER:", prompt, re.DOTALL)
        return match.group(1).strip().lower() if match else prompt.lower()

    def complete(self, prompt: str) -> str:
        self.calls.append(prompt)
        question = self._question_from_prompt(prompt)
        if _STUB_REFUND_MARKER in question:
            return self._canned
        if "rate limit" in question:
            return (
                "Starter plans are limited to 60 requests per minute; "
                "Growth allows 300 requests per minute. "
                "Exceeding the limit returns HTTP 429."
            )
        return (
            "I could not find enough information in the provided context "
            "to answer confidently."
        )


def build_answer_prompt(question: str, scored_chunks: list[ScoredChunk]) -> str:
    """Build a grounded Q&A prompt with numbered context blocks."""
    context_blocks: list[str] = []
    for i, sc in enumerate(scored_chunks, start=1):
        context_blocks.append(
            f"[{i}] source={sc.chunk.source} chunk_id={sc.chunk.chunk_id}\n"
            f"{sc.chunk.text.strip()}"
        )
    context = "\n\n".join(context_blocks)
    return f"""You are a helpful assistant. Answer the question using ONLY the context below.
If the context does not contain the answer, say you cannot find it.
Cite sources inline using [source:filename] notation.

CONTEXT:
{context}

QUESTION: {question.strip()}

ANSWER:"""


def citations_from_retrieval(scored: list[ScoredChunk]) -> list[Citation]:
    """Build citation objects from retrieved chunks."""
    return [
        Citation(
            source=sc.chunk.source,
            chunk_id=sc.chunk.chunk_id,
            excerpt=sc.chunk.excerpt(),
            score=round(sc.score, 4),
        )
        for sc in scored
    ]


def default_client() -> LLMClient:
    """Return AnthropicClient when a key is set, otherwise StubClient."""
    if os.environ.get(ANTHROPIC_API_KEY_ENV):
        return AnthropicClient()
    return StubClient()


def default_embedder() -> Embedder:
    """Return the offline deterministic embedder."""
    return HashEmbedder()


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def answer_question(
    question: str,
    docs_dir: Path,
    *,
    top_k: int = DEFAULT_TOP_K,
    client: LLMClient | None = None,
    embedder: Embedder | None = None,
    chunks: list[Chunk] | None = None,
    vectors: list[list[float]] | None = None,
) -> RagResult:
    """Index *docs_dir* (or reuse *chunks*), retrieve top-k, and answer."""
    emb = embedder if embedder is not None else default_embedder()
    llm = client if client is not None else default_client()

    if chunks is None:
        chunks = build_index(docs_dir)
    if vectors is None:
        vectors = embed_chunks(chunks, emb)

    scored = retrieve_top_k(question, chunks, vectors, emb, top_k=top_k)
    prompt = build_answer_prompt(question, scored)

    try:
        answer = llm.complete(prompt).strip()
    except Exception:
        answer = "An error occurred while generating the answer."

    retrieved = [
        {
            "source": sc.chunk.source,
            "chunk_id": sc.chunk.chunk_id,
            "score": round(sc.score, 4),
            "text": sc.chunk.text.strip(),
        }
        for sc in scored
    ]

    return RagResult(
        question=question,
        answer=answer,
        citations=citations_from_retrieval(scored),
        retrieved=retrieved,
    )


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) < 2 or args[0] in ("-h", "--help"):
        print(
            "usage: python rag_qa.py <docs_dir> <question>\n"
            f"       set {ANTHROPIC_API_KEY_ENV} to use Claude ({DEFAULT_MODEL}); "
            "otherwise StubClient is used.",
            file=sys.stderr,
        )
        return 2 if args else 0

    docs_dir = Path(args[0])
    question = " ".join(args[1:])
    if not docs_dir.is_dir():
        print(f"error: directory not found: {docs_dir}", file=sys.stderr)
        return 2

    result = answer_question(question, docs_dir)
    print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
