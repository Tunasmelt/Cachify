"""Gateway overhead benchmark for REQ-GW-04 (M6.2, gate G6).

    python bench/latency.py --assert-p95-ms 15
    python bench/latency.py --gemini-live --requests 40      # needs PCG_GEMINI_API_KEY

The real gateway (``create_app``) is served by uvicorn on a free localhost port and called over
HTTP, one request at a time, on the cache-miss path with request records on. The gateway's
upstream transport is wrapped so the benchmark knows exactly how long each upstream call took,
from sending the request until the last response byte was read. Overhead per request is

    client-observed time - upstream time - embedding time (semantic scenario only)

so it counts the client-to-gateway hop, uvicorn, routing, parsing, segmenting, hashing, lineage
lookups and relaying, and it stays accurate when the upstream's own latency varies (``--gemini-
live``). Records are written after the response, as in production, so their cost shows up as
contention on later requests, not inside the request that caused them.

Scenarios: every wire format, plain and streamed, against an in-process mock upstream that
answers with recorded provider responses; plus ``semantic`` (anthropic, semantic cache on, every
request a miss) with a hashing embedder whose time is excluded, as REQ-GW-04 allows.
``--gemini-live`` runs the gemini scenarios against the real API instead.

Prompt content never leaves the process except to the upstream; nothing is printed but timings.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI

from pcg.config import Settings
from pcg.gateway import create_app
from pcg.vectorstore import InMemoryVectorStore

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
SALT = "b" * 32
GEMINI_BASE = "https://generativelanguage.googleapis.com"
GEMINI_LIVE_MODEL = "gemini-3.5-flash-lite"
MOCK_GEMINI_MODEL = "gemini-3.5-flash"
FAKE_KEY = "bench-not-a-real-key"
EMBED_DIM = 384


# --- timing hooks ---------------------------------------------------------------------------


class Clock:
    """Upstream and embedding durations, one per request in arrival order. Requests are
    sequential, and both finish before the gateway sends the response's last byte."""

    def __init__(self) -> None:
        self.upstream_s: list[float] = []
        self.embed_s: list[float] = []


class TimedStream(httpx.AsyncByteStream):
    def __init__(self, inner: httpx.AsyncByteStream, started: float, clock: Clock) -> None:
        self._inner = inner
        self._started = started
        self._clock = clock
        self._done = False

    def _finish(self) -> None:
        if not self._done:
            self._done = True
            self._clock.upstream_s.append(time.perf_counter() - self._started)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._inner:
            yield chunk
        self._finish()

    async def aclose(self) -> None:
        self._finish()
        await self._inner.aclose()


class TimedTransport(httpx.AsyncBaseTransport):
    """Times each upstream call from send to the last body byte."""

    def __init__(self, inner: httpx.AsyncBaseTransport, clock: Clock) -> None:
        self._inner = inner
        self._clock = clock

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        started = time.perf_counter()
        response = await self._inner.handle_async_request(request)
        try:
            response.content  # noqa: B018 - only asks whether the body is already read
        except httpx.ResponseNotRead:
            pass
        else:
            # A mock transport returns the body already read: the upstream call is over.
            self._clock.upstream_s.append(time.perf_counter() - started)
            return response
        stream = response.stream
        if not isinstance(stream, httpx.AsyncByteStream):
            raise TypeError("upstream response stream is not async")
        response.stream = TimedStream(stream, started, self._clock)
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


class HashingEmbedder:
    """Deterministic bag-of-words vectors of a realistic size; its time is excluded."""

    model_id = "bench/hashing"
    dim = EMBED_DIM

    def __init__(self, clock: Clock) -> None:
        self._clock = clock

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        started = time.perf_counter()
        vectors = []
        for text in texts:
            vector = [0.0] * EMBED_DIM
            for word in text.lower().split():
                vector[
                    int(hashlib.blake2b(word.encode(), digest_size=4).hexdigest(), 16) % EMBED_DIM
                ] += 1
            norm = math.sqrt(sum(v * v for v in vector)) or 1.0
            vectors.append([v / norm for v in vector])
        self._clock.embed_s.append(time.perf_counter() - started)
        return vectors


# --- mock upstream --------------------------------------------------------------------------

MOCK_BODIES: dict[tuple[str, bool], tuple[str, str]] = {
    ("anthropic-messages", False): ("anthropic/response_plain.json", "application/json"),
    ("anthropic-messages", True): ("anthropic/stream_plain.sse", "text/event-stream"),
    ("openai-chat", False): ("openai_chat/response_plain.json", "application/json"),
    ("openai-chat", True): ("openai_chat/stream_plain.sse", "text/event-stream"),
    ("openai-responses", False): ("openai_responses/response_plain.json", "application/json"),
    ("openai-responses", True): ("openai_responses/stream_plain.sse", "text/event-stream"),
    ("gemini", False): ("gemini/response_plain.json", "application/json"),
    ("gemini", True): ("gemini/stream_plain.sse", "text/event-stream"),
}


