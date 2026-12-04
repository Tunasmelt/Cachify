import json
from pathlib import Path

import pytest

from pcg.adapters.gemini import GeminiAdapter, min_cacheable_tokens
from pcg.adapters.types import CacheMode, SegmentKind, Usage, UsageReporting
from pcg.config import WireFormat
from pcg.eligibility import ClientFlags, request_ineligible, response_ineligible
from pcg.fingerprint import NoKey, SemanticKey, semantic_key
from pcg.gateway import RoutedCall, gemini_route
from pcg.sse_replay import replay_stream
from pcg.stream_tee import parse_gemini_stream
from pcg.wire import wire_support
from tests.adapters.conformance import assert_adapter_conforms

pytestmark = pytest.mark.proxy
FIXTURES = Path(__file__).parent / "fixtures" / "gemini"
WIRE = "gemini"
ROUTE = {":model": "gemini-test", ":stream": "false"}
STREAM_ROUTE = {":model": "gemini-test", ":stream": "true", ":alt": "sse"}


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def fixture_json(name: str) -> dict[str, object]:
    value = json.loads(fixture_bytes(name))
    assert isinstance(value, dict)
    return value


def parse(body: bytes | dict[str, object], route: dict[str, str] = ROUTE):  # type: ignore[no-untyped-def]
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return GeminiAdapter().parse_request(raw, route)


# --- contract ---------------------------------------------------------------------------------


def test_gemini_adapter_conforms() -> None:
    assert_adapter_conforms(
        GeminiAdapter(),
        sample_raw_request=fixture_bytes("request_plain.json"),
        sample_headers={"x-goog-api-key": "test-client-key", **ROUTE},
        plain_response=fixture_json("response_plain.json"),
        tool_call_response=fixture_json("response_function_call.json"),
    )


def test_identity_cache_profile_and_wire_registry() -> None:
    adapter = GeminiAdapter()
    profile = adapter.cache_profile()
    assert adapter.wire_format is WireFormat.GEMINI
    assert adapter.auth_header_names() == ["x-goog-api-key"]
    assert profile.cache_mode is CacheMode.AUTO_PREFIX
    assert profile.usage_reporting is UsageReporting.READ_ONLY
    support = wire_support(WireFormat.GEMINI)
    assert support is not None
    assert support.client_key({"x-goog-api-key": "g-1"}) == "g-1"


@pytest.mark.parametrize(
    ("model", "minimum"),
    [
        ("gemini-2.5-flash", 2048),
        ("models/gemini-2.5-pro", 2048),
        ("gemini-3.6-flash", 4096),
        ("gemini-4-neon", 4096),
        ("something-else", 4096),
    ],
)
def test_minimum_cacheable_tokens_by_model(model: str, minimum: int) -> None:
    assert min_cacheable_tokens(model) == minimum


# --- routes -----------------------------------------------------------------------------------


def test_route_takes_model_and_stream_from_the_url() -> None:
    plain = gemini_route("gemini-2.5-flash:generateContent", {})
    stream = gemini_route("gemini-2.5-flash:streamGenerateContent", {"alt": "sse", "x": "1"})
    assert plain == RoutedCall(
        "gemini-2.5-flash", False, "/v1beta/models/gemini-2.5-flash:generateContent", {}
    )
    assert isinstance(stream, RoutedCall)
    assert stream.stream is True and stream.query == {"alt": "sse"}
    assert stream.pseudo_headers() == {
        ":model": "gemini-2.5-flash",
        ":stream": "true",
        ":alt": "sse",
    }


@pytest.mark.parametrize(
    ("target", "query", "reason"),
    [
        ("gemini-2.5-flash:countTokens", {}, "unsupported Gemini method"),
        ("gemini-2.5-flash", {}, "unsupported Gemini method"),
        (":generateContent", {}, "invalid model id"),
        ("..%2Fx:generateContent", {}, "invalid model id"),
        ("a b:generateContent", {}, "invalid model id"),
        ("gemini-2.5-flash:generateContent", {"key": "secret"}, "send the API key"),
    ],
)
def test_route_refusals(target: str, query: dict[str, str], reason: str) -> None:
    refused = gemini_route(target, query)
    assert isinstance(refused, str) and refused.startswith(reason)


# --- requests ---------------------------------------------------------------------------------


def test_tools_system_then_contents_in_wire_order() -> None:
    request = parse(fixture_bytes("request_with_tools.json"))
    assert [(s.kind, s.role) for s in request.segments] == [
        (SegmentKind.TOOL, None),
        (SegmentKind.TOOL, None),
        (SegmentKind.SYSTEM, "system"),
        (SegmentKind.MESSAGE, "user"),
        (SegmentKind.MESSAGE, "model"),
        (SegmentKind.MESSAGE, "user"),
        (SegmentKind.MESSAGE, "user"),
    ]
    assert [s.idx for s in request.segments] == list(range(7))
    assert request.model == "gemini-test" and request.stream is False


