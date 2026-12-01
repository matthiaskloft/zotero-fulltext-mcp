"""Turn a `claude -p --output-format stream-json --verbose` transcript into a client-neutral trace."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable

SERVER_NAME = "suite-fulltext"
TOOL_PREFIX = f"mcp__{SERVER_NAME}__"


class TraceError(ValueError):
    """The transcript cannot be graded (missing events, unreadable or truncated tool results)."""


@dataclass
class Call:
    sequence: int
    name: str
    arguments: dict[str, Any]
    result: dict[str, Any] | None = None
    is_error: bool = False


@dataclass
class Trace:
    init: dict[str, Any]
    calls: list[Call] = field(default_factory=list)
    final_text: str = ""
    cost_usd: float | None = None
    turns: int | None = None
    result_subtype: str | None = None
    result_is_error: bool = False


def _short(name: str) -> str:
    return name[len(TOOL_PREFIX):] if name.startswith(TOOL_PREFIX) else name


def _structured(event: dict[str, Any], block: dict[str, Any], *, single: bool) -> dict[str, Any]:
    """The tool result as the agent saw it: its text must be complete JSON, or the run is not gradable.

    `structuredContent` sits on the event, not the block, so it is used only when the event carries
    exactly one tool result; parallel results are read from their own text.
    """
    content = block.get("content")
    texts = [content] if isinstance(content, str) else [
        part.get("text", "") for part in content or [] if isinstance(part, dict) and part.get("type") == "text"
    ]
    joined = "".join(texts).strip()
    try:
        value = json.loads(joined)
    except json.JSONDecodeError as exc:
        raise TraceError(f"tool result is not complete JSON (truncated or replaced?): {joined[:120]!r}") from exc
    if not isinstance(value, dict):
        raise TraceError("tool result is not a JSON object")
    extra = event.get("tool_use_result")
    if single and isinstance(extra, dict) and isinstance(extra.get("structuredContent"), dict):
        return extra["structuredContent"]
    return value


def parse(lines: Iterable[str]) -> Trace:
    trace: Trace | None = None
    by_id: dict[str, Call] = {}
    texts: list[str] = []
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        event = json.loads(raw)
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            trace = Trace(init=event)
        elif kind == "assistant":
            if trace is None:
                raise TraceError("assistant event before init")
            for block in event.get("message", {}).get("content", []):
                if block.get("type") == "tool_use":
                    call = Call(len(trace.calls), _short(block["name"]), dict(block.get("input") or {}))
                    trace.calls.append(call)
                    by_id[block["id"]] = call
                elif block.get("type") == "text":
                    texts.append(block.get("text", ""))
        elif kind == "user":
            content = event.get("message", {}).get("content", [])
            if not isinstance(content, list):
                continue
            blocks = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
            for block in blocks:
                call = by_id.get(block.get("tool_use_id"))
                if call is None:
                    raise TraceError("tool result without a matching tool call")
                call.is_error = bool(block.get("is_error"))
                if not call.is_error:
                    call.result = _structured(event, block, single=len(blocks) == 1)
        elif kind == "result":
            if trace is None:
                raise TraceError("result event before init")
            trace.final_text = event.get("result") or (texts[-1] if texts else "")
            trace.cost_usd = event.get("total_cost_usd")
            trace.turns = event.get("num_turns")
            trace.result_subtype = event.get("subtype")
            trace.result_is_error = bool(event.get("is_error"))
    if trace is None:
        raise TraceError("no init event")
    if trace.result_subtype is None:
        raise TraceError("no final result event")
    return trace
