from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Lock
from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    Float,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    Text,
    and_,
    cast,
    create_engine,
    event,
    func,
    literal,
    or_,
    select,
)
from sqlalchemy.engine import Engine

metadata = MetaData()
requests = Table(
    "requests",
    metadata,
    Column("id", Text, primary_key=True),
    Column("created_at", Text, nullable=False),
    Column("tenant_hash", Text, nullable=False),
    Column("session_id", Text, nullable=True),
    Column("upstream", Text, nullable=False),
    Column("wire_format", Text, nullable=False),
    Column("cache_mode", Text, nullable=False),
    Column("model", Text, nullable=False),
    Column("stream", Integer, nullable=False),
    Column("upstream_status", Integer, nullable=True),
    Column("complete", Integer, nullable=True),
    Column("truncated", Integer, nullable=False, server_default="0"),
    Column("input_tokens", Integer, nullable=True),
    Column("output_tokens", Integer, nullable=True),
    Column("cache_write_tokens", Integer, nullable=True),
    Column("cache_read_tokens", Integer, nullable=True),
    Column("latency_ms", Float, nullable=False),
    Column("log_mode", Text, nullable=False),
    Column("predecessor_id", Text, nullable=True),
    Column("lineage_source", Text, nullable=True),
    Column("divergence_index", Integer, nullable=True),
    Column("divergence_kind", Text, nullable=True),
    Column("classification", Text, nullable=True),
    Column("diagnosis", Text, nullable=True),
    # hit | miss | bypass | ineligible; null when the semantic cache is off
    Column("semantic", Text, nullable=True),
    Column("similarity", Float, nullable=True),  # best score found, hit or miss
    Column("fingerprint", Text, nullable=True),  # semantic context fingerprint (M5.1)
    Column("semantic_entry_id", Text, nullable=True),  # the entry served, on hits only
    Column("saved_input_tokens", Integer, nullable=True),  # on hits: the original call's prompt
    Column("saved_output_tokens", Integer, nullable=True),  # on hits: its output
    Index("ix_requests_tenant_hash_created_at", "tenant_hash", "created_at"),
    Index("ix_requests_tenant_hash_session_id", "tenant_hash", "session_id", "created_at"),
    Index("ix_requests_created_at", "created_at"),  # the retention job, ADR-038
)
segments = Table(
    "segments",
    metadata,
    Column("request_id", Text, nullable=False),
    Column("idx", Integer, nullable=False),
    Column("kind", Text, nullable=False),
    Column("role", Text, nullable=True),
    Column("raw_hash", Text, nullable=False),
    Column("canon_hash", Text, nullable=False),
    Column("byte_len", Integer, nullable=False),
    Column("has_breakpoint", Boolean, nullable=False),
    PrimaryKeyConstraint("request_id", "idx"),
)
bust_events = Table(
    "bust_events",
    metadata,
    Column("id", Text, primary_key=True),
    Column("request_id", Text, nullable=False),
    Column("created_at", Text, nullable=False),
    Column("segment_idx", Integer, nullable=True),
    Column("diagnosis", Text, nullable=False),
    Column("diff_excerpt", Text, nullable=True),
    Column("est_tokens_lost", Integer, nullable=True),
    Column("expires_at", Text, nullable=True),
    Index("ix_bust_events_request_id", "request_id"),
    Index("ix_bust_events_created_at", "created_at"),
)
# Semantic cache responses (M4.4, ADR-021): the full wire-native body, keyed by the vector entry
# id. No prompt text is kept; the vector store holds only the embedding and hashes.
semantic_responses = Table(
    "semantic_responses",
    metadata,
    Column("id", Text, primary_key=True),
    Column("created_at", Text, nullable=False),
    Column("expires_at", Text, nullable=False),
    Column("tenant_hash", Text, nullable=False),
    Column("scope", Text, nullable=False),
    Column("fingerprint", Text, nullable=False),
    Column("upstream", Text, nullable=False),
    Column("wire_format", Text, nullable=False),
    Column("model", Text, nullable=False),
    Column("policy_version", Text, nullable=False),
    Column("embed_model", Text, nullable=False),
    Column("body", Text, nullable=False),
    Index("ix_semantic_responses_expires_at", "expires_at"),
    Index("ix_semantic_responses_fingerprint", "fingerprint"),
)
# Tags a client attached with ``x-pcg-tags`` (M4.5), for invalidation by tag.
semantic_tags = Table(
    "semantic_tags",
    metadata,
    Column("entry_id", Text, nullable=False),
    Column("tag", Text, nullable=False),
    PrimaryKeyConstraint("entry_id", "tag"),
    Index("ix_semantic_tags_tag", "tag"),
)
_BATCH = 500  # ids per IN (...) clause, well under SQLite's parameter limit
# Semantic hits never reached the provider, so they are left out of lineage.
_NOT_A_HIT = or_(requests.c.semantic.is_(None), requests.c.semantic != "hit")
# A predecessor must have reached the provider and succeeded: a semantic hit never did, and a
# failed call (a 503 the client then retried) has no usage, so it says nothing about the cache.
_A_PREDECESSOR = and_(
    _NOT_A_HIT, requests.c.upstream_status >= 200, requests.c.upstream_status < 300
)


