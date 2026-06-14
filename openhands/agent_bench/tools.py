from __future__ import annotations

import json
import os
import re
from typing import TYPE_CHECKING

from openhands.agent_bench.tool_bridge import AgentBenchBridgeError, BridgeClient

if TYPE_CHECKING:
    from openhands.sdk.conversation import LocalConversation

try:
    from openhands.sdk.tool import ToolExecutor
except ImportError:  # pragma: no cover - SDK is present in the runtime image.
    class ToolExecutor:  # type: ignore[no-redef]
        pass


CWD_MARKER = "__AGENT_BENCH_OPENHANDS_CWD__="


class AgentBenchTerminalExecutor(ToolExecutor):
    is_pooled = False

    def __init__(self, *, cwd: str | None = None, session_id: str | None = None) -> None:
        self.client = BridgeClient(cwd=cwd, session_id=session_id)
        self._cwd = self.client.cwd

    @property
    def working_dir(self) -> str:
        return self._cwd

    def __call__(self, action, conversation: "LocalConversation | None" = None):  # noqa: ARG002
        from openhands.tools.terminal.definition import TerminalObservation
        from openhands.tools.terminal.metadata import CmdOutputMetadata

        if action.reset:
            self._cwd = self.client.cwd = os.getenv("AGENT_BENCH_SANDBOX_WORKDIR") or os.getenv("TERMINAL_CWD") or self.client.cwd
        if action.is_input:
            return TerminalObservation.from_text(
                text="Interactive terminal input is not supported by the Agent Bench bridge yet.",
                command=action.command,
                exit_code=2,
                timeout=False,
                is_error=True,
                metadata=CmdOutputMetadata(exit_code=2, working_dir=self._cwd),
            )
        command = str(action.command or "")
        wrapped = self._wrap_command(command)
        try:
            result = self.client.exec_argv(
                [os.getenv("AGENT_BENCH_SANDBOX_BASH", "bash"), "-lc", wrapped],
                cwd=self._cwd,
                timeout_seconds=float(action.timeout or 120),
            )
            output, next_cwd = self._split_cwd_marker(result.combined_text)
            if next_cwd:
                self._cwd = self.client.cwd = next_cwd
            return TerminalObservation.from_text(
                text=output,
                command=command,
                exit_code=result.exit_code,
                timeout=result.timed_out,
                is_error=result.exit_code != 0,
                metadata=CmdOutputMetadata(exit_code=result.exit_code, working_dir=self._cwd),
            )
        except AgentBenchBridgeError as exc:
            return TerminalObservation.from_text(
                text=str(exc),
                command=command,
                exit_code=1,
                timeout=False,
                is_error=True,
                metadata=CmdOutputMetadata(exit_code=1, working_dir=self._cwd),
            )

    @staticmethod
    def _wrap_command(command: str) -> str:
        return "\n".join(
            [
                command,
                "__agent_bench_rc=$?",
                f'printf "\\n{CWD_MARKER}%s\\n" "$PWD"',
                "exit $__agent_bench_rc",
            ]
        )

    @staticmethod
    def _split_cwd_marker(text: str) -> tuple[str, str | None]:
        marker_index = text.rfind(CWD_MARKER)
        if marker_index < 0:
            return text, None
        before = text[:marker_index]
        after = text[marker_index + len(CWD_MARKER) :]
        cwd = after.splitlines()[0].strip() if after.splitlines() else ""
        return before.rstrip("\n"), cwd or None

    def close(self) -> None:
        return None