def test_segments_are_wire_bytes_and_params_keep_generation_config() -> None:
    raw = fixture_bytes("request_plain.json")
    request = parse(raw)
    assert all(segment.raw in raw for segment in request.segments)
    assert request.params == {"generationConfig": {"temperature": 0.2, "maxOutputTokens": 256}}


def test_stream_route_records_the_framing() -> None:
    body = {"contents": [{"parts": [{"text": "Hi"}]}]}
    sse = parse(body, STREAM_ROUTE)
    array = parse(body, {":model": "m", ":stream": "true"})
    assert sse.stream is True and sse.params == {"alt": "sse"}
    assert array.params == {"alt": ""}
    assert sse.segments[0].role == "user"  # an omitted role means the user


def test_snake_case_system_instruction() -> None:
    request = parse({"system_instruction": {"parts": [{"text": "S"}]}, "contents": []})
    assert [(s.kind, s.role) for s in request.segments] == [(SegmentKind.SYSTEM, "system")]


# --- tool segments (ADR-034) -------------------------------------------------------------------

DECLARATIONS_BODY = (
    b'{"tools": [ {"functionDeclarations" : [\n'
    b'  {"name": "read_file", "parameters": {"type": "object"}},\n'
    b'  {"name":"search",  "description":"Grep \\u00e9"},\n'
    b'  {"name": "list_dir"}\n'
    b"] } ],\n"
    b' "contents": [{"role": "user", "parts": [{"text": "Hi"}]}]}'
)


def tool_raws(body: bytes | dict[str, object]) -> list[bytes]:
    return [s.raw for s in parse(body).segments if s.kind is SegmentKind.TOOL]


def test_each_function_declaration_is_a_byte_exact_segment() -> None:
    request = parse(DECLARATIONS_BODY)
    assert [(s.kind, s.idx) for s in request.segments] == [
        (SegmentKind.TOOL, 0),
        (SegmentKind.TOOL, 1),
        (SegmentKind.TOOL, 2),
        (SegmentKind.MESSAGE, 3),
    ]
    assert tool_raws(DECLARATIONS_BODY) == [
        b'{"name": "read_file", "parameters": {"type": "object"}}',
        b'{"name":"search",  "description":"Grep \\u00e9"}',
        b'{"name": "list_dir"}',
    ]


def test_non_ascii_declarations_keep_their_utf8_bytes() -> None:
    raw = '{"tools":[{"function_declarations":[{"name":"a","description":"café"},{"name":"b"}]}]}'
    first = '{"name":"a","description":"café"}'.encode()
    assert tool_raws(raw.encode()) == [first, b'{"name":"b"}']


def test_several_entries_and_non_function_tools_keep_wire_order() -> None:
    raw = (
        b'{"tools":[{"functionDeclarations":[{"name":"a"},{"name":"b"}]},'
        b'{"googleSearch":{}},{"codeExecution":{}},'
        b'{"function_declarations":[{"name":"c"}]},{"urlContext":{}}],"contents":[]}'
    )
    assert tool_raws(raw) == [
        b'{"name":"a"}',
        b'{"name":"b"}',
        b'{"googleSearch":{}}',
        b'{"codeExecution":{}}',
        b'{"name":"c"}',
        b'{"urlContext":{}}',
    ]


@pytest.mark.parametrize(
    "tool",
    [
        {"functionDeclarations": []},
        {"functionDeclarations": [{"name": "a"}], "googleSearch": {}},
        {"functionDeclarations": {"name": "a"}},
        {},
        "googleSearch",
    ],
)
def test_other_tools_entries_stay_one_segment(tool: object) -> None:
    assert tool_raws({"tools": [tool], "contents": []}) == [json.dumps(tool).encode()]


def test_reordered_declarations_are_reordered_segments() -> None:
    def body(names: list[str]) -> dict[str, object]:
        declarations = [{"name": name} for name in names]
        return {"tools": [{"functionDeclarations": declarations}], "contents": []}

    before = tool_raws(body(["a", "b", "c"]))
    after = tool_raws(body(["c", "a", "b"]))
    assert after != before and sorted(after) == sorted(before)


def test_declaration_order_shapes_the_fingerprint_but_grouping_does_not() -> None:
    turn = [{"role": "user", "parts": [{"text": "Q"}]}]
    a, b = {"name": "a"}, {"name": "b"}
    one_entry = key({"tools": [{"functionDeclarations": [a, b]}], "contents": turn})
    two_entries = key(
        {"tools": [{"functionDeclarations": [a]}, {"functionDeclarations": [b]}], "contents": turn}
    )
    reordered = key({"tools": [{"functionDeclarations": [b, a]}], "contents": turn})
    assert isinstance(one_entry, SemanticKey) and isinstance(two_entries, SemanticKey)
    assert isinstance(reordered, SemanticKey)
    assert one_entry.scope == two_entries.scope
    assert one_entry.fingerprint != reordered.fingerprint


