"""Admin API: health, request records, busts, metrics and semantic cache invalidation.

M4.5 added health and invalidation (REQ-SC-06); M5.1 adds the read routes (REQ-OBS-01,
REQ-OBS-02). Every route but ``/pcg/health`` needs ``Authorization: Bearer <PCG_ADMIN_TOKEN>``,
a gateway token separate from provider keys (REQ-SEC-01). With no token configured (or one
shorter than ``MIN_TOKEN_LENGTH``) those routes answer 503 instead of running unauthenticated.
The token is checked before any parameter is validated.

Nothing here returns prompt or response text except bust diff excerpts, which exist only in
``full`` log mode and are dropped once they expire (ADR-018).
"""

import asyncio
import hmac
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from pcg.config import Settings
from pcg.observe import (
    CursorError,
    Prices,
    decode_cursor,
    list_busts,
    list_requests,
    metrics,
    request_detail,
)
from pcg.reporting import ReportError, parse_since
from pcg.semantic import SemanticCache
from pcg.store import RequestStore

logger = logging.getLogger(__name__)

MIN_TOKEN_LENGTH = 16
TAG_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
MAX_TAGS_PER_REQUEST = 16
MAX_PAGE = 200


def parse_tags(raw: str | None) -> tuple[str, ...] | None:
    """Tags from ``x-pcg-tags: a,b``: an empty tuple when absent, None when invalid."""
    if raw is None or not raw.strip():
        return ()
    tags = tuple(sorted({part.strip() for part in raw.split(",") if part.strip()}))
    if len(tags) > MAX_TAGS_PER_REQUEST:
        return None
    if not all(TAG_PATTERN.fullmatch(tag) for tag in tags):
        return None
    return tags


