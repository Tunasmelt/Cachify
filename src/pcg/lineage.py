"""Lineage: link each request to its predecessor (REQ-BD-03).

An explicit ``x-pcg-session`` wins and picks the latest request in that session for the
same tenant (any model, so a model change inside a session stays diagnosable). Without
one, the predecessor is the recent same-tenant, same-model request sharing the longest
``raw_hash`` prefix; ties go to the most recent. Either way, only a request that reached the
provider and succeeded (2xx) can be a predecessor: semantic hits and failed calls are skipped
(ADR-032). Only hashes and ids are read or stored.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import uuid4

from pcg.adapters.types import CacheMode
from pcg.classify import (
    CacheClass,
    ClassifyConfig,
    aligned_prefix_tokens,
    predecessor_cached,
    resolve_classification,
)
from pcg.diagnose import diagnose
from pcg.diff import Divergence, resolve_divergence
from pcg.excerpt import SegmentTextCache, make_excerpt
from pcg.failopen import guard
from pcg.store import BustEvent, RequestRecord, RequestStore, SegmentRow

SOURCE_SESSION = "session"
SOURCE_INFERRED = "inferred"


@dataclass(frozen=True)
class Predecessor:
    request_id: str
    source: str


def common_prefix_len(a: Sequence[str], b: Sequence[str]) -> int:
    count = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        count += 1
    return count


def best_candidate(
    raw_hashes: Sequence[str], candidates: Sequence[tuple[str, list[str]]]
) -> str | None:
    """Longest shared prefix (at least one segment); candidates are newest-first so ties keep
    the most recent."""
    best_id: str | None = None
    best_len = 0
    for request_id, candidate_hashes in candidates:
        length = common_prefix_len(raw_hashes, candidate_hashes)
        if length > best_len:
            best_id, best_len = request_id, length
    return best_id


def resolve_predecessor(
    store: RequestStore,
    record: RequestRecord,
    segment_rows: Sequence[SegmentRow],
    *,
    window_requests: int,
    window_s: int,
) -> Predecessor | None:
    if record.session_id:
        found = store.latest_in_session(record.tenant_hash, record.session_id)
        return Predecessor(found, SOURCE_SESSION) if found else None

    raw_hashes = [row.raw_hash for row in sorted(segment_rows, key=lambda r: r.idx)]
    if not raw_hashes:
        return None
    since = (datetime.fromisoformat(record.created_at) - timedelta(seconds=window_s)).isoformat()
    candidates = store.recent_segment_hashes(
        record.tenant_hash, record.model, since, window_requests
    )
    found = best_candidate(raw_hashes, candidates)
    return Predecessor(found, SOURCE_INFERRED) if found else None


def build_bust_event(
    store: RequestStore,
    record: RequestRecord,
    divergence: Divergence | None,
    segment_rows: Sequence[SegmentRow],
    config: ClassifyConfig,
    volatile: frozenset[int],
) -> BustEvent | None:
    """Diagnose a BUST (REQ-BD-07). The excerpt is attached separately, in full log mode only."""
    if record.predecessor_id is None:
        return None
    predecessor = store.predecessor_summary(record.predecessor_id)
    if predecessor is None:
        return None
    model_changed = predecessor.model is not None and predecessor.model != record.model
    previous = store.segment_infos(record.predecessor_id)
    diagnosis = diagnose(
        divergence,
        model_changed,
        segment_rows,
        previous,
        volatile,
        (predecessor.divergence_index, predecessor.divergence_kind),
        config.profile.cache_mode,
    )
    cached_before = predecessor_cached(predecessor, config.profile.cache_mode)
    read = record.cache_read_tokens
    lost = None if cached_before is None or read is None else max(cached_before - read, 0)
    if config.profile.cache_mode is CacheMode.AUTO_PREFIX and read is not None:
        # A cache that never warmed reads 0 on both sides; estimate what it could have served
        # instead, and keep the measured drop where it is larger (ADR-033).
        servable = guard(
            "tokens_lost",
            aligned_prefix_tokens,
            record,
            segment_rows,
            len(previous),
            config.profile.min_cacheable_tokens(record.model),
            default=None,
        )
        if servable is not None:
            lost = max(lost or 0, servable - read, 0)
    return BustEvent(
        id=str(uuid4()),
        request_id=record.id,
        created_at=record.created_at,
        segment_idx=None if model_changed or divergence is None else divergence.index,
        diagnosis=diagnosis.value,
        diff_excerpt=None,
        est_tokens_lost=lost,
        expires_at=None,
    )


def excerpt_for(
    event: BustEvent,
    predecessor_id: str,
    texts: Sequence[str],
    text_cache: SegmentTextCache,
    body_retention_h: int,
) -> BustEvent:
    index = event.segment_idx
    previous = text_cache.get(predecessor_id)
    if index is None or previous is None or index >= len(previous) or index >= len(texts):
        return event
    expires = datetime.fromisoformat(event.created_at) + timedelta(hours=body_retention_h)
    return replace(
        event,
        diff_excerpt=make_excerpt(previous[index], texts[index]),
        expires_at=expires.isoformat(),
    )


def insert_with_lineage(
    store: RequestStore,
    record: RequestRecord,
    segment_rows: Sequence[SegmentRow],
    *,
    window_requests: int,
    window_s: int,
    classify: ClassifyConfig | None = None,
    volatile: frozenset[int] = frozenset(),
    texts: Sequence[str] | None = None,
    text_cache: SegmentTextCache | None = None,
) -> None:
    """Insert the request; a lineage, classification or diagnosis failure never blocks it
    (fail-open). ``texts`` and ``text_cache`` are given only in ``full`` log mode (ADR-018)."""
    divergence: Divergence | None = None
    predecessor: Predecessor | None = guard(
        "lineage",
        resolve_predecessor,
        store,
        record,
        segment_rows,
        window_requests=window_requests,
        window_s=window_s,
        default=None,
    )
    if predecessor is not None:
        record = replace(
            record,
            predecessor_id=predecessor.request_id,
            lineage_source=predecessor.source,
        )
        divergence = guard(
            "diff",
            resolve_divergence,
            store,
            predecessor.request_id,
            segment_rows,
            default=None,
        )
        if divergence is not None:
            record = replace(
                record,
                divergence_index=divergence.index,
                divergence_kind=divergence.kind.value,
            )
    if classify is not None:
        classification = guard(
            "classify",
            resolve_classification,
            store,
            record,
            divergence,
            segment_rows,
            classify,
            default=None,
        )
        if classification is not None:
            record = replace(record, classification=classification.value)
    event: BustEvent | None = None
    if classify is not None and record.classification == CacheClass.BUST.value:
        event = guard(
            "diagnose",
            build_bust_event,
            store,
            record,
            divergence,
            segment_rows,
            classify,
            volatile,
            default=None,
        )
        if event is not None:
            record = replace(record, diagnosis=event.diagnosis)
            if texts is not None and text_cache is not None and record.predecessor_id:
                event = guard(
                    "excerpt",
                    excerpt_for,
                    event,
                    record.predecessor_id,
                    texts,
                    text_cache,
                    classify.body_retention_h,
                    default=event,
                )
    store.insert(record, segment_rows, event)
    if texts is not None and text_cache is not None:
        guard("segment_text_cache", text_cache.put, record.id, texts, default=None)


__all__ = [
    "Predecessor",
    "build_bust_event",
    "excerpt_for",
    "best_candidate",
    "common_prefix_len",
    "insert_with_lineage",
    "resolve_predecessor",
]
