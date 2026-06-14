from __future__ import annotations

import base64
import importlib
import json
import os
import sys
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import patch

from openhands.agent_bench.tool_bridge import BridgeClient, bridge_endpoint


class CaptureHandler(BaseHTTPRequestHandler):
    payloads: list[dict[str, Any]] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or "0")
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        self.__class__.payloads.append(payload)
        body = json.dumps(
            {
                "type": "exec_result",
                "id": payload["id"],
                "exit_code": 0,
                "stdout_b64": base64.b64encode(b"ok").decode("ascii"),
                "stderr_b64": "",
                "timed_out": False,
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: object) -> None:
        return


class ToolBridgeTest(unittest.TestCase):
    def test_bridge_endpoint_appends_exec_path(self) -> None:
        self.assertEqual(bridge_endpoint("http://127.0.0.1:19010"), "http://127.0.0.1:19010/v1/exec")
        self.assertEqual(bridge_endpoint("http://127.0.0.1:19010/v1/exec"), "http://127.0.0.1:19010/v1/exec")

    def test_exec_argv_posts_agent_bench_payload(self) -> None:
        CaptureHandler.payloads = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), CaptureHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/v1/exec"
            client = BridgeClient(endpoint=endpoint, session_id="session-one", cwd="/app")
            result = client.exec_argv(["bash", "-lc", "echo hi"], stdin="input", timeout_seconds=3)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(result.combined_text, "ok")
        payload = CaptureHandler.payloads[0]
        self.assertEqual(payload["type"], "exec")
        self.assertEqual(payload["cwd"], "/app")
        self.assertEqual(payload["argv"], ["bash", "-lc", "echo hi"])
        self.assertEqual(payload["timeout_ms"], 3000)
        self.assertEqual(base64.b64decode(payload["stdin_b64"]), b"input")
        self.assertEqual(payload["env"]["AGENT_BENCH_OPENHANDS_SESSION_ID"], "session-one")
        self.assertEqual(payload["env"]["AGENT_BENCH_OPENHANDS_SANDBOX_BACKEND"], "agent_bench")

    def test_agent_bench_tool_executors_subclass_sdk_tool_executor(self) -> None:
        class FakeToolExecutor:
            pass

        previous_sdk = sys.modules.get("openhands.sdk")
        previous_sdk_tool = sys.modules.get("openhands.sdk.tool")
        previous_tools = sys.modules.pop("openhands.agent_bench.tools", None)
        sdk_module = types.ModuleType("openhands.sdk")
        sdk_tool_module = types.ModuleType("openhands.sdk.tool")
        sdk_tool_module.ToolExecutor = FakeToolExecutor
        try:
            sys.modules["openhands.sdk"] = sdk_module
            sys.modules["openhands.sdk.tool"] = sdk_tool_module
            tools = importlib.import_module("openhands.agent_bench.tools")
            with patch.dict(os.environ, {"AGENT_BENCH_TOOL_BRIDGE_ENDPOINT": "http://127.0.0.1:19010/v1/exec"}):
                terminal = tools.AgentBenchTerminalExecutor(cwd="/app", session_id="session-one")
                file_editor = tools.AgentBenchFileEditorExecutor(cwd="/app", session_id="session-one")

            self.assertIsInstance(terminal, FakeToolExecutor)
            self.assertIsInstance(file_editor, FakeToolExecutor)
        finally:
            sys.modules.pop("openhands.agent_bench.tools", None)
            if previous_tools is not None:
                sys.modules["openhands.agent_bench.tools"] = previous_tools
            if previous_sdk is None:
                sys.modules.pop("openhands.sdk", None)
            else:
                sys.modules["openhands.sdk"] = previous_sdk
            if previous_sdk_tool is None:
                sys.modules.pop("openhands.sdk.tool", None)
            else:
                sys.modules["openhands.sdk.tool"] = previous_sdk_tool


if __name__ == "__main__":
    unittest.main()
