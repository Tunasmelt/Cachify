"""Semantic cache through the gateway (M4.4, gate G4).

A deterministic bag-of-words embedder stands in for the model: texts with the same words in any
case or punctuation embed identically, and unrelated texts score low.
"""

import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anthropic
import httpx
import openai
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, update

from pcg.config import Settings
from pcg.failopen import analysis_errors
from pcg.fingerprint import SemanticKey
from pcg.gateway import create_app
from pcg.semantic import SemanticCache
from pcg.sse_replay import replay_stream
from pcg.store import RequestStore, requests, semantic_responses
from pcg.vectorstore import InMemoryVectorStore

pytestmark = pytest.mark.semantic

FIXTURES = Path(__file__).parent / "fixtures"
ANTHROPIC_URL = "https://anthropic.example.invalid"
OAI_URL = "https://oai.example.invalid"
SALT = "s" * 32
KEY_A = "tenant-a-key"
KEY_B = "tenant-b-key"
DIM = 32


class WordsEmbedder:
    model_id = "test/words"
    dim = DIM

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls += 1
        vectors = []
        for text in texts:
            vector = [0.0] * DIM
            for word in re.findall(r"\w+", text.lower()):
                slot = int(hashlib.sha256(word.encode()).hexdigest(), 16) % DIM
                vector[slot] += 1.0
            norm = math.sqrt(sum(v * v for v in vector)) or 1.0
            vectors.append([v / norm for v in vector])
        return vectors


class FailingEmbedder(WordsEmbedder):
    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        raise RuntimeError("embedder down")


class SlowEmbedder(WordsEmbedder):
    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        time.sleep(0.5)
        return super().embed(texts)


def fixture(path: str) -> bytes:
    return (FIXTURES / path).read_bytes()


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "upstreams": {
            "anth": {
                "wire_format": "anthropic-messages",
                "base_url": ANTHROPIC_URL,
                "auth_style": "x-api-key",
            },
            "anth2": {
                "wire_format": "anthropic-messages",
                "base_url": ANTHROPIC_URL,
                "auth_style": "x-api-key",
            },
            "oai": {"wire_format": "openai-chat", "base_url": OAI_URL, "auth_style": "bearer"},
        },
        "default_upstream": "anth",
        "tenant_hash_salt": SALT,
        "semantic_cache": True,
        "sim_threshold": 0.93,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


class Upstream:
    """Mock provider that counts calls and answers with a fixed body."""

    def __init__(self, body: bytes, status: int = 200) -> None:
        self.body = body
        self.status = status
        self.calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return httpx.Response(
            self.status, content=self.body, headers={"content-type": "application/json"}
        )


Harness = tuple[TestClient, Upstream, WordsEmbedder, Path]


@pytest.fixture
def make_client(tmp_path: Path) -> Callable[..., Harness]:
    clients: list[TestClient] = []

    def build(
        body: bytes = b"",
        *,
        status: int = 200,
        embedder: WordsEmbedder | None = None,
        **overrides: Any,
    ) -> Harness:
        upstream = Upstream(body or fixture("anthropic/response_plain.json"), status)
        embedder = embedder or WordsEmbedder()
        db = tmp_path / "pcg.db"
        app = create_app(
            make_settings(**overrides),
            transport=httpx.MockTransport(upstream),
            db_url=f"sqlite:///{db.as_posix()}",
            embedder=embedder,
            vector_store=InMemoryVectorStore(DIM),
        )
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client, upstream, embedder, db

    yield build
    for client in clients:
        client.__exit__(None, None, None)


def messages_body(
    question: str = "What is 2 + 2?", *, system: str = "Be brief.", **extra: Any
) -> dict[str, Any]:
    return {
        "model": "claude-test",
        "max_tokens": 64,
        "system": system,
        "messages": [{"role": "user", "content": question}],
        **extra,
    }


