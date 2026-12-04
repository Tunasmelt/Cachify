---
doc: HANDOFF
status: overwritten each session
last_verified_commit: 3696c0f
updated: 2026-12-04
---

# Handoff

**Current phase:** Phase 4 (semantic cache). M4.1 (embedder), M4.2 (vector store), M4.3 (keys, eligibility, threshold) and M4.4 (response replay and gateway wiring) done; M4.5 (expiry cleanup, invalidation admin API) next, then gate G4. Gate reviews G0 to G3 are in `reviews/` (G1 conditional, live check pending).

**Orchestration workflow:** Codex CLI (`codex exec`, medium reasoning) implements one milestone at a time on its own branch, with an explicit "implementation only" instruction — it does not run `git add`/`commit`/`push`, does not open the PR, and does not self-audit or declare a milestone done. Claude reads Codex's full transcript (not just its summary, which has previously claimed success on a no-op run), independently re-runs the gate commands, reviews the diff line by line, stages, commits, pushes, opens the PR, watches CI, and posts the audit as a PR comment. The user merges (or Claude merges once told to). Dependabot PRs get the same treatment (audited, CI checked, merged) rather than auto-merge.

**Branch protection on `main`:** PR required (0 approvals needed — solo repo, GitHub won't self-approve), status checks `ci`/`gitleaks`/`pip-audit` required and must be up to date with base, `enforce_admins` on, no force-push, no deletion.

**Next action:** M4.5: a cleanup job that purges expired `semantic_responses` rows and vectors (`VectorStore.purge_expired`), and admin endpoints (`PCG_ADMIN_TOKEN`) to invalidate by fingerprint (the `fingerprint` metadata key is already indexed) and by tag (`x-pcg-tags` is not implemented yet). Then the G4 review: `pytest -m semantic` covers the gate's test list except invalidation. Known gaps for G4: streamed responses are not written to the semantic cache (needs stream reassembly), and `x-pcg-semantic: miss|bypass|ineligible` response values are not sent. The ADR-020 threshold margin is thin; re-measure on the Phase 6 corpus. The local Codex config names a model (`gpt-6.2-sol`) the account cannot use; fix it before the next Codex run. To close G1: set the `PCG_ANTHROPIC_API_KEY` repo secret and run `integration.yml`.

**Blockers / pending decisions:**
- Repo secrets for `integration.yml` (`PCG_ANTHROPIC_API_KEY`, `PCG_VECTOR_URL`, `PCG_VECTOR_API_KEY`) not yet set in GitHub; that workflow will fail if manually triggered until they are.
- Re-verify provider caching facts in API.md before each provider's phase (Anthropic before Phase 1, OpenAI-chat before Phase 2, others before Phase 5).
- `dependabot.yml` uses `package-ecosystem: "pip"`; GitHub's `"uv"` ecosystem may be more precise, unverified — low priority.
- OQ-5: project name (see PRODUCT.md for the current naming).
- `PCG_LOG_MODE=off` still stores hashes and lineage; confirm that is the intent (G2 open item).
- `bust_events` has `expires_at` on excerpts but no retention job yet (Phase 6, ADR-018).
- Qdrant Cloud: new cluster (the old one was deleted for inactivity); URL and key are only in the local gitignored `.env`, connection tested 2026-12-04. Its API key was pasted into chat; rotate it and update `.env`.
