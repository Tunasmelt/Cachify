"""Semantic cache expiry cleanup and the invalidation admin API (M4.5, gate G4)."""

import asyncio
import contextlib
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, select

from pcg.admin import parse_tags
from pcg.fingerprint import SemanticKey
from pcg.gateway import _cleanup_loop
from pcg.semantic import SemanticCache
from pcg.store import RequestStore, semantic_responses, semantic_tags
from pcg.vectorstore import InMemoryVectorStore
from tests.test_semantic_gateway import (  # noqa: F401 (make_client is a fixture)
    DIM,
    WordsEmbedder,
    ask,
    is_hit,
    make_client,
    messages_body,
)

pytestmark = pytest.mark.semantic

TOKEN = "admin-token-for-tests-0123456789"
AUTH = {"authorization": f"Bearer {TOKEN}"}


def stored(db: Path, table: Any = semantic_responses) -> list[dict[str, Any]]:
    engine = create_engine(f"sqlite:///{db.as_posix()}")
    try:
        with engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(table)).mappings()]
    finally:
        engine.dispose()


def invalidate(client: Any, body: object, headers: dict[str, str] | None = None) -> Any:
    return client.post(
        "/pcg/cache/invalidate", json=body, headers=AUTH if headers is None else headers
    )


# --- auth and validation ---------------------------------------------------------------------


def test_health_needs_no_token(make_client: Any) -> None:
    client = make_client()[0]
    assert client.get("/pcg/health").json() == {"status": "ok"}


@pytest.mark.parametrize("token", [None, "short"])
def test_admin_api_is_disabled_without_a_strong_token(make_client: Any, token: Any) -> None:
    client = make_client(admin_token=token)[0]
    response = invalidate(client, {"tags": ["a"]}, headers={"authorization": "Bearer short"})
    assert response.status_code == 503


@pytest.mark.parametrize(
    "headers",
    [{}, {"authorization": "Bearer wrong-token-0123456789"}, {"authorization": TOKEN}],
)
def test_invalidation_requires_the_admin_token(make_client: Any, headers: dict[str, str]) -> None:
    client, _, _, db = make_client(admin_token=TOKEN)
    ask(client, messages_body())
    response = invalidate(client, {"tags": ["a"]}, headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert len(stored(db)) == 1


def test_provider_keys_are_not_admin_tokens(make_client: Any) -> None:
    client = make_client(admin_token=TOKEN)[0]
    response = invalidate(client, {"tags": ["a"]}, headers={"x-api-key": TOKEN})
    assert response.status_code == 401


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"fingerprint": "not-hex"},
        {"tags": ["bad tag"]},
        {"ids": ["not-a-uuid"]},
        {"tags": ["a"], "scope": "x"},
    ],
)
def test_invalid_invalidation_bodies_are_rejected(make_client: Any, body: dict[str, Any]) -> None:
    client = make_client(admin_token=TOKEN)[0]
    response = invalidate(client, body)
    assert response.status_code == 422
    assert response.json()["error"] == "invalid request"


def test_invalidation_with_the_semantic_cache_off_is_a_conflict(make_client: Any) -> None:
    client = make_client(admin_token=TOKEN, semantic_cache=False)[0]
    assert invalidate(client, {"tags": ["a"]}).status_code == 409


# --- invalidation ----------------------------------------------------------------------------


def test_invalidate_by_fingerprint(make_client: Any) -> None:
    client, upstream, _, db = make_client(admin_token=TOKEN)
    ask(client, messages_body("What is 2 + 2?"))
    ask(client, messages_body("What is 2 + 2?", system="Other prompt."))
    target = stored(db)[0]
    response = invalidate(client, {"fingerprint": target["fingerprint"]})
    assert response.json() == {"deleted": 1}
    (remaining,) = stored(db)
    assert remaining["id"] != target["id"]
    assert client.app.state.semantic_cache.vectors.count() == 1
    assert not is_hit(ask(client, messages_body("What is 2 + 2?")))
    assert is_hit(ask(client, messages_body("What is 2 + 2?", system="Other prompt.")))
    assert upstream.calls == 3


def test_invalidate_by_tag_leaves_other_tags(make_client: Any) -> None:
    client, upstream, _, db = make_client(admin_token=TOKEN)
    ask(client, messages_body("Question one"), headers={"x-pcg-tags": "faq,pricing"})
    ask(client, messages_body("Question two"), headers={"x-pcg-tags": "faq"})
    ask(client, messages_body("Question three"))
    assert invalidate(client, {"tags": ["pricing"]}).json() == {"deleted": 1}
    assert not is_hit(ask(client, messages_body("Question one")))
    assert is_hit(ask(client, messages_body("Question two")))
    assert invalidate(client, {"tags": ["faq", "unused"]}).json() == {"deleted": 1}
    assert not is_hit(ask(client, messages_body("Question two")))
    assert is_hit(ask(client, messages_body("Question three")))


