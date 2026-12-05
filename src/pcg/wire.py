"""Per-wire-format gateway support: adapter, upstream path, headers, stream parsing.

The gateway looks up everything wire-specific here so it never hard-codes one provider.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from pcg.adapters.anthropic import AnthropicAdapter
from pcg.adapters.base import ProviderAdapter
from pcg.adapters.gemini import GeminiAdapter
from pcg.adapters.openai_chat import OpenAIChatAdapter
from pcg.adapters.openai_responses import OpenAIResponsesAdapter
from pcg.config import WireFormat
from pcg.stream_tee import (
    StreamSummary,
    parse_anthropic_stream,
    parse_gemini_stream,
    parse_openai_chat_stream,
    parse_openai_responses_stream,
)


@dataclass(frozen=True)
class WireSupport:
    adapter: ProviderAdapter
    upstream_path: str
    # The leading API version segment of every upstream path for this format; an upstream's
    # api_prefix replaces it (ADR-041).
    version_prefix: str
    # Client headers forwarded upstream besides the adapter's auth headers.
    extra_headers: tuple[str, ...]
    client_key: Callable[[Mapping[str, str]], str]
    parse_stream: Callable[[bytes], StreamSummary]


# These indirections resolve the parser at call time, so tests can patch the parser module
# attribute and so a failing parser is caught by the gateway's guard at the call site.
def _parse_anthropic(data: bytes) -> StreamSummary:
    return parse_anthropic_stream(data)


def _parse_openai_chat(data: bytes) -> StreamSummary:
    return parse_openai_chat_stream(data)


def _parse_openai_responses(data: bytes) -> StreamSummary:
    return parse_openai_responses_stream(data)


def _parse_gemini(data: bytes) -> StreamSummary:
    return parse_gemini_stream(data)


def _anthropic_key(headers: Mapping[str, str]) -> str:
    return headers.get("x-api-key", "")


def _bearer_key(headers: Mapping[str, str]) -> str:
    value = headers.get("authorization", "")
    scheme, _, token = value.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token else value.strip()


def _goog_key(headers: Mapping[str, str]) -> str:
    return headers.get("x-goog-api-key", "")


_SUPPORT: dict[WireFormat, WireSupport] = {
    WireFormat.ANTHROPIC_MESSAGES: WireSupport(
        adapter=AnthropicAdapter(),
        upstream_path="/v1/messages",
        version_prefix="/v1",
        extra_headers=("content-type", "anthropic-version"),
        client_key=_anthropic_key,
        parse_stream=_parse_anthropic,
    ),
    WireFormat.OPENAI_CHAT: WireSupport(
        adapter=OpenAIChatAdapter(),
        upstream_path="/v1/chat/completions",
        version_prefix="/v1",
        extra_headers=("content-type", "openai-organization", "openai-project"),
        client_key=_bearer_key,
        parse_stream=_parse_openai_chat,
    ),
    WireFormat.OPENAI_RESPONSES: WireSupport(
        adapter=OpenAIResponsesAdapter(),
        upstream_path="/v1/responses",
        version_prefix="/v1",
        extra_headers=("content-type", "openai-organization", "openai-project"),
        client_key=_bearer_key,
        parse_stream=_parse_openai_responses,
    ),
    # The real path is per request (models/{model}:{method}); see gateway.gemini_route.
    WireFormat.GEMINI: WireSupport(
        adapter=GeminiAdapter(),
        upstream_path="/v1beta/models",
        version_prefix="/v1beta",
        extra_headers=("content-type",),
        client_key=_goog_key,
        parse_stream=_parse_gemini,
    ),
}


def wire_support(wire_format: WireFormat) -> WireSupport | None:
    return _SUPPORT.get(wire_format)


def upstream_url(base_url: str, path: str, version_prefix: str, api_prefix: str | None) -> str:
    """base_url + path, with path's version segment swapped for api_prefix when one is set."""
    if api_prefix is not None and path.startswith(version_prefix):
        path = api_prefix + path[len(version_prefix) :]
    return f"{base_url.rstrip('/')}{path}"


__all__ = ["WireSupport", "wire_support"]