def ask(
    client: TestClient,
    body: dict[str, Any],
    *,
    key: str = KEY_A,
    path: str = "/v1/messages",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    sent = {"x-api-key": key, "anthropic-version": "2023-06-01", **(headers or {})}
    return client.post(path, json=body, headers=sent)


def rows(db: Path) -> list[dict[str, Any]]:
    engine = create_engine(f"sqlite:///{db.as_posix()}")
    try:
        with engine.connect() as connection:
            query = select(requests).order_by(requests.c.created_at)
            return [dict(row) for row in connection.execute(query).mappings()]
    finally:
        engine.dispose()


def is_hit(response: httpx.Response) -> bool:
    return response.headers.get("x-pcg-semantic") == "hit"


# --- hits and misses -------------------------------------------------------------------------


def test_second_identical_request_is_served_from_the_cache(make_client: Any) -> None:
    client, upstream, _, db = make_client()
    first = ask(client, messages_body())
    second = ask(client, messages_body())
    assert first.status_code == 200 and not is_hit(first)
    assert second.status_code == 200 and is_hit(second)
    assert upstream.calls == 1
    assert second.content == fixture("anthropic/response_plain.json")
    assert second.headers["content-type"].startswith("application/json")
    assert float(second.headers["x-pcg-semantic-score"]) == pytest.approx(1.0, abs=1e-4)
    miss_row, hit_row = rows(db)
    assert miss_row["semantic"] == "miss" and miss_row["similarity"] is None
    assert hit_row["semantic"] == "hit" and hit_row["similarity"] == pytest.approx(1.0)
    assert hit_row["upstream_status"] is None and hit_row["complete"] == 1


def test_paraphrase_above_threshold_hits(make_client: Any) -> None:
    client, upstream, _, _ = make_client()
    ask(client, messages_body("What is 2 + 2?"))
    assert is_hit(ask(client, messages_body("what is 2+2")))
    assert upstream.calls == 1


def test_different_question_misses(make_client: Any) -> None:
    client, upstream, _, db = make_client()
    ask(client, messages_body("What is 2 + 2?"))
    assert not is_hit(ask(client, messages_body("Name a large mammal living in oceans")))
    assert upstream.calls == 2
    assert rows(db)[1]["similarity"] < 0.93  # best score is kept on a miss


def test_same_question_with_another_system_prompt_misses(make_client: Any) -> None:
    client, upstream, _, _ = make_client()
    ask(client, messages_body(system="Be brief."))
    assert not is_hit(ask(client, messages_body(system="Answer in French.")))
    assert upstream.calls == 2


def test_same_question_through_another_upstream_misses(make_client: Any) -> None:
    client, upstream, _, _ = make_client()
    ask(client, messages_body(), path="/u/anth/v1/messages")
    assert not is_hit(ask(client, messages_body(), path="/u/anth2/v1/messages"))
    assert upstream.calls == 2


def test_tenant_a_never_hits_tenant_b_entry(make_client: Any) -> None:
    client, upstream, _, _ = make_client()
    ask(client, messages_body(), key=KEY_A)
    assert not is_hit(ask(client, messages_body(), key=KEY_B))
    assert is_hit(ask(client, messages_body(), key=KEY_B))  # B now has its own entry
    assert upstream.calls == 2


def test_another_conversation_history_misses(make_client: Any) -> None:
    client, upstream, _, _ = make_client()
    body = messages_body()
    ask(client, body)
    longer = {
        **body,
        "messages": [
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hello."},
            *body["messages"],
        ],
    }
    assert not is_hit(ask(client, longer))
    assert upstream.calls == 2


def test_per_route_threshold_override(make_client: Any) -> None:
    client, upstream, _, _ = make_client(sim_threshold=0.5, sim_thresholds={"anth": 0.99})
    for route in ("/u/anth/v1/messages", "/u/anth2/v1/messages"):
        ask(client, messages_body("What is 2 + 2?"), path=route)
    near = messages_body("What is 2 + 3?")
    assert not is_hit(ask(client, near, path="/u/anth/v1/messages"))  # strict route
    assert is_hit(ask(client, near, path="/u/anth2/v1/messages"))  # default 0.5
    assert upstream.calls == 3


# --- eligibility -----------------------------------------------------------------------------


def test_tool_use_responses_are_never_cached(make_client: Any) -> None:
    client, upstream, _, db = make_client(fixture("anthropic/response_tool_use.json"))
    ask(client, messages_body())
    assert not is_hit(ask(client, messages_body()))
    assert upstream.calls == 2
    assert app_entries(db) == 0


def test_openai_tool_calls_are_never_cached(make_client: Any) -> None:
    client, upstream, _, db = make_client(
        fixture("openai_chat/response_tool_calls.json"), default_upstream="oai"
    )
    body = {"model": "gpt-test", "messages": [{"role": "user", "content": "Weather in Paris?"}]}
    headers = {"authorization": f"Bearer {KEY_A}"}
    client.post("/v1/chat/completions", json=body, headers=headers)
    second = client.post("/v1/chat/completions", json=body, headers=headers)
    assert not is_hit(second) and upstream.calls == 2
    assert app_entries(db) == 0


def test_upstream_errors_are_never_cached(make_client: Any) -> None:
    client, upstream, _, db = make_client(fixture("anthropic/response_error.json"), status=529)
    assert ask(client, messages_body()).status_code == 529
    assert ask(client, messages_body()).status_code == 529
    assert upstream.calls == 2 and app_entries(db) == 0


def test_bypass_header_skips_lookup_and_write(make_client: Any) -> None:
    client, upstream, embedder, db = make_client()
    bypass = {"x-pcg-semantic": "bypass"}
    ask(client, messages_body(), headers=bypass)
    assert app_entries(db) == 0 and embedder.calls == 0
    ask(client, messages_body())
    assert not is_hit(ask(client, messages_body(), headers=bypass))
    assert upstream.calls == 3
    assert rows(db)[-1]["semantic"] == "bypass"
    assert not is_hit(ask(client, messages_body(), headers={"x-pcg-cache": "bypass"}))
    assert upstream.calls == 4


def test_high_temperature_skips_unless_opted_in(make_client: Any) -> None:
    client, upstream, _, db = make_client(semantic_max_temperature=0.5)
    hot = messages_body(temperature=0.9)
    ask(client, hot)
    assert app_entries(db) == 0
    opt_in = {"x-pcg-semantic": "allow-high-temperature"}
    ask(client, hot, headers=opt_in)
    assert is_hit(ask(client, hot, headers=opt_in))
    assert upstream.calls == 2


def test_image_turns_get_no_lookup(make_client: Any) -> None:
    client, _, embedder, _ = make_client()
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "x"}}
    ask(client, messages_body() | {"messages": [{"role": "user", "content": [image]}]})
    assert embedder.calls == 0


