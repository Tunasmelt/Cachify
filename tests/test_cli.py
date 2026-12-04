import hashlib
import io
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from pcg import cli
from pcg.adapters.anthropic import AnthropicAdapter
from pcg.classify import CacheClass
from pcg.config import Settings
from pcg.diagnose import Diagnosis
from pcg.excerpt import SegmentTextCache
from pcg.replay import replay
from pcg.reporting import ReportError, parse_since, read_only_engine, safe_text
from pcg.store import RequestStore
from tests.test_diagnose import ANTHROPIC, ANTHROPIC_BODY, send

pytestmark = pytest.mark.classify

TRACES = Path(__file__).parent / "traces"
BASIC = TRACES / "basic.jsonl"
NOW = datetime(2026, 12, 4, 13, 0, tzinfo=UTC)


def run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), now=NOW, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


# --- G3 fixture corpus -----------------------------------------------------------------------


def test_basic_corpus_matches_every_expectation_with_no_unexplained() -> None:
    code, out, err = run("report", "--fixture", str(BASIC), "--json")
    assert code == 0, err
    payload = json.loads(out)
    assert payload["expectations"]["mismatches"] == []
    assert payload["expectations"]["checked"] == payload["total"]["requests"]
    assert payload["unexplained_rate"] == 0


def test_basic_corpus_covers_every_class_diagnosis_and_cache_mode() -> None:
    with replay(BASIC) as result, result.store.engine.connect() as connection:
        rows = connection.execute(
            text("SELECT cache_mode, classification, diagnosis FROM requests")
        ).all()
    classes = {row.classification for row in rows}
    assert classes == {c.value for c in CacheClass} - {"UNEXPLAINED"}
    assert {row.diagnosis for row in rows} - {None} == {d.value for d in Diagnosis}
    assert {row.cache_mode for row in rows} == {"explicit_breakpoint", "auto_prefix", "none"}


def test_unexplained_has_its_own_fixture() -> None:
    code, out, _ = run("report", "--fixture", str(TRACES / "unexplained.jsonl"), "--json")
    assert code == 0
    assert json.loads(out)["total"]["classes"]["UNEXPLAINED"] == 1


def test_fixture_report_shows_excerpts_and_expectations() -> None:
    code, out, _ = run("report", "--fixture", str(BASIC))
    assert code == 0
    assert "UNEXPLAINED: 0 of 21 classified (0.0%)" in out
    assert "Expectations: 21 of 21 lines match" in out
    assert '- {"role": "assistant", "content": "Searching now."}' in out


def test_fixture_since_is_relative_to_the_end_of_the_trace() -> None:
    code, out, _ = run("report", "--fixture", str(BASIC), "--since", "1h", "--json")
    assert code == 0
    assert json.loads(out)["total"]["requests"] == 6  # agent-c tail, agent-d, the inferred pair


def test_fixture_mismatch_exits_one_and_names_the_line(tmp_path: Path) -> None:
    lines = BASIC.read_text(encoding="utf-8").splitlines()
    wrong = [
        line.replace('"HEALTHY"', '"BUST"', 1) if '"HEALTHY"' in line else line for line in lines
    ]
    trace = tmp_path / "wrong.jsonl"
    trace.write_text("\n".join(wrong), encoding="utf-8")
    code, out, _ = run("report", "--fixture", str(trace))
    assert code == 1
    assert "classification expected BUST got HEALTHY" in out


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "line 1: not valid JSON"),
        ('{"t": 0, "wire_format": "smoke-signals", "request": {}}', "line 1: unknown wire_format"),
        (
            '{"t": 5, "wire_format": "openai-chat", "request": {"model": "m", "messages": []}, '
            '"usage": null}\n{"t": 1}',
            "line 2: t must be a number, not decreasing",
        ),
        (
            '{"t": 0, "wire_format": "openai-chat", "request": {"model": "m", "messages": []}, '
            '"usage": {"input_tokens": -1}}',
            "line 1: usage.input_tokens",
        ),
    ],
)
def test_malformed_trace_exits_two(tmp_path: Path, content: str, message: str) -> None:
    trace = tmp_path / "bad.jsonl"
    trace.write_text(content, encoding="utf-8")
    code, _, err = run("report", "--fixture", str(trace))
    assert code == 2
    assert message in err


def test_fixture_and_db_cannot_be_combined() -> None:
    code, _, err = run("report", "--fixture", str(BASIC), "--db", "sqlite:///x.db")
    assert code == 2 and "cannot be combined" in err


# --- against a recorded database --------------------------------------------------------------


def recorded_db(tmp_path: Path, *, retention_h: int = 24, now: datetime = NOW) -> Path:
    """Two requests in session 'sess', the second a timestamp bust with an excerpt."""
    path = tmp_path / "pcg.db"
    store = RequestStore(f"sqlite:///{path.as_posix()}")
    store.migrate(quiet=True)
    cache = SegmentTextCache()
    config = replace(ANTHROPIC, body_retention_h=retention_h)
    adapter = AnthropicAdapter()
    first = now - timedelta(minutes=10)
    try:
        for request_id, date, at in (
            ("a", "2026-12-03", first),
            ("b", "2026-12-04", first + timedelta(seconds=30)),
        ):
            body = ANTHROPIC_BODY.replace("DATE", date)
            send(
                store,
                adapter,
                config,
                body,
                request_id,
                at,
                read=0,
                log_mode="full",
                text_cache=cache,
            )
    finally:
        store.dispose()
    return path


