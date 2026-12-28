"""Offline tests. No real account, Codex installation or network required."""

import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

import requests

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "codex_model_check.pyw"
app = runpy.run_path(str(SCRIPT))
MODEL = "gpt-test"
EFFORT = "high"
SECRET = "mock-value-do-not-report"


def event(stage, model=MODEL, effort=EFFORT):
    fields = {"model": model, "reasoning": {"effort": effort}}
    packet = {"type": "response." + stage, "response": fields}
    return b"data: " + json.dumps(packet).encode()


def frames(*events):
    for entry in events:
        yield entry
        yield b""


START = event("created")
END = event("completed")


class ModelResponseTests(unittest.TestCase):
    def check(self, *parts):
        data = {"http": 200}
        app["capture_stream"](frames(*parts), data)
        return app["comparison"](MODEL, EFFORT, data)[0]

    def test_match_requires_both_stages(self):
        self.assertEqual(self.check(START, END), "match")
        self.assertEqual(self.check(START), "warn")
        self.assertEqual(self.check(END), "warn")

    def test_model_change_at_start(self):
        self.assertEqual(self.check(event("created", "gpt-other"), END), "diff")

    def test_model_change_at_completion(self):
        self.assertEqual(self.check(START, event("completed", "gpt-other")), "diff")

    def test_effort_change(self):
        self.assertEqual(self.check(START, event("completed", effort="low")), "diff")

    def test_missing_fields_not_treated_as_match(self):
        self.assertEqual(self.check(START, event("completed", effort=None)), "warn")
        self.assertEqual(self.check(event("created", model=None), END), "warn")

    def test_truncation_or_error(self):
        for part in (
            b"data: {",
            b"data: [DONE]",
            event("failed"),
            event("incomplete"),
            b'data: {"type":"error"}',
        ):
            with self.subTest(part=part):
                self.assertEqual(self.check(START, part), "warn")

    def test_multiline_json_and_no_final_blank_line(self):
        data = {}
        parts = [
            b": keepalive",
            b"",
            b'data: {"type":"response.created",',
            b'data: "response":{"model":"gpt-test","reasoning":{"effort":"high"}}}',
            b"",
            END,
        ]
        app["capture_stream"](parts, data)
        self.assertEqual(data, {"start": (MODEL, EFFORT), "end": (MODEL, EFFORT)})

    def test_content_and_identifiers_are_ignored(self):
        private = b'data: {"type":"response.output_text.delta","delta":"private data"}'
        data = {}
        app["capture_stream"](frames(START, private, END), data)
        self.assertEqual(set(data), {"start", "end"})
        self.assertNotIn("private data", repr(data))

    def test_read_limit(self):
        self.assertEqual(self.check(START, b"x" * (512 * 1024), END), "warn")


class RequestTests(unittest.TestCase):
    def simulate(self, status=200, error=None):
        doc = json.dumps({"tokens": {"access_token": SECRET, "account_id": SECRET}})
        client = MagicMock()
        client.__enter__.return_value = client
        response = client.post.return_value.__enter__.return_value
        response.status_code = status
        response.iter_lines.return_value = frames(START, END)
        client.post.side_effect = error
        with (
            patch.object(Path, "open", mock_open(read_data=doc)),
            patch.object(requests, "Session", return_value=client),
            patch.object(requests.utils, "get_environ_proxies", return_value={}),
        ):
            result = app["probe_model"](MODEL, EFFORT)
        self.assertNotIn(SECRET, repr(result))
        client.post.assert_called_once()
        return result, client.post.call_args

    def test_request_limits(self):
        data, call = self.simulate()
        self.assertEqual(data["end"], (MODEL, EFFORT))
        self.assertEqual(call.args[0], "https://chatgpt.com/backend-api/codex/responses")
        self.assertIs(call.kwargs["verify"], True)
        self.assertIs(call.kwargs["allow_redirects"], False)
        body = call.kwargs["json"]
        self.assertIs(body["store"], False)
        self.assertEqual(body["tools"], [])
        self.assertEqual(len(body["input"]), 1)
        self.assertNotIn(SECRET, str(body))

    def test_server_errors(self):
        for status in (302, 400, 401, 403, 404, 429, 503):
            with self.subTest(status=status):
                result, _ = self.simulate(status=status)
                self.assertEqual(result["http"], status)
                self.assertIn("problem", result)
                self.assertNotIn("end", result)

    def test_network_exceptions_are_sanitized_without_replay(self):
        for cls in (
            requests.ReadTimeout,
            requests.exceptions.ProxyError,
            requests.exceptions.SSLError,
            requests.ConnectionError,
        ):
            with self.subTest(error=cls):
                data, _ = self.simulate(error=cls(SECRET))
                self.assertIn("problem", data)

    def test_no_login_means_no_request(self):
        with (
            patch.object(Path, "open", side_effect=FileNotFoundError),
            patch.object(requests, "Session", side_effect=AssertionError),
        ):
            self.assertIn("problem", app["probe_model"](MODEL, EFFORT))