@pytest.mark.parametrize(
    ("body", "route"),
    [
        ({"contents": []}, {}),
        ({"contents": []}, {":model": ""}),
        ({"contents": {}}, ROUTE),
        ({"contents": ["x"]}, ROUTE),
        ({"contents": [{"role": "assistant", "parts": []}]}, ROUTE),
        ({"tools": {}}, ROUTE),
        ({"systemInstruction": "text"}, ROUTE),
    ],
)
def test_invalid_requests_are_rejected(body: dict[str, object], route: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        parse(body, route)


# --- usage ------------------------------------------------------------------------------------


def test_usage_is_uncached_prompt_and_answer_plus_thoughts() -> None:
    usage = GeminiAdapter().extract_usage(fixture_json("response_plain.json"))
    # 5000 prompt tokens, 4096 of them cached; 280 answer + 20 thinking tokens.
    assert usage == Usage(904, 300, None, 4096)


def test_missing_counts_are_zero_as_protobuf_json_omits_them() -> None:
    usage = GeminiAdapter().extract_usage(fixture_json("response_blocked.json"))
    assert usage == Usage(12, 0, None, 0)
    tool = {"usageMetadata": {"promptTokenCount": 10, "toolUsePromptTokenCount": 5}}
    assert GeminiAdapter().extract_usage(tool) == Usage(15, 0, None, 0)


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        {"promptTokenCount": "10"},
        {"promptTokenCount": -1},
        {"promptTokenCount": 10, "cachedContentTokenCount": 11},
        {"promptTokenCount": 10, "candidatesTokenCount": True},
    ],
)
def test_malformed_usage_is_rejected(usage: object) -> None:
    with pytest.raises(ValueError):
        GeminiAdapter().extract_usage({"usageMetadata": usage})


# --- eligibility ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("response_plain.json", None),
        ("response_function_call.json", "part other than text (function call, code, media)"),
        ("response_safety.json", "finishReason is not STOP"),
        ("response_blocked.json", "prompt blocked"),
        ("response_error.json", "not exactly one candidate"),
    ],
)
def test_only_complete_text_answers_are_cacheable(name: str, reason: str | None) -> None:
    body = fixture_json(name)
    assert response_ineligible(WIRE, 200, body) == reason
    assert GeminiAdapter().is_cacheable_response(body) is (reason is None)


def candidate_with(parts: object) -> dict[str, object]:
    return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}]}


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (candidate_with([]), "no content parts"),
        (candidate_with([{"text": ""}]), "no text content"),
        (candidate_with([{"text": "x", "thought": True}]), "thought summary"),
        (candidate_with([{"text": "x", "inlineData": {}}]), "text part with extra fields"),
        ({"candidates": ["x"]}, "candidate is not an object"),
        (
            {"candidates": [{"finishReason": "STOP"}, {"finishReason": "STOP"}]},
            "not exactly one candidate",
        ),
    ],
)
def test_response_edge_cases(body: dict[str, object], reason: str) -> None:
    assert response_ineligible(WIRE, 200, body) == reason


def test_thought_signatures_on_text_parts_are_allowed() -> None:
    body = candidate_with([{"text": "Hi", "thoughtSignature": "c2ln"}])
    assert response_ineligible(WIRE, 200, body) is None


def flags() -> ClientFlags:
    return ClientFlags()


@pytest.mark.parametrize(
    ("body", "route", "eligible"),
    [
        ({"contents": [], "generationConfig": {"temperature": 0.5}}, ROUTE, True),
        ({"contents": [], "generationConfig": {"temperature": 1.5}}, ROUTE, False),
        ({"contents": [], "generation_config": {"temperature": 1.5}}, ROUTE, False),
        ({"contents": [], "generationConfig": {"candidateCount": 2}}, ROUTE, False),
        ({"contents": [], "cachedContent": "cachedContents/abc"}, ROUTE, False),
        ({"contents": []}, STREAM_ROUTE, True),
        ({"contents": []}, {":model": "m", ":stream": "true"}, False),
    ],
)
def test_request_eligibility(
    body: dict[str, object], route: dict[str, str], eligible: bool
) -> None:
    reason = request_ineligible(parse(body, route), flags(), max_temperature=1.0)
    assert (reason is None) is eligible


# --- semantic key -----------------------------------------------------------------------------


