import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from pcg.adapters.anthropic import AnthropicAdapter
from pcg.adapters.openai_chat import OpenAIChatAdapter
from pcg.adapters.types import CanonicalRequest
from pcg.config import Settings
from pcg.eligibility import (
    ClientFlags,
    client_flags,
    request_ineligible,
    response_ineligible,
    threshold_for,
)
from pcg.fingerprint import NoKey, SemanticKey, semantic_key

pytestmark = pytest.mark.semantic

FIXTURES = Path(__file__).parent / "fixtures"
QUESTION = "How do I reset my password?"


def anthropic(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "claude-sonnet-5-5",
        "max_tokens": 256,
        "system": "You are a support agent.",
        "tools": [{"name": "lookup", "description": "Look up an order", "input_schema": {}}],
        "messages": [{"role": "user", "content": QUESTION}],
    }
    body.update(overrides)
    return body


def openai(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "gpt-6-sol",
        "messages": [
            {"role": "system", "content": "You are a support agent."},
            {"role": "user", "content": QUESTION},
        ],
    }
    body.update(overrides)
    return body


def parse(body: dict[str, Any], wire: str = "anthropic-messages") -> CanonicalRequest:
    adapter = AnthropicAdapter() if wire == "anthropic-messages" else OpenAIChatAdapter()
    return adapter.parse_request(json.dumps(body).encode(), {})


def key(
    body: dict[str, Any],
    *,
    wire: str = "anthropic-messages",
    tenant: str = "tenant-a",
    upstream: str = "primary",
) -> SemanticKey:
    result = semantic_key(
        parse(body, wire), tenant_hash=tenant, wire_format=wire, upstream=upstream
    )
    assert isinstance(result, SemanticKey), result
    return result


def no_key(body: dict[str, Any], wire: str = "anthropic-messages") -> str:
    result = semantic_key(parse(body, wire), tenant_hash="t", wire_format=wire, upstream="u")
    assert isinstance(result, NoKey)
    return result.reason


# --- what separates scopes -------------------------------------------------------------------


def test_same_request_gives_the_same_key() -> None:
    first, second = key(anthropic()), key(anthropic())
    assert first == second
    assert len(first.scope) == 64 and first.query_text == QUESTION


@pytest.mark.parametrize(
    ("body", "wire"),
    [(anthropic(), "anthropic-messages"), (openai(), "openai-chat")],
)
def test_different_system_prompt_changes_the_scope(body: dict[str, Any], wire: str) -> None:
    other = json.loads(json.dumps(body).replace("You are a support agent.", "You are a pirate."))
    assert key(body, wire=wire).scope != key(other, wire=wire).scope
    assert key(body, wire=wire).fingerprint != key(other, wire=wire).fingerprint


def test_tenants_never_share_a_scope() -> None:
    first, second = key(anthropic(), tenant="tenant-a"), key(anthropic(), tenant="tenant-b")
    assert first.scope != second.scope
    assert first.fingerprint == second.fingerprint  # tenant lives in the scope only


def test_wire_format_and_upstream_separate_scopes() -> None:
    assert key(anthropic(), upstream="a").scope != key(anthropic(), upstream="b").scope
    shared = {"model": "m", "messages": [{"role": "user", "content": QUESTION}]}
    assert key(shared).scope != key(shared, wire="openai-chat").scope


@pytest.mark.parametrize(
    "change",
    [
        {"model": "claude-opus-5-5"},
        {"tools": []},
        {"temperature": 0.2},
        {"max_tokens": 1024},
    ],
)
def test_answer_shaping_inputs_change_the_fingerprint(change: dict[str, Any]) -> None:
    assert key(anthropic()).fingerprint != key(anthropic(**change)).fingerprint


