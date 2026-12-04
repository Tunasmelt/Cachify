"""Build the bust-trace corpus (M6.1): ``python -m tests.corpus.build [--check]``.

Each scenario is one agent session that busts its prompt cache in a way real agents do (a clock
in the system prompt, tools emitted in set order, a summarized history, a model router), or a
healthy control that fixes it. Every line carries the outcome it must produce, so
``pytest -m corpus`` fails as soon as classification or diagnosis drifts.

The JSONL files next to this module are generated from the scenarios below and committed;
``--check`` (and ``tests/test_corpus.py``) fails when they are out of date. Usage numbers are
what the provider would report (ADR-016: ``input_tokens`` is uncached input). Prompts are kept
short, so byte lengths are far smaller than the token counts; only the AUTO_PREFIX rule for a
miss after a change reads byte lengths, and every such divergence here is at segment 0.
"""

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent

ANTHROPIC = "anthropic-messages"
CHAT = "openai-chat"
RESPONSES = "openai-responses"
GEMINI = "gemini"

Json = dict[str, Any]


@dataclass(frozen=True)
class Scenario:
    name: str
    story: str  # one line: the anti-pattern (or the fix) this session shows
    wire_format: str
    diagnoses: frozenset[str]  # every diagnosis its busts must have; empty for a control
    lines: list[Json] = field(default_factory=list)

    @property
    def control(self) -> bool:
        return not self.diagnoses


def usage(input_tokens: int, read: int, write: int | None = None, output: int = 120) -> Json:
    out: Json = {"input_tokens": input_tokens, "output_tokens": output}
    if write is not None:
        out["cache_write_tokens"] = write
    out["cache_read_tokens"] = read
    return out


def line(
    t: int,
    session: str | None,
    wire: str,
    request: Json,
    used: Json,
    classification: str,
    diagnosis: str | None = None,
    **extra: Any,
) -> Json:
    entry: Json = {"t": t}
    if session is not None:
        entry["session"] = session
    entry["wire_format"] = wire
    entry.update(extra)
    entry["request"] = request
    entry["usage"] = used
    entry["expect"] = {"classification": classification, "diagnosis": diagnosis}
    return entry


# --- shared prompt pieces ---------------------------------------------------------------------

CODING_TOOLS: list[Json] = [
    {
        "name": "read_file",
        "description": "Read a file from the repository.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "edit_file",
        "description": "Replace text in a file.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "old": {"type": "string"}},
            "required": ["path", "old"],
        },
    },
    {
        "name": "run_tests",
        "description": "Run the test suite and return the summary.",
        "input_schema": {"type": "object", "properties": {}},
    },
]
CODING_SYSTEM = (
    "You are a coding agent working in a Python repository. Make small, tested changes and "
    "explain each edit in one sentence."
)
CODING_TURNS: list[tuple[str, str]] = [
    ("The login test fails on CI. Find out why.", "Reading tests/test_login.py first."),
    ("It started after the session refactor.", "The fixture still uses the old cookie name."),
    ("Fix the fixture and rerun the tests.", "Fixed; all 42 tests pass."),
    ("Now add a test for an expired cookie.", "Added test_expired_cookie_is_rejected."),
    ("Run the suite one more time.", "All 43 tests pass."),
]


def conversation(turns: int, last_user: str | None = None) -> list[Json]:
    """``turns`` user turns with the assistant replies between them, ending on a user turn."""
    messages: list[Json] = []
    for index in range(turns):
        user, reply = CODING_TURNS[index]
        if index == turns - 1 and last_user is not None:
            user = last_user
        messages.append({"role": "user", "content": user})
        if index < turns - 1:
            messages.append({"role": "assistant", "content": reply})
    return messages


def anthropic(
    messages: list[Json],
    *,
    system: Any = CODING_SYSTEM,
    tools: list[Json] | None = None,
    model: str = "claude-sonnet-5-5",
) -> Json:
    body: Json = {"model": model, "max_tokens": 1024, "cache_control": {"type": "ephemeral"}}
    body["tools"] = CODING_TOOLS if tools is None else tools
    body["system"] = system
    body["messages"] = messages
    return body


