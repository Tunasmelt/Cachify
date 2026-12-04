import json
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select

from pcg.adapters.anthropic import AnthropicAdapter
from pcg.adapters.base import ProviderAdapter
from pcg.adapters.openai_chat import OpenAIChatAdapter
from pcg.adapters.types import CacheMode, Usage
from pcg.classify import CacheClass, ClassifyConfig, classify
from pcg.config import Settings
from pcg.diagnose import Diagnosis, diagnose, has_volatile_value
from pcg.diff import Divergence, DivergenceKind
from pcg.excerpt import ELLIPSIS, SegmentTextCache, make_excerpt
from pcg.failopen import analysis_errors
from pcg.gateway import create_app
from pcg.lineage import insert_with_lineage
from pcg.records import build_record, build_segment_rows, segment_texts, volatile_segments
from pcg.store import (
    PredecessorSummary,
    RequestRecord,
    RequestStore,
    SegmentInfo,
    SegmentRow,
    bust_events,
    metadata,
    requests,
)

pytestmark = pytest.mark.classify

T0 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
ANTHROPIC = ClassifyConfig(AnthropicAdapter().cache_profile(), ttl_s=300, ttl_max_s=86400)
OPENAI = ClassifyConfig(OpenAIChatAdapter().cache_profile(), ttl_s=300, ttl_max_s=86400)
EXPLICIT = CacheMode.EXPLICIT_BREAKPOINT
AUTO = CacheMode.AUTO_PREFIX


# --- pure rules ------------------------------------------------------------------------------


def seg(idx: int, kind: str, canon: str, breakpoint: bool = False) -> SegmentRow:
    return SegmentRow("r", idx, kind, None, f"raw-{canon}", canon, 100, breakpoint)


def info(idx: int, kind: str, canon: str) -> SegmentInfo:
    return SegmentInfo(idx, kind, canon)


TOOLS_SYSTEM_MESSAGES = [
    seg(0, "tool", "a"),
    seg(1, "tool", "b"),
    seg(2, "system", "s"),
    seg(3, "message", "m0"),
    seg(4, "message", "m1", breakpoint=True),
]
PREVIOUS = [
    info(0, "tool", "a"),
    info(1, "tool", "b"),
    info(2, "system", "s-old"),
    info(3, "message", "m0"),
    info(4, "message", "m1-old"),
]
NO_PREVIOUS_DIVERGENCE: tuple[int | None, str | None] = (None, None)


def run(
    divergence: Divergence | None,
    *,
    model_changed: bool = False,
    current: list[SegmentRow] | None = None,
    previous: list[SegmentInfo] | None = None,
    volatile: frozenset[int] = frozenset(),
    predecessor_divergence: tuple[int | None, str | None] = NO_PREVIOUS_DIVERGENCE,
    mode: CacheMode = EXPLICIT,
) -> Diagnosis:
    return diagnose(
        divergence,
        model_changed,
        TOOLS_SYSTEM_MESSAGES if current is None else current,
        PREVIOUS if previous is None else previous,
        volatile,
        predecessor_divergence,
        mode,
    )


def content(index: int) -> Divergence:
    return Divergence(index, DivergenceKind.CONTENT)


def test_model_change_wins_over_everything() -> None:
    serial = Divergence(2, DivergenceKind.SERIALIZATION)
    assert run(serial, model_changed=True) is Diagnosis.MODEL_CHANGE
    assert run(Divergence(5, DivergenceKind.APPEND), model_changed=True) is Diagnosis.MODEL_CHANGE


def test_serialization_only_change() -> None:
    serial = Divergence(2, DivergenceKind.SERIALIZATION)
    assert run(serial) is Diagnosis.SERIALIZATION


def test_serialization_beats_volatile_value() -> None:
    serial = Divergence(2, DivergenceKind.SERIALIZATION)
    assert run(serial, volatile=frozenset({2})) is Diagnosis.SERIALIZATION


