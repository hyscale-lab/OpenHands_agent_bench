from __future__ import annotations

import base64
import json
import os
import re
from typing import TYPE_CHECKING

from openhands.agent_bench.tool_bridge import (
    AgentBenchBridgeError,
    BridgeClient,
    default_file_tool_timeout_seconds,
    default_tool_timeout_seconds,
)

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
                timeout_seconds=float(action.timeout or default_tool_timeout_seconds()),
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


EDITOR_SHELL_SCRIPT = r"""
set -u

tmp="${TMPDIR:-/tmp}/agent-bench-openhands-editor-$$"
mkdir -p "$tmp" || exit 1
trap 'rm -rf "$tmp"' EXIT

decode_var() {
    name="$1"
    target="$2"
    eval "value=\${$name:-}"
    if [ -n "$value" ]; then
        printf '%s' "$value" | base64 -d > "$target" 2>"$tmp/decode_error" || {
            printf 'failed to decode %s: %s' "$name" "$(cat "$tmp/decode_error")" > "$tmp/error"
            return 1
        }
    else
        : > "$target"
    fi
}

emit_file() {
    label="$1"
    file="$2"
    printf '__AGENT_BENCH_EDITOR_%s__\n' "$label"
    base64 < "$file"
    printf '\n__AGENT_BENCH_EDITOR_END_%s__\n' "$label"
}

emit_value() {
    label="$1"
    value="$2"
    printf '__AGENT_BENCH_EDITOR_%s__\n' "$label"
    printf '%s' "$value" | base64
    printf '\n__AGENT_BENCH_EDITOR_END_%s__\n' "$label"
}

finish() {
    emit_value ERROR "$(cat "$tmp/error" 2>/dev/null || true)"
    emit_file TEXT "$tmp/text"
    emit_file OLD_CONTENT "$tmp/old_content"
    emit_file NEW_CONTENT "$tmp/new_content"
    emit_value PREV_EXIST "$(cat "$tmp/prev_exist")"
}

fail() {
    printf '%s' "$1" > "$tmp/error"
    finish
    exit 0
}

: > "$tmp/error"
: > "$tmp/text"
: > "$tmp/old_content"
: > "$tmp/new_content"
printf 'false' > "$tmp/prev_exist"

decode_var COMMAND_B64 "$tmp/command" || fail "$(cat "$tmp/error")"
decode_var PATH_B64 "$tmp/path" || fail "$(cat "$tmp/error")"
decode_var FILE_TEXT_B64 "$tmp/file_text" || fail "$(cat "$tmp/error")"
decode_var OLD_STR_B64 "$tmp/old_str" || fail "$(cat "$tmp/error")"
decode_var NEW_STR_B64 "$tmp/new_str" || fail "$(cat "$tmp/error")"
decode_var INSERT_LINE_B64 "$tmp/insert_line" || fail "$(cat "$tmp/error")"

command="$(cat "$tmp/command")"
path="$(cat "$tmp/path")"
if [ -e "$path" ]; then
    printf 'true' > "$tmp/prev_exist"
fi

case "$command" in
    view)
        if [ -d "$path" ]; then
            {
                printf '%s/\n' "$path"
                find "$path" -mindepth 1 -maxdepth 2 ! -name '.*' 2>/dev/null | sort | awk -v root="$path" '
                    {
                        rel = substr($0, length(root) + 2)
                        depth = gsub("/", "/", rel)
                        indent = depth == 0 ? "  " : "    "
                        name = rel
                        sub(".*/", "", name)
                        suffix = system("[ -d " q $0 q " ]") == 0 ? "/" : ""
                        print indent name suffix
                    }
                    BEGIN { q = sprintf("%c", 39) }
                '
            } > "$tmp/text"
        elif [ -e "$path" ]; then
            cp "$path" "$tmp/old_content" || fail "failed to read file: $path"
            cp "$path" "$tmp/new_content" || fail "failed to read file: $path"
            if [ -n "${VIEW_START:-}" ] && [ -n "${VIEW_END:-}" ]; then
                awk -v start="$VIEW_START" -v end="$VIEW_END" '
                    BEGIN {
                        if (start < 1) start = 1
                    }
                    NR >= start && (end < 0 || NR <= end) {
                        printf "%6d\t%s\n", NR, $0
                    }
                ' "$path" > "$tmp/text"
            else
                awk '{ printf "%6d\t%s\n", NR, $0 }' "$path" > "$tmp/text"
            fi
        else
            fail "No such file or directory: $path"
        fi
        ;;
    create)
        if [ -e "$path" ]; then
            fail "File already exists: $path"
        fi
        mkdir -p "$(dirname "$path")" || fail "failed to create parent directory: $(dirname "$path")"
        cp "$tmp/file_text" "$path" || fail "failed to create file: $path"
        cp "$tmp/file_text" "$tmp/new_content"
        printf 'Created file: %s' "$path" > "$tmp/text"
        ;;
    write)
        if [ -e "$path" ]; then
            cp "$path" "$tmp/old_content" || fail "failed to read file: $path"
        fi
        mkdir -p "$(dirname "$path")" || fail "failed to create parent directory: $(dirname "$path")"
        cp "$tmp/file_text" "$path" || fail "failed to write file: $path"
        cp "$tmp/file_text" "$tmp/new_content"
        printf 'Wrote file: %s' "$path" > "$tmp/text"
        ;;
    str_replace)
        if [ ! -e "$path" ]; then
            fail "No such file or directory: $path"
        fi
        cp "$path" "$tmp/old_content" || fail "failed to read file: $path"
        awk -v old_file="$tmp/old_str" -v new_file="$tmp/new_str" -v input_file="$path" -v output_file="$tmp/new_content" -v error_file="$tmp/error" '
            BEGIN {
                RS = "\0"
                ORS = ""
                getline old < old_file
                close(old_file)
                getline new < new_file
                close(new_file)
                getline content < input_file
                close(input_file)
                if (old == "") {
                    print "old_str is required" > error_file
                    exit
                }
                count = 0
                pos = 1
                output = ""
                while ((idx = index(substr(content, pos), old)) > 0) {
                    count += 1
                    output = output substr(content, pos, idx - 1)
                    if (count == 1) {
                        output = output new
                    } else {
                        output = output old
                    }
                    pos += idx - 1 + length(old)
                }
                output = output substr(content, pos)
                if (count != 1) {
                    print "old_str must appear exactly once, found " count > error_file
                    exit
                }
                print output > output_file
            }
        '
        if [ -s "$tmp/error" ]; then
            fail "$(cat "$tmp/error")"
        fi
        cp "$tmp/new_content" "$path" || fail "failed to write file: $path"
        printf 'Replaced text in: %s' "$path" > "$tmp/text"
        ;;
    insert)
        if [ ! -e "$path" ]; then
            fail "No such file or directory: $path"
        fi
        cp "$path" "$tmp/old_content" || fail "failed to read file: $path"
        insert_line="$(cat "$tmp/insert_line")"
        case "$insert_line" in
            ''|*[!0-9-]*) fail "insert_line must be an integer" ;;
        esac
        line_count="$(awk 'END { print NR + 0 }' "$path")"
        if [ "$insert_line" -lt 0 ]; then
            insert_line=0
        elif [ "$insert_line" -gt "$line_count" ]; then
            insert_line="$line_count"
        fi
        awk -v insert_line="$insert_line" -v new_file="$tmp/new_str" '
            BEGIN {
                while ((getline line < new_file) > 0) {
                    new_text = new_text line "\n"
                }
                close(new_file)
            }
            NR == insert_line + 1 && !inserted {
                printf "%s", new_text
                inserted = 1
            }
            { print }
            END {
                if (!inserted) {
                    printf "%s", new_text
                }
            }
        ' "$path" > "$tmp/new_content"
        cp "$tmp/new_content" "$path" || fail "failed to write file: $path"
        printf 'Inserted text in: %s' "$path" > "$tmp/text"
        ;;
    *)
        fail "Unsupported command: $command"
        ;;
esac

finish
"""


