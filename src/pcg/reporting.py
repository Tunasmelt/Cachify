"""Read-only reporting over recorded requests (REQ-BD-08, REQ-OBS-02 partial).

The CLI opens the database read-only (G3 security item) and never runs migrations. Prompt text
appears only as stored bust excerpts (``full`` log mode), is hidden once ``expires_at`` has
passed, and has control characters escaped before it reaches a terminal.
"""

import re
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import Engine, create_engine, select
from sqlalchemy.engine import make_url

from pcg.store import bust_events, requests

NO_SESSION = "(no session)"


class ReportError(ValueError):
    """A user-facing problem (bad --since, missing database, unsupported URL)."""


def read_only_engine(db_url: str) -> Engine:
    """An engine that cannot write: SQLite opened with ``mode=ro``, Postgres with read-only
    transactions. Never creates the database."""
    url = make_url(db_url)
    if url.get_backend_name() == "sqlite":
        database = url.database
        if not database or database == ":memory:":
            raise ReportError("an in-memory SQLite database has nothing to report")
        path = Path(database).resolve()
        if not path.is_file():
            raise ReportError(f"database not found: {path}")
        uri = f"{path.as_uri()}?mode=ro"
        return create_engine(
            "sqlite://", creator=lambda: sqlite3.connect(uri, uri=True, check_same_thread=False)
        )
    if url.get_backend_name() == "postgresql":
        return create_engine(url, connect_args={"options": "-c default_transaction_read_only=on"})
    raise ReportError(f"unsupported database backend: {url.get_backend_name()}")


_SINCE = re.compile(r"^(\d+)([smhd])$")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


def parse_since(value: str, now: datetime) -> datetime:
    """``90s``, ``30m``, ``1h``, ``7d``, or an ISO-8601 time (UTC if no offset)."""
    match = _SINCE.match(value.strip())
    if match:
        amount, unit = int(match.group(1)), match.group(2)
        return now - timedelta(**{_UNITS[unit]: amount})
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError as error:
        raise ReportError(
            f"--since must look like 30m, 1h, 7d or an ISO time: {value!r}"
        ) from error
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def safe_text(text: str) -> str:
    """Escape control and format characters (terminal escape sequences, bidi overrides) except
    newlines, so stored prompt text cannot drive the terminal."""
    return "".join(
        char
        if char == "\n" or not unicodedata.category(char).startswith("C")
        else char.encode("unicode_escape").decode("ascii")
        for char in text
    )


@dataclass(frozen=True)
class RequestRow:
    id: str
    created_at: str
    session: str
    model: str
    input_tokens: int | None
    cache_write_tokens: int | None
    cache_read_tokens: int | None
    classification: str | None
    diagnosis: str | None


@dataclass(frozen=True)
class BustRow:
    created_at: str
    request_id: str
    session: str
    model: str
    diagnosis: str
    segment_idx: int | None
    est_tokens_lost: int | None
    diff_excerpt: str | None  # None when never stored or already expired


@dataclass
class SessionStats:
    session: str
    requests: int = 0
    classes: Counter[str] = field(default_factory=Counter)
    read_tokens: int = 0
    prompt_tokens: int = 0  # prompts whose cache read is known: uncached + write + read
    busts: int = 0
    tokens_lost: int = 0

    @property
    def hit_ratio(self) -> float | None:
        return self.read_tokens / self.prompt_tokens if self.prompt_tokens else None


@dataclass(frozen=True)
class Report:
    sessions: tuple[SessionStats, ...]
    total: SessionStats
    diagnoses: Counter[str]
    busts: tuple[BustRow, ...]

    @property
    def classified(self) -> int:
        return sum(self.total.classes.values())

    @property
    def unexplained_rate(self) -> float | None:
        classified = self.classified
        return self.total.classes["UNEXPLAINED"] / classified if classified else None


def load_requests(
    engine: Engine, *, since: datetime | None = None, session: str | None = None
) -> list[RequestRow]:
    query = select(
        requests.c.id,
        requests.c.created_at,
        requests.c.session_id,
        requests.c.model,
        requests.c.input_tokens,
        requests.c.cache_write_tokens,
        requests.c.cache_read_tokens,
        requests.c.classification,
        requests.c.diagnosis,
    ).order_by(requests.c.created_at)
    if since is not None:
        query = query.where(requests.c.created_at >= since.astimezone(UTC).isoformat())
    if session is not None:
        query = query.where(requests.c.session_id == session)
    with engine.connect() as connection:
        return [
            RequestRow(
                id=row.id,
                created_at=row.created_at,
                session=row.session_id or NO_SESSION,
                model=row.model,
                input_tokens=row.input_tokens,
                cache_write_tokens=row.cache_write_tokens,
                cache_read_tokens=row.cache_read_tokens,
                classification=row.classification,
                diagnosis=row.diagnosis,
            )
            for row in connection.execute(query)
        ]


def load_busts(
    engine: Engine,
    *,
    now: datetime | None,
    since: datetime | None = None,
    session: str | None = None,
    limit: int | None = None,
) -> list[BustRow]:
    """Newest first. Excerpts past ``expires_at`` at ``now`` are hidden; ``now=None`` keeps them
    all (only for a temporary fixture replay, where no retention applies)."""
    query = (
        select(
            bust_events.c.created_at,
            bust_events.c.request_id,
            bust_events.c.diagnosis,
            bust_events.c.segment_idx,
            bust_events.c.est_tokens_lost,
            bust_events.c.diff_excerpt,
            bust_events.c.expires_at,
            requests.c.session_id,
            requests.c.model,
        )
        .join(requests, requests.c.id == bust_events.c.request_id)
        .order_by(bust_events.c.created_at.desc())
    )
    if since is not None:
        query = query.where(bust_events.c.created_at >= since.astimezone(UTC).isoformat())
    if session is not None:
        query = query.where(requests.c.session_id == session)
    if limit is not None:
        query = query.limit(limit)
    current = None if now is None else now.astimezone(UTC)
    with engine.connect() as connection:
        rows = list(connection.execute(query))
    return [
        BustRow(
            created_at=row.created_at,
            request_id=row.request_id,
            session=row.session_id or NO_SESSION,
            model=row.model,
            diagnosis=row.diagnosis,
            segment_idx=row.segment_idx,
            est_tokens_lost=row.est_tokens_lost,
            diff_excerpt=(
                row.diff_excerpt
                if current is None
                or row.expires_at is None
                or datetime.fromisoformat(row.expires_at) > current
                else None
            ),
        )
        for row in rows
    ]


