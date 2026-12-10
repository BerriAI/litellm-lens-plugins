"""Hook entry point. Each hook appends its event to the session log; turn ends start a detached exporter."""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import __version__
from .session import turns
from .trace import envelope, stable_id, turn_spans

BATCH_LIMIT = 512 * 1024
EXPORT_EVENTS = {"UserPromptSubmit", "Stop", "SessionEnd"}
HEADER_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")
REDACT_FROM = 8
RESERVED_HEADERS = {"authorization", "content-type", "content-length", "host", "user-agent"}
SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|PAT$|DSN|PRIVATE", re.I)


def settings() -> dict | None:
    url, key = os.environ.get("LENS_URL"), os.environ.get("LENS_TRACING_KEY")
    if not url or not key:
        return None
    headers = extra_headers(os.environ.get("LENS_HEADERS") or "")
    return {"url": url.rstrip("/").removesuffix("/v1/traces"), "key": key, "headers": headers}


def extra_headers(text: str) -> dict[str, str]:
    """Parses `name=value,name2=value2`, the format of OTEL_EXPORTER_OTLP_HEADERS, with values percent-decoded."""
    found = {}
    for pair in text.split(","):
        name, separator, value = pair.partition("=")
        name, value = name.strip(), urllib.parse.unquote(value.strip())
        if separator and HEADER_NAME.fullmatch(name) and name.lower() not in RESERVED_HEADERS and value.isprintable():
            found[name] = value
    return found


def state_dir() -> Path:
    configured = os.environ.get("LENS_DEVIN_STATE_DIR") or os.environ.get("PLUGIN_DATA")
    path = Path(configured) if configured else Path.home() / ".devin" / "lens"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def session_file(session: str, suffix: str) -> Path:
    return state_dir() / (stable_id(session, size=12) + suffix)


def secrets(config: dict) -> list[str]:
    found = {config["key"], *(value for value in config["headers"].values() if len(value) >= REDACT_FROM)}
    found |= {value for name, value in os.environ.items() if SECRET_NAME.search(name) and len(value) >= REDACT_FROM}
    return sorted(found, key=len, reverse=True)


def redacted(value, hidden: list[str]):
    """Replaces the secrets inside string values only, so the JSON structure is never touched."""
    if isinstance(value, str):
        for secret in hidden:
            value = value.replace(secret, "[redacted]")
        return value
    if isinstance(value, list):
        return [redacted(item, hidden) for item in value]
    if isinstance(value, dict):
        return {name: redacted(item, hidden) for name, item in value.items()}
    return value


def batches(spans: list[dict]) -> list[list[dict]]:
    result: list[list[dict]] = [[]]
    size = 0
    for item in spans:
        weight = len(json.dumps(item, ensure_ascii=False).encode())
        if result[-1] and size + weight > BATCH_LIMIT:
            result.append([])
            size = 0
        result[-1].append(item)
        size += weight
    return [batch for batch in result if batch]


def post(config: dict, spans: list[dict]) -> str | None:
    body = json.dumps(redacted(envelope(spans), secrets(config)), ensure_ascii=False).encode()
    request = urllib.request.Request(config["url"] + "/v1/traces", data=body, method="POST", headers={
        **config["headers"], "Content-Type": "application/json", "Authorization": "Bearer " + config["key"],
        "User-Agent": "litellm-lens-devin/" + __version__})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            response.read()
    except urllib.error.HTTPError as failure:
        return f"Lens rejected the trace: HTTP {failure.code}"
    except (urllib.error.URLError, OSError) as failure:
        return f"Could not reach Lens: {failure}"
    return None


def record(event: dict) -> None:
    with open(session_file(event["session_id"], ".events.jsonl"), "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write(json.dumps({**event, "at": time.time()}, ensure_ascii=False) + "\n")


def recorded(session: str) -> list[dict]:
    path = session_file(session, ".events.jsonl")
    if not path.exists():
        return []
    with open(path) as handle:
        fcntl.flock(handle, fcntl.LOCK_SH)
        lines = handle.read().splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def export(session: str, config: dict) -> str | None:
    """Sends every finished turn once, and any tool call that finished after its turn was sent."""
    events = recorded(session)
    ended = any(event.get("hook_event_name") == "SessionEnd" for event in events)
    with open(session_file(session, ".sent.json"), "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        sent = set(json.loads(handle.read() or "{}").get("spans", []))
        spans = [item for turn in turns(events) if turn.stopped or ended
                 for item in turn_spans(session, turn) if item["spanId"] not in sent]
        for batch in batches(spans):
            failure = post(config, batch)
            if failure:
                return failure
            sent |= {item["spanId"] for item in batch}
            handle.seek(0)
            handle.truncate()
            handle.write(json.dumps({"spans": sorted(sent)}))
            handle.flush()
    return None


def main(arguments: list[str]) -> int:
    config = settings()
    if arguments[:1] == ["export"]:
        failure = export(arguments[1], config) if config and len(arguments) > 1 else None
        log = state_dir() / "last_error.txt"
        if failure:
            log.write_text(failure + "\n")
        elif log.exists():
            log.unlink()
        return 0
    payload = sys.stdin.read()
    if not config:
        return 0
    try:
        event = json.loads(payload or "{}")
    except json.JSONDecodeError:
        return 0
    session = event.get("session_id") if isinstance(event, dict) else None
    if not session:
        return 0
    event.setdefault("hook_event_name", arguments[0] if arguments else None)
    record(event)
    if event.get("hook_event_name") in EXPORT_EVENTS:
        subprocess.Popen([sys.executable, "-m", "lens_devin", "export", session], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                         env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
    return 0
