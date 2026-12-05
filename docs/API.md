---
doc: API
status: draft
last_verified_commit: a4a0cda
updated: 2026-11-03
---

# API

## Own API
The admin section below is generated from OpenAPI (`python -m pcg.apidoc`; a test fails when it is stale). **Implemented today (Phase 5, M5.4):** `POST /v1/messages`, `POST /v1/chat/completions`, `POST /v1/responses`, `POST /v1beta/models/{model}:generateContent` and `:streamGenerateContent`, their `/u/{upstream}/` forms, the request headers `x-pcg-upstream`, `x-pcg-session`, `x-pcg-cache: bypass`, `x-pcg-semantic`, `x-pcg-tags` and `x-pcg-log`, the response headers `x-pcg-request-id`, `x-pcg-semantic` and `x-pcg-semantic-score`, and every admin route below.

### Proxy
| Method | Path | Auth | Notes |
|---|---|---|---|
| POST | `/v1/messages` | Provider key (forwarded) | anthropic-messages, streaming supported. |
| POST | `/v1/chat/completions` | Provider key (forwarded) | openai-chat. Upstream must have `wire_format: openai-chat`; a mismatch with the endpoint returns 400. |
| POST | `/v1/responses` | Provider key (forwarded) | openai-responses (since M5.3). |
| POST | `/v1beta/models/{model}:generateContent`, `:streamGenerateContent` | Provider key in `x-goog-api-key` (forwarded; `?key=` is refused) | gemini (since M5.4). |

All proxy routes are also available under `/u/{upstream}/...` to select a named upstream from `PCG_UPSTREAMS`.

Request headers (optional):
- `x-pcg-upstream: <name>`: select a registered upstream (unknown names rejected; no URLs accepted).
- `x-pcg-session: <id>`: explicit lineage.
- `x-pcg-cache: bypass`: skip semantic cache lookup and write.
- `x-pcg-semantic: bypass|allow-high-temperature` (comma-separated): `bypass` is the same as `x-pcg-cache: bypass`; `allow-high-temperature` lets a request above `PCG_SEMANTIC_MAX_TEMPERATURE` use the semantic cache.
- `x-pcg-log: off|hash|full`: per-request log mode, never above `PCG_LOG_MODE` (a higher value is lowered to it). An unknown value means `off`. `off` also skips the semantic cache for that request; diff excerpts are kept only when the request's mode is `full`.
- `x-pcg-tags: a,b`: tags on any cache entry written. Each tag: 1 to 64 of `A-Z a-z 0-9 _ . : -`, starting with a letter or digit; at most 16. An invalid value skips the semantic cache for that request.

Response headers:
- `x-pcg-request-id`: the id of this request's record (`GET /pcg/requests/{id}`). Sent whenever the request is recorded (`PCG_TENANT_HASH_SALT` set and the body parsed), on every response after upstream selection, errors included.
- `x-pcg-semantic`: sent whenever the semantic cache is on. `hit` (served from the cache), `miss` (looked up, nothing close enough, or the lookup failed), `bypass` (the client opted out with `x-pcg-cache`/`x-pcg-semantic: bypass` or `x-pcg-log: off`), `ineligible` (policy: temperature, several choices, invalid tags, a final turn that is not plain text, an unparsed body).
- `x-pcg-semantic-score` (on hit, four decimals)

A semantic hit is a `200` with the stored provider body, byte for byte (same `id` and `usage` as the original call, which are not what this call cost), or, when the client asked to stream, a stream synthesized in that wire format (Anthropic events; OpenAI chunks, with a usage chunk only when `stream_options.include_usage` is set, then `[DONE]`).

### Admin (`PCG_ADMIN_TOKEN` bearer)
Send `Authorization: Bearer <PCG_ADMIN_TOKEN>`. The token must be at least 16 characters; without one the admin routes answer `503` rather than run unauthenticated. Provider keys are never admin tokens.

Errors from admin routes are JSON `{"error": ..., "details"?: [...]}`: `401` bad or missing token (with `www-authenticate: Bearer`), `503` no admin token configured, `409` the feature behind the route is off (request records, or the semantic cache), `404` unknown id, `422` invalid parameters or body. The token is checked before parameters are validated. Listings are newest first; pass `next_cursor` back as `cursor` for the next page.

<!-- BEGIN GENERATED: admin API (python -m pcg.apidoc) -->

#### `GET /pcg/busts`
Bust events with their diagnosis, newest first.