def key(body: dict[str, object]) -> SemanticKey | NoKey:
    return semantic_key(parse(body), tenant_hash="t", wire_format=WIRE, upstream="gem")


def test_text_parts_are_the_query_and_system_shapes_the_fingerprint() -> None:
    base = key(
        {
            "systemInstruction": {"parts": [{"text": "S"}]},
            "contents": [{"role": "user", "parts": [{"text": "What is"}, {"text": "2 + 2?"}]}],
        }
    )
    other = key(
        {
            "systemInstruction": {"parts": [{"text": "T"}]},
            "contents": [{"role": "user", "parts": [{"text": "What is"}, {"text": "2 + 2?"}]}],
        }
    )
    labelled = key(
        {
            "systemInstruction": {"parts": [{"text": "S"}]},
            "labels": {"team": "a"},
            "serviceTier": "flex",
            "contents": [{"role": "user", "parts": [{"text": "What is"}, {"text": "2 + 2?"}]}],
        }
    )
    assert isinstance(base, SemanticKey) and isinstance(other, SemanticKey)
    assert isinstance(labelled, SemanticKey)
    assert base.query_text == "What is\n2 + 2?"
    assert base.fingerprint != other.fingerprint
    assert base.scope == labelled.scope


@pytest.mark.parametrize(
    "parts",
    [
        [{"inlineData": {"mimeType": "image/png", "data": "AA=="}}],
        [{"text": "Q", "inlineData": {}}],
        [{"functionResponse": {"name": "f", "response": {}}}],
        "text",
    ],
)
def test_non_text_final_turns_get_no_key(parts: object) -> None:
    assert isinstance(key({"contents": [{"role": "user", "parts": parts}]}), NoKey)


def test_model_turn_last_gets_no_key() -> None:
    body = {
        "contents": [
            {"role": "user", "parts": [{"text": "Q"}]},
            {"role": "model", "parts": [{"text": "A"}]},
        ]
    }
    assert isinstance(key(body), NoKey)


# --- streams ----------------------------------------------------------------------------------


def test_sse_stream_summary_takes_the_last_usage() -> None:
    summary = parse_gemini_stream(fixture_bytes("stream_plain.sse"))
    assert (summary.complete, summary.stop_reason) == (True, "STOP")
    assert summary.usage == Usage(904, 300, None, 4096)


def test_json_array_stream_without_alt_sse() -> None:
    summary = parse_gemini_stream(fixture_bytes("stream_array.json"))
    assert (summary.complete, summary.stop_reason) == (True, "STOP")
    assert summary.usage == Usage(904, 300, None, 4096)


def test_truncated_stream_is_incomplete_with_early_usage() -> None:
    summary = parse_gemini_stream(fixture_bytes("stream_truncated.sse"))
    assert summary.complete is False and summary.stop_reason is None
    assert summary.usage == Usage(904, 0, None, 4096)


@pytest.mark.parametrize("data", [b"", b"not json", b"data: not json\r\n\r\n", b'{"a": 1}'])
def test_garbage_streams_summarize_to_nothing(data: bytes) -> None:
    summary = parse_gemini_stream(data)
    assert (summary.usage, summary.stop_reason, summary.complete) == (None, None, False)


def test_bad_usage_in_a_chunk_is_unknown() -> None:
    chunk = {"candidates": [{"finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": -1}}
    summary = parse_gemini_stream(f"data: {json.dumps(chunk)}\n\n".encode())
    assert summary.complete is True and summary.usage is None


def test_replay_is_one_sse_event_with_the_stored_body() -> None:
    body = fixture_json("response_plain.json")
    replayed = replay_stream(WIRE, body, {"alt": "sse"})
    assert replayed.startswith(b"data: ") and replayed.endswith(b"\r\n\r\n")
    assert json.loads(replayed[6:]) == body
    summary = parse_gemini_stream(replayed)
    assert summary.complete and summary.usage == Usage(904, 300, None, 4096)
    with pytest.raises(ValueError):
        replay_stream(WIRE, body, {"alt": ""})


@pytest.mark.parametrize("finish", ["MAX_TOKENS", "RECITATION", "OTHER", None])
def test_any_end_but_stop_is_not_cacheable(finish: str | None) -> None:
    body = candidate_with([{"text": "Hi"}])
    candidates = body["candidates"]
    assert isinstance(candidates, list)
    candidates[0]["finishReason"] = finish
    assert response_ineligible(WIRE, 200, body) == "finishReason is not STOP"


def test_a_later_malformed_usage_makes_usage_unknown() -> None:
    good = {"usageMetadata": {"promptTokenCount": 10}}
    bad = {"candidates": [{"finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": -1}}
    data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in (good, bad)).encode()
    summary = parse_gemini_stream(data)
    assert summary.complete is True and summary.usage is None