# --- anthropic-messages (EXPLICIT_BREAKPOINT) -------------------------------------------------


def clock_in_system() -> Scenario:
    """The agent framework stamps the current time into the system prompt on every call."""

    def system(clock: str) -> str:
        return f"{CODING_SYSTEM} Current time: {clock}."

    s = "clock"
    lines = [
        line(
            0,
            s,
            ANTHROPIC,
            anthropic(conversation(1), system=system("2026-03-02T09:14:05Z")),
            usage(14, 0, 3400),
            "COLD_START",
        ),
        line(
            25,
            s,
            ANTHROPIC,
            anthropic(conversation(2), system=system("2026-03-02T09:14:30Z")),
            usage(14, 0, 3480),
            "BUST",
            "VOLATILE_VALUE",
        ),
        line(
            50,
            s,
            ANTHROPIC,
            anthropic(conversation(3), system=system("2026-03-02T09:14:55Z")),
            usage(14, 0, 3560),
            "BUST",
            "VOLATILE_VALUE",
        ),
    ]
    return Scenario(
        "clock_in_system",
        "a timestamp in the system prompt rewrites the cached prefix on every call",
        ANTHROPIC,
        frozenset({"VOLATILE_VALUE"}),
        lines,
    )


def clock_in_last_turn() -> Scenario:
    """The fix for ``clock_in_system``: the time rides on the newest user turn only."""

    def turn(n: int, clock: str) -> list[Json]:
        user, _ = CODING_TURNS[n - 1]
        return conversation(n, last_user=f"[{clock}] {user}")

    # Earlier turns keep the time they were sent with, so the history never changes.
    def history(n: int) -> list[Json]:
        clocks = ["2026-03-02T09:14:05Z", "2026-03-02T09:14:30Z", "2026-03-02T09:14:55Z"]
        messages = turn(n, clocks[n - 1])
        for index in range(n - 1):
            messages[2 * index]["content"] = f"[{clocks[index]}] {CODING_TURNS[index][0]}"
        return messages

    s = "clock-fixed"
    lines = [
        line(0, s, ANTHROPIC, anthropic(history(1)), usage(14, 0, 3400), "COLD_START"),
        line(25, s, ANTHROPIC, anthropic(history(2)), usage(14, 3400, 80), "HEALTHY"),
        line(50, s, ANTHROPIC, anthropic(history(3)), usage(14, 3480, 80), "HEALTHY"),
    ]
    return Scenario(
        "healthy_clock_in_last_turn",
        "the fix: the timestamp moves to the newest user turn, after the cached prefix",
        ANTHROPIC,
        frozenset(),
        lines,
    )


def schema_key_order() -> Scenario:
    """Tool schemas are rebuilt from a dict whose key order depends on how it was assembled."""
    reordered = json.loads(json.dumps(CODING_TOOLS))
    schema = reordered[0]["input_schema"]
    reordered[0]["input_schema"] = {
        "required": schema["required"],
        "properties": schema["properties"],
        "type": schema["type"],
    }
    s = "schema"
    lines = [
        line(0, s, ANTHROPIC, anthropic(conversation(1)), usage(14, 0, 3400), "COLD_START"),
        line(
            30,
            s,
            ANTHROPIC,
            anthropic(conversation(2), tools=reordered),
            usage(14, 0, 3480),
            "BUST",
            "SERIALIZATION",
        ),
        # Same bytes as the previous call from here on: the cache recovers.
        line(
            60,
            s,
            ANTHROPIC,
            anthropic(conversation(3), tools=reordered),
            usage(14, 3480, 80),
            "HEALTHY",
        ),
    ]
    return Scenario(
        "schema_key_order",
        "tool schemas serialized with a different key order: same JSON, different bytes",
        ANTHROPIC,
        frozenset({"SERIALIZATION"}),
        lines,
    )


