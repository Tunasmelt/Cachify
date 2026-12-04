---
doc: HANDOFF
status: overwritten each session
last_verified_commit: 3696c0f
updated: 2026-12-04
---

# Handoff

**Current phase:** Phase 3 (classification + CLI). All three milestones built (M3.1 classifier, M3.2 diagnosis + excerpts, M3.3 CLI); gate G3 review not yet written. Gates G0 (backfilled) and G1 (conditional, live check pending) are in `reviews/`.

**Orchestration workflow:** Codex CLI (`codex exec`, medium reasoning) implements one milestone at a time on its own branch, with an explicit "implementation only" instruction — it does not run `git add`/`commit`/`push`, does not open the PR, and does not self-audit or declare a milestone done. Claude reads Codex's full transcript (not just its summary, which has previously claimed success on a no-op run), independently re-runs the gate commands, reviews the diff line by line, stages, commits, pushes, opens the PR, watches CI, and posts the audit as a PR comment. The user merges (or Claude merges once told to). Dependabot PRs get the same treatment (audited, CI checked, merged) rather than auto-merge.

**Branch protection on `main`:** PR required (0 approvals needed — solo repo, GitHub won't self-approve), status checks `ci`/`gitleaks`/`pip-audit` required and must be up to date with base, `enforce_admins` on, no force-push, no deletion.

**Next action:** Gate G3 review (`reviews/phase-3-gate.md`): run the standard gates, `pytest -m classify` and `pcg report --fixture tests/traces/basic.jsonl`, and tick the SECURITY checklist (CLI reads the DB read-only: `tests/test_cli.py`). Then Phase 4 (semantic cache), which first needs the ADR-008 embedding-model decision and a Qdrant Cloud connection test. The local Codex config names a model (`gpt-6.2-sol`) the account cannot use; fix it before the next Codex run. To close G1: set the `PCG_ANTHROPIC_API_KEY` repo secret and run `integration.yml`.

**Blockers / pending decisions:**
- Repo secrets for `integration.yml` (`PCG_ANTHROPIC_API_KEY`, `PCG_VECTOR_URL`, `PCG_VECTOR_API_KEY`) not yet set in GitHub; that workflow will fail if manually triggered until they are.
- ADR-008 embedding model: confirm local model (default proposal: fastembed bge-small, 384 dims); the Qdrant collection vector size depends on it. Matters from Phase 4.
- Qdrant Cloud: cluster URL and API key are in the local gitignored `.env`; connection not yet tested. The key that was pasted into chat has been rotated (2026-11-03); put the new one only in the local `.env`.
- Re-verify provider caching facts in API.md before each provider's phase (Anthropic before Phase 1, OpenAI-chat before Phase 2, others before Phase 5).
- `dependabot.yml` uses `package-ecosystem: "pip"`; GitHub's `"uv"` ecosystem may be more precise, unverified — low priority.
- OQ-5: project name (see PRODUCT.md for the current naming).
- `PCG_LOG_MODE=off` still stores hashes and lineage; confirm that is the intent (G2 open item).
- `bust_events` has `expires_at` on excerpts but no retention job yet (Phase 6, ADR-018).