@dataclass(frozen=True)
class RequestRecord:
    id: str
    created_at: str
    tenant_hash: str
    session_id: str | None
    upstream: str
    wire_format: str
    cache_mode: str
    model: str
    stream: int
    upstream_status: int | None
    complete: int | None
    truncated: int
    input_tokens: int | None
    output_tokens: int | None
    cache_write_tokens: int | None
    cache_read_tokens: int | None
    latency_ms: float
    log_mode: str
    predecessor_id: str | None = None
    lineage_source: str | None = None
    divergence_index: int | None = None
    divergence_kind: str | None = None
    classification: str | None = None
    diagnosis: str | None = None
    semantic: str | None = None
    similarity: float | None = None
    fingerprint: str | None = None
    semantic_entry_id: str | None = None
    saved_input_tokens: int | None = None
    saved_output_tokens: int | None = None


@dataclass(frozen=True)
class SemanticResponse:
    id: str
    created_at: str
    expires_at: str
    tenant_hash: str
    scope: str
    fingerprint: str
    upstream: str
    wire_format: str
    model: str
    policy_version: str
    embed_model: str
    body: str


@dataclass(frozen=True)
class PredecessorSummary:
    created_at: str  # completion time; subtract latency_ms for the request start
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    latency_ms: float = 0.0
    model: str | None = None
    divergence_index: int | None = None
    divergence_kind: str | None = None


@dataclass(frozen=True)
class SegmentInfo:
    idx: int
    kind: str
    canon_hash: str


@dataclass(frozen=True)
class BustEvent:
    id: str
    request_id: str
    created_at: str
    segment_idx: int | None
    diagnosis: str
    diff_excerpt: str | None
    est_tokens_lost: int | None
    expires_at: str | None


@dataclass(frozen=True)
class SegmentRow:
    request_id: str
    idx: int
    kind: str
    role: str | None
    raw_hash: str
    canon_hash: str
    byte_len: int
    has_breakpoint: bool


def _sqlite_wal(dbapi_connection: Any, connection_record: object) -> None:
    """WAL journal for file databases (in-memory ones keep their own mode). With WAL,
    ``synchronous=NORMAL`` skips the fsync on each commit: records survive an app crash and
    only a power loss can drop the last few, which suits request telemetry."""
    del connection_record
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
    finally:
        cursor.close()


def _ordered_hashes(joined: str | None) -> list[str]:
    """``"idx:hash,idx:hash,..."`` in any order, back to hashes ordered by index."""
    if not joined:
        return []
    pairs = (item.split(":", 1) for item in joined.split(","))
    return [raw_hash for _, raw_hash in sorted((int(idx), raw_hash) for idx, raw_hash in pairs)]


