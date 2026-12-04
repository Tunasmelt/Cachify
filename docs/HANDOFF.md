---
doc: HANDOFF
status: overwritten each session
last_verified_commit: 1379b4e
updated: 2026-12-04
---

# Handoff

**Current phase:** Phase 6 in progress. M6.1 (bust-trace corpus, ADR-029), M6.2 (latency benchmark, worst p95 11 to 12 ms, ADR-030) M6.3 (Docker image, compose with Postgres, `release.yml` to GHCR, ADR-031) M6.4 (savings write-up, `docs/SAVINGS.md`, ADR-032) and M6.5 (AUTO_PREFIX bust tokens lost from the prefix lining up with the predecessor, ADR-034) are done. Phase 5 closed with G5 **pass** (`reviews/phase-5-gate.md`); gate reviews G0 to G5 are in `reviews/` (G1 conditional, live check pending).

**Orchestration workflow:** Codex CLI (`codex exec`, medium reasoning) implements one milestone at a time on its own branch, with an explicit "implementation only" instruction — it does not run `git add`/`commit`/`push`, does not open the PR, and does not self-audit or declare a milestone done. Claude reads Codex's full transcript (not just its summary, which has previously claimed success on a no-op run), independently re-runs the gate commands, reviews the diff line by line, stages, commits, pushes, opens the PR, watches CI, and posts the audit as a PR comment. The user merges (or Claude merges once told to). Dependabot PRs get the same treatment (audited, CI checked, merged) rather than auto-merge.

**Branch protection on `main`:** PR required (0 approvals needed — solo repo, GitHub won't self-approve), status checks `ci`/`gitleaks`/`pip-audit` required and must be up to date with base, `enforce_admins` on, no force-push, no deletion.

**Next action:** Gate G6 review (`reviews/phase-6-gate.md`): standard gates, `pytest -m corpus`, `python bench/latency.py --assert-p95-ms 15`, the SECURITY.md checklist, the retention job (ADR-018, not yet built) and `pip-audit`. Open from M6.4 (`docs/SAVINGS.md`; tokens lost on a cold cache fixed in M6.5): Gemini tool reorders are diagnosed `PREFIX_EDIT`/`VOLATILE_PREFIX`, not `TOOL_REORDER`, because the adapter makes one segment per `tools` entry; failed calls count as semantic lookups. Savings rerun: `python -m bench.agents --repeat 2` with `PCG_GEMINI_API_KEY` (about $0.20). Postgres tests: `pytest -m postgres --postgres` with `PCG_TEST_POSTGRES_URL` pointing at a throwaway database (every test drops its `public` schema). A release is a `v*` tag; the first push creates the GHCR package private, so set its visibility to public in the package settings once. Latency: `python bench/latency.py --assert-p95-ms 15` (CI); live with `--gemini-live` and `PCG_GEMINI_API_KEY`. To add a corpus scenario, edit `tests/corpus/build.py` and run `python -m tests.corpus.build`. Phase 6 also owns streamed-response writes to the semantic cache, re-measuring the ADR-020 threshold, and the retention job. Non-blocking G5 follow-ups: a Vitest test for the dashboard's `requireToken()` redirect; a Gemini SDK replay test once `google-genai` is approved as a dev dependency (ADR-027); add `dashboard` to the required status checks; nonce-based CSP. M5.5 confirmed the open Gemini facts live (ADR-028); still unconfirmed: whether a raw Responses stream ends with `data: [DONE]`. Live Gemini checks: `pytest -m gemini_live --gemini-live` with `PCG_GEMINI_API_KEY` (local `.env`; add it as a repo secret for `integration.yml`). The Gemini key was pasted into chat on 2026-12-04: rotate it after use. To close G1: set the `PCG_ANTHROPIC_API_KEY` repo secret and run `integration.yml`. Dependabot #31 (setup-uv) is open and unaudited.

**Blockers / pending decisions:**
- Repo secrets for `integration.yml` (`PCG_ANTHROPIC_API_KEY`, `PCG_VECTOR_URL`, `PCG_VECTOR_API_KEY`) not yet set in GitHub; that workflow will fail if manually triggered until they are.
- Re-verify provider caching facts in API.md before each provider's phase (Anthropic before Phase 1, OpenAI-chat before Phase 2, others before Phase 5).
- `dependabot.yml` uses `package-ecosystem: "pip"`; GitHub's `"uv"` ecosystem may be more precise, unverified — low priority.
- OQ-5: project name (see PRODUCT.md for the current naming).
- `PCG_LOG_MODE=off` still stores hashes and lineage; confirm that is the intent (G2 open item).
- `bust_events` has `expires_at` on excerpts but no retention job yet (Phase 6, ADR-018).
- Qdrant Cloud: new cluster (the old one was deleted for inactivity); URL and key are only in the local gitignored `.env`, connection tested 2026-12-04. Its API key was pasted into chat; rotate it and update `.env`.