def mock_transport(wire: str) -> httpx.MockTransport:
    bodies = {
        stream: ((FIXTURES / name).read_bytes(), kind)
        for (fmt, stream), (name, kind) in MOCK_BODIES.items()
        if fmt == wire
    }

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content) if request.content else {}
        stream = bool(payload.get("stream")) or ":streamGenerateContent" in request.url.path
        body, kind = bodies[stream]
        return httpx.Response(200, content=body, headers={"content-type": kind})

    return httpx.MockTransport(handler)


# --- realistic agent prompts ----------------------------------------------------------------

TOOL_NAMES = ["read_file", "write_file", "search_code", "run_tests", "list_dir", "git_diff"]
SYSTEM = (
    "You are a coding agent working in a large Python repository. Read before you edit, keep "
    "changes small, run the tests after every edit and explain each change in one sentence. "
) * 30  # about 5 KB, typical of an agent system prompt


def turns(count: int, nonce: str) -> list[tuple[str, str]]:
    out = [
        (
            f"Step {i}: look at module_{i}.py and tell me what the function handle_{i} does. "
            + "It is called from several places and has grown over time. " * 4,
            f"handle_{i} validates the payload, calls the store and maps errors to responses. "
            + "It could be split into three smaller functions. " * 3,
        )
        for i in range(count)
    ]
    # Mostly unique words, so the final turn never matches an earlier one: always a miss,
    # for the provider cache and for the semantic cache.
    unique = " ".join(hashlib.sha256(f"{nonce}{i}".encode()).hexdigest()[:8] for i in range(40))
    out[-1] = (f"{unique} {out[-1][0]}", out[-1][1])
    return out


def anthropic_body(nonce: str, stream: bool) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    for user, reply in turns(12, nonce):
        messages += [{"role": "user", "content": user}, {"role": "assistant", "content": reply}]
    messages.pop()
    return {
        "model": "claude-sonnet-5-5",
        "max_tokens": 1024,
        "stream": stream,
        "cache_control": {"type": "ephemeral"},
        "tools": [
            {"name": n, "description": f"Tool {n}.", "input_schema": {"type": "object"}}
            for n in TOOL_NAMES
        ],
        "system": SYSTEM,
        "messages": messages,
    }


def chat_body(nonce: str, stream: bool) -> dict[str, Any]:
    messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM}]
    for user, reply in turns(12, nonce):
        messages += [{"role": "user", "content": user}, {"role": "assistant", "content": reply}]
    messages.pop()
    body: dict[str, Any] = {
        "model": "gpt-6-sol",
        "stream": stream,
        "tools": [
            {"type": "function", "function": {"name": n, "parameters": {"type": "object"}}}
            for n in TOOL_NAMES
        ],
        "messages": messages,
    }
    if stream:
        body["stream_options"] = {"include_usage": True}
    return body


def responses_body(nonce: str, stream: bool) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for user, reply in turns(12, nonce):
        items += [{"role": "user", "content": user}, {"role": "assistant", "content": reply}]
    items.pop()
    return {
        "model": "gpt-6-sol",
        "stream": stream,
        "tools": [
            {"type": "function", "name": n, "parameters": {"type": "object"}} for n in TOOL_NAMES
        ],
        "instructions": SYSTEM,
        "input": items,
    }


def gemini_body(nonce: str, stream: bool, live: bool) -> dict[str, Any]:
    del stream
    count = 2 if live else 12  # keep live requests cheap
    contents: list[dict[str, Any]] = []
    for user, reply in turns(count, nonce):
        contents += [
            {"role": "user", "parts": [{"text": user}]},
            {"role": "model", "parts": [{"text": reply}]},
        ]
    contents.pop()
    system = "Answer in at most five words." if live else SYSTEM
    return {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": contents,
        "generationConfig": {"maxOutputTokens": 32 if live else 1024},
    }


# --- scenarios ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Scenario:
    name: str
    wire: str
    stream: bool
    semantic: bool = False


SCENARIOS = [
    Scenario(f"{wire}{'-stream' if stream else ''}", wire, stream)
    for wire in ("anthropic-messages", "openai-chat", "openai-responses", "gemini")
    for stream in (False, True)
] + [Scenario("anthropic-messages-semantic", "anthropic-messages", False, semantic=True)]


