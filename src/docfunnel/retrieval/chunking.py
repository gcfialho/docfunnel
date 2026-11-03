"""Layout-aware chunking: ``ParsedDocument -> [Chunk]`` with page numbers and spans.

A chunk is what retrieval ranks and what an answer cites, so it must map back to
the page exactly. The rules:

* **Never cross a page.** Every chunk lives on one page, and its ``char_span`` is a
  slice of ``Page.text``: ``page.text[start:end] == chunk.text`` always holds, so a
  quote found inside a chunk maps to a page and an offset without any search.
* **Never split a block or a visual row.** Chunks are built from whole rows of
  blocks (a text-layer row can be several runs: a description and its amounts).
* **Keep sections and tables apart.** A heading (``3. Fees and Payment``, an
  all-caps title, ``Schedule A``) starts a new chunk and names the section of the
  chunks after it, across pages. A table (a header row followed by rows that end in
  two or more numbers) gets chunks of its own; a table too long for one chunk is cut
  between rows, and every piece carries the header row as context.
* **Pack small paragraphs together** until the token budget is reached; paragraph
  breaks (from the layout, or blank lines in plain text) are the preferred cut points.

Chunk ids are ``{doc_id}:p{page}:b{first}-{last}`` (block positions on the page), so
the same parse always gives the same ids, and an id says where it points.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from docfunnel.parse.markdown import block_groups, row_text
from docfunnel.parse.model import Block, Page, ParsedDocument, Source
from docfunnel.providers.base import estimate_tokens

DEFAULT_CHUNK_TOKENS = 200
"""Default budget per chunk, in estimated tokens (~4 characters each)."""

ChunkKind = Literal["text", "table"]

_NUMBER = r"[-+]?(?:[$£€]|R\$)?\s?\d[\d.,]*(?:\s?€)?(?=\s|$)"
_TABLE_ROW = re.compile(rf"\S.*?(?:\s+{_NUMBER}){{2,}}\s*$")
_CLAUSE_HEADING = re.compile(r"^(?:\d{1,2}|[IVX]{1,4})\.\s+[A-Z][^.:;]{1,60}$")
_NAMED_HEADING = re.compile(r"^(?:Schedule|Annex|Appendix|Exhibit|Part)\s+\w+\b[^.:;]{0,60}$")


class Chunk(BaseModel):
    """A contiguous slice of one page: the unit of retrieval and of citation."""

    id: str = Field(description='"{doc_id}:p{page}:b{first}-{last}" (block positions)')
    doc_id: str
    index: int = Field(ge=0, description="Position in the document, 0-based")
    page: int = Field(ge=1)
    kind: ChunkKind
    section: str | None = None
    table_header: str | None = Field(
        default=None, description="Header row of the table this chunk belongs to"
    )
    block_ids: list[str]
    char_span: tuple[int, int] = Field(description="(start, end) into Page.text")
    text: str
    tokens: int
    source: Source

    def label(self) -> str:
        """Context line shown before the chunk to the retriever and the model."""
        parts = [self.id, f"page {self.page}"]
        if self.section:
            parts.append(f"section: {self.section}")
        if self.kind == "table" and self.table_header:
            parts.append(f"table: {self.table_header}")
        return " | ".join(parts)

    def search_text(self) -> str:
        """What the retrievers index: the section and table header add context words."""
        context = " ".join(p for p in (self.section, self.table_header) if p)
        return f"{context}\n{self.text}" if context else self.text


def is_table_row(text: str) -> bool:
    """A row that ends in two or more numbers (quantity, unit price, amount)."""
    return bool(_TABLE_ROW.match(text))


def is_heading(text: str, next_text: str | None = None) -> bool:
    """Clause headings, named schedules, all-caps titles, short title-like lines before prose."""
    text = text.strip()
    if not text or len(text) > 70:
        return False
    if _CLAUSE_HEADING.match(text) or _NAMED_HEADING.match(text):
        return True
    letters = [c for c in text if c.isalpha()]
    if len(letters) >= 4 and all(c.isupper() for c in letters) and len(text.split()) <= 6:
        return not any(c.isdigit() for c in text)
    words = text.split()
    return (
        next_text is not None
        and len(words) <= 5
        and text[0].isupper()
        and not any(c.isdigit() or c in ":.;,!?" for c in text)
        and len(next_text) >= 60
        and not is_table_row(next_text)
    )


@dataclass
class _Row:
    blocks: list[Block]
    text: str
    group: int  # paragraph index on the page (from the layout)
    first: int  # block positions on the page
    last: int


@dataclass
class _Segment:
    kind: ChunkKind
    section: str | None
    header: str | None
    rows: list[_Row] = field(default_factory=list)

    @property
    def chars(self) -> int:
        return sum(len(row.text) + 1 for row in self.rows) - 1 if self.rows else 0

    @property
    def tokens(self) -> int:
        return estimate_tokens("\n".join(row.text for row in self.rows))


def _page_rows(page: Page) -> list[_Row]:
    position = {block.id: i for i, block in enumerate(page.blocks)}
    rows: list[_Row] = []
    for group_index, group in enumerate(block_groups(page)):
        for row in group:
            indexes = [position[b.id] for b in row]
            rows.append(_Row(row, row_text(row), group_index, min(indexes), max(indexes)))
    rows.sort(key=lambda r: r.blocks[0].char_span[0])
    return rows


def _segments(rows: list[_Row], section: str | None) -> tuple[list[_Segment], str | None]:
    """Cut a page's rows into text / table segments; returns the section open at the end."""
    segments: list[_Segment] = []
    current: _Segment | None = None
    for i, row in enumerate(rows):
        next_text = rows[i + 1].text if i + 1 < len(rows) else None
        table = is_table_row(row.text)
        header = (
            not table
            and next_text is not None
            and is_table_row(next_text)
            and not any(c.isdigit() for c in row.text)
            and len(row.text.split()) >= 2
        )
        if table and current is not None and current.kind == "table":
            current.rows.append(row)
            continue
        if header or table:
            current = _Segment("table", section, row.text if header else None, [row])
            segments.append(current)
            continue
        if is_heading(row.text, next_text):
            section = row.text.strip()
            current = _Segment("text", section, None, [row])
            segments.append(current)
            continue
        new_paragraph = (
            current is None
            or current.kind == "table"
            or current.section != section
            or row.group != current.rows[-1].group
        )
        if new_paragraph:
            current = _Segment("text", section, None, [row])
            segments.append(current)
        else:
            assert current is not None
            current.rows.append(row)
    return segments, section