EDITOR_SCRIPT = r"""
import json
import os
from pathlib import Path

payload = json.loads(input())
command = payload["command"]
path = Path(payload["path"])

def result(**values):
    print(json.dumps(values, ensure_ascii=False))

def read_text(target):
    return target.read_text(encoding="utf-8", errors="replace")

def write_text(target, text):
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")

try:
    if command == "view":
        if path.is_dir():
            root = path
            lines = []
            for current, dirs, files in os.walk(root):
                current_path = Path(current)
                depth = len(current_path.relative_to(root).parts)
                if depth >= 2:
                    dirs[:] = []
                dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                files = sorted(f for f in files if not f.startswith("."))
                indent = "  " * depth
                if current_path == root:
                    lines.append(str(root) + "/")
                else:
                    lines.append(f"{indent}{current_path.name}/")
                for name in files:
                    lines.append(f"{indent}  {name}")
            result(text="\n".join(lines), command=command, path=str(path), prev_exist=True)
        else:
            content = read_text(path)
            view_range = payload.get("view_range")
            lines = content.splitlines()
            start = 1
            end = len(lines)
            if isinstance(view_range, list) and len(view_range) == 2:
                start = max(1, int(view_range[0]))
                end = len(lines) if int(view_range[1]) == -1 else max(start, int(view_range[1]))
            rendered = [f"{index:6}\t{line}" for index, line in enumerate(lines[start - 1:end], start=start)]
            result(text="\n".join(rendered), command=command, path=str(path), prev_exist=True, old_content=content, new_content=content)
    elif command == "create":
        if path.exists():
            raise RuntimeError(f"File already exists: {path}")
        new_content = payload.get("file_text") or ""
        write_text(path, new_content)
        result(text=f"Created file: {path}", command=command, path=str(path), prev_exist=False, old_content=None, new_content=new_content)
    elif command == "str_replace":
        old = payload.get("old_str")
        if old is None:
            raise RuntimeError("old_str is required")
        new = payload.get("new_str") or ""
        old_content = read_text(path)
        count = old_content.count(old)
        if count != 1:
            raise RuntimeError(f"old_str must appear exactly once, found {count}")
        new_content = old_content.replace(old, new, 1)
        write_text(path, new_content)
        result(text=f"Replaced text in: {path}", command=command, path=str(path), prev_exist=True, old_content=old_content, new_content=new_content)
    elif command == "insert":
        insert_line = payload.get("insert_line")
        new = payload.get("new_str")
        if insert_line is None or new is None:
            raise RuntimeError("insert_line and new_str are required")
        old_content = read_text(path)
        lines = old_content.splitlines(keepends=True)
        index = max(0, min(int(insert_line), len(lines)))
        if new and not new.endswith("\n"):
            new += "\n"
        lines.insert(index, new)
        new_content = "".join(lines)
        write_text(path, new_content)
        result(text=f"Inserted text in: {path}", command=command, path=str(path), prev_exist=True, old_content=old_content, new_content=new_content)
    elif command == "write":
        old_content = read_text(path) if path.exists() else None
        new_content = payload.get("file_text") or ""
        write_text(path, new_content)
        result(text=f"Wrote file: {path}", command=command, path=str(path), prev_exist=old_content is not None, old_content=old_content, new_content=new_content)
    else:
        raise RuntimeError(f"Unsupported command: {command}")
except Exception as exc:
    result(error=str(exc), text=str(exc), command=command, path=str(path), prev_exist=path.exists())
"""


