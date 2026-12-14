"""Ask a parsed document a question: choose the context, call the model, check citations.

Context strategies:

* ``full``: every chunk of the document, in order.
* ``retrieve``: the top-k chunks for the query (BM25, dense or hybrid), shown in document
  order so the model reads them as they appear on the page.
* ``auto``: ``full`` when the whole document fits in ``auto_full_max_tokens``, otherwise
  ``retrieve``. Short documents gain little from retrieval and can only lose evidence.

When retrieval matches no chunk at all (BM25 with no shared term, e.g. an English
question about a German invoice), the whole document is sent instead and
``ContextInfo.fallback`` says so: an empty context can only produce "not found".

The LLM call goes through :meth:`docfunnel.extract.extractor.Extractor.run_structured`, so ask
mode gets the same retries, repair turns, fallback chain and per-call accounting as
extraction. Every citation is then verified in code (:mod:`docfunnel.ask.citations`).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from docfunnel.ask.citations import verify_citations
from docfunnel.ask.prompts import ask_output_schema, ask_system_prompt, ask_user_prompt
from docfunnel.ask.schema import AskAnswer, AskResult, ContextInfo, ContextStrategy
from docfunnel.parse.model import ParsedDocument
from docfunnel.providers.base import Message
from docfunnel.retrieval.chunking import DEFAULT_CHUNK_TOKENS, Chunk, chunk_document
from docfunnel.retrieval.embeddings import DEFAULT_EMBEDDING_MODEL, Embedder
from docfunnel.retrieval.search import Retriever, RetrieverName, build_retriever

if TYPE_CHECKING:
    from docfunnel.extract.extractor import Extractor

CONTEXT_STRATEGIES: tuple[ContextStrategy, ...] = ("full", "retrieve", "auto")
MAX_QUESTION_CHARS = 2_000


@dataclass(frozen=True)
class AskOptions:
    context: ContextStrategy = "retrieve"
    retriever: RetrieverName = "bm25"
    top_k: int = 5
    chunk_tokens: int = DEFAULT_CHUNK_TOKENS
    auto_full_max_tokens: int = 2_000
    embedding_model: str = DEFAULT_EMBEDDING_MODEL

    def __post_init__(self) -> None:
        if self.context not in CONTEXT_STRATEGIES:
            raise ValueError(f"context must be one of {', '.join(CONTEXT_STRATEGIES)}")
        if self.top_k < 1:
            raise ValueError("top_k must be at least 1")


class AskDocument:
    """A parsed document cut into chunks, with retrievers built lazily and reused.

    Build it once per document and ask several questions; the indexes live in memory.
    """

    def __init__(
        self,
        document: ParsedDocument,
        *,
        chunk_tokens: int = DEFAULT_CHUNK_TOKENS,
        embedder: Embedder | None = None,
        embedding_model: str = DEFAULT_EMBEDDING_MODEL,
    ) -> None:
        started = time.perf_counter()
        self.document = document
        self.chunks: list[Chunk] = chunk_document(document, chunk_tokens)
        self.chunk_ms = (time.perf_counter() - started) * 1000
        self.tokens = sum(c.tokens for c in self.chunks)
        self._embedder = embedder
        self._embedding_model = embedding_model
        self._retrievers: dict[str, Retriever] = {}
        self.index_ms: dict[str, float] = {}

    def retriever(self, name: str) -> Retriever:
        if name not in self._retrievers:
            started = time.perf_counter()
            self._retrievers[name] = build_retriever(
                name, self.chunks, embedder=self._embedder, embedding_model=self._embedding_model
            )
            self.index_ms[name] = (time.perf_counter() - started) * 1000
        return self._retrievers[name]

    def select(self, query: str, options: AskOptions) -> tuple[list[Chunk], ContextInfo]:
        """The chunks to show for this query, and a description of the choice."""
        started = time.perf_counter()
        strategy = options.context
        if strategy == "auto":
            strategy = "full" if self.tokens <= options.auto_full_max_tokens else "retrieve"
        fallback: Literal["no_hits"] | None = None
        if strategy == "full":
            chosen = list(self.chunks)
        else:
            hits = self.retriever(options.retriever).search(query, options.top_k)
            chosen = sorted((h.chunk for h in hits), key=lambda c: c.index)
            if not chosen:
                chosen, fallback = list(self.chunks), "no_hits"
        info = ContextInfo(
            requested=options.context,
            strategy=strategy,
            retriever=options.retriever if strategy == "retrieve" else None,
            top_k=options.top_k if strategy == "retrieve" else None,
            query=query if strategy == "retrieve" else None,
            chunk_ids=[c.id for c in chosen],
            context_tokens=sum(c.tokens for c in chosen),
            document_tokens=self.tokens,
            document_chunks=len(self.chunks),
            retrieval_ms=round((time.perf_counter() - started) * 1000, 3),
            fallback=fallback,
        )
        return chosen, info


def ask(
    document: AskDocument | ParsedDocument,
    question: str,
    extractor: Extractor,
    options: AskOptions | None = None,
    *,
    retrieval_query: str | None = None,
) -> AskResult:
    """Answer ``question`` from ``document``; never raises on bad model output."""
    options = options or AskOptions()
    question = question.strip()
    if not question:
        raise ValueError("question is empty")
    if len(question) > MAX_QUESTION_CHARS:
        raise ValueError(f"question exceeds {MAX_QUESTION_CHARS} characters")
    if isinstance(document, ParsedDocument):
        document = AskDocument(
            document, chunk_tokens=options.chunk_tokens, embedding_model=options.embedding_model
        )
    if not document.chunks:
        raise ValueError("the document has no text to answer from")

    started = time.perf_counter()
    shown, context = document.select(retrieval_query or question, options)
    outcome = extractor.run_structured(
        [Message("system", ask_system_prompt()), Message("user", ask_user_prompt(question, shown))],
        AskAnswer,
        schema=ask_output_schema(),
        purpose="ask",
    )
    output = outcome.output
    answer = output.answer.strip() if output and output.answer and output.answer.strip() else None
    evidence = output.evidence if output and answer is not None else []
    citations = verify_citations(evidence, shown, document.chunks)

    reasons: list[str] = []
    if output is None:
        reasons.append("no_valid_output")
    elif answer is not None and not citations:
        reasons.append("no_evidence")
    reasons.extend(f"invalid_citation:{c.problem}:{c.chunk_id}" for c in citations if not c.valid)
    usage = outcome.usage.model_copy(
        update={"latency_ms": round((time.perf_counter() - started) * 1000, 3)}
    )
    return AskResult(
        question=question,
        answer=answer,
        found=answer is not None,
        citations=citations,
        citations_valid=(bool(citations) and all(c.valid for c in citations))
        if answer is not None
        else not citations,
        needs_review=bool(reasons),
        review_reasons=reasons,
        context=context,
        provider=outcome.target.provider.name if outcome.target else None,
        model=outcome.target.model if outcome.target else None,
        attempts=len(outcome.calls),
        used_fallback=outcome.used_fallback,
        usage=usage,
        calls=outcome.calls,
    )
