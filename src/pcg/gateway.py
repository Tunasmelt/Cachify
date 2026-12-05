import asyncio
import contextlib
import json
import logging
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from time import perf_counter
from urllib.parse import urlencode
from uuid import uuid4

import httpx
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from pcg import redact
from pcg.adapters.gemini import ALT_HEADER, MODEL_HEADER, STREAM_HEADER
from pcg.adapters.types import CanonicalRequest, Usage
from pcg.admin import install_admin, parse_tags
from pcg.classify import ClassifyConfig
from pcg.config import Settings, WireFormat
from pcg.eligibility import client_flags, request_ineligible, response_ineligible
from pcg.embedding import Embedder, make_embedder
from pcg.excerpt import SegmentTextCache
from pcg.failopen import aguard, analysis_errors, guard
from pcg.fingerprint import SemanticKey, semantic_key
from pcg.lineage import insert_with_lineage
from pcg.records import (
    build_record,
    build_segment_rows,
    request_log_mode,
    segment_texts,
    tenant_hash_for,
    volatile_segments,
)
from pcg.semantic import INDEX_KEYS, Lookup, SemanticCache
from pcg.sse_replay import replay_stream
from pcg.store import RequestRecord, RequestStore, SegmentRow
from pcg.stream_tee import StreamSummary, StreamTee
from pcg.upstreams import UnknownUpstreamError, resolve_upstream
from pcg.vectorstore import VectorStore, make_vector_store
from pcg.wire import upstream_url as build_upstream_url
from pcg.wire import wire_support

logger = logging.getLogger(__name__)
failopen_logger = logging.getLogger("pcg.failopen")


def _select_headers(headers: Mapping[str, str], names: tuple[str, ...]) -> dict[str, str]:
    return {name: headers[name] for name in names if name in headers}


def _feed_stream_tee(tee: StreamTee, chunk: bytes) -> bool:
    tee.feed(chunk)
    return True


def _stream_summary(
    tee: StreamTee, parse_stream: Callable[[bytes], StreamSummary]
) -> StreamSummary:
    return parse_stream(tee.raw_events_bytes())


def _stream_state(tee: StreamTee) -> tuple[bool, bool]:
    return tee.truncated, tee.failed


@dataclass(frozen=True)
class RoutedCall:
    """What a route's URL decides for a wire format that keeps it out of the body (Gemini)."""

    model: str
    stream: bool
    upstream_path: str  # replaces WireSupport.upstream_path
    query: dict[str, str]  # forwarded upstream; never the client's key

    def pseudo_headers(self) -> dict[str, str]:
        values = {MODEL_HEADER: self.model, STREAM_HEADER: "true" if self.stream else "false"}
        if "alt" in self.query:
            values[ALT_HEADER] = self.query["alt"]
        return values


_GEMINI_METHODS = {"generateContent": False, "streamGenerateContent": True}
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def gemini_route(target: str, query: Mapping[str, str]) -> RoutedCall | str:
    """``{model}:{method}`` from ``/v1beta/models/{target}``, or the reason it is refused."""
    model, _, method = target.rpartition(":")
    if method not in _GEMINI_METHODS:
        return "unsupported Gemini method"
    if not _MODEL_ID.fullmatch(model):
        return "invalid model id"
    if "key" in query:
        return "send the API key in the x-goog-api-key header, not the URL"
    forwarded = {"alt": query["alt"]} if "alt" in query else {}
    return RoutedCall(
        model=model,
        stream=_GEMINI_METHODS[method],
        upstream_path=f"/v1beta/models/{model}:{method}",
        query=forwarded,
    )


_NO_ROWS: tuple[SegmentRow, ...] = ()
_NO_VOLATILE: frozenset[int] = frozenset()