def history_compaction() -> Scenario:
    """The agent summarizes older turns to save context, which rewrites the cached history."""
    system = [{"type": "text", "text": CODING_SYSTEM, "cache_control": {"type": "ephemeral"}}]
    summary = {
        "role": "user",
        "content": "Summary so far: the login fixture used the old cookie name; it is fixed "
        "and the suite passes.",
    }
    compacted = [
        summary,
        {"role": "assistant", "content": "Understood."},
        {"role": "user", "content": CODING_TURNS[3][0]},
    ]
    s = "compact"
    lines = [
        line(
            0,
            s,
            ANTHROPIC,
            anthropic(conversation(1), system=system),
            usage(14, 0, 3400),
            "COLD_START",
        ),
        line(
            30,
            s,
            ANTHROPIC,
            anthropic(conversation(2), system=system),
            usage(14, 3400, 90),
            "HEALTHY",
        ),
        line(
            60,
            s,
            ANTHROPIC,
            anthropic(conversation(3), system=system),
            usage(14, 3490, 90),
            "HEALTHY",
        ),
        # The system block keeps its own breakpoint, so it still hits: a partial, reduced read.
        line(
            90,
            s,
            ANTHROPIC,
            anthropic(compacted, system=system),
            usage(14, 3300, 70),
            "BUST",
            "HISTORY_REWRITE",
        ),
    ]
    return Scenario(
        "history_compaction",
        "older turns replaced by a summary: the system block still hits, the history does not",
        ANTHROPIC,
        frozenset({"HISTORY_REWRITE"}),
        lines,
    )


def edit_and_resend() -> Scenario:
    """The user edits their last message and resends it; the reply to the first wording is lost."""
    edited = conversation(2)
    edited[-1] = {"role": "user", "content": "It started after the cookie refactor, not before."}
    s = "resend"
    lines = [
        line(0, s, ANTHROPIC, anthropic(conversation(1)), usage(14, 0, 3400), "COLD_START"),
        line(30, s, ANTHROPIC, anthropic(conversation(2)), usage(14, 3400, 120), "HEALTHY"),
        # Everything up to the edited turn still hits; only the 120 tokens written last time
        # for the first wording are lost.
        line(45, s, ANTHROPIC, anthropic(edited), usage(14, 3400, 130), "BUST", "HISTORY_REWRITE"),
    ]
    return Scenario(
        "edit_and_resend",
        "the user edits and resends the last message, discarding the cache entry it just wrote",
        ANTHROPIC,
        frozenset({"HISTORY_REWRITE"}),
        lines,
    )


def idle_then_resume() -> Scenario:
    """A user steps away longer than the cache lifetime; nothing in the prompt changed."""
    s = "idle"
    lines = [
        line(0, s, ANTHROPIC, anthropic(conversation(1)), usage(14, 0, 3400), "COLD_START"),
        line(30, s, ANTHROPIC, anthropic(conversation(2)), usage(14, 3400, 80), "HEALTHY"),
        line(930, s, ANTHROPIC, anthropic(conversation(3)), usage(14, 0, 3560), "TTL_EXPIRED"),
        line(960, s, ANTHROPIC, anthropic(conversation(4)), usage(14, 3560, 80), "HEALTHY"),
    ]
    return Scenario(
        "healthy_idle_then_resume",
        "a 15-minute pause outlives the 5-minute cache; the miss is expiry, not a bust",
        ANTHROPIC,
        frozenset(),
        lines,
    )


def small_prompts() -> Scenario:
    """A short helper prompt never reaches the model's minimum cacheable length."""
    body = {
        "model": "claude-haiku-4-5",
        "max_tokens": 256,
        "cache_control": {"type": "ephemeral"},
        "system": "Classify the commit message as feat, fix or chore.",
    }
    s = "small"
    messages = ["Add login rate limit", "Fix typo in README", "Bump httpx"]
    lines = [
        line(
            t,
            s,
            ANTHROPIC,
            {**body, "messages": [{"role": "user", "content": text}]},
            usage(1800, 0, 0, output=3),
            "COLD_START" if t == 0 else "BELOW_MIN_LENGTH",
        )
        for t, text in zip((0, 5, 10), messages, strict=True)
    ]
    return Scenario(
        "healthy_small_prompts",
        "prompts under the 4,096-token minimum of claude-haiku-4-5 are never cached",
        ANTHROPIC,
        frozenset(),
        lines,
    )