@pytest.mark.parametrize(
    "change",
    [
        {"stream": True},
        {"metadata": {"user_id": "u-123"}},
        {"cache_control": {"type": "ephemeral"}},
        {
            "system": [
                {
                    "type": "text",
                    "text": "You are a support agent.",
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        },
    ],
)
def test_neutral_inputs_keep_the_scope(change: dict[str, Any]) -> None:
    base = anthropic(system=[{"type": "text", "text": "You are a support agent."}])
    assert key(base).scope == key({**base, **change}).scope


def test_history_is_part_of_the_scope() -> None:
    history = [
        {"role": "user", "content": "I use the mobile app."},
        {"role": "assistant", "content": "Got it."},
    ]
    other = [
        {"role": "user", "content": "I use the website."},
        {"role": "assistant", "content": "Got it."},
    ]
    first = key(anthropic(messages=[*history, {"role": "user", "content": QUESTION}]))
    again = key(anthropic(messages=[*history, {"role": "user", "content": QUESTION}]))
    second = key(anthropic(messages=[*other, {"role": "user", "content": QUESTION}]))
    assert first.scope == again.scope
    assert first.scope != second.scope
    assert first.fingerprint == second.fingerprint and first.history_hash != second.history_hash


def test_final_turn_is_the_query_not_the_scope() -> None:
    first = key(anthropic())
    second = key(anthropic(messages=[{"role": "user", "content": "I forgot my password"}]))
    assert first.scope == second.scope
    assert second.query_text == "I forgot my password"


# --- what has no key -------------------------------------------------------------------------


def test_text_blocks_are_joined() -> None:
    content = [{"type": "text", "text": "Hello"}, {"type": "text", "text": "world"}]
    assert key(anthropic(messages=[{"role": "user", "content": content}])).query_text == (
        "Hello\nworld"
    )
    parts = [{"type": "text", "text": QUESTION}]
    assert (
        key(openai(messages=[{"role": "user", "content": parts}]), wire="openai-chat").query_text
        == QUESTION
    )


@pytest.mark.parametrize(
    ("messages", "reason"),
    [
        (
            [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
            "not from the user",
        ),
        (
            [
                {
                    "role": "user",
                    "content": [{"type": "image", "source": {"type": "url", "url": "x"}}],
                }
            ],
            "plain text",
        ),
        (
            [
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}],
                }
            ],
            "plain text",
        ),
        ([{"role": "user", "content": "   "}], "empty"),
        ([], "no final message"),
    ],
)
def test_requests_without_a_plain_text_final_user_turn_have_no_key(
    messages: list[dict[str, Any]], reason: str
) -> None:
    assert reason in no_key(anthropic(messages=messages))


def test_openai_image_part_has_no_key() -> None:
    parts = [
        {"type": "text", "text": "What is this?"},
        {"type": "image_url", "image_url": {"url": "x"}},
    ]
    assert "plain text" in no_key(
        openai(messages=[{"role": "user", "content": parts}]), "openai-chat"
    )


# --- eligibility ------------------------------------------------------------------------------


def test_client_flags() -> None:
    assert client_flags({}) == ClientFlags()
    assert client_flags({"x-pcg-semantic": "bypass"}).bypass
    both = client_flags({"x-pcg-semantic": "Allow-High-Temperature, bypass"})
    assert both.bypass and both.allow_high_temperature
    assert client_flags({"x-pcg-semantic": "something-else"}) == ClientFlags()


def test_request_eligibility() -> None:
    plain = parse(anthropic())
    assert request_ineligible(plain, ClientFlags(), max_temperature=1.0) is None  # default 1.0
    assert "bypassed" in str(
        request_ineligible(plain, ClientFlags(bypass=True), max_temperature=1.0)
    )
    assert "temperature" in str(request_ineligible(plain, ClientFlags(), max_temperature=0.5))
    hot = parse(anthropic(temperature=1.0))
    assert request_ineligible(hot, ClientFlags(), max_temperature=0.7) is not None
    opted = ClientFlags(allow_high_temperature=True)
    assert request_ineligible(hot, opted, max_temperature=0.7) is None
    cold = parse(anthropic(temperature=0))
    assert request_ineligible(cold, ClientFlags(), max_temperature=0.0) is None
    bad = parse(anthropic(temperature="warm"))
    assert "not a number" in str(request_ineligible(bad, ClientFlags(), max_temperature=1.0))
    many = parse(openai(n=2), "openai-chat")
    assert "more than one" in str(request_ineligible(many, ClientFlags(), max_temperature=1.0))


