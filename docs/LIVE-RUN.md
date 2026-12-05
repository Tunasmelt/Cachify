---
doc: LIVE-RUN
status: results of 2026-12-05; rerun with the steps under "Reproduce"
---

# Cachify with real coding agents

On 2026-12-05, three coding agents ran through a local Cachify gateway (`pcg serve`, version 0.1.2
plus `main` at `7c42932`, SQLite, `PCG_LOG_MODE=full`, semantic cache on with the in-memory
vector backend). The question was whether Cachify works as a drop-in gateway for the agents
people actually use, and what it tells you once it is there.

- **Gemini CLI 0.37.2** ran live against Google (`gemini-3.5-flash-lite`) on real coding tasks.
- **Claude Code 2.1.329** and **Codex CLI 0.157.0** ran against a local mock provider behind the
  gateway. Only a Gemini key was available for this run, and Cachify passes requests through
  without translating between providers (ADR-011), so these two runs check the wire protocol:
  that each agent's real requests reach the provider through the gateway, unchanged, and that
  the responses come back. They do not measure caching.

Every number below comes from the gateway's own records (`/pcg/metrics`, `/pcg/requests`,
`/pcg/busts`).

## Verdicts

| Client | How to point it at Cachify | Result |
|---|---|---|
| Gemini CLI | `GOOGLE_GEMINI_BASE_URL=http://<gateway>/u/<gemini upstream>` | **Works, tested live.** 4 tasks, 39 successful requests, streaming and tool calls. |
| Claude Code (CLI) | `ANTHROPIC_BASE_URL=http://<gateway>/u/<anthropic upstream>` | **Works, protocol tested.** Streaming `/v1/messages` with 14 tools, thinking and context management passed through; reply returned. |
| Claude Code in VS Code or JetBrains | Same variable, set in the extension's environment settings | **Expected to work, not run separately.** The extensions run the same Claude Code binary. |
| Codex CLI | A custom provider with `wire_api = "responses"` (below) | **Works, protocol tested.** Streaming `/v1/responses` with 10 tools and Codex's `prompt_cache_key` passed through; reply returned. |
| Cline, Continue, Aider, OpenCode | Their Anthropic or OpenAI-compatible base URL setting | **Not tested.** They speak the same APIs Cachify proxies, so they should work with a base URL change. |
| Cursor | Its OpenAI base URL override | **Not tested.** |
| Any client using Gemini's OpenAI-compatible endpoint (`/v1beta/openai/...`) | An `openai-chat` upstream with `"api_prefix": "/v1beta/openai"`, then `<gateway>/u/<name>/v1` as the OpenAI base URL | **Supported since M6.24 (ADR-041), tested live.** Not supported at the time of this run: the route always called `<base_url>/v1/chat/completions`. Plain and streamed calls returned 200, and repeats read 2,032 cached tokens. Gemini omits the cache field when nothing was cached, so those requests are `NOT_REPORTED` rather than `COLD_START`. |

Codex CLI provider, in `~/.codex/config.toml`:

```toml
model_provider = "cachify"

[model_providers.cachify]
name = "Cachify"
base_url = "http://127.0.0.1:8080/u/openai/v1"
env_key = "OPENAI_API_KEY"
wire_api = "responses"
```

The client keeps its own key; the gateway forwards it to the provider and never stores it.

## The live run: Gemini CLI on a small Python project

The project was a 40-line todo library with a failing test. Gemini CLI ran headless
(`gemini -p`) in four tasks:

| Task | Mode | Outcome |
|---|---|---|
| Explain the project and list bugs, without editing | `plan` | Correct summary; found the planted `overdue` bug (`<=` instead of `<`, done tasks included). |
| Fix the failing test without touching the tests | `auto_edit` | One-line fix in `todo/core.py`; the suite went from 1 failed to 2 passed. |
| Add `due_soon(today, days=3)` with tests | `auto_edit` | Method and 3 tests added; 3 passed. |
| The first task again, word for word | `plan` | Same answer in substance. |

The agent worked the same through the gateway as it does without one. Two transient Google
errors (one 503 "high demand", two 429s) reached the CLI unchanged, and it retried them itself;
Cachify recorded them as failed upstream calls and did not cache them.

![Prompt tokens per request, split into cache reads and uncached input](images/live-run-cache.svg)

| | Requests | Prompt tokens | Read from Gemini's cache |
|---|---:|---:|---:|
| All 4 tasks | 39 | 444,253 | 268,626 (60.5%) |

