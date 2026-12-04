import json
from pathlib import Path

import pytest

from pcg.adapters.openai_responses import OpenAIResponsesAdapter
from pcg.adapters.types import CacheMode, SegmentKind, Usage, UsageReporting
from pcg.config import WireFormat
from pcg.eligibility import ClientFlags, request_ineligible, response_ineligible
from pcg.fingerprint import NoKey, SemanticKey, semantic_key
from pcg.sse_replay import replay_stream
from pcg.stream_tee import parse_openai_responses_stream
from pcg.wire import wire_support
from tests.adapters.conformance import assert_adapter_conforms

pytestmark = pytest.mark.proxy
FIXTURES = Path(__file__).parent / "fixtures" / "openai_responses"
WIRE = "openai-responses"


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def fixture_json(name: str) -> dict[str, object]:
    value = json.loads(fixture_bytes(name))
    assert isinstance(value, dict)
    return value


def parse(body: bytes | dict[str, object]):  # type: ignore[no-untyped-def]
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return OpenAIResponsesAdapter().parse_request(raw, {})


# --- contract ---------------------------------------------------------------------------------


def test_openai_responses_adapter_conforms() -> None:
    assert_adapter_conforms(
        OpenAIResponsesAdapter(),
        sample_raw_request=fixture_bytes("request_plain.json"),
        sample_headers={"authorization": "Bearer test-client-key"},
        plain_response=fixture_json("response_plain.json"),
        tool_call_response=fixture_json("response_function_call.json"),
    )


def test_identity_cache_profile_and_wire_registry() -> None:
    adapter = OpenAIResponsesAdapter()
    profile = adapter.cache_profile()
    assert adapter.wire_format is WireFormat.OPENAI_RESPONSES
    assert adapter.ingress_routes() == ["/v1/responses"]
    assert adapter.auth_header_names() == ["authorization"]
    assert profile.cache_mode is CacheMode.AUTO_PREFIX
    assert profile.usage_reporting is UsageReporting.READ_ONLY
    assert profile.min_cacheable_tokens("any-model") == 1024
    support = wire_support(WireFormat.OPENAI_RESPONSES)
    assert support is not None and support.upstream_path == "/v1/responses"
    assert support.client_key({"authorization": "Bearer sk-1"}) == "sk-1"


# --- requests ---------------------------------------------------------------------------------


def test_tools_instructions_then_items_in_wire_order() -> None:
    request = parse(fixture_bytes("request_with_tools.json"))
    assert [(s.kind, s.role) for s in request.segments] == [
        (SegmentKind.TOOL, None),
        (SegmentKind.TOOL, None),
        (SegmentKind.SYSTEM, "instructions"),
        (SegmentKind.MESSAGE, "user"),
        (SegmentKind.MESSAGE, "function_call"),
        (SegmentKind.MESSAGE, "function_call_output"),
        (SegmentKind.MESSAGE, "user"),
    ]
    assert [s.idx for s in request.segments] == list(range(7))
    assert [s.has_breakpoint for s in request.segments] == [False] * 6 + [True]
    assert request.model == "gpt-test" and request.stream is False


def test_segments_are_the_exact_wire_bytes() -> None:
    raw = fixture_bytes("request_plain.json")
    request = parse(raw)
    assert [(s.kind, s.role) for s in request.segments] == [
        (SegmentKind.SYSTEM, "instructions"),
        (SegmentKind.SYSTEM, "developer"),
        (SegmentKind.MESSAGE, "user"),
    ]
    for segment in request.segments:
        assert segment.raw in raw
    assert json.loads(request.segments[0].raw) == "You are terse."
    assert request.params == {"temperature": 0.2, "store": False}


def test_string_input_is_one_user_turn() -> None:
    request = parse({"model": "m", "input": "Hello", "stream": True})
    assert [(s.kind, s.role, s.raw) for s in request.segments] == [
        (SegmentKind.MESSAGE, "user", b'"Hello"')
    ]
    assert request.stream is True


def test_instruction_items_and_empty_instructions() -> None:
    request = parse(
        {"model": "m", "instructions": [{"role": "developer", "content": "D"}], "input": "Q"}
    )
    assert [(s.kind, s.role) for s in request.segments] == [
        (SegmentKind.SYSTEM, "developer"),
        (SegmentKind.MESSAGE, "user"),
    ]
    assert [s.kind for s in parse({"model": "m", "instructions": "", "input": "Q"}).segments] == [
        SegmentKind.MESSAGE
    ]
    assert parse({"model": "m"}).segments == ()


