"""Rank the chunks of one document for a query: BM25, dense, or both fused with RRF.

The index is built per document, in memory, when the question is asked: a document
has tens to hundreds of chunks, so there is nothing to persist and no vector store.

* :class:`BM25Retriever` is Okapi BM25 over a tokenizer that keeps numbers, codes and
  identifiers whole (``inv-2023-82135`` is one token, plus its parts), folds accents
  and strips a few English suffixes. It is exact-match search: strong on names,
  amounts and item codes, blind to synonyms and other languages.
* :class:`DenseRetriever` ranks by cosine similarity of static embeddings
  (:mod:`docfunnel.retrieval.embeddings`, optional extra ``retrieve``).
* :class:`HybridRetriever` fuses several rankings with reciprocal rank fusion,
  ``score = sum(1 / (60 + rank))``, which needs no score calibration between methods.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from docfunnel.retrieval.chunking import Chunk
from docfunnel.retrieval.embeddings import DEFAULT_EMBEDDING_MODEL, Embedder, load_embedder

RetrieverName = Literal["bm25", "dense", "hybrid"]
RETRIEVERS: tuple[RetrieverName, ...] = ("bm25", "dense", "hybrid")
RRF_K = 60

_TOKEN = re.compile(r"[a-z0-9]+(?:[.,/#-][a-z0-9]+)*")
_STOPWORDS = frozenset(
    """a an and are as at be by do does for from has have how in is it its many much of on or
    the this that to was what when where which who whom why will with""".split()  # noqa: SIM905
)
_SUFFIXES = ("ions", "ion", "ings", "ing", "ed", "es", "s", "e")


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c)).replace("ß", "ss")


def _stem(word: str) -> str:
    if not word.isalpha():
        return word
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def tokenize(text: str) -> list[str]:
    """Lower-cased, accent-folded terms; compound tokens also yield their parts."""
    terms: list[str] = []
    for token in _TOKEN.findall(_fold(text)):
        parts = re.split(r"[.,/#-]", token)
        if len(parts) > 1:
            terms.append(token)
            terms.extend(_stem(p) for p in parts if p and p not in _STOPWORDS)
        elif token not in _STOPWORDS:
            terms.append(_stem(token))
    return terms


@dataclass(frozen=True)
class ScoredChunk:
    chunk: Chunk
    score: float
    rank: int  # 1-based


class Retriever(Protocol):
    name: str

    def search(self, query: str, k: int) -> list[ScoredChunk]: ...


def _top(chunks: Sequence[Chunk], scores: Sequence[float], k: int) -> list[ScoredChunk]:
    order = sorted(range(len(chunks)), key=lambda i: (-scores[i], chunks[i].index))
    return [ScoredChunk(chunks[i], scores[i], rank) for rank, i in enumerate(order[:k], start=1)]


class BM25Retriever:
    """Okapi BM25 (``k1=1.2``, ``b=0.75``). Chunks with no query term are not returned."""

    name = "bm25"

    def __init__(self, chunks: Sequence[Chunk], *, k1: float = 1.2, b: float = 0.75) -> None:
        self.chunks = list(chunks)
        self.k1, self.b = k1, b
        self._tf = [Counter(tokenize(c.search_text())) for c in self.chunks]
        self._len = [sum(tf.values()) for tf in self._tf]
        self._avg = (sum(self._len) / len(self._len)) if self._len else 0.0
        df: Counter[str] = Counter()
        for tf in self._tf:
            df.update(tf.keys())
        n = len(self.chunks)
        self._idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def scores(self, query: str) -> list[float]:
        terms = [t for t in tokenize(query) if t in self._idf]
        out = []
        for tf, length in zip(self._tf, self._len, strict=True):
            norm = self.k1 * (1 - self.b + self.b * length / self._avg) if self._avg else self.k1
            out.append(
                sum(self._idf[t] * tf[t] * (self.k1 + 1) / (tf[t] + norm) for t in terms if t in tf)
            )
        return out

    def search(self, query: str, k: int) -> list[ScoredChunk]:
        scores = self.scores(query)
        hits = [s for s in _top(self.chunks, scores, k) if s.score > 0]
        return [ScoredChunk(h.chunk, h.score, rank) for rank, h in enumerate(hits, start=1)]


def _normalized(vector: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


class DenseRetriever:
    """Cosine similarity between the query and chunk embeddings."""

    name = "dense"

    def __init__(self, chunks: Sequence[Chunk], embedder: Embedder) -> None:
        self.chunks = list(chunks)
        self.embedder = embedder
        vectors = embedder.embed([c.search_text() for c in self.chunks]) if self.chunks else []
        self._vectors = [_normalized(v) for v in vectors]

    def scores(self, query: str) -> list[float]:
        (q,) = self.embedder.embed([query])
        qn = _normalized(q)
        return [sum(a * b for a, b in zip(qn, v, strict=True)) for v in self._vectors]

    def search(self, query: str, k: int) -> list[ScoredChunk]:
        return _top(self.chunks, self.scores(query), k)


class HybridRetriever:
    """Reciprocal rank fusion of full rankings from several retrievers."""

    name = "hybrid"

    def __init__(self, retrievers: Sequence[Retriever], *, k_rrf: int = RRF_K) -> None:
        if not retrievers:
            raise ValueError("hybrid retrieval needs at least one retriever")
        self.retrievers = list(retrievers)
        self.k_rrf = k_rrf

    def search(self, query: str, k: int) -> list[ScoredChunk]:
        fused: dict[str, float] = {}
        by_id: dict[str, Chunk] = {}
        for retriever in self.retrievers:
            for hit in retriever.search(query, k=10_000):
                fused[hit.chunk.id] = fused.get(hit.chunk.id, 0.0) + 1 / (self.k_rrf + hit.rank)
                by_id[hit.chunk.id] = hit.chunk
        order = sorted(fused, key=lambda cid: (-fused[cid], by_id[cid].index))
        return [
            ScoredChunk(by_id[cid], fused[cid], rank) for rank, cid in enumerate(order[:k], start=1)
        ]


def build_retriever(
    name: str,
    chunks: Sequence[Chunk],
    *,
    embedder: Embedder | None = None,
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
) -> Retriever:
    """``bm25`` | ``dense`` | ``hybrid`` (BM25 + dense). Dense needs the ``retrieve`` extra."""
    if name == "bm25":
        return BM25Retriever(chunks)
    if name in {"dense", "hybrid"}:
        dense = DenseRetriever(chunks, embedder or load_embedder(embedding_model))
        return dense if name == "dense" else HybridRetriever([BM25Retriever(chunks), dense])
    raise ValueError(f"unknown retriever {name!r}; expected one of {', '.join(RETRIEVERS)}")
