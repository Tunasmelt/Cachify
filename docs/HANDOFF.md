---
doc: HANDOFF
status: overwritten each session
last_verified_commit: 3696c0f
updated: 2026-12-04
---

# Handoff

**Current phase:** Phase 4 (semantic cache). M4.1 to M4.5 done. Gate G4 reviewed: **conditional** (`reviews/phase-4-gate.md`), because REQ-GW-05's `x-pcg-log` opt-out is not built. Gate reviews G0 to G4 are in `reviews/` (G1 conditional, live check pending; G4 conditional on `x-pcg-log`).

**Orchestration workflow:** Codex CLI (`codex exec`, medium reasoning) implements one milestone at a time on its own branch, with an explicit "implementation only" instruction — it does not run `git add`/`commit`/`push`, does not open the PR, and does not self-audit or declare a milestone done. Claude reads Codex's full transcript (not just its summary, which has previously claimed success on a no-op run), independently re-runs the gate commands, reviews the diff line by line, stages, commits, pushes, opens the PR, watches CI, and posts the audit as a PR comment. The user merges (or Claude merges once told to). Dependabot PRs get the same treatment (audited, CI checked, merged) rather than auto-merge.

**Branch protection on `main`:** PR required (0 approvals needed — solo repo, GitHub won't self-approve), status checks `ci`/`gitleaks`/`pip-audit` required and must be up to date with base, `enforce_admins` on, no force-push, no deletion.

**Next action:** Close G4: build `x-pcg-log: off|hash|full` (per-request log mode, never above `PCG_LOG_MODE`; `off` also skips the semantic cache; excerpt texts only when the effective mode is `full`), or move that half of REQ-GW-05 to a later phase; then mark G4 pass. After that, Phase 5 (M5.1 admin API for requests, busts, metrics), which also owns the `x-pcg-semantic: miss|bypass|ineligible` values and exposing fingerprints. Phase 6 owns streamed-response writes to the semantic cache and re-measuring the ADR-020 threshold. The local Codex config names a model (`gpt-6.2-sol`) the account cannot use; fix it before the next Codex run. To close G1: set the `PCG_ANTHROPIC_API_KEY` repo secret and run `integration.yml`.

**Blockers / pending decisions:**
- Repo secrets for `integration.yml` (`PCG_ANTHROPIC_API_KEY`, `PCG_VECTOR_URL`, `PCG_VECTOR_API_KEY`) not yet set in GitHub; that workflow will fail if manually triggered until they are.
- Re-verify provider caching facts in API.md before each provider's phase (Anthropic before Phase 1, OpenAI-chat before Phase 2, others before Phase 5).
- `dependabot.yml` uses `package-ecosystem: "pip"`; GitHub's `"uv"` ecosystem may be more precise, unverified — low priority.
- OQ-5: project name (see PRODUCT.md for the current naming).
- `PCG_LOG_MODE=off` still stores hashes and lineage; confirm that is the intent (G2 open item).
- `bust_events` has `expires_at` on excerpts but no retention job yet (Phase 6, ADR-018).
- Qdrant Cloud: new cluster (the old one was deleted for inactivity); URL and key are only in the local gitignored `.env`, connection tested 2026-12-04. Its API key was pasted into chat; rotate it and update `.env`.