def route(scenario: Scenario, live: bool) -> tuple[str, dict[str, str]]:
    if scenario.wire == "anthropic-messages":
        return "/v1/messages", {"x-api-key": FAKE_KEY, "anthropic-version": "2023-06-01"}
    if scenario.wire == "openai-chat":
        return "/v1/chat/completions", {"authorization": f"Bearer {FAKE_KEY}"}
    if scenario.wire == "openai-responses":
        return "/v1/responses", {"authorization": f"Bearer {FAKE_KEY}"}
    model = GEMINI_LIVE_MODEL if live else MOCK_GEMINI_MODEL
    key = os.environ.get("PCG_GEMINI_API_KEY", "") if live else FAKE_KEY
    method = "streamGenerateContent?alt=sse" if scenario.stream else "generateContent"
    return f"/v1beta/models/{model}:{method}", {"x-goog-api-key": key}


def body_for(scenario: Scenario, nonce: str, live: bool) -> dict[str, Any]:
    builders: dict[str, Callable[[str, bool], dict[str, Any]]] = {
        "anthropic-messages": anthropic_body,
        "openai-chat": chat_body,
        "openai-responses": responses_body,
    }
    if scenario.wire == "gemini":
        return gemini_body(nonce, scenario.stream, live)
    return builders[scenario.wire](nonce, scenario.stream)


# --- server ---------------------------------------------------------------------------------


def gateway_app(scenario: Scenario, live: bool, clock: Clock, db_path: Path) -> FastAPI:
    base = GEMINI_BASE if live else "http://upstream.invalid"
    auth = {
        "anthropic-messages": "x-api-key",
        "openai-chat": "bearer",
        "openai-responses": "bearer",
        "gemini": "x-goog-api-key",
    }[scenario.wire]
    settings = Settings(
        _env_file=None,
        upstreams={"up": {"wire_format": scenario.wire, "base_url": base, "auth_style": auth}},
        default_upstream="up",
        tenant_hash_salt=SALT,
        semantic_cache=scenario.semantic,
    )
    inner: httpx.AsyncBaseTransport = (
        httpx.AsyncHTTPTransport() if live else mock_transport(scenario.wire)
    )
    return create_app(
        settings,
        transport=TimedTransport(inner, clock),
        db_url=f"sqlite:///{db_path.as_posix()}",
        embedder=HashingEmbedder(clock) if scenario.semantic else None,
        vector_store=InMemoryVectorStore(EMBED_DIM) if scenario.semantic else None,
    )


@contextmanager
def served(app: Any, shutdown_s: float = 60) -> Iterator[int]:
    """Serve ``app`` with uvicorn on a free localhost port in a background thread; yields the
    port. On exit the server shuts down (running the app's lifespan shutdown) before returning."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # As uvicorn does for a socket it binds itself: accepted connections inherit it on Linux.
    # Without it, Nagle and delayed ACKs add about 40 ms to every keep-alive request.
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.bind(("127.0.0.1", 0))
    config = uvicorn.Config(app, log_level="warning", access_log=False, lifespan="on")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=lambda: asyncio.run(server.serve(sockets=[sock])), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started:
            if time.monotonic() > deadline or not thread.is_alive():
                raise RuntimeError("server did not start")
            time.sleep(0.01)
        yield sock.getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(timeout=shutdown_s)
        sock.close()
        if thread.is_alive():
            raise RuntimeError("server did not shut down")


# --- measurement ----------------------------------------------------------------------------


def percentile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return math.nan
    rank = q / 100 * (len(ordered) - 1)
    low, high = math.floor(rank), math.ceil(rank)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


@dataclass(frozen=True)
class Result:
    scenario: str
    requests: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    mean_ms: float
    upstream_p50_ms: float
    body_kb: float

    def as_dict(self) -> dict[str, Any]:
        return {k: round(v, 3) if isinstance(v, float) else v for k, v in self.__dict__.items()}


def client_run(port: int, scenario_name: str, live: bool, total: int) -> dict[str, Any]:
    """The client side, in its own process: send ``total`` requests one at a time and time each
    from send to last byte. Running in its own process keeps the client's CPU and GIL use out
    of the gateway's process, as with a real client."""
    scenario = next(s for s in SCENARIOS if s.name == scenario_name)
    path, headers = route(scenario, live)
    totals: list[float] = []
    sizes: list[int] = []
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=120) as client:
        for _ in range(total):
            body = json.dumps(body_for(scenario, uuid.uuid4().hex, live)).encode()
            started = time.perf_counter()
            with client.stream(
                "POST", path, content=body, headers={**headers, "content-type": "application/json"}
            ) as response:
                for _ in response.iter_bytes():
                    pass
            totals.append(time.perf_counter() - started)
            sizes.append(len(body))
            if response.status_code != 200:
                return {"error": f"{scenario.name}: gateway answered {response.status_code}"}
    return {"totals": totals, "sizes": sizes}


