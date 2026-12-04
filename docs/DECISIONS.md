---
doc: DECISIONS
status: append-only
last_verified_commit: a4a0cda
updated: 2026-11-03
---

# Decision log (append-only)

Format: ID, date, status (Proposed | Accepted | Superseded by X), context, decision, consequences.

## ADR-001: Python + FastAPI reverse proxy
- Date: 2026-09-25 · Status: Accepted
- Context: Need async streaming passthrough and fast iteration; matches existing stack.
- Decision: FastAPI + httpx AsyncClient; SSE handled manually.
- Consequences: Python overhead on the hot path; keep hot path minimal, push analysis to background tasks.

## ADR-002: Anthropic first
- Date: 2026-09-25 · Status: Accepted (phasing amended by ADR-011: openai-chat moved to Phase 2)
- Context: Explicit `cache_control` breakpoints and separate cache write/read usage fields make bust detection precise.
- Decision: AnthropicAdapter in Phase 1; OpenAI in Phase 5.
- Consequences: Adapter interface must not leak Anthropic-specific shapes into core.

## ADR-003: Split storage: relational log + vector index
- Date: 2026-09-25 · Status: Accepted
- Context: Bust detection needs lineage, joins, aggregation. Semantic cache needs similarity search.
- Decision: Relational DB (SQLite dev, Postgres deploy) for everything durable; vector store holds only vectors + small metadata.
- Consequences: Vector store is rebuildable; response bodies never depend on vector metadata limits.

## ADR-004: Vector store behind an interface, Qdrant as default
- Date: 2026-09-25 · Status: Accepted (confirmed by ADR-010)
- Context: Candidates compared on free tiers: Qdrant Cloud (1 GB free cluster, local in-process mode, payload filters), Pinecone Starter (2 GB, but 100 namespaces per index), Upstash Vector (free, 100 namespaces, 10K queries/day, 1536 max dims), Redis Cloud (free 30 MB).
- Decision: Define `VectorStore` interface. Default backend Qdrant (local mode for dev/CI, Qdrant Cloud free for hosted). Pinecone and Upstash adapters as optional.
- Consequences: If namespaces are used for scoping, Pinecone/Upstash free tiers cap distinct fingerprints at 100 per index; adapters for those must scope with metadata filters instead.

## ADR-005: Semantic cache scoped by context fingerprint + tenant
- Date: 2026-09-25 · Status: Accepted
- Context: Classic semantic-cache bug is returning an answer from a different system prompt / conversation.
- Decision: Lookups filtered by fingerprint(model, system, tools, policy_version) and tenant_hash.
- Consequences: Lower hit rate, much higher correctness. Changing the system prompt naturally invalidates.

## ADR-006: Dual hashing (raw + canonical)
- Date: 2026-09-25 · Status: Accepted
- Context: Provider caches match on the rendered prompt, so serialization changes (key order, whitespace) can bust cache even when meaning is identical.
- Decision: Store both hashes per segment.
- Consequences: Enables the "serialization nondeterminism" diagnosis; slightly more storage.

## ADR-007: No Supabase
- Date: 2026-09-25 · Status: Accepted
- Context: Harris chose to move off Supabase for this project.
- Decision: Plain SQLAlchemy against SQLite/Postgres; no RLS dependency.
- Consequences: Tenant scoping enforced in application queries.

## ADR-008: Local embeddings by default
- Date: 2026-09-25 · Status: Accepted 2026-12-04 (resolves OQ-2)
- Context: Free, low latency, no extra API key, and prompts never leave the machine to be embedded; must fit vector store dimension limits.
- Decision: `BAAI/bge-small-en-v1.5` (384 dimensions, MIT license) run locally by fastembed (ONNX, CPU). The ONNX export `Qdrant/bge-small-en-v1.5-onnx-Q` is downloaded with `huggingface_hub` at a pinned commit (`aa8f8b0`, recorded in `pcg/embedding.py`) into `PCG_EMBED_CACHE_DIR`, and fastembed loads that local copy, so a changed upstream repo cannot change the model. Only pinned models are accepted. Vectors are L2-normalized. The `Embedder` interface (`model_id`, `dim`, `embed`) leaves room for API models.
- Consequences: ~70 MB download on first use. New runtime dependencies through fastembed (onnxruntime, tokenizers, huggingface-hub, numpy); `pip-audit` covers them. The Qdrant collection vector size is 384. Embedding is CPU-bound and synchronous, so the gateway must call it off the event loop. Changing the model later means a new collection (vectors are not comparable across models).