class AdminError(Exception):
    """An admin API error with the ``{"error": ...}`` body every admin route uses."""

    def __init__(
        self,
        status: int,
        message: str,
        details: list[str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.details = details
        self.headers = headers


def _error_response(error: AdminError) -> JSONResponse:
    body: dict[str, Any] = {"error": error.message}
    if error.details is not None:
        body["details"] = error.details
    return JSONResponse(body, status_code=error.status, headers=error.headers)


# --- models (they also generate the OpenAPI schema and API.md) -------------------------------


class InvalidateRequest(BaseModel):
    """Entries matching every given selector are deleted: the fingerprint, any of the tags,
    any of the ids."""

    model_config = ConfigDict(extra="forbid")

    fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    tags: list[str] = Field(default_factory=list, max_length=100)
    ids: list[str] = Field(default_factory=list, max_length=1000)

    @field_validator("tags")
    @classmethod
    def valid_tags(cls, tags: list[str]) -> list[str]:
        for tag in tags:
            if not TAG_PATTERN.fullmatch(tag):
                raise ValueError(f"invalid tag {tag!r}")
        return tags

    @field_validator("ids")
    @classmethod
    def valid_ids(cls, ids: list[str]) -> list[str]:
        return [str(UUID(entry_id)) for entry_id in ids]

    @model_validator(mode="after")
    def some_selector(self) -> "InvalidateRequest":
        if self.fingerprint is None and not self.tags and not self.ids:
            raise ValueError("give at least one of fingerprint, tags or ids")
        return self


class Health(BaseModel):
    status: str


class Deleted(BaseModel):
    deleted: int = Field(description="Semantic cache entries deleted.")


class RequestItem(BaseModel):
    """One proxied request. Hashes, counts and labels only: never prompt or response text."""

    id: str = Field(description="Also sent to the client as `x-pcg-request-id`.")
    created_at: str = Field(description="ISO-8601 UTC, when the response completed.")
    tenant_hash: str = Field(description="Salted hash of the client's provider key.")
    session_id: str | None
    upstream: str
    wire_format: str
    cache_mode: str
    model: str
    stream: bool
    upstream_status: int | None = Field(description="Null for semantic hits and network errors.")
    complete: bool | None
    truncated: bool
    input_tokens: int | None = Field(description="Uncached prompt tokens.")
    output_tokens: int | None
    cache_write_tokens: int | None
    cache_read_tokens: int | None
    latency_ms: float
    log_mode: str = Field(description="This request's log mode (`x-pcg-log` applied).")
    predecessor_id: str | None
    lineage_source: str | None
    divergence_index: int | None
    divergence_kind: str | None
    classification: str | None
    diagnosis: str | None
    semantic: str | None = Field(
        description="hit | miss | bypass | ineligible; null when the semantic cache is off."
    )
    similarity: float | None = Field(description="Best score found in scope, hit or miss.")
    fingerprint: str | None = Field(
        description="Semantic context fingerprint; usable with `POST /pcg/cache/invalidate`."
    )
    semantic_entry_id: str | None = Field(description="The entry served, on hits only.")
    saved_input_tokens: int | None = Field(
        description="On hits: the original call's whole prompt, not spent again."
    )
    saved_output_tokens: int | None = Field(description="On hits: the original call's output.")


class RequestPage(BaseModel):
    items: list[RequestItem]
    next_cursor: str | None = Field(description="Pass as `cursor` for the next (older) page.")


class SegmentItem(BaseModel):
    idx: int
    kind: str
    role: str | None
    raw_hash: str
    canon_hash: str
    byte_len: int
    has_breakpoint: bool


class BustItem(BaseModel):
    id: str
    request_id: str
    created_at: str
    segment_idx: int | None
    diagnosis: str
    est_tokens_lost: int | None
    diff_excerpt: str | None = Field(
        description="Only stored in `full` log mode; null once expired (PCG_BODY_RETENTION_H)."
    )


class RequestDetail(RequestItem):
    segments: list[SegmentItem]
    busts: list[BustItem]


class BustListItem(BustItem):
    tenant_hash: str
    session_id: str | None
    model: str
    upstream: str
    log_mode: str = Field(description="The busted request's log mode.")


class BustPage(BaseModel):
    items: list[BustListItem]
    next_cursor: str | None = Field(description="Pass as `cursor` for the next (older) page.")


class ProviderCacheMetrics(BaseModel):
    prompt_tokens: int = Field(description="Uncached + cache write + cache read, known reads only.")
    cache_read_tokens: int
    cache_write_tokens: int
    hit_ratio: float | None = Field(description="cache_read_tokens / prompt_tokens.")


class SemanticCacheMetrics(BaseModel):
    lookups: int
    hits: int
    misses: int
    bypassed: int
    ineligible: int
    upstream_failed: int = Field(
        description="Misses whose provider call then failed (non-2xx or no answer), such as a "
        "429 or 503 the client retried; not counted in lookups, misses or hit_ratio."
    )
    hit_ratio: float | None = Field(description="hits / lookups.")
    saved_input_tokens: int
    saved_output_tokens: int


class BustMetrics(BaseModel):
    count: int
    est_tokens_lost: int
    by_diagnosis: dict[str, int]


class Savings(BaseModel):
    provider_cache_usd: float = Field(description="cache reads x (input price - read price).")
    semantic_cache_usd: float = Field(description="saved tokens at the input and output prices.")
    total_usd: float


class Metrics(BaseModel):
    requests: int
    classes: dict[str, int]
    provider_cache: ProviderCacheMetrics
    semantic_cache: SemanticCacheMetrics
    busts: BustMetrics
    savings: Savings | None = Field(description="Only when all three prices are given.")


# --- router ----------------------------------------------------------------------------------


def _since(raw: str | None) -> datetime | None:
    if raw is None:
        return None
    try:
        return parse_since(raw, datetime.now(UTC))
    except ReportError as error:
        raise AdminError(422, "invalid request", [str(error).replace("--since", "since")]) from None


def _cursor(raw: str | None) -> tuple[str, str] | None:
    if raw is None:
        return None
    try:
        return decode_cursor(raw)
    except CursorError:
        raise AdminError(422, "invalid request", ["invalid cursor"]) from None


SINCE = Query(description="`30m`, `1h`, `7d` or an ISO-8601 time (UTC if no offset).")
CURSOR = Query(description="`next_cursor` from the previous page.")
LIMIT = Query(ge=1, le=MAX_PAGE, description="Page size.")
TENANT = Query(description="Only this tenant hash.")
SESSION = Query(description="Only this `x-pcg-session`.")


def admin_router(
    settings: Settings,
    semantic: Callable[[], SemanticCache | None],
    store: Callable[[], RequestStore | None] = lambda: None,
) -> APIRouter:
    router = APIRouter(prefix="/pcg")
    token = settings.admin_token.get_secret_value() if settings.admin_token else None
    if token is not None and len(token) < MIN_TOKEN_LENGTH:
        logger.warning("admin API disabled: PCG_ADMIN_TOKEN is shorter than %d", MIN_TOKEN_LENGTH)
        token = None
    elif token is None:
        logger.warning("admin API disabled: PCG_ADMIN_TOKEN not set")

    def require_admin(authorization: Annotated[str | None, Header()] = None) -> None:
        if token is None:
            raise AdminError(503, "admin API disabled: PCG_ADMIN_TOKEN not set")
        scheme, _, given = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            given.strip().encode(), token.encode()
        ):
            raise AdminError(401, "unauthorized", headers={"www-authenticate": "Bearer"})

    def records() -> RequestStore:
        active = store()
        if active is None:
            raise AdminError(409, "request records are off (PCG_TENANT_HASH_SALT not set)")
        return active

    admin = [Depends(require_admin)]

    @router.get("/health", summary="Liveness (no auth).")
    async def health() -> Health:
        return Health(status="ok")

    @router.get(
        "/requests",
        dependencies=admin,
        summary="Request records, newest first.",
        response_model=RequestPage,
    )
    async def requests_page(
        limit: Annotated[int, LIMIT] = 50,
        cursor: Annotated[str | None, CURSOR] = None,
        since: Annotated[str | None, SINCE] = None,
        tenant: Annotated[str | None, TENANT] = None,
        session: Annotated[str | None, SESSION] = None,
        classification: Annotated[str | None, Query(description="e.g. `BUST`.")] = None,
        diagnosis: Annotated[str | None, Query(description="e.g. `VOLATILE_VALUE`.")] = None,
        semantic: Annotated[
            str | None, Query(description="hit | miss | bypass | ineligible.")
        ] = None,
    ) -> Any:
        engine = records().engine
        page = await asyncio.to_thread(
            list_requests,
            engine,
            limit=limit,
            cursor=_cursor(cursor),
            since=_since(since),
            tenant=tenant,
            session=session,
            classification=classification,
            diagnosis=diagnosis,
            semantic=semantic,
        )
        return {"items": page.items, "next_cursor": page.next_cursor}

    @router.get(
        "/requests/{request_id}",
        dependencies=admin,
        summary="One request with its segment hashes and bust event.",
        response_model=RequestDetail,
        responses={404: {"description": "No such request."}},
    )
    async def request_by_id(request_id: str) -> Any:
        engine = records().engine
        detail = await asyncio.to_thread(request_detail, engine, request_id, now=datetime.now(UTC))
        if detail is None:
            raise AdminError(404, "no such request")
        return detail

    @router.get(
        "/busts",
        dependencies=admin,
        summary="Bust events with their diagnosis, newest first.",
        response_model=BustPage,
    )
    async def busts_page(
        limit: Annotated[int, LIMIT] = 50,
        cursor: Annotated[str | None, CURSOR] = None,
        since: Annotated[str | None, SINCE] = None,
        tenant: Annotated[str | None, TENANT] = None,
        session: Annotated[str | None, SESSION] = None,
        diagnosis: Annotated[str | None, Query(description="e.g. `VOLATILE_VALUE`.")] = None,
    ) -> Any:
        engine = records().engine
        page = await asyncio.to_thread(
            list_busts,
            engine,
            limit=limit,
            now=datetime.now(UTC),
            cursor=_cursor(cursor),
            since=_since(since),
            tenant=tenant,
            session=session,
            diagnosis=diagnosis,
        )
        return {"items": page.items, "next_cursor": page.next_cursor}

    @router.get(
        "/metrics",
        dependencies=admin,
        summary="Hit ratios, savings and busts by diagnosis.",
        response_model=Metrics,
    )
    async def metrics_view(
        since: Annotated[str | None, SINCE] = None,
        tenant: Annotated[str | None, TENANT] = None,
        input_usd_per_mtok: Annotated[
            float | None, Query(ge=0, description="Uncached input price, USD per 1M tokens.")
        ] = None,
        cache_read_usd_per_mtok: Annotated[
            float | None, Query(ge=0, description="Cache read price, USD per 1M tokens.")
        ] = None,
        output_usd_per_mtok: Annotated[
            float | None, Query(ge=0, description="Output price, USD per 1M tokens.")
        ] = None,
    ) -> Any:
        given = [input_usd_per_mtok, cache_read_usd_per_mtok, output_usd_per_mtok]
        prices: Prices | None = None
        if all(price is not None for price in given):
            prices = Prices(
                input=float(input_usd_per_mtok or 0),
                cache_read=float(cache_read_usd_per_mtok or 0),
                output=float(output_usd_per_mtok or 0),
            )
        elif any(price is not None for price in given):
            raise AdminError(
                422,
                "invalid request",
                [
                    "give all of input_usd_per_mtok, cache_read_usd_per_mtok and "
                    "output_usd_per_mtok, or none"
                ],
            )
        engine = records().engine
        return await asyncio.to_thread(
            metrics, engine, since=_since(since), tenant=tenant, prices=prices
        )

    @router.post(
        "/cache/invalidate",
        dependencies=admin,
        summary="Delete semantic cache entries matching every given selector.",
        response_model=Deleted,
        responses={
            409: {"description": "Semantic cache disabled."},
            422: {"description": "Invalid body."},
        },
    )
    async def invalidate(body: dict[str, object]) -> Any:
        try:
            selection = InvalidateRequest.model_validate(body)
        except ValidationError as error:
            details = [str(item.get("msg", "")) for item in error.errors()]
            raise AdminError(422, "invalid request", details) from None
        cache = semantic()
        if cache is None:
            raise AdminError(409, "semantic cache is disabled")
        try:
            deleted = await asyncio.to_thread(
                cache.invalidate,
                fingerprint=selection.fingerprint,
                tags=selection.tags,
                entry_ids=selection.ids,
            )
        except Exception as error:
            logger.warning("component=semantic_invalidate error=%s", type(error).__name__)
            raise AdminError(500, "invalidation failed") from None
        logger.info("semantic invalidation deleted=%d", deleted)
        return {"deleted": deleted}

    return router


def install_admin(
    app: FastAPI,
    settings: Settings,
    semantic: Callable[[], SemanticCache | None],
    store: Callable[[], RequestStore | None],
) -> None:
    """Mount the admin routes and give every admin error the same ``{"error": ...}`` body."""

    async def admin_error(request: Request, error: Exception) -> JSONResponse:
        del request
        if not isinstance(error, AdminError):
            raise error
        return _error_response(error)

    async def invalid(request: Request, error: Exception) -> JSONResponse:
        del request
        if not isinstance(error, RequestValidationError):
            raise error
        details = [str(item.get("msg", "")) for item in error.errors()]
        return JSONResponse({"error": "invalid request", "details": details}, status_code=422)

    app.add_exception_handler(AdminError, admin_error)
    app.add_exception_handler(RequestValidationError, invalid)
    app.include_router(admin_router(settings, semantic, store))


__all__ = ["AdminError", "InvalidateRequest", "admin_router", "install_admin", "parse_tags"]