def _split(segment: _Segment, max_tokens: int) -> list[_Segment]:
    """Cut an oversized segment between rows into pieces of similar size.

    Pieces aim at ``total / ceil(total / max_tokens)``, so a 1.2x-budget table gives two
    halves rather than a full chunk and a sliver. A single huge row stays whole.
    """
    if segment.tokens <= max_tokens:
        return [segment]
    max_chars = max_tokens * 4  # estimate_tokens counts ~4 characters per token
    target = segment.chars / -(-segment.chars // max_chars)
    pieces: list[_Segment] = []
    piece = _Segment(segment.kind, segment.section, segment.header)
    done = 0  # characters in the pieces already closed
    for row in segment.rows:
        size = len(row.text) + 1
        # Cut where the row's midpoint passes the next multiple of the target size.
        boundary = (len(pieces) + 1) * target
        if piece.rows and (
            piece.chars + size > max_chars or done + piece.chars + size / 2 > boundary
        ):
            done += piece.chars + 1
            pieces.append(piece)
            piece = _Segment(segment.kind, segment.section, segment.header)
        piece.rows.append(row)
    pieces.append(piece)
    return pieces


def _pack(segments: list[_Segment], max_tokens: int) -> list[_Segment]:
    """Merge consecutive segments of the same kind and section up to the budget."""
    packed: list[_Segment] = []
    for segment in segments:
        for piece in _split(segment, max_tokens):
            last = packed[-1] if packed else None
            if (
                last is not None
                and last.kind == piece.kind == "text"
                and last.section == piece.section
                and last.tokens + piece.tokens <= max_tokens
            ):
                last.rows.extend(piece.rows)
            else:
                packed.append(piece)
    return packed


def chunk_document(document: ParsedDocument, max_tokens: int = DEFAULT_CHUNK_TOKENS) -> list[Chunk]:
    """Cut a parsed document into page-bounded, layout-aware chunks (see module docstring)."""
    if max_tokens < 16:
        raise ValueError("max_tokens must be at least 16")
    chunks: list[Chunk] = []
    section: str | None = None
    for page in document.pages:
        rows = _page_rows(page)
        if not rows:
            continue
        segments, section = _segments(rows, section)
        for segment in _pack(segments, max_tokens):
            blocks = [block for row in segment.rows for block in row.blocks]
            start = min(b.char_span[0] for b in blocks)
            end = max(b.char_span[1] for b in blocks)
            first = min(row.first for row in segment.rows)
            last = max(row.last for row in segment.rows)
            text = page.text[start:end]
            chunks.append(
                Chunk(
                    id=f"{document.doc_id}:p{page.number}:b{first}-{last}",
                    doc_id=document.doc_id,
                    index=len(chunks),
                    page=page.number,
                    kind=segment.kind,
                    section=segment.section,
                    table_header=segment.header,
                    block_ids=[b.id for b in blocks],
                    char_span=(start, end),
                    text=text,
                    tokens=estimate_tokens(text),
                    source=page.source,
                )
            )
    return chunks
