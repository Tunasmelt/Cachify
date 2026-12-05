"""Phase 6 hardening (M6.7, ADR-033): the retention job, upstream URL checks, log redaction."""

import logging
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from pcg import redact
from pcg import store as store_module
from pcg.config import Settings, check_base_url
from pcg.gateway import create_app, purge_expired_content
from pcg.store import RequestStore, bust_events, requests, segments, semantic_responses

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
SALT = "s" * 40
ADMIN = "hardening-admin-token-0123456789"


# --- retention job --------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path: Path) -> Iterator[RequestStore]:
    db = RequestStore(f"sqlite:///{(tmp_path / 'pcg.db').as_posix()}")
    db.migrate(quiet=True)
    yield db
    db.dispose()


def add_bust(store: RequestStore, event_id: str, excerpt: str | None, expires: datetime) -> None:
    with store.engine.begin() as connection:
        connection.execute(
            bust_events.insert().values(
                id=event_id,
                request_id=f"req-{event_id}",
                created_at=(expires - timedelta(hours=24)).isoformat(),
                segment_idx=0,
                diagnosis="VOLATILE_VALUE",
                diff_excerpt=excerpt,
                est_tokens_lost=10,
                expires_at=expires.isoformat(),
            )
        )


def add_body(store: RequestStore, entry_id: str, expires: datetime) -> None:
    with store.engine.begin() as connection:
        connection.execute(
            semantic_responses.insert().values(
                id=entry_id,
                created_at=(expires - timedelta(hours=1)).isoformat(),
                expires_at=expires.isoformat(),
                tenant_hash="t",
                scope="s",
                fingerprint="f",
                upstream="u",
                wire_format="anthropic-messages",
                model="m",
                policy_version="1",
                embed_model="e",
                body="{}",
            )
        )


def excerpts(store: RequestStore) -> dict[str, str | None]:
    with store.engine.connect() as connection:
        rows = connection.execute(select(bust_events.c.id, bust_events.c.diff_excerpt))
        return {row.id: row.diff_excerpt for row in rows}


def bodies(store: RequestStore) -> set[str]:
    with store.engine.connect() as connection:
        return set(connection.scalars(select(semantic_responses.c.id)))


def test_expired_excerpts_are_cleared_and_bust_events_kept(store: RequestStore) -> None:
    add_bust(store, "old", "- secret prompt text", NOW - timedelta(seconds=1))
    add_bust(store, "edge", "- expires right now", NOW)
    add_bust(store, "fresh", "- still within retention", NOW + timedelta(hours=1))
    add_bust(store, "hash-mode", None, NOW - timedelta(hours=1))

    assert store.purge_expired_excerpts(NOW.isoformat()) == 2
    assert excerpts(store) == {
        "old": None,
        "edge": None,
        "fresh": "- still within retention",
        "hash-mode": None,
    }
    assert store.purge_expired_excerpts(NOW.isoformat()) == 0


def test_retention_deletes_expired_bodies_only_when_the_semantic_cache_is_off(
    store: RequestStore,
) -> None:
    add_body(store, "expired", NOW - timedelta(minutes=1))
    add_body(store, "live", NOW + timedelta(minutes=1))
    add_bust(store, "old", "- text", NOW - timedelta(minutes=1))

    # On: the semantic cache's own cleanup removes bodies with their vectors.
    assert purge_expired_content(store, semantic_on=True, now=NOW) == (1, 0, 0)
    assert bodies(store) == {"expired", "live"}
    # Off: nothing else would ever remove them.
    assert purge_expired_content(store, semantic_on=False, now=NOW) == (0, 1, 0)
    assert bodies(store) == {"live"}


