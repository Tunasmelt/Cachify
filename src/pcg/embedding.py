"""Text embeddings for the semantic cache (M4.1, ADR-008).

``Embedder`` is the interface the semantic cache depends on, so an API model can replace the
local one later. The default is a local ONNX model run by fastembed, downloaded at a pinned
repository commit (supply-chain guardrail in SECURITY.md) into ``PCG_EMBED_CACHE_DIR`` on first
use. Vectors are L2-normalized, so cosine similarity is a dot product.

Embedding is CPU-bound and synchronous: async callers must run it off the event loop
(``asyncio.to_thread``).
"""

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from threading import Lock
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class ModelPin:
    repo_id: str  # Hugging Face repository holding the ONNX export fastembed expects
    revision: str  # exact commit, never a branch
    dim: int


# Only pinned models are allowed. Adding one means checking its license, its fastembed name,
# and its dimension, and recording the commit here.
SUPPORTED_MODELS: dict[str, ModelPin] = {
    "BAAI/bge-small-en-v1.5": ModelPin(
        repo_id="Qdrant/bge-small-en-v1.5-onnx-Q",
        revision="aa8f8b060edb00e03bfdd08813a2949946c8ba55",
        dim=384,
    ),
}


class EmbeddingError(RuntimeError):
    """The model could not be loaded or returned something unusable."""


@runtime_checkable
class Embedder(Protocol):
    @property
    def model_id(self) -> str: ...

    @property
    def dim(self) -> int: ...

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """One unit-length vector of ``dim`` floats per text, in order."""
        ...


def normalize(vector: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0 or not math.isfinite(norm):
        raise EmbeddingError("embedding has zero or non-finite length")
    return [float(value) / norm for value in vector]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """Dot product of two unit vectors."""
    if len(a) != len(b):
        raise ValueError("vectors differ in dimension")
    return sum(x * y for x, y in zip(a, b, strict=True))


def _download(pin: ModelPin, cache_dir: str | None, local_files_only: bool) -> str:
    from huggingface_hub import snapshot_download

    return snapshot_download(
        repo_id=pin.repo_id,
        revision=pin.revision,
        cache_dir=cache_dir,
        local_files_only=local_files_only,
    )


def _load_fastembed(model_id: str, model_path: str, cache_dir: str | None) -> Any:
    from fastembed import TextEmbedding

    return TextEmbedding(model_name=model_id, cache_dir=cache_dir, specific_model_path=model_path)


class FastEmbedder:
    """Local embeddings. The model loads once, on first use, under a lock."""

    def __init__(
        self,
        model_id: str = "BAAI/bge-small-en-v1.5",
        *,
        cache_dir: str | None = None,
        local_files_only: bool = False,
        download: Callable[[ModelPin, str | None, bool], str] = _download,
        load: Callable[[str, str, str | None], Any] = _load_fastembed,
    ) -> None:
        pin = SUPPORTED_MODELS.get(model_id)
        if pin is None:
            supported = ", ".join(sorted(SUPPORTED_MODELS))
            raise ValueError(f"unsupported embedding model {model_id!r} (supported: {supported})")
        self._model_id = model_id
        self._pin = pin
        self._cache_dir = cache_dir
        self._local_files_only = local_files_only
        self._download = download
        self._load = load
        self._model: Any = None
        self._lock = Lock()

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def dim(self) -> int:
        return self._pin.dim

    def _ensure_model(self) -> Any:
        with self._lock:
            if self._model is None:
                try:
                    path = self._download(self._pin, self._cache_dir, self._local_files_only)
                    self._model = self._load(self._model_id, path, self._cache_dir)
                except Exception as error:
                    raise EmbeddingError(
                        f"could not load embedding model {self._model_id}"
                    ) from error
            return self._model

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        model = self._ensure_model()
        vectors = [normalize(list(vector)) for vector in model.embed(list(texts))]
        if len(vectors) != len(texts) or any(len(v) != self.dim for v in vectors):
            raise EmbeddingError("embedding model returned the wrong count or dimension")
        return vectors


def make_embedder(model_id: str, cache_dir: str | None = None) -> Embedder:
    return FastEmbedder(model_id, cache_dir=cache_dir)


__all__ = [
    "SUPPORTED_MODELS",
    "Embedder",
    "EmbeddingError",
    "FastEmbedder",
    "ModelPin",
    "cosine",
    "make_embedder",
    "normalize",
]
