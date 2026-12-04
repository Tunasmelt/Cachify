"""Semantic cache eligibility and thresholds (M4.3, REQ-SC-03, REQ-SC-04, REQ-GW-05, G-4).

Two checks, each returning ``None`` when eligible or a short reason when not:
- ``request_ineligible`` runs before lookup and before write: client opt-out, temperature above
  the configured maximum (unless the client opted in), several choices requested.
- ``response_ineligible`` runs before write: only a successful, complete, text-only answer is
  cached. Anything with a tool call, an error, a refusal or a stop other than a natural end is
  never stored (guardrail G-4).

The client controls this per request with ``x-pcg-semantic``: ``bypass`` skips lookup and write,
``allow-high-temperature`` opts in above the maximum. Unknown values are ignored.
``x-pcg-cache: bypass`` (the API.md spelling) is accepted as a bypass too.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from pcg.adapters.gemini import answer_problem as _gemini_ineligible
from pcg.adapters.openai_responses import answer_problem as _openai_responses_ineligible
from pcg.adapters.types import CanonicalRequest

SEMANTIC_HEADER = "x-pcg-semantic"
# Temperature the providers use when the request sets none (Anthropic and OpenAI both 1.0).
PROVIDER_DEFAULT_TEMPERATURE = 1.0


# Earlier turns (previous_response_id, conversation), a stored prompt template (prompt) or a
# background run (Responses), or an explicit context cache (Gemini ``cachedContent``):
# the answer depends on something outside the request body.
_SERVER_STATE_PARAMS = (
    "previous_response_id",
    "conversation",
    "prompt",
    "background",
    "cachedContent",
    "cached_content",
)


@dataclass(frozen=True)
class ClientFlags:
    bypass: bool = False
    allow_high_temperature: bool = False


def client_flags(headers: Mapping[str, str]) -> ClientFlags:
    raw = headers.get(SEMANTIC_HEADER, "")
    values = {part.strip().lower() for part in raw.split(",") if part.strip()}
    # API.md also documents ``x-pcg-cache: bypass``; both spellings opt out.
    cache = headers.get("x-pcg-cache", "").strip().lower()
    return ClientFlags(
        bypass="bypass" in values or cache == "bypass",
        allow_high_temperature="allow-high-temperature" in values,
    )


def request_ineligible(
    request: CanonicalRequest, flags: ClientFlags, *, max_temperature: float
) -> str | None:
    if flags.bypass:
        return "bypassed by the client"
    # Gemini nests generation parameters in generationConfig.
    config = request.params.get("generationConfig", request.params.get("generation_config"))
    knobs = config if isinstance(config, dict) else request.params
    temperature = knobs.get("temperature", PROVIDER_DEFAULT_TEMPERATURE)
    if isinstance(temperature, bool) or not isinstance(temperature, int | float):
        return "temperature is not a number"
    if temperature > max_temperature and not flags.allow_high_temperature:
        return "temperature above the configured maximum"
    choices = request.params.get("n", knobs.get("candidateCount", 1))
    if choices != 1:
        return "more than one choice requested"
    # Responses API: context the gateway cannot see makes the request text an incomplete key.
    for name in _SERVER_STATE_PARAMS:
        if request.params.get(name) not in (None, False):
            return f"{name} refers to state held by the provider"
    # A Gemini stream without alt=sse is a JSON array; replay speaks SSE only.
    if request.stream and "alt" in request.params and request.params["alt"] != "sse":
        return "stream is not server-sent events"
    return None


def _anthropic_ineligible(body: Mapping[str, object]) -> str | None:
    if body.get("type") != "message":
        return "not a message"
    if body.get("stop_reason") != "end_turn":
        return "stop_reason is not end_turn"
    content = body.get("content")
    if not isinstance(content, list) or not content:
        return "no content"
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            return "content other than text (tool use, thinking, server tools)"
    return None


def _openai_chat_ineligible(body: Mapping[str, object]) -> str | None:
    if body.get("object") != "chat.completion":
        return "not a chat completion"
    choices = body.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return "not exactly one choice"
    choice = choices[0]
    if choice.get("finish_reason") != "stop":
        return "finish_reason is not stop"
    message = choice.get("message")
    if not isinstance(message, dict):
        return "no message"
    if message.get("tool_calls") or message.get("function_call"):
        return "tool call"
    if message.get("refusal"):
        return "refusal"
    content = message.get("content")
    if not isinstance(content, str) or not content:
        return "no text content"
    return None


def response_ineligible(wire_format: str, status: int | None, body: object) -> str | None:
    if status is None or not 200 <= status < 300:
        return "upstream error"
    if not isinstance(body, dict):
        return "response is not a JSON object"
    if wire_format == "anthropic-messages":
        return _anthropic_ineligible(body)
    if wire_format == "openai-chat":
        return _openai_chat_ineligible(body)
    if wire_format == "openai-responses":
        return _openai_responses_ineligible(body)
    if wire_format == "gemini":
        return _gemini_ineligible(body)
    return "wire format not supported by the semantic cache"


def threshold_for(upstream: str, default: float, overrides: Mapping[str, float]) -> float:
    """Per-route threshold (REQ-SC-03): a route is an upstream (``/u/{name}/...``)."""
    return overrides.get(upstream, default)


__all__ = [
    "PROVIDER_DEFAULT_TEMPERATURE",
    "SEMANTIC_HEADER",
    "ClientFlags",
    "client_flags",
    "request_ineligible",
    "response_ineligible",
    "threshold_for",
]