| Parameter | In | Type | Default | Description |
|---|---|---|---|---|
| `limit` | query | integer | `50` | Page size. (min 1, max 200) |
| `cursor` | query | string or null |  | `next_cursor` from the previous page. |
| `since` | query | string or null |  | `30m`, `1h`, `7d` or an ISO-8601 time (UTC if no offset). |
| `tenant` | query | string or null |  | Only this tenant hash. |
| `session` | query | string or null |  | Only this `x-pcg-session`. |
| `diagnosis` | query | string or null |  | e.g. `VOLATILE_VALUE`. |

Returns `BustPage`.

#### `POST /pcg/cache/invalidate`
Delete semantic cache entries matching every given selector.

Body: JSON object, see `InvalidateRequest`.

Returns `Deleted`.

#### `GET /pcg/health`
Liveness (no auth).

Returns `Health`.

#### `GET /pcg/metrics`
Hit ratios, savings and busts by diagnosis.

| Parameter | In | Type | Default | Description |
|---|---|---|---|---|
| `since` | query | string or null |  | `30m`, `1h`, `7d` or an ISO-8601 time (UTC if no offset). |
| `tenant` | query | string or null |  | Only this tenant hash. |
| `input_usd_per_mtok` | query | number or null |  | Uncached input price, USD per 1M tokens. |
| `cache_read_usd_per_mtok` | query | number or null |  | Cache read price, USD per 1M tokens. |
| `output_usd_per_mtok` | query | number or null |  | Output price, USD per 1M tokens. |

Returns `Metrics`.

#### `GET /pcg/requests`
Request records, newest first.

| Parameter | In | Type | Default | Description |
|---|---|---|---|---|
| `limit` | query | integer | `50` | Page size. (min 1, max 200) |
| `cursor` | query | string or null |  | `next_cursor` from the previous page. |
| `since` | query | string or null |  | `30m`, `1h`, `7d` or an ISO-8601 time (UTC if no offset). |
| `tenant` | query | string or null |  | Only this tenant hash. |
| `session` | query | string or null |  | Only this `x-pcg-session`. |
| `classification` | query | string or null |  | e.g. `BUST`. |
| `diagnosis` | query | string or null |  | e.g. `VOLATILE_VALUE`. |
| `semantic` | query | string or null |  | hit \| miss \| bypass \| ineligible. |

Returns `RequestPage`.

#### `GET /pcg/requests/{request_id}`
One request with its segment hashes and bust event.

| Parameter | In | Type | Default | Description |
|---|---|---|---|---|
| `request_id` | path | string |  |  |

Returns `RequestDetail`.

### Admin models

**`BustPage`**

| Field | Type | Description |
|---|---|---|
| `items` | list of `BustListItem` |  |
| `next_cursor` | string or null | Pass as `cursor` for the next (older) page. |

**`BustListItem`**

| Field | Type | Description |
|---|---|---|
| `id` | string |  |
| `request_id` | string |  |
| `created_at` | string |  |
| `segment_idx` | integer or null |  |
| `diagnosis` | string |  |
| `est_tokens_lost` | integer or null |  |
| `diff_excerpt` | string or null | Only stored in `full` log mode; null once expired (PCG_BODY_RETENTION_H). |
| `tenant_hash` | string |  |
| `session_id` | string or null |  |
| `model` | string |  |
| `upstream` | string |  |
| `log_mode` | string | The busted request's log mode. |

**`InvalidateRequest`**: Entries matching every given selector are deleted: the fingerprint, any of the tags, any of the ids.

| Field | Type | Description |
|---|---|---|
| `fingerprint` | string or null |  |
| `tags` | list of string |  |
| `ids` | list of string |  |

**`Deleted`**

| Field | Type | Description |
|---|---|---|
| `deleted` | integer | Semantic cache entries deleted. |

**`Health`**

| Field | Type | Description |
|---|---|---|
| `status` | string |  |

**`Metrics`**

| Field | Type | Description |
|---|---|---|
| `requests` | integer |  |
| `classes` | map of integer |  |
| `provider_cache` | `ProviderCacheMetrics` |  |
| `semantic_cache` | `SemanticCacheMetrics` |  |
| `busts` | `BustMetrics` |  |
| `savings` | `Savings` or null | Only when all three prices are given. |

**`ProviderCacheMetrics`**

| Field | Type | Description |
|---|---|---|
| `prompt_tokens` | integer | Uncached + cache write + cache read, known reads only. |
| `cache_read_tokens` | integer |  |
| `cache_write_tokens` | integer |  |
| `hit_ratio` | number or null | cache_read_tokens / prompt_tokens. |

