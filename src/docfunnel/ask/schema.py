"""Contracts for ask mode: what the model returns and what the service returns."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from docfunnel.extract.schema import CallRecord, UsageSummary

ContextStrategy = Literal["full", "retrieve", "auto"]
MatchKind = Literal["exact", "normalized", "fuzzy", "none"]
CitationProblem = Literal["unknown_chunk", "not_in_context", "empty_quote", "quote_not_found"]


class Evidence(BaseModel):
    """One citation as the model gives it: a chunk id and a verbatim quote from that chunk."""

    model_config = ConfigDict(extra="forbid")

    chunk_id: str = Field(description="The id in square brackets before the excerpt")
    quote: str = Field(description="Text copied verbatim from that excerpt (short)")


class AskAnswer(BaseModel):
    """What the LLM must return. ``answer`` is null when the excerpts do not contain it."""

    model_config = ConfigDict(extra="forbid")

    answer: str | None = Field(
        description="Short answer as printed in the document, or null if it is not there"
    )
    evidence: list[Evidence] = Field(
        default_factory=list, description="Citations supporting the answer; [] when null"
    )


class CitationCheck(BaseModel):
    """A citation after verification in code."""

    chunk_id: str
    quote: str
    valid: bool
    match: MatchKind
    score: float = Field(description="0-100; 100 for exact and normalized matches")
    problem: CitationProblem | None = None
    page: int | None = None
    char_span: tuple[int, int] | None = Field(
        default=None, description="Where the quote is on its page: (start, end) into Page.text"
    )


class ContextInfo(BaseModel):
    """What was sent to the model, and what it cost to select it."""

    requested: ContextStrategy
    strategy: Literal["full", "retrieve"]
    retriever: str | None = None
    top_k: int | None = None
    query: str | None = None
    chunk_ids: list[str]
    context_tokens: int = Field(description="Estimated tokens of the excerpts sent")
    document_tokens: int = Field(description="Estimated tokens of the whole document")
    document_chunks: int
    retrieval_ms: float
    fallback: Literal["no_hits"] | None = Field(
        default=None,
        description="no_hits: retrieval matched no chunk, so the whole document was sent",
    )


class AskResult(BaseModel):
    question: str
    answer: str | None
    found: bool
    citations: list[CitationCheck]
    citations_valid: bool = Field(
        description="An answer has at least one citation and all are valid; no answer, none"
    )
    needs_review: bool
    review_reasons: list[str] = Field(default_factory=list)
    context: ContextInfo
    provider: str | None = None
    model: str | None = None
    attempts: int
    used_fallback: bool = False
    usage: UsageSummary
    calls: list[CallRecord] = Field(default_factory=list)