# --- openai-chat (AUTO_PREFIX) ----------------------------------------------------------------

CHAT_TOOLS: list[Json] = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": text,
            "parameters": {"type": "object", "properties": {}},
        },
    }
    for name, text in (
        ("lookup_order", "Find an order by id (orders API version 2025-11-01)."),
        ("refund_order", "Refund an order."),
        ("escalate", "Hand the ticket to a human."),
    )
]
SUPPORT_SYSTEM = "You are a support agent for an online shop. Be brief and polite."
SUPPORT_TURNS = [
    ("Where is order 5521?", "It shipped yesterday."),
    ("Can I change the address?", "Not after shipping, but I can start a return."),
    ("Then refund it please.", "Done; the refund takes 3 to 5 days."),
]


def support(turns: int, tools: list[Json] = CHAT_TOOLS, extra: list[Json] | None = None) -> Json:
    messages: list[Json] = [{"role": "system", "content": SUPPORT_SYSTEM}, *(extra or [])]
    for index in range(turns):
        user, reply = SUPPORT_TURNS[index]
        messages.append({"role": "user", "content": user})
        if index < turns - 1:
            messages.append({"role": "assistant", "content": reply})
    return {"model": "gpt-6-sol", "tools": tools, "messages": messages}


def tools_from_a_set() -> Scenario:
    """Tools are collected in a set, so their order changes from one process to the next."""
    order = [
        CHAT_TOOLS,
        [CHAT_TOOLS[2], CHAT_TOOLS[0], CHAT_TOOLS[1]],
        # The dated tool moves to the front: still a reorder, not a volatile value.
        [CHAT_TOOLS[0], CHAT_TOOLS[2], CHAT_TOOLS[1]],
    ]
    s = "tool-set"
    lines = [
        line(0, s, CHAT, support(1, order[0]), usage(2400, 0), "COLD_START"),
        line(20, s, CHAT, support(2, order[1]), usage(2460, 0), "BUST", "TOOL_REORDER"),
        line(40, s, CHAT, support(3, order[2]), usage(2520, 0), "BUST", "TOOL_REORDER"),
    ]
    return Scenario(
        "tools_from_a_set",
        "the tool list is emitted in set order, which changes between workers",
        CHAT,
        frozenset({"TOOL_REORDER"}),
        lines,
    )


def trace_id_in_developer_message() -> Scenario:
    """Each new task injects a fresh trace id in a developer message after the system prompt."""

    def developer(trace: str) -> list[Json]:
        return [{"role": "developer", "content": f"Trace id for this task: {trace}"}]

    first = developer("6f1c2d3e-4b5a-4c6d-8e7f-0a1b2c3d4e5f")
    second = developer("a8b9c0d1-e2f3-4a5b-9c6d-7e8f9a0b1c2d")
    third = developer("0d9c8b7a-6f5e-4d3c-b2a1-f0e9d8c7b6a5")
    s = "trace-id"
    lines = [
        line(0, s, CHAT, support(1, extra=first), usage(2600, 0), "COLD_START"),
        line(20, s, CHAT, support(2, extra=first), usage(140, 2560), "HEALTHY"),
        # A new task: only the tools and system prompt before the trace id still hit.
        line(40, s, CHAT, support(1, extra=second), usage(1064, 1536), "BUST", "VOLATILE_VALUE"),
        # The next task reads the same 1,536 tokens: no further loss against its
        # predecessor, so it is HEALTHY. The bust is reported once, where reuse dropped.
        line(60, s, CHAT, support(1, extra=third), usage(1064, 1536), "HEALTHY"),
    ]
    return Scenario(
        "trace_id_in_developer_message",
        "a per-task UUID right after the system prompt caps every hit at the system prompt",
        CHAT,
        frozenset({"VOLATILE_VALUE"}),
        lines,
    )


