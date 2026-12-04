"""The Gemini routes end to end: passthrough, records, and the semantic cache (M5.4)."""

import json
import logging
from pathlib import Path
from typing import Any

import httpx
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
FIXTURES = Path(__file__).parent / "fixtures" / "gemini"
GEMINI_URL = "https://gemini.example.invalid"
SALT = "g" * 32
KEY = "test-goog-key-sentinel"
AUTH = {"x-goog-api-key": KEY}
PLAIN_PATH = "/v1beta/models/gemini-test:generateContent"
STREAM_PATH = "/v1beta/models/gemini-test:streamGenerateContent?alt=sse"


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def make_settings(*, records: bool = False, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "upstreams": {
            "gem": {
                "wire_format": "gemini",
                "base_url": GEMINI_URL,
                "auth_style": "x-goog-api-key",
            },
            "oai": {"wire_format": "openai-chat", "base_url": GEMINI_URL, "auth_style": "bearer"},
        },
        "default_upstream": "gem",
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


def stream_handler(content: bytes, seen: list[httpx.Request] | None = None):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=ChunkedAsyncStream(content)
        )

    return handler


# --- passthrough ------------------------------------------------------------------------------


def test_non_stream_is_byte_identical_and_keeps_the_model_in_the_path() -> None:
    body = fixture_bytes("response_plain.json")
    sent = fixture_bytes("request_plain.json")
    seen: list[httpx.Request] = []
    with client_for(json_handler(body, seen)) as client:
        response = client.post(
            PLAIN_PATH, content=sent, headers={**AUTH, "authorization": "Bearer no", "cookie": "c"}
        )
        named = client.post("/u/gem" + PLAIN_PATH, content=sent, headers=AUTH)

    assert response.content == body and named.status_code == 200
    assert str(seen[0].url) == f"{GEMINI_URL}/v1beta/models/gemini-test:generateContent"
    assert seen[0].content == sent
    assert seen[0].headers["x-goog-api-key"] == KEY
    assert "authorization" not in seen[0].headers and "cookie" not in seen[0].headers


def test_stream_is_byte_identical_and_only_alt_is_forwarded() -> None:
    content = fixture_bytes("stream_plain.sse")
    seen: list[httpx.Request] = []
    with client_for(stream_handler(content, seen)) as client:
        response = client.post(
            STREAM_PATH + "&trace=1", content=fixture_bytes("request_plain.json"), headers=AUTH
        )

    assert response.content == content
    assert response.headers["content-type"].startswith("text/event-stream")
    assert str(seen[0].url) == (
        f"{GEMINI_URL}/v1beta/models/gemini-test:streamGenerateContent?alt=sse"
    )


@pytest.mark.parametrize(
    ("path", "error"),
    [
        ("/v1beta/models/gemini-test:countTokens", "unsupported Gemini method"),
        ("/v1beta/models/bad model:generateContent", "invalid model id"),
        (PLAIN_PATH + "?key=secret", "send the API key in the x-goog-api-key header, not the URL"),
    ],
)
def test_refused_routes_never_reach_the_provider(path: str, error: str) -> None:
    seen: list[httpx.Request] = []
    with client_for(json_handler(b"{}", seen)) as client:
        response = client.post(path, content=fixture_bytes("request_plain.json"))
    assert (response.status_code, response.json()) == (400, {"error": error})
    assert seen == []


def test_wire_format_must_match_and_bad_bodies_are_400() -> None:
    with client_for(json_handler(b"{}")) as client:
        on_chat = client.post("/u/oai" + PLAIN_PATH, json={"contents": []})
        invalid = client.post(PLAIN_PATH, json={"contents": "x"})
    mismatch = {"error": "upstream wire format does not match endpoint"}
    assert (on_chat.status_code, on_chat.json()) == (400, mismatch)
    assert (invalid.status_code, invalid.json()) == (400, {"error": "invalid request"})


@pytest.mark.parametrize("status_code", [400, 429, 500])
def test_upstream_errors_pass_through(status_code: int) -> None:
    body = fixture_bytes("response_error.json")
    with client_for(json_handler(body, status=status_code)) as client:
        response = client.post(PLAIN_PATH, content=fixture_bytes("request_plain.json"))
    assert (response.status_code, response.content) == (status_code, body)


# --- records ----------------------------------------------------------------------------------


def test_record_has_the_route_model_normalized_usage_and_key_tenant(tmp_path: Path) -> None:
    db = tmp_path / "pcg.db"
    with client_for(json_handler(fixture_bytes("response_plain.json")), db) as client:
        response = client.post(
            PLAIN_PATH, content=fixture_bytes("request_plain.json"), headers=AUTH
        )

    (row,) = rows_at(db)
    assert response.headers["x-pcg-request-id"] == row["id"]
    assert (row["wire_format"], row["model"], row["stream"]) == ("gemini", "gemini-test", False)
    assert row["tenant_hash"] == tenant_hash_for(SALT.encode(), KEY)
    assert (
        row["input_tokens"],
        row["output_tokens"],
        row["cache_write_tokens"],
        row["cache_read_tokens"],
    ) == (904, 300, None, 4096)