def db_url(path: Path) -> str:
    return f"sqlite:///{path.as_posix()}"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_report_reads_the_database_without_changing_it(tmp_path: Path) -> None:
    path = recorded_db(tmp_path)
    before = digest(path)
    code, out, err = run("report", "--db", db_url(path))
    assert code == 0, err
    assert digest(path) == before
    assert "sess" in out and "VOLATILE_VALUE" in out
    assert "Busts by diagnosis: VOLATILE_VALUE 1" in out
    assert "- " in out and "2026-12-03" in out and "2026-12-04" in out


def test_report_session_filter_and_cost(tmp_path: Path) -> None:
    path = recorded_db(tmp_path)
    code, out, _ = run("report", "--db", db_url(path), "--session", "sess", "--usd-per-mtok", "2.7")
    assert code == 0
    assert "~$0.0108" in out  # 4,000 tokens lost at $2.70 per million
    code, out, _ = run("report", "--db", db_url(path), "--session", "other", "--json")
    assert json.loads(out)["total"]["requests"] == 0


def test_busts_lists_recent_busts_with_excerpts(tmp_path: Path) -> None:
    path = recorded_db(tmp_path)
    code, out, _ = run("busts", "--db", db_url(path), "--json")
    assert code == 0
    (bust,) = json.loads(out)
    assert bust["diagnosis"] == "VOLATILE_VALUE"
    assert bust["session"] == "sess"
    assert bust["est_tokens_lost"] == 4000
    assert "2026-12-04" in bust["diff_excerpt"]
    code, out, _ = run("busts", "--db", db_url(path), "--since", "1m")
    assert code == 0 and out.strip() == "No busts."


def test_expired_excerpts_are_hidden(tmp_path: Path) -> None:
    path = recorded_db(tmp_path, retention_h=1, now=NOW - timedelta(hours=2))
    code, out, _ = run("busts", "--db", db_url(path), "--since", "7d", "--json")
    assert code == 0
    (bust,) = json.loads(out)
    assert bust["diagnosis"] == "VOLATILE_VALUE"
    assert bust["diff_excerpt"] is None


def test_read_only_engine_refuses_writes(tmp_path: Path) -> None:
    path = recorded_db(tmp_path)
    engine = read_only_engine(db_url(path))
    try:
        with pytest.raises(OperationalError), engine.begin() as connection:
            connection.execute(text("DELETE FROM requests"))
    finally:
        engine.dispose()


def test_missing_database_is_an_error_and_is_not_created(tmp_path: Path) -> None:
    path = tmp_path / "absent.db"
    code, _, err = run("report", "--db", db_url(path))
    assert code == 2 and "database not found" in err
    assert not path.exists()


def test_non_pcg_database_is_a_clean_error(tmp_path: Path) -> None:
    path = tmp_path / "empty.db"
    import sqlite3

    sqlite3.connect(path).close()
    code, _, err = run("busts", "--db", db_url(path))
    assert code == 2 and "is it a pcg database?" in err


def test_default_database_comes_from_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = recorded_db(tmp_path)
    settings = Settings(_env_file=None, db_url=db_url(path))
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    code, out, _ = run("busts", "--json")
    assert code == 0 and len(json.loads(out)) == 1


# --- helpers ----------------------------------------------------------------------------------


def test_parse_since() -> None:
    assert parse_since("90s", NOW) == NOW - timedelta(seconds=90)
    assert parse_since("30m", NOW) == NOW - timedelta(minutes=30)
    assert parse_since("1h", NOW) == NOW - timedelta(hours=1)
    assert parse_since("7d", NOW) == NOW - timedelta(days=7)
    assert parse_since("2026-12-01T00:00:00", NOW) == datetime(2026, 12, 1, tzinfo=UTC)
    with pytest.raises(ReportError):
        parse_since("yesterday", NOW)


def test_safe_text_neutralizes_terminal_control_sequences() -> None:
    hostile = "ok\x1b[2J\x1b]0;title\x07 ‮evil\nnext"
    cleaned = safe_text(hostile)
    assert "\x1b" not in cleaned and "\x07" not in cleaned and "‮" not in cleaned
    assert "\\x1b[2J" in cleaned and "\\u202e" in cleaned
    assert cleaned.endswith("\nnext")


def test_in_memory_and_unknown_backends_are_rejected() -> None:
    with pytest.raises(ReportError):
        read_only_engine("sqlite://")
    with pytest.raises(ReportError):
        read_only_engine("mysql://u@h/db")


def test_serve_binds_localhost_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: calls.append(kwargs))
    assert cli.main(["serve"]) == 0
    assert cli.main(["serve", "--host", "0.0.0.0", "--port", "9000"]) == 0  # noqa: S104
    assert calls == [{"host": "127.0.0.1", "port": 8080}, {"host": "0.0.0.0", "port": 9000}]  # noqa: S104


def test_console_script_is_registered() -> None:
    from importlib.metadata import entry_points

    (script,) = [ep for ep in entry_points(group="console_scripts") if ep.name == "pcg"]
    assert script.value == "pcg.cli:main"
