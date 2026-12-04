"""Savings from real agent runs through the gateway against live Gemini (M6.4, docs/SAVINGS.md).

    PCG_GEMINI_API_KEY=... python -m bench.agents --out bench/results/agents.json

Three runs, each through a fresh gateway (``create_app`` under uvicorn, SQLite records, the
semantic cache on with the pinned local embedder) against ``gemini-3.5-flash-lite``:

``naive``  A tool-using coding agent answers questions about this repository: it may list,
           search and read the repository's tracked files. It makes two common mistakes: the
           system instruction starts with the current time, and the tool declarations are
           re-emitted in a different order on every call.
``fixed``  The same agent and questions with both mistakes fixed: a stable system instruction
           and a stable tool order.
``faq``    A documentation assistant without tools, answering single-turn questions; each
           question is asked once, repeated verbatim in a new session, then paraphrased, as a
           team's users would.

The system instruction of every agent carries ``docs/ARCHITECTURE.md`` so prompts exceed the
model's 4,096-token implicit caching minimum. Every number comes from the gateway's own records
(``/pcg/metrics``, ``/pcg/busts``, ``pcg report``) and is cross-checked against the
``usageMetadata`` the provider returned to the agent. Nothing is printed or saved but counts.

Only files tracked by git under ``src/``, ``docs/``, ``migrations/`` and ``tests/`` (and the
README) can be read by the agent's tools, so nothing outside the public repository is sent.
"""

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from bench.latency import GEMINI_BASE, SALT, served
from pcg import cli
from pcg.config import Settings
from pcg.gateway import create_app

ROOT = Path(__file__).resolve().parent.parent
MODEL = "gemini-3.5-flash-lite"
ADMIN = "agents-bench-admin-token-0123456789"
# USD per 1M tokens, paid tier, Standard, aistudio.google.com/docs/pricing, read 2026-12-04.
PRICES = {"input": 0.30, "cache_read": 0.03, "output": 2.50}
READ_LIMIT = 6000  # characters returned by read_file
MAX_STEPS = 8  # model calls per task

ALLOWED_PREFIXES = ("src/", "docs/", "migrations/", "tests/")

CODING_TASKS = [
    "Which module and function decide whether a request may use the semantic cache, and what "
    "makes a request ineligible? Cite the file.",
    "How does the gateway pick a request's predecessor when no x-pcg-session header is sent?",
    "How is the tenant hash computed, and which setting keys it?",
    "What happens to a streamed response's record if the client disconnects mid-stream?",
]

FAQ = [
    (
        "What does the x-pcg-log header do?",
        "How can a client change the log mode for a single request?",
    ),
    (
        "Which databases can Cachify store its records in?",
        "What storage backends does Cachify support for request records?",
    ),
    (
        "What is a cache bust?",
        "Explain what Cachify means by a bust.",
    ),
    (
        "Which wire formats does the gateway support?",
        "What provider API formats can Cachify proxy?",
    ),
    (
        "Where does the embedding model for the semantic cache run?",
        "Is the semantic cache's embedding model local or remote?",
    ),
]

CODING_SYSTEM = """You are a careful code-reading agent working in the Cachify repository, a \
prompt cache gateway written in Python. Answer the user's question about the code. Use the \
tools to find and read the relevant files before answering; do not guess. Answer in at most \
120 words and cite file paths. The architecture document follows.

"""

FAQ_SYSTEM = """You are Cachify's documentation assistant. Answer the user's question in at \
most 60 words, using only the architecture document below. If it does not say, answer that \
the document does not say.

"""

TOOLS = [
    {
        "name": "list_files",
        "description": "List the repository's tracked files under a directory prefix.",
        "parameters": {
            "type": "object",
            "properties": {"prefix": {"type": "string", "description": "e.g. src/pcg/"}},
            "required": ["prefix"],
        },
    },
    {
        "name": "search",
        "description": "Find lines containing a literal string; returns path:line: text.",
        "parameters": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "read_file",
        "description": f"Read a tracked file (first {READ_LIMIT} characters, or from 'offset').",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "offset": {"type": "integer"}},
            "required": ["path"],
        },
    },
]


# --- tools ----------------------------------------------------------------------------------


def tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files"],  # noqa: S607 - git on PATH; its list is the allowlist
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return sorted(
        path
        for path in out.splitlines()
        if (path.startswith(ALLOWED_PREFIXES) or path == "README.md")
        and ".env" not in path
        and path.endswith((".py", ".md", ".ini", ".toml"))
    )


