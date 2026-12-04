"""Vector storage for the semantic cache (M4.2, REQ-SC-08, ADR-004, ADR-010).

The semantic cache talks only to ``VectorStore``, so backends are swappable. Every entry lives
in a ``scope`` (the exact-match key: tenant, fingerprint and history hash, built in M4.3) and has
an ``expires_at``. A query never crosses scopes and never returns an expired entry, even before
``purge_expired`` has removed it (REQ-SC-05).

Backends:
- ``InMemoryVectorStore``: exact cosine search, for tests and ``PCG_VECTOR_BACKEND=memory``.
- ``QdrantVectorStore``: Qdrant server or Qdrant Cloud (``PCG_VECTOR_URL`` starting with
  ``http``), or Qdrant local mode in-process (any other value: a directory, or ``:memory:``).

Vectors must be unit length (``pcg.embedding`` guarantees it), so cosine is the score. Calls are
synchronous; async callers use ``asyncio.to_thread``.
"""

import math
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Lock
from typing import Any, Protocol, runtime_checkable

Scalar = str | int | float | bool
Meta = Mapping[str, Scalar]

DEFAULT_COLLECTION = "pcg_semantic"
# Payload keys reserved by the store; caller metadata may not use them.
RESERVED_KEYS = frozenset({"scope", "expires_at"})


@dataclass(frozen=True)
class VectorHit:
    id: str
    score: float
    meta: dict[str, Scalar]


def _timestamp(value: datetime) -> float:
    if value.tzinfo is None:
        raise ValueError("datetimes must be timezone-aware")
    return value.astimezone(UTC).timestamp()


def _check_id(entry_id: str) -> str:
    """Entry ids are UUIDs (Qdrant accepts only UUIDs or integers as point ids)."""
    return str(uuid.UUID(entry_id))


def _check_meta(meta: Meta) -> dict[str, Scalar]:
    clash = RESERVED_KEYS & set(meta)
    if clash:
        raise ValueError(f"metadata keys reserved by the store: {sorted(clash)}")
    for key, value in meta.items():
        if not isinstance(value, str | int | float | bool):
            raise ValueError(f"metadata value for {key!r} must be a scalar")
    return dict(meta)


def _check_vector(vector: Sequence[float], dim: int) -> list[float]:
    if len(vector) != dim:
        raise ValueError(f"vector has {len(vector)} dimensions, store expects {dim}")
    values = [float(value) for value in vector]
    if not all(math.isfinite(value) for value in values):
        raise ValueError("vector contains non-finite values")
    return values


def _check_scope(scope: str) -> str:
    if not scope:
        raise ValueError("scope must be non-empty")
    return scope


@runtime_checkable
class VectorStore(Protocol):
    @property
    def dim(self) -> int: ...

    def upsert(
        self,
        scope: str,
        entry_id: str,
        vector: Sequence[float],
        *,
        expires_at: datetime,
        meta: Meta | None = None,
    ) -> None:
        """Insert or replace one entry."""
        ...

    def query(
        self,
        scope: str,
        vector: Sequence[float],
        *,
        now: datetime,
        top_k: int = 1,
        min_score: float | None = None,
        where: Meta | None = None,
    ) -> list[VectorHit]:
        """Best matches in ``scope`` that are unexpired at ``now`` and match every ``where``
        key exactly, highest score first."""
        ...

    def delete(
        self, scope: str, *, entry_ids: Sequence[str] | None = None, where: Meta | None = None
    ) -> None:
        """Delete by ids, or by metadata match, or (neither given) the whole scope."""
        ...

    def purge_expired(self, now: datetime) -> int:
        """Remove every entry, in every scope, that expired at or before ``now``."""
        ...

    def count(self, scope: str | None = None) -> int:
        """Entries stored, expired or not; all scopes when ``scope`` is None."""
        ...


@dataclass
class _Entry:
    scope: str
    vector: list[float]
    expires_at: float
    meta: dict[str, Scalar]


