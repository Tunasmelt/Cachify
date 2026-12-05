---
doc: SAVINGS
status: results of 2026-12-04; rerun with bench/agents.py
---

# What Cachify saved on real agent runs

On 2026-12-04, three agents ran through the gateway against live Gemini (`gemini-3.5-flash-lite`):
a code-reading agent with two common prompt mistakes, the same agent with them fixed, and a
documentation assistant answering repeated questions. Each workload ran twice. All numbers come
from the gateway's own records (`/pcg/metrics`, `/pcg/busts`, `pcg report`). For every run, the
recorded prompt and cache-read tokens equal the `usageMetadata` Gemini returned to the agent.

| | Coding agent, naive | Coding agent, fixed | Docs assistant |
|---|---|---|---|
| Provider calls (2 runs) | 36 | 31 | 18 (of 30 questions) |
| Prompt tokens | 382,219 | 322,936 | 138,924 |
| Read from Gemini's cache | 10,183 (2.7%) | 195,320 (60.5%) | 8,152 (5.9%) |
| Busts detected | 27 | 0 | 0 |
| Semantic cache hits | 0 | 0 | 12 of 30 questions |
| Cost paid | $0.1156 | $0.0480 | $0.0417 |
| Cost without any caching | $0.1183 | $0.1007 | $0.0732 |
| Saved | 2% | 52% | 43% |

Prices: $0.30 per 1M input tokens, $0.03 per 1M cache reads, $2.50 per 1M output tokens (paid
tier, Standard, aistudio.google.com/docs/pricing, read 2026-12-04). Gemini's implicit cache has no
write or storage charge. Raw numbers, call by call: `bench/results/agents-2026-12-04.json`.

## The coding agent: two mistakes cost half the bill

The agent answers four questions about this repository. It can list, search and read the
repository's tracked files, and every prompt carries the architecture document (about 7,900
tokens before any tool output), well above Gemini's 4,096-token caching minimum. The naive version
makes two mistakes that the corpus (ADR-029) collects from real agents:

1. The system instruction starts with `Current time: <now>`.
2. The tool declarations are re-emitted in a different order on every call.

Both put a changing value at the very front of the prompt, so nothing after it can be served from
the cache. The naive agent read 2.7% of its prompt tokens from the cache, all of it in a single call of its
second run. The fixed agent read 60.5%: 66% in its first
run and 52% in its second. The first call of every task is a cold start, and Gemini's implicit
cache is best effort (an earlier run that day, before the harness kept per-call records, read
only 32%).

Per call, both versions sent about the same prompt (10,600 and 10,400 tokens). The naive agent
paid $0.0032 per call and the fixed agent $0.0015, **52% less**. Per task the gap is larger
($0.0144 against $0.0060) because the naive runs took a few more steps, which is model variance,
not caching.

**What Cachify reported.** Of the 28 naive calls after each task's first, 27 were classified
`BUST`, diagnosed `PREFIX_EDIT` on each task's second call and `VOLATILE_PREFIX` after that, since
the same leading segment kept changing. The fixed agent had no busts: every call after a cold
start was `HEALTHY`. So `pcg busts` points at the right requests and the right segment (the first
one, the tool declarations), and the fix is what the diagnosis suggests: keep the front of the
prompt stable.

## The docs assistant: exact repeats always hit, paraphrases rarely

Five questions about the architecture document, each asked once, repeated word for word in a new
session, then paraphrased. Each prompt is about 7,700 tokens.

- **All 10 verbatim repeats** were semantic cache hits (similarity 1.0), answered without
  calling Gemini.
- **2 of 10 paraphrases** hit, the same question in both runs ("Is the semantic cache's
  embedding model local or remote?" at 0.969). The other paraphrases scored below the 0.93
  threshold (ADR-020) and went to the provider.
- Saved: 92,612 input and 613 output tokens, **$0.0293**, 43% of what the workload would have
  cost. The gateway's `semantic_cache_usd` reports the same figure.

The threshold is doing its job: a wrong cached answer costs more than a provider call. Workloads
with many exact repeats (retries, a dashboard's fixed prompts, popular questions) gain the most.

## What this run found in Cachify

1. **Fixed: a failed call became the next call's predecessor.** When Gemini answered 503 and the
   agent retried, the retry was compared with the failed request, which had no usage, and was
   classified `UNEXPLAINED` instead of `COLD_START`. All 3 `UNEXPLAINED` labels in these runs
   were this case. Lineage now only uses requests that reached
   the provider and succeeded (ADR-032).
2. **Fixed: tokens lost was 0 when the cache never warmed.** For providers that cache
   automatically, a bust's lost tokens were the predecessor's cache read minus this request's. The
   naive agent's predecessors never had a read, so its 27 busts reported 0 tokens lost, even
   though about 60% of each prompt could have been cached (as the fixed run shows). The prefix
   before the divergence would not do either: the reordered tools are the first segment. A bust
   now counts the part of the request that lines up with its predecessor, edited segments
   included, prorated from bytes to tokens, minus this read, and keeps the old figure where larger
   (ADR-034). Applied to the recorded per-call counts (not a rerun), that is roughly 275,000
   tokens across the naive runs, a best case since Gemini's implicit cache is best effort.
3. **Fixed: Gemini tool reorders were not diagnosed as `TOOL_REORDER`.** The Gemini adapter made
   one segment per `tools` entry, and most clients send one entry holding every declaration, so a
   reorder looked like any other edit to that segment. Each function declaration is now its own
   segment, so the reorder is diagnosed `TOOL_REORDER` (ADR-035; corpus scenario
   `declaration_shuffle`). The figures above are from the run before this fix.
4. **Fixed: retries counted as semantic lookups.** A call the provider rejected (429, 503) is
   recorded with its semantic outcome, so `/pcg/metrics` showed 32 lookups for 30 questions.
   A miss now counts as a lookup only when the provider answered 2xx; the rejected calls are
   reported as `upstream_failed` (ADR-037).

## Reproduce

```sh
PCG_GEMINI_API_KEY=... uv run python -m bench.agents --repeat 2 --out bench/results/agents.json
```

It serves the gateway on a free localhost port with a temporary SQLite database and the semantic
cache on (local embedder, in-memory vectors), sends about 90 Gemini calls (about $0.20 at paid
prices; the free tier works but may answer 429, which the harness retries) and prints the counts.
The agent's tools can read only files tracked by git under `src/`, `docs/`, `migrations/` and
`tests/`, and the README.

## Limits

- One provider and one small model. Anthropic and OpenAI were not measured: no keys for them were
  available for this run. Anthropic's explicit breakpoints and 90% read discount would change the
  numbers, not the shape.
- A scripted agent, not production traffic: four tasks and five questions, two runs each. The
  coding agent's 52% is a per-call figure for one prompt size; agents with longer stable prefixes
  (more tools, longer instructions) save more.
- Gemini's implicit cache is best effort, so the fixed agent's cache share varied from 32% to 66%
  between runs.
