import hashlib
import hmac
from datetime import UTC, datetime
from uuid import uuid4

from pcg.adapters.types import CanonicalRequest, Usage
from pcg.diagnose import has_volatile_value
from pcg.hashing import hash_segments
from pcg.store import RequestRecord, SegmentRow

# Least to most content kept. A request may lower the server's mode, never raise it.
LOG_MODES = ("off", "hash", "full")


def request_log_mode(server_mode: str, header: str | None) -> str:
    """The log mode for one request (REQ-GW-05, ADR-023): ``x-pcg-log`` capped at the server's
    ``PCG_LOG_MODE``. A missing header keeps the server mode; an unknown value means ``off``,
    since a client that asked for less logging must never get more."""
    if header is None or not header.strip():
        return server_mode
    asked = header.strip().lower()
    if asked not in LOG_MODES:
        return "off"
    return LOG_MODES[min(LOG_MODES.index(asked), LOG_MODES.index(server_mode))]


def tenant_hash_for(salt: bytes, client_key: str) -> str:
    """Hash the client key (including the allowed empty-key case) for tenant scoping."""
    return hmac.new(salt, client_key.encode(), hashlib.sha256).hexdigest()


def build_record(
    *,
    tenant_hash: str,
    session_id: str | None,
    upstream: str,
    wire_format: str,
    cache_mode: str,
    model: str,
    stream: bool,
    upstream_status: int | None,
    complete: bool | None,
    truncated: bool,
    usage: Usage | None,
    latency_ms: float,
    log_mode: str,
    record_id: str | None = None,
) -> RequestRecord:
    return RequestRecord(
        id=record_id or str(uuid4()),
        created_at=datetime.now(UTC).isoformat(),
        tenant_hash=tenant_hash,
        session_id=session_id[:128] if session_id is not None else None,
        upstream=upstream,
        wire_format=wire_format,
        cache_mode=cache_mode,
        model=model,
        stream=int(stream),
        upstream_status=upstream_status,
        complete=None if complete is None else int(complete),
        truncated=int(truncated),
        input_tokens=usage.input_tokens if usage is not None else None,
        output_tokens=usage.output_tokens if usage is not None else None,
        cache_write_tokens=usage.cache_write_tokens if usage is not None else None,
        cache_read_tokens=usage.cache_read_tokens if usage is not None else None,
        latency_ms=latency_ms,
        log_mode=log_mode,
    )


def build_segment_rows(request_id: str, request: CanonicalRequest) -> tuple[SegmentRow, ...]:
    """Hash every segment. Only hashes and metadata are stored, never segment content."""
    hashes = hash_segments(request)
    return tuple(
        SegmentRow(
            request_id=request_id,
            idx=segment.idx,
            kind=segment.kind.value,
            role=segment.role,
            raw_hash=digest.raw_hash,
            canon_hash=digest.canon_hash,
            byte_len=digest.byte_len,
            has_breakpoint=segment.has_breakpoint,
        )
        for segment, digest in zip(request.segments, hashes, strict=True)
    )


def segment_texts(request: CanonicalRequest) -> tuple[str, ...]:
    """Decoded text of every segment, in idx order. Held in memory only, never stored."""
    ordered = sorted(request.segments, key=lambda segment: segment.idx)
    return tuple(segment.raw.decode("utf-8", errors="replace") for segment in ordered)


def volatile_segments(request: CanonicalRequest) -> frozenset[int]:
    """Indexes of segments containing a timestamp or UUID. Only the indexes leave memory."""
    return frozenset(
        segment.idx
        for segment in request.segments
        if has_volatile_value(segment.raw.decode("utf-8", errors="replace"))
    )


__all__ = [
    "build_record",
    "build_segment_rows",
    "segment_texts",
    "tenant_hash_for",
    "volatile_segments",
]
