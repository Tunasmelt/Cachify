"""Read-only queries behind the admin API (M5.1, REQ-OBS-01, REQ-OBS-02).

Every function takes an engine and only reads. Listings are newest first with keyset paging on
``(created_at, id)``, so a page boundary never skips or repeats a row while new rows arrive.
Diff excerpts (stored in ``full`` log mode only) are returned only until their ``expires_at``.
"""

import base64
import binascii
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, and_, case, func, or_, select

from pcg.store import bust_events, requests, segments

Cursor = tuple[str, str]  # (created_at, id) of the last row on the previous page


class CursorError(ValueError):
    """The paging cursor was not one this API issued."""


def encode_cursor(cursor: Cursor) -> str:
    return base64.urlsafe_b64encode(json.dumps(list(cursor)).encode()).decode().rstrip("=")


def decode_cursor(raw: str) -> Cursor:
    try:
        padded = raw + "=" * (-len(raw) % 4)
        value = json.loads(base64.urlsafe_b64decode(padded.encode()))
    except (binascii.Error, ValueError, UnicodeDecodeError) as error:
        raise CursorError("invalid cursor") from error
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(isinstance(part, str) for part in value)
    ):
        raise CursorError("invalid cursor")
    return value[0], value[1]


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _excerpt(excerpt: str | None, expires_at: str | None, now: datetime) -> str | None:
    if excerpt is None or expires_at is None:
        return excerpt
    return excerpt if datetime.fromisoformat(expires_at) > now else None


@dataclass(frozen=True)
class Page:
    items: list[dict[str, Any]]
    next_cursor: str | None


def _page(rows: list[dict[str, Any]], limit: int) -> Page:
    more = len(rows) > limit
    rows = rows[:limit]
    last = rows[-1] if more and rows else None
    cursor = encode_cursor((last["created_at"], last["id"])) if last is not None else None
    return Page(rows, cursor)


def _before(table: Any, cursor: Cursor | None) -> Any:
    if cursor is None:
        return None
    created_at, row_id = cursor
    return or_(
        table.c.created_at < created_at,
        and_(table.c.created_at == created_at, table.c.id < row_id),
    )


def list_requests(
    engine: Engine,
    *,
    limit: int,
    cursor: Cursor | None = None,
    since: datetime | None = None,
    tenant: str | None = None,
    session: str | None = None,
    classification: str | None = None,
    diagnosis: str | None = None,
    semantic: str | None = None,
) -> Page:
    query = select(requests).order_by(requests.c.created_at.desc(), requests.c.id.desc())
    filters = [
        _before(requests, cursor),
        None if since is None else requests.c.created_at >= _iso(since),
        None if tenant is None else requests.c.tenant_hash == tenant,
        None if session is None else requests.c.session_id == session,
        None if classification is None else requests.c.classification == classification,
        None if diagnosis is None else requests.c.diagnosis == diagnosis,
        None if semantic is None else requests.c.semantic == semantic,
    ]
    for condition in filters:
        if condition is not None:
            query = query.where(condition)
    with engine.connect() as connection:
        rows = [dict(row) for row in connection.execute(query.limit(limit + 1)).mappings()]
    return _page(rows, limit)


def request_detail(engine: Engine, request_id: str, *, now: datetime) -> dict[str, Any] | None:
    """The request, its segments (hashes and sizes, never text) and its bust event."""
    with engine.connect() as connection:
        row = (
            connection.execute(select(requests).where(requests.c.id == request_id))
            .mappings()
            .first()
        )
        if row is None:
            return None
        segment_rows = connection.execute(
            select(segments).where(segments.c.request_id == request_id).order_by(segments.c.idx)
        ).mappings()
        bust_rows = connection.execute(
            select(bust_events)
            .where(bust_events.c.request_id == request_id)
            .order_by(bust_events.c.created_at)
        ).mappings()
        detail = dict(row)
        detail["segments"] = [dict(segment) for segment in segment_rows]
        detail["busts"] = [_bust(dict(bust), now) for bust in bust_rows]
    return detail


def _bust(row: dict[str, Any], now: datetime) -> dict[str, Any]:
    row["diff_excerpt"] = _excerpt(row["diff_excerpt"], row.pop("expires_at"), now)
    return row


def list_busts(
    engine: Engine,
    *,
    limit: int,
    now: datetime,
    cursor: Cursor | None = None,
    since: datetime | None = None,
    tenant: str | None = None,
    session: str | None = None,
    diagnosis: str | None = None,
) -> Page:
    query = (
        select(
            bust_events,
            requests.c.tenant_hash,
            requests.c.session_id,
            requests.c.model,
            requests.c.upstream,
            requests.c.log_mode,
        )
        .join(requests, requests.c.id == bust_events.c.request_id)
        .order_by(bust_events.c.created_at.desc(), bust_events.c.id.desc())
    )
    filters = [
        _before(bust_events, cursor),
        None if since is None else bust_events.c.created_at >= _iso(since),
        None if tenant is None else requests.c.tenant_hash == tenant,
        None if session is None else requests.c.session_id == session,
        None if diagnosis is None else bust_events.c.diagnosis == diagnosis,
    ]
    for condition in filters:
        if condition is not None:
            query = query.where(condition)
    with engine.connect() as connection:
        rows = [
            _bust(dict(row), now) for row in connection.execute(query.limit(limit + 1)).mappings()
        ]
    return _page(rows, limit)


