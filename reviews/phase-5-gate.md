---
doc: phase-5-gate
status: pass
commit: 4a25bfb
date: 2026-12-04
---

# Gate G5: Observability + OpenAI

Result: **pass.** All four milestones are merged:
- M5.1 admin API (#42, ADR-024)
- M5.2 dashboard (#43, ADR-025; Dependabot TypeScript rule #44)
- M5.3 openai-responses adapter (#45, ADR-026)
- M5.4 gemini adapter (#46, ADR-027)

The gate commands pass, and each covered requirement has passing tests. REQ-OBS-01 to 03, REQ-SEC-01 and REQ-GW-01 (all four wire formats) are met. The security checks pass, with one gap noted below: no automated test covers the dashboard's sign-in redirect.

## Commands
Run on `4a25bfb` (`main` after #46).

| Command | Result |
|---|---|
| `ruff check .` | pass |
| `ruff format --check .` | pass (99 files) |
| `mypy src/` | pass (35 source files) |
| `pytest -q` | pass: 627 passed, 7 skipped. The skipped tests are the live Anthropic (4), Qdrant Cloud (1) and real-model (2) tests, gated by `--anthropic-live`, `--qdrant-live` and `--embed-live`. |
| `pytest -m admin` | pass: 30 passed |
| `pytest -m proxy` | pass: 287 passed (all four wire formats) |
| `python -m pcg.apidoc --check` | pass: API.md's admin section matches the OpenAPI schema |
| `pip-audit` | no known vulnerabilities |
| `pnpm -C dashboard install --frozen-lockfile` | pass (pnpm 10.29.1) |
| `pnpm -C dashboard typecheck` | pass |
| `pnpm -C dashboard test` | pass: 16 tests in 3 files |
| `pnpm -C dashboard build` | pass. `/`, `/busts`, `/requests`, `/requests/[id]`, `/login` and `/logout` are server-rendered on demand. |
| `pnpm -C dashboard audit --prod` | no known vulnerabilities |

**CI:** `ci`, `gitleaks` and `pip-audit` were green on #42 to #46 and on `main` after each merge. The `Dashboard` workflow was green on #43 and on `main`.

## Requirements
| Requirement | Evidence |
|---|---|
| REQ-OBS-01: per-request records (timing, usage, classification, semantic hit/miss, similarity) | Timing and normalized usage per wire format: `tests/test_gateway_records.py::test_non_stream_usage_is_recorded_and_key_is_absent`, `::test_stream_record_has_usage_and_completion`, `tests/test_gateway_openai_responses.py::test_record_has_normalized_usage_and_bearer_tenant`, `tests/test_gateway_gemini.py::test_record_has_the_route_model_normalized_usage_and_key_tenant`. Classification: `tests/test_gateway_openai_chat.py::test_requests_are_classified_end_to_end`. Semantic outcome, similarity, fingerprint and saved tokens (migration 0009): `tests/test_admin_api.py::test_semantic_header_values_and_request_ids`, `::test_hit_detail_shows_what_was_saved_and_the_fingerprint`. Read over HTTP: `::test_requests_are_paged_newest_first_without_gaps`, `::test_request_filters`, `::test_detail_has_segment_hashes_and_never_text`. |
| REQ-OBS-02: metrics (provider and semantic hit ratios, estimated savings, busts by diagnosis) | `GET /pcg/metrics`: `tests/test_admin_api.py::test_metrics`, `::test_metrics_need_all_three_prices`, `::test_metrics_scope_by_time_and_tenant_and_busts`. USD savings come only from prices the caller supplies (ADR-024). |
| REQ-OBS-03: dashboard (the above plus a bust timeline with diffs) | `dashboard/`: overview (hit ratios, tokens saved, busts by diagnosis, classes, savings from entered prices), `/busts` timeline grouped by day with diff excerpts, `/requests` list, and `/requests/[id]` detail. Tests: `dashboard/test/render.test.tsx` (BustTimeline groups by day and links to the request; excerpts render as text), `dashboard/test/format.test.ts`, `dashboard/test/api.test.ts`. The build passes. A browser check during M5.2 covered sign-in, the overview, the timeline, the detail page and sign-out. |
| REQ-SEC-01: admin and dashboard need a gateway token separate from provider keys | Gateway: `tests/test_admin_api.py::test_read_routes_need_the_admin_token`, `::test_read_routes_are_disabled_without_a_token`, `::test_the_token_is_checked_before_parameters`. From G4: `tests/test_semantic_admin.py::test_provider_keys_are_not_admin_tokens`. Dashboard: every `(dash)` page and the layout call `requireToken()`, which redirects to `/login` without a session and signs out on 401/503 from the gateway. The token is checked by the gateway (`dashboard/test/api.test.ts` "checks a token by asking the gateway"). |
| REQ-GW-01: provider-native endpoints for all four wire formats | One conformance suite (`tests/adapters/conformance.py`) per adapter: `test_anthropic_adapter_conforms`, `test_openai_chat_adapter_conforms`, `test_openai_responses_adapter_conforms`, `test_gemini_adapter_conforms`. Byte-identical passthrough, streamed and not: `tests/test_gateway_passthrough.py`, `tests/test_gateway_openai_chat.py`, `tests/test_gateway_openai_responses.py`, `tests/test_gateway_gemini.py`. Routes: `/v1/messages`, `/v1/chat/completions`, `/v1/responses`, `/v1beta/models/{model}:generateContent` and `:streamGenerateContent`, each also under `/u/{upstream}/`. A wire format that does not match the upstream is refused with 400 in every gateway suite. |

### New adapters: semantic cache
Not G5 criteria, but REQ-SC-04 and REQ-SEC-04 now extend to the new wire formats:
- **Tool calls, refusals, incomplete and blocked answers are never cached:**
  - `tests/test_gateway_openai_responses.py::test_non_text_answers_are_never_cached`
  - `tests/test_gateway_gemini.py::test_non_text_answers_are_never_cached`
  - The eligibility tables in `tests/test_openai_responses_adapter.py` and `tests/test_gemini_adapter.py`
- **Hidden context is ineligible.** This covers `previous_response_id`, `conversation`, `prompt`, `background`, Gemini `cachedContent`, and Gemini non-SSE streams.
  - `test_provider_held_history_is_ineligible`
  - `test_explicit_cache_and_json_array_streams_are_ineligible`
- **Tenant and model scoping:** `test_second_identical_request_is_a_hit_byte_for_byte` in both suites. Another key misses, and so does another Gemini model.
- **Replay:**
  - The Responses replay is parsed by the `openai` SDK (`test_openai_sdk_parses_the_replayed_responses_stream`).
  - The Gemini replay is one SSE event holding the stored body (`test_stream_hit_is_one_sse_event_with_the_stored_body`). No test runs it through Google's SDK; see the limitations below.
- **Mutation checks:** all 21 mutations of the M5.3 logic and all 30 of the M5.4 logic are killed.

## Security
- [x] **The dashboard is behind the admin token.**
  - Every dashboard page is server-rendered after `requireToken()`.
  - The token lives in an httpOnly, SameSite=strict cookie that is secure in production and lasts 8 hours (`dashboard/test/render.test.tsx` "session cookie").
  - The gateway decides whether the token is valid.
  - The admin API returns 401 for a missing or wrong token and 503 when no strong token is configured, and the token is checked before parameters are validated.
  - **Gap:** the redirect in `requireToken()` has no automated test. It was checked in the browser during M5.2 (a signed-out visit to `/` lands on `/login`, and a wrong token is rejected). Follow-up below.
- [x] **No bodies are rendered in `hash` or `off` log mode.**
  - Excerpts render only when the request's `log_mode` is `full`: `dashboard/test/render.test.tsx` "renders no excerpt for a request logged in hash/off mode" and "hides excerpts of busts from hash-mode requests".
  - The API itself withholds hash-mode excerpts and expired ones (`tests/test_admin_api.py::test_expired_and_hash_mode_excerpts_are_not_returned`).
  - Request detail returns segment hashes, never text (`::test_detail_has_segment_hashes_and_never_text`).
  - Excerpts render as text, never as HTML ("renders prompt text as text, never as HTML").
- [x] **Provider keys stay out of URLs, logs and records.**
  - Gemini refuses `?key=` with 400 before any upstream call, and only `alt` is forwarded (`tests/test_gateway_gemini.py::test_refused_routes_never_reach_the_provider`, `::test_stream_is_byte_identical_and_only_alt_is_forwarded`).
  - Gemini model ids are validated, so they cannot change the upstream path.
  - Only each format's own auth header is forwarded.
  - Tenants are HMAC hashes of the key (ADR-015).
- [x] **Log mode is respected by new code that touches content.**
  - The new adapters produce segments and excerpts through the same records path, which `x-pcg-log` and `PCG_LOG_MODE` already govern (ADR-023).
  - The admin API and the dashboard both filter excerpts by `log_mode`.
- [x] **Response headers carry no secrets.** `x-pcg-request-id` is a random UUID, sent only when the request is recorded (`::test_no_request_id_without_records`).
- [x] **Dashboard hardening:**
  - Response headers: CSP, `frame-ancestors 'none'`, `X-Frame-Options`, `nosniff`, `Referrer-Policy`.
  - Next 16 server actions carry a built-in Origin check.
  - No client-side calls to the admin API.
  - GitHub Actions are pinned by SHA.
- [x] **Secret scan clean.**
  - gitleaks runs in CI on every PR.
  - Every staged diff in this phase was grepped for the Qdrant cluster ID and key, with 0 hits.
  - The demo admin token was never committed.
- [x] **New dependencies:**
  - Dashboard (npm): Next 16.5.0, React 19.3.1, TypeScript 6.0.3 (pinned per ADR-025), Vitest 5.1.2. The lockfile is committed and `pnpm audit --prod` is clean.
  - No new Python runtime dependencies.
- [ ] **Qdrant key rotation.** The key was pasted into chat on 2026-12-04. Rotate it and update `.env`. This is not a code issue.

## Covers
**Complete:**
- REQ-OBS-01, REQ-OBS-02, REQ-OBS-03
- REQ-SEC-01
- REQ-GW-01: anthropic-messages, openai-chat, openai-responses, gemini

## Known limitations (not blocking)
- **No test for the dashboard sign-in redirect.** `requireToken()`'s redirect and its sign-out on 401/503 were checked in the browser only. Add a Vitest test that mocks `next/navigation`.
- **Gemini replay is not run through Google's SDK.** Adding `google-genai` as a dev dependency was not allowed in the M5.4 session. The replay matches the SDK's published decoder (each `data: ` event is one GenerateContentResponse). Add the SDK test once the dependency is approved (ADR-027).
- **Gemini clients that put the key in `?key=`** must move it to `x-goog-api-key`, so for them a base-URL change alone is not enough. The official SDKs already send the header.
- **Unconfirmed provider details** (marked in API.md). The parsers cope either way:
  - Whether a raw Responses stream ends with `data: [DONE]`.
  - Which Gemini stream chunks carry `usageMetadata`.
  - Whether Gemini accepts snake_case keys.
- **`dashboard` is not yet a required status check.** It has run green on `main`; add it in the repo's branch protection.
- **CSP allows inline scripts** for hydration. A nonce-based CSP is hardening (ADR-025).
- **Carried from G4:** streamed responses are not written to the semantic cache, and the ADR-020 threshold margin needs re-measuring. Both are Phase 6.

## Open items
- **G1 live check:** still pending. It needs the `PCG_ANTHROPIC_API_KEY` repo secret and a run of `integration.yml`.
- **`PCG_LOG_MODE=off`** still stores hashes and lineage. Confirm this is the intent (carried from G2).
- **Retention:** the retention job for `requests`, `segments` and `bust_events` is Phase 6.
- **Dependabot PR #31** (setup-uv 10.4.0) is open and not yet audited.
