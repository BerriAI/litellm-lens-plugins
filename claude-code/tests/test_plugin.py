import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lens_claude_code.trace import messages, trace_id, turn_spans  # noqa: E402
from lens_claude_code.transcript import read_lines, turns  # noqa: E402


def line(kind, stamp, **fields):
    return json.dumps({"type": kind, "timestamp": f"2026-01-01T00:00:{stamp:02d}.000Z", **fields})


def assistant(stamp, identity, content, stop, request="req_1"):
    return line("assistant", stamp, requestId=request, uuid=f"a{stamp}", message={
        "id": identity, "model": "claude-test", "content": content, "stop_reason": stop,
        "usage": {"input_tokens": 2, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 5,
                  "output_tokens": 7}})


SESSION = [
    line("user", 0, uuid="u1", message={"role": "user", "content": "list files"}),
    line("api-request", 1),
    assistant(2, "msg_1", [{"type": "thinking", "thinking": "secret"}], None),
    assistant(3, "msg_1", [{"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls"}}],
              "tool_use"),
    line("user", 4, uuid="u2", message={"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "a.txt", "is_error": False}]}),
    line("api-request", 5),
    assistant(6, "msg_2", [{"type": "text", "text": "One file."}], "end_turn", "req_2"),
    line("user", 7, uuid="u3", message={"role": "user", "content": "thanks"}),
]


def attributes(span):
    return {item["key"]: next(iter(item["value"].values())) for item in span["attributes"]}


class Transcript(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "session.jsonl"
        self.path.write_text("\n".join(SESSION) + "\n")
        self.turns = turns(read_lines(str(self.path)))

    def tearDown(self):
        self.directory.cleanup()

    def test_each_prompt_starts_a_turn_and_tool_results_do_not(self):
        self.assertEqual([turn.prompt for turn in self.turns], ["list files", "thanks"])
        self.assertTrue(self.turns[0].settled)
        self.assertFalse(self.turns[1].settled)

    def test_streamed_lines_with_one_message_id_are_one_model_call(self):
        calls = self.turns[0].calls
        self.assertEqual([call.message_id for call in calls], ["msg_1", "msg_2"])
        self.assertEqual((calls[0].start, calls[0].end), (calls[0].end - 2, calls[0].end))
        self.assertEqual(calls[1].inputs[0]["content"][0]["tool_use_id"], "toolu_1")

    def test_spans_carry_the_ids_lens_matches_cost_on_and_hide_thinking(self):
        spans = turn_spans("s1", self.turns[0])
        self.assertEqual([span["name"] for span in spans],
                         ["invoke_agent claude-code", "chat claude-test", "chat claude-test", "Bash"])
        self.assertEqual({span["traceId"] for span in spans}, {trace_id("s1")})
        self.assertEqual({span.get("parentSpanId") for span in spans[1:]}, {spans[0]["spanId"]})
        call = attributes(spans[1])
        self.assertEqual(call["gen_ai.response.id"], "msg_1")
        self.assertEqual(call["anthropic.request_id"], "req_1")
        self.assertEqual((call["gen_ai.usage.input_tokens"], call["gen_ai.usage.output_tokens"]), ("17", "7"))
        self.assertNotIn("secret", json.dumps(spans))
        self.assertEqual(json.loads(call["gen_ai.output.messages"]), [{"role": "assistant", "parts": [
            {"type": "tool_call", "id": "toolu_1", "name": "Bash", "arguments": {"command": "ls"}}]}])
        self.assertEqual(json.loads(attributes(spans[2])["gen_ai.input.messages"]), [{"role": "tool", "parts": [
            {"type": "tool_call_response", "id": "toolu_1", "response": "a.txt"}]}])
        self.assertEqual(attributes(spans[3])["gen_ai.tool.call.result"], "a.txt")
        self.assertIn("One file.", attributes(spans[0])["gen_ai.output.messages"])

    def test_large_prompt_and_reply_stay_valid_on_both_spans(self):
        large = 'start' + 'é"\\\n' * (30 * 1024) + 'end'
        records = [
            line("user", 0, uuid="u1", message={"role": "user", "content": large}),
            assistant(1, "msg_1", [{"type": "text", "text": large}], "end_turn"),
        ]
        self.path.write_text("\n".join(records) + "\n")
        turn = turns(read_lines(str(self.path)))[0]
        for span in turn_spans("s1", turn):
            for direction in ("input", "output"):
                with self.subTest(span=span["name"], direction=direction):
                    encoded = attributes(span)[f"gen_ai.{direction}.messages"]
                    content = json.loads(encoded)[0]["parts"][0]["content"]
                    self.assertLessEqual(len(encoded.encode()), 128 * 1024)
                    self.assertIn("truncated", content)
                    self.assertTrue(content.startswith("start"))
                    self.assertTrue(content.endswith("end"))

    def test_large_mixed_message_keeps_part_types_and_tool_id(self):
        text = "x" * (70 * 1024)
        encoded = messages([{"role": "assistant", "content": [
            {"type": "text", "text": text},
            {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"path": "a.txt"}},
            {"type": "text", "text": text},
        ]}])
        parts = json.loads(encoded)[0]["parts"]
        self.assertLessEqual(len(encoded.encode()), 128 * 1024)
        self.assertEqual([part["type"] for part in parts], ["text", "tool_call", "text"])
        self.assertEqual(parts[1], {"type": "tool_call", "id": "toolu_1", "name": "Read",
                                    "arguments": {"path": "a.txt"}})
        for part in (parts[0], parts[2]):
            self.assertIn("truncated", part["content"])

    def test_large_structured_tool_response_keeps_its_shape_and_id(self):
        response = {"rows": [{"value": "é" * (75 * 1024), "count": 1}]}
        encoded = messages([{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": response},
        ]}])
        message, = json.loads(encoded)
        part, = message["parts"]
        self.assertLessEqual(len(encoded.encode()), 128 * 1024)
        self.assertEqual(message["role"], "tool")
        self.assertEqual(part["type"], "tool_call_response")
        self.assertEqual(part["id"], "toolu_1")
        row, = part["response"]["rows"]
        self.assertEqual(row["count"], 1)
        self.assertIn("truncated", row["value"])

    def test_oversized_message_structure_falls_back_to_a_valid_message(self):
        encoded = messages([{"role": "assistant", "content": [{"type": "text", "text": ""}] * 4096}])
        self.assertLessEqual(len(encoded.encode()), 128 * 1024)
        self.assertEqual(json.loads(encoded), [{"role": "assistant", "parts": [
            {"type": "text", "content": "[... truncated ...]"}]}])

    def synthetic_turn(self, content, **fields):
        record = line("assistant", 7, uuid="a7", message={
            "id": "synthetic-1", "model": "<synthetic>", "content": content, "stop_reason": "stop_sequence"},
            **fields)
        self.path.write_text("\n".join(SESSION[:7] + [record]) + "\n")
        turn = turns(read_lines(str(self.path)))[0]
        return turn, turn_spans("s1", turn)

    def test_a_synthetic_record_that_is_not_an_api_error_leaves_the_turn_ok(self):
        for content, fields in (([], {}), ([{"type": "text", "text": "No response requested."}], {}),
                                ([{"type": "text", "text": "No response requested."}], {"isApiErrorMessage": False})):
            turn, spans = self.synthetic_turn(content, **fields)
            self.assertIsNone(turn.error)
            self.assertTrue(turn.settled)
            self.assertEqual([call.message_id for call in turn.calls], ["msg_1", "msg_2"])
            self.assertEqual([span["status"] for span in spans], [{"code": 1}] * 4)
            self.assertIn("One file.", attributes(spans[0])["gen_ai.output.messages"])

    def test_a_synthetic_api_error_record_fails_the_turn_with_its_text(self):
        turn, spans = self.synthetic_turn([{"type": "text", "text": "API Error: Connection error."}],
                                          isApiErrorMessage=True)
        self.assertEqual(spans[0]["status"], {"code": 2, "message": "API Error: Connection error."})
        self.assertEqual([call.message_id for call in turn.calls], ["msg_1", "msg_2"])
        _, spans = self.synthetic_turn([], isApiErrorMessage=True)
        self.assertEqual(spans[0]["status"], {"code": 2, "message": "The request failed."})

    def test_a_partial_last_line_is_ignored(self):
        self.path.write_text("\n".join(SESSION[:3]) + "\n" + SESSION[3][:40])
        self.assertEqual(turns(read_lines(str(self.path)))[0].tools, [])