def run_tool(name: str, args: dict[str, Any], files: Sequence[str]) -> str:
    if name == "list_files":
        prefix = str(args.get("prefix", ""))
        hits = [path for path in files if path.startswith(prefix)]
        return "\n".join(hits[:200]) or "no files"
    if name == "search":
        needle = str(args.get("text", ""))
        if not needle:
            return "empty search"
        lines: list[str] = []
        for path in files:
            text = (ROOT / path).read_text(encoding="utf-8", errors="replace")
            for number, line in enumerate(text.splitlines(), 1):
                if needle in line:
                    lines.append(f"{path}:{number}: {line.strip()[:200]}")
        return "\n".join(lines[:60]) or "no matches"
    if name == "read_file":
        path = str(args.get("path", ""))
        if path not in files:
            return "not a readable file"
        offset = max(0, int(args.get("offset") or 0))
        text = (ROOT / path).read_text(encoding="utf-8", errors="replace")
        return text[offset : offset + READ_LIMIT]
    return f"unknown tool {name}"


# --- agents ---------------------------------------------------------------------------------


class Agent:
    def __init__(self, client: httpx.Client, key: str, pace_s: float) -> None:
        self.client = client
        self.key = key
        self.pace_s = pace_s
        self.usage = {"prompt": 0, "cached": 0, "output": 0, "calls": 0}
        self.semantic: dict[str, int] = {}
        self.calls: list[dict[str, Any]] = []  # counts only, one per answered call
        self.retries = 0

    def call(self, body: dict[str, Any], session: str) -> dict[str, Any]:
        url = f"/v1beta/models/{MODEL}:generateContent"
        headers = {"x-goog-api-key": self.key, "x-pcg-session": session}
        for attempt in range(6):
            time.sleep(self.pace_s)
            response = self.client.post(url, json=body, headers=headers)
            if response.status_code in (429, 500, 503):
                self.retries += 1
                time.sleep(min(60.0, 10.0 * (attempt + 1)))
                continue
            response.raise_for_status()
            outcome = response.headers.get("x-pcg-semantic", "none")
            self.semantic[outcome] = self.semantic.get(outcome, 0) + 1
            data: dict[str, Any] = response.json()
            meta = data.get("usageMetadata", {})
            score = response.headers.get("x-pcg-semantic-score")
            self.calls.append(
                {
                    "session": session,
                    "semantic": outcome,
                    "score": None if score is None else float(score),
                    "prompt": int(meta.get("promptTokenCount", 0)),
                    "cached": int(meta.get("cachedContentTokenCount", 0)),
                }
            )
            if outcome != "hit":  # a hit replays a stored body: the provider was not called
                self.usage["prompt"] += int(meta.get("promptTokenCount", 0))
                self.usage["cached"] += int(meta.get("cachedContentTokenCount", 0))
                self.usage["output"] += int(meta.get("candidatesTokenCount", 0)) + int(
                    meta.get("thoughtsTokenCount", 0)
                )
                self.usage["calls"] += 1
            return data
        raise RuntimeError(f"upstream kept failing: {response.status_code}")


def coding_body(
    contents: list[dict[str, Any]], docs: str, naive: bool, call: int
) -> dict[str, Any]:
    system = CODING_SYSTEM + docs
    tools = list(TOOLS)
    if naive:
        now = datetime.now(UTC).isoformat(timespec="seconds")
        system = f"Current time: {now}\n\n{system}"
        shift = call % len(tools)  # re-emitted in another order on every call
        tools = tools[shift:] + tools[:shift]
    return {
        "tools": [{"functionDeclarations": tools}],
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": contents,
        "generationConfig": {"temperature": 0, "maxOutputTokens": 2048},
    }


def run_coding(agent: Agent, docs: str, naive: bool, files: Sequence[str]) -> dict[str, int]:
    request_no = 0
    steps = {"tasks": 0, "tool_calls": 0, "unfinished": 0}
    for index, task in enumerate(CODING_TASKS):
        session = f"{'naive' if naive else 'fixed'}-{index}"
        contents: list[dict[str, Any]] = [{"role": "user", "parts": [{"text": task}]}]
        steps["tasks"] += 1
        for _ in range(MAX_STEPS):
            data = agent.call(coding_body(contents, docs, naive, request_no), session)
            request_no += 1
            candidate = (data.get("candidates") or [{}])[0]
            content = candidate.get("content") or {"role": "model", "parts": []}
            calls = [
                part["functionCall"] for part in content.get("parts", []) if "functionCall" in part
            ]
            if not calls:
                break
            contents.append(content)
            results = []
            for call in calls:
                steps["tool_calls"] += 1
                output = run_tool(call.get("name", ""), call.get("args") or {}, files)
                results.append(
                    {
                        "functionResponse": {
                            "name": call.get("name", ""),
                            "response": {"content": output},
                        }
                    }
                )
            contents.append({"role": "user", "parts": results})
        else:
            steps["unfinished"] += 1
    return steps