@pytest.mark.parametrize(
    ("name", "path", "complete", "output_tokens"),
    [
        ("stream_plain.sse", STREAM_PATH, True, 300),
        ("stream_truncated.sse", STREAM_PATH, False, 0),
        ("stream_array.json", "/v1beta/models/gemini-test:streamGenerateContent", True, 300),
    ],
)
def test_stream_record(
    tmp_path: Path, name: str, path: str, complete: bool, output_tokens: int
) -> None:
    db = tmp_path / "pcg.db"
    with client_for(stream_handler(fixture_bytes(name)), db) as client:
        client.post(path, content=fixture_bytes("request_plain.json"), headers=AUTH)

    (row,) = rows_at(db)
    assert row["stream"] and bool(row["complete"]) is complete
    assert row["output_tokens"] == output_tokens


# --- semantic cache ---------------------------------------------------------------------------


def ask(
    client: TestClient, body: dict[str, Any], *, key: str = KEY, path: str = PLAIN_PATH
) -> httpx.Response:
    return client.post(path, json=body, headers={"x-goog-api-key": key})


QUESTION = {
    "systemInstruction": {"parts": [{"text": "Be brief."}]},
    "contents": [{"role": "user", "parts": [{"text": "What is 2 + 2?"}]}],
}


def test_second_identical_request_is_a_hit_byte_for_byte(tmp_path: Path) -> None:
    body = fixture_bytes("response_plain.json")
    seen: list[httpx.Request] = []
    with client_for(json_handler(body, seen), tmp_path / "pcg.db", semantic_cache=True) as client:
        first = ask(client, QUESTION)
        second = ask(client, QUESTION)
        other_tenant = ask(client, QUESTION, key="another-key")
        other_model = ask(client, QUESTION, path="/v1beta/models/gemini-other:generateContent")

    assert first.headers["x-pcg-semantic"] == "miss"
    assert second.headers["x-pcg-semantic"] == "hit" and second.content == body
    assert other_tenant.headers["x-pcg-semantic"] == "miss"
    assert other_model.headers["x-pcg-semantic"] == "miss"
    assert len(seen) == 3


def test_stream_hit_is_one_sse_event_with_the_stored_body(tmp_path: Path) -> None:
    body = fixture_bytes("response_plain.json")
    with client_for(json_handler(body), tmp_path / "pcg.db", semantic_cache=True) as client:
        ask(client, QUESTION)
        response = ask(
            client, QUESTION, path="/v1beta/models/gemini-test:streamGenerateContent?alt=sse"
        )

    assert response.headers["x-pcg-semantic"] == "hit"
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.content.startswith(b"data: ") and response.content.endswith(b"\r\n\r\n")
    assert json.loads(response.content[6:]) == json.loads(body)


@pytest.mark.parametrize(
    ("extra", "path"),
    [
        ({"cachedContent": "cachedContents/abc"}, PLAIN_PATH),
        ({}, "/v1beta/models/gemini-test:streamGenerateContent"),
    ],
)
def test_explicit_cache_and_json_array_streams_are_ineligible(
    tmp_path: Path, extra: dict[str, Any], path: str
) -> None:
    handler = (
        stream_handler(fixture_bytes("stream_array.json"))
        if "stream" in path
        else json_handler(fixture_bytes("response_plain.json"))
    )
    with client_for(handler, tmp_path / "pcg.db", semantic_cache=True) as client:
        response = ask(client, {**QUESTION, **extra}, path=path)
    assert response.headers["x-pcg-semantic"] == "ineligible"


@pytest.mark.parametrize(
    "name", ["response_function_call.json", "response_safety.json", "response_blocked.json"]
)
def test_non_text_answers_are_never_cached(tmp_path: Path, name: str) -> None:
    seen: list[httpx.Request] = []
    handler = json_handler(fixture_bytes(name), seen)
    with client_for(handler, tmp_path / "pcg.db", semantic_cache=True) as client:
        ask(client, QUESTION)
        second = ask(client, QUESTION)
    assert second.headers["x-pcg-semantic"] == "miss" and len(seen) == 2


def test_key_is_absent_from_db_logs_and_fixtures(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # SECURITY.md per-gate checklist, x-goog-api-key style (G6): plain and streamed requests,
    # full log mode and the semantic cache on, so every table that can hold content is written.
    caplog.set_level(logging.DEBUG)
    db = tmp_path / "pcg.db"

    def handler(request: httpx.Request) -> httpx.Response:
        if "stream" in request.url.path:
            return stream_handler(fixture_bytes("stream_plain.sse"))(request)  # type: ignore[no-any-return]
        return httpx.Response(
            200,
            content=fixture_bytes("response_plain.json"),
            headers={"content-type": "application/json"},
        )

    with client_for(handler, db, log_mode="full", semantic_cache=True) as client:
        for path in (PLAIN_PATH, PLAIN_PATH, STREAM_PATH):
            response = client.post(path, content=fixture_bytes("request_plain.json"), headers=AUTH)
            assert response.status_code == 200

    assert len(rows_at(db)) == 3
    assert KEY.encode() not in db.read_bytes()
    assert KEY not in caplog.text
    assert not [p for p in FIXTURES.iterdir() if KEY.encode() in p.read_bytes()]
