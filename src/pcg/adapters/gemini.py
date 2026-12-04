"""Google Gemini native wire format (``models/{model}:generateContent``, ADR-027).

The model and the streaming choice live in the URL, not the body: the gateway passes them to
``parse_request`` as the pseudo-headers ``:model``, ``:stream`` and ``:alt``. Clients cannot
send header names that start with a colon, so these values only ever come from the route.

The body carries ``tools``, ``systemInstruction`` and ``contents`` (roles ``user`` and
``model``, each with ``parts``). Caching is implicit and prefix-based on Gemini 2.5 and later.

Tool segments (ADR-035, amending ADR-027): a ``tools`` entry that holds only function
declarations gets one segment per declaration, so reordering declarations inside one entry is a
``TOOL_REORDER``. Any other entry (``googleSearch``, ``codeExecution``, or declarations mixed
with other keys) stays one segment. Every segment is still a byte-exact slice of the body.

Usage (verified 2026-12-04, docs/API.md): ``promptTokenCount`` is the whole prompt including
``cachedContentTokenCount``. Protobuf JSON omits zero counts, so a missing cached count means
no cache read, not an unknown one. Canonical ``input_tokens`` (ADR-016) is uncached input:
``promptTokenCount + toolUsePromptTokenCount - cachedContentTokenCount``. Output counts the
answer and the thinking tokens, which are billed as output. Gemini reports no cache writes.
"""

from collections.abc import Mapping

from pcg.adapters import types as t
from pcg.adapters.base import ProviderAdapter
from pcg.config import WireFormat
from pcg.segmenter import Span, array_element_spans, load_object, slice_bytes, top_level_spans

MODEL_HEADER = ":model"
STREAM_HEADER = ":stream"
ALT_HEADER = ":alt"
# Implicit caching minimums (verified 2026-12-04): 2,048 tokens on Gemini 2.5, 4,096 on
# Gemini 3 and 4. Unknown models get the larger value.
_MIN_TOKENS_25 = 2048
_MIN_TOKENS = 4096
# Implicit entries are best effort for "up to 24 hours" with no guaranteed window, so only
# the same short lower bound as the OpenAI formats is safe (ADR-017).
_DEFAULT_TTL_S = 300
_ROLES = frozenset({"user", "model"})
# Keys a text part may carry besides its text.
_TEXT_PART_EXTRAS = frozenset({"thoughtSignature", "thought_signature"})
_DECLARATION_KEYS = ("functionDeclarations", "function_declarations")


def min_cacheable_tokens(model: str) -> int:
    name = model.removeprefix("models/")
    return _MIN_TOKENS_25 if name.startswith("gemini-2.5") else _MIN_TOKENS


def _count(usage: Mapping[str, object], field: str, *, required: bool = False) -> int:
    value = usage.get(field)
    if value is None and not required:
        return 0
    if type(value) is not int or value < 0:
        raise ValueError(f"usageMetadata.{field} must be a non-negative integer")
    return value


def tool_spans(text: str, tool: object, span: Span) -> list[Span]:
    """Spans of the segments one ``tools`` entry becomes (ADR-035).

    An entry whose only key is a non-empty ``functionDeclarations`` (or snake_case) list yields
    one span per declaration; any other entry yields its own span.
    """
    if not isinstance(tool, dict) or len(tool) != 1:
        return [span]
    key = next(iter(tool))
    declarations = tool[key]
    if key not in _DECLARATION_KEYS or not isinstance(declarations, list) or not declarations:
        return [span]
    start = span[0]
    inner = top_level_spans(text[start : span[1]])[key]
    elements = array_element_spans(text, (start + inner[0], start + inner[1]))
    if len(elements) != len(declarations):
        raise ValueError("tools entry spans do not match its declarations")
    return elements


def answer_problem(body: Mapping[str, object]) -> str | None:
    """Why ``body`` is not a complete, text-only answer, or None when it is (REQ-SC-04)."""
    feedback = body.get("promptFeedback")
    if isinstance(feedback, dict) and feedback.get("blockReason"):
        return "prompt blocked"
    candidates = body.get("candidates")
    if not isinstance(candidates, list) or len(candidates) != 1:
        return "not exactly one candidate"
    candidate = candidates[0]
    if not isinstance(candidate, dict):
        return "candidate is not an object"
    if candidate.get("finishReason") != "STOP":
        return "finishReason is not STOP"
    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list) or not parts:
        return "no content parts"
    texts = 0
    for part in parts:
        if not isinstance(part, dict) or not isinstance(part.get("text"), str):
            return "part other than text (function call, code, media)"
        if part.get("thought") is True:
            return "thought summary"
        if set(part) - {"text", "thought"} - _TEXT_PART_EXTRAS:
            return "text part with extra fields"
        texts += len(part["text"])
    if texts == 0:
        return "no text content"
    return None


