"""The /v1/responses routes end to end: passthrough, records, and the semantic cache (M5.3)."""

import json
import logging
import re
from pathlib import Path
from typing import Any

import httpx
import openai
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select

from pcg.config import Settings
from pcg.gateway import create_app
from pcg.records import tenant_hash_for
from pcg.store import requests
from pcg.vectorstore import InMemoryVectorStore
from tests.test_gateway_streaming import ChunkedAsyncStream
from tests.test_semantic_gateway import DIM, WordsEmbedder

pytestmark = pytest.mark.proxy
FIXTURES = Path(__file__).parent / "fixtures" / "openai_responses"
OAI_URL = "https://oai.example.invalid"
SALT = "r" * 32
KEY = "test-client-key-sentinel"
AUTH = {"authorization": f"Bearer {KEY}"}


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def make_settings(*, records: bool = False, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "upstreams": {
            "oair": {
                "wire_format": "openai-responses",
                "base_url": OAI_URL,
                "auth_style": "bearer",
            },
            "oai": {"wire_format": "openai-chat", "base_url": OAI_URL, "auth_style": "bearer"},
        },
        "default_upstream": "oair",
        "tenant_hash_salt": SALT if records else None,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def client_for(handler: object, db_path: Path | None = None, **overrides: Any) -> TestClient:
    semantic = bool(overrides.get("semantic_cache"))
    app = create_app(
        make_settings(records=db_path is not None, **overrides),
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
        db_url=f"sqlite:///{db_path.as_posix()}" if db_path else None,
        embedder=WordsEmbedder() if semantic else None,
        vector_store=InMemoryVectorStore(DIM) if semantic else None,
    )
    return TestClient(app)


def rows_at(path: Path) -> list[dict[str, object]]:
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        with engine.connect() as connection:
            query = select(requests).order_by(requests.c.created_at)
            return [dict(row) for row in connection.execute(query).mappings()]
    finally:
        engine.dispose()


def json_handler(body: bytes, seen: list[httpx.Request] | None = None, status: int = 200):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, content=body, headers={"content-type": "application/json"})

    return handler


# --- passthrough ------------------------------------------------------------------------------


def test_non_stream_is_byte_identical_and_reaches_the_responses_path() -> None:
    body = fixture_bytes("response_plain.json")
    sent = fixture_bytes("request_plain.json")
    seen: list[httpx.Request] = []
    with client_for(json_handler(body, seen)) as client:
        response = client.post(
            "/v1/responses",
            content=sent,
            headers={**AUTH, "openai-project": "p1", "x-api-key": "no", "cookie": "c=1"},
        )
        named = client.post("/u/oair/v1/responses", content=sent, headers=AUTH)

    assert response.content == body and named.status_code == 200
    assert str(seen[0].url) == f"{OAI_URL}/v1/responses"
    assert seen[0].content == sent
    assert seen[0].headers["authorization"] == f"Bearer {KEY}"
    assert seen[0].headers["openai-project"] == "p1"
    assert "x-api-key" not in seen[0].headers and "cookie" not in seen[0].headers


@pytest.mark.parametrize("status_code", [400, 429, 500])
def test_upstream_errors_pass_through(status_code: int) -> None:
    body = fixture_bytes("response_error.json")
    with client_for(json_handler(body, status=status_code)) as client:
        response = client.post("/v1/responses", content=fixture_bytes("request_plain.json"))
    assert (response.status_code, response.content) == (status_code, body)


def test_stream_is_byte_identical() -> None:
    content = fixture_bytes("stream_plain.sse")

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=ChunkedAsyncStream(content)
        )

    with client_for(handler) as client:
        response = client.post(
            "/v1/responses", json={"model": "gpt-test", "input": "Hi", "stream": True}
        )
    assert response.content == content
    assert response.headers["content-type"].startswith("text/event-stream")


def test_wire_formats_must_match_and_bad_bodies_are_400() -> None:
    with client_for(json_handler(b"{}")) as client:
        on_chat = client.post("/u/oai/v1/responses", json={"model": "m", "input": "x"})
        chat_on_responses = client.post(
            "/u/oair/v1/chat/completions", json={"model": "m", "messages": []}
        )
        invalid = client.post("/v1/responses", json={"input": "no model"})

    mismatch = {"error": "upstream wire format does not match endpoint"}
    assert (on_chat.status_code, on_chat.json()) == (400, mismatch)
    assert (chat_on_responses.status_code, chat_on_responses.json()) == (400, mismatch)
    assert (invalid.status_code, invalid.json()) == (400, {"error": "invalid request"})


# --- records ----------------------------------------------------------------------------------


def test_record_has_normalized_usage_and_bearer_tenant(tmp_path: Path) -> None:
    db = tmp_path / "pcg.db"
    with client_for(json_handler(fixture_bytes("response_plain.json")), db) as client:
        response = client.post(
            "/v1/responses", content=fixture_bytes("request_plain.json"), headers=AUTH
        )

    (row,) = rows_at(db)
    assert response.headers["x-pcg-request-id"] == row["id"]
    assert row["wire_format"] == "openai-responses"
    assert row["cache_mode"] == "auto_prefix"
    assert row["tenant_hash"] == tenant_hash_for(SALT.encode(), KEY)
    assert (
        row["input_tokens"],
        row["output_tokens"],
        row["cache_write_tokens"],
        row["cache_read_tokens"],
    ) == (352, 300, 512, 1536)


