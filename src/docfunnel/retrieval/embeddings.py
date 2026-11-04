"""Text embeddings for dense retrieval, on the CPU (optional extra ``retrieve``).

The default is ``model2vec`` with ``minishlab/potion-base-8M`` (both MIT): a *static*
embedding model, i.e. a token-embedding table distilled from a sentence transformer
and averaged at inference. It needs only numpy (no torch, no ONNX), is ~30 MB, loads in
seconds and embeds thousands of chunks per second on one core, at some quality cost
against a transformer encoder. The model is fetched from the Hugging Face Hub on first
use and cached by ``huggingface_hub``; any other model2vec model can be named instead.
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import cache
from typing import Any, Protocol

DEFAULT_EMBEDDING_MODEL = "minishlab/potion-base-8M"


class MissingEmbeddingDependencyError(ImportError):
    """Dense retrieval was requested without the ``retrieve`` extra."""


class Embedder(Protocol):
    name: str

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class Model2VecEmbedder:
    def __init__(self, model_name: str = DEFAULT_EMBEDDING_MODEL) -> None:
        try:
            from model2vec import StaticModel
        except ImportError as exc:
            raise MissingEmbeddingDependencyError(
                "dense and hybrid retrieval need the 'retrieve' extra: uv sync --extra retrieve"
            ) from exc
        self.name = model_name
        self._model: Any = StaticModel.from_pretrained(model_name)

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = self._model.encode(list(texts)).tolist()
        return vectors


@cache
def load_embedder(model_name: str = DEFAULT_EMBEDDING_MODEL) -> Embedder:
    """One loaded model per process and name."""
    return Model2VecEmbedder(model_name)


def dense_available(model_name: str = DEFAULT_EMBEDDING_MODEL) -> bool:
    """True when the extra is installed and the model loads (it may need a download)."""
    try:
        load_embedder(model_name)
    except Exception:  # missing extra, no network, unknown model
        return False
    return True
