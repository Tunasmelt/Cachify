---
doc: phase-4-gate
status: pass
commit: 02d9574
date: 2026-12-04
---

# Gate G4: Semantic cache

Result: **pass.** All six milestones are built:
- M4.1 (#35), M4.2 (#36), M4.3 (#37) and M4.4 (#38) are merged.
- M4.5 is #39 and M4.6 is #41; each is stacked on the one before, and this review sits on M4.6.

The gate commands pass, and every G4 test and both security checks have a passing test. REQ-SC-01 to 08, REQ-GW-05 and REQ-SEC-04 are met.

The first version of this review was conditional, because REQ-GW-05's body-logging opt-out (`x-pcg-log`) was not built. M4.6 (#41, ADR-023) added it, and the commands below were re-run on that branch.

## Commands
Run on `02d9574`, the head of the M4.6 branch (#41), which contains M4.5.

| Command | Result |
|---|---|
| `ruff check .` | pass |
| `ruff format --check .` | pass (87 files) |
| `mypy src/` | pass (31 source files) |
| `pytest -q` | pass: 439 passed, 7 skipped. The skipped tests are the live Anthropic, Qdrant Cloud and real-model tests, gated by `--anthropic-live`, `--qdrant-live` and `--embed-live`. |
| `pytest -m semantic` | pass: 132 passed, 3 skipped (the live tests) |
| `pip-audit` | no known vulnerabilities |

- **Live checks:** the Qdrant Cloud round trip (`--qdrant-live`) passed against the project cluster on 2026-12-04, and the cluster was empty afterwards.
- **CI:** the `ci`, `gitleaks` and `pip-audit` checks were green on #35 to #39. #41 is stacked, so its CI runs once it targets `main`.

## Tests
| G4 test | Evidence |
|---|---|
| Same question, different system prompt → miss | `tests/test_semantic_gateway.py::test_same_question_with_another_system_prompt_misses`; unit level in `tests/test_fingerprint.py::test_different_system_prompt_changes_the_scope` and `::test_answer_shaping_inputs_change_the_fingerprint` |
| Paraphrase above threshold → hit | `test_paraphrase_above_threshold_hits`, `test_per_route_threshold_override`. Real model: `tests/test_fingerprint.py::test_default_threshold_separates_paraphrases_from_near_misses` and `tests/test_embedding.py::test_real_model_ranks_a_paraphrase_above_an_unrelated_text` (`--embed-live`). |
| Tool calls never cached (`tool_use` / `tool_calls`) | `test_tool_use_responses_are_never_cached`, `test_openai_tool_calls_are_never_cached`; per wire format in `tests/test_fingerprint.py::test_anthropic_response_eligibility` and `::test_openai_response_eligibility` |
| Expired entry never served | `test_expired_entry_is_never_served`, `test_cache_unit_expiry_and_write_order`, `tests/test_vectorstore.py::test_expired_entries_are_never_returned`, `tests/test_semantic_admin.py::test_purge_expired_removes_bodies_vectors_and_tags` |
| Same question via another wire format or upstream → miss | `test_same_question_through_another_upstream_misses` (gateway); `tests/test_fingerprint.py::test_wire_format_and_upstream_separate_scopes` (wire format and upstream both change the scope) |
| Replayed SSE parses in the official SDKs | `test_anthropic_sdk_parses_the_replayed_stream`, `test_openai_sdk_parses_the_replayed_stream` (the `anthropic` and `openai` packages read the stream), plus `test_stream_hit_is_marked_and_shaped_as_sse` and `test_openai_replay_without_usage_ends_with_done` |

### Requirements
| Requirement | Evidence |
|---|---|
| REQ-SC-01 fingerprint | `pcg/fingerprint.py`; `tests/test_fingerprint.py` (same request gives the same key; answer-shaping inputs change it; neutral inputs keep it) |
| REQ-SC-02 embed final turn, scoped query | ADR-019; `test_final_turn_is_the_query_not_the_scope`, `test_history_is_part_of_the_scope`, `test_another_conversation_history_misses`, `tests/test_vectorstore.py::test_queries_never_cross_scopes` |
| REQ-SC-03 threshold, per-route override | ADR-020 (default 0.93); `test_thresholds_per_route`, `test_threshold_settings_are_validated`, `test_per_route_threshold_override` |
| REQ-SC-04 eligibility | `test_upstream_errors_are_never_cached`, `test_high_temperature_skips_unless_opted_in`, `test_image_turns_get_no_lookup`, `test_request_eligibility`, the response-eligibility tests above |
| REQ-SC-05 expiry and cleanup job | `tests/test_semantic_admin.py`: `test_purge_expired_removes_bodies_vectors_and_tags`, `test_cleanup_loop_purges_and_survives_failures`, `test_cleanup_runs_on_startup` |
| REQ-SC-06 tag and fingerprint invalidation | `test_invalidate_by_fingerprint`, `test_invalidate_by_tag_leaves_other_tags`, `test_invalidate_by_id_and_selectors_combine_with_and`, `test_tags_are_stored_with_the_entry`, `test_invalid_tags_skip_the_semantic_cache`, `test_invalidation_failure_is_reported` |
| REQ-SC-07 provider-shaped hit, SSE replay, hit header | `test_second_identical_request_is_served_from_the_cache`, `test_stream_hit_is_marked_and_shaped_as_sse`, the SDK tests above |
| REQ-SC-08 VectorStore interface | `pcg/vectorstore.py`; `tests/test_vectorstore.py` runs one conformance suite against the in-memory and Qdrant backends, including `test_backends_satisfy_the_interface` |
| REQ-GW-05 per-request opt-outs | Semantic bypass: `test_bypass_header_skips_lookup_and_write` (`x-pcg-semantic: bypass` and `x-pcg-cache: bypass`) and `test_client_flags`. Body-logging opt-out, `x-pcg-log` (M4.6, ADR-023): `tests/test_log_header.py` covers the cap at the server mode, unknown values meaning `off`, no excerpt text below `full`, the mode recorded per request, and `off` skipping the semantic cache. |
| REQ-SEC-04 tenant scoping | `test_tenant_a_never_hits_tenant_b_entry`, `tests/test_fingerprint.py::test_tenants_never_share_a_scope`; the body read also checks `tenant_hash` and scope (`SemanticCache.lookup`) |

### Fail-open and robustness
These are not G4 tests, but the semantic path must never break the proxy:
- `test_embedder_failure_fails_open`
- `test_slow_lookup_times_out_and_goes_upstream` (`PCG_SEMANTIC_TIMEOUT_S`)
- `test_failed_vector_write_removes_the_body`
- `test_dimension_mismatch_is_refused`
- `test_hits_stay_out_of_lineage`: a hit never becomes a bust predecessor.

## Security
- [x] **Cross-tenant lookup.**
  - Tenant B never hits tenant A's entry (`test_tenant_a_never_hits_tenant_b_entry`).
  - The scope hashes the tenant, and the body read requires both the matching `tenant_hash` and the matching scope.
- [x] **The invalidation endpoint requires the admin token.**
  - These requests get 401 with `www-authenticate: Bearer`: a missing token, a wrong token, and a token without the `Bearer` scheme.
  - A provider key in `x-api-key` is not accepted.
  - An unset token, or one under 16 characters, disables the admin routes with 503, so the `.env.example` placeholder never unlocks them.
  - The comparison is constant time (`hmac.compare_digest`).
  - Tests: `test_invalidation_requires_the_admin_token`, `test_provider_keys_are_not_admin_tokens`, `test_admin_api_is_disabled_without_a_strong_token`.
- [x] **Log mode is respected by new code that touches content.**
  - The semantic cache stores response bodies. So, per ADR-021, it is opt-in (`PCG_SEMANTIC_CACHE`), needs request records, and is refused in `PCG_LOG_MODE=off` (`test_semantic_cache_is_off_without_opt_in_records_or_in_log_mode_off`).
  - Prompt text is never stored: the database is grepped for a prompt marker after a cached exchange (`test_no_prompt_text_is_stored`).
  - A client can lower the log mode for one request but never raise it, and `off` also skips the semantic cache (`tests/test_log_header.py`).
  - Vector metadata is the fingerprint and policy version only.
  - The vectors themselves are embeddings of the final user turn. Embeddings can leak some of the text they encode, so the vector store sits behind the same trust boundary as the database.
- [x] **New stored data has expiry.**
  - `semantic_responses` rows and vectors carry `expires_at` (`PCG_CACHE_TTL_S`), and the cleanup task purges them.
  - `semantic_tags` rows are deleted with their entry.
  - `requests.semantic` and `requests.similarity` share the still-undefined retention of `requests` (Phase 6).
- [x] **Admin input is validated.**
  - Unknown fields are refused.
  - The fingerprint must be 64 hex characters, ids must be UUIDs, and tags must match a fixed pattern.
  - List sizes are capped, and deletes are batched.
- [x] **Secret scan clean** (gitleaks in CI on every PR).
  - The Qdrant URL and key live only in the git-ignored `.env`.
  - Every staged diff in this phase was grepped for the cluster ID and key, with 0 hits.
- [x] **New dependencies:** `fastembed` and `qdrant-client` (runtime), `anthropic` and `openai` (dev only). `pip-audit` is clean. The embedding model is pinned to a commit (ADR-008).
- [ ] **Qdrant key rotation.** The current key was pasted into chat on 2026-12-04. Rotate it and update `.env`. This is not a code issue.

## Covers
**Complete:**
- REQ-SC-01 to 08
- REQ-GW-05
- REQ-SEC-04

## Known limitations (not blocking)
None of these is required by a G4 test or by REQ-SC-01 to 08. Each is assigned to a phase.
- **Streamed responses are not written to the semantic cache.** A streaming client hits only entries that a non-streaming call wrote. Writing them needs stream reassembly, which is Phase 6 hardening. REQ-SC-07 (replay on a hit) is met.
- **Response header values `x-pcg-semantic: miss|bypass|ineligible`** are planned in API.md but not sent; only `hit` is. They arrive with the Phase 5 admin and observability work (M5.1).
- **Fingerprints are not exposed by any API.** Invalidating by fingerprint needs a fingerprint read from `semantic_responses` today. The M5.1 request and metrics routes will expose them.
- **Threshold margin.** ADR-020 set 0.93 after a translation pair scored 0.915, so the margin is thin. Re-measure on the Phase 6 corpus.
- **Cleanup on multiple replicas.** Each gateway replica runs its own cleanup task. The deletes are idempotent, so the only cost is duplicate work (ADR-022).

## Open items
- **G1 live check:** still pending. It needs the `PCG_ANTHROPIC_API_KEY` repo secret and a run of `integration.yml`.
- **`PCG_LOG_MODE=off`:** still stores hashes and lineage, and so does a per-request `x-pcg-log: off`. Confirm this is the intent (carried from G2).
- **Retention:** the retention job for `requests`, `segments` and `bust_events` is Phase 6.
- **Postgres read-only CLI access:** untested (Phase 6).
- **Tooling:** the local Codex config names a model the account cannot use, so Phase 4 was implemented directly by Claude.
