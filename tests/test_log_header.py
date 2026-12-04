"""Per-request log mode, ``x-pcg-log`` (M4.6, REQ-GW-05, ADR-023)."""

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from pcg.gateway import create_app
from pcg.records import request_log_mode
from tests.test_diagnose import (
    PROMPT_MARKER,
    gateway_body,
    gateway_events,
    gateway_settings,
    miss_handler,
)
from tests.test_semantic_gateway import (  # noqa: F401 (make_client is a fixture)
    app_entries,
    ask,
    is_hit,
    make_client,
    messages_body,
    rows,
)


@pytest.mark.parametrize(
    ("server", "header", "expected"),
    [
        ("hash", None, "hash"),
        ("full", "", "full"),
        ("full", "hash", "hash"),
        ("full", "off", "off"),
        ("hash", "full", "hash"),  # never raised above the server mode
        ("off", "full", "off"),
        ("hash", " OFF ", "off"),
        ("full", "verbose", "off"),  # unknown value: keep the least
    ],
)
def test_request_log_mode(server: str, header: str | None, expected: str) -> None:
    assert request_log_mode(server, header) == expected


def send_dated_pair(tmp_path: Path, server_mode: str, header: str | None) -> tuple[Path, Any]:
    db_path = tmp_path / "log.db"
    app = create_app(
        gateway_settings(server_mode),
        transport=httpx.MockTransport(miss_handler),
        db_url=f"sqlite:///{db_path.as_posix()}",
    )
    extra = {} if header is None else {"x-pcg-log": header}
    with TestClient(app) as client:
        for date in ("2026-12-03", "2026-12-04"):
            response = client.post(
                "/v1/messages",
                content=gateway_body(date),
                headers={"x-api-key": "k", "x-pcg-session": "s", **extra},
            )
            assert response.status_code == 200
    return db_path, app.state.segment_texts


@pytest.mark.parametrize("header", ["hash", "off"])
def test_header_below_full_keeps_no_text(tmp_path: Path, header: str) -> None:
    db_path, text_cache = send_dated_pair(tmp_path, "full", header)
    assert len(text_cache) == 0  # nothing held in memory either
    events = gateway_events(db_path)
    assert [e["diagnosis"] for e in events] == ["VOLATILE_VALUE"]
    assert events[0]["diff_excerpt"] is None
    assert PROMPT_MARKER.encode() not in db_path.read_bytes()


def test_header_full_cannot_raise_a_hash_server(tmp_path: Path) -> None:
    db_path, text_cache = send_dated_pair(tmp_path, "hash", "full")
    assert text_cache is None
    assert gateway_events(db_path)[0]["diff_excerpt"] is None


def test_full_server_without_a_header_still_keeps_the_excerpt(tmp_path: Path) -> None:
    db_path, _ = send_dated_pair(tmp_path, "full", None)
    assert isinstance(gateway_events(db_path)[0]["diff_excerpt"], str)


@pytest.mark.semantic
def test_records_carry_the_request_log_mode(make_client: Any) -> None:
    client, _, _, db = make_client(log_mode="full")
    ask(client, messages_body("One"))
    ask(client, messages_body("Two"), headers={"x-pcg-log": "hash"})
    ask(client, messages_body("Three"), headers={"x-pcg-log": "off"})
    assert [row["log_mode"] for row in rows(db)] == ["full", "hash", "off"]


@pytest.mark.semantic
def test_log_off_skips_the_semantic_cache(make_client: Any) -> None:
    client, upstream, embedder, db = make_client()
    off = {"x-pcg-log": "off"}
    ask(client, messages_body(), headers=off)
    assert app_entries(db) == 0 and embedder.calls == 0  # no body stored, nothing embedded
    ask(client, messages_body())  # writes an entry
    assert not is_hit(ask(client, messages_body(), headers=off))  # and off never reads it
    assert is_hit(ask(client, messages_body(), headers={"x-pcg-log": "hash"}))
    assert upstream.calls == 3