class Delivery(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "session.jsonl"
        self.received = received = []
        self.status = status = [200]
        self.headers = headers = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if status[0] == 200:
                    received.append((self.path, self.headers["Authorization"], body))
                    headers.append(self.headers)
                self.send_response(status[0])
                self.end_headers()

            def log_message(self, *_):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.directory.cleanup()

    def export(self, event="Stop", **extra):
        env = {**{key: value for key, value in os.environ.items() if not key.startswith("CLAUDE_CODE_")}, "CLAUDE_PLUGIN_DATA": self.directory.name + "/state", **extra, "PYTHONPATH": str(ROOT),
               "CLAUDE_PLUGIN_OPTION_LENS_URL": f"http://127.0.0.1:{self.server.server_port}",
               "CLAUDE_PLUGIN_OPTION_LENS_KEY": "sk-test"}
        payload = {"session_id": "s1", "transcript_path": str(self.path), "hook_event_name": event}
        subprocess.run([sys.executable, "-m", "lens_claude_code", "export"], input=json.dumps(payload).encode(),
                       env=env, check=True, timeout=60)

    def names(self):
        return [span["name"] for _, _, body in self.received
                for span in body["resourceSpans"][0]["scopeSpans"][0]["spans"]]

    def test_each_turn_is_sent_once_with_the_key(self):
        self.path.write_text("\n".join(SESSION[:7]) + "\n")
        self.export()
        self.export()
        self.assertEqual(len(self.received), 1)
        self.assertEqual(self.received[0][:2], ("/v1/traces", "Bearer sk-test"))
        self.assertEqual(len(self.names()), 4)

    def test_extra_headers_are_sent_and_cannot_replace_the_key(self):
        self.path.write_text("\n".join(SESSION[:7]) + "\n")
        self.export(CLAUDE_PLUGIN_OPTION_LENS_HEADERS="x-gateway-access=open%2Csesame, X-Team = platform,Authorization=Bearer other,bad name=1,novalue")
        sent = self.headers[0]
        self.assertEqual(sent["x-gateway-access"], "open,sesame")
        self.assertEqual(sent["X-Team"], "platform")
        self.assertEqual(sent["Authorization"], "Bearer sk-test")
        self.assertNotIn("novalue", sent)

    def test_extra_headers_fall_back_to_the_environment_variable(self):
        self.path.write_text("\n".join(SESSION[:7]) + "\n")
        self.export(LENS_HEADERS="x-gateway-access=from-env")
        self.assertEqual(self.headers[0]["x-gateway-access"], "from-env")

    def test_an_extra_header_value_is_redacted_from_the_trace(self):
        self.path.write_text("\n".join(SESSION[:7]).replace("list files", "list files header-secret-value") + "\n")
        self.export(CLAUDE_PLUGIN_OPTION_LENS_HEADERS="x-gateway-access=header-secret-value")
        self.assertEqual(self.headers[0]["x-gateway-access"], "header-secret-value")
        sent = json.dumps(self.received[0][2])
        self.assertNotIn("header-secret-value", sent)
        self.assertIn("list files [redacted]", sent)

    def test_a_short_extra_header_value_leaves_the_trace_as_it_is(self):
        self.path.write_text("\n".join(SESSION[:7]) + "\n")
        self.export()
        self.export(CLAUDE_PLUGIN_DATA=self.directory.name + "/other", CLAUDE_PLUGIN_OPTION_LENS_HEADERS="x-flag=true,x-part=name,x-count=1,x-model=claude")
        self.assertEqual(self.received[0][2], self.received[1][2])

    def test_nothing_is_sent_while_native_trace_export_is_on(self):
        self.path.write_text("\n".join(SESSION[:7]) + "\n")
        self.export(CLAUDE_CODE_ENABLE_TELEMETRY="1", CLAUDE_CODE_ENHANCED_TELEMETRY_BETA="1")
        self.assertEqual(self.received, [])
        self.export()
        self.assertEqual(len(self.names()), 4)

    def test_a_rejected_turn_is_sent_again_on_the_next_hook(self):
        self.path.write_text("\n".join(SESSION[:7]) + "\n")
        self.status[0] = 500
        self.export()
        self.assertIn("HTTP 500", (Path(self.directory.name) / "state" / "last_error.txt").read_text())
        self.status[0] = 200
        self.export()
        self.assertEqual(len(self.names()), 4)
        self.assertFalse((Path(self.directory.name) / "state" / "last_error.txt").exists())


if __name__ == "__main__":
    unittest.main()