## ADR-009: Fail-open gateway
- Date: 2026-09-25 · Status: Accepted
- Context: A diagnostics tool must never break the thing it observes.
- Decision: All non-forwarding work is wrapped and runs after the client response where possible.
- Consequences: Some requests may be missing analysis; record `analysis_error` counts.

## ADR-010: Qdrant confirmed; hosted on Qdrant Cloud
- Date: 2026-09-25 · Status: Accepted (resolves ADR-004)
- Context: Harris confirmed Qdrant and provisioned a Qdrant Cloud cluster.
- Decision: Qdrant is the default vector backend. Dev/CI use local in-process mode or `memory`; the hosted cluster is used via `PCG_VECTOR_URL` + `PCG_VECTOR_API_KEY`, supplied only through a gitignored `.env`. Pinecone/Upstash remain optional adapters.
- Consequences: The key must never appear in docs, fixtures, DB or logs (SECURITY G-2). CI must not need the cloud cluster. Cluster URL still to be recorded in `.env` (not in docs).

## ADR-014: GitHub Actions CI/CD and PR-per-milestone workflow
- Date: 2026-09-27 · Status: Accepted
- Context: Codex implements, Claude audits; needs an enforced, reviewable trail per change.
- Decision: GitHub is the remote. Every milestone is one branch (`phase-N/mN.M-slug`) and one PR into `main`. `main` is protected: PR required, required status checks green, no direct pushes. GitHub Actions runs the standard gate commands, secret scan and dependency audit on every PR; a deploy workflow builds and publishes the Docker image on version tags (Phase 6). Live-provider and Qdrant Cloud tests run only via manual `workflow_dispatch` using repo secrets, never on PRs from forks.
- Consequences: Claude's audit is recorded as a PR review comment before merge; gate reviews (`reviews/phase-N-gate.md`) are committed in the phase's final PR. CI must pass without any cloud credentials. Deploy target (registry/host) is decided at M6.3.

## ADR-011: Wire-format-family adapters and a canonical request model
- Date: 2026-09-27 · Status: Accepted (amends ADR-002 phasing)
- Context: Goal is to work with any LLM. Vendors share a few wire protocols; adapting per vendor would explode.
- Decision: One adapter per wire format (anthropic-messages, openai-chat, openai-responses, gemini). Adapters convert to a `CanonicalRequest`; all core components (segmenter, hasher, lineage, diff, classifier, fingerprint, eligibility) see only canonical types. Adapter contract: `parse_request`, `forward`, `extract_usage`, `cache_profile`, `is_cacheable_response`, `render_response`, `synthesize_sse`, auth header names.
- Consequences: No provider shapes in core. OpenAI-chat moves to Phase 2 to prove the abstraction early and covers Azure, Groq, Together, Mistral, DeepSeek, xAI, OpenRouter, vLLM, Ollama, etc. A shared adapter conformance suite gates every adapter.

## ADR-012: Upstream registry and routing
- Date: 2026-09-27 · Status: Accepted
- Context: Multiple providers require routing, but REQ-SEC-03 forbids user-controlled upstream URLs.
- Decision: `PCG_UPSTREAMS` maps name to `{wire_format, base_url, auth_style}`, validated against an allowlist at startup. Clients choose by `/u/{name}/...` or `x-pcg-upstream`. Bare `/v1/messages` and `/v1/chat/completions` use `PCG_DEFAULT_UPSTREAM`. Client keys forwarded unchanged.
- Consequences: No failover or load balancing. Fingerprint includes `wire_format` and `upstream`, so semantic hits never cross formats and no translation layer is needed.

## ADR-013: CacheProfile and NOT_REPORTED
- Date: 2026-09-27 · Status: Accepted
- Context: Providers differ: Anthropic has explicit breakpoints; OpenAI/DeepSeek/Gemini-implicit cache prefixes automatically; some (local models) report nothing.
- Decision: Each adapter exposes a `CacheProfile` (`cache_mode`: EXPLICIT_BREAKPOINT | AUTO_PREFIX | NONE; `min_cacheable_tokens(model)`; `default_ttl_s`; `usage_reporting`: full | read_only | none; `segment_order`). Usage cache fields are nullable (unknown ≠ 0). New class `NOT_REPORTED`. The classifier selects rules by cache_mode.
- Consequences: Detector still gives hash diffs and lineage for providers that report nothing. Schema gains `wire_format`, `upstream`, `cache_mode` on requests and nullable cache token columns.