def fixture(path: str) -> object:
    return json.loads((FIXTURES / path).read_text(encoding="utf-8"))


def test_anthropic_response_eligibility() -> None:
    wire = "anthropic-messages"
    plain = fixture("anthropic/response_plain.json")
    assert response_ineligible(wire, 200, plain) is None
    assert response_ineligible(wire, 200, fixture("anthropic/response_tool_use.json")) is not None
    assert response_ineligible(wire, 529, plain) == "upstream error"
    assert response_ineligible(wire, None, plain) == "upstream error"
    assert isinstance(plain, dict)
    assert response_ineligible(wire, 200, {**plain, "stop_reason": "max_tokens"}) is not None
    thinking = {**plain, "content": [{"type": "thinking", "thinking": "x"}, *plain["content"]]}
    assert response_ineligible(wire, 200, thinking) is not None
    assert response_ineligible(wire, 200, [1, 2]) == "response is not a JSON object"


def test_openai_response_eligibility() -> None:
    wire = "openai-chat"
    plain = fixture("openai_chat/response_plain.json")
    assert response_ineligible(wire, 200, plain) is None
    assert (
        response_ineligible(wire, 200, fixture("openai_chat/response_tool_calls.json")) is not None
    )
    assert isinstance(plain, dict)
    choice = plain["choices"][0]
    length = {**plain, "choices": [{**choice, "finish_reason": "length"}]}
    assert response_ineligible(wire, 200, length) is not None
    refused = {**plain, "choices": [{**choice, "message": {**choice["message"], "refusal": "no"}}]}
    assert response_ineligible(wire, 200, refused) == "refusal"
    assert response_ineligible(wire, 200, {**plain, "choices": [choice, choice]}) is not None
    assert "not supported" in str(response_ineligible("unknown-wire", 200, plain))


def test_thresholds_per_route() -> None:
    assert threshold_for("primary", 0.85, {}) == 0.85
    assert threshold_for("strict", 0.85, {"strict": 0.95}) == 0.95


def test_threshold_settings_are_validated() -> None:
    upstreams = {
        "primary": {
            "wire_format": "openai-chat",
            "base_url": "https://x.invalid",
            "auth_style": "bearer",
        }
    }
    settings = Settings(_env_file=None, upstreams=upstreams, sim_thresholds='{"primary": 0.9}')
    assert settings.sim_thresholds == {"primary": 0.9}
    with pytest.raises(ValidationError, match="unknown upstream"):
        Settings(_env_file=None, upstreams=upstreams, sim_thresholds={"other": 0.9})
    with pytest.raises(ValidationError, match="between 0 and 1"):
        Settings(_env_file=None, upstreams=upstreams, sim_thresholds={"primary": 1.5})


@pytest.mark.embed_live
def test_default_threshold_separates_paraphrases_from_near_misses(tmp_path_factory: Any) -> None:
    """Calibration behind ADR-020: bge-small scores paraphrases above the default threshold
    and same-shape questions with a different answer below it. The margin is thin
    (French/Spanish scores 0.915), so revisit this if the model or threshold changes."""
    from pcg.embedding import FastEmbedder, cosine

    threshold = Settings(_env_file=None).sim_threshold
    embedder = FastEmbedder(cache_dir=str(tmp_path_factory.mktemp("models")))

    def score(a: str, b: str) -> float:
        first, second = embedder.embed([a, b])
        return cosine(first, second)

    paraphrases = [
        ("How do I reset my password?", "What are the steps to reset my password?"),
        ("What is the capital of France?", "Which city is France's capital?"),
        (
            "Summarize this report in three bullet points.",
            "Give me a three-bullet summary of the report.",
        ),
    ]
    near_misses = [
        ("How do I reset my password?", "How do I change my email address?"),
        ("What is the capital of France?", "What is the capital of Germany?"),
        ("Translate 'good morning' to French.", "Translate 'good morning' to Spanish."),
    ]
    assert all(score(a, b) >= threshold for a, b in paraphrases)
    assert all(score(a, b) < threshold for a, b in near_misses)
