"""AI CLI tool detection + a uniform non-interactive subprocess runner.

For CLI tools the prompt is ALWAYS sent over stdin, never
as a command-line argument. This was verified to matter: on Windows, launching .cmd
shims requires routing through `cmd /c` (same fix as api/batch.py's _run_proc()), and
cmd.exe re-parses the whole argv as a single line — a multi-line prompt (which this
app's prompts always are) silently truncates/corrupts there. Piping via stdin
sidesteps that parser entirely. Confirmed live: `claude -p --output-format json` with
a multi-line prompt on argv returned a bare error string instead of JSON; the exact
same prompt piped via stdin returned the correct JSON envelope.

Antigravity ships as a native agy.exe (not a .cmd shim) and its `-p` flag takes the
prompt as its own value rather than reading stdin, so it's invoked directly (no
`cmd /c`) — CreateProcess quotes a single argv element correctly on its own; the
corruption above only happens when cmd.exe's own re-parsing gets involved.

Every syntax here was verified by actually running the real command on the target
machine (binary paths/names/flags reported by the user + live test invocations).
"""
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Optional

from api.paths import DATA_DIR

TMP_DIR = DATA_DIR / ".tmp"

CLI_TOOLS = {
    "claude": {"label": "Claude Code", "bin": "claude"},
    "codex": {"label": "Codex", "bin": "codex"},
    "gemini": {"label": "Gemini CLI", "bin": "gemini"},
    "antigravity": {"label": "Antigravity", "bin": "agy"},
}

_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


class CLIToolError(Exception):
    """Raised for any CLI invocation failure — not found, timeout, auth, non-zero exit.
    Message is always safe/clear to show directly in the progress table."""
    pass


def _cli_version(binary: str) -> tuple[int, int, int]:
    command = [binary, "--version"]
    if sys.platform == "win32" and Path(binary).suffix.lower() in {".cmd", ".bat"}:
        command = ["cmd", "/c", *command]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return (-1, -1, -1)
    match = _VERSION_RE.search(f"{result.stdout}\n{result.stderr}")
    return tuple(int(part) for part in match.groups()) if match else (-1, -1, -1)


@lru_cache(maxsize=None)
def _resolve_cli_bin(tool_key: str) -> Optional[str]:
    tool = CLI_TOOLS.get(tool_key)
    if not tool:
        return None

    if tool_key != "codex":
        return shutil.which(tool["bin"])

    override = os.environ.get("CODEX_CLI_PATH", "").strip()
    if override:
        override_path = shutil.which(override) or (override if Path(override).is_file() else None)
        return str(override_path) if override_path else None

    candidates = []
    path_candidate = shutil.which(tool["bin"])
    if path_candidate:
        candidates.append(Path(path_candidate))

    if sys.platform == "win32":
        extension_roots = [
            Path.home() / ".antigravity-ide" / "extensions",
            Path.home() / ".vscode" / "extensions",
        ]
        for root in extension_roots:
            candidates.extend(root.glob("openai.chatgpt-*/bin/windows-*/codex.exe"))

    existing = {}
    for candidate in candidates:
        if candidate.is_file():
            existing[str(candidate).lower()] = candidate
    if not existing:
        return None

    newest = max(existing.values(), key=lambda path: (_cli_version(str(path)), path.stat().st_mtime))
    return str(newest)


def detect_cli(tool_key: str) -> bool:
    return _resolve_cli_bin(tool_key) is not None


def detect_all() -> dict:
    return {
        key: {"label": tool["label"], "available": detect_cli(key)}
        for key, tool in CLI_TOOLS.items()
    }


def _tail(text: str, n: int = 400) -> str:
    text = (text or "").strip()
    return text[-n:] if text else ""