## ADR-015: Tenant hashing salt, request-record scope, Alembic-managed schema
- Date: 2026-10-05 · Status: Accepted
- Context: SECURITY.md requires `tenant_hash` to be a salted hash and forbids storing raw keys, but no salt setting existed. ARCHITECTURE.md specifies Alembic for migrations. M1.3 needs to persist per-request records.
- Decision: `PCG_TENANT_HASH_SALT` (secret, at least 32 chars) keys `tenant_hash = HMAC-SHA256(salt, client_api_key)`. The raw key is never stored or logged. If the salt is unset, request records are disabled and a warning is logged; proxying is unaffected. The `requests` table is created by an Alembic revision applied at app startup; a migration failure disables recording and does not stop the gateway (REQ-GW-06). Records are written after the client response (non-stream: BackgroundTasks; stream: after the last chunk) and never change the response on failure.
- Consequences: Rotating the salt changes every tenant_hash, so existing rows become unlinkable to their tenant; treat the salt like a long-lived secret and never rotate it casually. The `requests` table is defined both as a SQLAlchemy Table (for inserts) and in migration 0001; they must be kept in sync, and a later milestone should derive one from the other. The migration path resolves relative to the repo root, which must be revisited for the Docker image in M6.3.

## ADR-016: Canonical usage means uncached input; OpenAI cache fields
- Date: 2026-11-01 · Status: Accepted
- Context: Anthropic's `input_tokens` excludes cached tokens, while OpenAI Chat Completions' `prompt_tokens` includes them and reports only `cached_tokens` (reads; no write field). The `requests` table and the classifier need one meaning for `input_tokens`.
- Decision: `Usage.input_tokens` is always uncached input. The openai-chat adapter stores `prompt_tokens - cached_tokens`, `cache_read_tokens = cached_tokens`, and `cache_write_tokens = NULL` (not reported). If `prompt_tokens_details.cached_tokens` is absent, `cache_read_tokens` is NULL (unknown, not zero) and `input_tokens` is `prompt_tokens`. The openai-chat profile is `AUTO_PREFIX`, `usage_reporting = READ_ONLY`, minimum 1,024 tokens, and a placeholder `default_ttl_s` of 300 that is explicitly unverified. The gateway never injects `stream_options.include_usage`, since that would change the client's bytes and the cache prefix; streams without a usage chunk record NULL usage.
- Consequences: Total prompt size is `input_tokens + cache_read_tokens` for both formats where cache reads are known. Cost estimates must price the two parts separately. The classifier must treat OpenAI-format rows with NULL `cache_write_tokens` as read-only reporting. Revisit the TTL placeholder before Phase 3 classification.

## ADR-017: OpenAI cache lifetime is a lower bound, not a TTL
- Date: 2026-11-03 · Status: Accepted (resolves the TTL placeholder in ADR-016)
- Context: Verified against OpenAI's docs (API.md): there is no single retention window. It depends on the model and the organization's data-retention policy: GPT-5.6 and later guarantee at least 30 minutes; earlier models keep entries about 5 to 10 minutes of inactivity (`in_memory`) or up to 24 hours (`24h`). Stated lifetimes are minimums or "typical", never guarantees. The request does not tell the gateway which applies.
- Decision: The openai-chat profile keeps `default_ttl_s = 300` as a conservative lower bound only. For `AUTO_PREFIX` providers the classifier never asserts `TTL_EXPIRED` from a gap alone. A miss with no divergence is `TTL_EXPIRED` only if the gap exceeds a configurable upper bound (`PCG_PROVIDER_CACHE_TTL_S` is for EXPLICIT_BREAKPOINT; M3.1 added `PCG_AUTOPREFIX_CACHE_TTL_MAX_S` for AUTO_PREFIX, default 86400 s, the documented 24 h maximum); between the lower and upper bound with no divergence it is `UNEXPLAINED`. `stream_options.include_usage` is confirmed client-controlled (final chunk has empty `choices` and `usage`); the gateway still never injects it (ADR-016).
- Consequences: Fewer confident `TTL_EXPIRED` labels for OpenAI-format traffic, in exchange for no false claims. Revisit if OpenAI exposes the applied lifetime in responses.

