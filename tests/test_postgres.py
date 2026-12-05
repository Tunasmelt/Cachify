"""The store, migrations and gateway on Postgres (M6.3, ADR-031).

``pytest -m postgres --postgres`` with ``PCG_TEST_POSTGRES_URL`` set to an empty, throwaway
database (for example ``postgresql+psycopg://pcg:...@127.0.0.1:5432/pcg_test``). Every test
drops and recreates the ``public`` schema, so never point it at a database you care about. CI
runs it against a ``postgres:19`` service container.
"""

import io
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from pcg import cli
from pcg.gateway import create_app, purge_expired_content
from pcg.replay import replay
from pcg.store import RequestStore, metadata
from pcg.vectorstore import InMemoryVectorStore
from tests.corpus.build import SCENARIOS, path_for
from tests.test_hardening import add_body, add_bust, bodies, excerpts
from tests.test_semantic_gateway import DIM, KEY_A, WordsEmbedder, make_settings

pytestmark = pytest.mark.postgres

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "anthropic"
TOKEN = "admin-token-for-postgres-tests-0123"


@pytest.fixture
def pg_url() -> Iterator[str]:
    url = os.environ.get("PCG_TEST_POSTGRES_URL", "")
    if not url.startswith("postgresql"):
        pytest.fail("PCG_TEST_POSTGRES_URL must name a throwaway Postgres database")
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("DROP SCHEMA public CASCADE"))
            connection.execute(text("CREATE SCHEMA public"))
    finally:
        engine.dispose()
    yield url


def alembic_config(url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    config.attributes["skip_logging_config"] = True
    return config


def test_migrations_match_the_models_and_downgrade_cleanly(pg_url: str) -> None:
    config = alembic_config(pg_url)
    command.upgrade(config, "head")
    engine = create_engine(pg_url)
    try:
        with engine.connect() as connection:
            assert compare_metadata(MigrationContext.configure(connection), metadata) == []
        command.downgrade(config, "base")
        with engine.connect() as connection:
            tables = connection.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            ).scalars()
            assert set(tables) == {"alembic_version"}
        command.upgrade(config, "head")
    finally:
        engine.dispose()


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
def test_bust_corpus_replays_identically_on_postgres(pg_url: str, scenario: Any) -> None:
    # Lineage, divergence, classification and diagnosis all read the store: same outcomes.
    with replay(path_for(scenario), db_url=pg_url) as result:
        assert result.mismatches == ()
        assert result.checked == len(result.request_ids)


def test_gateway_records_admin_api_and_semantic_cache(pg_url: str) -> None:
    plain = FIXTURES.joinpath("response_plain.json").read_bytes()
    stream = FIXTURES.joinpath("stream_plain.sse").read_bytes()

    def upstream(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("stream"):
            return httpx.Response(
                200, content=stream, headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, content=plain, headers={"content-type": "application/json"})

    app = create_app(
        make_settings(admin_token=TOKEN),
        transport=httpx.MockTransport(upstream),
        db_url=pg_url,
        embedder=WordsEmbedder(),
        vector_store=InMemoryVectorStore(DIM),
    )
    body = {
        "model": "claude-test",
        "max_tokens": 64,
        "system": "Be brief.",
        "messages": [{"role": "user", "content": "What is the capital of France?"}],
    }
    headers = {"x-api-key": KEY_A, "x-pcg-session": "pg"}
    admin = {"authorization": f"Bearer {TOKEN}"}
    with TestClient(app) as client:
        first = client.post("/v1/messages", json=body, headers=headers)
        second = client.post("/v1/messages", json=body, headers=headers)
        other = {**body, "messages": [{"role": "user", "content": "Name a prime number."}]}
        streamed = client.post("/v1/messages", json={**other, "stream": True}, headers=headers)
        page = client.get("/pcg/requests", headers=admin)
        metrics = client.get("/pcg/metrics", headers=admin)
        busts = client.get("/pcg/busts", headers=admin)
        detail = client.get(f"/pcg/requests/{first.headers['x-pcg-request-id']}", headers=admin)

    assert first.status_code == second.status_code == streamed.status_code == 200
    assert first.headers["x-pcg-semantic"] == "miss"
    assert second.headers["x-pcg-semantic"] == "hit"
    assert second.content == first.content
    assert streamed.content == stream
    assert page.status_code == 200 and len(page.json()["items"]) == 3
    assert metrics.status_code == 200 and busts.status_code == 200
    assert detail.status_code == 200 and detail.json()["segments"]


def test_report_reads_postgres(pg_url: str) -> None:
    with replay(path_for(SCENARIOS[0]), db_url=pg_url):
        pass  # leaves the replayed rows in the database
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["report", "--db", pg_url, "--json", "--since", "10000d"], out=out, err=err)
    assert code == 0, err.getvalue()
    assert json.loads(out.getvalue())["total"]["requests"] == len(SCENARIOS[0].lines)


def test_postgres_store_has_no_writer_lock() -> None:
    # Postgres handles concurrent writers itself; only SQLite serializes them (ADR-030).
    store = RequestStore("postgresql+psycopg://u:p@127.0.0.1:1/none")
    try:
        assert not hasattr(store.write_lock, "acquire")
    finally:
        store.dispose()


def test_retention_job_clears_expired_excerpts_on_postgres(pg_url: str) -> None:
    store = RequestStore(pg_url)
    try:
        store.migrate(quiet=True)
        now = datetime.now(UTC)
        add_bust(store, "old", "- text", now - timedelta(minutes=1))
        add_bust(store, "fresh", "- text", now + timedelta(hours=1))
        add_body(store, "expired", now - timedelta(minutes=1))
        assert purge_expired_content(store, semantic_on=False, now=now) == (1, 1, 0)
        assert excerpts(store) == {"old": None, "fresh": "- text"}
        assert bodies(store) == set()
    finally:
        store.dispose()
