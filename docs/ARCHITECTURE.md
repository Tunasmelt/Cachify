---
doc: ARCHITECTURE
status: draft
last_verified_commit: 3696c0f
updated: 2026-12-04
---

# Architecture

## Overview

```
client/agent ──► Gateway (FastAPI)
                   │
                   ├─ Auth + opt-out headers
                   ├─ Semantic Cache lookup ──hit──► replay response (JSON or SSE)
                   │
                   ├─ miss ─► Provider Adapter ─► upstream (Anthropic)
                   │               │
                   │               └─ Stream Tee ─► client (live)
                   │                            └─► usage parser
                   │
                   └─ async post-processing (never blocks the client):
                        Segmenter → Hasher → Lineage → Diff → Classifier → Store
                        Eligibility → Embedder → VectorStore + ResponseStore
```

Plain version: requests come in, the gateway checks its "already answered" shelf, otherwise passes the request through and streams the answer straight back. After the client has its answer, the gateway does its analysis in the background.

## Components

### 1. Gateway (FastAPI)
- Routes: provider-native ingress per wire format (`POST /v1/messages`, `/v1/chat/completions`, `/v1/responses`, Gemini `generateContent`), optionally prefixed `/u/{upstream}/`; admin routes under `/pcg/*`.
- Reads headers: `x-pcg-upstream`, `x-pcg-session`, `x-pcg-cache: bypass`, `x-pcg-semantic: bypass|allow-high-temperature`, `x-pcg-log: off|hash|full`, `x-pcg-tags`.
- Per-request log mode (M4.6, ADR-023; REQ-GW-05): `x-pcg-log` can lower `PCG_LOG_MODE` for one request, never raise it; an unknown value means `off`. The request's mode is recorded in `requests.log_mode`, decides whether segment text is held for diff excerpts (`full` only), and in `off` skips the semantic cache (no lookup, no stored body).
- Fail-open wrapper around every internal component (REQ-GW-06).

### 2. Provider Adapters (ADR-011, 012, 013)
One adapter per wire format: `anthropic-messages`, `openai-chat`, `openai-responses`, `gemini`. Each converts wire requests into a `CanonicalRequest` (ordered tools, system/developer blocks, messages, params, stream flag); core components only see canonical types.

Contract:
- `wire_format`, `ingress_routes()`, `auth_header_names()` (x-api-key / Authorization / x-goog-api-key)
- `parse_request(bytes) -> CanonicalRequest + segments` (keeps raw serialized bytes per segment for the raw hash)
- `forward(request, upstream) -> Response | AsyncIterator[SSEEvent]`, `extract_usage(...) -> Usage`
- `cache_profile() -> CacheProfile`
- `is_cacheable_response(...)`: maps tool calls (`tool_use` / `tool_calls` / `function_call`) and finish reasons to canonical `complete`
- `render_response(entry)`, `synthesize_sse(entry)`: replay in the client's own wire format

`CacheProfile`: `cache_mode` (EXPLICIT_BREAKPOINT | AUTO_PREFIX | NONE), `min_cacheable_tokens(model)`, `default_ttl_s`, `usage_reporting` (full | read_only | none), `segment_order`.

`Usage`: input, output, `cache_write | None`, `cache_read | None` (None = provider does not report; not 0).

Rollout: anthropic-messages (Phase 1), openai-chat (Phase 2; covers OpenAI, Azure OpenAI, Groq, Together, Mistral, DeepSeek, xAI, OpenRouter, Fireworks, vLLM, Ollama, LM Studio, Gemini OpenAI-compat), openai-responses (M5.3; ADR-026: tools, `instructions`, then `input` items; requests that reference provider-held state are never semantically cached) and gemini (M5.4; ADR-027: the model and stream choice come from the route and reach the adapter as `:model`, `:stream`, `:alt` pseudo-headers; ADR-035: one tool segment per function declaration). Bedrock/Vertex deferred (request signing).

A shared adapter conformance suite must pass for every adapter.

Uses a shared `httpx.AsyncClient` with connection pooling.