## ADR-018: Diff excerpt storage
- Date: 2026-11-03 · Status: Accepted (resolves the REQ-BD-04 deferral from G2)
- Context: A text diff needs the predecessor's segment text, which is not stored. SECURITY requires excerpts to obey `PCG_LOG_MODE` and every stored field to expire (G-5).
- Decision: Only when the effective log mode is `full`, keep the text of recent requests' segments in a bounded in-memory LRU (bounded by request count and bytes, never persisted). At insert time, if the request diverges and the predecessor's text is in the LRU, compute a length-capped excerpt and store it in `bust_events.diff_excerpt` with an `expires_at` driven by `PCG_BODY_RETENTION_H`. In `hash` and `off` modes no text is kept anywhere and `diff_excerpt` is NULL.
- Consequences: Excerpts survive restarts (they live in `bust_events`) but cannot be produced for a predecessor evicted from the LRU or sent before a restart; those rows have a divergence index and kind but a NULL excerpt. No new always-on storage of prompt text. A retention job for `bust_events` is needed by Phase 6.

## ADR-019: Semantic cache scope for multi-turn conversations
- Date: 2026-12-04 · Status: Accepted (resolves OQ-4)
- Context: Embedding only the final user turn lets the same short question ("and in French?") match across conversations where it means different things. Embedding many turns dilutes the similarity signal.
- Decision: Embed only the final user turn. Add a hash of every earlier turn (their `canon_hash` values in order) to the exact-match scope next to the ADR-005 fingerprint, so a hit needs the same tenant, model, system, tools and conversation history, plus a similar final question.
- Consequences: Hits only within the same conversation prefix (typically a repeated first question, or retried and regenerated turns), never across different histories. Fewer hits, no out-of-context answers. Implemented with fingerprinting in M4.3.

## ADR-020: Default similarity threshold 0.93, calibrated on the chosen model
- Date: 2026-12-04 · Status: Accepted (changes the `PCG_SIM_THRESHOLD` default from 0.85)
- Context: The 0.85 default predates the model choice (ADR-008). Measured with `BAAI/bge-small-en-v1.5`, paraphrases score 0.937 to 0.971, but same-shape questions with a different answer score up to 0.915 ("Translate 'good morning' to French" vs "... to Spanish"; "capital of France" vs "capital of Germany" is 0.795). At 0.85 the gateway would serve the French answer to the Spanish question.
- Decision: Default 0.93. It separates every measured paraphrase from every measured near miss. Per-route overrides stay available (`PCG_SIM_THRESHOLDS`). The calibration is kept as a live test (`test_default_threshold_separates_paraphrases_from_near_misses`, run with `--embed-live`).
- Consequences: Fewer hits than 0.85, and the margin is thin (0.915 against 0.937), so short templated prompts that differ in one word remain the main risk. The sample is small; the Phase 6 corpus should re-measure this on real traffic. Any model change must re-run the calibration.

## ADR-021: Semantic cache storage, opt-in and fail-open wiring
- Date: 2026-12-04 · Status: Accepted
- Context: A semantic hit has to return a whole provider response, so the gateway must keep response bodies, which are content. `PCG_LOG_MODE` governs how much content is kept, and the gateway must fail open (REQ-GW-06) and not block the event loop on embedding.
- Decision: The semantic cache is opt-in (`PCG_SEMANTIC_CACHE`, default false), needs request records (the salt, for tenant scoping) and is refused when `PCG_LOG_MODE=off`. Response bodies go to a `semantic_responses` table with `expires_at`; no prompt text is stored anywhere (the vector entry holds the embedding and hashes only). Writes put the body first and the vector second, deleting the body if the vector write fails, so a vector hit always has a body; a lookup re-checks the body's tenant, scope and expiry. Lookup runs in a worker thread under `PCG_SEMANTIC_TIMEOUT_S`; any failure is a miss. Hits are recorded in `requests` (`semantic`, `similarity`) with no segments and are excluded from lineage, since they never touched the provider cache. A non-streaming hit is returned byte for byte, including the original `id` and `usage`. Only non-streaming responses are written for now.
- Consequences: Turning the cache on stores answers in the database for `PCG_CACHE_TTL_S`, even in `hash` log mode; operators opt in knowingly. Expired rows stay until the cleanup job (M4.5). Replayed `usage` describes the original call, so clients that bill from it over-count; the `requests` row is the source of truth. Streaming-only clients get no entries until stream reassembly lands.