def test_tool_reorder() -> None:
    swapped = [seg(0, "tool", "b"), seg(1, "tool", "a"), *TOOLS_SYSTEM_MESSAGES[2:]]
    assert run(content(0), current=swapped) is Diagnosis.TOOL_REORDER


def test_tool_definition_edit_is_not_a_reorder() -> None:
    edited = [seg(0, "tool", "a2"), *TOOLS_SYSTEM_MESSAGES[1:]]
    assert run(content(0), current=edited) is Diagnosis.PREFIX_EDIT


def test_timestamp_or_uuid_in_changed_segment() -> None:
    assert run(content(2), volatile=frozenset({2})) is Diagnosis.VOLATILE_VALUE


def test_volatile_value_elsewhere_does_not_count() -> None:
    assert run(content(2), volatile=frozenset({3})) is Diagnosis.PREFIX_EDIT


def test_same_segment_changing_in_consecutive_requests_is_volatile_prefix() -> None:
    result = run(content(2), predecessor_divergence=(2, "content"))
    assert result is Diagnosis.VOLATILE_PREFIX


def test_volatile_prefix_needs_a_later_breakpoint_in_explicit_mode() -> None:
    no_breakpoint = [replace(row, has_breakpoint=False) for row in TOOLS_SYSTEM_MESSAGES]
    explicit = run(content(2), current=no_breakpoint, predecessor_divergence=(2, "content"))
    assert explicit is Diagnosis.PREFIX_EDIT
    auto = run(content(2), current=no_breakpoint, predecessor_divergence=(2, "content"), mode=AUTO)
    assert auto is Diagnosis.VOLATILE_PREFIX


def test_previous_append_at_same_index_is_not_volatile_prefix() -> None:
    assert run(content(2), predecessor_divergence=(2, "append")) is Diagnosis.PREFIX_EDIT


def test_edited_earlier_message_is_history_rewrite() -> None:
    assert run(content(3)) is Diagnosis.HISTORY_REWRITE


def test_edited_system_prompt_falls_back_to_prefix_edit() -> None:
    assert run(content(2)) is Diagnosis.PREFIX_EDIT


def test_no_usable_divergence_falls_back_to_prefix_edit() -> None:
    assert run(None) is Diagnosis.PREFIX_EDIT
    assert run(Divergence(5, DivergenceKind.APPEND)) is Diagnosis.PREFIX_EDIT


@pytest.mark.parametrize(
    "text",
    [
        "Today is 2026-12-04.",
        "now: 2026-12-04T12:00:00Z",
        "at 2026-12-04 12:00",
        "ts=2026-12-04T12:00:00.123456+04:00",
        "id 123e4567-e89b-12d3-a456-426614174000",
        "ID 123E4567-E89B-12D3-A456-426614174000",
    ],
)
def test_volatile_values_are_detected(text: str) -> None:
    assert has_volatile_value(text)


@pytest.mark.parametrize(
    "text",
    [
        "version 1.2.3",
        "call 555-123-4567",
        "sha 0123456789abcdef0123456789abcdef",
        "You are a helpful assistant.",
    ],
)
def test_stable_text_is_not_volatile(text: str) -> None:
    assert not has_volatile_value(text)


# --- classifier: model change ----------------------------------------------------------------


def record_for(*, model: str, read: int, write: int = 0, inp: int = 5000) -> RequestRecord:
    return RequestRecord(
        id="r2",
        created_at=(T0 + timedelta(seconds=10)).isoformat(),
        tenant_hash="t",
        session_id="s",
        upstream="u",
        wire_format="anthropic-messages",
        cache_mode="explicit_breakpoint",
        model=model,
        stream=0,
        upstream_status=200,
        complete=None,
        truncated=0,
        input_tokens=inp,
        output_tokens=1,
        cache_write_tokens=write,
        cache_read_tokens=read,
        latency_ms=0.0,
        log_mode="hash",
    )


SAME = Divergence(None, DivergenceKind.NONE)
APPENDED = Divergence(2, DivergenceKind.APPEND)
ROWS = [seg(0, "system", "s"), seg(1, "message", "m", breakpoint=True)]


