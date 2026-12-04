---
doc: SECURITY
status: draft
last_verified_commit: a4a0cda
updated: 2026-11-03
---

# Security

Plain version: this gateway sees every prompt, every answer, and every API key that passes through it. The main jobs are: don't store keys, don't store more prompt content than asked, and never hand one person's cached answer to someone else.

## Threat model by component

| Component | Threat | Guardrail |
|---|---|---|
| Gateway ingress | Unauthenticated use of admin routes | `PCG_ADMIN_TOKEN` required on `/pcg/*`; constant-time compare. |
| Gateway ingress | Abuse as open proxy | Bind to localhost by default; upstream allowlist; optional client token. |
| Provider adapter | API key leakage | Keys forwarded in memory only; stored only as a keyed hash (`tenant_hash`, HMAC-SHA256); no code logs request headers, and tests grep the DB and log output for the key. A logging redaction filter is planned (Phase 6) as defense in depth; it does not exist yet. |
| Provider adapter | SSRF via configurable upstream | Upstream URLs come from env only (`PCG_UPSTREAMS`), so the operator is the allowlist; clients select by name only and unknown names are rejected. Startup checks that `base_url` is non-empty; scheme and host validation (https, no link-local or metadata addresses) is planned (Phase 6). |
| Provider adapter | Key leakage across auth styles | Only the adapter's own auth header names are forwarded (`x-api-key` for anthropic, `authorization`, `openai-organization`, `openai-project` for openai-chat); per-upstream key-leak grep tests cover both styles built so far. `x-goog-api-key` and `key=` query params arrive with the Gemini adapter (Phase 5). |
| Stream tee | Memory blowup on huge streams | Bounded internal buffer; drop analysis (not the client stream) if exceeded. |
| Store / bodies | Sensitive prompt data at rest | Log mode default `hash`; `full` is opt-in; retention job deletes bodies after `PCG_BODY_RETENTION_H`. |
| Diff engine | Leaks content via diff excerpts | Excerpts obey log mode; truncated length cap. |
| Semantic cache | Cross-tenant / cross-context answer leakage | Scope by tenant_hash + fingerprint (ADR-005); tests in G4. |
| Semantic cache | Cache poisoning (attacker seeds a bad answer that later matches others) | Tenant scoping; eligibility policy; high default threshold; invalidation API; optional "only cache from trusted sessions" flag. |
| Semantic cache | Stale or harmful answers served | Mandatory expiry; tag invalidation; hit logging with source_request_id for traceability. |
| Vector backend | Credential leak | Keys from env; never logged; least-privilege API key if backend supports it. |
| Dashboard | XSS via rendered prompt content | Render as text, never HTML (React escaping, no `dangerouslySetInnerHTML`; tested with hostile excerpts); excerpts shown only for `full`-mode requests; CSP, `X-Frame-Options: DENY`, `nosniff`. The CSP allows inline scripts, which Next's hydration needs; a nonce-based CSP is a hardening follow-up. |
| Dashboard | Admin token theft or session misuse | The token goes only to the dashboard server and the gateway: kept in an httpOnly, SameSite=strict, secure (production) cookie for 8 hours, never sent to page scripts. Sign-in is checked by the gateway. Server actions reject cross-origin posts (Next's Origin check). |
| Dependencies | Supply-chain | Lockfile, `pip-audit`, pinned embedding model revision, Dependabot. |
| CI/CD | Secret exfiltration via workflows or fork PRs | Secrets only in GitHub Actions secrets; `ci.yml` needs none; integration workflow is manual and never runs on fork PRs; workflow permissions default read-only; third-party actions pinned by SHA. |
| Repo | Unreviewed or unscanned changes reach `main` | Branch protection: PR + required checks (ci incl. gitleaks) + Claude audit review; no force push. |

## Guardrails (always on)
- G-1 Fail open for traffic, fail closed for admin access.
- G-2 No plaintext provider keys anywhere on disk.
- G-3 No semantic hit without matching tenant + fingerprint.
- G-4 No cached response containing tool_use.
- G-5 Every cache entry and stored body has an expiry.

## Per-gate checklist
This is the template. Each gate's ticked copy, with evidence, is in `reviews/phase-N-gate.md`.

- [ ] Secret scan clean (gitleaks) on the phase diff (enforced in CI on every PR).
- [ ] Workflow changes: read-only default permissions, actions pinned, no new secrets exposed to PR builds.
- [ ] Grep test: no provider key substrings in DB, logs, or fixtures (for every registered upstream and auth style).
- [ ] Semantic hits never cross wire formats or upstreams.
- [ ] New endpoints listed in API.md with auth requirement.
- [ ] Log mode respected by any new code that touches prompt/response content.
- [ ] New stored fields have retention/expiry defined.
- [ ] `pip-audit` clean (or exceptions recorded in DECISIONS.md).