**`SemanticCacheMetrics`**

| Field | Type | Description |
|---|---|---|
| `lookups` | integer |  |
| `hits` | integer |  |
| `misses` | integer |  |
| `bypassed` | integer |  |
| `ineligible` | integer |  |
| `upstream_failed` | integer | Misses whose provider call then failed (non-2xx or no answer), such as a 429 or 503 the client retried; not counted in lookups, misses or hit_ratio. |
| `hit_ratio` | number or null | hits / lookups. |
| `saved_input_tokens` | integer |  |
| `saved_output_tokens` | integer |  |

**`BustMetrics`**

| Field | Type | Description |
|---|---|---|
| `count` | integer |  |
| `est_tokens_lost` | integer |  |
| `by_diagnosis` | map of integer |  |

**`Savings`**

| Field | Type | Description |
|---|---|---|
| `provider_cache_usd` | number | cache reads x (input price - read price). |
| `semantic_cache_usd` | number | saved tokens at the input and output prices. |
| `total_usd` | number |  |

**`RequestPage`**

| Field | Type | Description |
|---|---|---|
| `items` | list of `RequestItem` |  |
| `next_cursor` | string or null | Pass as `cursor` for the next (older) page. |

**`RequestItem`**: One proxied request. Hashes, counts and labels only: never prompt or response text.

| Field | Type | Description |
|---|---|---|
| `id` | string | Also sent to the client as `x-pcg-request-id`. |
| `created_at` | string | ISO-8601 UTC, when the response completed. |
| `tenant_hash` | string | Salted hash of the client's provider key. |
| `session_id` | string or null |  |
| `upstream` | string |  |
| `wire_format` | string |  |
| `cache_mode` | string |  |
| `model` | string |  |
| `stream` | boolean |  |
| `upstream_status` | integer or null | Null for semantic hits and network errors. |
| `complete` | boolean or null |  |
| `truncated` | boolean |  |
| `input_tokens` | integer or null | Uncached prompt tokens. |
| `output_tokens` | integer or null |  |
| `cache_write_tokens` | integer or null |  |
| `cache_read_tokens` | integer or null |  |
| `latency_ms` | number |  |
| `log_mode` | string | This request's log mode (`x-pcg-log` applied). |
| `predecessor_id` | string or null |  |
| `lineage_source` | string or null |  |
| `divergence_index` | integer or null |  |
| `divergence_kind` | string or null |  |
| `classification` | string or null |  |
| `diagnosis` | string or null |  |
| `semantic` | string or null | hit \| miss \| bypass \| ineligible; null when the semantic cache is off. |
| `similarity` | number or null | Best score found in scope, hit or miss. |
| `fingerprint` | string or null | Semantic context fingerprint; usable with `POST /pcg/cache/invalidate`. |
| `semantic_entry_id` | string or null | The entry served, on hits only. |
| `saved_input_tokens` | integer or null | On hits: the original call's whole prompt, not spent again. |
| `saved_output_tokens` | integer or null | On hits: the original call's output. |

**`RequestDetail`**

| Field | Type | Description |
|---|---|---|
| `id` | string | Also sent to the client as `x-pcg-request-id`. |
| `created_at` | string | ISO-8601 UTC, when the response completed. |
| `tenant_hash` | string | Salted hash of the client's provider key. |
| `session_id` | string or null |  |
| `upstream` | string |  |
| `wire_format` | string |  |
| `cache_mode` | string |  |
| `model` | string |  |
| `stream` | boolean |  |
| `upstream_status` | integer or null | Null for semantic hits and network errors. |
| `complete` | boolean or null |  |
| `truncated` | boolean |  |
| `input_tokens` | integer or null | Uncached prompt tokens. |
| `output_tokens` | integer or null |  |
| `cache_write_tokens` | integer or null |  |
| `cache_read_tokens` | integer or null |  |
| `latency_ms` | number |  |
| `log_mode` | string | This request's log mode (`x-pcg-log` applied). |
| `predecessor_id` | string or null |  |
| `lineage_source` | string or null |  |
| `divergence_index` | integer or null |  |
| `divergence_kind` | string or null |  |
| `classification` | string or null |  |
| `diagnosis` | string or null |  |
| `semantic` | string or null | hit \| miss \| bypass \| ineligible; null when the semantic cache is off. |
| `similarity` | number or null | Best score found in scope, hit or miss. |
| `fingerprint` | string or null | Semantic context fingerprint; usable with `POST /pcg/cache/invalidate`. |
| `semantic_entry_id` | string or null | The entry served, on hits only. |
| `saved_input_tokens` | integer or null | On hits: the original call's whole prompt, not spent again. |
| `saved_output_tokens` | integer or null | On hits: the original call's output. |
| `segments` | list of `SegmentItem` |  |
| `busts` | list of `BustItem` |  |