async def _insert_record(
    store: RequestStore,
    record: RequestRecord,
    segment_rows: Sequence[SegmentRow],
    window_requests: int,
    window_s: int,
    classify: ClassifyConfig | None,
    volatile: frozenset[int] = _NO_VOLATILE,
    texts: Sequence[str] | None = None,
    text_cache: SegmentTextCache | None = None,
) -> None:

    def write() -> None:
        with store.write_lock:
            insert_with_lineage(
                store,
                record,
                segment_rows,
                window_requests=window_requests,
                window_s=window_s,
                classify=classify,
                volatile=volatile,
                texts=texts,
                text_cache=text_cache,
            )

    await asyncio.to_thread(write)


async def _migrate_store(store: RequestStore) -> bool:
    await asyncio.to_thread(store.migrate)
    return True


def _record_parse_failure(error: Exception) -> None:
    analysis_errors.increment("parse_request")
    try:
        failopen_logger.warning("component=parse_request error=%s", type(error).__name__)
    except Exception:
        return


def _semantic_decision(
    parsed: CanonicalRequest,
    headers: Mapping[str, str],
    *,
    tenant_hash: str,
    wire_format: str,
    upstream: str,
    max_temperature: float,
) -> tuple[SemanticKey | None, str]:
    """``(key, "")`` when the request may use the semantic cache, else ``(None, status)`` with
    the ``x-pcg-semantic`` value: ``bypass`` (the client opted out) or ``ineligible``."""
    flags = client_flags(headers)
    if flags.bypass:
        return None, "bypass"
    if request_ineligible(parsed, flags, max_temperature=max_temperature) is not None:
        return None, "ineligible"
    if parse_tags(headers.get("x-pcg-tags")) is None:
        return None, "ineligible"  # an entry written now could not be invalidated by tag
    key = semantic_key(parsed, tenant_hash=tenant_hash, wire_format=wire_format, upstream=upstream)
    return (key, "") if isinstance(key, SemanticKey) else (None, "ineligible")


_INELIGIBLE: tuple[SemanticKey | None, str] = (None, "ineligible")


def _saved_tokens(usage: Usage | None) -> tuple[int | None, int | None]:
    """What a semantic hit did not spend: the original call's whole prompt and its output."""
    if usage is None:
        return None, None
    prompt = usage.input_tokens + (usage.cache_read_tokens or 0) + (usage.cache_write_tokens or 0)
    return prompt, usage.output_tokens


async def _semantic_lookup(
    cache: SemanticCache, key: SemanticKey, tenant_hash: str, upstream: str, timeout_s: float
) -> Lookup:
    return await asyncio.wait_for(
        asyncio.to_thread(cache.lookup, key, tenant_hash=tenant_hash, upstream=upstream),
        timeout=timeout_s,
    )


def _build_semantic_cache(
    settings: Settings,
    store: RequestStore,
    embedder: Embedder | None,
    vector_store: VectorStore | None,
) -> SemanticCache:
    embedder = embedder or make_embedder(settings.embed_model, settings.embed_cache_dir)
    if vector_store is None:
        api_key = settings.vector_api_key.get_secret_value() if settings.vector_api_key else None
        vector_store = make_vector_store(
            settings.vector_backend,
            embedder.dim,
            url=settings.vector_url,
            api_key=api_key,
            index_keys=INDEX_KEYS,
        )
    return SemanticCache(
        embedder,
        vector_store,
        store,
        ttl_s=settings.cache_ttl_s,
        threshold=settings.sim_threshold,
        thresholds=settings.sim_thresholds,
    )


async def _cleanup_loop(cache: SemanticCache, interval_s: float) -> None:
    """Purge expired semantic entries now and then every ``interval_s`` (REQ-SC-05)."""
    while True:
        purged = await aguard(
            "semantic_cleanup", asyncio.to_thread, cache.purge_expired, default=None
        )
        if purged is not None and any(purged):
            guard(
                "logging",
                logger.info,
                "semantic cleanup bodies=%d vectors=%d",
                *purged,
                default=None,
            )
        await asyncio.sleep(interval_s)


