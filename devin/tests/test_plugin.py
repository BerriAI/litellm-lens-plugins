import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lens_devin.session import turns  # noqa: E402
from lens_devin.trace import root_id, session_url, trace_id, turn_spans  # noqa: E402

SESSION = "devin-0123456789abcdef"


def event(kind, at, turn="p1", **fields):
    return {"hook_event_name": kind, "session_id": SESSION, "prompt_id": turn, "at": float(at), **fields}


TURN = [
    event("UserPromptSubmit", 0, prompt="<received_chat_message from=\"Ishaan\">list files</received_chat_message>"),
    event("PreToolUse", 1, tool_name="exec", tool_input={"command": "ls"}),
    event("PreToolUse", 2, tool_name="exec", tool_input={"command": "cat x"}),
    event("PostToolUse", 3, tool_name="exec", tool_input={"command": "ls"},
          tool_response={"success": True, "output": "a.txt", "error": None}),
    event("PostToolUse", 4, tool_name="exec", tool_input={"command": "cat x"},
          tool_response={"success": False, "output": "", "error": "No such file"}),
    event("PreToolUse", 5, tool_name="message_user", tool_input={"message": "One file: a.txt"}),
    event("PostToolUse", 6, tool_name="message_user", tool_input={"message": "One file: a.txt"},
          tool_response={"success": True, "output": "sent", "error": None}),
    event("Stop", 7, stop_hook_active=False),
]


def attributes(span):
    return {item["key"]: next(iter(item["value"].values())) for item in span["attributes"]}


class Turns(unittest.TestCase):
    def test_a_turn_holds_its_prompt_reply_and_paired_tools(self):
        [turn] = turns(TURN)
        self.assertEqual(turn.prompt, "list files")
        self.assertEqual(turn.reply, "One file: a.txt")
        self.assertEqual([(tool.arguments, tool.result, tool.error) for tool in turn.tools],
                         [({"command": "ls"}, "a.txt", None), ({"command": "cat x"}, "No such file", "No such file")])
        self.assertEqual((turn.start, turn.end, turn.stopped), (0.0, 7.0, True))

    def test_tool_use_ids_pair_calls_that_finish_out_of_order(self):
        found = turns([event("PreToolUse", 1, tool_name="exec", tool_use_id="a", tool_input="first"),
                       event("PreToolUse", 2, tool_name="exec", tool_use_id="b", tool_input="second"),
                       event("PostToolUse", 3, tool_name="exec", tool_use_id="b", tool_response="B"),
                       event("PostToolUse", 4, tool_name="exec", tool_use_id="a", tool_response="A")])
        self.assertEqual([(tool.arguments, tool.result, tool.end) for tool in found[0].tools],
                         [("first", "A", 4.0), ("second", "B", 3.0)])

    def test_a_new_prompt_closes_the_previous_turn_without_a_stop(self):
        found = turns([event("UserPromptSubmit", 0, prompt="one"),
                       event("UserPromptSubmit", 5, prompt="two", turn="p2")])
        self.assertEqual([(turn.prompt, turn.stopped) for turn in found], [("one", True), ("two", False)])

    def test_the_stop_reply_wins_over_message_user_text(self):
        [turn] = turns([*TURN[:-1], event("Stop", 7, last_assistant_message="Final answer")])
        self.assertEqual(turn.reply, "Final answer")

    def test_events_before_the_first_prompt_are_ignored(self):
        self.assertEqual(turns([{"hook_event_name": "SessionStart", "session_id": SESSION, "at": 0.0}]), [])


class Spans(unittest.TestCase):
    def test_turn_becomes_an_agent_span_with_child_tool_spans(self):
        [turn] = turns(TURN)
        root, *tools = turn_spans(SESSION, turn)
        values = attributes(root)
        self.assertEqual(root["traceId"], trace_id(SESSION))
        self.assertEqual(values["gen_ai.operation.name"], "invoke_agent")
        self.assertEqual(values["gen_ai.conversation.id"], SESSION)
        self.assertEqual(values["devin.session.url"], "https://app.devin.ai/sessions/0123456789abcdef")
        self.assertEqual(json.loads(values["gen_ai.input.messages"])[0]["parts"][0]["content"], "list files")
        self.assertEqual(json.loads(values["gen_ai.output.messages"])[0]["parts"][0]["content"], "One file: a.txt")
        self.assertEqual([attributes(tool)["gen_ai.tool.name"] for tool in tools], ["exec", "exec"])
        self.assertTrue(all(tool["parentSpanId"] == root["spanId"] for tool in tools))
        self.assertEqual([tool["status"]["code"] for tool in tools], [1, 2])
        self.assertEqual(json.loads(attributes(tools[0])["gen_ai.tool.call.arguments"]), {"command": "ls"})

    def test_a_tool_still_running_at_turn_end_is_marked_unfinished(self):
        [turn] = turns([event("PreToolUse", 1, tool_name="exec", tool_input="sleep"), event("Stop", 9)])
        tool = turn_spans(SESSION, turn)[1]
        self.assertEqual(tool["status"]["code"], 2)
        self.assertEqual(tool["endTimeUnixNano"], str(int(9 * 1e9)))

    def test_session_url_keeps_ids_without_the_devin_prefix(self):
        self.assertEqual(session_url("abc"), "https://app.devin.ai/sessions/abc")


