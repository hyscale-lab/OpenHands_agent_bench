from __future__ import annotations

import base64
import json
import os
import uuid
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse, urlunparse


class AgentBenchBridgeError(RuntimeError):
    """Raised when the Agent Bench exec bridge rejects or fails a request."""


@dataclass(frozen=True)
class BridgeExecResult:
    exit_code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False

    @property
    def combined_text(self) -> str:
        return (self.stdout + self.stderr).decode("utf-8", errors="replace")


def bridge_endpoint(raw: str | None = None) -> str:
    value = (raw or os.getenv("AGENT_BENCH_TOOL_BRIDGE_ENDPOINT") or "").strip()
    if not value:
        raise AgentBenchBridgeError("AGENT_BENCH_TOOL_BRIDGE_ENDPOINT is required")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise AgentBenchBridgeError(f"invalid AGENT_BENCH_TOOL_BRIDGE_ENDPOINT: {value!r}")
    if parsed.path.endswith("/v1/exec"):
        return urlunparse(parsed)
    return value.rstrip("/") + "/v1/exec"


def default_cwd() -> str:
    return (
        os.getenv("AGENT_BENCH_SANDBOX_WORKDIR")
        or os.getenv("AGENT_BENCH_SANDBOX_WORKSPACE_DIR")
        or os.getenv("AGENT_BENCH_SANDBOX_AGENT_WORKSPACE_DIR")
        or os.getenv("TERMINAL_CWD")
        or "/workspace"
    )


def decode_b64(value: str | None) -> bytes:
    if not value:
        return b""
    try:
        return base64.b64decode(value.encode("ascii"))
    except Exception as exc:  # noqa: BLE001 - protocol error should be explicit
        raise AgentBenchBridgeError(f"invalid base64 in bridge response: {exc}") from exc


def env_positive_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def default_tool_timeout_seconds() -> float:
    return env_positive_float("AGENT_BENCH_TOOL_TIMEOUT_SECONDS", 120.0)


def default_file_tool_timeout_seconds() -> float:
    return env_positive_float("AGENT_BENCH_FILE_TOOL_TIMEOUT_SECONDS", 30.0)


class BridgeClient:
    def __init__(
        self,
        *,
        endpoint: str | None = None,
        session_id: str | None = None,
        cwd: str | None = None,
        request_prefix: str = "openhands",
    ) -> None:
        self.endpoint = bridge_endpoint(endpoint)
        self.session_id = session_id or os.getenv("AGENT_BENCH_OPENHANDS_SESSION_ID") or os.getenv("AGENT_BENCH_SESSION_ID") or uuid.uuid4().hex
        self.cwd = cwd or default_cwd()
        self.request_prefix = request_prefix

    def exec_argv(
        self,
        argv: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        stdin: str | bytes | None = None,
        timeout_seconds: float | None = None,
        request_id: str | None = None,
    ) -> BridgeExecResult:
        if not argv or not argv[0]:
            raise AgentBenchBridgeError("argv must be a non-empty string array")
        stdin_bytes: bytes
        if stdin is None:
            stdin_bytes = b""
        elif isinstance(stdin, bytes):
            stdin_bytes = stdin
        else:
            stdin_bytes = stdin.encode("utf-8")
        timeout_ms = max(1, int((timeout_seconds or default_tool_timeout_seconds()) * 1000))
        payload: dict[str, Any] = {
            "type": "exec",
            "id": request_id or f"{self.request_prefix}-{uuid.uuid4().hex}",
            "cwd": cwd or self.cwd,
            "argv": argv,
            "env": self.bridge_env(env),
            "stdin_b64": base64.b64encode(stdin_bytes).decode("ascii") if stdin_bytes else None,
            "timeout_ms": timeout_ms,
        }
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"content-type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=max(1.0, timeout_ms / 1000 + 5.0)) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise AgentBenchBridgeError(f"Agent Bench bridge HTTP {exc.code}: {detail}") from exc
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            raise AgentBenchBridgeError(f"Agent Bench bridge request failed: {exc}") from exc

        if body.get("type") != "exec_result":
            raise AgentBenchBridgeError(f"unexpected bridge response type: {body.get('type')!r}")
        exit_code = int(body.get("exit_code", 1))
        timed_out = bool(body.get("timed_out"))
        if timed_out and exit_code == 0:
            exit_code = 124
        return BridgeExecResult(
            exit_code=exit_code,
            stdout=decode_b64(body.get("stdout_b64")),
            stderr=decode_b64(body.get("stderr_b64")),
            timed_out=timed_out,
        )

    def bridge_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {str(key): str(value) for key, value in (extra or {}).items()}
        env.update(
            {
                "AGENT_BENCH_OPENHANDS_SANDBOX_BACKEND": "agent_bench",
                "AGENT_BENCH_OPENHANDS_SESSION_ID": self.session_id,
                "AGENT_BENCH_OPENHANDS_TOOL_OPERATION": "exec",
            }
        )
        return env