def inferred_lineage() -> Scenario:
    """No session header: lineage is inferred from the shared prefix, and appends still hit."""
    lines = [
        line(0, None, CHAT, support(1), usage(2400, 0), "COLD_START"),
        line(20, None, CHAT, support(2), usage(96, 2304), "HEALTHY"),
        line(40, None, CHAT, support(3), usage(104, 2432), "HEALTHY"),
    ]
    return Scenario(
        "healthy_inferred_lineage",
        "an append-only support chat without a session header",
        CHAT,
        frozenset(),
        lines,
    )


# --- openai-responses (AUTO_PREFIX) -----------------------------------------------------------

RESEARCH_TOOLS: list[Json] = [
    {"type": "web_search"},
    {
        "type": "function",
        "name": "save_note",
        "description": "Save a research note.",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}}},
    },
]
# A realistic style guide of about 4 KB: big enough that a prefix-length estimate from
# bytes clears the 1,024-token minimum, as it would for a real agent.
RESEARCH_RULES = [
    "Answer the question that was asked before adding background or caveats.",
    "Cite a source for every factual claim, with its title, publisher and year.",
    "Prefer primary sources: papers, official documentation, filings and datasets.",
    "When two sources disagree, say so and give both, with the newer one first.",
    "Quote at most one short sentence from any source and always attribute it.",
    "Give numbers with their units and the date or version they describe.",
    "Round figures sensibly and never imply more precision than the source has.",
    "Mark estimates as estimates and explain in one clause how they were derived.",
    "Separate what a source says from your own inference, and label the inference.",
    "Do not cite a source you have not opened in this session.",
    "If a page fails to load, say which one and continue with the others.",
    "Keep notes short: one claim per note, with its citation on the same line.",
    "Use the save_note tool for anything the user may want to reuse later.",
    "When comparing products, use a table with the same columns for each one.",
    "List costs as of the date you checked them and name the pricing page.",
    "For benchmarks, report the hardware, the dataset and the percentile used.",
    "Do not recommend a product the sources do not support; say what is missing.",
    "Flag vendor-published benchmarks as such and look for an independent one.",
    "Ask one clarifying question when the request is ambiguous, then proceed.",
    "Write for an engineer who knows the field but not this specific product.",
    "Avoid marketing language; describe behaviour, limits and trade-offs plainly.",
    "Prefer recent sources, but keep an older one when it is still the reference.",
    "End a long answer with a three-line summary of the recommendation.",
    "Never invent a URL, an author, a version number or a quotation.",
    "When a limit or quota matters, quote the documented number and its source.",
    "Keep each section under two hundred words unless the user asks for more.",
    "Name open questions explicitly instead of guessing at the answer.",
    "Respect the user's stated constraints on budget, hosting and licence.",
    "Use plain text for code identifiers and keep code samples minimal.",
    "If the user corrects a fact, update the saved note and say what changed.",
]
RESEARCH_GLOSSARY = [
    ("p50 / p95", "the median and 95th-percentile latency of a measured run, in milliseconds"),
    ("recall@k", "the share of true nearest neighbours found in the top k results"),
    ("QPS", "queries per second sustained at the stated recall, not the peak"),
    ("HNSW", "a graph index; note its M and ef settings whenever you report results"),
    ("IVF", "an inverted-file index; note the number of lists and probes used"),
    ("quantization", "compressing vectors; say which kind and the recall it cost"),
    ("managed", "hosted by the vendor, with the vendor's limits and pricing"),
    ("self-hosted", "run on the user's own infrastructure, with its operating cost"),
    ("filtering", "restricting a search by metadata; say if it runs before or after"),
    ("hybrid search", "combining keyword and vector scores; name the fusion method"),
    ("embedding model", "the model that produced the vectors, with its dimension"),
    ("dimension", "the length of each vector; it drives memory and latency"),
    ("cold start", "the first query after a restart, before caches are warm"),
    ("throughput", "work done per second under a stated concurrency"),
    ("tail latency", "the slowest requests, usually p99 or above"),
    ("SLA", "a contractual availability or latency promise, with its credits"),
    ("egress", "data leaving a cloud region, often billed separately"),
    ("replica", "a copy of the index serving reads, adding cost and availability"),
    ("shard", "a partition of the index; say how many and how they were split"),
    ("upsert", "insert or update by id; note whether it is visible immediately"),
    ("snapshot", "a point-in-time copy used for backup or migration"),
    ("licence", "the terms of use; flag source-available licences explicitly"),
    ("TCO", "total cost of ownership over a stated period, with assumptions listed"),
    ("benchmark", "a repeatable measurement with hardware, data and settings given"),
]
RESEARCH_INSTRUCTIONS = (
    "You are a research assistant. Follow these rules.\n"
    + "\n".join(f"{n}. {rule}" for n, rule in enumerate(RESEARCH_RULES, start=1))
    + "\n\nUse these terms consistently in notes:\n"
    + "\n".join(f"- {term}: {meaning}." for term, meaning in RESEARCH_GLOSSARY)
)
RESEARCH_TURNS = [
    ("Compare three vector databases for a small team.", "Qdrant, pgvector and Chroma fit."),
    ("Which one is cheapest to run?", "pgvector, if Postgres is already there."),
    ("Write that up as a short note.", "Saved the note."),
    ("Add the latency numbers you found.", "Added p50 and p95 for each."),
]


