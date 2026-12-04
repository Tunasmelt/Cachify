"""``pcg`` command line: ``serve``, ``report`` and ``busts`` (M3.3, REQ-BD-08).

``report`` and ``busts`` open the database read-only and never migrate it. ``report --fixture``
replays a JSONL trace into a temporary database instead (see ``pcg.replay``) and exits 1 if any
line's ``expect`` does not match.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from sqlalchemy.exc import SQLAlchemyError

from pcg.config import get_settings
from pcg.replay import TraceError, replay
from pcg.reporting import (
    ReportError,
    build_report,
    busts_json,
    load_busts,
    load_requests,
    parse_since,
    read_only_engine,
    render_busts,
    render_report,
    report_json,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pcg", description="Prompt cache gateway")
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser("serve", help="run the gateway")
    serve.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    serve.add_argument("--port", type=int, default=8080)

    def add_common(command: argparse.ArgumentParser, since_default: str | None) -> None:
        command.add_argument("--db", help="database URL (default PCG_DB_URL)")
        command.add_argument("--session", help="only this x-pcg-session")
        command.add_argument(
            "--since",
            default=since_default,
            help="30m, 1h, 7d or an ISO time"
            + (f" (default {since_default})" if since_default else ""),
        )
        command.add_argument("--json", action="store_true", help="machine-readable output")
        command.add_argument(
            "--usd-per-mtok",
            type=float,
            help="estimate cost lost: USD per million tokens (uncached minus cached input price)",
        )

    report = commands.add_parser("report", help="per-session hit ratio, busts and tokens lost")
    add_common(report, None)
    report.add_argument("--fixture", type=Path, help="replay a JSONL trace instead of the DB")

    busts = commands.add_parser("busts", help="recent busts with diagnosis and excerpt")
    add_common(busts, "24h")
    busts.add_argument("--limit", type=int, default=50)
    return parser


def _serve(host: str, port: int) -> int:
    import uvicorn

    from pcg.gateway import create_app

    uvicorn.run(create_app(get_settings()), host=host, port=port)
    return 0


def _report(args: argparse.Namespace, now: datetime, out: TextIO) -> int:
    if args.fixture is not None:
        if args.db:
            raise ReportError("--fixture and --db cannot be combined")
        with replay(args.fixture) as result:
            # --since is relative to the end of the trace, not the wall clock.
            since = parse_since(args.since, result.ends_at) if args.since else None
            engine = result.store.engine
            report = build_report(
                load_requests(engine, since=since, session=args.session),
                load_busts(engine, now=None, since=since, session=args.session),
            )
            mismatches, checked = result.mismatches, result.checked
    else:
        since = parse_since(args.since, now) if args.since else None
        engine = read_only_engine(args.db or get_settings().db_url)
        try:
            report = build_report(
                load_requests(engine, since=since, session=args.session),
                load_busts(engine, now=now, since=since, session=args.session),
            )
        finally:
            engine.dispose()
        mismatches, checked = (), 0

    if args.json:
        payload = report_json(report)
        if args.fixture is not None:
            payload["expectations"] = {
                "checked": checked,
                "mismatches": [vars(mismatch) for mismatch in mismatches],
            }
        out.write(json.dumps(payload, indent=2) + "\n")
    else:
        out.write(render_report(report, args.usd_per_mtok) + "\n")
        if args.fixture is not None:
            out.write(
                f"\nExpectations: {checked - len({m.line for m in mismatches})} of "
                f"{checked} lines match\n"
            )
            for mismatch in mismatches:
                out.write(
                    f"  line {mismatch.line}: {mismatch.field} expected "
                    f"{mismatch.expected} got {mismatch.actual}\n"
                )
    return 1 if mismatches else 0


def _busts(args: argparse.Namespace, now: datetime, out: TextIO) -> int:
    if args.limit <= 0:
        raise ReportError("--limit must be positive")
    since = parse_since(args.since, now) if args.since else None
    engine = read_only_engine(args.db or get_settings().db_url)
    try:
        rows = load_busts(engine, now=now, since=since, session=args.session, limit=args.limit)
    finally:
        engine.dispose()
    if args.json:
        out.write(json.dumps([busts_json(row) for row in rows], indent=2) + "\n")
    else:
        out.write(render_busts(rows, args.usd_per_mtok) + "\n")
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    now: datetime | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    args = _parser().parse_args(argv)
    out = out or sys.stdout
    err = err or sys.stderr
    current = now or datetime.now(UTC)
    try:
        if args.command == "serve":
            return _serve(args.host, args.port)
        if args.command == "report":
            return _report(args, current, out)
        return _busts(args, current, out)
    except (ReportError, TraceError, OSError) as error:
        err.write(f"pcg: {error}\n")
        return 2
    except SQLAlchemyError as error:  # e.g. a database that predates the current schema
        err.write(f"pcg: database error ({type(error).__name__}); is it a pcg database?\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["main"]