def purge_expired_content(
    store: RequestStore,
    semantic_on: bool,
    now: datetime | None = None,
    *,
    record_retention_d: int = 0,
) -> tuple[int, int, int]:
    """The retention job (ADR-033, ADR-038): (excerpts cleared, bodies deleted, records deleted)
    as of ``now``.

    Diff excerpts always. Stored semantic bodies only when the semantic cache is off: when it
    is on, its own cleanup removes bodies and vectors together. Text never outlives its expiry
    because a feature was switched off (G-5). Request records (with their segments and bust
    events) older than ``record_retention_d`` days, unless it is 0.
    """
    at = now or datetime.now(UTC)
    stamp = at.isoformat()
    excerpts = store.purge_expired_excerpts(stamp)
    bodies = 0 if semantic_on else store.purge_expired_semantic(stamp)
    records = 0
    if record_retention_d:
        records = store.purge_old_records((at - timedelta(days=record_retention_d)).isoformat())
    return excerpts, bodies, records


async def _retention_loop(
    store: RequestStore, semantic_on: bool, interval_s: float, record_retention_d: int
) -> None:
    """Run the retention job at startup and then every ``interval_s``; fail-open."""
    while True:
        purged = await aguard(
            "retention",
            asyncio.to_thread,
            purge_expired_content,
            store,
            semantic_on,
            record_retention_d=record_retention_d,
            default=None,
        )
        if purged is not None and any(purged):
            guard(
                "logging",
                logger.info,
                "retention excerpts=%d bodies=%d records=%d",
                *purged,
                default=None,
            )
        await asyncio.sleep(interval_s)


def _close_vector_store(cache: SemanticCache) -> None:
    close = getattr(cache.vectors, "close", None)
    if callable(close):
        close()


