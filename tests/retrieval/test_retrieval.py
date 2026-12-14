"""BM25, dense (with a stub embedder, and model2vec when installed) and RRF fusion."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

import pytest

from docfunnel.parse import parse_text
from docfunnel.retrieval import (
    BM25Retriever,
    Chunk,
    DenseRetriever,
    HybridRetriever,
    ScoredChunk,
    build_retriever,
    chunk_document,
    tokenize,
)

PAGES = [
    "SERVICES AGREEMENT\nThis Agreement is made between Acme Ltd (Provider) and Contoso Ltd "
    "(Client).\n1. Term\nThis Agreement shall remain in force for 12 months.",
    "2. Fees and Payment\nClient shall pay a monthly fee of $1,000.00 by bank transfer.\n"
    "3. Termination\nEither party may terminate by giving 30 days' written notice.\n"
    "4. Governing Law\nThis Agreement is governed by the laws of England and Wales.",
    "Schedule A - Services\nA.1 Backup verification - weekly\nA.2 Invoice INV-2024-00017 review",
]


@pytest.fixture
def chunks() -> list[Chunk]:
    return chunk_document(parse_text(PAGES, doc_id="d"))


def _section(hit: ScoredChunk) -> str | None:
    return hit.chunk.section


class HashEmbedder:
    """Deterministic bag-of-words vectors: shared words give a positive cosine."""

    name = "hash"

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        out = []
        for text in texts:
            vector = [0.0] * 64
            for term in tokenize(text):
                vector[int(hashlib.md5(term.encode()).hexdigest(), 16) % 64] += 1.0
            out.append(vector)
        return out


def test_tokenizer_keeps_codes_and_folds_accents() -> None:
    terms = tokenize("Rechnung Nr. INV-2023-82135 for Söhne, terminated payments")
    assert "inv-2023-82135" in terms
    assert {"inv", "2023", "82135"} <= set(terms)
    assert "sohn" in terms  # folded and stemmed
    assert "terminat" in terms
    assert "payment" in terms
    assert "for" not in terms
    assert tokenize("termination") == tokenize("terminate")


def test_bm25_ranks_the_matching_section_first(chunks: list[Chunk]) -> None:
    bm25 = BM25Retriever(chunks)
    assert _section(bm25.search("How much notice is needed to terminate?", 3)[0]) == (
        "3. Termination"
    )
    assert _section(bm25.search("Which law governs the agreement?", 3)[0]) == "4. Governing Law"
    hit = bm25.search("INV-2024-00017", 1)[0]
    assert hit.chunk.page == 3
    assert hit.rank == 1
    assert bm25.search("zzz unknown words", 5) == []


def test_dense_and_hybrid_with_a_stub_embedder(chunks: list[Chunk]) -> None:
    dense = DenseRetriever(chunks, HashEmbedder())
    hits = dense.search("monthly fee", 2)
    assert [h.rank for h in hits] == [1, 2]
    assert _section(hits[0]) == "2. Fees and Payment"
    hybrid = HybridRetriever([BM25Retriever(chunks), dense])
    fused = hybrid.search("monthly fee bank transfer", 3)
    assert _section(fused[0]) == "2. Fees and Payment"
    assert fused[0].score == pytest.approx(2 / 61)  # first in both rankings
    assert len({h.chunk.id for h in fused}) == 3
    with pytest.raises(ValueError, match="at least one"):
        HybridRetriever([])


def test_build_retriever(chunks: list[Chunk]) -> None:
    assert build_retriever("bm25", chunks).name == "bm25"
    assert build_retriever("dense", chunks, embedder=HashEmbedder()).name == "dense"
    assert build_retriever("hybrid", chunks, embedder=HashEmbedder()).name == "hybrid"
    with pytest.raises(ValueError, match="unknown retriever"):
        build_retriever("tfidf", chunks)


def test_empty_document_has_no_hits() -> None:
    assert BM25Retriever([]).search("anything", 3) == []
    assert DenseRetriever([], HashEmbedder()).search("anything", 3) == []


def test_model2vec_dense_retrieval(chunks: list[Chunk]) -> None:
    pytest.importorskip("model2vec")
    from docfunnel.retrieval.embeddings import dense_available, load_embedder

    if not dense_available():
        pytest.skip("model2vec model not downloadable (offline)")
    dense = DenseRetriever(chunks, load_embedder())
    hits = dense.search("Which country's law applies to the contract?", 2)
    assert "4. Governing Law" in {h.chunk.section for h in hits}
