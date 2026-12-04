"""Explain why a request was a ``BUST`` (REQ-BD-07).

Rules run in a fixed order and the first match wins, most specific first. They read segment
hashes, kinds, lineage and a per-segment "contains a timestamp or UUID" flag that the gateway
computes in memory from the current request. Only the resulting label is ever stored.
"""

import re
from collections import Counter
from collections.abc import Sequence
from enum import StrEnum

from pcg.adapters.types import CacheMode
from pcg.diff import Divergence, DivergenceKind
from pcg.store import SegmentInfo, SegmentRow

ISO_DATETIME = re.compile(
    r"\b\d{4}-\d{2}-\d{2}"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"(?![\w-])"
)
UUID = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)


class Diagnosis(StrEnum):
    MODEL_CHANGE = "MODEL_CHANGE"
    SERIALIZATION = "SERIALIZATION"  # raw bytes differ, canonical JSON equal
    TOOL_REORDER = "TOOL_REORDER"
    VOLATILE_VALUE = "VOLATILE_VALUE"  # timestamp or UUID in the changed segment
    VOLATILE_PREFIX = "VOLATILE_PREFIX"  # the same segment changed in consecutive requests
    HISTORY_REWRITE = "HISTORY_REWRITE"  # an earlier message was edited or summarized
    PREFIX_EDIT = "PREFIX_EDIT"  # any other change to the cached prefix


_CHANGED = frozenset({DivergenceKind.CONTENT.value, DivergenceKind.SERIALIZATION.value})


def has_volatile_value(text: str) -> bool:
    return ISO_DATETIME.search(text) is not None or UUID.search(text) is not None


def _tools_reordered(current: Sequence[SegmentRow], previous: Sequence[SegmentInfo]) -> bool:
    now = [row.canon_hash for row in sorted(current, key=lambda r: r.idx) if row.kind == "tool"]
    before = [info.canon_hash for info in previous if info.kind == "tool"]
    return now != before and Counter(now) == Counter(before)


def diagnose(
    divergence: Divergence | None,
    model_changed: bool,
    current: Sequence[SegmentRow],
    previous: Sequence[SegmentInfo],
    volatile_segments: frozenset[int],
    predecessor_divergence: tuple[int | None, str | None],
    cache_mode: CacheMode,
) -> Diagnosis:
    """Called only for requests classified ``BUST``."""
    if model_changed:
        return Diagnosis.MODEL_CHANGE
    if divergence is None or divergence.index is None or divergence.kind.value not in _CHANGED:
        return Diagnosis.PREFIX_EDIT
    index = divergence.index
    if divergence.kind is DivergenceKind.SERIALIZATION:
        return Diagnosis.SERIALIZATION
    kinds = {row.idx: row.kind for row in current}
    kind = kinds.get(index)
    if kind == "tool" and _tools_reordered(current, previous):
        return Diagnosis.TOOL_REORDER
    if index in volatile_segments:
        return Diagnosis.VOLATILE_VALUE
    previous_index, previous_kind = predecessor_divergence
    if previous_index == index and previous_kind in _CHANGED:
        breakpoint_after = any(row.has_breakpoint and row.idx >= index for row in current)
        if cache_mode is not CacheMode.EXPLICIT_BREAKPOINT or breakpoint_after:
            return Diagnosis.VOLATILE_PREFIX
    if kind == "message":
        return Diagnosis.HISTORY_REWRITE
    return Diagnosis.PREFIX_EDIT


__all__ = ["ISO_DATETIME", "UUID", "Diagnosis", "diagnose", "has_volatile_value"]
