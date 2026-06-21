"""Tests for the mini RAG knowledge Q&A pipeline.

Run with:  pytest -q

All tests use StubClient and StubEmbedder — no API key or network required.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from rag_qa import (
    HashEmbedder,
    RagResult,
    StubClient,
    StubEmbedder,
    _lexical_overlap_score,
    answer_question,
    build_answer_prompt,
    build_index,
    chunk_text,
    citations_from_retrieval,
    cosine_similarity,
    embed_chunks,
    load_documents,
    retrieve_top_k,
)

SAMPLE_DOCS = Path("sample_docs")
SAMPLE_QUESTION = "What is the refund policy?"


@pytest.fixture
def sample_chunks():
    return build_index(SAMPLE_DOCS)


@pytest.fixture
def sample_vectors(sample_chunks):
    embedder = StubEmbedder()
    return embed_chunks(sample_chunks, embedder)


# --------------------------------------------------------------------------- #
# Document loading + chunking
# --------------------------------------------------------------------------- #


def test_load_documents_finds_md_and_txt():
    docs = load_documents(SAMPLE_DOCS)
    sources = {src for src, _ in docs}
    assert "product_overview.md" in sources
    assert "api_guide.txt" in sources
    assert "faq.md" in sources
    assert len(docs) == 3


def test_chunk_text_splits_long_content():
    text = "Alpha paragraph.\n\n" + ("word " * 200)
    chunks = chunk_text(text, source="test.md", chunk_size=100, overlap=20)
    assert len(chunks) >= 2
    assert all(c.source == "test.md" for c in chunks)
    assert chunks[0].chunk_id == 0


def test_build_index_produces_nonempty_chunks():
    chunks = build_index(SAMPLE_DOCS)
    assert len(chunks) >= 3
    sources = {c.source for c in chunks}
    assert "faq.md" in sources


def test_chunk_ids_are_unique(sample_chunks):
    ids = [c.chunk_id for c in sample_chunks]
    assert len(ids) == len(set(ids))


# --------------------------------------------------------------------------- #
# Embeddings + retrieval
# --------------------------------------------------------------------------- #


def test_hash_embedder_is_deterministic():
    emb = HashEmbedder()
    v1 = emb.embed("refund policy guarantee")
    v2 = emb.embed("refund policy guarantee")
    assert v1 == v2


def test_hash_embedder_differs_for_different_text():
    emb = HashEmbedder()
    assert emb.embed("refund") != emb.embed("webhook signature")


def test_lexical_overlap_prefers_matching_terms():
    score = _lexical_overlap_score(
        "What is the refund policy?",
        "We offer a 14-day refund policy on all plans.",
    )
    low = _lexical_overlap_score(
        "What is the refund policy?",
        "API rate limits and webhook signatures.",
    )
    assert score > low
    vec = [0.1, 0.2, 0.3, 0.4]
    assert cosine_similarity(vec, vec) == pytest.approx(1.0)


def test_retrieve_top_k_returns_refund_chunk_for_refund_question(
    sample_chunks, sample_vectors
):
    embedder = StubEmbedder()
    scored = retrieve_top_k(
        SAMPLE_QUESTION,
        sample_chunks,
        sample_vectors,
        embedder,
        top_k=3,
    )
    assert len(scored) == 3
    assert scored[0].chunk.source == "faq.md"
    assert "refund" in scored[0].chunk.text.lower()
    assert scored[0].score >= scored[-1].score


def test_retrieve_top_k_empty_index():
    embedder = StubEmbedder()
    scored = retrieve_top_k("anything", [], [], embedder, top_k=3)
    assert scored == []


# --------------------------------------------------------------------------- #
# Prompting + citations
# --------------------------------------------------------------------------- #


def test_build_answer_prompt_includes_question_and_context(sample_chunks, sample_vectors):
    embedder = StubEmbedder()
    scored = retrieve_top_k(
        SAMPLE_QUESTION, sample_chunks, sample_vectors, embedder, top_k=2
    )
    prompt = build_answer_prompt(SAMPLE_QUESTION, scored)
    assert SAMPLE_QUESTION in prompt
    assert "CONTEXT:" in prompt
    assert scored[0].chunk.source in prompt


def test_citations_from_retrieval_shape(sample_chunks, sample_vectors):
    embedder = StubEmbedder()
    scored = retrieve_top_k(
        SAMPLE_QUESTION, sample_chunks, sample_vectors, embedder, top_k=2
    )
    citations = citations_from_retrieval(scored)
    assert len(citations) == 2
    assert citations[0].source
    assert citations[0].excerpt
    assert 0.0 <= citations[0].score <= 1.0


# --------------------------------------------------------------------------- #
# End-to-end Q&A (StubClient)
# --------------------------------------------------------------------------- #


def test_answer_question_refund_policy():
    result = answer_question(
        SAMPLE_QUESTION,
        SAMPLE_DOCS,
        client=StubClient(),
        embedder=StubEmbedder(),
    )
    assert isinstance(result, RagResult)
    assert "14-day" in result.answer
    assert "money-back" in result.answer.lower() or "refund" in result.answer.lower()
    assert len(result.citations) >= 1
    assert result.citations[0].source == "faq.md"
    assert result.retrieved


def test_answer_question_includes_scores(sample_chunks):
    result = answer_question(
        SAMPLE_QUESTION,
        SAMPLE_DOCS,
        client=StubClient(),
        embedder=StubEmbedder(),
        chunks=sample_chunks,
    )
    assert result.retrieved[0]["score"] > 0


def test_stub_client_records_calls():
    client = StubClient()
    answer_question(
        SAMPLE_QUESTION,
        SAMPLE_DOCS,
        client=client,
        embedder=StubEmbedder(),
    )
    assert len(client.calls) >= 1
    assert "QUESTION:" in client.calls[0]
    assert SAMPLE_QUESTION in client.calls[0]


def test_answer_question_rate_limit_topic():
    result = answer_question(
        "What are the API rate limits?",
        SAMPLE_DOCS,
        client=StubClient(),
        embedder=StubEmbedder(),
    )
    assert "60" in result.answer or "429" in result.answer


def test_to_dict_serializable():
    result = answer_question(
        SAMPLE_QUESTION,
        SAMPLE_DOCS,
        client=StubClient(),
        embedder=StubEmbedder(),
    )
    data = result.to_dict()
    assert data["question"] == SAMPLE_QUESTION
    assert isinstance(data["citations"], list)
    assert "answer" in data


# --------------------------------------------------------------------------- #
# Defensive behaviour
# --------------------------------------------------------------------------- #


def test_missing_docs_dir_raises(tmp_path):
    missing = tmp_path / "nope"
    with pytest.raises(FileNotFoundError):
        build_index(missing)


def test_empty_docs_dir(tmp_path):
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    chunks = build_index(empty_dir)
    assert chunks == []
    result = answer_question(
        "anything?",
        empty_dir,
        client=StubClient(),
        embedder=StubEmbedder(),
        chunks=chunks,
        vectors=[],
    )
    assert result.answer
