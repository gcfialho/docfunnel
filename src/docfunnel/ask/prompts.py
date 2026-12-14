"""Prompts for ask mode, and the inverse parser the offline fake provider uses.

The document is always shown as labelled excerpts, in document order, whether it is
the whole document (``full``) or the top-k retrieved chunks (``retrieve``)::

    [pdf-002:p2:b3-6 | page 2 | section: 12. Term]
    12. Term
    This Agreement commences on the Effective Date and shall remain in force ...

so the two strategies differ only in *which* chunks are sent, and a citation names a
chunk id in both.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Any

from docfunnel.ask.schema import AskAnswer
from docfunnel.extract.prompts import DOCUMENT_CLOSE, DOCUMENT_OPEN, strict_schema

if TYPE_CHECKING:
    from docfunnel.retrieval.chunking import Chunk

ASK_PROMPT_VERSION = "ask-v1"
QUESTION_OPEN = "<question>"
QUESTION_CLOSE = "</question>"

_SYSTEM = """\
You answer questions about one document, using only the excerpts you are given.

Return ONLY a JSON object that conforms to this JSON Schema (no prose, no markdown):
{schema}

Rules:
- Use only the excerpts. If they do not contain the answer, return "answer": null and
  "evidence": []. Do not guess and do not use outside knowledge.
- answer: short, the value as printed in the document (an amount with its currency
  symbol, a date as written, a name, "30 days"). No explanation.
- evidence: at least one item for a non-null answer. chunk_id is the id at the start of
  the excerpt label in square brackets (for example "doc:p2:b3-6"). quote is copied
  character for character from that excerpt: a short span (one line or sentence) that
  contains the answer. Never cite an id that is not shown.
"""

_USER = """\
Answer the question from the document excerpts.
{question_open}
{question}
{question_close}
{document_open}
{excerpts}
{document_close}"""


@cache
def _schema_json() -> str:
    schema = strict_schema(AskAnswer)
    # The class docstrings are for developers; the field descriptions are enough here.
    schema.pop("description", None)
    schema["properties"]["evidence"]["items"].pop("description", None)
    return json.dumps(schema, separators=(",", ":"))


def ask_output_schema() -> dict[str, Any]:
    """The answer schema for native structured output (a fresh copy on every call)."""
    schema: dict[str, Any] = json.loads(_schema_json())
    return schema


@cache
def ask_system_prompt() -> str:
    return _SYSTEM.format(schema=_schema_json())


def format_excerpts(chunks: Sequence[Chunk]) -> str:
    return "\n\n".join(f"[{chunk.label()}]\n{chunk.text}" for chunk in chunks)


def ask_user_prompt(question: str, chunks: Sequence[Chunk]) -> str:
    return _USER.format(
        question_open=QUESTION_OPEN,
        question=question.strip(),
        question_close=QUESTION_CLOSE,
        document_open=DOCUMENT_OPEN,
        excerpts=format_excerpts(chunks),
        document_close=DOCUMENT_CLOSE,
    )


# ---- inverse, for the fake provider ---------------------------------------------------

_LABEL = re.compile(r"^\[(?P<id>\S+) \| page (?P<page>\d+)(?: \|[^\n]*)?\]$", re.MULTILINE)


@dataclass(frozen=True)
class Excerpt:
    chunk_id: str
    page: int
    text: str


def parse_ask_prompt(prompt: str) -> tuple[str, list[Excerpt]] | None:
    """``(question, excerpts)`` from an ask user prompt, or ``None`` for other prompts."""
    if QUESTION_OPEN not in prompt or DOCUMENT_OPEN not in prompt:
        return None
    question = prompt[
        prompt.index(QUESTION_OPEN) + len(QUESTION_OPEN) : prompt.index(QUESTION_CLOSE)
    ].strip()
    body = prompt[prompt.index(DOCUMENT_OPEN) + len(DOCUMENT_OPEN) : prompt.rfind(DOCUMENT_CLOSE)]
    labels = list(_LABEL.finditer(body))
    excerpts = []
    for i, label in enumerate(labels):
        last = i + 1 == len(labels)
        text = body[label.end() + 1 : len(body) if last else labels[i + 1].start()]
        text = text.removesuffix("\n") if last else text.removesuffix("\n\n")
        excerpts.append(Excerpt(label["id"], int(label["page"]), text))
    return question, excerpts
