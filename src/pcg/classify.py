"""Classify every request's cache outcome (REQ-BD-06).

Rules are selected by the adapter's ``cache_mode`` (ADR-013). Provider-reported usage is the
truth for whether caching happened; hashes, lineage and timing only explain it. Only hashes,
counts and timestamps are read, never prompt content.

Deliberate approximations, each revisited in M3.2 if the diagnosis rules need more:
- ``truncated`` divergence is treated as an intact prefix, so it never counts as a bust here.
- Without per-segment token counts, AUTO_PREFIX estimates the prefix before a divergence from
  segment byte length (``BYTES_PER_TOKEN``).
- A divergence that explains a miss wins over elapsed time: ``BUST`` before ``TTL_EXPIRED``.
- A model change (possible only inside an ``x-pcg-session``, since inferred lineage is same-model)
  invalidates the whole cache, so it counts as a change at segment 0 in both modes.
- OpenAI-style lifetime is only a lower bound (ADR-017), so AUTO_PREFIX needs a gap beyond the
  configured upper bound before it says ``TTL_EXPIRED``.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from pcg.adapters.types import CacheMode, CacheProfile, UsageReporting
from pcg.diff import Divergence, DivergenceKind
from pcg.store import PredecessorSummary, RequestRecord, RequestStore, SegmentRow

BYTES_PER_TOKEN = 4  # rough heuristic, AUTO_PREFIX only


class CacheClass(StrEnum):
    HEALTHY = "HEALTHY"
    COLD_START = "COLD_START"
    TTL_EXPIRED = "TTL_EXPIRED"
    BELOW_MIN_LENGTH = "BELOW_MIN_LENGTH"
    BUST = "BUST"
    UNEXPLAINED = "UNEXPLAINED"
    NOT_REPORTED = "NOT_REPORTED"


@dataclass(frozen=True)
class ClassifyConfig:
    profile: CacheProfile
    ttl_s: int  # EXPLICIT_BREAKPOINT: assumed provider cache TTL (PCG_PROVIDER_CACHE_TTL_S)
    ttl_max_s: int  # AUTO_PREFIX: gap beyond which an entry is surely gone (ADR-017)
    body_retention_h: int = 24  # expiry of stored diff excerpts (PCG_BODY_RETENTION_H, ADR-018)


_CHANGED = frozenset({DivergenceKind.SERIALIZATION, DivergenceKind.CONTENT})


def _gap_s(record: RequestRecord, predecessor: PredecessorSummary) -> float:
    """Seconds between the two request starts (``created_at`` is completion time)."""
    started = datetime.fromisoformat(record.created_at) - timedelta(milliseconds=record.latency_ms)
    before = datetime.fromisoformat(predecessor.created_at) - timedelta(
        milliseconds=predecessor.latency_ms
    )
    return (started - before).total_seconds()


def predecessor_cached(predecessor: PredecessorSummary, mode: CacheMode) -> int | None:
    """Tokens the predecessor had cached: read + write for EXPLICIT_BREAKPOINT, read otherwise."""
    if mode is CacheMode.EXPLICIT_BREAKPOINT:
        if predecessor.cache_read_tokens is None and predecessor.cache_write_tokens is None:
            return None
        return (predecessor.cache_read_tokens or 0) + (predecessor.cache_write_tokens or 0)
    return predecessor.cache_read_tokens


def aligned_prefix_tokens(
    record: RequestRecord,
    segment_rows: Sequence[SegmentRow],
    predecessor_segments: int,
    minimum: int,
) -> int | None:
    """Tokens of this request that line up with the predecessor's segments (ADR-033).

    The bust's edits are counted as shared: had they not happened, an AUTO_PREFIX cache could
    have served everything up to the predecessor's length. Segments carry bytes, not tokens, so
    this request's prompt tokens (uncached input, reads and writes, ADR-016) are prorated by
    bytes. A prefix under the provider's caching minimum could not have been served, so it is 0.
    None when the counts needed are missing.
    """
    read = record.cache_read_tokens
    if record.input_tokens is None or read is None or predecessor_segments <= 0:
        return None
    total_bytes = sum(row.byte_len for row in segment_rows)
    if total_bytes <= 0:
        return None
    aligned_bytes = sum(row.byte_len for row in segment_rows if row.idx < predecessor_segments)
    prompt = record.input_tokens + read + (record.cache_write_tokens or 0)
    tokens = prompt * aligned_bytes // total_bytes
    return tokens if tokens >= minimum else 0


def classify(
    record: RequestRecord,
    predecessor: PredecessorSummary | None,
    divergence: Divergence | None,
    segment_rows: Sequence[SegmentRow],
    config: ClassifyConfig,
) -> CacheClass | None:
    """None when there is no cache outcome to explain: the upstream call failed, or the stream
    was cut off or not fully captured and so reported no usage."""
    status = record.upstream_status
    if status is None or not 200 <= status < 300:
        return None
    profile = config.profile
    read = record.cache_read_tokens
    if read is None and (record.truncated or record.complete == 0):
        return None
    if (
        profile.cache_mode is CacheMode.NONE
        or profile.usage_reporting is UsageReporting.NONE
        or read is None
    ):
        return CacheClass.NOT_REPORTED
    if predecessor is None:
        return CacheClass.COLD_START

    model_changed = predecessor.model is not None and predecessor.model != record.model
    changed = model_changed or (divergence is not None and divergence.kind in _CHANGED)
    cached_before = predecessor_cached(predecessor, profile.cache_mode)
    reduced = cached_before is not None and read < cached_before
    gap = _gap_s(record, predecessor)
    minimum = profile.min_cacheable_tokens(record.model)
    below_min = (
        record.input_tokens is not None
        and record.input_tokens + read + (record.cache_write_tokens or 0) < minimum
    )

    if profile.cache_mode is CacheMode.EXPLICIT_BREAKPOINT:
        breakpoints = [row.idx for row in segment_rows if row.has_breakpoint]
        last_breakpoint = max(breakpoints) if breakpoints else None
        broken = model_changed or (
            changed
            and divergence is not None
            and divergence.index is not None
            and last_breakpoint is not None
            and divergence.index <= last_breakpoint
        )
        if read > 0:
            return CacheClass.BUST if broken and reduced else CacheClass.HEALTHY
        if below_min:
            return CacheClass.BELOW_MIN_LENGTH
        if broken:
            return CacheClass.BUST
        if last_breakpoint is not None and gap > config.ttl_s:
            return CacheClass.TTL_EXPIRED
        return CacheClass.UNEXPLAINED

    # AUTO_PREFIX
    if read > 0:
        return CacheClass.BUST if changed and reduced else CacheClass.HEALTHY
    if below_min:
        return CacheClass.BELOW_MIN_LENGTH
    if model_changed:
        return CacheClass.BUST
    if changed and divergence is not None and divergence.index is not None:
        prefix_bytes = sum(row.byte_len for row in segment_rows if row.idx < divergence.index)
        if prefix_bytes // BYTES_PER_TOKEN < minimum:
            return CacheClass.BUST
    if gap > config.ttl_max_s:
        return CacheClass.TTL_EXPIRED
    return CacheClass.UNEXPLAINED


def resolve_classification(
    store: RequestStore,
    record: RequestRecord,
    divergence: Divergence | None,
    segment_rows: Sequence[SegmentRow],
    config: ClassifyConfig,
) -> CacheClass | None:
    predecessor = (
        store.predecessor_summary(record.predecessor_id)
        if record.predecessor_id is not None
        else None
    )
    return classify(record, predecessor, divergence, segment_rows, config)


__all__ = [
    "BYTES_PER_TOKEN",
    "CacheClass",
    "ClassifyConfig",
    "aligned_prefix_tokens",
    "classify",
    "predecessor_cached",
    "resolve_classification",
]