class NoticeTests(unittest.TestCase):
    def setUp(self):
        self.rows = []
        self.signals = app["Signals"](lambda k, v: self.rows.append((k, v)))
        self.signals.tid = "thread"
        self.signals.turn = "turn"

    def test_filter_foreign_events(self):
        self.signals.notice("model/rerouted", {"threadId": "other"})
        self.signals.notice("model/verification", {"turnId": "other"})
        self.assertFalse(self.rows)

    def test_reroute(self):
        self.signals.notice("model/rerouted", {"fromModel": MODEL, "toModel": "gpt-other"})
        self.assertEqual(self.signals.counts["reroute"], 1)
        self.assertIn("gpt-other", self.rows[0][1])

    def test_extra_verification(self):
        self.signals.notice("model/verification", {})
        self.assertEqual(self.signals.counts["verify"], 1)

    def test_network_fallback_is_not_a_model_change(self):
        self.signals.notice("warning", {"message": "falling back to HTTP"})
        self.assertEqual(self.signals.counts["reroute"], 0)
        self.assertEqual(len(self.signals.warnings), 1)

    def test_incomplete_session_does_not_imply_success(self):
        with self.assertRaises(app["CheckError"]):
            self.signals.finish()


class CommandTests(unittest.TestCase):
    def test_local_uses_config_in_isolated_home(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "config.toml"
            config.write_text('model="gpt-test"\nmodel_reasoning_effort="high"\n', encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", str(SCRIPT), "--local"],
                env={**os.environ, "CODEX_HOME": temp},
                stdout=subprocess.PIPE,
                timeout=10,
                check=True,
            )
            data = json.loads(result.stdout)
            self.assertEqual((data["model"], data["effort"]), (MODEL, EFFORT))

    def test_profile_settings(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"CODEX_HOME": temp}):
            path = Path(temp) / "config.toml"
            path.write_text(
                'profile="demo"\n[profiles.demo]\nmodel="gpt-test"\nmodel_reasoning_effort="high"\n',
                encoding="utf-8",
            )
            self.assertEqual(app["pick_settings"]()[1:3], (MODEL, EFFORT))

    def test_model_exit_codes(self):
        selected = ({MODEL: ([EFFORT], "high")}, MODEL, EFFORT, "test")
        for code, kind, end in ((0, "match", MODEL), (1, "diff", "gpt-other"), (2, "warn", None)):
            result = {"http": 200, "start": (MODEL, EFFORT)}
            if end:
                result["end"] = (end, EFFORT)
            with (
                self.subTest(code=code),
                redirect_stdout(io.StringIO()) as out,
                patch.dict(
                    app["cli"].__globals__,
                    {"pick_settings": lambda: selected, "single_probe": lambda m, e: result},
                ),
            ):
                self.assertEqual(app["cli"](["--model"]), code)
                self.assertEqual(json.loads(out.getvalue())["summary"][0], kind)

    def test_invalid_combination_is_rejected_before_request(self):
        from contextlib import redirect_stderr

        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            app["cli"](["--local", "--model"])
        self.assertEqual(cm.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
