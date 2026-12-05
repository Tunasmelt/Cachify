"""Admin read API, gateway response headers and the generated API.md (M5.1)."""

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select, update

from pcg.apidoc import main as apidoc_main
from pcg.gateway import create_app
from pcg.observe import CursorError, decode_cursor, encode_cursor
from pcg.store import bust_events, requests, semantic_responses
from tests.test_diagnose import (
    PROMPT_MARKER,
    gateway_body,
    gateway_settings,
    miss_handler,
)
from tests.test_semantic_gateway import (  # noqa: F401 (make_client is a fixture)
    KEY_B,
    ask,
    is_hit,
    make_client,
    messages_body,
    rows,
)

pytestmark = pytest.mark.admin

TOKEN = "admin-token-for-tests-0123456789"
AUTH = {"authorization": f"Bearer {TOKEN}"}
READ_ROUTES = ["/pcg/requests", "/pcg/requests/x", "/pcg/busts", "/pcg/metrics"]


def get(client: TestClient, path: str, **params: Any) -> httpx.Response:
    return client.get(path, params=params, headers=AUTH)


# --- auth ------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", READ_ROUTES)
def test_read_routes_need_the_admin_token(make_client: Any, path: str) -> None:
    client = make_client(admin_token=TOKEN)[0]
    for headers in ({}, {"authorization": "Bearer wrong-token-0123456789"}, {"x-api-key": TOKEN}):
        response = client.get(path, headers=headers)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        assert response.json() == {"error": "unauthorized"}


@pytest.mark.parametrize("path", READ_ROUTES)
def test_read_routes_are_disabled_without_a_token(make_client: Any, path: str) -> None:
    client = make_client()[0]
    assert client.get(path, headers=AUTH).status_code == 503


def test_the_token_is_checked_before_parameters(make_client: Any) -> None:
    client = make_client(admin_token=TOKEN)[0]
    assert client.get("/pcg/requests", params={"limit": 0}).status_code == 401
    response = get(client, "/pcg/requests", limit=0)
    assert response.status_code == 422
    assert response.json()["error"] == "invalid request"


def test_read_routes_without_request_records_are_a_conflict(make_client: Any) -> None:
    client = make_client(admin_token=TOKEN, tenant_hash_salt=None, semantic_cache=False)[0]
    for path in READ_ROUTES:
        assert get(client, path).status_code == 409


# --- response headers ------------------------------------------------------------------------


def test_semantic_header_values_and_request_ids(make_client: Any) -> None:
    client, _, _, db = make_client()
    sent = [
        ask(client, messages_body()),
        ask(client, messages_body()),
        ask(client, messages_body(), headers={"x-pcg-cache": "bypass"}),
        ask(client, messages_body(), headers={"x-pcg-log": "off"}),
        ask(client, messages_body(), headers={"x-pcg-tags": "not ok"}),
        ask(client, messages_body(temperature=1.5)),
    ]
    assert [r.headers["x-pcg-semantic"] for r in sent] == [
        "miss",
        "hit",
        "bypass",
        "bypass",
        "ineligible",
        "ineligible",
    ]
    ids = [r.headers["x-pcg-request-id"] for r in sent]
    assert len(set(ids)) == len(ids)
    recorded = {row["id"]: row["semantic"] for row in rows(db)}
    assert [recorded[request_id] for request_id in ids] == [
        r.headers["x-pcg-semantic"] for r in sent
    ]


def test_no_semantic_header_when_the_cache_is_off(make_client: Any) -> None:
    client, _, _, db = make_client(semantic_cache=False)
    response = ask(client, messages_body())
    assert "x-pcg-semantic" not in response.headers
    assert rows(db)[0]["id"] == response.headers["x-pcg-request-id"]
    assert rows(db)[0]["semantic"] is None


@pytest.mark.parametrize("stream", [False, True])
def test_upstream_errors_carry_the_headers(make_client: Any, stream: bool) -> None:
    client = make_client(b'{"type":"error"}', status=529)[0]
    response = ask(client, messages_body(stream=stream))
    assert response.status_code == 529
    assert response.headers["x-pcg-semantic"] == "miss"
    assert "x-pcg-request-id" in response.headers