class Collector(http.server.BaseHTTPRequestHandler):
    received: list = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Collector.received.append((self.path, {k.lower(): v for k, v in self.headers.items()}, json.loads(body)))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *arguments):
        pass


class Export(unittest.TestCase):
    def setUp(self):
        Collector.received = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Collector)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.directory = tempfile.TemporaryDirectory()
        self.key = "-".join(["lens", "tracing", "key", "for", "tests"])
        self.secret = "".join(["hidden", "value", "1234"])
        self.env = {**os.environ, "LENS_URL": f"http://127.0.0.1:{self.server.server_port}/v1/traces",
                    "LENS_TRACING_KEY": self.key, "LENS_DEVIN_STATE_DIR": self.directory.name,
                    "LENS_HEADERS": "x-team=core", "SERVICE_API_TOKEN": self.secret}

    def tearDown(self):
        self.server.shutdown()
        self.directory.cleanup()

    def hook(self, name, payload, env=None):
        payload = {key: value for key, value in payload.items() if key not in ("at", "hook_event_name")}
        subprocess.run(["bash", str(ROOT / "scripts" / "run.sh"), name], input=json.dumps(payload).encode(),
                       env=env or self.env, check=True, timeout=10)

    def spans(self, count):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            found = [item for _, _, body in Collector.received
                     for item in body["resourceSpans"][0]["scopeSpans"][0]["spans"]]
            if len(found) >= count:
                time.sleep(0.3)
                return [item for _, _, body in Collector.received
                        for item in body["resourceSpans"][0]["scopeSpans"][0]["spans"]]
            time.sleep(0.05)
        self.fail(f"expected {count} spans, got {Collector.received}")

    def test_a_stopped_turn_is_sent_once_with_auth_and_redaction(self):
        for item in TURN[:2]:
            self.hook(item["hook_event_name"], item)
        self.hook("PostToolUse", {**TURN[3], "tool_response": {"success": True, "output": f"token={self.secret}"}})
        self.hook("Stop", TURN[-1])
        spans = self.spans(2)
        self.assertEqual(len(spans), 2)
        path, headers, _ = Collector.received[0]
        self.assertEqual(path, "/v1/traces")
        self.assertEqual(headers["authorization"], "Bearer " + self.key)
        self.assertEqual(headers["x-team"], "core")
        self.assertEqual(attributes(spans[1])["gen_ai.tool.call.result"], "token=[redacted]")

        self.hook("Stop", TURN[-1])
        time.sleep(1)
        self.assertEqual(len(Collector.received), 1)

        late = event("PreToolUse", 8, tool_name="exec", tool_input={"command": "late"})
        self.hook("PreToolUse", late)
        self.hook("PostToolUse", {**late, "tool_response": {"success": True, "output": "ok"}})
        self.hook("Stop", TURN[-1])
        spans = self.spans(3)
        self.assertEqual(len(spans), 3)
        self.assertEqual(spans[2]["parentSpanId"], spans[0]["spanId"])
        self.assertEqual(spans[0]["spanId"], root_id(SESSION, turns(TURN)[0]))

    def test_an_open_turn_waits_for_its_stop(self):
        self.hook("UserPromptSubmit", TURN[0])
        self.hook("PreToolUse", TURN[1])
        time.sleep(1)
        self.assertEqual(Collector.received, [])

    def test_a_failed_upload_is_retried_on_the_next_stop(self):
        env = {**self.env, "LENS_URL": "http://127.0.0.1:9"}
        self.hook("UserPromptSubmit", TURN[0], env)
        self.hook("Stop", TURN[-1], env)
        error = Path(self.directory.name) / "last_error.txt"
        deadline = time.monotonic() + 10
        while not error.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIn("Could not reach Lens", error.read_text())
        self.hook("Stop", TURN[-1])
        self.assertEqual(len(self.spans(1)), 1)

    def test_without_settings_nothing_is_recorded(self):
        env = {key: value for key, value in self.env.items() if key != "LENS_TRACING_KEY"}
        self.hook("UserPromptSubmit", TURN[0], env)
        self.hook("Stop", TURN[-1], env)
        self.assertEqual(list(Path(self.directory.name).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
