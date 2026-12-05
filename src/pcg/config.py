import ipaddress
import json
import re
from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class WireFormat(StrEnum):
    ANTHROPIC_MESSAGES = "anthropic-messages"
    OPENAI_CHAT = "openai-chat"
    OPENAI_RESPONSES = "openai-responses"
    GEMINI = "gemini"


class AuthStyle(StrEnum):
    X_API_KEY = "x-api-key"
    BEARER = "bearer"
    X_GOOG_API_KEY = "x-goog-api-key"


# REQ-SEC-03 (ADR-033): hosts a gateway must never call, whatever the operator configures.
METADATA_HOSTS = frozenset(
    {"metadata", "metadata.google.internal", "metadata.goog", "instance-data"}
)
METADATA_ADDRESSES = frozenset(
    ipaddress.ip_address(a) for a in ("169.254.169.254", "fd00:ec2::254", "100.100.100.200")
)
# Names that never resolve on the public internet (RFC 6761, RFC 8375, ICANN's .internal).
PRIVATE_SUFFIXES = (
    ".localhost",
    ".test",
    ".invalid",
    ".example",
    ".internal",
    ".local",
    ".lan",
    ".home.arpa",
)


def check_base_url(url: str, allow_http: bool = False) -> str:
    """Reject upstream URLs the gateway must not call (REQ-SEC-03, ADR-033).

    http or https only, with a host and no credentials, query or fragment. Link-local,
    unspecified, multicast and cloud-metadata hosts are always refused. Plain http, which would
    send provider keys in clear, is allowed only to hosts that cannot be on the public internet
    (loopback or private addresses, single-label names such as compose services, reserved private
    suffixes) unless the upstream sets ``allow_http``. Names are not resolved, so a public name
    that resolves to a private address is the operator's choice.
    """
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("base_url must start with https:// (or http:// for a local host)")
    if parts.username is not None or parts.password is not None:
        raise ValueError("base_url must not contain credentials")
    if parts.query or parts.fragment:
        raise ValueError("base_url must not contain a query or fragment")
    parts.port  # noqa: B018 - raises ValueError for a malformed port
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise ValueError("base_url must name a host")
    try:
        address: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address is not None:
        if (
            address.is_link_local
            or address.is_unspecified
            or address.is_multicast
            or address in METADATA_ADDRESSES
        ):
            raise ValueError("base_url must not be a link-local, metadata or unspecified address")
        local = address.is_loopback or address.is_private
    else:
        if host in METADATA_HOSTS:
            raise ValueError("base_url must not be a cloud metadata host")
        local = host == "localhost" or "." not in host or host.endswith(PRIVATE_SUFFIXES)
    if scheme == "http" and not local and not allow_http:
        raise ValueError(
            "plain http is allowed only to local or private hosts; use https, or set "
            '"allow_http": true on this upstream'
        )
    return url


_API_PREFIX = re.compile(r"(?:/[A-Za-z0-9._~-]+)*")


def check_api_prefix(prefix: str) -> str:
    """A path of plain segments, "/a/b" or "": nothing that could leave the configured host."""
    prefix = prefix.rstrip("/")
    if not _API_PREFIX.fullmatch(prefix) or any(part in {".", ".."} for part in prefix.split("/")):
        raise ValueError('api_prefix must look like "/v1beta/openai" (plain path segments) or ""')
    return prefix