def before(
    model: str = "claude-sonnet-5-5", read: int = 0, write: int = 4000
) -> PredecessorSummary:
    return PredecessorSummary(T0.isoformat(), read, write, 0.0, model)


@pytest.mark.parametrize("config", [ANTHROPIC, OPENAI])
def test_model_change_with_a_miss_is_a_bust(config: ClassifyConfig) -> None:
    current = record_for(model="claude-opus-5-5", read=0, write=4000)
    assert classify(current, before(), APPENDED, ROWS, config) is CacheClass.BUST


def test_model_change_without_breakpoints_is_still_a_bust() -> None:
    current = record_for(model="claude-opus-5-5", read=0)
    plain = [replace(row, has_breakpoint=False) for row in ROWS]
    assert classify(current, before(), SAME, plain, ANTHROPIC) is CacheClass.BUST


def test_model_change_on_a_tiny_prompt_is_below_min_length() -> None:
    current = record_for(model="claude-opus-5-5", read=0, inp=10)
    assert classify(current, before(), SAME, ROWS, ANTHROPIC) is CacheClass.BELOW_MIN_LENGTH


def test_unknown_predecessor_model_is_not_a_model_change() -> None:
    previous = PredecessorSummary(T0.isoformat(), 0, 4000, 0.0)
    current = record_for(model="claude-opus-5-5", read=4000)
    assert classify(current, previous, APPENDED, ROWS, ANTHROPIC) is CacheClass.HEALTHY


# --- excerpts and the text cache --------------------------------------------------------------


def test_excerpt_shows_both_sides_of_the_change() -> None:
    excerpt = make_excerpt("System. Today is 2026-12-03.", "System. Today is 2026-12-04.")
    assert excerpt == "- System. Today is 2026-12-03.\n+ System. Today is 2026-12-04."


def test_excerpt_marks_cut_context_and_respects_the_cap() -> None:
    before_text = "a" * 500 + "OLD" + "z" * 500
    after_text = "a" * 500 + "NEW" + "z" * 500
    excerpt = make_excerpt(before_text, after_text, context=20, cap=120)
    assert len(excerpt) <= 120
    old_line, new_line = excerpt.split("\n")
    assert old_line.startswith("- " + ELLIPSIS) and "OLD" in old_line
    assert new_line.startswith("+ " + ELLIPSIS) and "NEW" in new_line
    assert old_line.endswith(ELLIPSIS)


def test_excerpt_caps_a_huge_change() -> None:
    excerpt = make_excerpt("x", "y" * 10_000)
    assert len(excerpt) <= 600
    assert ELLIPSIS in excerpt


def test_excerpt_change_at_start_and_end_and_identical() -> None:
    assert make_excerpt("abc", "xbc") == "- abc\n+ xbc"
    assert make_excerpt("abc", "abx") == "- abc\n+ abx"
    assert make_excerpt("same", "same") == "- same\n+ same"


def test_text_cache_bounds_by_count_in_lru_order() -> None:
    cache = SegmentTextCache(max_requests=2, max_bytes=1000)
    cache.put("a", ["1"])
    cache.put("b", ["2"])
    assert cache.get("a") == ("1",)  # a is now most recent
    cache.put("c", ["3"])
    assert cache.get("b") is None
    assert cache.get("a") == ("1",) and cache.get("c") == ("3",)
    assert len(cache) == 2


def test_text_cache_bounds_by_bytes_and_skips_oversize_entries() -> None:
    cache = SegmentTextCache(max_requests=10, max_bytes=10)
    cache.put("a", ["12345"])
    cache.put("b", ["67890"])
    assert cache.total_bytes == 10
    cache.put("c", ["x"])
    assert cache.get("a") is None and cache.total_bytes == 6
    cache.put("huge", ["y" * 11])
    assert cache.get("huge") is None and len(cache) == 2
    cache.put("b", ["é"])  # replacing an entry updates the byte count (é is 2 bytes in UTF-8)
    assert cache.total_bytes == 3