| Classification | Requests | What it means here |
|---|---:|---|
| HEALTHY | 31 | Prefix matched the previous request and the provider cached it. |
| BUST | 3 | The prefix changed; the cache could not be used. |
| UNEXPLAINED | 4 | Prefix only grew (an append), yet Gemini read nothing from cache. |
| COLD_START | 1 | First request; nothing to match. |

### What the busts were

The bust diagnosis found two real behaviours of Gemini CLI that cost cache:

- **Tool descriptions change with the approval mode.** In `plan` mode the CLI's `replace` tool
  is described as "ONLY FOR PLANS: Replaces text within a file…"; in `auto_edit` it is not.
  Switching modes rewrites the tool list near the start of the prompt, so the next request
  starts cold. Diagnosed as `PREFIX_EDIT` (once as `VOLATILE_VALUE`), about 10,000 tokens lost
  each time.
- **The system prompt lists the user's installed skills.** When that list changed between runs,
  the prompt changed at segment 12, before the conversation. `PREFIX_EDIT`, 10,064 tokens lost.

![The tool-description bust in the dashboard's bust timeline](images/dashboard-busts.png)

Both show up in `pcg busts` and the dashboard with the changed text, so the cause is visible
without reading the CLI's source. A team running Gemini CLI would avoid the first by not
switching modes mid-session.

The 4 `UNEXPLAINED` requests are appends where Gemini still reported no cache read. Gemini's
implicit caching is best-effort, so Cachify flags them rather than guessing a cause.

### What the semantic cache did

Nothing, and that is the expected result for coding agents. Of 42 Gemini requests, 34 were not
eligible (they carry tool results or ask for tool calls), and the 8 eligible lookups all missed,
including the repeated task: the agent's first request includes the working tree and date, so a
"word for word" repeat is not the same question. The semantic cache is for repeated questions in
chat and support workloads (see [SAVINGS.md](SAVINGS.md)); for agents, the value is the prompt
cache diagnosis above.

### Overhead

The median Gemini request took 1.4 s end to end through the gateway. The gateway's own share is
measured in CI by `bench/latency.py`, which fails above 15 ms at p95.

## Claude Code and Codex CLI: protocol run

A mock provider on `127.0.0.1` stood in for Anthropic and OpenAI, answering with the recorded
fixtures in `tests/fixtures/`. It logged only the path and the top-level keys of each request
body.

| | Path at the provider | Body keys | Stream | Tools |
|---|---|---|---|---:|
| Claude Code | `/v1/messages` | `context_management`, `max_tokens`, `messages`, `metadata`, `model`, `output_config`, `stream`, `system`, `thinking`, `tools` | yes | 14 |
| Codex CLI | `/v1/responses` | `client_metadata`, `include`, `input`, `instructions`, `model`, `parallel_tool_calls`, `prompt_cache_key`, `reasoning`, `store`, `stream`, `text`, `tool_choice`, `tools` | yes | 10 |

Both agents printed the fixture's reply and exited 0, and the gateway recorded each request with
its usage. The run did not exercise multi-turn tool loops or real provider caching for these
agents; that needs a live run with Anthropic and OpenAI keys
(`pytest --anthropic-live` covers the Anthropic gateway path).

## Problems found

- **Access log errors under `pcg serve`.** The log redaction filter (ADR-033) clears the record's
  arguments, which uvicorn's access log formatter needs, so every access log line under
  `pcg serve` (and the Docker image) prints a "Logging error" traceback instead. Requests are not
  affected. The fix is its own milestone (M6.18).
- **Gemini's OpenAI-compatible endpoint could not be fronted** (see Verdicts). Fixed in M6.24 with a per-upstream `api_prefix`.
- **`full` log mode stores prompt text, including local file paths** from agents' system prompts,
  in diff excerpts. That is what `full` is for; the default, `hash`, stores none.

## Reproduce

1. Start the gateway with an upstream per provider, for example
   `PCG_UPSTREAMS='{"gemini":{"wire_format":"gemini","base_url":"https://generativelanguage.googleapis.com","auth_style":"x-goog-api-key"}}'`,
   a `PCG_TENANT_HASH_SALT`, `PCG_ADMIN_TOKEN`, and `PCG_LOG_MODE=full`, then `pcg serve`.
2. Point the agent at it (Verdicts table) and run it as usual, with its own key.
3. Read the results with `pcg report`, `pcg busts`, the admin API or the dashboard.