class InMemoryVectorStore:
    """Exact search over a dict. Thread-safe."""

    def __init__(self, dim: int) -> None:
        if dim <= 0:
            raise ValueError("dim must be positive")
        self._dim = dim
        self._entries: dict[str, _Entry] = {}
        self._lock = Lock()

    @property
    def dim(self) -> int:
        return self._dim

    def upsert(
        self,
        scope: str,
        entry_id: str,
        vector: Sequence[float],
        *,
        expires_at: datetime,
        meta: Meta | None = None,
    ) -> None:
        entry = _Entry(
            _check_scope(scope),
            _check_vector(vector, self._dim),
            _timestamp(expires_at),
            _check_meta(meta or {}),
        )
        with self._lock:
            self._entries[_check_id(entry_id)] = entry

    def query(
        self,
        scope: str,
        vector: Sequence[float],
        *,
        now: datetime,
        top_k: int = 1,
        min_score: float | None = None,
        where: Meta | None = None,
    ) -> list[VectorHit]:
        if top_k <= 0:
            raise ValueError("top_k must be positive")
        query = _check_vector(vector, self._dim)
        current = _timestamp(now)
        wanted = dict(where or {})
        with self._lock:
            candidates = [
                (entry_id, entry)
                for entry_id, entry in self._entries.items()
                if entry.scope == scope
                and entry.expires_at > current
                and all(entry.meta.get(key) == value for key, value in wanted.items())
            ]
        hits = [
            VectorHit(
                entry_id,
                sum(a * b for a, b in zip(query, entry.vector, strict=True)),
                dict(entry.meta),
            )
            for entry_id, entry in candidates
        ]
        if min_score is not None:
            hits = [hit for hit in hits if hit.score >= min_score]
        hits.sort(key=lambda hit: hit.score, reverse=True)
        return hits[:top_k]

    def delete(
        self, scope: str, *, entry_ids: Sequence[str] | None = None, where: Meta | None = None
    ) -> None:
        ids = None if entry_ids is None else {_check_id(entry_id) for entry_id in entry_ids}
        wanted = dict(where or {})
        with self._lock:
            for entry_id in [
                entry_id
                for entry_id, entry in self._entries.items()
                if entry.scope == scope
                and (ids is None or entry_id in ids)
                and all(entry.meta.get(key) == value for key, value in wanted.items())
            ]:
                del self._entries[entry_id]

    def purge_expired(self, now: datetime) -> int:
        current = _timestamp(now)
        with self._lock:
            expired = [i for i, entry in self._entries.items() if entry.expires_at <= current]
            for entry_id in expired:
                del self._entries[entry_id]
        return len(expired)

    def count(self, scope: str | None = None) -> int:
        with self._lock:
            return sum(1 for entry in self._entries.values() if scope in (None, entry.scope))