class UpstreamConfig(BaseModel):
    wire_format: WireFormat
    base_url: str = Field(min_length=1)
    auth_style: AuthStyle
    allow_http: bool = False  # plain http to a public host (ADR-033); keys travel in clear
    # Replaces the API version segment of the upstream path ("/v1", or "/v1beta" for Gemini),
    # for providers that serve a wire format under another prefix: Gemini's OpenAI-compatible
    # API is "/v1beta/openai" (ADR-041). "" drops the segment. None keeps the default.
    api_prefix: str | None = None

    @model_validator(mode="after")
    def validate_base_url(self) -> "UpstreamConfig":
        check_base_url(self.base_url, self.allow_http)
        if self.api_prefix is not None:
            self.api_prefix = check_api_prefix(self.api_prefix)
        return self


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PCG_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    upstreams: Annotated[dict[str, UpstreamConfig], NoDecode] = Field(default_factory=dict)
    default_upstream: str | None = None
    admin_token: SecretStr | None = None
    tenant_hash_salt: SecretStr | None = None
    db_url: str = "sqlite:///./pcg.db"
    vector_backend: Literal["qdrant", "pinecone", "upstash", "memory"] = "memory"
    vector_url: str | None = None
    vector_api_key: SecretStr | None = None
    embed_model: str = "BAAI/bge-small-en-v1.5"
    embed_cache_dir: str | None = None  # where the pinned model is downloaded (ADR-008)
    # Semantic cache (Phase 4). Off by default: when on, response bodies are stored (ADR-021).
    # Needs request records (PCG_TENANT_HASH_SALT) and is refused in log mode "off".
    semantic_cache: bool = False
    # Embedding plus vector search must finish within this, or the request goes upstream.
    semantic_timeout_s: float = Field(default=2.0, gt=0)
    # How often expired semantic entries are purged (M4.5, REQ-SC-05).
    semantic_cleanup_interval_s: int = Field(default=300, gt=0)
    sim_threshold: float = Field(default=0.93, ge=0, le=1)  # calibrated, ADR-020
    # Per-route overrides, by upstream name (REQ-SC-03): {"name": 0.9}
    sim_thresholds: Annotated[dict[str, float], NoDecode] = Field(default_factory=dict)
    # Requests above this temperature skip the semantic cache unless the client opts in
    # (REQ-SC-04). Unset temperature counts as the provider default, 1.0.
    semantic_max_temperature: float = Field(default=1.0, ge=0)
    cache_ttl_s: int = Field(default=3600, gt=0)
    provider_cache_ttl_s: int = Field(default=300, gt=0)
    autoprefix_cache_ttl_max_s: int = Field(default=86400, gt=0)
    log_mode: Literal["off", "hash", "full"] = "hash"
    body_retention_h: int = Field(default=24, gt=0)
    retention_interval_s: int = Field(default=300, gt=0)  # retention job period, ADR-033
    # Request records (requests, segments, bust events) older than this are deleted; 0 keeps
    # them forever (ADR-038).
    record_retention_d: int = Field(default=30, ge=0)
    lineage_window_requests: int = Field(default=50, gt=0)
    lineage_window_s: int = Field(default=3600, gt=0)

    @field_validator("upstreams", mode="before")
    @classmethod
    def parse_upstreams(cls, value: object) -> object:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError as error:
                raise ValueError("upstreams must be a valid JSON object") from error
        return value

    @field_validator("sim_thresholds", mode="before")
    @classmethod
    def parse_sim_thresholds(cls, value: object) -> object:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError as error:
                raise ValueError("sim_thresholds must be a valid JSON object") from error
        return value

    @field_validator("tenant_hash_salt")
    @classmethod
    def validate_tenant_hash_salt(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value()) < 32:
            raise ValueError("tenant_hash_salt must be at least 32 characters")
        return value

    @model_validator(mode="after")
    def require_vector_url(self) -> "Settings":
        if self.vector_backend != "memory" and not self.vector_url:
            raise ValueError(f"vector_url is required for {self.vector_backend} backend")
        return self

    @model_validator(mode="after")
    def records_outlive_lineage(self) -> "Settings":
        # Lineage and classification read records back this far; deleting sooner would turn
        # every request into a COLD_START.
        needed = max(self.lineage_window_s, self.autoprefix_cache_ttl_max_s)
        if self.record_retention_d and self.record_retention_d * 86400 < needed:
            raise ValueError(
                f"record_retention_d must cover lineage_window_s and autoprefix_cache_ttl_max_s"
                f" ({needed} s), or be 0 to keep records forever"
            )
        return self

    @model_validator(mode="after")
    def validate_sim_thresholds(self) -> "Settings":
        for name, threshold in self.sim_thresholds.items():
            if name not in self.upstreams:
                raise ValueError(f"sim_thresholds names unknown upstream {name!r}")
            if not 0 <= threshold <= 1:
                raise ValueError(f"sim_thresholds[{name!r}] must be between 0 and 1")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
