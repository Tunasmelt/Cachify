"""The latency benchmark (M6.2, REQ-GW-04) and the gateway fixes it led to (ADR-030).

These tests run the real gateway under uvicorn. They check that the benchmark works and that a
stream's last byte never waits for its record write; they do not assert the 15 ms budget,
which ``python bench/latency.py --assert-p95-ms 15`` checks on a quiet machine.
"""

import asyncio
import io
import json
import time
from collections.abc import AsyncIterator
from contextlib import redirect_stdout
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, select, text

from bench import latency
from pcg.config import Settings
from pcg.failopen import analysis_errors
from pcg.gateway import create_app
from pcg.store import RequestStore, _ordered_hashes, requests

FIXTURES = Path(__file__).parent / "fixtures" / "anthropic"
SALT = "t" * 32


def run_main(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with redirect_stdout(out):
        code = latency.main(list(argv))
    return code, out.getvalue()


def test_benchmark_measures_every_scenario() -> None:
    code, out = run_main("--requests", "4", "--warmup", "1", "--json")

    assert code == 0
    payload = json.loads(out)
    names = [result["scenario"] for result in payload["results"]]
    assert names == [scenario.name for scenario in latency.SCENARIOS]
    assert {s.wire for s in latency.SCENARIOS} == {
        "anthropic-messages",
        "openai-chat",
        "openai-responses",
        "gemini",
    }
    for result in payload["results"]:
        assert result["requests"] == 4
        assert 0 < result["p50_ms"] <= result["p95_ms"] <= result["max_ms"]
    assert payload["worst_p95_ms"] == max(r["p95_ms"] for r in payload["results"])


def test_assert_fails_when_the_budget_is_exceeded() -> None:
    code, _ = run_main("--requests", "2", "--warmup", "0", "--scenario", "openai-chat")
    assert code == 0
    code, out = run_main(
        "--requests", "2", "--warmup", "0", "--scenario", "openai-chat", "--assert-p95-ms", "0"
    )
    assert code == 1
    assert "openai-chat" in out


def test_unknown_scenario_and_live_without_a_key_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(SystemExit):
        latency.main(["--scenario", "nope"])
    monkeypatch.delenv("PCG_GEMINI_API_KEY", raising=False)
    with pytest.raises(SystemExit):
        latency.main(["--gemini-live"])


def test_percentile_interpolates() -> None:
    assert latency.percentile([1.0, 2.0, 3.0, 4.0, 5.0], 50) == 3.0
    assert latency.percentile([0.0, 10.0], 95) == pytest.approx(9.5)


@pytest.mark.parametrize("name", ["anthropic-messages-stream", "anthropic-messages"])
def test_the_response_never_waits_for_the_record_write(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Before ADR-030 a stream's record was written before its last byte was sent.
    original = RequestStore.insert
    writes: list[float] = []

    def slow_insert(self: RequestStore, *args: object, **kwargs: object) -> None:
        time.sleep(0.5)
        original(self, *args, **kwargs)  # type: ignore[arg-type]
        writes.append(time.perf_counter())

    monkeypatch.setattr(RequestStore, "insert", slow_insert)
    analysis_errors.reset()
    scenario = next(s for s in latency.SCENARIOS if s.name == name)

    result = latency.run_scenario(scenario, count=3, warmup=0, live=False)

    assert result.max_ms < 250, result
    assert len(writes) == 3  # every record was still written, after its response
    assert "record_insert" not in analysis_errors.snapshot()


def test_a_stream_cut_off_by_the_client_is_still_recorded(tmp_path: Path) -> None:
    events = FIXTURES.joinpath("stream_plain.sse").read_bytes().split(b"\n\n")
    first, rest = events[0] + b"\n\n", b"\n\n".join(events[1:])

    async def slow_body() -> AsyncIterator[bytes]:
        yield first
        await asyncio.sleep(1.0)
        yield rest

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, content=slow_body(), headers={"content-type": "text/event-stream"}
        )

    db = tmp_path / "cut.db"
    settings = Settings(
        _env_file=None,
        upstreams={
            "a": {
                "wire_format": "anthropic-messages",
                "base_url": "http://upstream.invalid",
                "auth_style": "x-api-key",
            }
        },
        default_upstream="a",
        tenant_hash_salt=SALT,
    )
    app = create_app(
        settings, transport=httpx.MockTransport(handler), db_url=f"sqlite:///{db.as_posix()}"
    )
    body = json.loads(FIXTURES.joinpath("request_plain.json").read_text(encoding="utf-8"))
    body["stream"] = True

    with latency.served(app) as port:
        with (
            httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as client,
            client.stream("POST", "/v1/messages", json=body, headers={"x-api-key": "k"}) as r,
        ):
            assert r.status_code == 200
            next(r.iter_raw())  # the first event arrives; then the client hangs up
        time.sleep(1.5)  # the upstream finishes; the gateway notices the client is gone
    # Leaving ``served`` ran the shutdown, which waits for detached record writes.

    engine = create_engine(f"sqlite:///{db.as_posix()}")
    try:
        with engine.connect() as connection:
            rows = connection.execute(select(requests.c.stream, requests.c.complete)).all()
    finally:
        engine.dispose()
    assert len(rows) == 1
    assert rows[0].stream


def test_sqlite_store_uses_wal_and_waits_for_the_lock(tmp_path: Path) -> None:
    store = RequestStore(f"sqlite:///{(tmp_path / 'wal.db').as_posix()}")
    try:
        with store.engine.connect() as connection:
            assert connection.execute(text("PRAGMA journal_mode")).scalar() == "wal"
            assert connection.execute(text("PRAGMA busy_timeout")).scalar() == 30000
    finally:
        store.dispose()


def test_segment_hashes_come_back_in_index_order_from_one_row_per_request(
    tmp_path: Path,
) -> None:
    # ADR-030: recent_segment_hashes aggregates in SQL; order is restored from the index.
    assert _ordered_hashes("10:k,2:c,0:a,1:b") == ["a", "b", "c", "k"]
    assert _ordered_hashes(None) == [] and _ordered_hashes("") == []

    from pcg.records import build_record, tenant_hash_for
    from pcg.store import SegmentRow

    store = RequestStore(f"sqlite:///{(tmp_path / 'agg.db').as_posix()}")
    try:
        store.migrate(quiet=True)
        record = build_record(
            tenant_hash=tenant_hash_for(b"s" * 32, "k"),
            session_id=None,
            upstream="u",
            wire_format="anthropic-messages",
            cache_mode="explicit_breakpoint",
            model="m",
            stream=False,
            upstream_status=200,
            complete=None,
            truncated=False,
            usage=None,
            latency_ms=1.0,
            log_mode="hash",
        )
        hashes = [f"h{i:02d}" for i in range(12)]
        rows = [
            SegmentRow(record.id, idx, "message", "user", raw, f"c{idx}", 10, False)
            for idx, raw in reversed(list(enumerate(hashes)))
        ]
        store.insert(record, rows)
        found = store.recent_segment_hashes(record.tenant_hash, "m", "2000-01-01", 50)
    finally:
        store.dispose()
    assert found == [(record.id, hashes)]
