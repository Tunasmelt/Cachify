---
doc: HANDOFF
status: overwritten each session
last_verified_commit: 36374c9
updated: 2026-12-05
---

# Handoff

**Current phase:** Phase 6 complete: G6 **pass** (`reviews/phase-6-gate.md`, on `bd725fc`). Phase 6 shipped M6.1 (bust-trace corpus, ADR-029), M6.2 (latency benchmark, ADR-030), M6.3 (Docker image, compose with Postgres, `release.yml` to GHCR, ADR-031), M6.4 (savings write-up, `docs/SAVINGS.md`, ADR-032), M6.5 (AUTO_PREFIX bust tokens lost from the prefix lining up with the predecessor, ADR-034), M6.6 (Gemini tool segments: one segment per function declaration, so reshuffled declarations are `TOOL_REORDER`, ADR-035) M6.7 (retention job, upstream URL validation, log redaction, ADR-033) M6.11 (semantic lookups exclude calls the provider rejected, ADR-037) M6.12 (request records kept 30 days, ADR-038) and M6.16 (Postgres 19 in compose and CI, ADR-039). Gate reviews G0 to G6 are in `reviews/` (G1 conditional, live check pending).

**Orchestration workflow:** Codex CLI (`codex exec`, medium reasoning) implements one milestone at a time on its own branch, with an explicit "implementation only" instruction — it does not run `git add`/`commit`/`push`, does not open the PR, and does not self-audit or declare a milestone done. Claude reads Codex's full transcript (not just its summary, which has previously claimed success on a no-op run), independently re-runs the gate commands, reviews the diff line by line, stages, commits, pushes, opens the PR, watches CI, and posts the audit as a PR comment. The user merges (or Claude merges once told to). Dependabot PRs get the same treatment (audited, CI checked, merged) rather than auto-merge.

**Branch protection on `main`:** PR required (0 approvals needed — solo repo, GitHub won't self-approve), status checks `ci`/`gitleaks`/`pip-audit` required and must be up to date with base, `enforce_admins` on, no force-push, no deletion.

**Next action:** M6.22 makes the `dashboard` and `site` workflows report on every PR (a `changes` job skips the build when their folder is untouched); after it merges, add `dashboard` and `site` to main's required checks. 0.1.3 is released (`ghcr.io/tunasmelt/cachify:0.1.3`, also `0.1` and `latest`, from `36374c9`; `release.yml` passed its scan, the Postgres 19 migration check and the health check). It carries Postgres 19 in compose (M6.16, ADR-039; existing compose deployments must follow `docs/UPGRADING.md` first, as the CHANGELOG release entry says), the access log fix (M6.18, ADR-040) and `filelock` 4.3.3. Since 0.1.2 the project also has `docs/LIVE-RUN.md` (M6.17: Gemini CLI tested live through the gateway, Claude Code and Codex CLI protocol-tested; Gemini's OpenAI-compatible endpoint cannot be fronted) and a site in `site/` (M6.19), which deploys once the repo is imported in Vercel with Root Directory `site`. All planned phases are done; earlier releases: 0.1.2 from `cdf9f8b`, 0.1.1 from `bec5d96`, and `v0.1.0` published nothing (ADR-036). Carried: import the site in Vercel; make the GHCR package public if it is still private; set `PCG_ANTHROPIC_API_KEY` to close G1's live check (and to run Claude Code live as LIVE-RUN.md suggests); a Vitest test for `requireToken()`; a Gemini SDK replay test once `google-genai` is approved; nonce-based CSP. Rotate the Qdrant and Gemini keys (both were pasted into chat). Savings rerun: `python -m bench.agents --repeat 2` with `PCG_GEMINI_API_KEY`.

**Blockers / pending decisions:**
- Repo secrets for `integration.yml` (`PCG_ANTHROPIC_API_KEY`, `PCG_VECTOR_URL`, `PCG_VECTOR_API_KEY`) not yet set in GitHub; that workflow will fail if manually triggered until they are.
- Re-verify provider caching facts in API.md before each provider's phase (Anthropic before Phase 1, OpenAI-chat before Phase 2, others before Phase 5).
- `dependabot.yml` uses `package-ecosystem: "pip"`; GitHub's `"uv"` ecosystem may be more precise, unverified — low priority.
- OQ-5: project name (see PRODUCT.md for the current naming).
- `PCG_LOG_MODE=off` still stores hashes and lineage; confirm that is the intent (G2 open item).
- Qdrant Cloud: new cluster (the old one was deleted for inactivity); URL and key are only in the local gitignored `.env`, connection tested 2026-12-04. Its API key was pasted into chat; rotate it and update `.env`.