def research(turns: int, model: str = "gpt-6-sol", start: int = 0) -> Json:
    items: list[Json] = []
    for index in range(start, turns):
        user, reply = RESEARCH_TURNS[index]
        items.append({"role": "user", "content": user})
        if index < turns - 1:
            items.append({"role": "assistant", "content": reply})
    return {
        "model": model,
        "tools": RESEARCH_TOOLS,
        "instructions": RESEARCH_INSTRUCTIONS,
        "input": items,
    }


def model_router() -> Scenario:
    """A router sends one easy step to a cheaper model, then back."""
    s = "router"
    lines = [
        line(0, s, RESPONSES, research(1), usage(2300, 0), "COLD_START"),
        line(20, s, RESPONSES, research(2), usage(120, 2176), "HEALTHY"),
        line(
            40,
            s,
            RESPONSES,
            research(3, model="gpt-6-luna"),
            usage(2420, 0),
            "BUST",
            "MODEL_CHANGE",
        ),
        # Back on gpt-6-sol within its cache lifetime: its earlier prefix still hits.
        line(60, s, RESPONSES, research(4), usage(304, 2176), "HEALTHY"),
    ]
    return Scenario(
        "model_router",
        "a router switches models mid-session; each model has its own cache",
        RESPONSES,
        frozenset({"MODEL_CHANGE"}),
        lines,
    )


def sliding_window() -> Scenario:
    """The client keeps only the last turns, dropping the oldest one from the front."""
    s = "window"
    lines = [
        line(0, s, RESPONSES, research(1), usage(2300, 0), "COLD_START"),
        line(20, s, RESPONSES, research(2), usage(120, 2176), "HEALTHY"),
        line(40, s, RESPONSES, research(3), usage(110, 2304), "HEALTHY"),
        # The first user turn is dropped: only the tools and instructions still hit.
        line(60, s, RESPONSES, research(4, start=1), usage(1310, 1024), "BUST", "HISTORY_REWRITE"),
    ]
    return Scenario(
        "sliding_window",
        "a context window that drops the oldest turn rewrites the history behind the instructions",
        RESPONSES,
        frozenset({"HISTORY_REWRITE"}),
        lines,
    )


def responses_append() -> Scenario:
    s = "research"
    lines = [
        line(0, s, RESPONSES, research(1), usage(2300, 0), "COLD_START"),
        line(20, s, RESPONSES, research(2), usage(120, 2176), "HEALTHY"),
        line(40, s, RESPONSES, research(3), usage(110, 2304), "HEALTHY"),
        line(60, s, RESPONSES, research(4), usage(130, 2432), "HEALTHY"),
    ]
    return Scenario(
        "healthy_responses_append", "an append-only research session", RESPONSES, frozenset(), lines
    )


# --- gemini (AUTO_PREFIX, implicit caching) ---------------------------------------------------