def run_faq(agent: Agent, docs: str) -> dict[str, int]:
    system = FAQ_SYSTEM + docs
    asked = 0
    rounds = [("first", 0), ("repeat", 0), ("paraphrase", 1)]
    for round_name, variant in rounds:
        for index, pair in enumerate(FAQ):
            body = {
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": pair[variant]}]}],
                "generationConfig": {"temperature": 0, "maxOutputTokens": 1024},
            }
            agent.call(body, f"faq-{round_name}-{index}")
            asked += 1
    return {"questions": asked}


# --- one run --------------------------------------------------------------------------------


def run(name: str, key: str, docs: str, files: Sequence[str], pace_s: float) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        db_url = f"sqlite:///{(Path(tmp) / 'pcg.db').as_posix()}"
        settings = Settings(
            _env_file=None,
            upstreams={
                "gemini": {
                    "wire_format": "gemini",
                    "base_url": GEMINI_BASE,
                    "auth_style": "x-goog-api-key",
                }
            },
            default_upstream="gemini",
            tenant_hash_salt=SALT,
            admin_token=ADMIN,
            semantic_cache=True,
            vector_backend="memory",
        )
        app = create_app(settings, db_url=db_url)
        with served(app) as port:
            base = f"http://127.0.0.1:{port}"
            with httpx.Client(base_url=base, timeout=180) as client:
                agent = Agent(client, key, pace_s)
                if name == "faq":
                    work = run_faq(agent, docs)
                else:
                    work = run_coding(agent, docs, name == "naive", files)
                time.sleep(2)  # records are written just after each response
                admin = {"authorization": f"Bearer {ADMIN}"}
                prices = {
                    "input_usd_per_mtok": PRICES["input"],
                    "cache_read_usd_per_mtok": PRICES["cache_read"],
                    "output_usd_per_mtok": PRICES["output"],
                }
                metrics = client.get("/pcg/metrics", headers=admin, params=prices).json()
                busts = client.get("/pcg/busts", headers=admin, params={"limit": 200}).json()
                rows = client.get("/pcg/requests", headers=admin, params={"limit": 200}).json()
        out, err = io.StringIO(), io.StringIO()
        code = cli.main(["report", "--db", db_url, "--json", "--since", "1d"], out=out, err=err)
        report = json.loads(out.getvalue()) if code == 0 else {"error": err.getvalue()}
    diagnoses: dict[str, int] = {}
    for item in busts.get("items", []):
        diagnosis = str(item.get("diagnosis"))
        diagnoses[diagnosis] = diagnoses.get(diagnosis, 0) + 1
    return {
        "run": name,
        "work": work,
        "provider_usage": agent.usage,
        "semantic_outcomes": agent.semantic,
        "metrics": metrics,
        "bust_diagnoses": diagnoses,
        "report_total": report.get("total", report),
        "retries": agent.retries,
        "calls": agent.calls,
        "records": [
            {
                key: row.get(key)
                for key in (
                    "session_id",
                    "upstream_status",
                    "classification",
                    "diagnosis",
                    "semantic",
                    "input_tokens",
                    "cache_read_tokens",
                )
            }
            for row in reversed(rows.get("items", []))
        ],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", default="naive,fixed,faq")
    parser.add_argument("--pace-s", type=float, default=2.0, help="pause before each call")
    parser.add_argument("--repeat", type=int, default=1, help="run every workload this often")
    parser.add_argument("--out", type=Path, help="write the results as JSON here")
    args = parser.parse_args(argv)
    key = os.environ.get("PCG_GEMINI_API_KEY", "")
    if not key:
        print("set PCG_GEMINI_API_KEY", file=sys.stderr)
        return 2
    docs = (ROOT / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    files = tracked_files()
    runs: list[dict[str, Any]] = []
    results: dict[str, Any] = {
        "model": MODEL,
        "prices_usd_per_mtok": PRICES,
        "date": datetime.now(UTC).date().isoformat(),
        "runs": runs,
    }
    for repeat in range(1, args.repeat + 1):
        for name in args.runs.split(","):
            result = {"repeat": repeat, **run(name, key, docs, files, args.pace_s)}
            runs.append(result)
        print(json.dumps(result, indent=2, sort_keys=True), flush=True)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(results, indent=2, sort_keys=True) + "\n"
        args.out.write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