def create_app(
    settings: Settings,
    transport: httpx.AsyncBaseTransport | None = None,
    on_stream_complete: Callable[[StreamSummary | None, bool, bool], None] | None = None,
    stream_max_buffer_bytes: int = 1_048_576,
    db_url: str | None = None,
    embedder: Embedder | None = None,
    vector_store: VectorStore | None = None,
) -> FastAPI:
    # Defense in depth (ADR-033): scrub secrets from every log line the gateway can emit.
    secrets = (settings.admin_token, settings.tenant_hash_salt, settings.vector_api_key)
    guard(
        "log_redaction",
        redact.install,
        [s.get_secret_value() for s in secrets if s is not None],
        default=None,
    )
    store: RequestStore | None = None
    if settings.tenant_hash_salt is None:
        logger.warning("request records disabled: PCG_TENANT_HASH_SALT not set")
    else:
        store = guard("store_init", RequestStore, db_url or settings.db_url, default=None)

    # ADR-021: the semantic cache stores response bodies, so it is opt-in, needs request
    # records (tenant scoping) and is refused in log mode "off".
    semantic: SemanticCache | None = None
    if settings.semantic_cache:
        if settings.log_mode == "off":
            logger.warning("semantic cache disabled: PCG_LOG_MODE=off keeps no content")
        elif store is None:
            logger.warning("semantic cache disabled: request records are off")
        else:
            semantic = guard(
                "semantic_init",
                _build_semantic_cache,
                settings,
                store,
                embedder,
                vector_store,
                default=None,
            )

    # Stream records cut off by a disconnect are written by detached tasks (ADR-030).
    pending_records: set[asyncio.Task[None]] = set()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        nonlocal store
        async with httpx.AsyncClient(transport=transport, timeout=60.0) as client:
            app.state.http_client = client
            if store is not None:
                migrated = await aguard("store_migration", _migrate_store, store, default=False)
                if not migrated:
                    guard("store_dispose", store.dispose, default=None)
                    store = None
            loops: list[asyncio.Task[None]] = []
            if semantic is not None:
                loops.append(
                    asyncio.create_task(
                        _cleanup_loop(semantic, settings.semantic_cleanup_interval_s)
                    )
                )
            if store is not None:
                loops.append(
                    asyncio.create_task(
                        _retention_loop(
                            store,
                            semantic is not None,
                            settings.retention_interval_s,
                            settings.record_retention_d,
                        )
                    )
                )
            try:
                yield
            finally:
                if pending_records:
                    await asyncio.gather(*pending_records, return_exceptions=True)
                for loop in loops:
                    loop.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await loop
                if semantic is not None:
                    guard("semantic_close", _close_vector_store, semantic, default=None)
                if store is not None:
                    guard("store_dispose", store.dispose, default=None)

    app = FastAPI(lifespan=lifespan)
    app.state.analysis_errors = analysis_errors
    app.state.semantic_cache = semantic
    install_admin(app, settings, lambda: semantic, lambda: store)
    # ADR-018: segment text is held in memory only in full log mode, for diff excerpts.
    text_cache: SegmentTextCache | None = (
        guard("segment_text_cache", SegmentTextCache, default=None)
        if settings.log_mode == "full"
        else None
    )
    app.state.segment_texts = text_cache

    async def proxy(
        request: Request,
        path_upstream: str | None,
        background: BackgroundTasks,
        endpoint_wire: WireFormat,
        route: RoutedCall | None = None,
    ) -> Response:
        header_upstream = request.headers.get("x-pcg-upstream")
        if path_upstream is not None and header_upstream is not None:
            if path_upstream != header_upstream:
                return JSONResponse({"error": "conflicting upstream selection"}, status_code=400)
        requested = path_upstream if path_upstream is not None else header_upstream

        try:
            upstream_name, upstream = resolve_upstream(
                settings.upstreams,
                requested,
                settings.default_upstream,
            )
        except UnknownUpstreamError:
            return JSONResponse({"error": "unknown upstream"}, status_code=404)

        support = wire_support(endpoint_wire)
        if support is None or upstream.wire_format is not endpoint_wire:
            return JSONResponse(
                {"error": "upstream wire format does not match endpoint"}, status_code=400
            )

        raw_body = await request.body()
        adapter = support.adapter
        parsed: CanonicalRequest | None
        try:
            parse_headers: Mapping[str, str] = (
                request.headers if route is None else {**request.headers, **route.pseudo_headers()}
            )
            parsed = adapter.parse_request(raw_body, parse_headers)
        except ValueError:
            return JSONResponse({"error": "invalid request"}, status_code=400)
        except Exception as error:
            _record_parse_failure(error)
            parsed = None

        if parsed is None and route is not None:
            is_stream = route.stream
        elif parsed is None:
            probe: object = guard("stream_probe", json.loads, raw_body, default=None)
            is_stream = isinstance(probe, dict) and probe.get("stream") is True
        else:
            is_stream = parsed.stream

        allowed_headers: tuple[str, ...] = guard(
            "upstream_headers",
            lambda: (*support.extra_headers, *adapter.auth_header_names()),
            default=support.extra_headers,
        )
        upstream_headers: dict[str, str] = guard(
            "upstream_headers",
            _select_headers,
            request.headers,
            allowed_headers,
            default={},
        )
        upstream_url = build_upstream_url(
            upstream.base_url,
            route.upstream_path if route is not None else support.upstream_path,
            support.version_prefix,
            upstream.api_prefix,
        )
        if route is not None:
            if route.query:
                upstream_url += f"?{urlencode(route.query)}"

        tenant_hash: str | None = None
        salt = settings.tenant_hash_salt
        if store is not None and salt is not None and parsed is not None:
            salt_bytes = guard(
                "tenant_hash",
                lambda: salt.get_secret_value().encode(),
                default=None,
            )
            client_key = guard(
                "tenant_hash",
                support.client_key,
                request.headers,
                default=None,
            )
            if salt_bytes is not None and client_key is not None:
                tenant_hash = guard(
                    "tenant_hash",
                    tenant_hash_for,
                    salt_bytes,
                    client_key,
                    default=None,
                )
        session_id = guard(
            "session_id",
            request.headers.get,
            "x-pcg-session",
            default=None,
        )
        # x-pcg-log may lower the log mode for this request, never raise it (ADR-023).
        log_mode: str = guard(
            "log_mode",
            request_log_mode,
            settings.log_mode,
            request.headers.get("x-pcg-log"),
            default="off",
        )
        # One id per request: the record's primary key and the x-pcg-request-id header.
        request_id = str(uuid4())
        recorded = store is not None and tenant_hash is not None and parsed is not None
        # x-pcg-semantic for this response: hit | miss | bypass | ineligible; None when the
        # semantic cache is off for the whole gateway.
        semantic_status: str | None = None
        cache_mode = guard(
            "cache_profile",
            lambda: adapter.cache_profile().cache_mode.value,
            default="unknown",
        )
        classify_config: ClassifyConfig | None = guard(
            "classify_config",
            lambda: ClassifyConfig(
                profile=adapter.cache_profile(),
                ttl_s=settings.provider_cache_ttl_s,
                ttl_max_s=settings.autoprefix_cache_ttl_max_s,
                body_retention_h=settings.body_retention_h,
            ),
            default=None,
        )

        def make_record(
            *,
            upstream_status: int | None,
            complete: bool | None,
            truncated: bool,
            usage: Usage | None,
            latency_ms: float,
        ) -> RequestRecord:
            if tenant_hash is None or parsed is None:
                raise RuntimeError("recording is disabled")
            record = build_record(
                tenant_hash=tenant_hash,
                session_id=session_id,
                upstream=upstream_name,
                wire_format=upstream.wire_format.value,
                cache_mode=cache_mode,
                model=parsed.model,
                stream=parsed.stream,
                upstream_status=upstream_status,
                complete=complete,
                truncated=truncated,
                usage=usage,
                latency_ms=latency_ms,
                log_mode=log_mode,
                record_id=request_id,
            )
            return replace(
                record,
                semantic=semantic_status,
                similarity=lookup.similarity if lookup is not None else None,
                fingerprint=key.fingerprint if key is not None else None,
            )

        def pcg_headers() -> dict[str, str]:
            """Gateway headers on every proxied response (API.md)."""
            headers: dict[str, str] = {}
            if recorded:
                headers["x-pcg-request-id"] = request_id
            if semantic_status is not None:
                headers["x-pcg-semantic"] = semantic_status
            return headers

        def analysis_inputs() -> tuple[frozenset[int], tuple[str, ...] | None]:
            """Timestamp/UUID flags (all modes, only indexes kept) and, in full mode only, the
            segment texts for diff excerpts."""
            if parsed is None:
                return _NO_VOLATILE, None
            volatile = guard("volatile_scan", volatile_segments, parsed, default=_NO_VOLATILE)
            texts: tuple[str, ...] | None = None
            if text_cache is not None and log_mode == "full":
                texts = guard("segment_text", segment_texts, parsed, default=None)
            return volatile, texts

        def insert_response_record(
            body: bytes | None,
            upstream_status: int | None,
            latency_ms: float,
        ) -> None:
            active_store = store
            if active_store is None or tenant_hash is None or parsed is None:
                return
            usage: Usage | None = None
            if body is not None and upstream_status is not None and 200 <= upstream_status < 300:
                decoded: object = guard("usage", json.loads, body, default=None)
                if decoded is not None:
                    usage = guard("usage", adapter.extract_usage, decoded, default=None)
            record: RequestRecord | None = guard(
                "record_build",
                make_record,
                upstream_status=upstream_status,
                complete=None,
                truncated=False,
                usage=usage,
                latency_ms=latency_ms,
                default=None,
            )
            if record is not None:
                rows = guard(
                    "segment_hash", build_segment_rows, record.id, parsed, default=_NO_ROWS
                )
                volatile, texts = analysis_inputs()
                guard(
                    "record_insert",
                    insert_with_lineage,
                    active_store,
                    record,
                    rows,
                    window_requests=settings.lineage_window_requests,
                    window_s=settings.lineage_window_s,
                    classify=classify_config,
                    volatile=volatile,
                    texts=texts,
                    text_cache=text_cache,
                    default=None,
                )
            if semantic is not None and key is not None and body is not None:
                guard(
                    "semantic_write",
                    write_semantic,
                    semantic,
                    key,
                    body,
                    upstream_status,
                    default=None,
                )

        def write_semantic(
            cache: SemanticCache, key: SemanticKey, body: bytes, upstream_status: int | None
        ) -> None:
            if tenant_hash is None or parsed is None:
                return
            decoded: object = json.loads(body)
            reason = response_ineligible(upstream.wire_format.value, upstream_status, decoded)
            if reason is not None:
                return
            cache.write(
                key,
                body.decode("utf-8"),
                tags=parse_tags(request.headers.get("x-pcg-tags")) or (),
                tenant_hash=tenant_hash,
                upstream=upstream_name,
                wire_format=upstream.wire_format.value,
                model=parsed.model,
                vector=lookup.vector if lookup is not None else None,
            )

        def schedule_record(
            body: bytes | None,
            upstream_status: int | None,
            latency_ms: float,
        ) -> None:
            guard(
                "record_schedule",
                background.add_task,
                insert_response_record,
                body,
                upstream_status,
                latency_ms,
                default=None,
            )

        def insert_hit_record(latency_ms: float, entry_id: str | None, body: str) -> None:
            active_store = store
            if active_store is None:
                return
            record: RequestRecord | None = guard(
                "record_build",
                make_record,
                upstream_status=None,
                complete=True,
                truncated=False,
                usage=None,  # a hit spends nothing upstream
                latency_ms=latency_ms,
                default=None,
            )
            if record is None:
                return
            original: Usage | None = guard(
                "usage", lambda: adapter.extract_usage(json.loads(body)), default=None
            )
            saved_input, saved_output = _saved_tokens(original)
            record = replace(
                record,
                semantic_entry_id=entry_id,
                saved_input_tokens=saved_input,
                saved_output_tokens=saved_output,
            )
            guard("record_insert", active_store.insert, record, default=None)

        def replay_hit(
            body: str, similarity: float | None, entry_id: str | None
        ) -> Response | None:
            """The cached answer in the client's shape (REQ-SC-07), or None to go upstream."""
            nonlocal semantic_status
            if parsed is None:
                return None
            headers = {"x-pcg-semantic": "hit"}
            if recorded:
                headers["x-pcg-request-id"] = request_id
            if similarity is not None:
                headers["x-pcg-semantic-score"] = f"{similarity:.4f}"
            content: bytes | None
            if is_stream:
                params = parsed.params
                content = guard(
                    "semantic_replay",
                    lambda: replay_stream(upstream.wire_format.value, json.loads(body), params),
                    default=None,
                )
                media_type = "text/event-stream"
            else:
                content = body.encode("utf-8")
                media_type = "application/json"
            if content is None:
                return None
            semantic_status = "hit"
            guard(
                "record_schedule",
                background.add_task,
                insert_hit_record,
                (perf_counter() - started_at) * 1000,
                entry_id,
                body,
                default=None,
            )
            return Response(
                content=content,
                status_code=200,
                media_type=media_type,
                headers=headers,
                background=background,
            )

        started_at = perf_counter()
        key: SemanticKey | None = None
        lookup: Lookup | None = None
        if semantic is not None:
            if log_mode == "off":
                # Log mode off for this request: no lookup, no stored body (ADR-021, ADR-023).
                semantic_status = "bypass"
            elif tenant_hash is None or parsed is None:
                semantic_status = "ineligible"
            else:
                key, semantic_status = guard(
                    "semantic_key",
                    _semantic_decision,
                    parsed,
                    request.headers,
                    tenant_hash=tenant_hash,
                    wire_format=upstream.wire_format.value,
                    upstream=upstream_name,
                    max_temperature=settings.semantic_max_temperature,
                    default=_INELIGIBLE,
                )
            if key is not None and tenant_hash is not None:
                semantic_status = "miss"  # until a hit is replayed
                lookup = await aguard(
                    "semantic_lookup",
                    _semantic_lookup,
                    semantic,
                    key,
                    tenant_hash,
                    upstream_name,
                    settings.semantic_timeout_s,
                    default=None,
                )
            if lookup is not None and lookup.body is not None:
                hit = replay_hit(lookup.body, lookup.similarity, lookup.entry_id)
                if hit is not None:
                    return hit
                lookup = replace(lookup, entry_id=None, body=None)  # replay failed: a miss

        if is_stream:
            stream_context = app.state.http_client.stream(
                "POST",
                upstream_url,
                headers=upstream_headers,
                content=raw_body,
            )
            try:
                upstream_response = await stream_context.__aenter__()
            except httpx.HTTPError:
                schedule_record(None, None, (perf_counter() - started_at) * 1000)
                return JSONResponse(
                    {"error": "upstream unreachable"},
                    status_code=502,
                    headers=pcg_headers(),
                    background=background,
                )

            if not upstream_response.is_success:
                try:
                    try:
                        error_body = await upstream_response.aread()
                    except httpx.HTTPError:
                        schedule_record(
                            None,
                            upstream_response.status_code,
                            (perf_counter() - started_at) * 1000,
                        )
                        return JSONResponse(
                            {"error": "upstream unreachable"},
                            status_code=502,
                            headers=pcg_headers(),
                            background=background,
                        )
                finally:
                    await aguard(
                        "stream_close",
                        stream_context.__aexit__,
                        None,
                        None,
                        None,
                        default=None,
                    )
                schedule_record(
                    error_body,
                    upstream_response.status_code,
                    (perf_counter() - started_at) * 1000,
                )
                response_headers = pcg_headers()
                if "content-type" in upstream_response.headers:
                    response_headers["content-type"] = upstream_response.headers["content-type"]
                return Response(
                    content=error_body,
                    status_code=upstream_response.status_code,
                    headers=response_headers,
                    background=background,
                )

            tee: StreamTee | None = guard(
                "stream_tee",
                StreamTee,
                stream_max_buffer_bytes,
                default=None,
            )

            async def stream_body() -> AsyncIterator[bytes]:
                summary: StreamSummary | None = None
                feed_failed = tee is None
                relayed = False
                try:
                    # Decoded bytes: the content-encoding header is not forwarded, so a
                    # compressed upstream stream (Gemini gzips JSON-array streams) must
                    # reach the client, and the tee, already decompressed.
                    async for chunk in upstream_response.aiter_bytes():
                        if tee is not None:
                            feed_ok = guard(
                                "stream_tee",
                                _feed_stream_tee,
                                tee,
                                chunk,
                                default=False,
                            )
                            feed_failed = feed_failed or not feed_ok
                        yield chunk
                    relayed = True
                finally:
                    await aguard(
                        "stream_close",
                        stream_context.__aexit__,
                        None,
                        None,
                        None,
                        default=None,
                    )
                    if tee is not None:
                        summary = guard(
                            "stream_summary",
                            _stream_summary,
                            tee,
                            support.parse_stream,
                            default=None,
                        )
                        truncated, tee_failed = guard(
                            "stream_tee",
                            _stream_state,
                            tee,
                            default=(False, True),
                        )
                    else:
                        truncated, tee_failed = False, True
                    guard(
                        "stream_summary",
                        setattr,
                        request.state,
                        "stream_summary",
                        summary,
                        default=None,
                    )
                    if on_stream_complete is not None:
                        guard(
                            "callback",
                            on_stream_complete,
                            summary,
                            truncated,
                            tee_failed or feed_failed,
                            default=None,
                        )
                    active_store = store
                    if active_store is not None and tenant_hash is not None and parsed is not None:
                        record: RequestRecord | None = guard(
                            "record_build",
                            make_record,
                            upstream_status=upstream_response.status_code,
                            complete=summary.complete if summary is not None else False,
                            truncated=truncated,
                            usage=summary.usage if summary is not None else None,
                            latency_ms=(perf_counter() - started_at) * 1000,
                            default=None,
                        )
                        if record is not None:
                            rows = guard(
                                "segment_hash",
                                build_segment_rows,
                                record.id,
                                parsed,
                                default=_NO_ROWS,
                            )
                            volatile, texts = analysis_inputs()
                            insert_args = (
                                "record_insert",
                                _insert_record,
                                active_store,
                                record,
                                rows,
                                settings.lineage_window_requests,
                                settings.lineage_window_s,
                                classify_config,
                                volatile,
                                texts,
                                text_cache,
                            )
                            # Never inside the stream: the client's last byte must not wait for
                            # the database (REQ-GW-04). Background tasks run after the response
                            # but are skipped when the client disconnects, so a cut-off stream
                            # gets a detached task, drained at shutdown (ADR-030).
                            if relayed:
                                guard(
                                    "record_schedule",
                                    background.add_task,
                                    partial(aguard, *insert_args, default=None),
                                    default=None,
                                )
                            else:
                                task = asyncio.create_task(aguard(*insert_args, default=None))
                                pending_records.add(task)
                                task.add_done_callback(pending_records.discard)
                    guard(
                        "logging",
                        logger.info,
                        "upstream=%s status=%d complete=%s truncated=%s duration_ms=%.3f",
                        upstream_name,
                        upstream_response.status_code,
                        summary.complete if summary is not None else False,
                        truncated,
                        (perf_counter() - started_at) * 1000,
                        default=None,
                    )

            content_type = upstream_response.headers.get("content-type", "text/event-stream")
            return StreamingResponse(
                stream_body(),
                status_code=upstream_response.status_code,
                headers={**pcg_headers(), "content-type": content_type},
                background=background,
            )

        try:
            upstream_response = await app.state.http_client.post(
                upstream_url,
                headers=upstream_headers,
                content=raw_body,
            )
        except httpx.HTTPError:
            schedule_record(None, None, (perf_counter() - started_at) * 1000)
            return JSONResponse(
                {"error": "upstream unreachable"},
                status_code=502,
                headers=pcg_headers(),
                background=background,
            )

        schedule_record(
            upstream_response.content,
            upstream_response.status_code,
            (perf_counter() - started_at) * 1000,
        )
        response_headers = pcg_headers()
        if "content-type" in upstream_response.headers:
            response_headers["content-type"] = upstream_response.headers["content-type"]
        return Response(
            content=upstream_response.content,
            status_code=upstream_response.status_code,
            headers=response_headers,
            background=background,
        )

    @app.post("/v1/messages")
    async def default_messages(request: Request, background: BackgroundTasks) -> Response:
        return await proxy(request, None, background, WireFormat.ANTHROPIC_MESSAGES)

    @app.post("/u/{upstream}/v1/messages")
    async def named_messages(
        upstream: str, request: Request, background: BackgroundTasks
    ) -> Response:
        return await proxy(request, upstream, background, WireFormat.ANTHROPIC_MESSAGES)

    @app.post("/v1/chat/completions")
    async def default_chat(request: Request, background: BackgroundTasks) -> Response:
        return await proxy(request, None, background, WireFormat.OPENAI_CHAT)

    @app.post("/u/{upstream}/v1/chat/completions")
    async def named_chat(upstream: str, request: Request, background: BackgroundTasks) -> Response:
        return await proxy(request, upstream, background, WireFormat.OPENAI_CHAT)

    @app.post("/v1/responses")
    async def default_responses(request: Request, background: BackgroundTasks) -> Response:
        return await proxy(request, None, background, WireFormat.OPENAI_RESPONSES)

    @app.post("/u/{upstream}/v1/responses")
    async def named_responses(
        upstream: str, request: Request, background: BackgroundTasks
    ) -> Response:
        return await proxy(request, upstream, background, WireFormat.OPENAI_RESPONSES)

    async def gemini(
        request: Request, upstream: str | None, target: str, background: BackgroundTasks
    ) -> Response:
        route = gemini_route(target, request.query_params)
        if isinstance(route, str):
            return JSONResponse({"error": route}, status_code=400)
        return await proxy(request, upstream, background, WireFormat.GEMINI, route)

    @app.post("/v1beta/models/{target}")
    async def default_gemini(
        target: str, request: Request, background: BackgroundTasks
    ) -> Response:
        return await gemini(request, None, target, background)

    @app.post("/u/{upstream}/v1beta/models/{target}")
    async def named_gemini(
        upstream: str, target: str, request: Request, background: BackgroundTasks
    ) -> Response:
        return await gemini(request, upstream, target, background)

    return app
