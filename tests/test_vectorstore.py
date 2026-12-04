import math
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pcg.config import Settings
from pcg.vectorstore import (
    InMemoryVectorStore,
    QdrantVectorStore,
    VectorStore,
    make_vector_store,
)

pytestmark = pytest.mark.semantic

DIM = 4
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)


def unit(*values: float) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values))
    return [v / norm for v in values]


def uid() -> str:
    return str(uuid.uuid4())


@pytest.fixture(params=["memory", "qdrant-local"])
def store(request: pytest.FixtureRequest) -> Iterator[VectorStore]:
    if request.param == "memory":
        yield InMemoryVectorStore(DIM)
        return
    qdrant = QdrantVectorStore(DIM, location=":memory:", index_keys=("tag",))
    yield qdrant
    qdrant.close()


# --- conformance: every backend --------------------------------------------------------------


def test_nearest_match_comes_first(store: VectorStore) -> None:
    near, far = uid(), uid()
    store.upsert("s", near, unit(1, 0.1, 0, 0), expires_at=LATER, meta={"answer": "near"})
    store.upsert("s", far, unit(0, 0, 1, 0), expires_at=LATER, meta={"answer": "far"})
    hits = store.query("s", unit(1, 0, 0, 0), now=NOW, top_k=2)
    assert [hit.id for hit in hits] == [near, far]
    assert hits[0].meta == {"answer": "near"}
    assert hits[0].score == pytest.approx(0.995, abs=1e-3)
    assert hits[1].score == pytest.approx(0.0, abs=1e-6)


def test_identical_vector_scores_one(store: VectorStore) -> None:
    entry = uid()
    store.upsert("s", entry, unit(1, 2, 3, 4), expires_at=LATER)
    (hit,) = store.query("s", unit(1, 2, 3, 4), now=NOW)
    assert hit.id == entry and hit.score == pytest.approx(1.0, abs=1e-6)


def test_queries_never_cross_scopes(store: VectorStore) -> None:
    store.upsert("tenant-a", uid(), unit(1, 0, 0, 0), expires_at=LATER)
    assert store.query("tenant-b", unit(1, 0, 0, 0), now=NOW) == []


def test_expired_entries_are_never_returned(store: VectorStore) -> None:
    store.upsert("s", uid(), unit(1, 0, 0, 0), expires_at=NOW)  # expires exactly now
    store.upsert("s", uid(), unit(1, 0, 0, 0), expires_at=NOW - timedelta(seconds=1))
    assert store.query("s", unit(1, 0, 0, 0), now=NOW, top_k=5) == []
    assert store.count("s") == 2  # still stored until purged


def test_purge_expired_removes_across_scopes(store: VectorStore) -> None:
    alive = uid()
    store.upsert("a", uid(), unit(1, 0, 0, 0), expires_at=NOW)
    store.upsert("b", uid(), unit(0, 1, 0, 0), expires_at=NOW - timedelta(minutes=5))
    store.upsert("b", alive, unit(0, 0, 1, 0), expires_at=LATER)
    assert store.purge_expired(NOW) == 2
    assert store.count() == 1
    assert [hit.id for hit in store.query("b", unit(0, 0, 1, 0), now=NOW)] == [alive]
    assert store.purge_expired(NOW) == 0


def test_where_filters_on_metadata(store: VectorStore) -> None:
    keep = uid()
    store.upsert("s", keep, unit(1, 0, 0, 0), expires_at=LATER, meta={"tag": "faq"})
    store.upsert("s", uid(), unit(1, 0, 0, 0), expires_at=LATER, meta={"tag": "other"})
    hits = store.query("s", unit(1, 0, 0, 0), now=NOW, top_k=5, where={"tag": "faq"})
    assert [hit.id for hit in hits] == [keep]


def test_min_score_and_top_k(store: VectorStore) -> None:
    for vector in (unit(1, 0, 0, 0), unit(1, 1, 0, 0), unit(0, 1, 0, 0)):
        store.upsert("s", uid(), vector, expires_at=LATER)
    assert len(store.query("s", unit(1, 0, 0, 0), now=NOW, top_k=3)) == 3
    assert len(store.query("s", unit(1, 0, 0, 0), now=NOW, top_k=3, min_score=0.5)) == 2
    assert len(store.query("s", unit(1, 0, 0, 0), now=NOW, top_k=1)) == 1


def test_upsert_replaces_an_entry(store: VectorStore) -> None:
    entry = uid()
    store.upsert("s", entry, unit(1, 0, 0, 0), expires_at=LATER, meta={"v": 1})
    store.upsert("s", entry, unit(0, 1, 0, 0), expires_at=LATER, meta={"v": 2})
    assert store.count("s") == 1
    (hit,) = store.query("s", unit(0, 1, 0, 0), now=NOW)
    assert hit.meta == {"v": 2} and hit.score == pytest.approx(1.0, abs=1e-6)


