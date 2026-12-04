"""A bust's estimated tokens lost (ADR-034).

AUTO_PREFIX providers report only reads, so a cache that never warmed reads 0 on both sides
and the measured drop (predecessor read minus this read) is 0. The estimate is the part of
this request that lines up with the predecessor, the edited segments included, prorated from
bytes to tokens.
"""

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import pcg.lineage
from pcg.adapters.anthropic import AnthropicAdapter
from pcg.adapters.gemini import GeminiAdapter
from pcg.classify import ClassifyConfig, aligned_prefix_tokens
from pcg.failopen import analysis_errors
from pcg.lineage import insert_with_lineage
from pcg.store import BustEvent, RequestRecord, RequestStore, SegmentRow

pytestmark = pytest.mark.classify

T0 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
GEMINI = ClassifyConfig(GeminiAdapter().cache_profile(), ttl_s=300, ttl_max_s=86400)
ANTHROPIC = ClassifyConfig(AnthropicAdapter().cache_profile(), ttl_s=300, ttl_max_s=86400)
WINDOW = {"window_requests": 50, "window_s": 3600}

# (kind, raw hash, bytes): tool declarations first, as the Gemini adapter orders them, then
# a long system instruction and the conversation.
PREDECESSOR = [("tool", "tools-v1", 1000), ("system", "sys", 30000), ("message", "m0", 2000)]
# The tools are re-emitted in another order (divergence at 0) and one turn is appended.
CURRENT = [
    ("tool", "tools-v2", 1000),
    ("system", "sys", 30000),
    ("message", "m0", 2000),
    ("message", "m1", 2000),
]
ALIGNED = 33000 / 35000  # share of CURRENT's bytes that lines up with PREDECESSOR


@pytest.fixture
def store(tmp_path: Path) -> Iterator[RequestStore]:
    db = RequestStore(f"sqlite:///{(tmp_path / 'lost.db').as_posix()}")
    db.migrate()
    yield db
    db.dispose()


def record(
    request_id: str, at: datetime, *, inp: int, read: int, write: int | None, model: str
) -> RequestRecord:
    return RequestRecord(
        id=request_id,
        created_at=at.isoformat(),
        tenant_hash="t",
        session_id="s",
        upstream="u",
        wire_format="w",
        cache_mode="auto_prefix",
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


def rows(
    request_id: str, segments: list[tuple[str, str, int]], *, breakpoint: bool = False
) -> list[SegmentRow]:
    """``breakpoint`` marks the system segment, as an Anthropic client would."""
    return [
        SegmentRow(request_id, idx, kind, None, raw, raw, size, breakpoint and kind == "system")
        for idx, (kind, raw, size) in enumerate(segments)
    ]


def send(
    store: RequestStore,
    config: ClassifyConfig,
    request_id: str,
    at: datetime,
    segments: list[tuple[str, str, int]],
    *,
    inp: int,
    read: int,
    write: int | None = None,
    model: str = "gemini-3.5-flash",
) -> None:
    insert_with_lineage(
        store,
        record(request_id, at, inp=inp, read=read, write=write, model=model),
        rows(request_id, segments, breakpoint=config is ANTHROPIC),
        classify=config,
        **WINDOW,
    )


def bust(store: RequestStore, request_id: str) -> BustEvent:
    events = store.bust_events_for(request_id)
    assert len(events) == 1
    return events[0]


def test_cold_cache_bust_reports_the_aligned_prefix(store: RequestStore) -> None:
    send(store, GEMINI, "a", T0, PREDECESSOR, inp=8000, read=0)
    send(store, GEMINI, "b", T0 + timedelta(seconds=5), CURRENT, inp=10000, read=0)
    event = bust(store, "b")
    assert event.segment_idx == 0
    # The measured drop is 0 - 0; the estimate is what the cache could have served.
    assert event.est_tokens_lost == int(10000 * ALIGNED)


def test_warm_cache_bust_counts_the_uncached_tail_too(store: RequestStore) -> None:
    send(store, GEMINI, "a", T0, PREDECESSOR, inp=2000, read=6000)
    send(store, GEMINI, "b", T0 + timedelta(seconds=5), CURRENT, inp=9000, read=1000)
    # Measured drop: 6000 - 1000 = 5000. Aligned prefix: 10000 tokens * 33/35, less the read.
    assert bust(store, "b").est_tokens_lost == int(10000 * ALIGNED) - 1000


def test_warm_cache_keeps_the_measured_drop_when_larger(store: RequestStore) -> None:
    send(store, GEMINI, "a", T0, PREDECESSOR, inp=1000, read=9000)
    send(store, GEMINI, "b", T0 + timedelta(seconds=5), CURRENT, inp=500, read=1000)
    # The aligned prefix (about 1,400 tokens) is under Gemini's 4,096 minimum, so it counts 0.
    assert bust(store, "b").est_tokens_lost == 8000


def test_estimate_failure_keeps_the_event_and_the_measured_drop(
    store: RequestStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object) -> int:
        raise RuntimeError("estimate")

    monkeypatch.setattr(pcg.lineage, "aligned_prefix_tokens", boom)
    analysis_errors.reset()
    send(store, GEMINI, "a", T0, PREDECESSOR, inp=8000, read=0)
    send(store, GEMINI, "b", T0 + timedelta(seconds=5), CURRENT, inp=10000, read=0)
    assert bust(store, "b").est_tokens_lost == 0
    assert analysis_errors.snapshot().get("tokens_lost") == 1


def test_explicit_breakpoint_is_unchanged(store: RequestStore) -> None:
    model = "claude-sonnet-5-5"
    send(store, ANTHROPIC, "a", T0, PREDECESSOR, inp=100, read=0, write=7900, model=model)
    later = T0 + timedelta(seconds=5)
    send(store, ANTHROPIC, "b", later, CURRENT, inp=10000, read=0, write=0, model=model)
    # Read + write of the predecessor minus this read, as before.
    assert bust(store, "b").est_tokens_lost == 7900


def test_aligned_prefix_tokens_edges() -> None:
    current = record("b", T0, inp=10000, read=0, write=None, model="m")
    segments = rows("b", CURRENT)
    assert aligned_prefix_tokens(current, segments, 3, 4096) == int(10000 * ALIGNED)
    # A longer predecessor: all of this request lines up with it.
    assert aligned_prefix_tokens(current, segments, 10, 4096) == 10000
    assert aligned_prefix_tokens(current, segments, 0, 4096) is None
    assert aligned_prefix_tokens(current, [], 3, 4096) is None
    unknown = replace(current, input_tokens=None)
    assert aligned_prefix_tokens(unknown, segments, 3, 4096) is None
