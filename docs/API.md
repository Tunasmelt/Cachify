---
doc: API
status: draft
last_verified_commit: a4a0cda
updated: 2026-11-03
---

# API

## Own API
Generated from OpenAPI (`/openapi.json`) once Phase 5 lands. Until then, this is the planned surface. **Implemented today (Phase 4, M4.6):** `POST /v1/messages`, `POST /v1/chat/completions`, their `/u/{upstream}/` forms, the request headers `x-pcg-upstream`, `x-pcg-session`, `x-pcg-cache: bypass`, `x-pcg-semantic`, `x-pcg-tags` and `x-pcg-log`, the response headers `x-pcg-semantic: hit` and `x-pcg-semantic-score` (sent on semantic hits only), and the admin routes `GET /pcg/health` and `POST /pcg/cache/invalidate`. Everything else below (other proxy routes, `x-pcg-request-id`, the `miss|bypass|ineligible` values and the other admin routes) is not built yet.

### Proxy
| Method | Path | Auth | Notes |
|---|---|---|---|
| POST | `/v1/messages` | Provider key (forwarded) | anthropic-messages, streaming supported. |
| POST | `/v1/chat/completions` | Provider key (forwarded) | openai-chat. Upstream must have `wire_format: openai-chat`; a mismatch with the endpoint returns 400. |
| POST | `/v1/responses` | Provider key (forwarded) | openai-responses (Phase 5). |
| POST | `/v1beta/models/{model}:generateContent`, `:streamGenerateContent` | Provider key (forwarded) | gemini (Phase 5). |

All proxy routes are also available under `/u/{upstream}/...` to select a named upstream from `PCG_UPSTREAMS`.

Request headers (optional):
- `x-pcg-upstream: <name>`: select a registered upstream (unknown names rejected; no URLs accepted).
- `x-pcg-session: <id>`: explicit lineage.
- `x-pcg-cache: bypass`: skip semantic cache lookup and write.
- `x-pcg-semantic: bypass|allow-high-temperature` (comma-separated): `bypass` is the same as `x-pcg-cache: bypass`; `allow-high-temperature` lets a request above `PCG_SEMANTIC_MAX_TEMPERATURE` use the semantic cache.
- `x-pcg-log: off|hash|full`: per-request log mode, never above `PCG_LOG_MODE` (a higher value is lowered to it). An unknown value means `off`. `off` also skips the semantic cache for that request; diff excerpts are kept only when the request's mode is `full`.
- `x-pcg-tags: a,b`: tags on any cache entry written. Each tag: 1 to 64 of `A-Z a-z 0-9 _ . : -`, starting with a letter or digit; at most 16. An invalid value skips the semantic cache for that request.

Response headers:
- `x-pcg-request-id`
- `x-pcg-semantic: hit|miss|bypass|ineligible` (M4.4 sends `hit` only)
- `x-pcg-semantic-score` (on hit, four decimals)

A semantic hit is a `200` with the stored provider body, byte for byte (same `id` and `usage` as the original call, which are not what this call cost), or, when the client asked to stream, a stream synthesized in that wire format (Anthropic events; OpenAI chunks, with a usage chunk only when `stream_options.include_usage` is set, then `[DONE]`).

### Admin (`PCG_ADMIN_TOKEN` bearer)
Send `Authorization: Bearer <PCG_ADMIN_TOKEN>`. The token must be at least 16 characters; without one the admin routes answer `503` rather than run unauthenticated. Provider keys are never admin tokens.

| Method | Path | Purpose |
|---|---|---|
| GET | `/pcg/health` | Liveness (no auth). |
| GET | `/pcg/requests` | Paginated request records, filters: session, class, since. |
| GET | `/pcg/requests/{id}` | Detail incl. segments and diff. |
| GET | `/pcg/busts` | Bust events with diagnosis. |
| GET | `/pcg/metrics` | Hit ratios, savings estimates. |
| POST | `/pcg/cache/invalidate` | Body: `{fingerprint?, tags?, ids?}`, at least one. Deletes semantic entries matching every given selector (any of the tags, any of the ids), across tenants. `200 {"deleted": n}`; `401` bad or missing token; `409` semantic cache off; `422` invalid body; `503` no admin token configured. |