def test_no_request_id_without_records(make_client: Any) -> None:
    client = make_client(tenant_hash_salt=None, semantic_cache=False)[0]
    assert "x-pcg-request-id" not in ask(client, messages_body()).headers


# --- /pcg/requests ---------------------------------------------------------------------------


def test_requests_are_paged_newest_first_without_gaps(make_client: Any) -> None:
    client = make_client(admin_token=TOKEN)[0]
    sent = [
        ask(client, messages_body(f"Question number {n}")).headers["x-pcg-request-id"]
        for n in range(5)
    ]
    seen: list[str] = []
    cursor = None
    for _ in range(5):
        params: dict[str, Any] = {"limit": 2}
        if cursor is not None:
            params["cursor"] = cursor
        page = get(client, "/pcg/requests", **params).json()
        seen += [item["id"] for item in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == list(reversed(sent))


def test_request_filters(make_client: Any) -> None:
    client = make_client(admin_token=TOKEN)[0]
    ask(client, messages_body(), headers={"x-pcg-session": "s1"})
    hit = ask(client, messages_body(), headers={"x-pcg-session": "s2"})
    ask(client, messages_body(), key=KEY_B)

    def ids(**params: Any) -> list[str]:
        return [item["id"] for item in get(client, "/pcg/requests", **params).json()["items"]]

    assert ids(semantic="hit") == [hit.headers["x-pcg-request-id"]]
    assert ids(session="s2") == [hit.headers["x-pcg-request-id"]]
    assert len(ids(semantic="miss")) == 2
    tenant = get(client, "/pcg/requests").json()["items"][0]["tenant_hash"]
    assert len(ids(tenant=tenant)) == 1
    assert ids(since="2999-01-01T00:00:00") == []
    assert len(ids(since="1h")) == 3


@pytest.mark.parametrize(
    "params", [{"cursor": "not-a-cursor"}, {"since": "yesterday"}, {"limit": 201}]
)
def test_invalid_request_parameters(make_client: Any, params: dict[str, Any]) -> None:
    client = make_client(admin_token=TOKEN)[0]
    response = get(client, "/pcg/requests", **params)
    assert response.status_code == 422
    assert response.json()["error"] == "invalid request"


def test_cursor_round_trip_and_garbage() -> None:
    assert decode_cursor(encode_cursor(("2026-12-04T00:00:00+00:00", "abc"))) == (
        "2026-12-04T00:00:00+00:00",
        "abc",
    )
    for raw in ("!!!", encode_cursor(("a", "b"))[:-3], "WzEsMl0"):  # last: [1,2]
        with pytest.raises(CursorError):
            decode_cursor(raw)


# --- /pcg/requests/{id} ----------------------------------------------------------------------


def test_hit_detail_shows_what_was_saved_and_the_fingerprint(make_client: Any) -> None:
    client, _, _, db = make_client(admin_token=TOKEN)
    ask(client, messages_body())
    hit = ask(client, messages_body())
    detail = get(client, f"/pcg/requests/{hit.headers['x-pcg-request-id']}").json()
    # response_plain.json: input 20, cache write 10, cache read 5, output 2
    assert detail["semantic"] == "hit"
    assert detail["saved_input_tokens"] == 35 and detail["saved_output_tokens"] == 2
    assert detail["input_tokens"] is None and detail["upstream_status"] is None
    engine = create_engine(f"sqlite:///{db.as_posix()}")
    try:
        with engine.connect() as connection:
            entry = connection.execute(select(semantic_responses)).mappings().one()
    finally:
        engine.dispose()
    assert detail["semantic_entry_id"] == entry["id"]
    assert detail["fingerprint"] == entry["fingerprint"]
    deleted = client.post(
        "/pcg/cache/invalidate", json={"fingerprint": detail["fingerprint"]}, headers=AUTH
    )
    assert deleted.json() == {"deleted": 1}


def test_detail_has_segment_hashes_and_never_text(make_client: Any) -> None:
    client = make_client(admin_token=TOKEN)[0]
    sent = ask(client, messages_body("A very particular question"))
    response = get(client, f"/pcg/requests/{sent.headers['x-pcg-request-id']}")
    detail = response.json()
    assert [segment["kind"] for segment in detail["segments"]]
    assert all(len(segment["canon_hash"]) == 64 for segment in detail["segments"])
    assert detail["fingerprint"] and detail["busts"] == []
    assert "very particular" not in response.text and "Be brief" not in response.text


def test_unknown_request_is_not_found(make_client: Any) -> None:
    client = make_client(admin_token=TOKEN)[0]
    response = get(client, "/pcg/requests/nope")
    assert response.status_code == 404
    assert response.json() == {"error": "no such request"}


# --- /pcg/busts ------------------------------------------------------------------------------


def bust_client(tmp_path: Path, log_mode: str) -> tuple[TestClient, Path]:
    db_path = tmp_path / f"busts-{log_mode}.db"
    settings = gateway_settings(log_mode).model_copy(update={"admin_token": SecretStr(TOKEN)})
    app = create_app(
        settings,
        transport=httpx.MockTransport(miss_handler),
        db_url=f"sqlite:///{db_path.as_posix()}",
    )
    client = TestClient(app)
    client.__enter__()
    for date in ("2026-12-03", "2026-12-04"):
        client.post(
            "/v1/messages",
            content=gateway_body(date),
            headers={"x-api-key": "k", "x-pcg-session": "s"},
        )
    return client, db_path


def test_busts_list_and_detail_in_full_mode(tmp_path: Path) -> None:
    client, _ = bust_client(tmp_path, "full")
    try:
        page = get(client, "/pcg/busts").json()
        (bust,) = page["items"]
        assert bust["diagnosis"] == "VOLATILE_VALUE" and bust["session_id"] == "s"
        assert bust["log_mode"] == "full"
        assert "2026-12-04" in bust["diff_excerpt"]
        assert page["next_cursor"] is None
        detail = get(client, f"/pcg/requests/{bust['request_id']}").json()
        assert detail["classification"] == "BUST"
        assert [b["id"] for b in detail["busts"]] == [bust["id"]]
        assert get(client, "/pcg/busts", diagnosis="MODEL_CHANGE").json()["items"] == []
        assert get(client, "/pcg/busts", session="other").json()["items"] == []
    finally:
        client.__exit__(None, None, None)


def test_expired_and_hash_mode_excerpts_are_not_returned(tmp_path: Path) -> None:
    client, db_path = bust_client(tmp_path, "full")
    try:
        engine = create_engine(f"sqlite:///{db_path.as_posix()}")
        with engine.begin() as connection:
            connection.execute(update(bust_events).values(expires_at="2000-01-01T00:00:00+00:00"))
        engine.dispose()
        response = get(client, "/pcg/busts")
        assert response.json()["items"][0]["diff_excerpt"] is None
        assert PROMPT_MARKER not in response.text
    finally:
        client.__exit__(None, None, None)
    client, _ = bust_client(tmp_path, "hash")
    try:
        response = get(client, "/pcg/busts")
        assert response.json()["items"][0]["diff_excerpt"] is None
        assert PROMPT_MARKER not in response.text
    finally:
        client.__exit__(None, None, None)


# --- /pcg/metrics ----------------------------------------------------------------------------


def test_metrics(make_client: Any) -> None:
    client = make_client(admin_token=TOKEN)[0]
    ask(client, messages_body())  # miss: reaches the provider
    ask(client, messages_body())  # hit
    ask(client, messages_body(), headers={"x-pcg-cache": "bypass"})  # reaches the provider
    ask(client, messages_body(temperature=1.5))  # ineligible, reaches the provider
    metrics = get(client, "/pcg/metrics").json()
    assert metrics["requests"] == 4
    assert metrics["provider_cache"] == {
        "prompt_tokens": 3 * 35,
        "cache_read_tokens": 3 * 5,
        "cache_write_tokens": 3 * 10,
        "hit_ratio": pytest.approx(5 / 35),
    }
    semantic = metrics["semantic_cache"]
    assert (semantic["lookups"], semantic["hits"], semantic["misses"]) == (2, 1, 1)
    assert (semantic["bypassed"], semantic["ineligible"], semantic["upstream_failed"]) == (1, 1, 0)
    assert semantic["hit_ratio"] == 0.5
    assert (semantic["saved_input_tokens"], semantic["saved_output_tokens"]) == (35, 2)
    assert metrics["savings"] is None
    priced = get(
        client,
        "/pcg/metrics",
        input_usd_per_mtok=3,
        cache_read_usd_per_mtok=0.3,
        output_usd_per_mtok=15,
    ).json()["savings"]
    assert priced["provider_cache_usd"] == pytest.approx(15 * 2.7 / 1e6)
    assert priced["semantic_cache_usd"] == pytest.approx((35 * 3 + 2 * 15) / 1e6)
    assert priced["total_usd"] == pytest.approx(
        priced["provider_cache_usd"] + priced["semantic_cache_usd"]
    )


def test_rejected_calls_are_not_semantic_lookups(make_client: Any) -> None:
    # SAVINGS.md finding 4 (ADR-037): a question the provider rejected twice, then answered, is
    # one lookup and one miss, not three.
    client, upstream, _, _ = make_client(admin_token=TOKEN)
    answer = upstream.body
    upstream.body = b'{"type":"error","error":{"type":"overloaded_error"}}'
    for status in (429, 503):
        upstream.status = status
        assert ask(client, messages_body()).headers["x-pcg-semantic"] == "miss"
    upstream.status, upstream.body = 200, answer
    assert ask(client, messages_body()).headers["x-pcg-semantic"] == "miss"
    assert is_hit(ask(client, messages_body()))

    semantic = get(client, "/pcg/metrics").json()["semantic_cache"]
    assert (semantic["lookups"], semantic["hits"], semantic["misses"]) == (2, 1, 1)
    assert semantic["upstream_failed"] == 2
    assert semantic["hit_ratio"] == 0.5


def test_a_call_with_no_answer_is_not_a_semantic_lookup(make_client: Any) -> None:
    client, _, _, db = make_client(admin_token=TOKEN)
    ask(client, messages_body())
    engine = create_engine(f"sqlite:///{db.as_posix()}")
    try:
        with engine.begin() as connection:  # as recorded when the provider never answered
            connection.execute(update(requests).values(upstream_status=None))
    finally:
        engine.dispose()

    semantic = get(client, "/pcg/metrics").json()["semantic_cache"]
    assert (semantic["lookups"], semantic["misses"], semantic["upstream_failed"]) == (0, 0, 1)
    assert semantic["hit_ratio"] is None


def test_metrics_need_all_three_prices(make_client: Any) -> None:
    client = make_client(admin_token=TOKEN)[0]
    response = get(client, "/pcg/metrics", input_usd_per_mtok=3)
    assert response.status_code == 422


def test_metrics_scope_by_time_and_tenant_and_busts(tmp_path: Path, make_client: Any) -> None:
    client = make_client(admin_token=TOKEN)[0]
    ask(client, messages_body())
    empty = get(client, "/pcg/metrics", since="2999-01-01").json()
    assert empty["requests"] == 0 and empty["provider_cache"]["hit_ratio"] is None
    assert get(client, "/pcg/metrics", tenant="nobody").json()["requests"] == 0
    busts_client, _ = bust_client(tmp_path, "hash")
    try:
        busts = get(busts_client, "/pcg/metrics").json()["busts"]
        assert busts["count"] == 1 and busts["by_diagnosis"] == {"VOLATILE_VALUE": 1}
        assert busts["est_tokens_lost"] > 0
    finally:
        busts_client.__exit__(None, None, None)


# --- generated docs --------------------------------------------------------------------------


def test_api_md_admin_section_is_generated_and_current() -> None:
    assert apidoc_main(["--check"]) == 0