#### Upstream registry
`PCG_UPSTREAMS` maps name to `{wire_format, base_url, auth_style, allow_http?, api_prefix?}`, validated at startup: http or https only, never a link-local or cloud-metadata host, and plain http only to local or private hosts unless `allow_http` is set (ADR-033). The upstream URL is `base_url` plus the format's path (`/v1/messages`, `/v1/chat/completions`, `/v1/responses`, `/v1beta/models/...`); `api_prefix`, plain path segments only, replaces that path's version segment (`/v1` or `/v1beta`), so `/v1beta/openai` fronts Gemini's OpenAI-compatible API (ADR-041). Clients pick one via `/u/{name}/...` or `x-pcg-upstream`. Bare `/v1/messages` and `/v1/chat/completions` use `PCG_DEFAULT_UPSTREAM`. No failover or load balancing.

### 3. Stream Tee
- Yields upstream SSE chunks to the client immediately while copying them to an internal buffer.
- Parses `message_start` / `message_delta` events for usage and stop_reason.

### 4. Segmenter + Hasher
- Emits ordered segments: each tool definition, each system block, each message (with role and index).
- Records any `cache_control` breakpoint positions.
- Two hashes per segment (ADR-006):
  - `raw_hash`: SHA-256 of the exact serialized bytes as sent.
  - `canon_hash`: SHA-256 of canonical JSON (sorted keys, normalized whitespace).
- Plain version: one fingerprint for "exactly what was sent", one for "what it means". If the first changed but the second didn't, the cache broke on formatting alone.

### 5. Lineage Tracker
- If `x-pcg-session` present: predecessor = latest request in that session.
- Else: among recent requests (window, OQ-3) with same tenant + model, pick the one with the longest common `raw_hash` prefix.
- Either way, only requests that reached the provider with a 2xx answer qualify: semantic hits and failed calls (a retried 429 or 503) are skipped (ADR-032).

### 6. Diff Engine
- Finds first index where `raw_hash` differs and classifies it (`none`, `append`, `truncated`, `serialization`, `content`). Implemented (M2.3).
- Excerpts (M3.2, ADR-018, `pcg/excerpt.py`): only in `full` log mode, the gateway keeps recent requests' segment text in an in-memory LRU (`SegmentTextCache`, at most 256 requests and 32 MiB, never persisted). For a BUST whose predecessor is still in it, a `- before` / `+ after` excerpt of the first changed region (80 characters of context, 600 characters in total at most) goes to `bust_events.diff_excerpt`, with `expires_at` = request time + `PCG_BODY_RETENTION_H`. A predecessor evicted or sent before a restart gives a NULL excerpt. In `hash` and `off` modes no text is held and the excerpt is always NULL.

