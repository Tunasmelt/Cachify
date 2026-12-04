"""Replay a stored semantic-cache response as the client's stream (M4.4, REQ-SC-07).

Stored bodies are wire-native JSON (ADR-005), and only text-only answers with a natural end
are stored (``pcg.eligibility``), so a stream is rebuilt from the final message alone: one
text delta per content block, in the event order the provider uses.
"""

import json
from collections.abc import Iterator, Mapping
from typing import Any


def _event(name: str, data: Mapping[str, Any]) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


def _data(data: Mapping[str, Any] | str) -> bytes:
    payload = data if isinstance(data, str) else json.dumps(data, separators=(",", ":"))
    return f"data: {payload}\n\n".encode()


def anthropic_events(message: Mapping[str, Any]) -> Iterator[bytes]:
    usage = dict(message.get("usage") or {})
    output_tokens = usage.get("output_tokens")
    start = {
        **{k: v for k, v in message.items() if k not in {"content", "stop_reason", "usage"}},
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {**usage, "output_tokens": 1 if output_tokens else 0},
    }
    yield _event("message_start", {"type": "message_start", "message": start})
    for index, block in enumerate(message.get("content") or []):
        text = block.get("text", "")
        opening = {**{k: v for k, v in block.items() if k != "citations"}, "text": ""}
        yield _event(
            "content_block_start",
            {"type": "content_block_start", "index": index, "content_block": opening},
        )
        yield _event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "text_delta", "text": text},
            },
        )
        yield _event("content_block_stop", {"type": "content_block_stop", "index": index})
    delta_usage = {"output_tokens": output_tokens if output_tokens is not None else 0}
    yield _event(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": message.get("stop_reason"),
                "stop_sequence": message.get("stop_sequence"),
            },
            "usage": delta_usage,
        },
    )
    yield _event("message_stop", {"type": "message_stop"})


def openai_chat_events(completion: Mapping[str, Any], *, include_usage: bool) -> Iterator[bytes]:
    choice = completion["choices"][0]
    message = choice.get("message") or {}
    base: dict[str, Any] = {
        "id": completion.get("id"),
        "object": "chat.completion.chunk",
        "created": completion.get("created"),
        "model": completion.get("model"),
    }
    for key in ("system_fingerprint", "service_tier"):
        if key in completion:
            base[key] = completion[key]
    if include_usage:
        base["usage"] = None

    def chunk(delta: Mapping[str, Any], finish_reason: str | None) -> bytes:
        entry = {"index": 0, "delta": dict(delta), "logprobs": None, "finish_reason": finish_reason}
        return _data({**base, "choices": [entry]})

    yield chunk({"role": message.get("role", "assistant"), "content": ""}, None)
    yield chunk({"content": message.get("content", "")}, None)
    yield chunk({}, choice.get("finish_reason"))
    if include_usage:
        yield _data({**base, "choices": [], "usage": completion.get("usage")})
    yield _data("[DONE]")


def openai_responses_events(response: Mapping[str, Any]) -> Iterator[bytes]:
    """The Responses event sequence for a stored, completed, text-only response.

    Every frame has an ``event:`` line and a ``data:`` object whose ``type`` matches it, with a
    ``sequence_number`` counting from 0. Reasoning items are announced and closed without
    deltas; each text part gets one delta.
    """
    counter = iter(range(1_000_000))

    def emit(name: str, **fields: Any) -> bytes:
        return _event(name, {"type": name, **fields, "sequence_number": next(counter)})

    pending = {
        **response,
        "status": "in_progress",
        "output": [],
        "usage": None,
        "completed_at": None,
    }
    yield emit("response.created", response=pending)
    yield emit("response.in_progress", response=pending)
    for output_index, item in enumerate(response.get("output") or []):
        if item.get("type") != "message":
            yield emit("response.output_item.added", output_index=output_index, item=item)
            yield emit("response.output_item.done", output_index=output_index, item=item)
            continue
        item_id = item.get("id")
        opening = {**item, "status": "in_progress", "content": []}
        yield emit("response.output_item.added", output_index=output_index, item=opening)
        for content_index, part in enumerate(item.get("content") or []):
            text = part.get("text", "")
            where = {
                "item_id": item_id,
                "output_index": output_index,
                "content_index": content_index,
            }
            empty = {**part, "text": "", "annotations": []}
            yield emit("response.content_part.added", **where, part=empty)
            yield emit("response.output_text.delta", **where, delta=text, logprobs=[])
            yield emit("response.output_text.done", **where, text=text, logprobs=[])
            yield emit("response.content_part.done", **where, part=part)
        yield emit("response.output_item.done", output_index=output_index, item=item)
    yield emit("response.completed", response=response)


def gemini_events(response: Mapping[str, Any]) -> Iterator[bytes]:
    """A Gemini ``alt=sse`` stream for a stored response: one event holding the whole
    GenerateContentResponse, which is what a one-chunk answer looks like on the wire."""
    yield f"data: {json.dumps(response, separators=(',', ':'))}\r\n\r\n".encode()


def replay_stream(wire_format: str, body: Mapping[str, Any], params: Mapping[str, Any]) -> bytes:
    """The whole synthesized stream for ``body`` in ``wire_format``."""
    if wire_format == "anthropic-messages":
        return b"".join(anthropic_events(body))
    if wire_format == "openai-chat":
        options = params.get("stream_options")
        include_usage = isinstance(options, Mapping) and options.get("include_usage") is True
        return b"".join(openai_chat_events(body, include_usage=include_usage))
    if wire_format == "openai-responses":
        return b"".join(openai_responses_events(body))
    if wire_format == "gemini":
        if params.get("alt") != "sse":
            raise ValueError("gemini replay needs alt=sse")
        return b"".join(gemini_events(body))
    raise ValueError(f"no stream replay for wire format {wire_format!r}")


__all__ = [
    "anthropic_events",
    "gemini_events",
    "openai_chat_events",
    "openai_responses_events",
    "replay_stream",
]