def _add(stats: SessionStats, row: RequestRow) -> None:
    stats.requests += 1
    if row.classification is not None:
        stats.classes[row.classification] += 1
    if row.cache_read_tokens is not None and row.input_tokens is not None:
        stats.read_tokens += row.cache_read_tokens
        stats.prompt_tokens += (
            row.input_tokens + row.cache_read_tokens + (row.cache_write_tokens or 0)
        )


def build_report(rows: Sequence[RequestRow], busts: Sequence[BustRow]) -> Report:
    by_session: dict[str, SessionStats] = {}
    total = SessionStats("TOTAL")
    for row in rows:
        _add(by_session.setdefault(row.session, SessionStats(row.session)), row)
        _add(total, row)
    diagnoses: Counter[str] = Counter()
    for bust in busts:
        diagnoses[bust.diagnosis] += 1
        lost = bust.est_tokens_lost or 0
        for stats in (by_session.get(bust.session), total):
            if stats is not None:
                stats.busts += 1
                stats.tokens_lost += lost
    return Report(tuple(by_session.values()), total, diagnoses, tuple(busts))


# --- rendering -----------------------------------------------------------------------------


def _ratio(value: float | None) -> str:
    return "-" if value is None else f"{value:.1%}"


def _cost(tokens: int, usd_per_mtok: float | None) -> str:
    return "" if usd_per_mtok is None else f"  ~${tokens * usd_per_mtok / 1_000_000:,.4f}"


def render_busts(busts: Sequence[BustRow], usd_per_mtok: float | None = None) -> str:
    if not busts:
        return "No busts."
    lines: list[str] = []
    for bust in busts:
        where = "-" if bust.segment_idx is None else f"segment {bust.segment_idx}"
        lost = "?" if bust.est_tokens_lost is None else f"{bust.est_tokens_lost:,}"
        lines.append(
            f"{bust.created_at}  {safe_text(bust.session)}  {safe_text(bust.model)}  "
            f"{bust.diagnosis}  {where}  {lost} tokens lost"
            + _cost(bust.est_tokens_lost or 0, usd_per_mtok)
        )
        if bust.diff_excerpt:
            lines.extend("    " + part for part in safe_text(bust.diff_excerpt).split("\n"))
    return "\n".join(lines)


def render_report(report: Report, usd_per_mtok: float | None = None) -> str:
    header = f"{'Session':<24} {'Requests':>8} {'Hit ratio':>9} {'Busts':>5} {'Tokens lost':>11}"
    lines = [header, "-" * len(header)]
    for stats in (*report.sessions, report.total):
        name = safe_text(stats.session)
        name = name if len(name) <= 24 else name[:23] + "…"
        lines.append(
            f"{name:<24} {stats.requests:>8} {_ratio(stats.hit_ratio):>9} "
            f"{stats.busts:>5} {stats.tokens_lost:>11,}" + _cost(stats.tokens_lost, usd_per_mtok)
        )
    classes = ", ".join(f"{name} {count}" for name, count in sorted(report.total.classes.items()))
    lines += [
        "",
        f"Classes: {classes or '-'}",
        f"UNEXPLAINED: {report.total.classes['UNEXPLAINED']} of {report.classified} "
        f"classified ({_ratio(report.unexplained_rate)})",
    ]
    if report.diagnoses:
        diagnosed = ", ".join(f"{name} {count}" for name, count in sorted(report.diagnoses.items()))
        lines.append(f"Busts by diagnosis: {diagnosed}")
    lines += ["", "Busts:", render_busts(report.busts, usd_per_mtok)]
    return "\n".join(lines)


def report_json(report: Report) -> dict[str, object]:
    def session(stats: SessionStats) -> dict[str, object]:
        return {
            "session": stats.session,
            "requests": stats.requests,
            "hit_ratio": stats.hit_ratio,
            "busts": stats.busts,
            "tokens_lost": stats.tokens_lost,
            "classes": dict(stats.classes),
        }

    return {
        "sessions": [session(stats) for stats in report.sessions],
        "total": session(report.total),
        "unexplained_rate": report.unexplained_rate,
        "busts_by_diagnosis": dict(report.diagnoses),
        "busts": [busts_json(bust) for bust in report.busts],
    }


def busts_json(bust: BustRow) -> dict[str, object]:
    return {
        "created_at": bust.created_at,
        "request_id": bust.request_id,
        "session": bust.session,
        "model": bust.model,
        "diagnosis": bust.diagnosis,
        "segment_idx": bust.segment_idx,
        "est_tokens_lost": bust.est_tokens_lost,
        "diff_excerpt": bust.diff_excerpt,
    }


__all__ = [
    "NO_SESSION",
    "BustRow",
    "Report",
    "ReportError",
    "RequestRow",
    "SessionStats",
    "build_report",
    "busts_json",
    "load_busts",
    "load_requests",
    "parse_since",
    "read_only_engine",
    "render_busts",
    "render_report",
    "report_json",
    "safe_text",
]