def test_text_cache_is_thread_safe() -> None:
    cache = SegmentTextCache(max_requests=50, max_bytes=10_000)

    def worker(n: int) -> None:
        for i in range(200):
            cache.put(f"{n}-{i}", ["abcd"])
            cache.get(f"{n}-{i - 1}")

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(cache) == 50
    assert cache.total_bytes == 200


# --- end to end through insert_with_lineage --------------------------------------------------


@pytest.fixture
def store(tmp_path: Path) -> Iterator[RequestStore]:
    db = RequestStore(f"sqlite:///{(tmp_path / 'd.db').as_posix()}")
    db.migrate()
    yield db
    db.dispose()


ANTHROPIC_BODY = (
    '{"model":"claude-sonnet-5-5","max_tokens":8,"cache_control":{"type":"ephemeral"},'
    '"system":"You are helpful. Today is DATE.",'
    '"messages":[{"role":"user","content":"Summarize the report."}]}'
)
OPENAI_BODY = (
    '{"model":"gpt-6-sol","messages":'
    '[{"role":"system","content":"You are helpful. Today is DATE."},'
    '{"role":"user","content":"Summarize the report."}]}'
)
CASES = [
    pytest.param(
        AnthropicAdapter(), ANTHROPIC, ANTHROPIC_BODY, "anthropic-messages", id="anthropic"
    ),
    pytest.param(OpenAIChatAdapter(), OPENAI, OPENAI_BODY, "openai-chat", id="openai-chat"),
]
WINDOW = {"window_requests": 50, "window_s": 3600}


def send(
    store: RequestStore,
    adapter: ProviderAdapter,
    config: ClassifyConfig,
    body: str,
    request_id: str,
    at: datetime,
    *,
    read: int,
    log_mode: str = "hash",
    text_cache: SegmentTextCache | None = None,
) -> None:
    parsed = adapter.parse_request(body.encode(), {})
    record = build_record(
        tenant_hash="t",
        session_id="sess",
        upstream="u",
        wire_format="w",
        cache_mode=config.profile.cache_mode.value,
        model=parsed.model,
        stream=False,
        upstream_status=200,
        complete=None,
        truncated=False,
        usage=Usage(5000, 1, 4000 if read == 0 else 0, read),
        latency_ms=0.0,
        log_mode=log_mode,
    )
    record = replace(record, id=request_id, created_at=at.isoformat())
    full = log_mode == "full"
    insert_with_lineage(
        store,
        record,
        build_segment_rows(request_id, parsed),
        classify=config,
        volatile=volatile_segments(parsed),
        texts=segment_texts(parsed) if full else None,
        text_cache=text_cache if full else None,
        **WINDOW,
    )


def stored(store: RequestStore) -> dict[str, dict[str, object]]:
    with store.engine.connect() as connection:
        rows = connection.execute(select(requests)).mappings()
        return {str(row["id"]): dict(row) for row in rows}


@pytest.mark.parametrize(("adapter", "config", "body", "wire"), CASES)
def test_timestamp_edit_is_a_diagnosed_bust(
    store: RequestStore, adapter: ProviderAdapter, config: ClassifyConfig, body: str, wire: str
) -> None:
    del wire
    send(store, adapter, config, body.replace("DATE", "2026-12-03"), "a", T0, read=0)
    later = T0 + timedelta(seconds=30)
    send(store, adapter, config, body.replace("DATE", "2026-12-04"), "b", later, read=0)

    rows = stored(store)
    assert rows["b"]["classification"] == "BUST"
    assert rows["b"]["diagnosis"] == "VOLATILE_VALUE"
    events = store.bust_events_for("b")
    assert len(events) == 1
    assert events[0].diagnosis == "VOLATILE_VALUE"
    assert events[0].segment_idx == rows["b"]["divergence_index"]
    assert events[0].diff_excerpt is None and events[0].expires_at is None  # hash mode
    assert store.bust_events_for("a") == []


