"""Per-upstream api_prefix (ADR-041): fronting Gemini's OpenAI-compatible API and similar."""

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from pcg.config import Settings, UpstreamConfig
from pcg.gateway import create_app
from pcg.wire import upstream_url

pytestmark = pytest.mark.proxy
GOOGLE = "https://generativelanguage.googleapis.com"


@pytest.mark.parametrize(
    ("base", "path", "version", "prefix", "expected"),
    [
        (GOOGLE, "/v1/chat/completions", "/v1", None, f"{GOOGLE}/v1/chat/completions"),
        (
            GOOGLE + "/",
            "/v1/chat/completions",
            "/v1",
            "/v1beta/openai",
            f"{GOOGLE}/v1beta/openai/chat/completions",
        ),
        (
            "https://h.example.invalid/api/v1",
            "/v1/responses",
            "/v1",
            "",
            "https://h.example.invalid/api/v1/responses",
        ),
        (
            GOOGLE,
            "/v1beta/models/m:generateContent",
            "/v1beta",
            "/v1",
            f"{GOOGLE}/v1/models/m:generateContent",
        ),
    ],
)
def test_upstream_url(
    base: str, path: str, version: str, prefix: str | None, expected: str
) -> None:
    assert upstream_url(base, path, version, prefix) == expected


@pytest.mark.parametrize("prefix", ["/v1beta/openai", "/v1beta/openai/", "", "/"])
def test_api_prefix_accepts_plain_paths(prefix: str) -> None:
    config = UpstreamConfig(
        wire_format="openai-chat",  # type: ignore[arg-type]
        base_url=GOOGLE,
        auth_style="bearer",  # type: ignore[arg-type]
        api_prefix=prefix,
    )
    assert config.api_prefix == prefix.rstrip("/")


@pytest.mark.parametrize(
    "prefix",
    ["v1", "/v1/../admin", "/./v1", "//evil.example/v1", "/v1?x=1", "/v1#f", "/v 1", "/v1@h"],
)
def test_api_prefix_refuses_anything_but_plain_segments(prefix: str) -> None:
    with pytest.raises(ValidationError, match="api_prefix"):
        UpstreamConfig(
            wire_format="openai-chat",  # type: ignore[arg-type]
            base_url=GOOGLE,
            auth_style="bearer",  # type: ignore[arg-type]
            api_prefix=prefix,
        )


def _client(seen: list[httpx.Request], upstreams: dict[str, dict[str, str]]) -> TestClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = (
            b'{"id":"x","object":"chat.completion","model":"m","choices":[{"index":0,'
            b'"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],'
            b'"usage":{"prompt_tokens":5,"completion_tokens":1,"total_tokens":6}}'
        )
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    settings = Settings(_env_file=None, upstreams=upstreams)  # type: ignore[call-arg, arg-type]
    return TestClient(create_app(settings, transport=httpx.MockTransport(handler)))


def test_gateway_fronts_gemini_openai_compatible_api() -> None:
    seen: list[httpx.Request] = []
    upstreams = {
        "gemini-oai": {
            "wire_format": "openai-chat",
            "base_url": GOOGLE,
            "auth_style": "bearer",
            "api_prefix": "/v1beta/openai",
        }
    }
    with _client(seen, upstreams) as client:
        response = client.post(
            "/u/gemini-oai/v1/chat/completions",
            headers={"authorization": "Bearer k-sentinel"},
            content=b'{"model":"gemini-3.5-flash-lite","messages":[{"role":"user","content":"Hi"}]}',
        )
    assert response.status_code == 200
    assert str(seen[0].url) == f"{GOOGLE}/v1beta/openai/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer k-sentinel"


def test_without_api_prefix_the_path_is_unchanged() -> None:
    seen: list[httpx.Request] = []
    upstreams = {
        "oai": {
            "wire_format": "openai-chat",
            "base_url": "https://oai.example.invalid",
            "auth_style": "bearer",
        }
    }
    with _client(seen, upstreams) as client:
        client.post(
            "/u/oai/v1/chat/completions",
            headers={"authorization": "Bearer k"},
            content=b'{"model":"m","messages":[{"role":"user","content":"Hi"}]}',
        )
    assert str(seen[0].url) == "https://oai.example.invalid/v1/chat/completions"
