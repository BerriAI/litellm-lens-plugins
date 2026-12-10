"""Turns Devin turns into OTLP/JSON spans: one agent span per turn and one span per tool call."""
from __future__ import annotations

import hashlib
import json

from . import __version__
from .session import Tool, Turn

AGENT = "devin"
SCOPE = "berriai.lens.devin"
FIELD_LIMIT = 128 * 1024
SESSION_URL = "https://app.devin.ai/sessions/"


def stable_id(*parts: str, size: int = 16) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:size * 2]


def trace_id(session: str) -> str:
    return stable_id(AGENT + "-session", session)


def root_id(session: str, turn: Turn) -> str:
    return stable_id(AGENT + "-turn", session, turn.identity, size=8)


def tool_id(session: str, tool: Tool) -> str:
    return stable_id(AGENT + "-tool", session, tool.identity, size=8)


def session_url(session: str) -> str:
    return SESSION_URL + session.removeprefix("devin-")


def excerpt(text: str) -> str:
    raw = text.encode()
    if len(raw) <= FIELD_LIMIT:
        return text
    half = FIELD_LIMIT // 2
    marker = f"\n[... {len(raw) - 2 * half} bytes omitted by the Lens plugin ...]\n"
    return raw[:half].decode(errors="ignore") + marker + raw[-half:].decode(errors="ignore")


def encode(value: object) -> str:
    return excerpt(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))


def messages(role: str, text: str) -> str:
    return json.dumps([{"role": role, "parts": [{"type": "text", "content": excerpt(text)}]}], ensure_ascii=False)


def attribute(key: str, value: object) -> dict:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    return {"key": key, "value": {"stringValue": str(value)}}


def span(trace: str, identity: str, name: str, start: float, end: float, values: dict,
         parent: str | None = None, error: str | None = None) -> dict:
    result = {"traceId": trace, "spanId": identity, "name": name, "kind": 1,
              "startTimeUnixNano": str(int(start * 1e9)), "endTimeUnixNano": str(int(max(start, end) * 1e9)),
              "attributes": [attribute(key, value) for key, value in values.items() if value is not None],
              "status": {"code": 2, "message": excerpt(error)} if error else {"code": 1}}
    if parent:
        result["parentSpanId"] = parent
    return result


def turn_span(session: str, turn: Turn) -> dict:
    values = {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": AGENT, "gen_ai.agent.id": session,
              "gen_ai.conversation.id": session, "devin.session.id": session,
              "devin.session.url": session_url(session), "devin.prompt.id": turn.identity, "devin.cwd": turn.cwd,
              "lens.capture.source": "devin_hooks",
              "gen_ai.input.messages": messages("user", turn.prompt),
              "gen_ai.output.messages": messages("assistant", turn.reply)}
    return span(trace_id(session), root_id(session, turn), f"invoke_agent {AGENT}", turn.start, turn.end, values)


def tool_span(session: str, turn: Turn, tool: Tool) -> dict:
    values = {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": tool.name,
              "gen_ai.tool.call.id": tool.identity, "gen_ai.agent.name": AGENT, "gen_ai.conversation.id": session,
              "gen_ai.tool.call.arguments": encode(tool.arguments),
              "gen_ai.tool.call.result": encode(tool.result) if tool.result is not None else None}
    error = tool.error or (None if tool.end is not None else "Tool did not complete before the turn ended.")
    return span(trace_id(session), tool_id(session, tool), tool.name, tool.start, tool.end or turn.end, values,
                root_id(session, turn), error)


def turn_spans(session: str, turn: Turn) -> list[dict]:
    return [turn_span(session, turn), *(tool_span(session, turn, tool) for tool in turn.tools)]


def envelope(spans: list[dict]) -> dict:
    resource = {"service.name": AGENT, "gen_ai.agent.name": AGENT,
                "telemetry.sdk.name": "litellm-lens-devin", "telemetry.sdk.version": __version__}
    return {"resourceSpans": [{"resource": {"attributes": [attribute(k, v) for k, v in resource.items()]},
                               "scopeSpans": [{"scope": {"name": SCOPE, "version": __version__}, "spans": spans}]}]}
