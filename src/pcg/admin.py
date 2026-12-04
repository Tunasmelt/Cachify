"""Admin API (M4.5): health and semantic cache invalidation (REQ-SC-06, REQ-SEC-01).

Every route but ``/pcg/health`` needs ``Authorization: Bearer <PCG_ADMIN_TOKEN>``, a gateway
token separate from provider keys. With no token configured (or one shorter than
``MIN_TOKEN_LENGTH``) the admin routes answer 503 instead of running unauthenticated.
"""

import asyncio
import hmac
import logging
import re
from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from pcg.config import Settings
from pcg.semantic import SemanticCache

logger = logging.getLogger(__name__)

MIN_TOKEN_LENGTH = 16
TAG_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
MAX_TAGS_PER_REQUEST = 16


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


def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def admin_router(settings: Settings, semantic: Callable[[], SemanticCache | None]) -> APIRouter:
    router = APIRouter(prefix="/pcg")
    token = settings.admin_token.get_secret_value() if settings.admin_token else None
    if token is not None and len(token) < MIN_TOKEN_LENGTH:
        logger.warning("admin API disabled: PCG_ADMIN_TOKEN is shorter than %d", MIN_TOKEN_LENGTH)
        token = None
    elif token is None:
        logger.warning("admin API disabled: PCG_ADMIN_TOKEN not set")

    def unauthorized(authorization: str | None) -> JSONResponse | None:
        if token is None:
            return _error("admin API disabled: PCG_ADMIN_TOKEN not set", 503)
        scheme, _, given = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            given.strip().encode(), token.encode()
        ):
            return JSONResponse(
                {"error": "unauthorized"},
                status_code=401,
                headers={"www-authenticate": "Bearer"},
            )
        return None

    @router.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @router.post("/cache/invalidate")
    async def invalidate(
        body: dict[str, object],
        authorization: Annotated[str | None, Header()] = None,
    ) -> JSONResponse:
        denied = unauthorized(authorization)
        if denied is not None:
            return denied
        try:
            selection = InvalidateRequest.model_validate(body)
        except ValidationError as error:
            details = [str(item.get("msg", "")) for item in error.errors()]
            return JSONResponse({"error": "invalid request", "details": details}, 422)
        cache = semantic()
        if cache is None:
            return _error("semantic cache is disabled", 409)
        try:
            deleted = await asyncio.to_thread(
                cache.invalidate,
                fingerprint=selection.fingerprint,
                tags=selection.tags,
                entry_ids=selection.ids,
            )
        except Exception as error:
            logger.warning("component=semantic_invalidate error=%s", type(error).__name__)
            return _error("invalidation failed", 500)
        logger.info("semantic invalidation deleted=%d", deleted)
        return JSONResponse({"deleted": deleted})

    return router


__all__ = ["InvalidateRequest", "admin_router", "parse_tags"]
