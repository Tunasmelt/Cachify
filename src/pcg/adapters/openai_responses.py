"""OpenAI Responses wire format (``POST /v1/responses``, ADR-026).

The request carries ``tools``, ``instructions`` and ``input``: a string (one user turn) or a
list of items (messages with a role, plus typed items such as ``function_call_output``). The
provider cache is automatic and prefix-based, as for Chat Completions.

Usage (verified 2026-12-04, docs/API.md): ``input_tokens`` includes both
``input_tokens_details.cached_tokens`` (reads) and, for models with ``prompt_cache_options``
(GPT-5.6 and later), ``input_tokens_details.cache_write_tokens``. Canonical
``Usage.input_tokens`` is uncached input (ADR-016), so both are subtracted. Earlier models
report reads only; writes are then unknown (None), not zero.
"""

from collections.abc import Mapping

from pcg.adapters import types as t
from pcg.adapters.base import ProviderAdapter
from pcg.config import WireFormat
from pcg.segmenter import array_element_spans, load_object, slice_bytes

_MIN_CACHEABLE_TOKENS = 1024
# Same lower bound as Chat Completions (ADR-017): no single provider TTL exists.
_DEFAULT_TTL_S = 300
_SYSTEM_ROLES = frozenset({"system", "developer"})
# Explicit cache breakpoints (GPT-5.6+, ``prompt_cache_options.mode: "explicit"``).
BREAKPOINT_KEY = "prompt_cache_breakpoint"
# Output items that may sit beside the answer in a cacheable response: hidden reasoning.
_PASSIVE_ITEMS = frozenset({"reasoning"})


def min_cacheable_tokens(model: str) -> int:
    del model
    return _MIN_CACHEABLE_TOKENS


def _required_int(value: object, field: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"usage.{field} must be a non-negative integer")
    return value


