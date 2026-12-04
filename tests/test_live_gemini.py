"""Live checks of the gemini wire format against the real Gemini API
(``pytest -m gemini_live --gemini-live``, M5.5).

They make a handful of small paid requests. They need ``PCG_GEMINI_API_KEY`` in the
environment (a repo secret in ``integration.yml``); the key is only ever sent to Google as
the client's ``x-goog-api-key`` header and is never printed or written anywhere.
"""

import json
import os
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select

from pcg.config import Settings
from pcg.gateway import create_app
from pcg.store import requests, segments
from pcg.stream_tee import parse_gemini_stream
from pcg.vectorstore import InMemoryVectorStore
from tests.test_semantic_gateway import DIM, WordsEmbedder

pytestmark = pytest.mark.gemini_live

BASE_URL = "https://generativelanguage.googleapis.com"
# Low cost, implicit caching on, 4,096-token minimum (Gemini 3 and later).
MODEL = "gemini-3.5-flash-lite"
SALT = "l" * 32
PLAIN = f"/v1beta/models/{MODEL}:generateContent"
STREAM = f"/v1beta/models/{MODEL}:streamGenerateContent?alt=sse"


@pytest.fixture(scope="module")
def api_key() -> str:
    key = os.environ.get("PCG_GEMINI_API_KEY", "")
    if not key:
        pytest.fail("PCG_GEMINI_API_KEY is not set; live checks need a real key")
    return key


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "pcg-gemini-live.db"


def make_client(db_path: Path, **overrides: Any) -> TestClient:
    semantic = bool(overrides.get("semantic_cache"))
    settings = Settings(
        _env_file=None,
        upstreams={
            "gem": {"wire_format": "gemini", "base_url": BASE_URL, "auth_style": "x-goog-api-key"}
        },
        default_upstream="gem",
        tenant_hash_salt=SALT,
        **overrides,
    )
    app = create_app(
        settings,
        db_url=f"sqlite:///{db_path.as_posix()}",
        embedder=WordsEmbedder() if semantic else None,
        vector_store=InMemoryVectorStore(DIM) if semantic else None,
    )
    return TestClient(app)


@pytest.fixture
def client(db_path: Path) -> Iterator[TestClient]:
    with make_client(db_path) as test_client:
        yield test_client


def rows(db_path: Path, table: Any = requests) -> list[dict[str, Any]]:
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(table)).mappings()]
    finally:
        engine.dispose()


def ask(question: str, *, system: str = "Answer in at most five words.") -> dict[str, Any]:
    return {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": question}]}],
        "generationConfig": {"maxOutputTokens": 256, "temperature": 0},
    }


def test_plain_request_passes_through_and_is_recorded(
    client: TestClient, api_key: str, db_path: Path
) -> None:
    response = client.post(PLAIN, json=ask("Say hello."), headers={"x-goog-api-key": api_key})

    assert response.status_code == 200, response.text[:300]
    body = response.json()
    assert body["candidates"][0]["finishReason"] == "STOP"
    usage = body["usageMetadata"]
    (row,) = rows(db_path)
    assert (row["wire_format"], row["model"], row["upstream_status"]) == ("gemini", MODEL, 200)
    cached = usage.get("cachedContentTokenCount", 0)
    assert row["cache_read_tokens"] == cached
    assert row["input_tokens"] == usage["promptTokenCount"] - cached
    expected_output = usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)
    assert row["output_tokens"] == expected_output
    assert [(s["kind"], s["role"]) for s in rows(db_path, segments)] == [
        ("system", "system"),
        ("message", "user"),
    ]


def test_sse_stream_is_recorded_complete_with_usage(
    client: TestClient, api_key: str, db_path: Path
) -> None:
    response = client.post(STREAM, json=ask("Count to three."), headers={"x-goog-api-key": api_key})

    assert response.status_code == 200, response.text[:300]
    assert response.headers["content-type"].startswith("text/event-stream")
    raw = response.content
    assert raw.startswith(b"data: ") and b"[DONE]" not in raw
    summary = parse_gemini_stream(raw)
    assert summary.complete and summary.stop_reason == "STOP"
    (row,) = rows(db_path)
    assert row["stream"] and row["complete"] and not row["truncated"]
    assert summary.usage is not None
    assert row["output_tokens"] == summary.usage.output_tokens > 0


def test_json_array_stream_without_alt(client: TestClient, api_key: str, db_path: Path) -> None:
    response = client.post(
        f"/v1beta/models/{MODEL}:streamGenerateContent",
        json=ask("Say hi."),
        headers={"x-goog-api-key": api_key},
    )
    assert response.status_code == 200, response.text[:300]
    assert isinstance(json.loads(response.content), list)
    (row,) = rows(db_path)
    assert row["complete"] and row["output_tokens"]


def test_snake_case_body_is_accepted_and_segmented(
    client: TestClient, api_key: str, db_path: Path
) -> None:
    body = {
        "system_instruction": {"parts": [{"text": "Answer in French, briefly."}]},
        "contents": [{"role": "user", "parts": [{"text": "Say hello."}]}],
        "generation_config": {"max_output_tokens": 256},
    }
    response = client.post(PLAIN, json=body, headers={"x-goog-api-key": api_key})
    assert response.status_code == 200, response.text[:300]
    assert [s["kind"] for s in rows(db_path, segments)] == ["system", "message"]


def test_implicit_cache_reads_are_recorded(client: TestClient, api_key: str, db_path: Path) -> None:
    # ~11k tokens, well over the 4,096 minimum; the nonce makes the first call a clean miss.
    filler = " ".join(f"Line {i}: the quick brown fox jumps over the lazy dog." for i in range(700))
    body = ask(f"{uuid.uuid4()}\n{filler}\nReply with OK.")
    reads: list[int] = []
    for _ in range(4):  # implicit caching is best effort; allow a few tries
        response = client.post(PLAIN, json=body, headers={"x-goog-api-key": api_key})
        assert response.status_code == 200, response.text[:300]
        usage = response.json()["usageMetadata"]
        reads.append(usage.get("cachedContentTokenCount", 0))
        if reads[-1]:
            break
        time.sleep(2)

    recorded = sorted(rows(db_path), key=lambda row: row["created_at"])
    assert [row["cache_read_tokens"] for row in recorded] == reads
    assert reads[-1] > 0, f"no implicit cache hit after {len(reads)} calls"
    last = recorded[-1]
    assert last["input_tokens"] + last["cache_read_tokens"] == usage["promptTokenCount"]


def test_semantic_cache_hit_and_sse_replay(db_path: Path, api_key: str) -> None:
    question = ask(f"What is the capital of France? ({uuid.uuid4().hex[:8]})")
    with make_client(db_path, semantic_cache=True) as client:
        first = client.post(PLAIN, json=question, headers={"x-goog-api-key": api_key})
        second = client.post(PLAIN, json=question, headers={"x-goog-api-key": api_key})
        streamed = client.post(STREAM, json=question, headers={"x-goog-api-key": api_key})

    assert first.status_code == 200, first.text[:300]
    assert first.headers["x-pcg-semantic"] == "miss"
    # A real answer has text parts with thoughtSignature; they are still eligible.
    assert second.headers["x-pcg-semantic"] == "hit", second.headers.get("x-pcg-semantic")
    assert second.content == first.content
    assert streamed.headers["x-pcg-semantic"] == "hit"
    summary = parse_gemini_stream(streamed.content)
    assert summary.complete and summary.stop_reason == "STOP"
    assert json.loads(streamed.content[6:]) == first.json()
