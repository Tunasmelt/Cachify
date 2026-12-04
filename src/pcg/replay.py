"""Replay a JSONL trace through the real analysis path (``pcg report --fixture``, G3 corpus).

Each line is one request the gateway would have seen, with the usage the provider reported:

    {"t": 30, "session": "a", "wire_format": "anthropic-messages",
     "request": {...wire body...},
     "usage": {"input_tokens": 10, "output_tokens": 5,
               "cache_write_tokens": 200, "cache_read_tokens": 3000},
     "expect": {"classification": "HEALTHY", "diagnosis": null}}

- ``t``: seconds after the trace start (the request's completion time); lines must be in order.
- ``usage``: normalized as stored (ADR-016: ``input_tokens`` is uncached input); a missing cache
  field is unknown (NULL). ``usage: null`` means the provider reported nothing.
- Optional: ``tenant`` (default ``"fixture"``), ``model`` is taken from the request
  (Gemini lines give it as a top-level ``model``, since Gemini puts it in the URL),
  ``status`` (default 200), ``latency_ms`` (default 0), ``cache_mode: "none"`` to replay as a
  provider without caching, and ``expect`` to assert the outcome.

Segments, lineage, divergence, classification and diagnosis are produced by the same functions
the gateway uses, in ``full`` log mode so busts get excerpts. The database is a temporary file.
"""

import json
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select

from pcg.adapters.types import CacheMode, Usage, UsageReporting
from pcg.classify import ClassifyConfig
from pcg.config import Settings, WireFormat
from pcg.excerpt import SegmentTextCache
from pcg.lineage import insert_with_lineage
from pcg.records import (
    build_record,
    build_segment_rows,
    segment_texts,
    tenant_hash_for,
    volatile_segments,
)
from pcg.store import RequestStore, requests
from pcg.wire import WireSupport, wire_support

TRACE_START = datetime(2026, 1, 1, tzinfo=UTC)
FIXTURE_SALT = b"pcg-fixture-replay-salt"


class TraceError(ValueError):
    """A trace line is malformed; the message names the line."""


@dataclass(frozen=True)
class Mismatch:
    line: int
    field: str
    expected: str | None
    actual: str | None


@dataclass(frozen=True)
class ReplayResult:
    store: RequestStore
    request_ids: tuple[str, ...]  # one per trace line, in order
    mismatches: tuple[Mismatch, ...]
    checked: int  # lines that carried an ``expect``
    ends_at: datetime  # time of the last line: "now" for reading the replayed data


def _usage(value: object, line: int) -> Usage | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise TraceError(f"line {line}: usage must be an object or null")

    def number(key: str, required: bool) -> int | None:
        item = value.get(key)
        if item is None and not required:
            return None
        if not isinstance(item, int) or isinstance(item, bool) or item < 0:
            raise TraceError(f"line {line}: usage.{key} must be a non-negative integer")
        return item

    return Usage(
        input_tokens=number("input_tokens", True) or 0,
        output_tokens=number("output_tokens", False) or 0,
        cache_write_tokens=number("cache_write_tokens", False),
        cache_read_tokens=number("cache_read_tokens", False),
    )


def _classify_config(
    support: WireSupport, cache_mode: object, settings: Settings
) -> ClassifyConfig:
    profile = support.adapter.cache_profile()
    if cache_mode == "none":
        profile = replace(profile, cache_mode=CacheMode.NONE, usage_reporting=UsageReporting.NONE)
    return ClassifyConfig(
        profile=profile,
        ttl_s=settings.provider_cache_ttl_s,
        ttl_max_s=settings.autoprefix_cache_ttl_max_s,
        body_retention_h=settings.body_retention_h,
    )


def _check(line: int, expect: object, row: dict[str, object]) -> list[Mismatch]:
    if expect is None:
        return []
    if not isinstance(expect, dict):
        raise TraceError(f"line {line}: expect must be an object")
    found: list[Mismatch] = []
    for field in ("classification", "diagnosis"):
        if field in expect:
            wanted = expect[field]
            actual = row.get(field)
            if wanted != actual:
                found.append(
                    Mismatch(
                        line,
                        field,
                        None if wanted is None else str(wanted),
                        None if actual is None else str(actual),
                    )
                )
    return found


