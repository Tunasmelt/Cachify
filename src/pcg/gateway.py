import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from time import perf_counter

import httpx
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from pcg.adapters.types import CanonicalRequest, Usage
from pcg.admin import admin_router, parse_tags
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
    await asyncio.to_thread(
        insert_with_lineage,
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


async def _migrate_store(store: RequestStore) -> bool:
    await asyncio.to_thread(store.migrate)
    return True


def _record_parse_failure(error: Exception) -> None:
    analysis_errors.increment("parse_request")
    try:
        failopen_logger.warning("component=parse_request error=%s", type(error).__name__)
    except Exception:
        return


def _semantic_key_for(
    parsed: CanonicalRequest,
    headers: Mapping[str, str],
    *,
    tenant_hash: str,
    wire_format: str,
    upstream: str,
    max_temperature: float,
) -> SemanticKey | None:
    """The request's semantic key, or None when it must skip the semantic cache."""
    flags = client_flags(headers)
    if request_ineligible(parsed, flags, max_temperature=max_temperature) is not None:
        return None
    if parse_tags(headers.get("x-pcg-tags")) is None:
        return None  # invalid tags: an entry written now could not be invalidated by tag
    key = semantic_key(parsed, tenant_hash=tenant_hash, wire_format=wire_format, upstream=upstream)
    return key if isinstance(key, SemanticKey) else None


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
            cleanup: asyncio.Task[None] | None = None
            if semantic is not None:
                cleanup = asyncio.create_task(
                    _cleanup_loop(semantic, settings.semantic_cleanup_interval_s)
                )
            try:
                yield
            finally:
                if cleanup is not None:
                    cleanup.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await cleanup
                if semantic is not None:
                    guard("semantic_close", _close_vector_store, semantic, default=None)
                if store is not None:
                    guard("store_dispose", store.dispose, default=None)

    app = FastAPI(lifespan=lifespan)
    app.state.analysis_errors = analysis_errors
    app.state.semantic_cache = semantic
    app.include_router(admin_router(settings, lambda: semantic))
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
            parsed = adapter.parse_request(raw_body, request.headers)
        except ValueError:
            return JSONResponse({"error": "invalid request"}, status_code=400)
        except Exception as error:
            _record_parse_failure(error)
            parsed = None

        if parsed is None:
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
        upstream_url = f"{upstream.base_url.rstrip('/')}{support.upstream_path}"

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
            )
            if lookup is None:
                return record
            return replace(
                record,
                semantic="hit" if lookup.hit else "miss",
                similarity=lookup.similarity,
            )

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

        def insert_hit_record(latency_ms: float) -> None:
            active_store = store
            if active_store is None:
                return
            record: RequestRecord | None = guard(
                "record_build",
                make_record,
                upstream_status=None,
                complete=True,
                truncated=False,
                usage=None,
                latency_ms=latency_ms,
                default=None,
            )
            if record is not None:
                guard("record_insert", active_store.insert, record, default=None)

        def replay_hit(body: str, similarity: float | None) -> Response | None:
            """The cached answer in the client's shape (REQ-SC-07), or None to go upstream."""
            if parsed is None:
                return None
            headers = {"x-pcg-semantic": "hit"}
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
            guard(
                "record_schedule",
                background.add_task,
                insert_hit_record,
                (perf_counter() - started_at) * 1000,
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
        # Log mode off for this request: no lookup and no stored body (ADR-021, ADR-023).
        if (
            semantic is not None
            and log_mode != "off"
            and tenant_hash is not None
            and parsed is not None
        ):
            key = guard(
                "semantic_key",
                _semantic_key_for,
                parsed,
                request.headers,
                tenant_hash=tenant_hash,
                wire_format=upstream.wire_format.value,
                upstream=upstream_name,
                max_temperature=settings.semantic_max_temperature,
                default=None,
            )
            if key is not None:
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
                hit = replay_hit(lookup.body, lookup.similarity)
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
                    {"error": "upstream unreachable"}, status_code=502, background=background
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
                response_headers = {}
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
                try:
                    async for chunk in upstream_response.aiter_raw():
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
                            await aguard(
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
                                default=None,
                            )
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
                headers={"content-type": content_type},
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
                {"error": "upstream unreachable"}, status_code=502, background=background
            )

        schedule_record(
            upstream_response.content,
            upstream_response.status_code,
            (perf_counter() - started_at) * 1000,
        )
        response_headers = {}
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

    return app
