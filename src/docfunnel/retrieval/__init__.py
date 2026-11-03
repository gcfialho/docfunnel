"""Chunking and retrieval over one parsed document (in memory, built per document)."""

from docfunnel.retrieval.chunking import DEFAULT_CHUNK_TOKENS, Chunk, chunk_document

__all__ = ["DEFAULT_CHUNK_TOKENS", "Chunk", "chunk_document"]
