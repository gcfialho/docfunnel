"""Check every citation in code: does the quote really appear in the chunk it names?

The model returns ``evidence: [{chunk_id, quote}]`` inside its structured output (native
citation APIs do not combine with structured output on every provider, and this works
the same on all of them). For each item:

1. the chunk id must be one of the excerpts that were **shown** (an id from elsewhere in
   the document, or an invented one, is invalid);
2. the quote must occur in that chunk: verbatim (``exact``), after folding case,
   whitespace, quotes and dashes (``normalized``), or, for quotes of 12+ characters, as
   a fuzzy partial match with a score of at least 90 (``fuzzy``, OCR-level noise) whose
   digits are exactly those of the quote. A quote that changes an amount, a date or a
   count by one character is close in edit distance but says something else.

A valid quote is mapped back to its page and character span, so the answer can be
highlighted in the source. Invalid citations are returned with the reason, and the
service flags the answer for review.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from rapidfuzz import fuzz

from docfunnel.ask.schema import CitationCheck, CitationProblem, Evidence, MatchKind
from docfunnel.retrieval.chunking import Chunk

FUZZY_MIN_SCORE = 90.0
FUZZY_MIN_CHARS = 12
_DIGITS = re.compile(r"\d+")

# Typographic quotes, dashes and no-break spaces fold to their ASCII forms.
_TRANSLATE = str.maketrans(
    dict.fromkeys(map(chr, (0x2018, 0x2019, 0x00B4, 0x0060)), "'")
    | dict.fromkeys(map(chr, (0x201C, 0x201D, 0x201E)), '"')
    | dict.fromkeys(map(chr, (0x2013, 0x2014, 0x2212)), "-")
    | {chr(0x00A0): " "}
)


def normalize_with_map(text: str) -> tuple[str, list[int]]:
    """Case-folded text with unified quotes/dashes and single spaces, plus, for every
    output character, the index of the input character it came from."""
    out: list[str] = []
    origin: list[int] = []
    pending_space = False
    for index, char in enumerate(text.translate(_TRANSLATE)):
        if char.isspace():
            pending_space = bool(out)
            continue
        if pending_space:
            out.append(" ")
            origin.append(index)
            pending_space = False
        for folded in char.casefold():
            out.append(folded)
            origin.append(index)
    return "".join(out), origin


def normalize_text(text: str) -> str:
    return normalize_with_map(text)[0]


def locate_quote(quote: str, text: str) -> tuple[MatchKind, float, tuple[int, int] | None]:
    """``(match_kind, score, span)`` of ``quote`` inside ``text``; span is ``None`` if absent."""
    position = text.find(quote)
    if position >= 0 and quote:
        return "exact", 100.0, (position, position + len(quote))
    norm_quote = normalize_text(quote)
    if not norm_quote:
        return "none", 0.0, None
    norm_text, origin = normalize_with_map(text)
    position = norm_text.find(norm_quote)
    if position >= 0:
        end = position + len(norm_quote) - 1
        return "normalized", 100.0, (origin[position], origin[end] + 1)
    if len(norm_quote) >= FUZZY_MIN_CHARS and norm_text:
        alignment = fuzz.partial_ratio_alignment(norm_quote, norm_text)
        if alignment is not None and alignment.score >= FUZZY_MIN_SCORE:
            start, stop = alignment.dest_start, max(alignment.dest_end - 1, alignment.dest_start)
            matched = norm_text[start : stop + 1]
            if _DIGITS.findall(matched) == _DIGITS.findall(norm_quote):
                return "fuzzy", round(alignment.score, 1), (origin[start], origin[stop] + 1)
        score = alignment.score if alignment is not None else 0.0
        return "none", round(score, 1), None
    return "none", 0.0, None


def _invalid(evidence: Evidence, problem: CitationProblem, score: float = 0.0) -> CitationCheck:
    return CitationCheck(
        chunk_id=evidence.chunk_id,
        quote=evidence.quote,
        valid=False,
        match="none",
        score=score,
        problem=problem,
    )


def verify_citation(
    evidence: Evidence, shown: Mapping[str, Chunk], document: Mapping[str, Chunk] | None = None
) -> CitationCheck:
    chunk = shown.get(evidence.chunk_id)
    if chunk is None:
        known = document is not None and evidence.chunk_id in document
        return _invalid(evidence, "not_in_context" if known else "unknown_chunk")
    if not evidence.quote.strip():
        return _invalid(evidence, "empty_quote")
    kind, score, span = locate_quote(evidence.quote, chunk.text)
    if span is None:
        return _invalid(evidence, "quote_not_found", score)
    offset = chunk.char_span[0]
    return CitationCheck(
        chunk_id=evidence.chunk_id,
        quote=evidence.quote,
        valid=True,
        match=kind,
        score=score,
        page=chunk.page,
        char_span=(offset + span[0], offset + span[1]),
    )


def verify_citations(
    evidence: Iterable[Evidence],
    shown: Iterable[Chunk],
    document: Iterable[Chunk] | None = None,
) -> list[CitationCheck]:
    shown_by_id = {c.id: c for c in shown}
    document_by_id = {c.id: c for c in document} if document is not None else None
    return [verify_citation(e, shown_by_id, document_by_id) for e in evidence]