### 7. Classifier
Implemented in M3.1 (`pcg/classify.py`), run at insert time behind the fail-open guard and stored in `requests.classification` (NULL when the upstream call failed or classification errored). Order of rules: failed upstream -> none; `NOT_REPORTED`; `COLD_START`; then the mode-specific rules. EXPLICIT_BREAKPOINT: cache read > 0 is `HEALTHY` (`BUST` if a change before the last breakpoint reduced the read below the predecessor's cached total); read of 0 is `BELOW_MIN_LENGTH` if the total prompt is under the model minimum, else `BUST` if a content or serialization change sits at or before the last breakpoint, else `TTL_EXPIRED` if a breakpoint exists and the gap exceeds the TTL, else `UNEXPLAINED`. AUTO_PREFIX: same shape, but a change counts only if the estimated prefix before it (bytes / 4) is under the minimum, and `TTL_EXPIRED` needs the gap beyond `PCG_AUTOPREFIX_CACHE_TTL_MAX_S`. A `truncated` divergence is treated as an intact prefix for now. Unknown (NULL) cache reads are `NOT_REPORTED`, never zero, except when the stream was cut off or not fully captured (`truncated` or `complete = 0`) and reported no usage: then there is no classification (NULL), since the provider may well have reported it. Gaps are measured between request starts (`created_at - latency_ms`), because `created_at` is the completion time. The segmenter treats a top-level `cache_control` (Anthropic automatic caching) as a breakpoint on the last segment, where the provider places it. A model change from the predecessor (only possible inside an `x-pcg-session`, since inferred lineage is same-model) counts as a change at segment 0 in both modes, so a resulting miss is `BUST` (M3.2).

Inputs: divergence index, breakpoint positions, time since predecessor, usage numbers, model, and the adapter's `CacheProfile`. Rules are selected by `cache_mode`: EXPLICIT_BREAKPOINT uses breakpoints as below; AUTO_PREFIX has no breakpoints, so HEALTHY/BUST is judged from the first divergence versus `min_cacheable_tokens` and the provider's cache granularity; NONE or `usage_reporting = none` yields NOT_REPORTED. For AUTO_PREFIX providers, provider cache lifetime is only a lower bound (ADR-017), so TTL_EXPIRED needs a gap beyond a configured upper bound, not just beyond `default_ttl_s`.

| Class | Rule (simplified) |
|---|---|
| NOT_REPORTED | Provider reports no cache usage (`usage_reporting = none`). Hash diff and lineage still produced. |
| COLD_START | No predecessor. |
| HEALTHY | cache_read_tokens > 0 and roughly equals prefix up to last breakpoint before divergence. |
| TTL_EXPIRED | No divergence before breakpoint, but gap > configured TTL, cache_read = 0. |
| BELOW_MIN_LENGTH | Prefix before breakpoint under model's minimum cacheable length. |
| BUST | Divergence before a breakpoint within TTL, cache_read = 0 or reduced. |
| UNEXPLAINED | None of the above match. |

Diagnosis for BUST (REQ-BD-07, M3.2, `pcg/diagnose.py`) runs at insert time behind the fail-open guard, only for BUST. It is stored in `requests.diagnosis` and as one `bust_events` row (segment index, diagnosis, excerpt, `est_tokens_lost` = predecessor's cached tokens minus this read, clamped at 0; for AUTO_PREFIX, the larger of that and the tokens of this request lining up with the predecessor's segments, prorated by bytes and 0 under the caching minimum, minus this read, ADR-034). Rules, first match wins:

| Diagnosis | Rule |
|---|---|
| MODEL_CHANGE | Predecessor's model differs. |
| SERIALIZATION | Divergence kind is `serialization` (raw differs, canonical equal). |
| TOOL_REORDER | The divergent segment is a tool, and the tools' canonical hashes are the same multiset in a different order. |
| VOLATILE_VALUE | The divergent segment's text contains an ISO date/datetime or a UUID. The scan runs in memory on the current request in every log mode; only segment indexes leave it. |
| VOLATILE_PREFIX | The predecessor diverged (content or serialization) at the same index, so the segment changes request after request. In EXPLICIT_BREAKPOINT mode a breakpoint must sit at or after it. |
| HISTORY_REWRITE | The divergent segment is a message (an earlier turn edited, summarized or replaced). |
| PREFIX_EDIT | Anything else, e.g. an edited system prompt or tool definition. |

### 8. Semantic Cache
- **Keys** (M4.3, `pcg/fingerprint.py`; ADR-005, 012, 019; REQ-SEC-04):
  - `fingerprint = sha256(POLICY_VERSION, wire_format, upstream, model, system segments, tool segments, generation params)`. Params that do not shape the answer (`metadata`, `user`, `stream_options`, prompt-cache settings, `service_tier`, `store`, `cache_control`) are left out, and `stream` is not a param, so streaming and non-streaming share entries.
  - `history_hash = sha256(every message before the final user turn)`.
  - `scope = sha256(tenant_hash, fingerprint, history_hash)`: the vector-store scope. Hits never cross tenants, wire formats, upstreams, models, prompts, tools, parameters or conversation histories; stored responses are wire-native.
  - `query_text`: the final user turn's text (text blocks joined), the only part embedded.
  - `cache_control` keys are removed before hashing, so moving a provider-cache breakpoint does not split the semantic cache.
  - No key (ineligible) when the last message is not a user turn, or the user turn holds anything but text (images, documents, tool results) or is blank.
  - `POLICY_VERSION` is bumped whenever fingerprint or eligibility rules change, so old entries become unreachable instead of wrong.
- **Embedder** (M4.1, `pcg/embedding.py`): interface with `model_id`, `dim` and `embed(texts) -> list[list[float]]` (unit vectors). Default `FastEmbedder`: `BAAI/bge-small-en-v1.5`, 384 dimensions, fastembed/ONNX on CPU, downloaded at a pinned commit and loaded once, lazily, under a lock (ADR-008). Synchronous, so callers use `asyncio.to_thread`. Only the final user turn is embedded; earlier turns enter the exact-match scope as a hash (ADR-019).
- **VectorStore** interface (ADR-004; built in M4.2, `pcg/vectorstore.py`):
  - `upsert(scope, entry_id, vector, *, expires_at, meta)`: insert or replace; ids are UUIDs, metadata values are scalars, `scope` and `expires_at` are reserved keys.
  - `query(scope, vector, *, now, top_k, min_score, where) -> [VectorHit(id, score, meta)]`: cosine score on unit vectors, best first. Never crosses scopes, and never returns an entry with `expires_at <= now`, even before it is purged (REQ-SC-05).
  - `delete(scope, *, entry_ids, where)`: by ids, by metadata match, or the whole scope.
  - `purge_expired(now) -> int`, across all scopes; `count(scope)`.
  - Backends: `InMemoryVectorStore` (exact search, thread-safe; tests and `memory`), `QdrantVectorStore` (one collection, default `pcg_semantic`, cosine distance, created on first use; `scope` keyword-indexed and `expires_at` float-indexed payload fields; opening a collection of another dimension is refused). Qdrant Cloud's strict mode rejects filters on unindexed fields, so metadata keys used in `where` are declared as `index_keys`. Pinecone and Upstash are not built (`NotImplementedError`).
  - `scope` maps to a Qdrant payload filter (Pinecone/Upstash adapters would use metadata filters too, per ADR-004).
- **ResponseStore** (M4.4, `semantic_responses` table; ADR-021): the full wire-native response body keyed by the vector entry id, with tenant hash, scope, fingerprint, upstream, wire format, model, policy version, embedding model and `expires_at` (`created_at + PCG_CACHE_TTL_S`). Keeps large payloads out of vector metadata limits. No prompt text is stored anywhere: the vector entry holds the embedding, `fingerprint` and `policy`.
- **Gateway flow** (M4.4, `pcg/semantic.py`; ADR-021): on when `PCG_SEMANTIC_CACHE=true`, request records are on (salt set) and `PCG_LOG_MODE` is not `off`.
  - Before the upstream call: request eligibility, then the key, then `lookup` in a worker thread under `PCG_SEMANTIC_TIMEOUT_S` (embed the final user turn, nearest live entry in scope, then the body by id, tenant, scope and expiry). A score at or above the route threshold with a live body is a hit.
  - Hit: the stored body is returned (or replayed as a stream) with `x-pcg-semantic: hit` and `x-pcg-semantic-score`; the upstream is not called. The `requests` row has `semantic = 'hit'`, `similarity`, `upstream_status` NULL, no segments and no classification, and hits are left out of lineage.
  - Miss: the request is proxied as before; the row has `semantic = 'miss'` and the best score found (NULL when the scope was empty). After a non-streaming response, the background task checks response eligibility and writes the body, then the vector (reusing the lookup's embedding); if the vector write fails, the body is deleted.
  - Not yet: streamed responses are not written (no stream reassembly yet), so a streaming client hits only entries written by a non-streaming call.
  - Tags (M4.5): `x-pcg-tags: a,b` attaches tags to an entry written by that request (`semantic_tags` table). Each tag is 1 to 64 of `A-Z a-z 0-9 _ . : -`, starting with a letter or digit, at most 16 per request; an invalid header skips the semantic cache for that request, since its entry could not be invalidated by tag.
  - Every step is behind the fail-open guard (`semantic_key`, `semantic_lookup`, `semantic_replay`, `semantic_write`): an embedder, vector-store or database failure, or a timeout, sends the request upstream unchanged.
- **Eligibility** (M4.3, `pcg/eligibility.py`; REQ-SC-04, REQ-GW-05, G-4):
  - Request (before lookup and write): skipped when the client sends `x-pcg-semantic: bypass`, when temperature exceeds `PCG_SEMANTIC_MAX_TEMPERATURE` (unset counts as the provider default 1.0) unless the client sends `x-pcg-semantic: allow-high-temperature`, or when more than one choice is requested (`n`).
  - Response (before write): 2xx only; Anthropic `type: message`, `stop_reason: end_turn`, text blocks only (no `tool_use`, thinking or server-tool blocks); OpenAI chat `chat.completion` with exactly one choice, `finish_reason: stop`, text content, no tool or function calls, no refusal.
  - Threshold (REQ-SC-03): `PCG_SIM_THRESHOLD` (default 0.93, calibrated in ADR-020), overridden per route (upstream name) by `PCG_SIM_THRESHOLDS`.
- **Expiry and cleanup** (M4.5; REQ-SC-05): every entry expires `PCG_CACHE_TTL_S` after it is written. Lookups never return an expired vector or body. A background task started with the app purges expired bodies, tags and vectors at startup and then every `PCG_SEMANTIC_CLEANUP_INTERVAL_S` (default 300), in a worker thread behind the fail-open guard (`semantic_cleanup`); a failed run is retried at the next interval.
- **Invalidation** (M4.5; REQ-SC-06, ADR-022): `POST /pcg/cache/invalidate` with `{fingerprint?, tags?, ids?}` deletes every entry that matches all the given selectors (any of the tags, any of the ids), across tenants, and returns `{"deleted": n}`. Vectors are deleted first, then bodies, so a failure part-way never leaves a servable stale answer. The fingerprint is the M4.3 hash, also stored on each `semantic_responses` row.
- **Replay** (M4.4, `pcg/sse_replay.py`; REQ-SC-07): a non-streaming hit returns the stored body byte for byte. A streaming hit synthesizes that wire format's stream from the stored message: Anthropic `message_start`, then per text block `content_block_start`, one `text_delta`, `content_block_stop`, then `message_delta` (stop reason and output tokens) and `message_stop`; OpenAI chat a role chunk, one content chunk, a finish chunk, a usage chunk when `stream_options.include_usage` is set, then `data: [DONE]`. Both parse in the official Anthropic and OpenAI Python SDKs (tested). OpenAI Responses replays its typed event sequence (ADR-026); Gemini replays one `alt=sse` event holding the stored response (ADR-027).

### 9. Store (relational)
- SQLAlchemy 2.x + Alembic. SQLite in dev, Postgres when deployed (ADR-003).

### 10. CLI (Phase 3) and Dashboard (Phase 5)
- CLI (M3.3, `pcg/cli.py`, `pcg/reporting.py`): `pcg serve` (binds `127.0.0.1:8080` by default), `pcg report [--session X] [--since 1h] [--usd-per-mtok N] [--json]` (per-session request count, token-weighted hit ratio = cache read / (uncached + write + read) over rows with a known read, busts, tokens lost, class counts, UNEXPLAINED rate, busts by diagnosis), `pcg busts [--since 24h] [--session X] [--limit 50] [--json]`. Both open the database read-only (SQLite `mode=ro`, Postgres read-only transactions) and never migrate or create it. Excerpts past `expires_at` are hidden, and control characters are escaped before printing. `pcg report --fixture trace.jsonl` replays a JSONL trace (`pcg/replay.py`) through the real analysis path into a temporary database, with default settings and `full` log mode, and exits 1 if a line's `expect` fails.
- Admin API (M5.1, `pcg/admin.py`, `pcg/observe.py`; REQ-OBS-01, REQ-OBS-02, REQ-SEC-01; ADR-024): `GET /pcg/requests` (filters: since, tenant, session, classification, diagnosis, semantic), `GET /pcg/requests/{id}` (with segment hashes and its bust event), `GET /pcg/busts`, `GET /pcg/metrics` (provider cache hit ratio over rows with a known read; semantic hit ratio = hits / (hits + misses); tokens saved; busts by diagnosis; USD savings only from prices the caller passes). Listings are newest first with keyset cursors on `(created_at, id)`. All read-only, run in a worker thread, behind the admin token, which is checked before any parameter. Bust excerpts are returned only until they expire; nothing else carries text. API.md's admin section is generated from the OpenAPI schema (`pcg/apidoc.py`).
- Response headers (M5.1): `x-pcg-request-id` is the record id, chosen before the upstream call; `x-pcg-semantic` is `hit|miss|bypass|ineligible` whenever the semantic cache is on, and the same value is stored in `requests.semantic`.
- Dashboard (M5.2, `dashboard/`; REQ-OBS-03, ADR-025): Next.js 16 App Router, server components only except the login form. Pages: overview (provider and semantic hit ratios, tokens saved, busts and classes by count, USD savings from prices the operator enters, over 1h/24h/7d/30d), bust timeline (grouped by day, with diff excerpts), requests (filters, paging) and request detail (fields, lineage, segment hashes with the divergent one marked, bust). It calls the admin API from the server only (`PCG_GATEWAY_URL`), so the token never reaches page scripts. Sign-in sends the token to the gateway to check it, then keeps it in an httpOnly, SameSite=strict cookie (secure in production) for 8 hours; a 401 or 503 from the gateway signs the operator out. Excerpts render as text, and only for requests logged in `full` mode. Headers: CSP, `X-Frame-Options: DENY`, `nosniff`, `no-referrer`, `no-store`.

## Data model

```
requests(
  id uuid pk, created_at, tenant_hash, session_id null, model,
  wire_format, upstream, cache_mode,
  predecessor_id null fk requests, lineage_source null (session|inferred),
  divergence_index null, divergence_kind null (none|append|truncated|serialization|content),
  classification, diagnosis null,
  input_tokens, cache_write_tokens null, cache_read_tokens null, output_tokens,
  latency_ms, upstream_status, semantic (hit|miss|bypass|ineligible) null,
  similarity null, fingerprint null, semantic_entry_id null,
  saved_input_tokens null, saved_output_tokens null, log_mode, body_ref null
)
segments(
  request_id fk, idx, kind (tool|system|message), role null,
  raw_hash, canon_hash, byte_len, has_breakpoint bool,
  pk(request_id, idx)
)
bust_events(
  id pk, request_id fk, segment_idx, diagnosis, diff_excerpt text,
  est_tokens_lost
)
cache_entries(
  id uuid pk, fingerprint, tenant_hash, wire_format, created_at, expires_at,
  tags text[], similarity_threshold_used, response_body jsonb,
  source_request_id fk requests, hit_count int
)
bodies(
  id pk, request_id fk, prompt jsonb null, response jsonb null, expires_at
)
```

Vector entries live in the vector backend, not the relational store (M4.2).

Built so far: `requests` (with `classification`, `diagnosis`, since M4.4 `semantic` and `similarity`, and since M5.1 `fingerprint`, `semantic_entry_id` and `saved_input_tokens` / `saved_output_tokens`; `semantic` is `hit` | `miss` | `bypass` | `ineligible`, NULL when the semantic cache is off), `segments`, `bust_events` (with `created_at` and `expires_at`; `segment_idx` is NULL for a model change) and `semantic_responses` (the ResponseStore, in place of the planned `cache_entries`), via Alembic migrations 0001-0010 (0010 indexes `requests.created_at` for the retention job). `bodies` is planned. The `requests` table is defined twice (SQLAlchemy Table and migration 0001); see ADR-015.

Access control: single-tenant deployment in v1. No Supabase/RLS (ADR-007). Admin API protected by gateway token; every query filters by tenant_hash where applicable.

## Environment

| Var | Purpose |
|---|---|
| `PCG_UPSTREAMS` | Named upstreams: `{name: {wire_format, base_url, auth_style, allow_http?, api_prefix?}}`, validated at startup (ADR-033, ADR-041). |
| `PCG_DEFAULT_UPSTREAM` | Upstream used by bare `/v1/messages` and `/v1/chat/completions`. |
| `PCG_ADMIN_TOKEN` | Bearer token for `/pcg/*` admin routes (except `/pcg/health`). At least 16 characters; unset or shorter disables them (503). |
| `PCG_DB_URL` | SQLite path or Postgres URL. Schema managed by Alembic (`migrations/`), applied at startup. |
| `PCG_TENANT_HASH_SALT` | Secret, at least 32 chars. Keys client API keys into `tenant_hash` via HMAC-SHA256. When unset, request records are disabled (ADR-015). |
| `PCG_VECTOR_BACKEND` | `qdrant` \| `pinecone` \| `upstash` \| `memory`. |
| `PCG_VECTOR_URL`, `PCG_VECTOR_API_KEY` | Vector backend connection. For `qdrant`: an `http(s)` URL is a Qdrant server or Qdrant Cloud (Cloud's REST API listens on port 6333, so the cluster endpoint plus `:6333`); any other value is Qdrant local mode in-process, either a directory or `:memory:`. |
| `PCG_EMBED_MODEL` | Embedding model id; only pinned models in `pcg/embedding.py` are accepted (default `BAAI/bge-small-en-v1.5`, ADR-008). |
| `PCG_EMBED_CACHE_DIR` | Where the pinned embedding model is downloaded (default: the Hugging Face cache). |
| `PCG_SIM_THRESHOLD` | Default similarity threshold (default 0.93, ADR-020). |
| `PCG_SIM_THRESHOLDS` | Per-route overrides as JSON, by upstream name: `{"name": 0.95}`. Names must be registered upstreams. |
| `PCG_SEMANTIC_MAX_TEMPERATURE` | Requests above this temperature skip the semantic cache unless the client opts in (default 1.0). |
| `PCG_SEMANTIC_CACHE` | `true` turns the semantic cache on (default `false`; needs `PCG_TENANT_HASH_SALT`, refused when `PCG_LOG_MODE=off`; ADR-021). |
| `PCG_SEMANTIC_TIMEOUT_S` | Embedding plus lookup must finish within this or the request goes upstream (default 2.0). The first lookup loads the model, so it may time out once. |
| `PCG_CACHE_TTL_S` | Semantic cache entry TTL (default 3600). |
| `PCG_SEMANTIC_CLEANUP_INTERVAL_S` | Seconds between purges of expired semantic entries (default 300). |
| `PCG_PROVIDER_CACHE_TTL_S` | Assumed provider cache TTL for EXPLICIT_BREAKPOINT classification (default 300). |
| `PCG_AUTOPREFIX_CACHE_TTL_MAX_S` | AUTO_PREFIX classification: a gap beyond this is the only time `TTL_EXPIRED` is asserted, since those providers' lifetime is only a lower bound (ADR-017). Default 86400 (24 h). |
| `PCG_LOG_MODE` | `off` \| `hash` \| `full`. |
| `PCG_BODY_RETENTION_H` | Retention window for diff excerpts (default 24 h). |
| `PCG_RETENTION_INTERVAL_S` | How often the retention job clears expired excerpts and, with the semantic cache off, expired stored bodies (default 300; ADR-033). |
| `PCG_RECORD_RETENTION_D` | Request records (`requests` with their `segments` and `bust_events`) older than this many days are deleted by the retention job (default 30; 0 keeps them forever). Must cover `PCG_LINEAGE_WINDOW_S` and `PCG_AUTOPREFIX_CACHE_TTL_MAX_S` (ADR-038). |
| `PCG_GATEWAY_URL` | Dashboard only: where the gateway's admin API listens (default `http://127.0.0.1:8080`). |
| `PCG_DASHBOARD_INSECURE_COOKIE` | Dashboard only: `1` drops the cookie's `secure` flag so a production build works over plain http on localhost. |
| `PCG_LINEAGE_WINDOW_REQUESTS`, `PCG_LINEAGE_WINDOW_S` | Prefix-inference window: compare against at most this many recent same-tenant, same-model requests (default 50) no older than this many seconds (default 3600). |

## Deployment
- Dev: `uvicorn` locally, SQLite, Qdrant local mode (in-process, no Docker) or `memory` backend.
- Test/CI: GitHub Actions (ADR-014). Same as dev; recorded upstream fixtures, in-process/`memory` vector backend, no cloud credentials. Live provider and Qdrant Cloud tests only in the manual `integration.yml` using repo secrets.
- Release: a `v*` tag triggers `release.yml`: build the image, scan it with Trivy, migrate a Postgres service container and check for drift, start the gateway against it, then push `ghcr.io/tunasmelt/cachify` (ADR-031). Nothing is deployed; operators run the image.
- Self-hosted: `docker compose up -d` runs the gateway image with `postgres:19` (`docker-compose.yml`, data in the `postgres` volume at `/var/lib/postgresql`; upgrading from 17: `docs/UPGRADING.md`). The image runs as a non-root user, ships the embedding model for offline use, and works on a read-only filesystem.
- Hosted vector store: Qdrant Cloud cluster (ADR-010). Credentials via `PCG_VECTOR_URL` / `PCG_VECTOR_API_KEY` from a gitignored `.env`; never committed, never logged.

## Source-of-truth rules
- Provider-reported usage is the truth for whether caching happened; the gateway's own prefix math is only used to explain it.
- `requests` table is the source of truth for history; vector store is a disposable index and can be rebuilt from `cache_entries`.
- This doc wins over code comments; DECISIONS.md wins over this doc when they conflict, until this doc is updated.
- External API facts live in API.md with a last-verified date; re-verify before relying on them.