**`SegmentItem`**

| Field | Type | Description |
|---|---|---|
| `idx` | integer |  |
| `kind` | string |  |
| `role` | string or null |  |
| `raw_hash` | string |  |
| `canon_hash` | string |  |
| `byte_len` | integer |  |
| `has_breakpoint` | boolean |  |

**`BustItem`**

| Field | Type | Description |
|---|---|---|
| `id` | string |  |
| `request_id` | string |  |
| `created_at` | string |  |
| `segment_idx` | integer or null |  |
| `diagnosis` | string |  |
| `est_tokens_lost` | integer or null |  |
| `diff_excerpt` | string or null | Only stored in `full` log mode; null once expired (PCG_BODY_RETENTION_H). |

<!-- END GENERATED: admin API -->

## External APIs

| API | Pinned version | What we use | Last verified |
|---|---|---|---|
| Anthropic Messages | `anthropic-version: 2023-06-01` | `/v1/messages`, `cache_control`, usage `cache_creation_input_tokens` / `cache_read_input_tokens`, SSE events | Verified 2026-10-03 against platform.claude.com prompt-caching docs: default TTL 5 min, optional 1h (`"ttl":"1h"`, 2x input price); TTL measured from request start. Minimum cacheable length is per model: 512 (Fable 5.x, Opus 5.x, Sonnet 5.5), 1024 (Opus 4/4.1, Sonnet 4/4.5/4.6, Opus 4.8, Sonnet 5), 2048 (Mythos Preview, Opus 4.7, Haiku 3.5), 4096 (Opus 4.5/4.6, Haiku 4.5); shorter prompts are processed uncached with no error. Max 4 `cache_control` breakpoints per request (exceeding returns 400). Usage fields: `cache_creation_input_tokens`, `cache_read_input_tokens`, `input_tokens` (uncached). Caching is opt-in: top-level automatic `cache_control` (the provider applies the breakpoint to the last cacheable block, verified 2026-11-03) or per-block explicit breakpoints. Re-verify before each change to the model table. |
| OpenAI Chat Completions | not version-pinned (unversioned REST) | `/v1/chat/completions`; SSE `data:` chunks ending `data: [DONE]`; usage `prompt_tokens`, `completion_tokens`, `prompt_tokens_details.cached_tokens` (cache reads only; no cache-write field); `prompt_tokens` includes cached tokens. | Verified 2026-11-03 against developers.openai.com prompt-caching guide and the Chat Completions streaming reference. Caching is automatic and prefix-exact for prompts of 1,024+ tokens, with hits in 128-token increments (the 1,024 minimum is stated for GPT-5.6 and later; earlier models vary). **Retention is not one number and depends on the model and the organization's data-retention policy:** GPT-5.6 and later keep entries for a minimum of 30 minutes by default (Responses API `prompt_cache_options.ttl`: `"30m"` or `"12h"`); earlier models use `prompt_cache_retention`: `in_memory` (typically 5 to 10 minutes of inactivity, up to 1 hour) or `24h` (typically ~30 minutes, up to 24 hours), defaulting to `24h` unless the org has Zero Data Retention. Stated lifetimes are minimums or "typical", not guarantees, and the maximum is 24 hours. **Streaming usage:** the final usage chunk (empty `choices`, populated `usage`) is sent only when the client sets `stream_options.include_usage: true`; otherwise every chunk has no usage, which the gateway records as null (it never injects the option, ADR-016). Cache-related request params (`prompt_cache_key`, `prompt_cache_retention`) are passed through unchanged and not interpreted. **Still unverified:** per-provider behavior of OpenAI-compatible APIs. See ADR-017 for how the classifier treats this. |
| OpenAI-compatible providers (Azure, Groq, Together, Mistral, DeepSeek, xAI, OpenRouter, vLLM, Ollama) | TBD | per-provider cache usage fields (may be absent, then NOT_REPORTED) | Not yet: verify per provider before relying on it. |
| OpenAI Responses | not version-pinned (unversioned REST) | `/v1/responses`; SSE frames `event: <type>` plus `data:` JSON with the same `type` and a `sequence_number` (`response.created`, `response.in_progress`, `response.output_item.added`, `response.content_part.added`, `response.output_text.delta`, `response.output_text.done`, `response.content_part.done`, `response.output_item.done`, then `response.completed`, `response.incomplete` or `response.failed`, each carrying the full `response`; a top-level `error` event otherwise); usage `input_tokens`, `input_tokens_details.cached_tokens`, `input_tokens_details.cache_write_tokens` (with `cache_write_tokens_details.ttl_30m_tokens` / `ttl_12h_tokens`), `output_tokens`, `output_tokens_details.reasoning_tokens`, `total_tokens`. | Verified 2026-12-04 against the developers.openai.com Responses create reference and prompt-caching guide, and the generated types of the `openai` Python SDK 3.63.0 (stream event and usage models). `input_tokens` includes both cached reads and cache writes (the guide's own example: ordinary input = `input_tokens - cached_tokens - cache_write_tokens`). Cache writes are reported only by models that support `prompt_cache_options` (GPT-5.6 and later: `ttl` `"30m"` default or `"12h"`, `mode` `implicit` or `explicit` with `prompt_cache_breakpoint` markers); earlier models report reads only (`prompt_cache_retention`, now deprecated). Minimum cacheable prefix 1,024 tokens on GPT-5.6+, varies earlier. Response `status`: `completed`, `incomplete`, `failed`, `in_progress`, `queued`, `cancelled`; `incomplete_details.reason` explains `incomplete`. `store` defaults to true. Usage appears only on the terminal event. **Not confirmed from the docs:** whether a raw stream ends with `data: [DONE]` (the SDK tolerates it; the parser ignores it). See ADR-026. |
| Google Gemini | `v1beta` | `POST /v1beta/models/{model}:generateContent` and `:streamGenerateContent` (`?alt=sse` for SSE; otherwise one streamed JSON array), key in `x-goog-api-key`. Body: `contents` (role `user` or `model`, `parts`), `systemInstruction`, `tools`, `toolConfig`, `safetySettings`, `generationConfig` (`temperature`, `candidateCount`, `thinkingConfig`, ...), `cachedContent`, `labels`, `serviceTier`. Usage `usageMetadata`: `promptTokenCount`, `cachedContentTokenCount`, `candidatesTokenCount`, `toolUsePromptTokenCount`, `thoughtsTokenCount`, `totalTokenCount`. | Verified 2026-12-04 against the ai.google.dev (now aistudio.google.com) generateContent and caching references and the `googleapis/python-genai` stream decoder. `promptTokenCount` is the whole prompt including cached content. Zero counts are omitted (protobuf JSON). Implicit caching is on by default for Gemini 2.5 and newer, with no storage or write charge; minimum 2,048 input tokens on 2.5 and 4,096 on Gemini 3 and 4; retention is best effort, "up to 24 hours", with no guaranteed window. Explicit caching (`cachedContents`, default TTL 1 hour) is beta and not on Gemini 4. `finishReason` `STOP` is a natural end; `promptFeedback.blockReason` means no candidates. Each SSE event is `data: ` plus a whole GenerateContentResponse; no `event:` lines and no `[DONE]`. **Confirmed live on 2026-12-04** (`gemini-3.5-flash-lite`, `tests/test_live_gemini.py`, ADR-028): every SSE chunk carries `usageMetadata` and only the last has `finishReason`; events are separated by CRLF CRLF; text parts carry a `thoughtSignature`; snake_case request keys are accepted; without `alt=sse` the stream is one gzip-compressed `application/json` array (errors too); `cachedContentTokenCount` is omitted on a miss and, on an implicit hit, is part of `promptTokenCount` (8,168 of 11,109). Older models such as `gemini-2.5-flash-lite` return 404 for new keys. See ADR-027 and ADR-028. |
| Qdrant | client version pinned in lockfile | collections, payload filters, local mode | Free-tier facts checked 2026-09-25 (1 GB free cluster). Connection to the new cluster tested 2026-12-04: `GET /collections` on port 6333 with the `api-key` header returns 200 (0 collections). |
| Pinecone (optional) | SDK pinned | serverless index, namespaces, metadata filter | Free-tier facts checked 2026-09-25 (Starter: 2 GB, 5 indexes, 100 namespaces/index, ~40 KB metadata). |
| Upstash Vector (optional) | SDK pinned | namespaces, metadata, data field | Free-tier facts checked 2026-09-25 (10K queries/day, 100 namespaces, 1536 max dims, 48 KB metadata). |

Rule: any code depending on an external fact above must reference this table; update the date when re-verified.