# --- expiry ----------------------------------------------------------------------------------


def test_expired_entry_is_never_served(make_client: Any) -> None:
    client, upstream, _, db = make_client()
    ask(client, messages_body())
    engine = create_engine(f"sqlite:///{db.as_posix()}")
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    with engine.begin() as connection:  # body expired even though the vector is still live
        connection.execute(update(semantic_responses).values(expires_at=past))
    engine.dispose()
    assert not is_hit(ask(client, messages_body()))
    assert upstream.calls == 2


def test_cache_unit_expiry_and_write_order(tmp_path: Path) -> None:
    store = RequestStore(f"sqlite:///{(tmp_path / 'u.db').as_posix()}")
    store.migrate(quiet=True)
    vectors = InMemoryVectorStore(DIM)
    cache = SemanticCache(WordsEmbedder(), vectors, store, ttl_s=60, threshold=0.9)
    key = SemanticKey("scope-1", "fp-1", "h-1", "What is 2 + 2?")
    now = datetime(2026, 12, 4, 12, tzinfo=UTC)
    cache.write(
        key, '{"x":1}', tenant_hash="t", upstream="anth", wire_format="w", model="m", now=now
    )
    hit = cache.lookup(key, tenant_hash="t", upstream="anth", now=now + timedelta(seconds=30))
    assert hit.hit and hit.body == '{"x":1}'
    expired = cache.lookup(key, tenant_hash="t", upstream="anth", now=now + timedelta(seconds=60))
    assert not expired.hit and expired.similarity is None
    other_tenant = cache.lookup(key, tenant_hash="u", upstream="anth", now=now)
    assert not other_tenant.hit  # body lookup is tenant-checked too