class AgentBenchFileEditorExecutor(ToolExecutor):
    def __init__(self, *, cwd: str | None = None, session_id: str | None = None) -> None:
        self.client = BridgeClient(cwd=cwd, session_id=session_id)
        self._history: dict[str, list[str | None]] = {}

    def __call__(self, action, conversation: "LocalConversation | None" = None):  # noqa: ARG002
        from openhands.tools.file_editor.definition import FileEditorObservation

        command = action.command
        if command == "undo_edit":
            history = self._history.get(action.path) or []
            if not history:
                return FileEditorObservation.from_text(
                    text=f"No edit history for: {action.path}",
                    command=command,
                    path=action.path,
                    is_error=True,
                )
            previous = history.pop()
            if previous is None:
                return FileEditorObservation.from_text(
                    text="Undo for file creation is not supported by the Agent Bench bridge file editor.",
                    command=command,
                    path=action.path,
                    is_error=True,
                )
            payload = action.model_dump()
            payload["command"] = "write"
            payload["file_text"] = previous
        else:
            payload = action.model_dump()

        result = self._run_editor(payload)
        if result.get("error"):
            return FileEditorObservation.from_text(
                text=str(result.get("error")),
                command=command,
                path=action.path,
                is_error=True,
            )
        if command in {"create", "str_replace", "insert"}:
            self._history.setdefault(action.path, []).append(result.get("old_content"))
        return FileEditorObservation.from_text(
            text=str(result.get("text") or ""),
            command=command,
            path=action.path,
            prev_exist=bool(result.get("prev_exist", True)),
            old_content=result.get("old_content") if isinstance(result.get("old_content"), str) else None,
            new_content=result.get("new_content") if isinstance(result.get("new_content"), str) else None,
        )

    def _run_editor(self, payload: dict[str, object]) -> dict[str, object]:
        result = self.client.exec_argv(
            ["python3", "-c", EDITOR_SCRIPT],
            stdin=json.dumps(payload, ensure_ascii=False),
            timeout_seconds=30,
        )
        text = result.stdout.decode("utf-8", errors="replace").strip()
        if result.exit_code != 0:
            return {"error": result.combined_text or f"editor exited {result.exit_code}"}
        try:
            loaded = json.loads(text)
        except json.JSONDecodeError:
            return {"error": text or "editor returned empty response"}
        return loaded if isinstance(loaded, dict) else {"error": "editor returned non-object response"}

    def close(self) -> None:
        return None


def register_agent_bench_tools() -> None:
    from openhands.sdk.tool import ToolAnnotations, register_tool
    from openhands.tools.file_editor.definition import FileEditorAction, FileEditorObservation, FileEditorTool, TOOL_DESCRIPTION
    from openhands.tools.task_tracker import TaskTrackerTool  # noqa: F401 - imported for registration
    from openhands.tools.terminal.definition import TerminalTool

    def terminal_factory(conv_state, **_params):
        return TerminalTool.create(
            conv_state=conv_state,
            executor=AgentBenchTerminalExecutor(
                cwd=os.getenv("AGENT_BENCH_SANDBOX_WORKDIR") or conv_state.workspace.working_dir,
                session_id=os.getenv("AGENT_BENCH_OPENHANDS_SESSION_ID"),
            ),
        )

    def file_editor_factory(conv_state, **_params):
        working_dir = conv_state.workspace.working_dir
        description = (
            f"{TOOL_DESCRIPTION}\n\n"
            f"Your current working directory is: {working_dir}\n"
            f"When exploring project structure, start with this directory instead of the root filesystem."
        )
        return [
            FileEditorTool(
                action_type=FileEditorAction,
                observation_type=FileEditorObservation,
                description=description,
                annotations=ToolAnnotations(
                    title="file_editor",
                    readOnlyHint=False,
                    destructiveHint=True,
                    idempotentHint=False,
                    openWorldHint=False,
                ),
                executor=AgentBenchFileEditorExecutor(
                    cwd=os.getenv("AGENT_BENCH_SANDBOX_WORKDIR") or working_dir,
                    session_id=os.getenv("AGENT_BENCH_OPENHANDS_SESSION_ID"),
                ),
            )
        ]

    register_tool(TerminalTool.name, terminal_factory)
    register_tool(FileEditorTool.name, file_editor_factory)


def tool_specs(toolsets: str):
    from openhands.sdk.tool import Tool

    aliases = {
        "file": "file_editor",
        "files": "file_editor",
        "task": "task_tracker",
    }
    names = []
    for raw in re.split(r"[, ]+", toolsets):
        name = aliases.get(raw.strip(), raw.strip())
        if name and name not in names:
            names.append(name)
    if not names:
        names = ["terminal", "file_editor", "task_tracker"]
    return [Tool(name=name) for name in names]