GEMINI_MODEL = "gemini-3.5-flash"
TUTOR_SYSTEM = "You are a maths tutor. Ask one guiding question at a time; never give answers."
TUTOR_TURNS = [
    ("How do I solve 3x + 5 = 20?", "What could you do to both sides to isolate 3x?"),
    ("Subtract 5?", "Yes. What is left on each side?"),
    ("3x = 15.", "Good. What is the last step?"),
    ("Divide by 3, so x = 5.", "Correct. Can you check it?"),
]


def tutor(turns: int, system: str = TUTOR_SYSTEM, last_prefix: str = "") -> Json:
    contents: list[Json] = []
    for index in range(turns):
        user, reply = TUTOR_TURNS[index]
        if index == turns - 1:
            user = last_prefix + user
        contents.append({"role": "user", "parts": [{"text": user}]})
        if index < turns - 1:
            contents.append({"role": "model", "parts": [{"text": reply}]})
    return {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": contents,
        "generationConfig": {"maxOutputTokens": 512},
    }


def turn_counter_in_system() -> Scenario:
    """The app writes a running turn counter into the system instruction."""

    def counted(n: int) -> Json:
        return tutor(n, system=f"{TUTOR_SYSTEM} This is turn {n} of the lesson.")

    s = "counter"
    lines = [
        line(0, s, GEMINI, counted(1), usage(5200, 0), "COLD_START", model=GEMINI_MODEL),
        line(20, s, GEMINI, counted(2), usage(5260, 0), "BUST", "PREFIX_EDIT", model=GEMINI_MODEL),
        # The same segment changed again: now it is recognizably volatile.
        line(
            40, s, GEMINI, counted(3), usage(5320, 0), "BUST", "VOLATILE_PREFIX", model=GEMINI_MODEL
        ),
        line(
            60, s, GEMINI, counted(4), usage(5380, 0), "BUST", "VOLATILE_PREFIX", model=GEMINI_MODEL
        ),
    ]
    return Scenario(
        "turn_counter_in_system",
        "a turn counter in the system instruction changes the first cached segment on every call",
        GEMINI,
        frozenset({"PREFIX_EDIT", "VOLATILE_PREFIX"}),
        lines,
    )


def date_in_system() -> Scenario:
    """A nightly job puts today's date into the system instruction; a lesson spans midnight."""

    def dated(n: int, day: str) -> Json:
        return tutor(n, system=f"{TUTOR_SYSTEM} Today is {day}.")

    s = "date"
    lines = [
        line(
            0, s, GEMINI, dated(1, "2026-03-02"), usage(5200, 0), "COLD_START", model=GEMINI_MODEL
        ),
        line(
            20, s, GEMINI, dated(2, "2026-03-02"), usage(1164, 4096), "HEALTHY", model=GEMINI_MODEL
        ),
        line(
            40,
            s,
            GEMINI,
            dated(3, "2026-03-03"),
            usage(5320, 0),
            "BUST",
            "VOLATILE_VALUE",
            model=GEMINI_MODEL,
        ),
    ]
    return Scenario(
        "date_in_system",
        "a date in the system instruction busts the cache when the day rolls over",
        GEMINI,
        frozenset({"VOLATILE_VALUE"}),
        lines,
    )


def counter_in_last_turn() -> Scenario:
    """The fix for ``turn_counter_in_system``: the counter rides on the newest user turn."""

    def counted(n: int) -> Json:
        contents = tutor(n, last_prefix=f"(turn {n}) ")
        for index in range(n - 1):
            text = f"(turn {index + 1}) {TUTOR_TURNS[index][0]}"
            contents["contents"][2 * index]["parts"][0]["text"] = text
        return contents

    s = "counter-fixed"
    lines = [
        line(0, s, GEMINI, counted(1), usage(5200, 0), "COLD_START", model=GEMINI_MODEL),
        line(20, s, GEMINI, counted(2), usage(1164, 4096), "HEALTHY", model=GEMINI_MODEL),
        line(40, s, GEMINI, counted(3), usage(1224, 4096), "HEALTHY", model=GEMINI_MODEL),
        line(60, s, GEMINI, counted(4), usage(1284, 4096), "HEALTHY", model=GEMINI_MODEL),
    ]
    return Scenario(
        "healthy_counter_in_last_turn",
        "the fix: the counter moves to the newest user turn",
        GEMINI,
        frozenset(),
        lines,
    )


