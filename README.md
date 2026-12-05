# Cachify

![CI](https://github.com/Tunasmelt/Cachify/actions/workflows/ci.yml/badge.svg)
![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)

**A drop-in LLM gateway that explains why your prompt cache missed, and (soon) skips the model call
when a near-identical question was already answered.**

Cachify (package name `pcg`, "Prompt Cache Gateway") sits between your agents and an LLM provider.
You change one base URL; requests pass through unchanged while Cachify records what was sent and
how the provider's cache responded.

> **Status: all six planned phases are done; 0.1.x releases.** The proxy, request recording,
> bust diagnosis, `pcg` CLI, semantic cache, admin API, dashboard and Docker image work today.
> Young software: run it beside your agents before relying on it. See [Roadmap](#roadmap).

![Prompt tokens per request from a live Gemini CLI run through Cachify](docs/images/live-run-cache.svg)

**Works with coding agents.** Gemini CLI ran real coding tasks through Cachify, and Claude Code
and Codex CLI pass through it with a base URL change. Cachify caught two habits of Gemini CLI that
throw its prompt cache away. Results and setup per agent: [docs/LIVE-RUN.md](docs/LIVE-RUN.md).

## Why

Provider prompt caching (Anthropic, OpenAI and others) makes long, repeated prefixes cheap, but only
on an **exact prefix match**. One changed byte early in the prompt (a timestamp in the system prompt,
a reordered tool list, a re-serialized JSON key) silently disables the cache, and nothing tells you
which byte. Cachify is built to answer that question, and then to avoid the call entirely when the
answer is already known.

## What it does

Cachify has two components behind one proxy:

1. **Bust detector.** Splits each request into ordered segments (tools, system, messages), hashes
   every segment twice, links the request to its predecessor, and finds the first segment that
   changed.
   - `raw_hash`: SHA-256 of the exact bytes the client sent.
   - `canon_hash`: SHA-256 of canonical JSON (sorted keys, no insignificant whitespace).
   - If the raw hash changed but the canonical hash did not, the cache broke on serialization alone.
2. **Semantic response cache** *(planned, Phase 4).* Context-scoped, embedding-based response reuse
   with eligibility rules and expiry.

### What works today

| Capability | State |
|---|---|
| Anthropic Messages passthrough (`/v1/messages`), streaming and non-streaming | Working |
| OpenAI Chat Completions passthrough (`/v1/chat/completions`), streaming and non-streaming | Working |
| OpenAI Responses passthrough (`/v1/responses`), streaming and non-streaming | Working |
| Gemini passthrough (`/v1beta/models/{model}:generateContent`, `:streamGenerateContent`) | Working |
| Named, allowlisted upstreams (clients never supply URLs) | Working |
| Fail-open: an analysis or recording failure never breaks the upstream response | Working |
| Per-request records with usage (input, cache read, cache write, output tokens) | Working |
| Byte-exact segments with raw and canonical hashes | Working |
| Lineage: link a request to its predecessor by session header or longest-prefix inference | Working |
| First-divergence index and kind (`append`, `truncated`, `serialization`, `content`) | Working |
| Classification of each request (HEALTHY, COLD_START, TTL_EXPIRED, BELOW_MIN_LENGTH, BUST, UNEXPLAINED, NOT_REPORTED) | Working |
| Bust diagnosis (why it busted) and readable diff excerpts (`full` log mode only) | Working |
| `pcg serve`, `pcg report`, `pcg busts` CLI | Working |
| Semantic response cache (opt-in) with JSON and SSE replay, expiry, invalidation | Working |
| Admin API: request records, busts, metrics, cache invalidation | Working |
| Dashboard: hit ratios, savings, bust timeline with diffs, request detail | Working |

## Quick start

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/Tunasmelt/Cachify.git
cd Cachify
uv sync
```

Configure through environment variables or a `.env` file (see `.env.example`). The minimum is one
upstream:

```sh
export PCG_UPSTREAMS='{"anthropic":{"wire_format":"anthropic-messages","base_url":"https://api.anthropic.com","auth_style":"x-api-key"}}'
export PCG_DEFAULT_UPSTREAM=anthropic
# Required to record requests; at least 32 random characters. Without it the gateway
# still proxies, but writes no records.
export PCG_TENANT_HASH_SALT="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
```

Start the gateway (binds to `127.0.0.1:8080` by default; `--host` and `--port` change that):

```sh
uv run pcg serve
```

Point your client at it by changing only the base URL. Your own provider key is forwarded upstream
and is never stored or logged:

```sh
curl http://127.0.0.1:8080/v1/messages \
  -H "x-api-key: $ANTHROPIC_API_KEY" \
  -H "anthropic-version: 2023-06-01" \
  -H "content-type: application/json" \
  -d '{"model":"claude-sonnet-5-5","max_tokens":64,"messages":[{"role":"user","content":"Hello"}]}'
```

### Docker

Each `v*` release publishes `ghcr.io/tunasmelt/cachify`. `docker-compose.yml` runs it with
Postgres:

```sh
cp .env.example .env   # set PCG_UPSTREAMS, PCG_TENANT_HASH_SALT and PCG_POSTGRES_PASSWORD
docker compose up -d
```

The gateway listens on `127.0.0.1:8080` (`PCG_PORT` changes that); put a TLS-terminating proxy
in front of it to reach it from elsewhere. Only the variables listed in `docker-compose.yml` reach
the container. The image runs as a non-root user and includes the embedding model, so the
semantic cache works without network access to Hugging Face. `docker build -t cachify .` builds it
locally; on its own (`docker run -p 127.0.0.1:8080:8080 -v pcg-data:/data ...`) it uses SQLite in
`/data`.

To proxy an OpenAI-compatible provider as well, add a second upstream with
`"wire_format":"openai-chat"` and `"auth_style":"bearer"`, then call
`/u/<name>/v1/chat/completions` (or `"wire_format":"openai-responses"` and `/u/<name>/v1/responses`). An endpoint whose wire format does not match the chosen upstream
returns `400`.

### Routes and headers

| Route | Wire format |
|---|---|
| `POST /v1/messages`, `POST /u/{upstream}/v1/messages` | `anthropic-messages` |
| `POST /v1/chat/completions`, `POST /u/{upstream}/v1/chat/completions` | `openai-chat` |
| `POST /v1/responses`, `POST /u/{upstream}/v1/responses` | `openai-responses` |
| `POST /v1beta/models/{model}:generateContent` (and `:streamGenerateContent`), `POST /u/{upstream}/v1beta/models/...` | `gemini` (key in `x-goog-api-key`) |

| Request header | Effect |
|---|---|
| `x-pcg-upstream: <name>` | Select a registered upstream instead of the default. Unknown names are rejected. |
| `x-pcg-session: <id>` | Explicit lineage: the predecessor is the latest successful request in that session. |
| `x-pcg-cache: bypass` | Skip the semantic cache for this request (lookup and write). `x-pcg-semantic: bypass` does the same. |
| `x-pcg-semantic: allow-high-temperature` | Use the semantic cache even above `PCG_SEMANTIC_MAX_TEMPERATURE`. |
| `x-pcg-tags: a,b` | Tag the semantic cache entry this request writes, for invalidation by tag. |
| `x-pcg-log: off\|hash\|full` | Lower the log mode for this request (never above `PCG_LOG_MODE`; unknown values mean `off`). `off` also skips the semantic cache. |

The semantic cache is off unless `PCG_SEMANTIC_CACHE=true` (it needs `PCG_TENANT_HASH_SALT` and
refuses `PCG_LOG_MODE=off`). A hit carries `x-pcg-semantic: hit` and `x-pcg-semantic-score`.
Expired entries are purged every `PCG_SEMANTIC_CLEANUP_INTERVAL_S`. To drop entries early:

```sh
curl -X POST localhost:8080/pcg/cache/invalidate \
  -H "authorization: Bearer $PCG_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"tags": ["pricing"]}'
```

Without a session header, the predecessor is inferred as the recent request (same tenant and model)
with the longest shared prefix of segment hashes.

### What gets recorded

Records go to SQLite by default (`PCG_DB_URL`), with the schema managed by Alembic and applied at
startup. Only **hashes and metadata** are stored, never prompt text or API keys:

- `requests`: upstream, wire format, cache mode, model, status, token usage, latency, an HMAC
  `tenant_hash` of the client key, predecessor, and divergence index/kind.
- `segments`: per request and per segment, kind, role, `raw_hash`, `canon_hash`, byte length, and
  whether it carries a cache breakpoint.
- Each `requests` row also carries a `classification` (see above), `NULL` if the upstream call failed.

### Reading the results

The CLI opens the database read-only and never migrates it.

```sh
uv run pcg report                      # per-session hit ratio, busts, tokens lost, UNEXPLAINED rate
uv run pcg report --session my-agent --since 1h --usd-per-mtok 2.7
uv run pcg busts --since 24h           # recent busts: diagnosis, segment, tokens lost, excerpt
uv run pcg report --fixture tests/traces/basic.jsonl   # replay a JSONL trace, check expectations
uv run pytest -m corpus                                # the bust-trace corpus (tests/corpus/)
uv run python bench/latency.py --assert-p95-ms 15      # gateway overhead (REQ-GW-04)
```

Every command takes `--json`. `--usd-per-mtok` is the price difference between uncached and cached
input per million tokens; there is no built-in price table. Diagnoses are `MODEL_CHANGE`,
`SERIALIZATION`, `TOOL_REORDER`, `VOLATILE_VALUE` (timestamp or UUID), `VOLATILE_PREFIX` (the same
segment changes request after request), `HISTORY_REWRITE` and `PREFIX_EDIT`. Excerpts exist only in
`full` log mode, are hidden once they pass `PCG_BODY_RETENTION_H`, and are deleted by the
retention job soon after. The job also deletes request records older than
`PCG_RECORD_RETENTION_D` days (default 30; 0 keeps them). The trace format is described
in `src/pcg/replay.py`.

The same data is served over HTTP by the admin API (bearer `PCG_ADMIN_TOKEN`, at least 16
characters; see [API.md](docs/API.md)). Every proxied response carries `x-pcg-request-id`, the id
of its record:

```sh
curl -H "authorization: Bearer $PCG_ADMIN_TOKEN" 'localhost:8080/pcg/requests?since=1h&limit=20'
curl -H "authorization: Bearer $PCG_ADMIN_TOKEN" localhost:8080/pcg/requests/<x-pcg-request-id>
curl -H "authorization: Bearer $PCG_ADMIN_TOKEN" 'localhost:8080/pcg/metrics?since=24h&input_usd_per_mtok=3&cache_read_usd_per_mtok=0.3&output_usd_per_mtok=15'
```

### Dashboard

`dashboard/` is a Next.js app over the admin API: hit ratios and savings, a bust timeline with
diffs, and every request down to its segment hashes. It needs Node 20.9+ and pnpm.

![Dashboard overview after the live Gemini CLI run: 60.5% provider cache hit ratio, 3 busts, requests by class](docs/images/dashboard-overview.png)

![Bust timeline: Gemini CLI's edit tool description changed between plan and edit mode, 10,141 tokens lost at segment 4](docs/images/dashboard-busts.png)

![Request detail: usage, classification, the bust diff and per-segment hashes](docs/images/dashboard-request.png)

```sh
pnpm -C dashboard install
PCG_GATEWAY_URL=http://127.0.0.1:8080 pnpm -C dashboard dev    # http://127.0.0.1:3000
```

Sign in with `PCG_ADMIN_TOKEN`. The dashboard checks it against the gateway and keeps it in an
httpOnly cookie; it calls the gateway only from its server. In production (`pnpm build && pnpm
start`) the cookie is `secure`, so serve it over https.

Token usage is normalized across providers: `input_tokens` always means **uncached** input
([ADR-016](docs/DECISIONS.md)). Cache fields the provider does not report are stored as `NULL`
(unknown), not zero.

## Configuration

| Variable | Purpose |
|---|---|
| `PCG_UPSTREAMS` | JSON map of named upstreams: `{name: {wire_format, base_url, auth_style}}`. `base_url` must be https, or http to a local or private host (such as `http://localhost:11434`); add `"allow_http": true` to send keys over plain http to any other host. Link-local and cloud-metadata hosts are always refused. `"api_prefix"` replaces the API version segment of the upstream path, for providers that serve a wire format elsewhere: Gemini's OpenAI-compatible API is `{"wire_format":"openai-chat","base_url":"https://generativelanguage.googleapis.com","auth_style":"bearer","api_prefix":"/v1beta/openai"}` (ADR-041). |
| `PCG_DEFAULT_UPSTREAM` | Upstream used by the bare routes. |
| `PCG_TENANT_HASH_SALT` | Secret, 32+ characters. Enables request records. |
| `PCG_DB_URL` | SQLite path or Postgres URL (default `sqlite:///./pcg.db`). |
| `PCG_LOG_MODE` | `off` \| `hash` \| `full` (default `hash`). |
| `PCG_LINEAGE_WINDOW_REQUESTS`, `PCG_LINEAGE_WINDOW_S` | Prefix-inference window (default 50 requests / 3600 s). |
| `PCG_PROVIDER_CACHE_TTL_S` | Assumed Anthropic-style cache TTL for classification (default 300 s). |
| `PCG_AUTOPREFIX_CACHE_TTL_MAX_S` | OpenAI-style providers: only a gap beyond this counts as `TTL_EXPIRED` (default 86400 s). |

The remaining variables in `.env.example` (vector backend, embeddings, semantic-cache thresholds,
admin token) are reserved for later phases. The full table is in
[ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Roadmap

Delivery is one milestone per branch and pull request, with a written gate review at the end of each
phase (`reviews/`). 23 of 29 milestones are done.

| Phase | Scope | Status |
|---|---|---|
| 0 | Bootstrap: repo skeleton, config loader, CI | Done |
| 1 | Passthrough proxy: Anthropic, streaming, request records, fail-open | Done (gate: conditional, live check pending) |
| 2 | Segmentation, lineage, first-divergence diff, openai-chat adapter | Done (gate: conditional; diff excerpt since delivered in M3.2) |
| 3 | Classification of every request (HEALTHY / BUST / TTL_EXPIRED / ...), diagnosis rules, CLI | Done (gate: pass) |
| 4 | Semantic response cache (embeddings, vector store, SSE replay, expiry) | Done (gate: pass) |
| 5 | Admin API, dashboard, OpenAI Responses and Gemini adapters | Done (gate: pass) |
| 6 | Bust-trace corpus, latency benchmark, Docker and deploy | Done (G6 passed) |

## Development

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy src/
uv run pytest -q
uv run python -c "import pcg"
```

The suite runs offline against recorded fixtures and mock transports. Tests that call a live provider
are marked `integration` and are skipped unless run with `--anthropic-live` (they need
`PCG_ANTHROPIC_API_KEY`):

```sh
uv run pytest -m integration --anthropic-live
```

Dashboard checks: `pnpm -C dashboard typecheck`, `pnpm -C dashboard test` and `pnpm -C dashboard
build` (the `Dashboard` workflow runs them, plus `pnpm audit`, on pull requests that touch it).

CI (`ci`, `gitleaks`, `pip-audit`) is required on every pull request. Secret scanning also runs in
pre-commit (`uv run pre-commit install`).

## Documentation

| Doc | Contents |
|---|---|
| [PRODUCT.md](docs/PRODUCT.md) | Problem, scope, requirements (REQ-IDs), open questions |
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | Components, data model, configuration |
| [DECISIONS.md](docs/DECISIONS.md) | Architecture decision records |
| [PHASES.md](docs/PHASES.md) | Milestones and gates |
| [API.md](docs/API.md) | Gateway routes and the external provider facts relied on |
| [SECURITY.md](docs/SECURITY.md) | Threat model and per-gate checklist |
| [HANDOFF.md](docs/HANDOFF.md) | Current state and next action |
| [CHANGELOG.md](docs/CHANGELOG.md) | What changed, in order |
| [SAVINGS.md](docs/SAVINGS.md) | Measured savings on live agent runs, and how to reproduce them |
| [LIVE-RUN.md](docs/LIVE-RUN.md) | Cachify with Gemini CLI, Claude Code and Codex CLI: what works, and what it found |
| [UPGRADING.md](docs/UPGRADING.md) | Upgrades that need more than a new image, such as Postgres 17 to 19 |

## Contributing

Use one branch and one pull request per milestone (`phase-N/mN.M-slug`). Pull requests into `main`
are required and CI must be green before merge. Each PR states its milestone, the REQ-IDs it covers,
the tests it adds, and the security checklist items it touches.

## License

MIT. See [LICENSE](LICENSE).