@pytest.mark.parametrize(
    ("name", "complete", "output_tokens"),
    [("stream_plain.sse", True, 300), ("stream_truncated.sse", False, None)],
)
def test_stream_record(
    tmp_path: Path, name: str, complete: bool, output_tokens: int | None
) -> None:
    db = tmp_path / "pcg.db"
    content = fixture_bytes(name)

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=ChunkedAsyncStream(content)
        )

    with client_for(handler, db) as client:
        client.post(
            "/v1/responses", json={"model": "gpt-test", "input": "Hi", "stream": True}, headers=AUTH
        )

    (row,) = rows_at(db)
    assert row["stream"] and bool(row["complete"]) is complete
    assert row["output_tokens"] == output_tokens


# --- semantic cache ---------------------------------------------------------------------------


def ask(client: TestClient, body: dict[str, Any], key: str = KEY) -> httpx.Response:
    return client.post("/v1/responses", json=body, headers={"authorization": f"Bearer {key}"})


QUESTION = {"model": "gpt-test", "instructions": "Be brief.", "input": "What is 2 + 2?"}


def test_second_identical_request_is_a_hit_byte_for_byte(tmp_path: Path) -> None:
    body = fixture_bytes("response_plain.json")
    seen: list[httpx.Request] = []
    with client_for(json_handler(body, seen), tmp_path / "pcg.db", semantic_cache=True) as client:
        first = ask(client, QUESTION)
        second = ask(client, QUESTION)
        other_tenant = ask(client, QUESTION, key="another-key")

    assert first.headers["x-pcg-semantic"] == "miss"
    assert second.headers["x-pcg-semantic"] == "hit" and second.content == body
    assert other_tenant.headers["x-pcg-semantic"] == "miss"
    assert len(seen) == 2


@pytest.mark.parametrize("extra", [{"previous_response_id": "resp_0"}, {"conversation": "conv_1"}])
def test_provider_held_history_is_ineligible(tmp_path: Path, extra: dict[str, Any]) -> None:
    body = fixture_bytes("response_plain.json")
    seen: list[httpx.Request] = []
    with client_for(json_handler(body, seen), tmp_path / "pcg.db", semantic_cache=True) as client:
        responses = [ask(client, {**QUESTION, **extra}) for _ in range(2)]

    assert [r.headers["x-pcg-semantic"] for r in responses] == ["ineligible", "ineligible"]
    assert len(seen) == 2


@pytest.mark.parametrize(
    "name", ["response_function_call.json", "response_refusal.json", "response_incomplete.json"]
)
def test_non_text_answers_are_never_cached(tmp_path: Path, name: str) -> None:
    seen: list[httpx.Request] = []
    handler = json_handler(fixture_bytes(name), seen)
    with client_for(handler, tmp_path / "pcg.db", semantic_cache=True) as client:
        ask(client, QUESTION)
        second = ask(client, QUESTION)
    assert second.headers["x-pcg-semantic"] == "miss" and len(seen) == 2


def test_stream_hit_is_replayed_as_responses_events(tmp_path: Path) -> None:
    body = fixture_bytes("response_plain.json")
    with client_for(json_handler(body), tmp_path / "pcg.db", semantic_cache=True) as client:
        ask(client, QUESTION)
        response = ask(client, {**QUESTION, "stream": True})

    assert response.headers["x-pcg-semantic"] == "hit"
    assert response.headers["content-type"].startswith("text/event-stream")
    events = re.findall(r"^event: (\S+)$", response.text, flags=re.MULTILINE)
    assert events[0] == "response.created" and events[-1] == "response.completed"
    assert "[DONE]" not in response.text
    final = json.loads(response.text.strip().splitlines()[-1].removeprefix("data: "))
    assert final["response"] == json.loads(body)


def test_openai_sdk_parses_the_replayed_responses_stream(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    handler = json_handler(fixture_bytes("response_plain.json"), seen)
    with client_for(handler, tmp_path / "pcg.db", semantic_cache=True) as client:
        sdk = openai.OpenAI(api_key=KEY, base_url="http://testserver/v1", http_client=client)
        first = sdk.responses.create(model="gpt-test", instructions="Be brief.", input="2 + 2?")
        events = list(
            sdk.responses.create(
                model="gpt-test", instructions="Be brief.", input="2 + 2?", stream=True
            )
        )

    assert len(seen) == 1
    text = "".join(e.delta for e in events if e.type == "response.output_text.delta")
    assert text == first.output_text == "Hi there."
    completed = events[-1]
    assert completed.type == "response.completed"
    assert completed.response.usage is not None
    assert completed.response.usage.input_tokens_details.cached_tokens == 1536
    assert [e.sequence_number for e in events] == list(range(len(events)))


def test_key_is_absent_from_db_logs_and_fixtures(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # SECURITY.md per-gate checklist, bearer style on /v1/responses (G6): plain and streamed,
    # full log mode and the semantic cache on, so every table that can hold content is written.
    caplog.set_level(logging.DEBUG)
    db = tmp_path / "pcg.db"
    plain = json.loads(fixture_bytes("request_plain.json"))

    def handler(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=ChunkedAsyncStream(fixture_bytes("stream_plain.sse")),
            )
        return httpx.Response(
            200,
            content=fixture_bytes("response_plain.json"),
            headers={"content-type": "application/json"},
        )

    with client_for(handler, db, log_mode="full", semantic_cache=True) as client:
        for body in (plain, plain, {**plain, "stream": True}):
            response = client.post("/v1/responses", json=body, headers=AUTH)
            assert response.status_code == 200

    assert len(rows_at(db)) == 3
    assert KEY.encode() not in db.read_bytes()
    assert KEY not in caplog.text
    assert not [p for p in FIXTURES.iterdir() if KEY.encode() in p.read_bytes()]