def test_retention_job_runs_at_startup(tmp_path: Path) -> None:
    db_url = f"sqlite:///{(tmp_path / 'pcg.db').as_posix()}"
    seeded = RequestStore(db_url)
    seeded.migrate(quiet=True)
    add_bust(seeded, "old", "- secret prompt text", datetime.now(UTC) - timedelta(hours=1))
    seeded.dispose()

    settings = Settings(_env_file=None, tenant_hash_salt=SALT)  # type: ignore[call-arg, arg-type]
    with TestClient(create_app(settings, db_url=db_url)):
        check = RequestStore(db_url)
        try:
            for _ in range(200):
                if excerpts(check) == {"old": None}:
                    break
                time.sleep(0.02)
            assert excerpts(check) == {"old": None}
        finally:
            check.dispose()


# --- request records retention (ADR-038) ----------------------------------------------------


def add_request(store: RequestStore, request_id: str, created: datetime) -> None:
    """A request with two segments and a bust event, as the gateway records them."""
    with store.engine.begin() as connection:
        connection.execute(
            requests.insert().values(
                id=request_id,
                created_at=created.isoformat(),
                tenant_hash="t",
                upstream="u",
                wire_format="anthropic-messages",
                cache_mode="explicit_breakpoint",
                model="m",
                stream=0,
                latency_ms=1.0,
                log_mode="hash",
            )
        )
        connection.execute(
            segments.insert(),
            [
                {
                    "request_id": request_id,
                    "idx": idx,
                    "kind": "system",
                    "raw_hash": "r",
                    "canon_hash": "c",
                    "byte_len": 10,
                    "has_breakpoint": False,
                }
                for idx in range(2)
            ],
        )
    add_bust(store, f"bust-{request_id}", None, created + timedelta(hours=24))
    with store.engine.begin() as connection:
        connection.execute(
            bust_events.update()
            .where(bust_events.c.id == f"bust-{request_id}")
            .values(request_id=request_id)
        )


def record_ids(store: RequestStore) -> tuple[set[str], set[str], set[str]]:
    with store.engine.connect() as connection:
        return (
            set(connection.scalars(select(requests.c.id))),
            set(connection.scalars(select(segments.c.request_id))),
            set(connection.scalars(select(bust_events.c.request_id))),
        )


def test_old_records_are_deleted_with_their_segments_and_bust_events(
    store: RequestStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_module, "_BATCH", 2)  # several batches
    cutoff = NOW - timedelta(days=30)
    old = [f"old-{n}" for n in range(5)]
    for n, request_id in enumerate(old):
        add_request(store, request_id, cutoff - timedelta(days=n, seconds=1))
    add_request(store, "edge", cutoff)
    add_request(store, "fresh", NOW - timedelta(hours=1))

    assert store.purge_old_records(cutoff.isoformat()) == 5
    kept = {"edge", "fresh"}
    assert record_ids(store) == (kept, kept, kept)
    assert store.purge_old_records(cutoff.isoformat()) == 0


def test_retention_job_deletes_records_only_with_a_window(store: RequestStore) -> None:
    add_request(store, "old", NOW - timedelta(days=31))
    add_request(store, "fresh", NOW - timedelta(days=29))
    assert purge_expired_content(store, semantic_on=True, now=NOW) == (0, 0, 0)
    assert record_ids(store)[0] == {"old", "fresh"}
    assert purge_expired_content(store, semantic_on=True, now=NOW, record_retention_d=30) == (
        0,
        0,
        1,
    )
    assert record_ids(store)[0] == {"fresh"}


def test_record_retention_setting() -> None:
    assert Settings(_env_file=None).record_retention_d == 30  # type: ignore[call-arg]
    assert Settings(_env_file=None, record_retention_d=0).record_retention_d == 0  # type: ignore[call-arg]
    assert Settings(_env_file=None, record_retention_d=1).record_retention_d == 1  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="record_retention_d must cover"):
        Settings(_env_file=None, record_retention_d=1, lineage_window_s=2 * 86400)  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="record_retention_d must cover"):
        Settings(_env_file=None, record_retention_d=2, autoprefix_cache_ttl_max_s=3 * 86400)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, record_retention_d=-1)  # type: ignore[call-arg]