def test_failed_vector_write_removes_the_body(tmp_path: Path) -> None:
    store = RequestStore(f"sqlite:///{(tmp_path / 'u.db').as_posix()}")
    store.migrate(quiet=True)

    class BrokenVectors(InMemoryVectorStore):
        def upsert(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("vector store down")

    cache = SemanticCache(WordsEmbedder(), BrokenVectors(DIM), store, ttl_s=60, threshold=0.9)
    key = SemanticKey("s", "f", "h", "q")
    with pytest.raises(RuntimeError):
        cache.write(key, "{}", tenant_hash="t", upstream="a", wire_format="w", model="m")
    with store.engine.connect() as connection:
        assert connection.execute(select(semantic_responses)).first() is None


def test_dimension_mismatch_is_refused(tmp_path: Path) -> None:
    store = RequestStore(f"sqlite:///{(tmp_path / 'u.db').as_posix()}")
    with pytest.raises(ValueError, match="dimensions"):
        SemanticCache(WordsEmbedder(), InMemoryVectorStore(8), store, ttl_s=60, threshold=0.9)


# --- fail open -------------------------------------------------------------------------------


def test_embedder_failure_fails_open(make_client: Any) -> None:
    analysis_errors.reset()
    client, upstream, _, db = make_client(embedder=FailingEmbedder())
    first = ask(client, messages_body())
    second = ask(client, messages_body())
    assert first.status_code == second.status_code == 200
    assert first.content == fixture("anthropic/response_plain.json")
    assert upstream.calls == 2
    errors = analysis_errors.snapshot()
    assert errors.get("semantic_lookup") == 2 and errors.get("semantic_write") == 2
    assert rows(db)[0]["semantic"] == "miss"  # a failed lookup goes upstream like a miss


def test_slow_lookup_times_out_and_goes_upstream(make_client: Any) -> None:
    analysis_errors.reset()
    client, upstream, _, _ = make_client(embedder=SlowEmbedder(), semantic_timeout_s=0.05)
    response = ask(client, messages_body())
    assert response.status_code == 200 and upstream.calls == 1
    assert analysis_errors.snapshot().get("semantic_lookup") == 1


def test_semantic_cache_is_off_without_opt_in_records_or_in_log_mode_off(
    make_client: Any,
) -> None:
    assert make_client(semantic_cache=False)[0].app.state.semantic_cache is None
    assert make_client(log_mode="off")[0].app.state.semantic_cache is None
    assert make_client(tenant_hash_salt=None)[0].app.state.semantic_cache is None
    assert make_client()[0].app.state.semantic_cache is not None


def test_hits_stay_out_of_lineage(make_client: Any, tmp_path: Path) -> None:
    client, _, _, db = make_client()
    session = {"x-pcg-session": "conv-1"}
    ask(client, messages_body(), headers=session)
    ask(client, messages_body(), headers=session)  # hit
    ask(client, messages_body("Something else entirely"), headers=session)
    first, hit, third = rows(db)
    assert hit["semantic"] == "hit"
    assert third["predecessor_id"] == first["id"]


# --- replay through the official SDKs --------------------------------------------------------


def test_anthropic_sdk_parses_the_replayed_stream(make_client: Any) -> None:
    client, upstream, _, _ = make_client()
    sdk = anthropic.Anthropic(api_key=KEY_A, base_url="http://testserver", http_client=client)
    request = {
        "model": "claude-test",
        "max_tokens": 64,
        "system": "Be brief.",
        "messages": [{"role": "user", "content": "What is 2 + 2?"}],
    }
    first = sdk.messages.create(**request)
    with sdk.messages.stream(**request) as stream:
        replayed = stream.get_final_message()
    assert upstream.calls == 1
    assert [block.text for block in replayed.content] == [first.content[0].text] == ["Four."]
    assert replayed.stop_reason == "end_turn"
    assert replayed.usage.output_tokens == first.usage.output_tokens == 2
    assert replayed.usage.input_tokens == 20
    assert replayed.id == first.id


def test_openai_sdk_parses_the_replayed_stream(make_client: Any) -> None:
    client, upstream, _, _ = make_client(
        fixture("openai_chat/response_plain.json"), default_upstream="oai"
    )
    sdk = openai.OpenAI(api_key=KEY_A, base_url="http://testserver/v1", http_client=client)
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "Hello"}]
    first = sdk.chat.completions.create(model="gpt-test", messages=messages)  # type: ignore[arg-type]
    chunks = list(
        sdk.chat.completions.create(
            model="gpt-test",
            messages=messages,  # type: ignore[arg-type]
            stream=True,
            stream_options={"include_usage": True},
        )
    )
    assert upstream.calls == 1
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert text == first.choices[0].message.content == "Hi there."
    finishes = [c.choices[0].finish_reason for c in chunks if c.choices]
    assert finishes[-1] == "stop"
    assert chunks[-1].usage is not None and chunks[-1].usage.completion_tokens == 300
    without_usage = list(
        sdk.chat.completions.create(model="gpt-test", messages=messages, stream=True)  # type: ignore[arg-type]
    )
    assert all(c.usage is None for c in without_usage) and upstream.calls == 1