class RequestStore:
    def __init__(self, db_url: str) -> None:
        sqlite = db_url.startswith("sqlite")
        # SQLite (ADR-030): records are written from worker threads after the response, so a
        # writer waits for the lock (30 s) rather than failing, and WAL lets readers run during
        # a write and avoids rewriting a journal file on every commit.
        connect_args: dict[str, object] = (
            {"check_same_thread": False, "timeout": 30} if sqlite else {}
        )
        self.db_url = db_url
        self.engine: Engine = create_engine(db_url, connect_args=connect_args)
        # SQLite has one writer at a time: record writes queue here, in Python, instead of
        # each holding a pooled connection while waiting for the database lock (ADR-030).
        self.write_lock: AbstractContextManager[object] = Lock() if sqlite else nullcontext()
        if sqlite:
            event.listen(self.engine, "connect", _sqlite_wal)

    def migrate(self, *, quiet: bool = False) -> None:
        """Upgrade to head. ``quiet`` leaves logging configuration alone (no Alembic INFO lines),
        for throwaway databases such as a fixture replay."""
        from alembic import command
        from alembic.config import Config

        root = Path(__file__).resolve().parents[2]
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        config.set_main_option("sqlalchemy.url", self.db_url.replace("%", "%%"))
        config.attributes["skip_logging_config"] = quiet
        command.upgrade(config, "head")

    def insert(
        self,
        record: RequestRecord,
        segment_rows: Sequence[SegmentRow] = (),
        bust_event: BustEvent | None = None,
    ) -> None:
        """Write the request, its segments and its bust event (if any) in one transaction."""
        with self.engine.begin() as connection:
            connection.execute(requests.insert().values(**asdict(record)))
            if segment_rows:
                connection.execute(segments.insert(), [asdict(row) for row in segment_rows])
            if bust_event is not None:
                connection.execute(bust_events.insert().values(**asdict(bust_event)))

    def latest_in_session(self, tenant_hash: str, session_id: str) -> str | None:
        query = (
            select(requests.c.id)
            .where(
                requests.c.tenant_hash == tenant_hash,
                requests.c.session_id == session_id,
                _A_PREDECESSOR,
            )
            .order_by(requests.c.created_at.desc())
            .limit(1)
        )
        with self.engine.connect() as connection:
            return connection.scalar(query)

    def recent_segment_hashes(
        self, tenant_hash: str, model: str, since: str, limit: int
    ) -> list[tuple[str, list[str]]]:
        """Newest-first (request id, ordered raw hashes) of recent same-tenant, same-model rows."""
        recent = (
            select(requests.c.id)
            .where(
                requests.c.tenant_hash == tenant_hash,
                requests.c.model == model,
                requests.c.created_at >= since,
                _A_PREDECESSOR,
            )
            .order_by(requests.c.created_at.desc())
            .limit(limit)
        )
        with self.engine.connect() as connection:
            ids: list[str] = list(connection.scalars(recent))
            if not ids:
                return []
            # One row per request, not one per segment: this runs on every record write, and
            # each fetched row releases and re-takes the GIL, which a busy event loop makes
            # slow (ADR-030). Each hash carries its index, so the aggregate's order is irrelevant.
            tagged = func.aggregate_strings(
                cast(segments.c.idx, Text) + literal(":") + segments.c.raw_hash, ","
            )
            rows = connection.execute(
                select(segments.c.request_id, tagged)
                .where(segments.c.request_id.in_(ids))
                .group_by(segments.c.request_id)
            )
            by_request = {request_id: _ordered_hashes(joined) for request_id, joined in rows}
        return [(request_id, by_request.get(request_id, [])) for request_id in ids]

    def segment_hashes(self, request_id: str) -> list[tuple[str, str]]:
        """Ordered (raw_hash, canon_hash) pairs for one request."""
        query = (
            select(segments.c.raw_hash, segments.c.canon_hash)
            .where(segments.c.request_id == request_id)
            .order_by(segments.c.idx)
        )
        with self.engine.connect() as connection:
            return [(raw, canon) for raw, canon in connection.execute(query)]

    def segment_infos(self, request_id: str) -> list[SegmentInfo]:
        """Ordered (idx, kind, canon_hash) of one request's segments."""
        query = (
            select(segments.c.idx, segments.c.kind, segments.c.canon_hash)
            .where(segments.c.request_id == request_id)
            .order_by(segments.c.idx)
        )
        with self.engine.connect() as connection:
            return [SegmentInfo(idx, kind, canon) for idx, kind, canon in connection.execute(query)]

    def predecessor_summary(self, request_id: str) -> PredecessorSummary | None:
        query = select(
            requests.c.created_at,
            requests.c.cache_read_tokens,
            requests.c.cache_write_tokens,
            requests.c.latency_ms,
            requests.c.model,
            requests.c.divergence_index,
            requests.c.divergence_kind,
        ).where(requests.c.id == request_id)
        with self.engine.connect() as connection:
            row = connection.execute(query).first()
        if row is None:
            return None
        return PredecessorSummary(row[0], row[1], row[2], row[3], row[4], row[5], row[6])

    def bust_events_for(self, request_id: str) -> list[BustEvent]:
        query = (
            select(bust_events)
            .where(bust_events.c.request_id == request_id)
            .order_by(bust_events.c.created_at)
        )
        with self.engine.connect() as connection:
            return [BustEvent(**row._asdict()) for row in connection.execute(query)]

    def put_semantic_response(self, entry: SemanticResponse, tags: Sequence[str] = ()) -> None:
        """Store the body and its tags in one transaction."""
        with self.engine.begin() as connection:
            connection.execute(semantic_responses.insert().values(**asdict(entry)))
            unique = sorted(set(tags))
            if unique:
                connection.execute(
                    semantic_tags.insert(), [{"entry_id": entry.id, "tag": t} for t in unique]
                )

    def semantic_body(self, entry_id: str, tenant_hash: str, scope: str, now: str) -> str | None:
        """The stored body, if the entry exists, belongs to this tenant and scope, and has not
        expired at ``now`` (ISO-8601 UTC). Expired entries are never served (REQ-SC-05)."""
        query = select(semantic_responses.c.body).where(
            semantic_responses.c.id == entry_id,
            semantic_responses.c.tenant_hash == tenant_hash,
            semantic_responses.c.scope == scope,
            semantic_responses.c.expires_at > now,
        )
        with self.engine.connect() as connection:
            return connection.scalar(query)

    def delete_semantic_response(self, entry_id: str) -> None:
        self.delete_semantic_responses([entry_id])

    def delete_semantic_responses(self, entry_ids: Sequence[str]) -> int:
        """Delete bodies and their tags; the number of bodies deleted."""
        if not entry_ids:
            return 0
        deleted = 0
        with self.engine.begin() as connection:
            for start in range(0, len(entry_ids), _BATCH):
                batch = list(entry_ids[start : start + _BATCH])
                connection.execute(
                    semantic_tags.delete().where(semantic_tags.c.entry_id.in_(batch))
                )
                result = connection.execute(
                    semantic_responses.delete().where(semantic_responses.c.id.in_(batch))
                )
                deleted += result.rowcount or 0
        return deleted

    def find_semantic_entries(
        self,
        *,
        fingerprint: str | None = None,
        tags: Sequence[str] = (),
        entry_ids: Sequence[str] = (),
    ) -> list[tuple[str, str]]:
        """(entry id, scope) of every stored entry matching all the given selectors: the
        fingerprint, any of the tags, any of the ids. At least one selector is required."""
        if fingerprint is None and not tags and not entry_ids:
            raise ValueError("at least one of fingerprint, tags or ids is required")
        query = select(semantic_responses.c.id, semantic_responses.c.scope)
        if fingerprint is not None:
            query = query.where(semantic_responses.c.fingerprint == fingerprint)
        if entry_ids:
            query = query.where(semantic_responses.c.id.in_(list(entry_ids)))
        if tags:
            tagged = select(semantic_tags.c.entry_id).where(semantic_tags.c.tag.in_(list(tags)))
            query = query.where(semantic_responses.c.id.in_(tagged))
        with self.engine.connect() as connection:
            return [(entry_id, scope) for entry_id, scope in connection.execute(query)]

    def semantic_tags_for(self, entry_id: str) -> list[str]:
        query = (
            select(semantic_tags.c.tag)
            .where(semantic_tags.c.entry_id == entry_id)
            .order_by(semantic_tags.c.tag)
        )
        with self.engine.connect() as connection:
            return list(connection.scalars(query))

    def purge_expired_semantic(self, now: str) -> int:
        """Delete every body (and its tags) that expired at or before ``now`` (ISO-8601 UTC)."""
        query = select(semantic_responses.c.id).where(semantic_responses.c.expires_at <= now)
        with self.engine.connect() as connection:
            expired: list[str] = list(connection.scalars(query))
        return self.delete_semantic_responses(expired)

    def purge_expired_excerpts(self, now: str) -> int:
        """Clear every diff excerpt that expired at or before ``now`` (ISO-8601 UTC); the number
        cleared. The bust event itself (hashes, diagnosis, counts) is kept (ADR-018, ADR-033)."""
        statement = (
            bust_events.update()
            .where(bust_events.c.diff_excerpt.is_not(None), bust_events.c.expires_at <= now)
            .values(diff_excerpt=None)
        )
        with self.write_lock, self.engine.begin() as connection:
            return connection.execute(statement).rowcount or 0

    def purge_old_records(self, before: str) -> int:
        """Delete requests created before ``before`` (ISO-8601 UTC) with their segments and bust
        events; the number of requests deleted (ADR-038). Batched, one transaction per batch, so
        record writes are never held up for long."""
        query = (
            select(requests.c.id)
            .where(requests.c.created_at < before)
            .order_by(requests.c.created_at)
            .limit(_BATCH)
        )
        deleted = 0
        while True:
            with self.write_lock, self.engine.begin() as connection:
                batch: list[str] = list(connection.scalars(query))
                if not batch:
                    return deleted
                connection.execute(segments.delete().where(segments.c.request_id.in_(batch)))
                connection.execute(bust_events.delete().where(bust_events.c.request_id.in_(batch)))
                connection.execute(requests.delete().where(requests.c.id.in_(batch)))
                deleted += len(batch)

    def count(self) -> int:
        with self.engine.connect() as connection:
            return int(connection.scalar(select(func.count()).select_from(requests)) or 0)

    def dispose(self) -> None:
        self.engine.dispose()


__all__ = [
    "BustEvent",
    "PredecessorSummary",
    "RequestRecord",
    "RequestStore",
    "SegmentInfo",
    "SegmentRow",
    "SemanticResponse",
    "bust_events",
    "metadata",
    "requests",
    "segments",
    "semantic_responses",
    "semantic_tags",
]
