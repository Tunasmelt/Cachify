"""Semantic cache lookup and write (M4.4, REQ-SC-01..05, REQ-SC-07, ADR-021).

Both calls are synchronous and blocking (embedding, vector store, database), so the gateway
runs them off the event loop and behind its fail-open guard.

- ``lookup`` embeds the final user turn, asks the vector store for the nearest live entry in
  the request's scope, and returns the stored body when its score reaches the route threshold.
  The best score is reported on a miss too, for calibration (REQ-OBS-01).
- ``write`` stores the body first and the vector second, so a vector hit always has a body; a
  body that has expired or is missing turns a hit into a miss.

Nothing written here holds prompt text: the vector store gets the embedding plus hashes, and the
database gets the response body (ADR-021).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pcg.embedding import Embedder
from pcg.fingerprint import POLICY_VERSION, SemanticKey
from pcg.store import RequestStore, SemanticResponse
from pcg.vectorstore import VectorStore

# Metadata keys filtered on (invalidation by fingerprint, M4.5); Qdrant indexes them.
INDEX_KEYS = ("fingerprint",)


@dataclass(frozen=True)
class Lookup:
    vector: list[float]
    similarity: float | None  # best live score in scope, or None when the scope is empty
    entry_id: str | None  # set only on a hit
    body: str | None  # set only on a hit

    @property
    def hit(self) -> bool:
        return self.body is not None


class SemanticCache:
    def __init__(
        self,
        embedder: Embedder,
        vectors: VectorStore,
        store: RequestStore,
        *,
        ttl_s: int,
        threshold: float,
        thresholds: Mapping[str, float] | None = None,
    ) -> None:
        if vectors.dim != embedder.dim:
            raise ValueError(
                f"vector store has {vectors.dim} dimensions, the embedder {embedder.dim}"
            )
        self.embedder = embedder
        self.vectors = vectors
        self.store = store
        self.ttl = timedelta(seconds=ttl_s)
        self.threshold = threshold
        self.thresholds = dict(thresholds or {})

    def threshold_for(self, upstream: str) -> float:
        return self.thresholds.get(upstream, self.threshold)

    def embed(self, text: str) -> list[float]:
        (vector,) = self.embedder.embed([text])
        return vector

    def lookup(
        self,
        key: SemanticKey,
        *,
        tenant_hash: str,
        upstream: str,
        now: datetime | None = None,
    ) -> Lookup:
        now = now or datetime.now(UTC)
        vector = self.embed(key.query_text)
        hits = self.vectors.query(key.scope, vector, now=now, top_k=1)
        if not hits:
            return Lookup(vector, None, None, None)
        best = hits[0]
        if best.score < self.threshold_for(upstream):
            return Lookup(vector, best.score, None, None)
        body = self.store.semantic_body(best.id, tenant_hash, key.scope, now.isoformat())
        if body is None:
            return Lookup(vector, best.score, None, None)
        return Lookup(vector, best.score, best.id, body)

    def write(
        self,
        key: SemanticKey,
        body: str,
        *,
        tenant_hash: str,
        upstream: str,
        wire_format: str,
        model: str,
        vector: Sequence[float] | None = None,
        tags: Sequence[str] = (),
        now: datetime | None = None,
    ) -> str:
        now = now or datetime.now(UTC)
        expires_at = now + self.ttl
        entry_id = str(uuid4())
        self.store.put_semantic_response(
            SemanticResponse(
                id=entry_id,
                created_at=now.isoformat(),
                expires_at=expires_at.isoformat(),
                tenant_hash=tenant_hash,
                scope=key.scope,
                fingerprint=key.fingerprint,
                upstream=upstream,
                wire_format=wire_format,
                model=model,
                policy_version=POLICY_VERSION,
                embed_model=self.embedder.model_id,
                body=body,
            ),
            tags,
        )
        try:
            self.vectors.upsert(
                key.scope,
                entry_id,
                list(vector) if vector is not None else self.embed(key.query_text),
                expires_at=expires_at,
                meta={"fingerprint": key.fingerprint, "policy": POLICY_VERSION},
            )
        except Exception:
            self.store.delete_semantic_response(entry_id)
            raise
        return entry_id

    def invalidate(
        self,
        *,
        fingerprint: str | None = None,
        tags: Sequence[str] = (),
        entry_ids: Sequence[str] = (),
    ) -> int:
        """Delete every entry matching all the given selectors (REQ-SC-06); the number deleted.

        Vectors go first: if that fails nothing is deleted, and if the body delete then fails
        the bodies are unreachable, so a stale answer is never served either way."""
        entries = self.store.find_semantic_entries(
            fingerprint=fingerprint, tags=tags, entry_ids=entry_ids
        )
        by_scope: dict[str, list[str]] = {}
        for entry_id, scope in entries:
            by_scope.setdefault(scope, []).append(entry_id)
        for scope, ids in by_scope.items():
            self.vectors.delete(scope, entry_ids=ids)
        return self.store.delete_semantic_responses([entry_id for entry_id, _ in entries])

    def purge_expired(self, now: datetime | None = None) -> tuple[int, int]:
        """The cleanup job (REQ-SC-05): (bodies, vectors) removed that expired by ``now``."""
        now = now or datetime.now(UTC)
        vectors = self.vectors.purge_expired(now)
        bodies = self.store.purge_expired_semantic(now.isoformat())
        return bodies, vectors


__all__ = ["INDEX_KEYS", "Lookup", "SemanticCache"]