class QdrantVectorStore:
    """One Qdrant collection (cosine distance) with keyword-indexed ``scope`` and
    float-indexed ``expires_at`` payload fields. Created on first use if missing."""

    def __init__(
        self,
        dim: int,
        *,
        location: str,
        api_key: str | None = None,
        collection: str = DEFAULT_COLLECTION,
        index_keys: Sequence[str] = (),
        client: Any = None,
    ) -> None:
        if dim <= 0:
            raise ValueError("dim must be positive")
        self._dim = dim
        self._collection = collection
        # Qdrant Cloud's strict mode refuses filters on unindexed payload fields, so every
        # metadata key used in ``where`` must be listed here.
        self._index_keys = tuple(index_keys)
        if client is None:
            from qdrant_client import QdrantClient

            if location.startswith(("http://", "https://")):
                client = QdrantClient(url=location, api_key=api_key, timeout=10)
            elif location == ":memory:":
                client = QdrantClient(location=":memory:")
            else:
                client = QdrantClient(path=location)
        self._client = client
        self._ensure_collection()

    @property
    def dim(self) -> int:
        return self._dim

    def _ensure_collection(self) -> None:
        from qdrant_client import models

        if self._client.collection_exists(self._collection):
            info = self._client.get_collection(self._collection)
            size = info.config.params.vectors.size
            if size != self._dim:
                raise ValueError(
                    f"collection {self._collection!r} has {size}-dimension vectors, "
                    f"embedder produces {self._dim}"
                )
            return
        self._client.create_collection(
            self._collection,
            vectors_config=models.VectorParams(size=self._dim, distance=models.Distance.COSINE),
        )
        self._client.create_payload_index(
            self._collection, "scope", field_schema=models.PayloadSchemaType.KEYWORD
        )
        self._client.create_payload_index(
            self._collection, "expires_at", field_schema=models.PayloadSchemaType.FLOAT
        )
        for key in self._index_keys:
            self._client.create_payload_index(
                self._collection, key, field_schema=models.PayloadSchemaType.KEYWORD
            )

    def _filter(self, scope: str | None, where: Meta | None, now: float | None) -> Any:
        from qdrant_client import models

        must: list[Any] = []
        if scope is not None:
            must.append(models.FieldCondition(key="scope", match=models.MatchValue(value=scope)))
        for key, value in (where or {}).items():
            if isinstance(value, float):
                must.append(
                    models.FieldCondition(key=key, range=models.Range(gte=value, lte=value))
                )
            else:
                must.append(models.FieldCondition(key=key, match=models.MatchValue(value=value)))
        if now is not None:
            must.append(models.FieldCondition(key="expires_at", range=models.Range(gt=now)))
        return models.Filter(must=must)

    def upsert(
        self,
        scope: str,
        entry_id: str,
        vector: Sequence[float],
        *,
        expires_at: datetime,
        meta: Meta | None = None,
    ) -> None:
        from qdrant_client import models

        payload: dict[str, Scalar] = {
            **_check_meta(meta or {}),
            "scope": _check_scope(scope),
            "expires_at": _timestamp(expires_at),
        }
        point = models.PointStruct(
            id=_check_id(entry_id), vector=_check_vector(vector, self._dim), payload=payload
        )
        self._client.upsert(self._collection, points=[point], wait=True)

    def query(
        self,
        scope: str,
        vector: Sequence[float],
        *,
        now: datetime,
        top_k: int = 1,
        min_score: float | None = None,
        where: Meta | None = None,
    ) -> list[VectorHit]:
        if top_k <= 0:
            raise ValueError("top_k must be positive")
        response = self._client.query_points(
            self._collection,
            query=_check_vector(vector, self._dim),
            query_filter=self._filter(scope, where, _timestamp(now)),
            limit=top_k,
            score_threshold=min_score,
            with_payload=True,
        )
        hits = []
        for point in response.points:
            meta = {k: v for k, v in (point.payload or {}).items() if k not in RESERVED_KEYS}
            hits.append(VectorHit(str(point.id), float(point.score), meta))
        return hits

    def delete(
        self, scope: str, *, entry_ids: Sequence[str] | None = None, where: Meta | None = None
    ) -> None:
        from qdrant_client import models

        condition = self._filter(scope, where, None)
        if entry_ids is not None:
            condition.must.append(
                models.HasIdCondition(has_id=[_check_id(entry_id) for entry_id in entry_ids])
            )
        self._client.delete(
            self._collection, points_selector=models.FilterSelector(filter=condition), wait=True
        )

    def purge_expired(self, now: datetime) -> int:
        from qdrant_client import models

        expired = models.Filter(
            must=[models.FieldCondition(key="expires_at", range=models.Range(lte=_timestamp(now)))]
        )
        count = int(self._client.count(self._collection, count_filter=expired, exact=True).count)
        if count:
            self._client.delete(
                self._collection, points_selector=models.FilterSelector(filter=expired), wait=True
            )
        return count

    def count(self, scope: str | None = None) -> int:
        result = self._client.count(
            self._collection, count_filter=self._filter(scope, None, None), exact=True
        )
        return int(result.count)

    def close(self) -> None:
        self._client.close()


def make_vector_store(
    backend: str,
    dim: int,
    *,
    url: str | None = None,
    api_key: str | None = None,
    collection: str = DEFAULT_COLLECTION,
    index_keys: Sequence[str] = (),
) -> VectorStore:
    if backend == "memory":
        return InMemoryVectorStore(dim)
    if backend == "qdrant":
        if not url:
            raise ValueError("PCG_VECTOR_URL is required for the qdrant backend")
        return QdrantVectorStore(
            dim, location=url, api_key=api_key, collection=collection, index_keys=index_keys
        )
    raise NotImplementedError(f"vector backend {backend!r} is not implemented yet")


__all__ = [
    "DEFAULT_COLLECTION",
    "RESERVED_KEYS",
    "InMemoryVectorStore",
    "Meta",
    "QdrantVectorStore",
    "Scalar",
    "VectorHit",
    "VectorStore",
    "make_vector_store",
]
