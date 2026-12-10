"""Groups the hook events Devin recorded for one session into turns, one per user prompt."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

CHAT_MESSAGE = re.compile(r"^\s*<received_chat_message\b[^>]*>(.*)</received_chat_message>\s*$", re.S)
REPLY_TOOL = "message_user"


@dataclass
class Tool:
    identity: str
    name: str
    arguments: object
    start: float
    end: float | None = None
    result: object = None
    error: str | None = None


@dataclass
class Turn:
    identity: str
    prompt: str
    start: float
    end: float
    replies: list[str] = field(default_factory=list)
    final_reply: str | None = None
    tools: list[Tool] = field(default_factory=list)
    stopped: bool = False
    cwd: str | None = None

    @property
    def reply(self) -> str:
        return self.final_reply or "\n\n".join(self.replies)


def clean_prompt(text: str) -> str:
    match = CHAT_MESSAGE.match(text)
    return match.group(1).strip() if match else text


def is_reply(name: str) -> bool:
    return name == REPLY_TOOL or name.endswith("__" + REPLY_TOOL)


def reply_text(arguments: object) -> str | None:
    message = arguments.get("message") if isinstance(arguments, dict) else None
    return message if isinstance(message, str) and message.strip() else None


def tool_error(response: object) -> str | None:
    if not isinstance(response, dict) or response.get("success") is not False:
        return None
    return str(response.get("error") or response.get("output") or "Tool failed.")


def tool_result(response: object) -> object:
    if isinstance(response, dict) and set(response) <= {"success", "output", "error"}:
        return response.get("output") if response.get("success") is not False else response.get("error")
    return response


def turns(events: list[dict]) -> list[Turn]:
    found: dict[str, Turn] = {}
    pending: dict[str, dict[str, list[Tool]]] = {}
    for index, event in enumerate(events):
        identity, kind, at = event.get("prompt_id"), event.get("hook_event_name"), event.get("at", 0.0)
        if not identity:
            continue
        turn = found.get(identity)
        if turn is None:
            turn = found[identity] = Turn(identity, "", at, at)
            pending[identity] = {}
        turn.end = max(turn.end, at)
        turn.cwd = event.get("cwd") or turn.cwd
        name = event.get("tool_name") or "tool"
        if kind == "UserPromptSubmit":
            turn.prompt = clean_prompt(event.get("prompt") or "")
            turn.start = min(turn.start, at)
        elif kind == "Stop":
            turn.stopped = True
            turn.final_reply = event.get("last_assistant_message") or turn.final_reply
        elif kind == "PreToolUse" and is_reply(name):
            text = reply_text(event.get("tool_input"))
            if text:
                turn.replies.append(text)
        elif kind == "PreToolUse":
            tool = Tool(event.get("tool_use_id") or f"{identity}:{index}", name, event.get("tool_input"), at)
            turn.tools.append(tool)
            pending[identity].setdefault(event.get("tool_use_id") or name, []).append(tool)
        elif kind == "PostToolUse" and not is_reply(name):
            queue = pending[identity].get(event.get("tool_use_id") or name) or []
            tool = queue.pop(0) if queue else None
            if tool is None:
                tool = Tool(event.get("tool_use_id") or f"{identity}:{index}", name, event.get("tool_input"), at)
                turn.tools.append(tool)
            response = event.get("tool_response")
            tool.end, tool.result, tool.error = at, tool_result(response), tool_error(response)
    ordered = sorted(found.values(), key=lambda turn: turn.start)
    for earlier in ordered[:-1]:
        earlier.stopped = True
    return ordered