def test_retention_job_deletes_old_records_at_startup(tmp_path: Path) -> None:
    db_url = f"sqlite:///{(tmp_path / 'pcg.db').as_posix()}"
    seeded = RequestStore(db_url)
    seeded.migrate(quiet=True)
    now = datetime.now(UTC)
    add_request(seeded, "old", now - timedelta(days=31))
    add_request(seeded, "fresh", now - timedelta(days=1))
    seeded.dispose()

    settings = Settings(_env_file=None, tenant_hash_salt=SALT)  # type: ignore[call-arg, arg-type]
    with TestClient(create_app(settings, db_url=db_url)):
        check = RequestStore(db_url)
        try:
            for _ in range(200):
                if record_ids(check)[0] == {"fresh"}:
                    break
                time.sleep(0.02)
            assert record_ids(check) == ({"fresh"}, {"fresh"}, {"fresh"})
        finally:
            check.dispose()


# --- upstream URLs (REQ-SEC-03) -------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://api.anthropic.com",
        "https://generativelanguage.googleapis.com/",
        "https://gateway.example.com:8443/v1",
        "http://localhost:11434",
        "http://127.0.0.1:8000",
        "http://[::1]:8000",
        "http://10.0.0.5",
        "http://192.168.1.20:8080",
        "http://ollama:11434",
        "http://host.docker.internal:18999",
        "http://upstream.invalid",
        "http://llm.lan",
        "http://testserver",
    ],
)
def test_accepted_upstream_urls(url: str) -> None:
    assert check_base_url(url) == url


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://api.openai.com", "plain http"),
        ("http://8.8.8.8", "plain http"),
        ("https://169.254.169.254/latest", "link-local"),
        ("http://169.254.169.254", "link-local"),
        ("https://[fe80::1]", "link-local"),
        ("https://[::ffff:169.254.169.254]", "link-local"),
        ("https://[fd00:ec2::254]", "metadata"),
        ("https://100.100.100.200", "metadata"),
        ("http://metadata.google.internal", "metadata host"),
        ("https://metadata", "metadata host"),
        ("https://0.0.0.0", "unspecified"),
        ("https://224.0.0.1", "link-local"),
        ("ftp://api.anthropic.com", "must start with"),
        ("file:///etc/passwd", "must start with"),
        ("api.anthropic.com", "must start with"),
        ("https://user:pass@api.anthropic.com", "credentials"),
        ("https://api.anthropic.com/?key=abc", "query"),
        ("https://api.anthropic.com/#x", "query"),
        ("https://", "host"),
        ("https://api.anthropic.com:99999", "Port"),
    ],
)
def test_refused_upstream_urls(url: str, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        check_base_url(url)


def test_allow_http_opts_in_for_a_public_host_but_never_for_metadata() -> None:
    assert check_base_url("http://api.example.com", allow_http=True)
    with pytest.raises(ValueError, match="link-local"):
        check_base_url("http://169.254.169.254", allow_http=True)


def test_settings_refuse_a_bad_upstream_at_startup() -> None:
    upstream = {"wire_format": "anthropic-messages", "auth_style": "x-api-key"}
    with pytest.raises(ValidationError, match="plain http"):
        Settings(_env_file=None, upstreams={"p": {**upstream, "base_url": "http://api.x.com"}})  # type: ignore[call-arg, dict-item]
    ok = Settings(  # type: ignore[call-arg]
        _env_file=None,
        upstreams={"p": {**upstream, "base_url": "http://api.x.com", "allow_http": True}},  # type: ignore[dict-item]
    )
    assert ok.upstreams["p"].allow_http


# --- log redaction --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "hidden"),
    [
        ("upstream said: invalid x-api-key sk-ant-api03-abcdefghijklmnop", "sk-ant-api03"),
        ("Incorrect API key provided: sk-proj-ABCDEFGHIJKLMNOPQRST", "sk-proj-ABCD"),
        # Built at runtime and low-entropy, so secret scanners do not flag the test itself.
        ("quota exceeded for " + "AIza" + "B" * 35, "AIzaBBBB"),
        ("GET https://x.googleapis.com/v1?key=" + "k" * 20, "k" * 20),
        ("authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig", "eyJhbGci"),
        ("headers={'x-goog-api-key': 'not-a-google-format-key'}", "not-a-google"),
        ("POST /v1?api_key=plainvalue123&alt=sse", "plainvalue123"),
    ],
)
def test_redact_hides_key_shapes(text: str, hidden: str) -> None:
    out = redact.redact(text)
    assert hidden not in out and redact.REDACTED in out