@pytest.mark.parametrize(("adapter", "config", "body", "wire"), CASES)
def test_healthy_request_has_no_bust_event(
    store: RequestStore, adapter: ProviderAdapter, config: ClassifyConfig, body: str, wire: str
) -> None:
    del wire
    same = body.replace("DATE", "2026-12-03")
    send(store, adapter, config, same, "a", T0, read=0)
    send(store, adapter, config, same, "b", T0 + timedelta(seconds=30), read=4000)
    rows = stored(store)
    assert rows["b"]["classification"] == "HEALTHY"
    assert rows["b"]["diagnosis"] is None
    assert store.bust_events_for("b") == []


def test_model_change_is_diagnosed_end_to_end(store: RequestStore) -> None:
    body = ANTHROPIC_BODY.replace("DATE", "2026-12-03")
    send(store, AnthropicAdapter(), ANTHROPIC, body, "a", T0, read=0)
    other = body.replace("claude-sonnet-5-5", "claude-opus-5-5")
    send(store, AnthropicAdapter(), ANTHROPIC, other, "b", T0 + timedelta(seconds=30), read=0)
    event = store.bust_events_for("b")[0]
    assert event.diagnosis == "MODEL_CHANGE"
    assert event.segment_idx is None
    assert event.est_tokens_lost == 4000


def test_full_mode_stores_an_expiring_excerpt(tmp_path: Path) -> None:
    db = RequestStore(f"sqlite:///{(tmp_path / 'full.db').as_posix()}")
    db.migrate()
    cache = SegmentTextCache()
    config = replace(ANTHROPIC, body_retention_h=6)
    adapter = AnthropicAdapter()
    try:
        old = ANTHROPIC_BODY.replace("DATE", "2026-12-03")
        new = ANTHROPIC_BODY.replace("DATE", "2026-12-04")
        send(db, adapter, config, old, "a", T0, read=0, log_mode="full", text_cache=cache)
        later = T0 + timedelta(seconds=30)
        send(db, adapter, config, new, "b", later, read=0, log_mode="full", text_cache=cache)
        event = db.bust_events_for("b")[0]
    finally:
        db.dispose()
    assert event.diff_excerpt is not None
    assert "2026-12-03" in event.diff_excerpt and "2026-12-04" in event.diff_excerpt
    assert event.expires_at == (later + timedelta(hours=6)).isoformat()


def test_evicted_predecessor_text_gives_no_excerpt(store: RequestStore) -> None:
    cache = SegmentTextCache()
    adapter = AnthropicAdapter()
    old = ANTHROPIC_BODY.replace("DATE", "2026-12-03")
    send(store, adapter, ANTHROPIC, old, "a", T0, read=0, log_mode="full", text_cache=cache)
    cache = SegmentTextCache()  # a restart empties the cache
    new = ANTHROPIC_BODY.replace("DATE", "2026-12-04")
    later = T0 + timedelta(seconds=30)
    send(store, adapter, ANTHROPIC, new, "b", later, read=0, log_mode="full", text_cache=cache)
    event = store.bust_events_for("b")[0]
    assert event.diagnosis == "VOLATILE_VALUE"
    assert event.diff_excerpt is None and event.expires_at is None


