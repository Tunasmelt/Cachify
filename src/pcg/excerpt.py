"""Readable diff excerpts for bust events (REQ-BD-04, ADR-018).

Exists only in ``PCG_LOG_MODE=full``. The text of recent requests' segments is held in a bounded
in-memory LRU, never persisted; at insert time a busted request's changed segment is compared
with its predecessor's to produce a short, length-capped excerpt.
"""

from collections import OrderedDict
from collections.abc import Sequence
from threading import Lock

ELLIPSIS = "…"
DEFAULT_MAX_REQUESTS = 256
DEFAULT_MAX_BYTES = 32 * 1024 * 1024


def _size(texts: Sequence[str]) -> int:
    return sum(len(text.encode("utf-8")) for text in texts)


class SegmentTextCache:
    """Thread-safe LRU of ``request_id -> segment texts``, bounded by entries and UTF-8 bytes."""

    def __init__(
        self, max_requests: int = DEFAULT_MAX_REQUESTS, max_bytes: int = DEFAULT_MAX_BYTES
    ) -> None:
        if max_requests <= 0 or max_bytes <= 0:
            raise ValueError("cache bounds must be positive")
        self.max_requests = max_requests
        self.max_bytes = max_bytes
        self._entries: OrderedDict[str, tuple[tuple[str, ...], int]] = OrderedDict()
        self._bytes = 0
        self._lock = Lock()

    def put(self, request_id: str, texts: Sequence[str]) -> None:
        stored = tuple(texts)
        size = _size(stored)
        with self._lock:
            old = self._entries.pop(request_id, None)
            if old is not None:
                self._bytes -= old[1]
            if size > self.max_bytes:
                return  # one oversize request would evict everything else
            self._entries[request_id] = (stored, size)
            self._bytes += size
            while len(self._entries) > self.max_requests or self._bytes > self.max_bytes:
                _, (_, evicted) = self._entries.popitem(last=False)
                self._bytes -= evicted

    def get(self, request_id: str) -> tuple[str, ...] | None:
        with self._lock:
            entry = self._entries.get(request_id)
            if entry is None:
                return None
            self._entries.move_to_end(request_id)
            return entry[0]

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._bytes


def _window(text: str, start: int, end: int, context: int, changed_cap: int) -> str:
    """``text`` around the changed span ``[start, end)``, cut ends marked with an ellipsis."""
    left = max(0, start - context)
    changed = text[start:end]
    if len(changed) > changed_cap:
        changed = changed[:changed_cap] + ELLIPSIS
    right = min(len(text), end + context)
    return (
        (ELLIPSIS if left > 0 else "")
        + text[left:start]
        + changed
        + text[end:right]
        + (ELLIPSIS if right < len(text) else "")
    )


def make_excerpt(before: str, after: str, context: int = 80, cap: int = 600) -> str:
    """Two-line ``- before`` / ``+ after`` excerpt of the first changed region, at most ``cap``
    characters long."""
    limit = min(len(before), len(after))
    prefix = 0
    while prefix < limit and before[prefix] == after[prefix]:
        prefix += 1
    suffix = 0
    while (
        suffix < limit - prefix
        and before[len(before) - 1 - suffix] == after[len(after) - 1 - suffix]
    ):
        suffix += 1
    # Each line: marker (2) + context on both sides + 2 ellipses + changed part (+ its ellipsis).
    per_line = (cap - 1) // 2  # one newline between the lines
    changed_cap = max(0, per_line - 2 - 2 * context - 3)
    if changed_cap == 0:
        context = max(0, (per_line - 2 - 3) // 2)
    lines = (
        "- " + _window(before, prefix, len(before) - suffix, context, changed_cap),
        "+ " + _window(after, prefix, len(after) - suffix, context, changed_cap),
    )
    return "\n".join(line[:per_line] for line in lines)


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_REQUESTS",
    "ELLIPSIS",
    "SegmentTextCache",
    "make_excerpt",
]