@contextmanager
def replay(
    path: Path, settings: Settings | None = None, db_url: str | None = None
) -> Iterator[ReplayResult]:
    """Replay ``path`` into a temporary SQLite database, removed on exit, or into ``db_url``
    (an empty database the caller owns, such as a throwaway Postgres for dialect tests)."""
    # Defaults only, never the environment, so a trace replays the same on every machine.
    settings = settings or Settings.model_construct()
    if db_url is not None:
        given = RequestStore(db_url)
        try:
            given.migrate(quiet=True)
            yield _run(given, path, settings)
        finally:
            given.dispose()
        return
    with tempfile.TemporaryDirectory(prefix="pcg-replay-") as directory:
        store = RequestStore(f"sqlite:///{(Path(directory) / 'replay.db').as_posix()}")
        try:
            store.migrate(quiet=True)
            yield _run(store, path, settings)
        finally:
            store.dispose()


def _run(store: RequestStore, path: Path, settings: Settings) -> ReplayResult:
    text_cache = SegmentTextCache()
    ids: list[str] = []
    expectations: list[tuple[int, object, str]] = []
    previous_t = float("-inf")
    with path.open(encoding="utf-8") as handle:
        for line_no, raw in enumerate(handle, start=1):
            if not raw.strip() or raw.lstrip().startswith("//"):
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError as error:
                raise TraceError(f"line {line_no}: not valid JSON") from error
            if not isinstance(entry, dict):
                raise TraceError(f"line {line_no}: must be a JSON object")
            t = entry.get("t")
            if not isinstance(t, int | float) or isinstance(t, bool) or t < previous_t:
                raise TraceError(f"line {line_no}: t must be a number, not decreasing")
            previous_t = t
            try:
                wire = WireFormat(str(entry.get("wire_format")))
            except ValueError as error:
                raise TraceError(f"line {line_no}: unknown wire_format") from error
            support = wire_support(wire)
            if support is None:
                raise TraceError(f"line {line_no}: unsupported wire_format {wire.value!r}")
            config = _classify_config(support, entry.get("cache_mode"), settings)
            body = entry.get("request")
            if not isinstance(body, dict):
                raise TraceError(f"line {line_no}: request must be a JSON object")
            try:
                # Gemini carries the model in the URL; a trace line gives it as "model".
                route = {":model": str(entry.get("model", ""))}
                parsed = support.adapter.parse_request(json.dumps(body).encode(), route)
            except ValueError as error:
                raise TraceError(f"line {line_no}: request rejected: {error}") from error
            status = entry.get("status", 200)
            if not isinstance(status, int):
                raise TraceError(f"line {line_no}: status must be an integer")
            session = entry.get("session")
            tenant = str(entry.get("tenant", "fixture"))
            record = build_record(
                tenant_hash=tenant_hash_for(FIXTURE_SALT, tenant),
                session_id=None if session is None else str(session),
                upstream="fixture",
                wire_format=wire.value,
                cache_mode=config.profile.cache_mode.value,
                model=parsed.model,
                stream=parsed.stream,
                upstream_status=status,
                complete=None,
                truncated=False,
                usage=_usage(entry.get("usage"), line_no),
                latency_ms=float(entry.get("latency_ms", 0.0)),
                log_mode="full",
            )
            record = replace(record, created_at=(TRACE_START + timedelta(seconds=t)).isoformat())
            insert_with_lineage(
                store,
                record,
                build_segment_rows(record.id, parsed),
                window_requests=settings.lineage_window_requests,
                window_s=settings.lineage_window_s,
                classify=config,
                volatile=volatile_segments(parsed),
                texts=segment_texts(parsed),
                text_cache=text_cache,
            )
            ids.append(record.id)
            if "expect" in entry:
                expectations.append((line_no, entry["expect"], record.id))

    with store.engine.connect() as connection:
        stored = {
            str(row["id"]): dict(row)
            for row in connection.execute(
                select(requests.c.id, requests.c.classification, requests.c.diagnosis)
            ).mappings()
        }
    mismatches = [
        mismatch
        for line_no, expect, request_id in expectations
        for mismatch in _check(line_no, expect, stored[request_id])
    ]
    ends_at = TRACE_START + timedelta(seconds=max(previous_t, 0))
    return ReplayResult(store, tuple(ids), tuple(mismatches), len(expectations), ends_at)


__all__ = ["TRACE_START", "Mismatch", "ReplayResult", "TraceError", "replay"]