def _first_error_line(text: str, n: int = 400) -> str:
    """Node/Go CLIs print a human-readable message near the TOP of stderr, then dump a
    stack trace below it. _tail() grabs the end — which is just the trace, not the
    message. Prefer the first line that actually says "Error" when one exists."""
    text = (text or "").strip()
    if not text:
        return ""
    for line in text.splitlines():
        line = line.strip()
        if "error" in line.lower() and line:
            return line[:n]
    return text[:n]


async def _kill_tree(proc) -> None:
    """proc is `cmd /c <tool>` on Windows — killing just that PID leaves the tool's own
    node.exe child running orphaned (Windows doesn't cascade-kill by default). taskkill /T
    kills the whole tree rooted at this PID; falls back to proc.kill() elsewhere/on failure."""
    if sys.platform == "win32":
        try:
            k = await asyncio.create_subprocess_exec(
                "taskkill", "/F", "/T", "/PID", str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await k.wait()
            return
        except Exception:
            pass
    proc.kill()


async def _run(cmd: list, timeout_sec: int, cwd: Optional[Path] = None, stdin_data: Optional[str] = None,
                use_cmd_wrapper: bool = True) -> tuple:
    # npm-installed CLIs (claude/codex/gemini) are .cmd shims on Windows, which
    # CreateProcess can't exec directly — same fix already used by api/batch.py's
    # _run_proc() for the render pipeline's npm/node subprocess calls. Native .exe
    # binaries (agy) skip this wrapper — see module docstring for why that matters.
    if sys.platform == "win32" and use_cmd_wrapper:
        resolved = ["cmd", "/c"] + [str(c) for c in cmd]
    else:
        resolved = [str(c) for c in cmd]
    proc = await asyncio.create_subprocess_exec(
        *resolved, cwd=str(cwd) if cwd else None,
        stdin=asyncio.subprocess.PIPE if stdin_data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    input_bytes = stdin_data.encode("utf-8") if stdin_data is not None else None
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(input=input_bytes), timeout=timeout_sec)
    except asyncio.TimeoutError:
        await _kill_tree(proc)
        await proc.wait()
        raise CLIToolError(
            f"Tool chạy quá {timeout_sec}s không phản hồi (có thể đang treo, chờ đăng nhập, "
            "hoặc hết quota) — đã hủy tiến trình."
        )
    except asyncio.CancelledError:
        # User hit "Dừng" mid-call — make sure the subprocess (and its node.exe child) doesn't outlive the request.
        await _kill_tree(proc)
        try:
            await proc.wait()
        except Exception:
            pass
        raise
    return proc.returncode, stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")


async def run_cli(tool_key: str, prompt: str, timeout_sec: int = 240, cwd: Optional[Path] = None) -> str:
    """Runs the given tool non-interactively with `prompt` piped over stdin. Returns the raw
    text response. Raises CLIToolError with a clear, user-facing message on any failure."""
    tool_bin = _resolve_cli_bin(tool_key)
    if not tool_bin:
        label = CLI_TOOLS.get(tool_key, {}).get("label", tool_key)
        raise CLIToolError(f"Chưa tìm thấy công cụ '{label}' trên máy (không có trong PATH).")

    if tool_key == "claude":
        # No positional prompt — with -p and no prompt arg, claude reads it from stdin.
        code, out, err = await _run([tool_bin, "-p", "--output-format", "json"], timeout_sec, cwd, stdin_data=prompt)
        if code != 0 and not out.strip():
            raise CLIToolError(_first_error_line(err) or f"claude thoát với mã lỗi {code}")
        try:
            envelope = json.loads(out.strip())
        except json.JSONDecodeError:
            raise CLIToolError("claude không trả về JSON hợp lệ: " + _tail(out))
        if envelope.get("is_error"):
            raise CLIToolError(str(envelope.get("result") or "claude báo lỗi không rõ nguyên nhân"))
        return str(envelope.get("result", ""))

    if tool_key == "codex":
        # "-" as the prompt arg is codex's own documented way to read from stdin.
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        out_file = TMP_DIR / f"codex-{uuid.uuid4().hex}.txt"
        try:
            code, out, err = await _run(
                [tool_bin, "exec", "--skip-git-repo-check", "--sandbox", "read-only",
                 "-o", str(out_file), "-"],
                timeout_sec, cwd, stdin_data=prompt,
                use_cmd_wrapper=sys.platform == "win32" and Path(tool_bin).suffix.lower() in {".cmd", ".bat"},
            )
            if code != 0 or not out_file.exists():
                raise CLIToolError(_first_error_line(err) or _first_error_line(out) or f"codex exec thoát với mã lỗi {code}")
            return out_file.read_text(encoding="utf-8", errors="replace")
        finally:
            out_file.unlink(missing_ok=True)

    if tool_key == "gemini":
        # No positional query — gemini's -p/--prompt docs describe it as "appended to
        # input on stdin (if any)", so the prompt is sent purely over stdin here too.
        # --skip-trust: confirmed live — without it, gemini refuses to run at all in a
        # directory it hasn't been interactively told to "trust", even in print mode,
        # which would otherwise hang/fail non-interactively with no way to answer the prompt.
        code, out, err = await _run(
            [tool_bin, "--output-format", "json", "--skip-trust"], timeout_sec, cwd, stdin_data=prompt
        )
        # gemini's own error envelope is {"session_id": "...", "error": {"message": "..."}}
        # — confirmed live: on an auth-config failure it writes this JSON to STDERR with
        # stdout completely empty, not stdout like a successful run. Check both streams.
        envelope = None
        for candidate in (out, err):
            try:
                envelope = json.loads(candidate.strip())
                break
            except json.JSONDecodeError:
                continue
        if envelope is not None:
            err_field = envelope.get("error")
            if err_field:
                msg = err_field.get("message") if isinstance(err_field, dict) else str(err_field)
                raise CLIToolError(msg or "gemini báo lỗi không rõ nguyên nhân")
            for key in ("response", "text", "content", "result"):
                if isinstance(envelope.get(key), str) and envelope[key].strip():
                    return envelope[key]
            return out or err  # unknown envelope shape — hand text down for JSON-block extraction
        if code != 0:
            raise CLIToolError(_first_error_line(err) or _first_error_line(out) or f"gemini thoát với mã lỗi {code}")
        return out  # success but no parseable JSON envelope for some reason

    if tool_key == "antigravity":
        # Real binary is `agy.exe` (native exe, not a .cmd shim) — `-p <prompt>` takes
        # the prompt as the flag's own value (confirmed: `agy -p` alone errors with
        # "flag needs an argument: -p", i.e. Go's flag package, not a boolean flag).
        # No documented stdin mode, so the prompt goes on argv — safe here specifically
        # because we bypass `cmd /c` (see module docstring) so there's no reparsing risk.
        # NOTE: a live smoke test returned exit 0 with completely empty stdout/stderr,
        # which could mean it's silently waiting on an interactive tool-permission gate
        # that never resolves non-interactively — unconfirmed, since testing with
        # --dangerously-skip-permissions was blocked by this session's own sandboxing
        # before it could be verified. Flag this to the user if agy still produces no
        # output/error at all.
        code, out, err = await _run([tool_bin, "-p", prompt], timeout_sec, cwd, use_cmd_wrapper=False)
        if code != 0:
            raise CLIToolError(_first_error_line(err) or _first_error_line(out) or f"agy thoát với mã lỗi {code}")
        if not out.strip():
            raise CLIToolError(
                "agy chạy xong (exit 0) nhưng không trả về nội dung gì. Có thể agy đang chờ "
                "xác nhận quyền thao tác ở chế độ tương tác — thử chạy `agy -p \"...\" "
                "--dangerously-skip-permissions` trực tiếp trong terminal để kiểm tra."
            )
        return out

    raise CLIToolError(f"Không hỗ trợ công cụ '{tool_key}'")