def test_stream_hit_is_marked_and_shaped_as_sse(make_client: Any) -> None:
    client, _, _, _ = make_client()
    ask(client, messages_body())
    response = ask(client, messages_body(stream=True))
    assert is_hit(response)
    assert response.headers["content-type"].startswith("text/event-stream")
    events = re.findall(r"^event: (\S+)$", response.text, flags=re.MULTILINE)
    assert events == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]


def test_replay_stream_rejects_unknown_wire_format() -> None:
    with pytest.raises(ValueError):
        replay_stream("unknown-wire", {}, {})


def test_openai_replay_without_usage_ends_with_done() -> None:
    body = json.loads(fixture("openai_chat/response_plain.json"))
    stream = replay_stream("openai-chat", body, {}).decode()
    payloads = [line[6:] for line in stream.splitlines() if line.startswith("data: ")]
    assert payloads[-1] == "[DONE]"
    assert all("usage" not in json.loads(p) for p in payloads[:-1])


def app_entries(db: Path) -> int:
    engine = create_engine(f"sqlite:///{db.as_posix()}")
    try:
        with engine.connect() as connection:
            return len(connection.execute(select(semantic_responses.c.id)).all())
    finally:
        engine.dispose()


def test_no_prompt_text_is_stored(make_client: Any) -> None:
    client, _, _, db = make_client()
    ask(client, messages_body("What is the secret plan for 2 + 2?"))
    cache = client.app.state.semantic_cache
    entries = list(cache.vectors._entries.values())
    assert len(entries) == 1
    engine = create_engine(f"sqlite:///{db.as_posix()}")
    with engine.connect() as connection:
        stored = [dict(r) for r in connection.execute(select(semantic_responses)).mappings()]
    engine.dispose()
    dump = json.dumps(stored) + json.dumps([entry.meta for entry in entries])
    assert "secret plan" not in dump and "Be brief" not in dump
    assert stored[0]["body"] == fixture("anthropic/response_plain.json").decode()