## External APIs

| API | Pinned version | What we use | Last verified |
|---|---|---|---|
| Anthropic Messages | `anthropic-version: 2023-06-01` | `/v1/messages`, `cache_control`, usage `cache_creation_input_tokens` / `cache_read_input_tokens`, SSE events | Verified 2026-10-03 against platform.claude.com prompt-caching docs: default TTL 5 min, optional 1h (`"ttl":"1h"`, 2x input price); TTL measured from request start. Minimum cacheable length is per model: 512 (Fable 5.x, Opus 5.x, Sonnet 5.5), 1024 (Opus 4/4.1, Sonnet 4/4.5/4.6, Opus 4.8, Sonnet 5), 2048 (Mythos Preview, Opus 4.7, Haiku 3.5), 4096 (Opus 4.5/4.6, Haiku 4.5); shorter prompts are processed uncached with no error. Max 4 `cache_control` breakpoints per request (exceeding returns 400). Usage fields: `cache_creation_input_tokens`, `cache_read_input_tokens`, `input_tokens` (uncached). Caching is opt-in: top-level automatic `cache_control` (the provider applies the breakpoint to the last cacheable block, verified 2026-11-03) or per-block explicit breakpoints. Re-verify before each change to the model table. |
| OpenAI Chat Completions | not version-pinned (unversioned REST) | `/v1/chat/completions`; SSE `data:` chunks ending `data: [DONE]`; usage `prompt_tokens`, `completion_tokens`, `prompt_tokens_details.cached_tokens` (cache reads only; no cache-write field); `prompt_tokens` includes cached tokens. | Verified 2026-11-03 against developers.openai.com prompt-caching guide and the Chat Completions streaming reference. Caching is automatic and prefix-exact for prompts of 1,024+ tokens, with hits in 128-token increments (the 1,024 minimum is stated for GPT-5.6 and later; earlier models vary). **Retention is not one number and depends on the model and the organization's data-retention policy:** GPT-5.6 and later keep entries for a minimum of 30 minutes by default (Responses API `prompt_cache_options.ttl`: `"30m"` or `"12h"`); earlier models use `prompt_cache_retention`: `in_memory` (typically 5 to 10 minutes of inactivity, up to 1 hour) or `24h` (typically ~30 minutes, up to 24 hours), defaulting to `24h` unless the org has Zero Data Retention. Stated lifetimes are minimums or "typical", not guarantees, and the maximum is 24 hours. **Streaming usage:** the final usage chunk (empty `choices`, populated `usage`) is sent only when the client sets `stream_options.include_usage: true`; otherwise every chunk has no usage, which the gateway records as null (it never injects the option, ADR-016). Cache-related request params (`prompt_cache_key`, `prompt_cache_retention`) are passed through unchanged and not interpreted. **Still unverified:** per-provider behavior of OpenAI-compatible APIs. See ADR-017 for how the classifier treats this. |
| OpenAI-compatible providers (Azure, Groq, Together, Mistral, DeepSeek, xAI, OpenRouter, vLLM, Ollama) | TBD | per-provider cache usage fields (may be absent, then NOT_REPORTED) | Not yet: verify per provider before relying on it. |
| OpenAI Responses | TBD | `/v1/responses`, cached-token usage | Not yet: verify before Phase 5. |
| Google Gemini | TBD | `generateContent`, `streamGenerateContent`, implicit caching usage (`cachedContentTokenCount`) | Not yet: verify before Phase 5. |
| Qdrant | client version pinned in lockfile | collections, payload filters, local mode | Free-tier facts checked 2026-09-25 (1 GB free cluster). Connection to the new cluster tested 2026-12-04: `GET /collections` on port 6333 with the `api-key` header returns 200 (0 collections). |
| Pinecone (optional) | SDK pinned | serverless index, namespaces, metadata filter | Free-tier facts checked 2026-09-25 (Starter: 2 GB, 5 indexes, 100 namespaces/index, ~40 KB metadata). |
| Upstash Vector (optional) | SDK pinned | namespaces, metadata, data field | Free-tier facts checked 2026-09-25 (10K queries/day, 100 namespaces, 1536 max dims, 48 KB metadata). |

Rule: any code depending on an external fact above must reference this table; update the date when re-verified.