class AgentBenchFileEditorExecutor(ToolExecutor):
    def __init__(self, *, cwd: str | None = None, session_id: str | None = None) -> None:
        self.client = BridgeClient(cwd=cwd, session_id=session_id)
        self._history: dict[str, list[str | None]] = {}
        self._use_shell_editor = False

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
        if self._use_shell_editor:
            return self._run_editor_shell(payload)
        result = self.client.exec_argv(
            ["python3", "-c", EDITOR_SCRIPT],
            stdin=json.dumps(payload, ensure_ascii=False),
            timeout_seconds=default_file_tool_timeout_seconds(),
        )
        if result.exit_code == 127 and "python3" in result.combined_text:
            self._use_shell_editor = True
            return self._run_editor_shell(payload)
        text = result.stdout.decode("utf-8", errors="replace").strip()
        if result.exit_code != 0:
            return {"error": result.combined_text or f"editor exited {result.exit_code}"}
        try:
            loaded = json.loads(text)
        except json.JSONDecodeError:
            return {"error": text or "editor returned empty response"}
        return loaded if isinstance(loaded, dict) else {"error": "editor returned non-object response"}

    def _run_editor_shell(self, payload: dict[str, object]) -> dict[str, object]:
        env = self._shell_editor_env(payload)
        result = self.client.exec_argv(
            [os.getenv("AGENT_BENCH_SANDBOX_BASH", "bash"), "-lc", EDITOR_SHELL_SCRIPT],
            env=env,
            timeout_seconds=default_file_tool_timeout_seconds(),
        )
        text = result.stdout.decode("utf-8", errors="replace")
        if result.exit_code != 0:
            return {"error": result.combined_text or f"shell editor exited {result.exit_code}"}
        loaded = self._parse_shell_editor_output(text)
        if loaded.get("error"):
            return loaded
        command = str(payload.get("command") or "")
        if command == "create" and loaded.get("prev_exist") is False:
            loaded["old_content"] = None
        return loaded

    @staticmethod
    def _shell_editor_env(payload: dict[str, object]) -> dict[str, str]:
        view_range = payload.get("view_range")
        env = {
            "COMMAND_B64": _b64_text(payload.get("command")),
            "PATH_B64": _b64_text(payload.get("path")),
            "FILE_TEXT_B64": _b64_text(payload.get("file_text")),
            "OLD_STR_B64": _b64_text(payload.get("old_str")),
            "NEW_STR_B64": _b64_text(payload.get("new_str")),
            "INSERT_LINE_B64": _b64_text(payload.get("insert_line")),
        }
        if isinstance(view_range, list) and len(view_range) == 2:
            env["VIEW_START"] = str(view_range[0])
            env["VIEW_END"] = str(view_range[1])
        return env

    @staticmethod
    def _parse_shell_editor_output(text: str) -> dict[str, object]:
        fields: dict[str, str] = {}
        pattern = re.compile(
            r"^__AGENT_BENCH_EDITOR_([A-Z_]+)__\n(.*?)\n__AGENT_BENCH_EDITOR_END_\1__$",
            re.MULTILINE | re.DOTALL,
        )
        for match in pattern.finditer(text):
            label = match.group(1)
            value = "".join(match.group(2).splitlines())
            try:
                fields[label] = base64.b64decode(value.encode("ascii")).decode("utf-8", errors="replace")
            except Exception as exc:  # noqa: BLE001 - malformed helper output should be surfaced to the agent.
                return {"error": f"failed to decode shell editor field {label}: {exc}"}
        if not fields:
            return {"error": text.strip() or "shell editor returned empty response"}
        prev_exist = fields.get("PREV_EXIST", "true").strip().lower() == "true"
        return {
            "error": fields.get("ERROR") or "",
            "text": fields.get("TEXT") or "",
            "prev_exist": prev_exist,
            "old_content": fields.get("OLD_CONTENT") or "",
            "new_content": fields.get("NEW_CONTENT") or "",
        }

    def close(self) -> None:
        return None


def _b64_text(value: object) -> str:
    if value is None:
        text = ""
    else:
        text = str(value)
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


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