## ADR-022: Semantic cache invalidation and cleanup
- Date: 2026-12-04 · Status: Accepted
- Context: REQ-SC-05 and REQ-SC-06 need expired entries purged and entries dropped on demand by fingerprint or tag, through an admin API that needs its own token (REQ-SEC-01).
- Decision: `POST /pcg/cache/invalidate` takes `{fingerprint?, tags?, ids?}` (at least one) and deletes the entries matching all given selectors, OR within `tags` and `ids`. It is an operator action, so it spans tenants. Vectors are deleted before bodies. Admin routes need `PCG_ADMIN_TOKEN` as a bearer token, compared in constant time; an unset token or one under 16 characters disables them (503) rather than leave them open, which also stops the `.env.example` placeholder (`replace-me`) from working. Tags come from `x-pcg-tags` and are validated; an invalid header skips the semantic cache for that request, so no entry exists that a tag invalidation would miss. Cleanup is an in-process task (startup, then every `PCG_SEMANTIC_CLEANUP_INTERVAL_S`), fail-open.
- Consequences: AND across selectors deletes less than a union would, so an operator who wants both must send two calls. Several gateway replicas each run cleanup; the deletes are idempotent, so this only costs duplicate work. Fingerprints are not exposed by any API yet (Phase 5 admin routes); today they are read from `semantic_responses`.

## ADR-023: Per-request log mode (`x-pcg-log`)
- Date: 2026-12-04 · Status: Accepted
- Context: REQ-GW-05 needs a per-request opt-out from body logging; API.md specifies `x-pcg-log: off|hash|full`, capped at the server mode. G4 was conditional on it.
- Decision: the request's log mode is the lower of `x-pcg-log` and `PCG_LOG_MODE` (order `off` < `hash` < `full`). A missing or empty header keeps the server mode; an unknown value means `off`, because a client that tried to ask for less logging must never get more. The mode is recorded per request, segment text for diff excerpts is held only in `full`, and `off` skips the semantic cache entirely (lookup and write), matching ADR-021's refusal of the semantic cache under a server-wide `off`.
- Consequences: a per-request `off` keeps exactly what a server-wide `off` keeps (hashes, lineage, classification; the G2 open item on whether `off` should keep those applies to both). A request in `hash` mode after a `full` one gets no excerpt, and its text is not held for the next request. A typo in the header costs the client its semantic cache for that request rather than leaking content.

