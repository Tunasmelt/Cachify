import threading
from collections.abc import Iterator, Sequence
from typing import Any

import pytest

from pcg.embedding import (
    SUPPORTED_MODELS,
    Embedder,
    EmbeddingError,
    FastEmbedder,
    ModelPin,
    cosine,
    make_embedder,
    normalize,
)

pytestmark = pytest.mark.semantic


class FakeModel:
    def __init__(self, dim: int = 384, count_offset: int = 0) -> None:
        self.dim = dim
        self.count_offset = count_offset
        self.calls = 0

    def embed(self, texts: Sequence[str]) -> Iterator[list[float]]:
        self.calls += 1
        for index, text in enumerate([*texts, *(["extra"] * self.count_offset)]):
            yield [float(len(text) + index + 1)] + [1.0] * (self.dim - 1)


def fake_embedder(
    model: FakeModel | None = None, downloads: list[tuple[ModelPin, str | None, bool]] | None = None
) -> FastEmbedder:
    model = model or FakeModel()
    seen = downloads if downloads is not None else []

    def download(pin: ModelPin, cache_dir: str | None, local_only: bool) -> str:
        seen.append((pin, cache_dir, local_only))
        return "/models/pinned"

    def load(model_id: str, path: str, cache_dir: str | None) -> Any:
        assert path == "/models/pinned"
        return model

    return FastEmbedder(cache_dir="/cache", download=download, load=load)


def test_default_model_is_pinned_to_a_commit() -> None:
    pin = SUPPORTED_MODELS["BAAI/bge-small-en-v1.5"]
    assert pin.dim == 384
    assert len(pin.revision) == 40 and all(c in "0123456789abcdef" for c in pin.revision)


def test_download_uses_the_pinned_revision_once() -> None:
    downloads: list[tuple[ModelPin, str | None, bool]] = []
    model = FakeModel()
    embedder = fake_embedder(model, downloads)
    embedder.embed(["a"])
    embedder.embed(["b", "c"])
    assert downloads == [(SUPPORTED_MODELS["BAAI/bge-small-en-v1.5"], "/cache", False)]
    assert model.calls == 2


def test_vectors_are_unit_length_and_in_order() -> None:
    vectors = fake_embedder().embed(["short", "a much longer text"])
    assert len(vectors) == 2
    for vector in vectors:
        assert len(vector) == 384
        assert abs(cosine(vector, vector) - 1.0) < 1e-9
    assert vectors[0] != vectors[1]


def test_empty_input_does_not_load_the_model() -> None:
    downloads: list[tuple[ModelPin, str | None, bool]] = []
    assert fake_embedder(downloads=downloads).embed([]) == []
    assert downloads == []


def test_wrong_dimension_or_count_is_rejected() -> None:
    with pytest.raises(EmbeddingError):
        fake_embedder(FakeModel(dim=10)).embed(["x"])
    with pytest.raises(EmbeddingError):
        fake_embedder(FakeModel(count_offset=1)).embed(["x"])


def test_load_failure_is_an_embedding_error() -> None:
    def broken(pin: ModelPin, cache_dir: str | None, local_only: bool) -> str:
        raise OSError("offline")

    embedder = FastEmbedder(download=broken)
    with pytest.raises(EmbeddingError) as raised:
        embedder.embed(["x"])
    assert isinstance(raised.value.__cause__, OSError)


def test_unsupported_model_is_rejected() -> None:
    with pytest.raises(ValueError, match="unsupported embedding model"):
        FastEmbedder("some/other-model")


def test_model_loads_once_under_concurrency() -> None:
    downloads: list[tuple[ModelPin, str | None, bool]] = []
    embedder = fake_embedder(downloads=downloads)
    threads = [threading.Thread(target=embedder.embed, args=(["x"],)) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(downloads) == 1


def test_normalize_and_cosine() -> None:
    assert normalize([3.0, 4.0]) == [0.6, 0.8]
    with pytest.raises(EmbeddingError):
        normalize([0.0, 0.0])
    with pytest.raises(EmbeddingError):
        normalize([float("nan"), 1.0])
    with pytest.raises(ValueError):
        cosine([1.0], [1.0, 0.0])


def test_make_embedder_satisfies_the_interface() -> None:
    embedder = make_embedder("BAAI/bge-small-en-v1.5")
    assert isinstance(embedder, Embedder)
    assert embedder.model_id == "BAAI/bge-small-en-v1.5" and embedder.dim == 384


@pytest.mark.embed_live
def test_real_model_ranks_a_paraphrase_above_an_unrelated_text(tmp_path_factory: Any) -> None:
    embedder = FastEmbedder(cache_dir=str(tmp_path_factory.mktemp("models")))
    question, paraphrase, unrelated = embedder.embed(
        [
            "How do I reset my account password?",
            "What are the steps to change my login password?",
            "The quarterly revenue grew by twelve percent.",
        ]
    )
    assert len(question) == 384
    assert cosine(question, paraphrase) > cosine(question, unrelated) + 0.2
