"""Semantic cache keys (M4.3, REQ-SC-01, REQ-SC-02, REQ-SEC-04, ADR-005, ADR-012, ADR-019).

A request maps to three hashes and one text:
- ``fingerprint``: everything that shapes the answer besides the conversation: policy version,
  wire format, upstream, model, system segments, tool segments and generation parameters.
  Invalidation by fingerprint (REQ-SC-06) uses it.
- ``history_hash``: every message before the final user turn, in order (ADR-019).
- ``scope``: ``sha256(tenant_hash, fingerprint, history_hash)``, the exact-match key the vector
  store searches within. A hit therefore needs the same tenant, context and history.
- ``query_text``: the final user turn's text, the only part that is embedded.

``cache_control`` markers are removed before hashing: they steer the provider's prompt cache,
not the answer, so moving a breakpoint must not split the semantic cache.

A request with no usable final user turn (the last message is not from the user, or it holds
images, documents or tool results) gets no key: it is ineligible for the semantic cache.
"""

import hashlib
import json
from dataclasses import dataclass

from pcg.adapters.types import CanonicalRequest, Segment, SegmentKind

# Bump when anything that decides what a cached answer is valid for changes (fingerprint
# inputs, eligibility rules). Old entries then become unreachable instead of wrong.
POLICY_VERSION = "1"

# Request parameters that do not change the answer, so they stay out of the fingerprint.
NEUTRAL_PARAMS = frozenset(
    {
        "cache_control",
        "metadata",
        "user",
        "stream_options",
        "prompt_cache_key",
        "prompt_cache_retention",
        "prompt_cache_options",
        "safety_identifier",
        "labels",
        "serviceTier",
        "alt",
        "service_tier",
        "store",
    }
)


@dataclass(frozen=True)
class SemanticKey:
    scope: str
    fingerprint: str
    history_hash: str
    query_text: str


@dataclass(frozen=True)
class NoKey:
    reason: str


# Provider cache markers: Anthropic ``cache_control``, OpenAI Responses ``prompt_cache_breakpoint``.
_CACHE_MARKERS = frozenset({"cache_control", "prompt_cache_breakpoint"})


def _strip_cache_control(value: object) -> object:
    if isinstance(value, dict):
        return {k: _strip_cache_control(v) for k, v in value.items() if k not in _CACHE_MARKERS}
    if isinstance(value, list):
        return [_strip_cache_control(item) for item in value]
    return value


def _canonical(value: object) -> str:
    return json.dumps(
        _strip_cache_control(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def _digest(*parts: object) -> str:
    return hashlib.sha256(_canonical(list(parts)).encode("utf-8")).hexdigest()


def _segment_value(segment: Segment) -> object:
    return json.loads(segment.raw)


_TEXT_TYPES = frozenset({"text", "input_text"})


def _text_of(content: object) -> str | None:
    """Plain text of a user message's content, or None if it holds anything but text."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not content:
        return None
    texts: list[str] = []
    for block in content:
        # ``text`` (Anthropic, Chat Completions) or ``input_text`` (Responses).
        if not isinstance(block, dict) or block.get("type") not in _TEXT_TYPES:
            return None  # image, document, tool_result, input_audio, ...
        text = block.get("text")
        if not isinstance(text, str):
            return None
        texts.append(text)
    return "\n".join(texts)


def _gemini_text_parts(parts: object) -> object:
    """Gemini ``parts`` as text blocks, or None if any part holds more than text."""
    if not isinstance(parts, list):
        return None
    if not all(isinstance(part, dict) and set(part) == {"text"} for part in parts):
        return None
    return [{"type": "text", "text": part["text"]} for part in parts]


def semantic_key(
    request: CanonicalRequest, *, tenant_hash: str, wire_format: str, upstream: str
) -> SemanticKey | NoKey:
    segments = sorted(request.segments, key=lambda segment: segment.idx)
    if not segments or segments[-1].kind is not SegmentKind.MESSAGE:
        return NoKey("no final message")
    final = segments[-1]
    if final.role != "user":
        return NoKey("final message is not from the user")
    message = _segment_value(final)
    # A Responses ``input`` string is the user turn itself.
    content = message if isinstance(message, str) else None
    if isinstance(message, dict):
        content = message.get("content", _gemini_text_parts(message.get("parts")))
    query_text = _text_of(content)
    if query_text is None:
        return NoKey("final user turn is not plain text")
    if not query_text.strip():
        return NoKey("final user turn is empty")

    context = [s for s in segments[:-1] if s.kind is not SegmentKind.MESSAGE]
    history = [s for s in segments[:-1] if s.kind is SegmentKind.MESSAGE]
    params = {k: v for k, v in request.params.items() if k not in NEUTRAL_PARAMS}
    fingerprint = _digest(
        "fingerprint",
        POLICY_VERSION,
        wire_format,
        upstream,
        request.model,
        [[s.kind.value, s.role, _segment_value(s)] for s in context],
        params,
    )
    history_hash = _digest("history", [[s.role, _segment_value(s)] for s in history])
    scope = _digest("scope", tenant_hash, fingerprint, history_hash)
    return SemanticKey(scope, fingerprint, history_hash, query_text)


__all__ = ["NEUTRAL_PARAMS", "POLICY_VERSION", "NoKey", "SemanticKey", "semantic_key"]