## ADR-024: Admin read API, request ids and semantic outcome headers
- Date: 2026-12-04 · Status: Accepted
- Context: M5.1 needs request records, busts and metrics over HTTP for the dashboard (REQ-OBS-01, REQ-OBS-02), behind the admin token (REQ-SEC-01). G4 left two gaps for Phase 5: the `miss|bypass|ineligible` header values and a way to find an entry's fingerprint.
- Decision: read-only routes `GET /pcg/requests`, `/pcg/requests/{id}`, `/pcg/busts`, `/pcg/metrics`, operator-scoped (all tenants, with a `tenant` filter), paged newest first with opaque keyset cursors on `(created_at, id)`. The admin token is a route dependency, so it is checked before parameters are validated, and every admin error uses one `{"error", "details"?}` body. Each request gets its record id before the upstream call and returns it as `x-pcg-request-id`. `x-pcg-semantic` is sent whenever the semantic cache is on and the same value is stored in `requests.semantic`: `bypass` for a client opt-out (including `x-pcg-log: off`), `ineligible` for policy, `miss` for a lookup that found nothing or failed, `hit`. Migration 0009 adds `requests.fingerprint` (so a record shows what to invalidate), `semantic_entry_id`, and `saved_input_tokens` / `saved_output_tokens` on hits (the original call's usage, read from the stored body); hit rows keep their own usage columns null because a hit spends nothing. Metrics report tokens; USD savings only from prices the caller passes, since the gateway keeps no price table (the CLI made the same choice). API.md's admin section is generated from the OpenAPI schema and a test fails when it is stale.
- Consequences: a failed lookup counts as a miss in the semantic hit ratio, which understates the cache rather than hiding outages. Paging is stable under concurrent inserts but not a snapshot. Request ids are sent only when the request is recorded. The proxy routes stay out of the generated section: OpenAPI does not describe their provider-native bodies.

## ADR-025: Dashboard: Next.js server components over the admin API, the token as the session
- Date: 2026-12-04 · Status: Accepted
- Context: M5.2 needs a dashboard (REQ-OBS-03) behind the admin token (REQ-SEC-01, G5) that renders no prompt text in `hash`/`off` log mode, and treats any excerpt as hostile (SECURITY.md).
- Decision: a Next.js 16 App Router app in `dashboard/` (pnpm, pinned versions, lockfile committed). Pages are server components that call the admin API from the server only; the one client component is the login form. The admin token is the session: the operator enters it, the dashboard asks the gateway whether it is valid, and keeps it in an httpOnly, SameSite=strict cookie (secure in production, 8 hours). The dashboard holds no secret of its own and the gateway stays the only authority; a 401/503 signs the operator out. Excerpts render as text and only when the request's `log_mode` is `full` (the bust list gained `log_mode` for this). No charting library: counts and a day-grouped timeline. TypeScript is pinned to 6.0.3 because Next's build-time type check uses the TypeScript JS API. CI: a `Dashboard` workflow (install with frozen lockfile, `pnpm audit --prod`, typecheck, test, build) on pull requests touching `dashboard/`.
- Consequences: anyone who can read the dashboard's cookies has the admin token, as they would with any bearer session; the cookie is not readable by page scripts and is never sent cross-site. The CSP allows inline scripts for hydration; a nonce-based CSP needs a request proxy and is left as hardening. The `Dashboard` check is not yet a required status check; add it to branch protection once it has run on `main`.

## ADR-026: openai-responses adapter, usage normalization and semantic-cache limits
- Date: 2026-12-04 · Status: Accepted
- Context: M5.3 adds `POST /v1/responses` (REQ-GW-01). Facts re-verified 2026-12-04 (API.md): `usage.input_tokens` includes `input_tokens_details.cached_tokens` (reads) and, for models with `prompt_cache_options` (GPT-5.6 and later), `input_tokens_details.cache_write_tokens`; earlier models report reads only. Streams are typed events (`response.created` ... `response.completed`), each with a `sequence_number`; usage arrives only on the terminal `response.completed`, `response.incomplete` or `response.failed` event. The request can reference state the gateway never sees: `previous_response_id`, `conversation`, stored `prompt` templates, and `background` runs.
- Decision: an `OpenAIResponsesAdapter` with segments in wire order: tools, then `instructions` (a string becomes one SYSTEM segment with role `instructions`; an item list keeps each item's role), then `input` (a string is one user MESSAGE segment; typed items such as `function_call_output` are MESSAGE segments whose role is the item type). `has_breakpoint` marks items carrying `prompt_cache_breakpoint`. Cache mode AUTO_PREFIX, usage reporting READ_ONLY (writes are recorded when reported, otherwise NULL), the same 300 s TTL lower bound as Chat Completions (ADR-017). Canonical `input_tokens` = `input_tokens - cached_tokens - cache_write_tokens` (ADR-016). The stream parser keys on each frame's `type`, ignores `[DONE]` and noise, and takes `stop_reason` from `incomplete_details.reason` or `status`. Semantic cache: a request with `previous_response_id`, `conversation`, `prompt` or `background: true` is ineligible, because its answer depends on context outside the body. Only a `completed` response whose output is assistant `message` items of `output_text` parts (reasoning items allowed beside them) is stored; function calls, hosted-tool calls, refusals, and incomplete or failed responses never are. `input_text` parts and a string `input` count as plain text for the query; `prompt_cache_breakpoint` is stripped like `cache_control`, and `prompt_cache_options` and `safety_identifier` are neutral params. A streamed hit is synthesized as the Responses event sequence (one delta per text part), checked with the official SDK.
- Consequences: a replayed body keeps the original response `id`; with `store: true` that id names the original stored response, which belongs to the same tenant and conversation scope, so chaining on it continues the cached exchange. Requests chained by `previous_response_id` carry only the new turn, so their segments and lineage cover only what was sent. The profile stays READ_ONLY even though newer models also report writes. The `prompt` template feature was scheduled for shutdown on 2026-11-30; it stays ineligible either way.

## ADR-027: gemini adapter: the model in the route, usage normalization and semantic-cache limits
- Date: 2026-12-04 · Status: Accepted
- Context: M5.4 adds the native Gemini API (REQ-GW-01). Unlike the other formats, the model and the streaming choice are in the URL (`/v1beta/models/{model}:generateContent` or `:streamGenerateContent`, streamed as SSE with `?alt=sse`, otherwise as one JSON array), and the client key may be sent as `?key=`. Facts verified 2026-12-04 (API.md): `promptTokenCount` includes `cachedContentTokenCount`; protobuf JSON omits zero counts; implicit caching is on for Gemini 2.5 and later with minimums of 2,048 (2.5) and 4,096 (3, 4) tokens and no guaranteed retention; each SSE event is a whole GenerateContentResponse with no end marker. The official `google-genai` SDK could not be added as a dev dependency in this session, so the replayed stream is checked against the SDK's published decoder logic, not run through the SDK.
- Decision: routes `POST /v1beta/models/{model}:{method}` and `/u/{upstream}/...`, accepting `generateContent` and `streamGenerateContent` only. The model id must match `[A-Za-z0-9][A-Za-z0-9._-]{0,127}`, so it cannot alter the upstream path. A `?key=` query parameter is refused with 400 (keys belong in `x-goog-api-key`, which also keeps them out of URLs and logs); only `alt` is forwarded upstream. The route passes the model, the stream flag and `alt` to `parse_request` as the pseudo-headers `:model`, `:stream` and `:alt`; clients cannot send header names starting with a colon, so the adapter contract stays unchanged. Segments: each `tools` entry, `systemInstruction`, then `contents` (roles `user`, `model`; a missing role means `user`). Cache mode AUTO_PREFIX, usage reporting READ_ONLY, a 300 s TTL lower bound. Canonical usage: input = `promptTokenCount + toolUsePromptTokenCount - cachedContentTokenCount`; output = `candidatesTokenCount + thoughtsTokenCount` (both billed as output); cache read = `cachedContentTokenCount`, 0 when omitted; cache write NULL. The stream parser accepts SSE or the JSON array, takes the latest `usageMetadata`, and treats the stream as complete once a `finishReason` appears. Semantic cache: temperature and `candidateCount` are read from `generationConfig`; `cachedContent` (an explicit cache, hidden context) and non-SSE streams are ineligible; only one candidate with `finishReason: STOP` whose parts are all plain text (a `thoughtSignature` allowed, thought summaries not) is stored; a blocked prompt never is. The query is the final user turn when every part is `{"text"}`. `labels`, `serviceTier` and `alt` are neutral params. A streamed hit is one SSE event holding the stored response.
- Consequences: clients that authenticate with `?key=` must switch to the header. Requests that use `cachedContent` carry only part of their prompt, so segments and lineage cover only what was sent. A model-level minimum table is approximate for unknown models (they get 4,096). Gemini replay is not yet run through the official SDK; add `google-genai` as a dev dependency and an SDK replay test when allowed.

## ADR-028: live Gemini checks, and streamed bodies are decoded before they reach the client
- Date: 2026-12-04 · Status: Accepted
- Context: ADR-027 left three Gemini facts unconfirmed (which stream chunks carry usage, snake_case keys, the replay against real answers). A Gemini key is now available locally. Running the gateway against the live API showed that, without `alt=sse`, Google gzips the JSON-array stream, and the gateway's stream path passed upstream bytes through raw (`aiter_raw`) without forwarding `content-encoding`, so the client received compressed bytes it could not read and the stream tee parsed garbage. The same holds for any provider that compresses a stream.
- Decision: the stream path forwards decoded bytes (`aiter_bytes`), as the non-streaming and error paths already did; `content-encoding` stays unforwarded. "Byte-identical passthrough" means identical decoded content. Live checks get their own opt-in, `pytest -m gemini_live --gemini-live`, reading `PCG_GEMINI_API_KEY` from the environment and sending it only as `x-goog-api-key`; `integration.yml` runs them when the `PCG_GEMINI_API_KEY` secret is set. They use `gemini-3.5-flash-lite` and cover passthrough and records, SSE and JSON-array streams, snake_case bodies, implicit cache reads, and a semantic hit replayed as SSE.
- Consequences: the gateway now decompresses streams in memory, which costs a little CPU for compressed streams and nothing otherwise. Compression between the gateway and its client is left to the server in front of it. The live tests cost a few cents per run, and the implicit-cache test retries up to four times because caching is best effort.

## ADR-029: the bust-trace corpus is generated from named scenarios and replayed by `pytest -m corpus`
- Date: 2026-12-04 · Status: Accepted
- Context: G6 runs `pytest -m corpus`, and M6.1 asks for a QA-style regression suite of deliberately cache-busting agent traces. The G3 corpus (`tests/traces/basic.jsonl`) proves every class and diagnosis exists, but as one long synthetic session it does not read as the mistakes real agents make, and it covers only two wire formats. Hand-written JSONL lines with full request bodies are hard to review and easy to get subtly wrong (a history that does not grow, a tool list that is not really reordered).
- Decision: `tests/corpus/build.py` defines one scenario per anti-pattern, each one agent session on one wire format: a clock in the system prompt, tool schemas re-serialized with another key order, a summarized history, an edited and resent last message, tools emitted in set order, a per-task trace id after the system prompt, a model router, a sliding context window, a turn counter and a date in the system instruction. Healthy controls (`healthy_*`) show the fix or a legitimate miss: the timestamp or counter moved to the newest turn, a pause longer than the cache lifetime, prompts under the minimum, append-only sessions, and inferred lineage. Every line carries the classification and diagnosis it must get. The generated JSONL files are committed so they can be read and replayed with `pcg report --fixture`, and a test fails when they drift from the generator. `tests/test_corpus.py` (marker `corpus`) replays each file through the real analysis path (`pcg.replay`), requires zero mismatches, no UNEXPLAINED, a cold start first, exactly the scenario's declared diagnoses on its busts and none in a control, and coverage of all seven diagnoses and all four wire formats, each with a bust scenario and a control. Usage numbers are self-consistent: a read never exceeds the prefix shared with an earlier request. The research agent's instructions are a realistic 4 KB, so the AUTO_PREFIX byte-length estimate behaves as it would on real prompts.
- Consequences: A mutation check of the classification, diagnosis and breakpoint rules (18 mutations) found 17 killed by the corpus. The survivor, EXPLICIT_BREAKPOINT ignoring whether the read was reduced, cannot change any outcome when usage is self-consistent within a session; a unit test in `tests/test_classify.py` now covers it (a sibling session's cache entry can make the read no smaller). The corpus records one deliberate behaviour as expected: after a volatile value has busted the cache once, later requests that read the same reduced prefix are HEALTHY, because loss is measured against the predecessor; the bust is reported where reuse dropped. New anti-patterns are added as scenarios in `build.py`, then `python -m tests.corpus.build` regenerates the files.

## ADR-030: gateway overhead is measured around a timed upstream; records never delay a response
- Date: 2026-12-04 · Status: Accepted
- Context: REQ-GW-04 caps the gateway's added latency at 15 ms p95 on the cache-miss path, excluding embedding. Comparing a direct call with a gateway call subtracts two noisy totals, which fails against a real provider whose own latency varies by hundreds of milliseconds. The first measurements also showed three defects. (1) A stream's request record (lineage lookup, classification, segment rows) was written inside the stream generator, before the client received the last byte: about 24 ms p50 and 54 ms p95 of overhead on streams, with spikes near 1 s. (2) When the client cut a stream off, the write ran in a cancelled scope and the record was lost. (3) On SQLite, overlapping record writes from worker threads failed with "database is locked" for 1 to 2% of requests, because a commit can stall for seconds (rollback-journal churn, notably on Windows) and the default busy timeout is 5 s.
- Decision: `bench/latency.py` serves the real gateway under uvicorn on a free localhost port and wraps its upstream transport, so each upstream call is timed from send to last byte. Overhead per request is the client-observed time minus the upstream time (minus embedding time in the semantic scenario). Scenarios cover every wire format, plain and streamed, against recorded provider responses, plus anthropic with the semantic cache on (every request a miss, a 384-dimension hashing embedder). `--assert-p95-ms 15` fails when the worst scenario's p95 exceeds the budget; CI runs it. `--gemini-live` runs the gemini scenarios against the real API with `PCG_GEMINI_API_KEY`. In the gateway, a stream that ends normally queues its record write as a background task, which runs after the response; a stream cut off by a disconnect or an upstream error gets a detached task instead (Starlette skips background tasks after a disconnect), and the app waits for those at shutdown. The SQLite store uses WAL and a 30 s busy timeout.
- Consequences: Measured on a Windows development machine (300 requests per scenario, about 13 KB agent prompts): worst p95 9.1 to 11.2 ms across runs, streams about 4 ms p50 and 6 to 9 ms p95 (from 24 and 54 ms). Live Gemini: worst p95 5.5 ms (gemini-3.5-flash-lite, 40 requests per scenario, upstream p50 4.5 s plain and 6.2 s streamed), which shows the measurement holds when the provider dominates the total. Records are written slightly later than the response, so a reader that queries right after a stream may not see its record yet (tests use the test client, which waits for background tasks). WAL adds `-wal` and `-shm` files beside a SQLite database. The CI step adds about a minute and could flake on a very noisy runner; the budget has 25 to 40% headroom.