def test_diagnosis_failure_never_blocks_the_insert(
    store: RequestStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("pcg.lineage.diagnose", boom)
    analysis_errors.reset()
    adapter = AnthropicAdapter()
    send(store, adapter, ANTHROPIC, ANTHROPIC_BODY.replace("DATE", "x"), "a", T0, read=0)
    send(store, adapter, ANTHROPIC, ANTHROPIC_BODY.replace("DATE", "y"), "b", T0, read=0)
    rows = stored(store)
    assert rows["b"]["classification"] == "BUST"
    assert rows["b"]["diagnosis"] is None
    assert store.bust_events_for("b") == []
    assert analysis_errors.snapshot().get("diagnose") == 1


def test_excerpt_failure_keeps_the_diagnosis(
    store: RequestStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("pcg.lineage.make_excerpt", boom)
    analysis_errors.reset()
    cache = SegmentTextCache()
    adapter = AnthropicAdapter()
    old, new = ANTHROPIC_BODY.replace("DATE", "x"), ANTHROPIC_BODY.replace("DATE", "y")
    send(store, adapter, ANTHROPIC, old, "a", T0, read=0, log_mode="full", text_cache=cache)
    send(store, adapter, ANTHROPIC, new, "b", T0, read=0, log_mode="full", text_cache=cache)
    event = store.bust_events_for("b")[0]
    assert event.diagnosis == "PREFIX_EDIT" and event.diff_excerpt is None
    assert analysis_errors.snapshot().get("excerpt") == 1


def test_migration_matches_metadata(store: RequestStore) -> None:
    inspector = inspect(store.engine)
    assert "diagnosis" in {c["name"] for c in inspector.get_columns("requests")}
    migrated = {c["name"] for c in inspector.get_columns("bust_events")}
    assert migrated == {c.name for c in metadata.tables["bust_events"].columns}
    assert {i["name"] for i in inspector.get_indexes("bust_events")} == {
        i.name for i in bust_events.indexes
    }


# --- gateway: log mode decides whether any text is held ---------------------------------------

PROMPT_MARKER = "PRIVATE-SYSTEM-PROMPT-MARKER"


def gateway_settings(log_mode: str) -> Settings:
    return Settings(
        _env_file=None,
        upstreams={
            "primary": {
                "wire_format": "anthropic-messages",
                "base_url": "https://provider.example.invalid",
                "auth_style": "x-api-key",
            }
        },
        default_upstream="primary",
        tenant_hash_salt="x" * 32,
        log_mode=log_mode,  # type: ignore[arg-type]
    )


def gateway_body(date: str) -> bytes:
    return (
        '{"model":"claude-sonnet-5-5","max_tokens":8,"cache_control":{"type":"ephemeral"},'
        f'"system":"{PROMPT_MARKER} Today is {date}.",'
        '"messages":[{"role":"user","content":"hi"}]}'
    ).encode()


def miss_handler(request: httpx.Request) -> httpx.Response:
    del request
    usage = {
        "input_tokens": 5000,
        "output_tokens": 1,
        "cache_creation_input_tokens": 4000,
        "cache_read_input_tokens": 0,
    }
    body = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "usage": usage,
    }
    return httpx.Response(200, json=body)


def run_gateway(tmp_path: Path, log_mode: str) -> tuple[Path, object]:
    db_path = tmp_path / f"{log_mode}.db"
    app = create_app(
        gateway_settings(log_mode),
        transport=httpx.MockTransport(miss_handler),
        db_url=f"sqlite:///{db_path.as_posix()}",
    )
    with TestClient(app) as client:
        for date in ("2026-12-03", "2026-12-04"):
            response = client.post(
                "/v1/messages",
                content=gateway_body(date),
                headers={"x-api-key": "k", "x-pcg-session": "s"},
            )
            assert response.status_code == 200
    return db_path, app.state.segment_texts


def gateway_events(db_path: Path) -> list[dict[str, object]]:
    db = RequestStore(f"sqlite:///{db_path.as_posix()}")
    try:
        with db.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(bust_events)).mappings()]
    finally:
        db.dispose()


@pytest.mark.parametrize("log_mode", ["hash", "off"])
def test_gateway_without_full_mode_holds_and_stores_no_text(tmp_path: Path, log_mode: str) -> None:
    db_path, text_cache = run_gateway(tmp_path, log_mode)
    assert text_cache is None
    events = gateway_events(db_path)
    assert [e["diagnosis"] for e in events] == ["VOLATILE_VALUE"]
    assert events[0]["diff_excerpt"] is None
    assert PROMPT_MARKER.encode() not in db_path.read_bytes()


def test_gateway_full_mode_stores_the_excerpt(tmp_path: Path) -> None:
    db_path, text_cache = run_gateway(tmp_path, "full")
    assert isinstance(text_cache, SegmentTextCache)
    excerpt = gateway_events(db_path)[0]["diff_excerpt"]
    assert isinstance(excerpt, str)
    assert "2026-12-03" in excerpt and "2026-12-04" in excerpt
    assert json.dumps(excerpt)  # plain text, serializable for the CLI