@dataclass(frozen=True)
class Prices:
    """USD per million tokens, supplied by the caller: the gateway keeps no price table."""

    input: float
    cache_read: float
    output: float


def metrics(
    engine: Engine,
    *,
    since: datetime | None = None,
    tenant: str | None = None,
    prices: Prices | None = None,
) -> dict[str, Any]:
    """Provider cache hit ratio, semantic hit ratio, savings, busts by diagnosis (REQ-OBS-02).

    The provider ratio counts only requests that reached the provider and reported a cache read
    (``cache_read_tokens`` known), over their whole prompt: uncached + cache write + cache read.
    The semantic ratio is hits over lookups (hits + misses); bypassed and ineligible requests
    never looked up. A miss counts only when the provider then answered 2xx: a call it
    rejected (a 429 or 503 the client retries) or that got no answer is ``upstream_failed``,
    so one question retried twice is one lookup (ADR-037). Savings: provider cache reads billed
    at the cache-read price instead of the input price, and semantic hits that spent nothing
    instead of the original call."""
    scope = []
    if since is not None:
        scope.append(requests.c.created_at >= _iso(since))
    if tenant is not None:
        scope.append(requests.c.tenant_hash == tenant)
    reached = or_(requests.c.semantic.is_(None), requests.c.semantic != "hit")
    known = and_(
        reached, requests.c.cache_read_tokens.is_not(None), requests.c.input_tokens.is_not(None)
    )
    # Null (no answer) is not a success; coalesce so NOT never sees a SQL null.
    status = func.coalesce(requests.c.upstream_status, 0)
    succeeded = and_(status >= 200, status < 300)

    def total(column: Any, where: Any) -> Any:
        return func.coalesce(func.sum(case((where, column), else_=0)), 0)

    totals = select(
        func.count().label("requests"),
        total(requests.c.cache_read_tokens, known).label("read"),
        total(func.coalesce(requests.c.cache_write_tokens, 0), known).label("write"),
        total(requests.c.input_tokens, known).label("uncached"),
        total(requests.c.saved_input_tokens, requests.c.semantic == "hit").label("saved_in"),
        total(requests.c.saved_output_tokens, requests.c.semantic == "hit").label("saved_out"),
        total(1, and_(requests.c.semantic == "miss", ~succeeded)).label("failed"),
    ).where(*scope)
    by_semantic = (
        select(requests.c.semantic, func.count())
        .where(requests.c.semantic.is_not(None), *scope)
        .group_by(requests.c.semantic)
    )
    by_class = (
        select(requests.c.classification, func.count())
        .where(requests.c.classification.is_not(None), *scope)
        .group_by(requests.c.classification)
    )
    bust_scope = []
    if since is not None:
        bust_scope.append(bust_events.c.created_at >= _iso(since))
    if tenant is not None:
        bust_scope.append(requests.c.tenant_hash == tenant)
    by_diagnosis = (
        select(
            bust_events.c.diagnosis,
            func.count(),
            func.coalesce(func.sum(bust_events.c.est_tokens_lost), 0),
        )
        .join(requests, requests.c.id == bust_events.c.request_id)
        .where(*bust_scope)
        .group_by(bust_events.c.diagnosis)
    )
    with engine.connect() as connection:
        t = connection.execute(totals).one()
        semantic_counts = {str(name): int(count) for name, count in connection.execute(by_semantic)}
        classes = {str(name): int(count) for name, count in connection.execute(by_class)}
        diagnoses = list(connection.execute(by_diagnosis))

    read, write, uncached = int(t.read), int(t.write), int(t.uncached)
    prompt = read + write + uncached
    failed = int(t.failed)
    hits, misses = semantic_counts.get("hit", 0), semantic_counts.get("miss", 0) - failed
    saved_in, saved_out = int(t.saved_in), int(t.saved_out)
    savings: dict[str, float] | None = None
    if prices is not None:
        provider = read * (prices.input - prices.cache_read) / 1_000_000
        semantic = (saved_in * prices.input + saved_out * prices.output) / 1_000_000
        savings = {
            "provider_cache_usd": provider,
            "semantic_cache_usd": semantic,
            "total_usd": provider + semantic,
        }
    return {
        "requests": int(t.requests),
        "classes": classes,
        "provider_cache": {
            "prompt_tokens": prompt,
            "cache_read_tokens": read,
            "cache_write_tokens": write,
            "hit_ratio": read / prompt if prompt else None,
        },
        "semantic_cache": {
            "lookups": hits + misses,
            "hits": hits,
            "misses": misses,
            "bypassed": semantic_counts.get("bypass", 0),
            "ineligible": semantic_counts.get("ineligible", 0),
            "upstream_failed": failed,
            "hit_ratio": hits / (hits + misses) if hits + misses else None,
            "saved_input_tokens": saved_in,
            "saved_output_tokens": saved_out,
        },
        "busts": {
            "count": sum(int(count) for _, count, _ in diagnoses),
            "est_tokens_lost": sum(int(lost) for _, _, lost in diagnoses),
            "by_diagnosis": {str(name): int(count) for name, count, _ in diagnoses},
        },
        "savings": savings,
    }


__all__ = [
    "Cursor",
    "CursorError",
    "Page",
    "Prices",
    "decode_cursor",
    "encode_cursor",
    "list_busts",
    "list_requests",
    "metrics",
    "request_detail",
]