def test_redact_hides_configured_secrets_and_keeps_ordinary_text() -> None:
    assert redact.redact(f"token {ADMIN} used", [ADMIN]) == "token [REDACTED] used"
    plain = "semantic cleanup bodies=3 vectors=3 component=semantic_lookup error=TimeoutError"
    assert redact.redact(plain) == plain


def test_gateway_scrubs_its_secrets_from_logs(caplog: pytest.LogCaptureFixture) -> None:
    settings = Settings(_env_file=None, admin_token=ADMIN, tenant_hash_salt=SALT)  # type: ignore[call-arg, arg-type]
    create_app(settings, db_url="sqlite://")
    caplog.set_level(logging.INFO)
    child = logging.getLogger("pcg.gateway")
    child.info("admin %s salt %s key %s", ADMIN, SALT, "sk-ant-api03-zzzzzzzzzzzz")
    try:
        raise RuntimeError(f"upstream echoed {ADMIN}")
    except RuntimeError:
        logging.getLogger("httpx").exception("failed")
    text = caplog.text
    assert ADMIN not in text and SALT not in text and "sk-ant-api03" not in text
    assert text.count(redact.REDACTED) >= 4
    # One filter per logger, however many apps are created.
    create_app(settings, db_url="sqlite://")
    assert sum(isinstance(f, redact.RedactingFilter) for f in child.filters) == 1


def _access_record(path: str) -> logging.LogRecord:
    # The shape uvicorn's h11/httptools protocols log on "uvicorn.access".
    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:50000", "POST", path, "1.1", 200),
        None,
    )


def test_uvicorn_access_lines_still_format_after_redaction() -> None:
    from uvicorn.logging import AccessFormatter

    flt = redact.RedactingFilter([ADMIN])
    formatter = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s')

    plain = _access_record("/u/gemini/v1beta/models/m:streamGenerateContent?alt=sse")
    args = plain.args
    assert flt.filter(plain)
    assert plain.args is args  # nothing to hide: the record is untouched
    assert formatter.format(plain).endswith('streamGenerateContent?alt=sse HTTP/1.1" 200 OK')

    leaky = _access_record("/v1beta/models/m:generateContent?key=" + "k" * 24)
    assert flt.filter(leaky)
    line = formatter.format(leaky)
    assert "k" * 24 not in line and redact.REDACTED in line
    assert line.endswith('" 200 OK')  # the status code is still an int for the formatter


def test_a_secret_split_between_message_and_argument_is_still_hidden() -> None:
    flt = redact.RedactingFilter()
    record = logging.LogRecord(
        "pcg.gateway", logging.INFO, __file__, 1, "retry with api_key=%s", ("plainvalue123",), None
    )
    assert flt.filter(record)
    assert "plainvalue123" not in record.getMessage()
    assert redact.REDACTED in record.getMessage()


def test_configured_secret_in_a_non_string_argument_is_hidden() -> None:
    class Holder:
        def __str__(self) -> str:
            return f"holder({ADMIN})"

    flt = redact.RedactingFilter([ADMIN])
    record = logging.LogRecord(
        "pcg.gateway", logging.INFO, __file__, 1, "%s for %d", (Holder(), 3), None
    )
    assert flt.filter(record)
    assert ADMIN not in record.getMessage()
    assert record.args is not None and record.args[1] == 3