class GeminiAdapter(ProviderAdapter):
    wire_format = WireFormat.GEMINI

    def ingress_routes(self) -> list[str]:
        return [
            "/v1beta/models/{model}:generateContent",
            "/v1beta/models/{model}:streamGenerateContent",
        ]

    def auth_header_names(self) -> list[str]:
        return ["x-goog-api-key"]

    def parse_request(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
    ) -> t.CanonicalRequest:
        model = headers.get(MODEL_HEADER, "")
        if not model:
            raise ValueError("the model comes from the route and must be non-empty")
        stream = headers.get(STREAM_HEADER, "false") == "true"
        data, text, spans = load_object(raw_body)

        # Wire prefix order: tools, the system instruction, then contents.
        parts: list[tuple[t.SegmentKind, str | None, bytes]] = []
        tools = data.get("tools", [])
        if not isinstance(tools, list):
            raise ValueError("tools must be a list")
        entry_spans = array_element_spans(text, spans["tools"]) if tools else []
        for tool, entry_span in zip(tools, entry_spans, strict=True):
            parts.extend(
                (t.SegmentKind.TOOL, None, slice_bytes(text, span))
                for span in tool_spans(text, tool, entry_span)
            )
        for key in ("systemInstruction", "system_instruction"):
            system = data.get(key)
            if system is None:
                continue
            if not isinstance(system, dict):
                raise ValueError(f"{key} must be an object")
            parts.append((t.SegmentKind.SYSTEM, "system", slice_bytes(text, spans[key])))

        contents = data.get("contents", [])
        if not isinstance(contents, list):
            raise ValueError("contents must be a list")
        content_spans = array_element_spans(text, spans["contents"]) if contents else []
        for content, span in zip(contents, content_spans, strict=True):
            if not isinstance(content, dict):
                raise ValueError("each content must be an object")
            # The role may be omitted on a single-turn request; it then means the user.
            role = content.get("role", "user")
            if role not in _ROLES:
                raise ValueError("content role must be 'user' or 'model'")
            parts.append((t.SegmentKind.MESSAGE, role, slice_bytes(text, span)))

        segments = tuple(
            t.Segment(kind, index, role, raw, False)
            for index, (kind, role, raw) in enumerate(parts)
        )
        excluded = {"tools", "systemInstruction", "system_instruction", "contents"}
        params = {key: value for key, value in data.items() if key not in excluded}
        if stream:
            # How the stream is framed (``alt=sse`` or a JSON array); see eligibility.
            params["alt"] = headers.get(ALT_HEADER, "")
        return t.CanonicalRequest(model, stream, segments, params)

    def cache_profile(self) -> t.CacheProfile:
        return t.CacheProfile(
            cache_mode=t.CacheMode.AUTO_PREFIX,
            min_cacheable_tokens=min_cacheable_tokens,
            default_ttl_s=_DEFAULT_TTL_S,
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
        usage = response.get("usageMetadata") if isinstance(response, dict) else None
        if not isinstance(usage, dict):
            raise ValueError("response is missing usageMetadata")
        prompt = _count(usage, "promptTokenCount", required=True)
        tool_prompt = _count(usage, "toolUsePromptTokenCount")
        cached = _count(usage, "cachedContentTokenCount")
        if cached > prompt:
            raise ValueError("cachedContentTokenCount exceeds promptTokenCount")
        output = _count(usage, "candidatesTokenCount") + _count(usage, "thoughtsTokenCount")
        return t.Usage(prompt + tool_prompt - cached, output, None, cached)

    def render_response(self, entry: object) -> object:
        del entry
        raise NotImplementedError("the gateway replays stored bodies itself (pcg.sse_replay)")

    def synthesize_sse(self, entry: object) -> object:
        del entry
        raise NotImplementedError("the gateway replays stored bodies itself (pcg.sse_replay)")