def _has_breakpoint(value: object) -> bool:
    if isinstance(value, dict):
        return BREAKPOINT_KEY in value or any(_has_breakpoint(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_breakpoint(item) for item in value)
    return False


def answer_problem(body: Mapping[str, object]) -> str | None:
    """Why ``body`` is not a complete, text-only answer, or None when it is (REQ-SC-04)."""
    if body.get("object") != "response":
        return "not a response"
    if body.get("status") != "completed":
        return "status is not completed"
    if body.get("error") or body.get("incomplete_details"):
        return "error or incomplete details"
    output = body.get("output")
    if not isinstance(output, list) or not output:
        return "no output"
    texts = 0
    for item in output:
        if not isinstance(item, dict):
            return "output item is not an object"
        kind = item.get("type")
        if kind in _PASSIVE_ITEMS:
            continue
        if kind != "message":
            return "output other than a message (tool call, hosted tool)"
        content = item.get("content")
        if not isinstance(content, list) or not content:
            return "message without content"
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "output_text":
                return "content other than text (refusal)"
            text = part.get("text")
            if not isinstance(text, str):
                return "text part without text"
            texts += len(text)
    if texts == 0:
        return "no text content"
    return None


class OpenAIResponsesAdapter(ProviderAdapter):
    wire_format = WireFormat.OPENAI_RESPONSES

    def ingress_routes(self) -> list[str]:
        return ["/v1/responses"]

    def auth_header_names(self) -> list[str]:
        return ["authorization"]

    def parse_request(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
    ) -> t.CanonicalRequest:
        del headers
        data, text, spans = load_object(raw_body)

        model = data.get("model")
        if not isinstance(model, str) or not model:
            raise ValueError("model must be a non-empty string")
        stream = data.get("stream", False)
        if not isinstance(stream, bool):
            raise ValueError("stream must be a boolean")

        # Wire prefix order: tools, instructions, then input items as sent.
        parts: list[tuple[t.SegmentKind, str | None, bytes, bool]] = []
        tools = data.get("tools", [])
        if not isinstance(tools, list):
            raise ValueError("tools must be a list")
        if tools:
            for span in array_element_spans(text, spans["tools"]):
                parts.append((t.SegmentKind.TOOL, None, slice_bytes(text, span), False))

        instructions = data.get("instructions")
        if isinstance(instructions, str):
            if instructions:
                raw = slice_bytes(text, spans["instructions"])
                parts.append((t.SegmentKind.SYSTEM, "instructions", raw, False))
        elif isinstance(instructions, list):
            item_spans = array_element_spans(text, spans["instructions"])
            for item, span in zip(instructions, item_spans, strict=True):
                parts.append(self._item_part(item, slice_bytes(text, span)))
        elif instructions is not None:
            raise ValueError("instructions must be a string or a list")

        items = data.get("input")
        if isinstance(items, str):
            parts.append((t.SegmentKind.MESSAGE, "user", slice_bytes(text, spans["input"]), False))
        elif isinstance(items, list):
            item_spans = array_element_spans(text, spans["input"]) if items else []
            for item, span in zip(items, item_spans, strict=True):
                parts.append(self._item_part(item, slice_bytes(text, span)))
        elif items is not None:
            raise ValueError("input must be a string or a list")

        segments = tuple(
            t.Segment(kind, index, role, raw, breakpoint)
            for index, (kind, role, raw, breakpoint) in enumerate(parts)
        )
        excluded = {"model", "stream", "tools", "instructions", "input"}
        params = {key: value for key, value in data.items() if key not in excluded}
        return t.CanonicalRequest(model, stream, segments, params)

    @staticmethod
    def _item_part(item: object, raw: bytes) -> tuple[t.SegmentKind, str | None, bytes, bool]:
        if not isinstance(item, dict):
            raise ValueError("each input item must be an object")
        role = item.get("role")
        if role is not None and not isinstance(role, str):
            raise ValueError("item role must be a string")
        if role is None:
            # Typed items (function_call, function_call_output, reasoning, item_reference, ...)
            # are conversation turns; their type stands in for the role.
            kind_name = item.get("type")
            if not isinstance(kind_name, str):
                raise ValueError("an input item needs a role or a type")
            return (t.SegmentKind.MESSAGE, kind_name, raw, _has_breakpoint(item))
        kind = t.SegmentKind.SYSTEM if role in _SYSTEM_ROLES else t.SegmentKind.MESSAGE
        return (kind, role, raw, _has_breakpoint(item))

    def cache_profile(self) -> t.CacheProfile:
        return t.CacheProfile(
            cache_mode=t.CacheMode.AUTO_PREFIX,
            min_cacheable_tokens=min_cacheable_tokens,
            default_ttl_s=_DEFAULT_TTL_S,
            # Reads are always reported; writes only by models with prompt_cache_options.
            usage_reporting=t.UsageReporting.READ_ONLY,
            segment_order=(
                t.SegmentKind.TOOL,
                t.SegmentKind.SYSTEM,
                t.SegmentKind.MESSAGE,
            ),
        )

    def is_cacheable_response(self, response: object) -> bool:
        return isinstance(response, dict) and answer_problem(response) is None

    def extract_usage(self, response: object) -> t.Usage:
        usage = response.get("usage") if isinstance(response, dict) else None
        if not isinstance(usage, dict):
            raise ValueError("response is missing usage")
        try:
            input_tokens = _required_int(usage["input_tokens"], "input_tokens")
            output_tokens = _required_int(usage["output_tokens"], "output_tokens")
        except KeyError as error:
            raise ValueError("response usage is missing required counts") from error

        cached: int | None = None
        written: int | None = None
        details = usage.get("input_tokens_details")
        if isinstance(details, dict):
            if "cached_tokens" in details:
                cached = _required_int(details["cached_tokens"], "cached_tokens")
            if "cache_write_tokens" in details:
                written = _required_int(details["cache_write_tokens"], "cache_write_tokens")
        if (cached or 0) + (written or 0) > input_tokens:
            raise ValueError("usage cache counts exceed input_tokens")
        return t.Usage(
            input_tokens - (cached or 0) - (written or 0), output_tokens, written, cached
        )

    def render_response(self, entry: object) -> object:
        del entry
        raise NotImplementedError("the gateway replays stored bodies itself (pcg.sse_replay)")

    def synthesize_sse(self, entry: object) -> object:
        del entry
        raise NotImplementedError("the gateway replays stored bodies itself (pcg.sse_replay)")