@pytest.mark.parametrize(
    "body",
    [
        {"input": "x"},
        {"model": "", "input": "x"},
        {"model": "m", "stream": "yes"},
        {"model": "m", "tools": {}},
        {"model": "m", "instructions": 3},
        {"model": "m", "input": 3},
        {"model": "m", "input": ["text"]},
        {"model": "m", "input": [{"content": "no role or type"}]},
        {"model": "m", "input": [{"role": 1, "content": "x"}]},
    ],
)
def test_invalid_requests_are_rejected(body: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        parse(body)


# --- usage ------------------------------------------------------------------------------------


def test_usage_subtracts_cache_reads_and_writes() -> None:
    usage = OpenAIResponsesAdapter().extract_usage(fixture_json("response_plain.json"))
    # 2400 input = 352 ordinary + 1536 read + 512 written.
    assert usage == Usage(352, 300, 512, 1536)


def test_usage_from_a_model_that_reports_reads_only() -> None:
    body = {
        "usage": {
            "input_tokens": 2000,
            "output_tokens": 5,
            "input_tokens_details": {"cached_tokens": 1024},
        }
    }
    assert OpenAIResponsesAdapter().extract_usage(body) == Usage(976, 5, None, 1024)
    bare = {"usage": {"input_tokens": 10, "output_tokens": 5}}
    assert OpenAIResponsesAdapter().extract_usage(bare) == Usage(10, 5, None, None)


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {"output_tokens": 1},
        {"input_tokens": "10", "output_tokens": 1},
        {"input_tokens": -1, "output_tokens": 1},
        {"input_tokens": 10, "output_tokens": 1, "input_tokens_details": {"cached_tokens": 11}},
        {
            "input_tokens": 10,
            "output_tokens": 1,
            "input_tokens_details": {"cached_tokens": 6, "cache_write_tokens": 5},
        },
    ],
)
def test_malformed_usage_is_rejected(usage: object) -> None:
    with pytest.raises(ValueError):
        OpenAIResponsesAdapter().extract_usage({"usage": usage})


# --- eligibility ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("response_plain.json", None),
        ("response_function_call.json", "output other than a message (tool call, hosted tool)"),
        ("response_refusal.json", "content other than text (refusal)"),
        ("response_incomplete.json", "status is not completed"),
        ("response_error.json", "not a response"),
    ],
)
def test_only_complete_text_answers_are_cacheable(name: str, reason: str | None) -> None:
    body = fixture_json(name)
    assert response_ineligible(WIRE, 200, body) == reason
    assert OpenAIResponsesAdapter().is_cacheable_response(body) is (reason is None)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"output": []}, "no output"),
        ({"output": [{"id": "rs", "type": "reasoning", "summary": []}]}, "no text content"),
        ({"error": {"code": "server_error"}}, "error or incomplete details"),
        ({"output": ["x"]}, "output item is not an object"),
        ({"output": [{"type": "message", "content": []}]}, "message without content"),
        (
            {"output": [{"type": "message", "content": [{"type": "output_text"}]}]},
            "text part without text",
        ),
    ],
)
def test_response_edge_cases(change: dict[str, object], reason: str) -> None:
    body = {**fixture_json("response_plain.json"), **change}
    assert response_ineligible(WIRE, 200, body) == reason


@pytest.mark.parametrize(
    "extra",
    [
        {"previous_response_id": "resp_1"},
        {"conversation": "conv_1"},
        {"prompt": {"id": "pmpt_1"}},
        {"background": True},
    ],
)
def test_provider_held_state_makes_a_request_ineligible(extra: dict[str, object]) -> None:
    request = parse({"model": "m", "input": "Q", **extra})
    assert request_ineligible(request, ClientFlags(), max_temperature=1.0) is not None


def test_plain_request_is_eligible_and_background_false_is_fine() -> None:
    request = parse({"model": "m", "input": "Q", "background": False})
    assert request_ineligible(request, ClientFlags(), max_temperature=1.0) is None


# --- semantic key -----------------------------------------------------------------------------


def key(body: dict[str, object]) -> SemanticKey | NoKey:
    return semantic_key(parse(body), tenant_hash="t", wire_format=WIRE, upstream="oai-r")


def test_string_input_and_input_text_parts_give_the_same_query() -> None:
    as_string = key({"model": "m", "instructions": "S", "input": "What is 2 + 2?"})
    as_parts = key(
        {
            "model": "m",
            "instructions": "S",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "What is 2 + 2?"}]}
            ],
        }
    )
    assert isinstance(as_string, SemanticKey) and isinstance(as_parts, SemanticKey)
    assert as_string.query_text == as_parts.query_text == "What is 2 + 2?"
    assert as_string.scope == as_parts.scope


