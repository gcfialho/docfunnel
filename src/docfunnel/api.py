"""HTTP API (FastAPI).

``POST /extract`` and ``POST /ask`` accept either inline ``text`` or a ``path`` to a file
inside the directory configured by ``DOCFUNNEL_INPUT_DIR`` (disabled when unset, so the
API cannot be used to read arbitrary files from the host).
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Self

from fastapi import Depends, FastAPI, HTTPException, status
from pydantic import BaseModel, Field, model_validator

from docfunnel import __version__
from docfunnel.ask import AskOptions, AskResult, ask
from docfunnel.ask.schema import ContextStrategy
from docfunnel.ask.service import MAX_QUESTION_CHARS
from docfunnel.config import Settings
from docfunnel.extractor import MAX_DOCUMENT_CHARS, Extractor
from docfunnel.loaders import UnsupportedDocumentError, load_document
from docfunnel.parse import parse_file, parse_text
from docfunnel.parse.model import ParsedDocument
from docfunnel.retrieval.chunking import DEFAULT_CHUNK_TOKENS
from docfunnel.retrieval.embeddings import MissingEmbeddingDependencyError
from docfunnel.retrieval.search import RetrieverName
from docfunnel.schema import ExtractionResult
from docfunnel.service import InputPathError, get_extractor, get_settings, resolve_input_path

ASK_MAX_TEXT_CHARS = 2_000_000

app = FastAPI(
    title="docfunnel",
    version=__version__,
    description=(
        "Schema-constrained extraction of receipts and invoices with review routing, and "
        "questions over a document with retrieved context and verified citations."
    ),
)


class ExtractRequest(BaseModel):
    text: str | None = Field(
        default=None,
        max_length=MAX_DOCUMENT_CHARS,
        description="Raw document text (e.g. OCR output).",
    )
    path: str | None = Field(
        default=None, description="File (txt/pdf/image) relative to DOCFUNNEL_INPUT_DIR."
    )

    @model_validator(mode="after")
    def _exactly_one_input(self) -> Self:
        if (self.text is None) == (self.path is None):
            raise ValueError("provide exactly one of 'text' or 'path'")
        return self


class Health(BaseModel):
    status: str
    version: str
    provider: str
    model: str


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    text: str | None = Field(
        default=None,
        max_length=ASK_MAX_TEXT_CHARS,
        description="Raw document text; pages may be separated by form feeds (\\f).",
    )
    path: str | None = Field(
        default=None, description="File (txt/pdf/image) relative to DOCFUNNEL_INPUT_DIR."
    )
    context: ContextStrategy = "retrieve"
    retriever: RetrieverName = "bm25"
    top_k: int = Field(default=5, ge=1, le=50)
    chunk_tokens: int = Field(default=DEFAULT_CHUNK_TOKENS, ge=16, le=4000)

    @model_validator(mode="after")
    def _exactly_one_input(self) -> Self:
        if (self.text is None) == (self.path is None):
            raise ValueError("provide exactly one of 'text' or 'path'")
        return self


def _resolve_input(path: str, settings: Settings) -> Path:
    try:
        return resolve_input_path(path, settings)
    except InputPathError as exc:
        code = status.HTTP_403_FORBIDDEN if exc.reason == "forbidden" else 404
        raise HTTPException(code, str(exc)) from exc


@app.get("/health")
def health(settings: Annotated[Settings, Depends(get_settings)]) -> Health:
    provider, model = settings.primary
    return Health(status="ok", version=__version__, provider=provider, model=model)


@app.post("/extract")
def extract(
    request: ExtractRequest,
    extractor: Annotated[Extractor, Depends(get_extractor)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ExtractionResult:
    if request.path is not None:
        try:
            text = load_document(_resolve_input(request.path, settings))
        except UnsupportedDocumentError as exc:
            raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(exc)) from exc
    else:
        text = request.text or ""
    try:
        return extractor.extract(text)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _ask_document(request: AskRequest, settings: Settings) -> ParsedDocument:
    if request.path is None:
        return parse_text((request.text or "").split("\f"), doc_id="text")
    path = _resolve_input(request.path, settings)
    try:
        return parse_file(path)
    except (UnsupportedDocumentError, ImportError) as exc:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(exc)) from exc


@app.post("/ask")
def ask_endpoint(
    request: AskRequest,
    extractor: Annotated[Extractor, Depends(get_extractor)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AskResult:
    """Answer a question about one document, citing chunk ids and verbatim quotes."""
    document = _ask_document(request, settings)
    options = AskOptions(
        context=request.context,
        retriever=request.retriever,
        top_k=request.top_k,
        chunk_tokens=request.chunk_tokens,
    )
    try:
        return ask(document, request.question, extractor, options)
    except MissingEmbeddingDependencyError as exc:
        raise HTTPException(status.HTTP_501_NOT_IMPLEMENTED, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