TUTOR_TOOLS: list[Json] = [
    {
        "name": "check_answer",
        "description": "Check a proposed solution by substitution.",
        "parameters": {
            "type": "object",
            "properties": {"equation": {"type": "string"}, "value": {"type": "number"}},
            "required": ["equation", "value"],
        },
    },
    {
        "name": "show_hint",
        "description": "Show the next hint for the current exercise.",
        "parameters": {"type": "object", "properties": {"level": {"type": "integer"}}},
    },
    {
        "name": "plot_line",
        "description": "Plot y = ax + b for the learner.",
        "parameters": {
            "type": "object",
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
        },
    },
]


def declaration_shuffle() -> Scenario:
    """Function declarations are rebuilt from a dict per call and come out in another order.

    The client sends one ``tools`` entry holding every declaration, as most Gemini SDKs do; each
    declaration is its own segment (ADR-034), so the move is recognized as a reorder.
    """
    orders = [
        TUTOR_TOOLS,
        [TUTOR_TOOLS[2], TUTOR_TOOLS[0], TUTOR_TOOLS[1]],
        [TUTOR_TOOLS[1], TUTOR_TOOLS[2], TUTOR_TOOLS[0]],
    ]

    def body(n: int) -> Json:
        return {"tools": [{"functionDeclarations": orders[n - 1]}], **tutor(n)}

    s = "declarations"
    lines = [
        line(0, s, GEMINI, body(1), usage(5400, 0), "COLD_START", model=GEMINI_MODEL),
        line(20, s, GEMINI, body(2), usage(5460, 0), "BUST", "TOOL_REORDER", model=GEMINI_MODEL),
        line(40, s, GEMINI, body(3), usage(5520, 0), "BUST", "TOOL_REORDER", model=GEMINI_MODEL),
    ]
    return Scenario(
        "declaration_shuffle",
        "function declarations are emitted in a different order on every call",
        GEMINI,
        frozenset({"TOOL_REORDER"}),
        lines,
    )


SCENARIOS: tuple[Scenario, ...] = (
    clock_in_system(),
    clock_in_last_turn(),
    schema_key_order(),
    edit_and_resend(),
    history_compaction(),
    idle_then_resume(),
    small_prompts(),
    tools_from_a_set(),
    trace_id_in_developer_message(),
    inferred_lineage(),
    model_router(),
    sliding_window(),
    responses_append(),
    turn_counter_in_system(),
    date_in_system(),
    counter_in_last_turn(),
    declaration_shuffle(),
)


def render(scenario: Scenario) -> str:
    header = f"// {scenario.name} ({scenario.wire_format}): {scenario.story}.\n"
    body = "".join(
        json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n"
        for entry in scenario.lines
    )
    return header + body


def path_for(scenario: Scenario) -> Path:
    return HERE / f"{scenario.name}.jsonl"


def stale() -> list[str]:
    """Names of corpus files that are missing, out of date, or no longer generated."""
    wanted = {path_for(s).name: render(s) for s in SCENARIOS}
    found = {p.name for p in HERE.glob("*.jsonl")}
    out = [
        name
        for name, text in wanted.items()
        if name not in found or (HERE / name).read_text(encoding="utf-8") != text
    ]
    return sorted(out + sorted(found - set(wanted)))


def main(argv: list[str]) -> int:
    if argv == ["--check"]:
        names = stale()
        for name in names:
            print(f"out of date: tests/corpus/{name}", file=sys.stderr)
        return 1 if names else 0
    if argv:
        print("usage: python -m tests.corpus.build [--check]", file=sys.stderr)
        return 2
    for old in HERE.glob("*.jsonl"):
        old.unlink()
    for scenario in SCENARIOS:
        path_for(scenario).write_text(render(scenario), encoding="utf-8", newline="\n")
    print(f"wrote {len(SCENARIOS)} scenarios to {HERE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