def test_instructions_shape_the_fingerprint_but_cache_markers_and_neutral_params_do_not() -> None:
    base = key({"model": "m", "instructions": "S", "input": "Q"})
    other = key({"model": "m", "instructions": "T", "input": "Q"})
    neutral = key(
        {
            "model": "m",
            "instructions": "S",
            "input": "Q",
            "prompt_cache_options": {"ttl": "12h"},
            "safety_identifier": "u1",
            "store": True,
        }
    )
    assert isinstance(base, SemanticKey) and isinstance(other, SemanticKey)
    assert isinstance(neutral, SemanticKey)
    assert base.fingerprint != other.fingerprint
    assert base.fingerprint == neutral.fingerprint

    def turns(marker: dict[str, object]) -> SemanticKey | NoKey:
        earlier = {"type": "input_text", "text": "Earlier question", **marker}
        return key(
            {
                "model": "m",
                "instructions": [{"role": "developer", "content": [{**earlier, "text": "D"}]}],
                "input": [
                    {"role": "user", "content": [earlier]},
                    {"role": "assistant", "content": "Earlier answer"},
                    {"role": "user", "content": [{"type": "input_text", "text": "Q", **marker}]},
                ],
            }
        )

    plain, marked = turns({}), turns({"prompt_cache_breakpoint": {"mode": "explicit"}})
    assert isinstance(plain, SemanticKey) and isinstance(marked, SemanticKey)
    assert (marked.fingerprint, marked.history_hash) == (plain.fingerprint, plain.history_hash)


def test_image_or_tool_output_turns_get_no_key() -> None:
    image = key(
        {
            "model": "m",
            "input": [
                {"role": "user", "content": [{"type": "input_image", "image_url": "https://x"}]}
            ],
        }
    )
    tool_output = key(
        {"model": "m", "input": [{"type": "function_call_output", "call_id": "c", "output": "x"}]}
    )
    assert isinstance(image, NoKey) and isinstance(tool_output, NoKey)


# --- streams ----------------------------------------------------------------------------------


def test_plain_stream_summary() -> None:
    summary = parse_openai_responses_stream(fixture_bytes("stream_plain.sse"))
    assert summary.complete is True
    assert summary.stop_reason == "completed"
    assert summary.usage == Usage(352, 300, 512, 1536)


def test_incomplete_stream_reports_the_reason() -> None:
    summary = parse_openai_responses_stream(fixture_bytes("stream_incomplete.sse"))
    assert summary.complete is True
    assert summary.stop_reason == "max_output_tokens"
    assert summary.usage is not None and summary.usage.output_tokens == 300


@pytest.mark.parametrize("name", ["stream_truncated.sse", "stream_error.sse"])
def test_streams_without_a_terminal_response_are_incomplete(name: str) -> None:
    summary = parse_openai_responses_stream(fixture_bytes(name))
    assert summary.complete is False
    assert summary.usage is None and summary.stop_reason is None


def test_failed_stream_and_bad_usage() -> None:
    failed = {"type": "response.failed", "response": {"status": "failed", "usage": None}}
    data = f"event: response.failed\ndata: {json.dumps(failed)}\n\n".encode()
    summary = parse_openai_responses_stream(data)
    assert (summary.complete, summary.stop_reason, summary.usage) == (True, "failed", None)


def test_stream_parser_ignores_noise_and_crlf_framing() -> None:
    data = fixture_bytes("stream_plain.sse").replace(b"\n", b"\r\n")
    noise = b": keep-alive\r\n\r\ndata: not json\r\n\r\ndata: [DONE]\r\n\r\n"
    summary = parse_openai_responses_stream(noise + data)
    assert summary.complete is True and summary.usage == Usage(352, 300, 512, 1536)


def test_replayed_stream_matches_the_recorded_event_order() -> None:
    body = fixture_json("response_plain.json")
    replayed = replay_stream(WIRE, body, {})
    recorded = fixture_bytes("stream_plain.sse")

    def frames(data: bytes) -> list[dict[str, object]]:
        out = []
        for frame in data.decode().split("\n\n"):
            lines = frame.splitlines()
            if not lines:
                continue
            event = lines[0].removeprefix("event: ")
            payload = json.loads(lines[1].removeprefix("data: "))
            assert payload["type"] == event
            out.append(payload)
        return out

    got, want = frames(replayed), frames(recorded)
    # The recording has two deltas; the replay sends the whole text in one.
    want_types = [f["type"] for f in want]
    want_types.remove("response.output_text.delta")
    assert [f["type"] for f in got] == want_types
    assert [f["sequence_number"] for f in got] == list(range(len(got)))
    assert got[-1]["response"] == body
    assert parse_openai_responses_stream(replayed).usage == Usage(352, 300, 512, 1536)
