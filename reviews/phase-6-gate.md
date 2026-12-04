---
doc: phase-6-gate
status: pass
commit: bd725fc
date: 2026-12-05
---

# Gate G6: Bust trace corpus, hardening, deploy

Result: **pass.** Merged milestones:
- M5.5 live Gemini checks (#48, ADR-028; after G5)
- M6.1 bust-trace corpus (#49, ADR-029)
- M6.2 latency benchmark (#50, ADR-030)
- M6.3 Docker image, compose with Postgres, release to GHCR (#51, ADR-031)
- M6.4 savings write-up (#55, ADR-032)
- M6.7 retention job, upstream URL validation, log redaction (#58, ADR-033)

The gate commands pass. REQ-GW-04, REQ-SEC-02 and REQ-SEC-03 are met. The SECURITY.md checklist is fully ticked. This review added the one missing piece of checklist evidence: key grep tests for the `x-goog-api-key` and Responses bearer styles. The retention job is verified, and `pip-audit` is clean.

Two follow-ups from M6.4 are open as PRs and are not part of this gate: #56 (M6.5, bust tokens lost, ADR-034) and #59 (M6.6, Gemini per-declaration segments, ADR-035). Non-blocking gaps are listed at the end.

## Commands
Run on `bd725fc` (`main` after #58).

| Command | Result |
|---|---|
| `ruff check .` | pass |
| `ruff format --check .` | pass (113 files) |
| `mypy src/` | pass (36 source files) |
| `pytest -q` | pass: 707 passed, 34 skipped. The skips are the opt-in suites: `--anthropic-live`, `--gemini-live`, `--qdrant-live`, `--embed-live` and `--postgres`. With this review's two new tests, 709 pass on this branch. |
| `pytest -m corpus` | pass: 19 passed (16 scenarios, file drift, coverage of all 7 diagnoses and 4 wire formats, naming) |
| `python bench/latency.py --assert-p95-ms 15` | pass: worst p95 9.99 ms (`anthropic-messages-semantic`); every other scenario at 5.7 to 7.1 ms. Windows, 300 requests per scenario. |
| `pip-audit` | no known vulnerabilities (`pcg` itself is not on PyPI, so it is skipped) |
| `pytest -m postgres --postgres` | pass: 21 passed against `postgres:17` (locally during M6.7, and in CI's `postgres` job on `main`) |

**CI:** `ci` (with the latency benchmark from #50), `gitleaks` and `pip-audit` were green on every merged PR from #49 to #58, and so were `postgres` and `docker` from #51 on. All were green on `main` after each merge. #57 failed `gitleaks` on a fake key in a test commit and was replaced by #58 without it.

## Requirements
| Requirement | Evidence |
|---|---|
| REQ-GW-04: at most 15 ms p95 overhead on the cache-miss path, excluding embedding | `bench/latency.py` times every upstream call from send to last byte. Overhead = client time (from a separate process) minus upstream time, minus embedding time in the semantic scenario. Results: worst p95 9.99 ms here; 11.3 ms (Windows), 12.1 ms (Linux) and 4.6 ms (CI) at M6.2; 5.5 ms against live Gemini (ADR-030). CI asserts `--assert-p95-ms 15` on every PR. Tests: `tests/test_bench.py::test_benchmark_measures_every_scenario`, `::test_assert_fails_when_the_budget_is_exceeded`, `::test_the_response_never_waits_for_the_record_write`. |
| REQ-SEC-02: body logging configurable (off / hashes-only / full) with a retention limit | Modes: `PCG_LOG_MODE` plus the per-request `x-pcg-log`, which can only lower it (`tests/test_log_header.py::test_request_log_mode`, `::test_records_carry_the_request_log_mode`, `::test_log_off_skips_the_semantic_cache`). Text is held and stored only in `full` mode (`tests/test_diagnose.py::test_gateway_without_full_mode_holds_and_stores_no_text`, `::test_gateway_full_mode_stores_the_excerpt`). Retention: excerpts expire after `PCG_BODY_RETENTION_H`, are hidden once expired (`tests/test_admin_api.py::test_expired_and_hash_mode_excerpts_are_not_returned`), and are now deleted by the retention job (`tests/test_hardening.py::test_expired_excerpts_are_cleared_and_bust_events_kept`, `::test_retention_job_runs_at_startup`, `tests/test_postgres.py::test_retention_job_clears_expired_excerpts_on_postgres`). Semantic bodies expire (REQ-SC-05, G4) and are deleted even when the cache is switched off (`::test_retention_deletes_expired_bodies_only_when_the_semantic_cache_is_off`). |
| REQ-SEC-03: upstream host allowlist; no user-controlled upstream URLs | Upstreams come only from `PCG_UPSTREAMS`. Clients pick a configured name, and unknown names get a 400 (`tests/test_gateway_passthrough.py::test_unknown_upstream_is_rejected`, `tests/test_gateway_openai_chat.py::test_unknown_upstream_is_rejected`). Gemini model ids are validated, so they cannot change the upstream path, and `?key=` is refused (G5). Each `base_url` is validated at startup (ADR-033): http or https only, no credentials, query or fragment; link-local, unspecified, multicast and cloud-metadata hosts are always refused; plain http goes only to local or private hosts unless `allow_http` is set (`tests/test_hardening.py::test_accepted_upstream_urls` [13 cases], `::test_refused_upstream_urls` [20 cases], `::test_allow_http_opts_in_for_a_public_host_but_never_for_metadata`, `::test_settings_refuse_a_bad_upstream_at_startup`). |

### Phase 6 work beyond the gate criteria
- **Corpus (M6.1):** 16 generated agent sessions, 10 anti-patterns and 6 healthy controls, across all four wire formats. A mutation check killed 17 of 18 rule mutations; a unit test covers the survivor.
- **Deploy (M6.3):** the image runs as a non-root user (uid 10001), embeds offline on a read-only filesystem, and the compose stack was smoke-tested end to end on Postgres (a semantic `miss` then `hit`). `release.yml` has not run yet; it runs on the first `v*` tag.
- **Savings (M6.4):** on live Gemini, the fixed agent read 60.5% of its prompt from the provider's cache and cost 52% less per call than the naive one, whose 27 busts were all flagged. A docs assistant saved 43% through the semantic cache (`docs/SAVINGS.md`).
- **Fixes found by Phase 6 tooling:**
  - A stream's record write delayed its last byte (M6.2).
  - Overlapping SQLite record writes failed (M6.2).
  - Lineage lookups starved the event loop (M6.2).
  - A retry after a 503 or 429 was labelled `UNEXPLAINED` (M6.4).
  - The container's model files were unreadable by the non-root user (M6.3).

## Security
- [x] **Secret scan clean (gitleaks) on the phase diff.** Green on every merged PR and on `main`. The one finding, a fake test key in #57's first commit, never reached `main`. Local secret values (Qdrant URL and key, Gemini key, cluster id, test database password) were also grepped against each staged diff: 0 hits.
- [x] **Workflow changes: read-only default permissions, actions pinned, no new secrets exposed to PR builds.** Every workflow sets `permissions: contents: read`. Only `release.yml`'s job adds `packages: write`, and it runs on tags, never on PRs. Every `uses:` is pinned to a 40-character SHA. The new CI jobs (`postgres`, `docker`) use no secrets. `release.yml` publishes with `GITHUB_TOKEN`; no registry secret is stored.
- [x] **Grep test: no provider key substrings in DB, logs or fixtures, for every registered upstream and auth style.**
  - `x-api-key` (anthropic): `tests/test_gateway_records.py::test_non_stream_usage_is_recorded_and_key_is_absent`, `tests/test_gateway_streaming.py::test_streaming_api_key_is_absent_from_logs`, `tests/test_gateway_passthrough.py::test_key_is_absent_from_logs_response_and_settings_repr`.
  - Bearer (openai-chat): `tests/test_gateway_openai_chat.py::test_record_uses_normalized_usage_and_bearer_token_tenant` (key bytes absent from the database).
  - **Added by this review:** bearer on `/v1/responses` and `x-goog-api-key` (gemini): `tests/test_gateway_openai_responses.py::test_key_is_absent_from_db_logs_and_fixtures` and `tests/test_gateway_gemini.py::test_key_is_absent_from_db_logs_and_fixtures`. Each sends plain, repeated and streamed requests with `full` log mode and the semantic cache on, then checks the database file, DEBUG logs and fixtures.
  - New in M6.7, as defense in depth: a log redaction filter scrubs configured secrets and provider key shapes (`tests/test_hardening.py::test_gateway_scrubs_its_secrets_from_logs`).
- [x] **Semantic hits never cross wire formats or upstreams.** `tests/test_fingerprint.py::test_wire_format_and_upstream_separate_scopes`, `::test_tenants_never_share_a_scope`, `tests/test_semantic_gateway.py::test_same_question_through_another_upstream_misses`, `::test_tenant_a_never_hits_tenant_b_entry`. Phase 6 did not change scoping.
- [x] **New endpoints listed in API.md with their auth requirement.** Phase 6 added no routes (`git diff 0c36209..bd725fc -- src/pcg` adds no route decorators). `python -m pcg.apidoc --check` is covered by the test suite.
- [x] **Log mode respected by any new code that touches prompt or response content.** The retention job only deletes content. The redaction filter only rewrites log text. `bench/agents.py` prints and saves counts only (its results file holds no prompt or response text), and its tools read only git-tracked public files (`tests/test_bench_agents.py::test_tools_read_only_tracked_public_files`). The corpus is synthetic.
- [x] **New stored fields have retention or expiry defined.** Phase 6 added no migrations and no stored fields. The fields that hold text, `bust_events.diff_excerpt` and `semantic_responses.body`, now have both an expiry and a job that deletes them.
- [x] **`pip-audit` clean.** No known vulnerabilities.

Guardrail G-5 ("every cache entry and stored body has an expiry") now holds in storage as well as in reads.

## Limitations and follow-ups (non-blocking)
- **Request metadata has no retention window.** G4 deferred retention of `requests`, `segments` and `bust_events` to Phase 6. M6.7 deletes the text these tables can hold (excerpts), but the rows themselves (hashes, counts, labels) are kept indefinitely and grow without bound. No content is at risk; it is a disk-growth and data-minimization question. Decide a records retention window (for example `PCG_RECORD_RETENTION_D`) and extend the retention job.
- **Live checks.** G1's live Anthropic check is still pending until the `PCG_ANTHROPIC_API_KEY` secret is set. The live Gemini checks pass (M5.5, M6.4). `release.yml` has not run.
- **Dependabot:**
  - #54 (Python 3.15 base image) fails the docker build because the lock targets 3.12. Close it, and ignore Python major and minor bumps of the base image.
  - #52 (Postgres 17 to 19) passes CI, but CI's Postgres job still tests 17. A major bump needs a dump and restore of an existing compose volume, so hold it until there is an upgrade note.
  - #31 (setup-uv) and #53 (uv 0.13) pass CI and are unaudited.
- **Open from M6.4:** calls the provider rejected still count as semantic lookups in `/pcg/metrics`. Tokens lost and the Gemini `TOOL_REORDER` diagnosis are in #56 and #59.
- **Carried from earlier gates:** a Vitest test for the dashboard's `requireToken()` redirect; a Gemini SDK replay test once `google-genai` is approved as a dev dependency; make `dashboard` a required check; a nonce-based CSP.
- **One intermittent test failure.** In four full runs of `pytest -q` on this branch, one run had a single failure whose name was not captured; the other three were fully green (709 passed), and the timing-sensitive files passed four times in a row. The likely candidate is `tests/test_semantic_admin.py::test_cleanup_runs_on_startup`, which waits at most 2 s for the startup cleanup and failed once before under load (M6.3). Unconfirmed; lengthen its wait or wait on an event if it recurs.
- **Upstream validation does not resolve names,** so a public name pointing at a private or metadata address is not caught (ADR-033).