def run_scenario(scenario: Scenario, count: int, warmup: int, live: bool) -> Result:
    clock = Clock()
    total = warmup + count
    with tempfile.TemporaryDirectory(prefix="pcg-bench-") as directory:
        db_path = Path(directory) / "bench.db"
        with served(gateway_app(scenario, live, clock, db_path)) as port:
            config = json.dumps({"port": port, "scenario": scenario.name, "live": live, "n": total})
            # Our own interpreter running this file; the config is built above, not user input.
            process = subprocess.run(  # noqa: S603
                [sys.executable, str(Path(__file__).resolve()), "--client", config],
                capture_output=True,
                text=True,
                check=False,
            )
    try:
        report = json.loads(process.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as error:
        raise RuntimeError(f"{scenario.name}: client failed: {process.stderr[-500:]}") from error
    if "error" in report:
        raise RuntimeError(report["error"])
    if len(clock.upstream_s) != total:
        raise RuntimeError(
            f"{scenario.name}: expected one upstream call per request,"
            f" got {len(clock.upstream_s)} for {total}"
        )
    embeds = clock.embed_s if scenario.semantic else [0.0] * total
    if len(embeds) != total:
        raise RuntimeError(f"{scenario.name}: expected one embedding per request")
    pairs = list(zip(report["totals"], clock.upstream_s, embeds, report["sizes"], strict=True))
    measured = pairs[warmup:]
    overheads = [(t - up - emb) * 1000 for t, up, emb, _ in measured]
    upstreams = [up * 1000 for _, up, _, _ in measured]
    return Result(
        scenario=scenario.name,
        requests=count,
        p50_ms=percentile(overheads, 50),
        p95_ms=percentile(overheads, 95),
        p99_ms=percentile(overheads, 99),
        max_ms=max(overheads),
        mean_ms=statistics.fmean(overheads),
        upstream_p50_ms=percentile(upstreams, 50),
        body_kb=statistics.fmean(size for _, _, _, size in measured) / 1024,
    )


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--client"]:  # internal: the client process of run_scenario
        config = json.loads(argv[1])
        report = client_run(config["port"], config["scenario"], config["live"], config["n"])
        print(json.dumps(report))
        return 0
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--requests", type=int, default=300, help="measured requests per scenario")
    parser.add_argument("--warmup", type=int, default=30, help="unmeasured requests first")
    parser.add_argument("--assert-p95-ms", type=float, default=None, help="fail above this p95")
    parser.add_argument("--scenario", action="append", help="run only these (repeatable)")
    parser.add_argument("--gemini-live", action="store_true", help="gemini against the real API")
    parser.add_argument("--json", action="store_true", help="print results as JSON")
    args = parser.parse_args(argv)
    logging.getLogger("alembic").setLevel(logging.WARNING)

    if args.requests < 1 or args.warmup < 0:
        parser.error("--requests must be at least 1 and --warmup at least 0")
    scenarios = SCENARIOS
    if args.gemini_live:
        if not os.environ.get("PCG_GEMINI_API_KEY"):
            parser.error("--gemini-live needs PCG_GEMINI_API_KEY in the environment")
        scenarios = [s for s in SCENARIOS if s.wire == "gemini"]
    if args.scenario:
        unknown = set(args.scenario) - {s.name for s in scenarios}
        if unknown:
            parser.error(f"unknown scenario: {', '.join(sorted(unknown))}")
        scenarios = [s for s in scenarios if s.name in args.scenario]

    results = [run_scenario(s, args.requests, args.warmup, args.gemini_live) for s in scenarios]
    worst = max(result.p95_ms for result in results)
    if args.json:
        print(
            json.dumps({"results": [r.as_dict() for r in results], "worst_p95_ms": round(worst, 3)})
        )
    else:
        mode = "live Gemini" if args.gemini_live else "mock upstream"
        print(f"Gateway overhead per request ({mode}, {args.requests} requests per scenario)")
        columns = " ".join(f"{name:>7}" for name in ("p50", "p95", "p99", "max"))
        print(f"{'scenario':32} {columns}  {'upstream p50':>12}  body")
        for r in results:
            print(
                f"{r.scenario:32} {r.p50_ms:7.2f} {r.p95_ms:7.2f} {r.p99_ms:7.2f} {r.max_ms:7.2f}"
                f"  {r.upstream_p50_ms:10.2f}ms  {r.body_kb:.0f} KB"
            )
        print(f"worst p95: {worst:.2f} ms")
    if args.assert_p95_ms is not None and worst > args.assert_p95_ms:
        print(f"FAIL: p95 overhead {worst:.2f} ms exceeds {args.assert_p95_ms} ms", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