def test_invalidate_by_id_and_selectors_combine_with_and(make_client: Any) -> None:
    client, _, _, db = make_client(admin_token=TOKEN)
    ask(client, messages_body("Question one"), headers={"x-pcg-tags": "faq"})
    entry = stored(db)[0]
    other_fp = "0" * 64
    assert invalidate(client, {"ids": [entry["id"]], "fingerprint": other_fp}).json() == {
        "deleted": 0
    }
    assert invalidate(client, {"ids": [entry["id"]], "tags": ["nope"]}).json() == {"deleted": 0}
    assert invalidate(client, {"ids": [entry["id"]], "tags": ["faq"]}).json() == {"deleted": 1}
    assert stored(db) == [] and stored(db, semantic_tags) == []
    assert invalidate(client, {"ids": [entry["id"]]}).json() == {"deleted": 0}


def test_invalidation_failure_is_reported(make_client: Any) -> None:
    client, _, _, _ = make_client(admin_token=TOKEN)
    ask(client, messages_body(), headers={"x-pcg-tags": "faq"})

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("vector store down")

    client.app.state.semantic_cache.vectors.delete = broken
    assert invalidate(client, {"tags": ["faq"]}).status_code == 500
    assert is_hit(ask(client, messages_body()))  # nothing was deleted


# --- tags ------------------------------------------------------------------------------------


def test_parse_tags() -> None:
    assert parse_tags(None) == () and parse_tags(" ") == ()
    assert parse_tags("b, a ,a") == ("a", "b")
    assert parse_tags("team:x,v1.2,a_b-c") == ("a_b-c", "team:x", "v1.2")
    assert parse_tags("has space") is None
    assert parse_tags("-leading") is None
    assert parse_tags("x" * 65) is None
    assert parse_tags(",".join(f"t{i}" for i in range(17))) is None


def test_tags_are_stored_with_the_entry(make_client: Any) -> None:
    client, _, _, db = make_client()
    ask(client, messages_body(), headers={"x-pcg-tags": "pricing, faq"})
    (entry,) = stored(db)
    assert client.app.state.semantic_cache.store.semantic_tags_for(entry["id"]) == [
        "faq",
        "pricing",
    ]


def test_invalid_tags_skip_the_semantic_cache(make_client: Any) -> None:
    client, upstream, embedder, db = make_client()
    ask(client, messages_body())
    response = ask(client, messages_body(), headers={"x-pcg-tags": "not ok"})
    assert response.status_code == 200 and not is_hit(response)
    assert upstream.calls == 2 and embedder.calls == 1 and len(stored(db)) == 1


# --- expiry cleanup --------------------------------------------------------------------------


def cache_at(tmp_path: Path) -> SemanticCache:
    store = RequestStore(f"sqlite:///{(tmp_path / 'u.db').as_posix()}")
    store.migrate(quiet=True)
    return SemanticCache(WordsEmbedder(), InMemoryVectorStore(DIM), store, ttl_s=60, threshold=0.9)


def write(cache: SemanticCache, question: str, now: datetime, tags: tuple[str, ...] = ()) -> str:
    key = SemanticKey("scope", "f" * 64, "h", question)
    return cache.write(
        key, "{}", tenant_hash="t", upstream="a", wire_format="w", model="m", tags=tags, now=now
    )


def test_purge_expired_removes_bodies_vectors_and_tags(tmp_path: Path) -> None:
    cache = cache_at(tmp_path)
    now = datetime(2026, 12, 4, 12, tzinfo=UTC)
    write(cache, "old question", now - timedelta(minutes=2), tags=("faq",))
    write(cache, "edge question", now - timedelta(seconds=60))  # expires exactly now
    alive = write(cache, "new question", now)
    assert cache.purge_expired(now) == (2, 2)
    assert cache.vectors.count() == 1
    assert cache.store.find_semantic_entries(entry_ids=[alive]) == [(alive, "scope")]
    assert cache.store.find_semantic_entries(tags=["faq"]) == []
    assert cache.purge_expired(now) == (0, 0)


async def test_cleanup_loop_purges_and_survives_failures(tmp_path: Path) -> None:
    cache = cache_at(tmp_path)
    write(cache, "old question", datetime.now(UTC) - timedelta(hours=1))
    calls = 0
    real_purge = cache.purge_expired

    def flaky_purge(now: datetime | None = None) -> tuple[int, int]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("database locked")
        return real_purge(now)

    cache.purge_expired = flaky_purge  # type: ignore[method-assign]
    task = asyncio.create_task(_cleanup_loop(cache, 0.01))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if cache.vectors.count() == 0:
            break
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert calls >= 2 and cache.vectors.count() == 0


def test_cleanup_runs_on_startup(make_client: Any) -> None:
    client, _, _, db = make_client()
    ask(client, messages_body())
    cache = client.app.state.semantic_cache
    write(cache, "stale", datetime.now(UTC) - timedelta(hours=2))
    assert len(stored(db)) == 2
    client.__exit__(None, None, None)  # restart: the loop purges first thing
    client.__enter__()
    for _ in range(100):
        if len(stored(db)) == 1:
            break
        time.sleep(0.02)
    assert len(stored(db)) == 1