def test_delete_by_ids_by_metadata_and_whole_scope(store: VectorStore) -> None:
    first, second, third = uid(), uid(), uid()
    store.upsert("s", first, unit(1, 0, 0, 0), expires_at=LATER, meta={"tag": "x"})
    store.upsert("s", second, unit(0, 1, 0, 0), expires_at=LATER, meta={"tag": "y"})
    store.upsert("s", third, unit(0, 0, 1, 0), expires_at=LATER, meta={"tag": "y"})
    store.upsert("other", uid(), unit(1, 0, 0, 0), expires_at=LATER, meta={"tag": "y"})
    store.delete("s", entry_ids=[first])
    assert store.count("s") == 2
    store.delete("s", where={"tag": "y"})
    assert store.count("s") == 0
    assert store.count("other") == 1  # other scopes untouched
    store.delete("other")
    assert store.count() == 0


def test_delete_by_id_ignores_other_scopes(store: VectorStore) -> None:
    entry = uid()
    store.upsert("a", entry, unit(1, 0, 0, 0), expires_at=LATER)
    store.delete("b", entry_ids=[entry])
    assert store.count("a") == 1


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"vector": [1.0, 0.0]}, "dimensions"),
        ({"vector": [math.nan, 0, 0, 1]}, "non-finite"),
        ({"entry_id": "not-a-uuid"}, ""),
        ({"expires_at": datetime(2026, 12, 4, 12)}, "timezone-aware"),
        ({"meta": {"scope": "x"}}, "reserved"),
        ({"meta": {"nested": {"a": 1}}}, "scalar"),
        ({"scope": ""}, "non-empty"),
    ],
)
def test_invalid_input_is_rejected(
    store: VectorStore, kwargs: dict[str, object], message: str
) -> None:
    args: dict[str, object] = {
        "scope": "s",
        "entry_id": uid(),
        "vector": unit(1, 0, 0, 0),
        "expires_at": LATER,
        "meta": None,
    }
    args.update(kwargs)
    with pytest.raises(ValueError, match=message):
        store.upsert(
            args["scope"],  # type: ignore[arg-type]
            args["entry_id"],  # type: ignore[arg-type]
            args["vector"],  # type: ignore[arg-type]
            expires_at=args["expires_at"],  # type: ignore[arg-type]
            meta=args["meta"],  # type: ignore[arg-type]
        )


def test_naive_now_and_bad_top_k_are_rejected(store: VectorStore) -> None:
    with pytest.raises(ValueError):
        store.query("s", unit(1, 0, 0, 0), now=datetime(2026, 12, 4))
    with pytest.raises(ValueError):
        store.query("s", unit(1, 0, 0, 0), now=NOW, top_k=0)


def test_backends_satisfy_the_interface(store: VectorStore) -> None:
    assert isinstance(store, VectorStore)
    assert store.dim == DIM


# --- Qdrant specifics -------------------------------------------------------------------------


def test_qdrant_local_mode_persists_to_disk(tmp_path: Path) -> None:
    entry = uid()
    first = QdrantVectorStore(DIM, location=str(tmp_path / "qdrant"))
    first.upsert("s", entry, unit(1, 0, 0, 0), expires_at=LATER)
    first.close()
    reopened = QdrantVectorStore(DIM, location=str(tmp_path / "qdrant"))
    try:
        assert [hit.id for hit in reopened.query("s", unit(1, 0, 0, 0), now=NOW)] == [entry]
    finally:
        reopened.close()


def test_qdrant_rejects_a_collection_of_another_dimension(tmp_path: Path) -> None:
    QdrantVectorStore(DIM, location=str(tmp_path / "q")).close()
    with pytest.raises(ValueError, match="4-dimension"):
        QdrantVectorStore(8, location=str(tmp_path / "q"))


def test_make_vector_store() -> None:
    assert isinstance(make_vector_store("memory", DIM), InMemoryVectorStore)
    qdrant = make_vector_store("qdrant", DIM, url=":memory:")
    assert isinstance(qdrant, QdrantVectorStore)
    qdrant.close()
    with pytest.raises(ValueError, match="PCG_VECTOR_URL"):
        make_vector_store("qdrant", DIM)
    with pytest.raises(NotImplementedError):
        make_vector_store("pinecone", DIM, url="https://x.invalid")


@pytest.mark.qdrant_live
def test_qdrant_cloud_round_trip() -> None:
    """Creates a throwaway collection on the cluster in .env, uses it, and drops it."""
    settings = Settings()
    if not settings.vector_url or not settings.vector_url.startswith("http"):
        pytest.skip("PCG_VECTOR_URL is not a Qdrant Cloud URL")
    api_key = settings.vector_api_key.get_secret_value() if settings.vector_api_key else None
    collection = f"pcg_test_{uuid.uuid4().hex[:8]}"
    store = QdrantVectorStore(
        DIM,
        location=settings.vector_url,
        api_key=api_key,
        collection=collection,
        index_keys=("tag",),
    )
    try:
        entry = uid()
        store.upsert("s", entry, unit(1, 0, 0, 0), expires_at=LATER, meta={"tag": "faq"})
        hits = store.query("s", unit(1, 0, 0, 0), now=NOW, where={"tag": "faq"})
        assert [hit.id for hit in hits] == [entry]
        assert store.query("other", unit(1, 0, 0, 0), now=NOW) == []
        assert store.purge_expired(LATER) == 1
    finally:
        store._client.delete_collection(collection)
        store.close()
