"""Structured Agent Bench session runner for OpenHands."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from openhands.agent_bench.tools import register_agent_bench_tools, tool_specs


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_instruction(args: argparse.Namespace) -> str:
    if args.instruction_file:
        if args.instruction_file == "-":
            return sys.stdin.read()
        return Path(args.instruction_file).read_text(encoding="utf-8")
    return args.instruction or ""


def jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): jsonable(inner) for key, inner in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(item) for item in value]
    if hasattr(value, "model_dump"):
        try:
            return jsonable(value.model_dump(mode="json", exclude_none=True))
        except Exception:
            pass
    if hasattr(value, "value"):
        return jsonable(value.value)
    return str(value)


def write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def set_positive_env(name: str, value: int | None) -> None:
    if value is not None:
        os.environ[name] = str(value)


class EventRecorder:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("", encoding="utf-8")
        self.event_count = 0
        self.tool_event_count = 0
        self.error_code: str | None = None
        self.error_detail: str | None = None

    def __call__(self, event: object) -> None:
        self.event_count += 1
        name = event.__class__.__name__
        payload: dict[str, object] = {
            "event_class": name,
            "recorded_at": utc_now(),
            "event": jsonable(event),
        }
        tool_name = getattr(event, "tool_name", None)
        if tool_name:
            self.tool_event_count += 1
            payload["tool_name"] = str(tool_name)
        code = getattr(event, "code", None)
        detail = getattr(event, "detail", None)
        if code:
            self.error_code = str(code)
            self.error_detail = str(detail or "")
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n")


def litellm_model_name(model: str, provider: str) -> str:
    model = model.strip()
    provider = provider.strip()
    if "/" in model or not provider or provider == "custom":
        return model
    return f"{provider}/{model}"


def status_from_execution(*, execution_status: object, final_response: str, error_code: str | None) -> tuple[str, str | None]:
    raw = getattr(execution_status, "value", execution_status)
    state = str(raw)
    if state.endswith("finished") or state == "finished":
        return ("completed", None) if final_response.strip() else ("incomplete", "finished without final response")
    if error_code == "MaxIterationsReached":
        return "incomplete", "MaxIterationsReached"
    if state.endswith("stuck") or state.endswith("paused") or state.endswith("running") or state.endswith("idle"):
        return "incomplete", state
    return "failed", error_code or state


def llm_metrics(llm: object) -> dict[str, object]:
    metrics = getattr(llm, "metrics", None)
    if metrics is None or not hasattr(metrics, "get"):
        return {}
    try:
        data = metrics.get()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def token_totals(metrics: dict[str, object]) -> dict[str, int]:
    usage = metrics.get("accumulated_token_usage")
    if not isinstance(usage, dict):
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "input_tokens": prompt_tokens,
        "output_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }


def run_agent_bench_session(args: argparse.Namespace) -> int:
    os.environ.setdefault("ALLOW_SHORT_CONTEXT_WINDOWS", "1")
    os.environ["TERMINAL_ENV"] = "agent_bench"
    os.environ["TERMINAL_CWD"] = (
        os.getenv("AGENT_BENCH_SANDBOX_WORKDIR")
        or os.getenv("AGENT_BENCH_SANDBOX_WORKSPACE_DIR")
        or os.getenv("AGENT_BENCH_SANDBOX_AGENT_WORKSPACE_DIR")
        or "/workspace"
    )
    os.environ["AGENT_BENCH_OPENHANDS_SESSION_ID"] = args.session_id
    set_positive_env("AGENT_BENCH_TOOL_TIMEOUT_SECONDS", args.tool_timeout)
    set_positive_env("AGENT_BENCH_FILE_TOOL_TIMEOUT_SECONDS", args.file_tool_timeout)

    instruction = read_instruction(args).strip()
    artifacts_dir = Path(args.artifacts_dir).expanduser()
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    events_path = artifacts_dir / "events.jsonl"
    recorder = EventRecorder(events_path)
    started_at = utc_now()
    started_monotonic = time.monotonic()

    status = "failed"
    failure_reason: str | None = None
    final_response = ""
    metrics_data: dict[str, object] = {}
    result_payload: dict[str, object] = {}

    try:
        from openhands.sdk import Agent, LLM, LocalConversation
        from openhands.sdk.conversation import get_agent_final_response

        register_agent_bench_tools()
        model_name = litellm_model_name(args.model, args.provider)
        llm = LLM(
            model=model_name,
            base_url=args.base_url,
            api_key=args.api_key,
            timeout=args.llm_timeout,
            temperature=args.temperature,
        )
        agent = Agent(
            llm=llm,
            tools=tool_specs(args.toolsets),
            system_prompt_kwargs={"cli_mode": True},
        )
        conversation = LocalConversation(
            agent=agent,
            workspace=os.environ["TERMINAL_CWD"],
            callbacks=[recorder],
            max_iteration_per_run=args.max_iterations,
            visualizer=None,
            persistence_dir=str(artifacts_dir / "state"),
            conversation_id=uuid.uuid5(uuid.NAMESPACE_URL, f"agent-bench-openhands:{args.session_id}"),
        )
        try:
            conversation.send_message(instruction)
            conversation.run()
            final_response = get_agent_final_response(conversation.state.events)
            metrics_data = llm_metrics(llm)
            status, failure_reason = status_from_execution(
                execution_status=conversation.state.execution_status,
                final_response=final_response,
                error_code=recorder.error_code,
            )
            result_payload = {
                "execution_status": jsonable(conversation.state.execution_status),
                "error_code": recorder.error_code,
                "error_detail": recorder.error_detail,
                "event_count": recorder.event_count,
                "tool_event_count": recorder.tool_event_count,
            }
        finally:
            conversation.close()
    except Exception as exc:  # noqa: BLE001 - runner must still emit artifacts
        failure_reason = f"{type(exc).__name__}: {exc}"
        status = "failed"
        result_payload = {"exception_type": type(exc).__name__, "exception": str(exc)}

    finished_at = utc_now()
    duration_seconds = round(time.monotonic() - started_monotonic, 6)
    final_response_path = artifacts_dir / "final_response.md"
    if final_response.strip():
        final_response_path.write_text(final_response.rstrip() + "\n", encoding="utf-8")
    elif final_response_path.exists():
        final_response_path.unlink()

    tokens = token_totals(metrics_data)
    response_path = artifacts_dir / "openhands_response.json"
    metrics_path = artifacts_dir / "metrics.json"
    metrics = {
        "session_key": args.session_id,
        "external_session_id": args.session_id,
        "status": status,
        "failure_reason": failure_reason,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": duration_seconds,
        "api_calls": len(metrics_data.get("token_usages", [])) if isinstance(metrics_data.get("token_usages"), list) else 0,
        "tool_event_count": recorder.tool_event_count,
        "event_count": recorder.event_count,
        "model": litellm_model_name(args.model, args.provider),
        "provider": args.provider,
        "base_url": args.base_url,
        "limits": {
            "max_iterations": args.max_iterations,
            "llm_timeout_seconds": args.llm_timeout,
            "tool_timeout_seconds": args.tool_timeout,
            "file_tool_timeout_seconds": args.file_tool_timeout,
            "context_length": args.context_length,
            "max_output_tokens": args.max_output_tokens,
        },
        "llm_metrics": metrics_data,
        **tokens,
    }
    artifacts = {
        "metrics_path": str(metrics_path),
        "events_path": str(events_path),
        "final_response_path": str(final_response_path) if final_response.strip() else None,
    }
    write_json(metrics_path, metrics)
    write_json(
        response_path,
        {
            "status": status,
            "failure_reason": failure_reason,
            "external_session_id": args.session_id,
            "final_response_present": bool(final_response.strip()),
            "result": jsonable(result_payload),
            "artifacts": artifacts,
        },
    )
    summary = {
        "status": status,
        "failure_reason": failure_reason,
        "response_json_path": str(response_path),
        "final_response_path": str(final_response_path) if final_response.strip() else None,
        "metrics_path": str(metrics_path),
        "events_path": str(events_path),
    }
    print(json.dumps(summary, sort_keys=True), flush=True)
    return 0 if status == "completed" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run one OpenHands Agent Bench session.")
    parser.add_argument("--instruction-file", help="Instruction file path, or '-' to read stdin.")
    parser.add_argument("--instruction", help="Instruction text when --instruction-file is not used.")
    parser.add_argument("--artifacts-dir", required=True, help="Directory where session artifacts are written.")
    parser.add_argument("--session-id", required=True, help="External Agent Bench session id.")
    parser.add_argument("--model", required=True, help="Model name served by the Agent Bench model server.")
    parser.add_argument("--base-url", required=True, help="OpenAI-compatible base URL.")
    parser.add_argument("--api-key", default="agent-bench-local-no-auth", help="API key passed to the serving endpoint.")
    parser.add_argument("--provider", default="openai", help="LiteLLM provider prefix.")
    parser.add_argument("--toolsets", default="terminal,file_editor,task_tracker", help="Comma-separated tools to enable.")
    parser.add_argument("--max-iterations", type=int, default=90, help="Maximum agent iterations.")
    parser.add_argument("--llm-timeout", type=int, default=300, help="LLM request timeout in seconds.")
    parser.add_argument("--tool-timeout", type=int, default=None, help="Default Agent Bench tool timeout in seconds.")
    parser.add_argument("--file-tool-timeout", type=int, default=None, help="Default Agent Bench file-tool timeout in seconds.")
    parser.add_argument("--context-length", type=int, default=None, help="Model context window hint in tokens.")
    parser.add_argument("--max-output-tokens", type=int, default=None, help="Maximum model output tokens hint.")
    parser.add_argument("--temperature", type=float, default=None, help="Optional sampling temperature.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.instruction_file and not args.instruction:
        parser.error("one of --instruction-file or --instruction is required")
    for name in ("max_iterations", "llm_timeout", "tool_timeout", "file_tool_timeout", "context_length", "max_output_tokens"):
        value = getattr(args, name)
        if value is not None and value <= 0:
            parser.error(f"--{name.replace('_', '-')} must be a positive integer")
    return run_agent_bench_session(args)


if __name__ == "__main__":
    raise SystemExit(main())
