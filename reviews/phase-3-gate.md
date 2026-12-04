---
doc: phase-3-gate
status: pass
commit: fce72ce
date: 2026-12-04
---

# Gate G3: Classification + CLI

Result: **pass.** All three milestones are merged: M3.1 (#29, plus audit fixes in #30), M3.2 (#32) and M3.3 (#33). The gate commands pass, and the fixture corpus covers every class, every diagnosis and all three cache modes. The corpus's UNEXPLAINED rate is 0. The CLI cannot write to the database.

One reading of the gate needs stating. G3 asks for a fixture for every class, UNEXPLAINED included, and also for an UNEXPLAINED rate of 0 on the corpus. Both hold because the UNEXPLAINED case lives in its own file (`tests/traces/unexplained.jsonl`) and the corpus (`tests/traces/basic.jsonl`) has none. PHASES.md records this.

## Commands
Run on `90185da`, the head of the M3.3 branch. Its tree is identical to `fce72ce` on `main` (`git diff 90185da fce72ce` is empty).

| Command | Result |
|---|---|
| `ruff check .` | pass |
| `ruff format --check .` | pass (72 files) |
| `mypy src/` | pass (24 source files) |
| `pytest -q` | pass (295 passed, 4 skipped: the live Anthropic tests, which need `--anthropic-live`) |
| `pytest -m classify` | pass (103 passed) |
| `pcg report --fixture tests/traces/basic.jsonl` | exit 0. 21 of 21 expectations match. Classes: BELOW_MIN_LENGTH 1, BUST 8, COLD_START 4, HEALTHY 3, NOT_REPORTED 3, TTL_EXPIRED 2. UNEXPLAINED 0 of 21. |
| `pip-audit` | no known vulnerabilities |

CI (`ci`, `gitleaks`, `pip-audit`) was green on #32 and #33.

## Tests
| Requirement | Evidence |
|---|---|
| Each class has a fixture trace | `tests/traces/basic.jsonl` (6 classes), `tests/traces/unexplained.jsonl` (UNEXPLAINED); asserted by `tests/test_cli.py::test_basic_corpus_covers_every_class_diagnosis_and_cache_mode` and `::test_unexplained_has_its_own_fixture` |
| Each diagnosis has a fixture trace | `basic.jsonl` session `agent-a` covers all seven diagnoses, and `agent-c` adds a second VOLATILE_VALUE (same test as above) |
| EXPLICIT_BREAKPOINT, AUTO_PREFIX and NONE cache modes | `agent-a` and `agent-b` (Anthropic), `agent-c` and the session-less pair (OpenAI chat), `agent-d` (`cache_mode: none`); same test |
| UNEXPLAINED rate on the corpus is 0 | `test_basic_corpus_matches_every_expectation_with_no_unexplained`, plus the gate command above |
| Classifier rules per cache mode (REQ-BD-06) | `tests/test_classify.py` (31 tests: every class in both modes, TTL by request start, the AUTO_PREFIX upper bound, cut-off streams, NOT_REPORTED versus null, fail-open), `tests/test_diagnose.py` (model change) |
| Diagnosis rule set (REQ-BD-07) | `tests/test_diagnose.py`: each rule, precedence, regex positives and negatives, end-to-end for both wire formats, fail-open |
| CLI report: per-session hit rate, busts with diffs, tokens and cost lost (REQ-BD-08) | `tests/test_cli.py`: report and busts against a recorded database, session filter, `--usd-per-mtok`, `--since`, `--json`, excerpts shown |
| Diff excerpts (the REQ-BD-04 remainder from G2) | `tests/test_diagnose.py`: full mode stores an expiring excerpt, an evicted predecessor gives none, and `hash` and `off` modes store none |

## Security
- [x] **CLI reads the DB read-only.** SQLite is opened with `mode=ro`, Postgres with read-only transactions. `test_read_only_engine_refuses_writes` shows a write fails. `test_report_reads_the_database_without_changing_it` shows the file stays byte-identical. A missing database is reported and never created, and the CLI never runs migrations.
- [x] **Log mode respected by new code that touches prompt content.**
  - Segment text is held in memory only in `full` mode (`app.state.segment_texts` is None otherwise).
  - The timestamp/UUID scan keeps only segment indexes.
  - Tests grep the database file in `hash` and `off` modes for a prompt marker and find nothing.
- [x] **New stored fields have retention/expiry defined.**
  - `bust_events.diff_excerpt` carries `expires_at` (`PCG_BODY_RETENTION_H`), and the CLI hides expired excerpts.
  - The job that deletes expired rows is Phase 6 (ADR-018).
  - `requests.diagnosis` and the other `bust_events` columns (labels, indexes, counts) share the still-undefined retention of `requests`. This was already an open item.
- [x] **Terminal output is neutralized.** Stored excerpts are client-controlled text, so control and format characters (escape sequences, bidi overrides) are escaped before printing (`test_safe_text_neutralizes_terminal_control_sequences`). JSON output escapes them through `json.dumps`.
- [x] **`pcg serve` binds to 127.0.0.1 by default** (`test_serve_binds_localhost_by_default`), per the "abuse as open proxy" guardrail.
- [x] Secret scan clean (gitleaks in CI on every PR). No workflow changes. No new dependencies. `pip-audit` clean.
- [x] No provider keys in fixtures. The traces carry no auth headers, and existing key-grep tests are unchanged and passing.

## Covers
**Complete:**
- REQ-BD-04 (the excerpt half deferred from G2)
- REQ-BD-06
- REQ-BD-07
- REQ-BD-08

**Partial:** REQ-OBS-02. The provider hit ratio and bust count by diagnosis are built. The semantic hit ratio and estimated savings come in Phases 4 and 5.

## Known approximations
These are not gate failures; they are documented in ARCHITECTURE.md section 7.
- **HEALTHY:** "cache read roughly equals the prefix" is approximated as "read > 0 and not below the predecessor's cached total", because there are no per-segment token counts.
- **AUTO_PREFIX:** the prefix before a divergence is estimated from bytes (bytes / 4 tokens).
- **`truncated` divergence** is treated as an intact prefix.
- **VOLATILE_VALUE** looks at the whole changed segment, not the changed characters. A segment that changed for another reason but contains a fixed date is labelled VOLATILE_VALUE.

## Open items
- **G1 live check** still pending. It needs the `PCG_ANTHROPIC_API_KEY` repo secret and a run of `integration.yml`.
- **`PCG_LOG_MODE=off`** still stores hashes, lineage, classification and diagnosis labels (no text). Confirm this is the intent (carried from G2).
- **Retention** for `requests`, `segments` and `bust_events` rows, and the expired-excerpt cleanup job: Phase 6.
- **Postgres read-only CLI access** is implemented but untested: no driver is installed yet (Phase 6).
- **Before Phase 4:** decide the embedding model (ADR-008 / OQ-2), test the Qdrant Cloud connection, and decide OQ-4 (whether the semantic cache considers more than the last user turn).
- **Tooling:** the local Codex config names a model the account cannot use, so M3.2 and M3.3 were implemented directly by Claude.
