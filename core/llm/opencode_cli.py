"""Text-only adapter for the official OpenCode v2 CLI (no shared server)."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from core.llm.types import APIError, ErrorKind, TranslationStoppedError, kind_for_status
from subforge_app.local_data_paths import (
    OPENCODE_CLI_PATH, OPENCODE_RUNTIME_DIR, OPENCODE_STATE_DIR,
)
from subforge_app.windows_job import WindowsChildJob, WindowsJobError

MAX_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_INPUT_BYTES = 2 * 1024 * 1024
DEFAULT_MODEL = "opencode/big-pickle"
DENY_TOOLS = [{"action": "tool.use", "resource": "*", "effect": "deny"}]


def _command_for(cli_path: str) -> str:
    if cli_path.strip():
        candidate = Path(cli_path.strip()).expanduser()
        if candidate.is_file() and candidate.suffix.lower() not in {".cmd", ".bat"}:
            return str(candidate.resolve())
        raise APIError("OpenCode CLI 路径无效，请填写可执行文件的完整路径。",
                       fatal=True, kind=ErrorKind.BAD_REQUEST)
    if OPENCODE_CLI_PATH.is_file():
        return str(OPENCODE_CLI_PATH)
    candidate = shutil.which("opencode.exe" if os.name == "nt" else "opencode")
    if candidate and Path(candidate).suffix.lower() not in {".cmd", ".bat"}:
        return candidate
    raise APIError("找不到 OpenCode CLI，请放入本机组件目录或填写 CLI 路径（需要 v2）。",
                   fatal=True, kind=ErrorKind.BAD_REQUEST)


def _environment(request_dir: Path) -> dict[str, str]:
    # Do not inherit provider credentials, agent configuration, plugins or a
    # connection to an existing OpenCode server. A fresh request database also
    # keeps saved Console logins from changing this anonymous Free-model call.
    allowed = {
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    for name in ("DATA", "CONFIG", "CACHE", "STATE"):
        directory = (request_dir if name == "DATA" else OPENCODE_STATE_DIR) / name.lower()
        directory.mkdir(parents=True, exist_ok=True)
        env[f"XDG_{name}_HOME"] = str(directory)
    scratch = request_dir / "temp"
    scratch.mkdir()
    home = request_dir / "home"
    home.mkdir()
    env.update({
        "TEMP": str(scratch), "TMP": str(scratch), "TMPDIR": str(scratch),
        "OPENCODE_TEST_HOME": str(home),
        "GIT_CEILING_DIRECTORIES": str(request_dir),
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        "OPENCODE_DISABLE_FILEWATCHER": "1",
        "OPENCODE_CONFIG_CONTENT": json.dumps({"policies": DENY_TOOLS}),
        "OPENCODE_CLI_CONFIG_CONTENT": "{}",
        "NO_COLOR": "1",
    })
    return env


def _terminate(process: subprocess.Popen) -> None:
    """Stop the CLI and its private standalone server before closing pipes."""
    if os.name == "nt" and process.poll() is None:
        try:
            subprocess.run(
                ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=3,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    elif os.name != "nt":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
    if process.poll() is None:
        process.kill()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=2)


def _event_error(error: object) -> APIError:
    # Native diagnostics can echo input or credentials. Retain the error code,
    # not arbitrary upstream messages/stderr, in application logs and UI.
    code = error.get("type", "unknown") if isinstance(error, dict) else "unknown"
    if not isinstance(code, str) or re.fullmatch(r"[a-z][a-z0-9.-]{0,63}", code) is None:
        code = "unknown"
    errors = {
        "provider.no-route": (ErrorKind.BAD_REQUEST, "模型不可用，请确认完整模型名称及当前免费模型状态"),
        "provider.auth": (ErrorKind.AUTH, "模型鉴权失败"),
        "provider.rate-limit": (ErrorKind.RATE_LIMIT, "模型限流，请稍后再试"),
        "provider.quota": (ErrorKind.RATE_LIMIT, "模型额度不足，请稍后重试或选择其他可用接口"),
    }
    kind, message = errors.get(code, (ErrorKind.UNKNOWN, "调用失败，请检查 CLI 版本及模型可用性"))
    status = error.get("status") if isinstance(error, dict) else None
    if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
        status = None
    if status is not None:
        kind = kind_for_status(status)
    detail = f"{code}, HTTP {status}" if status else code
    return APIError(f"OpenCode {message}（{detail}）。", kind=kind, status_code=status,
                    fatal=kind in {ErrorKind.BAD_REQUEST, ErrorKind.AUTH})


def parse_events(output: bytes) -> str:
    parts: list[str] = []
    try:
        for line in output.decode("utf-8-sig").splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError("event must be an object")
            if event.get("type") == "error":
                raise _event_error(event.get("error"))
            if event.get("type") == "text":
                part = event.get("part")
                if not isinstance(part, dict) or not isinstance(part.get("text"), str):
                    raise ValueError("missing part.text")
                parts.append(part["text"])
            # Never dispatch tool events. Permission enforcement belongs to the
            # CLI's deny policy; even an unexpected tool result is a hard error.
            if str(event.get("type", "")).startswith("tool"):
                raise APIError("OpenCode 返回了工具事件，文本调用已拒绝。",
                               fatal=True, kind=ErrorKind.BAD_REQUEST)
    except (UnicodeError, ValueError) as error:
        raise APIError("OpenCode 输出不是有效的 JSON 事件流，请使用受支持的 v2 CLI。",
                       fatal=True, kind=ErrorKind.SCHEMA) from error
    text = "".join(parts).strip()
    if not text:
        raise APIError("OpenCode 返回空内容。", kind=ErrorKind.EMPTY_CONTENT)
    return text


class OpenCodeCLIClient:
    def __init__(self, cli_path: str = "") -> None:
        self.cli_path = cli_path
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def resume(self) -> None:
        self._cancelled.clear()

    def close(self) -> None:
        self.cancel()

    def version(self, timeout: float = 15, stop_checker=None) -> str:
        output = self._run(["--version"], b"", timeout, stop_checker)
        match = re.fullmatch(rb"(?:opencode\s+)?v?(2\.\d+\.\d+(?:[-+][\w.-]+)?)\s*", output)
        if match is None:
            raise APIError("需要 OpenCode v2 CLI 才能执行带工具禁用策略的文本调用。",
                           fatal=True, kind=ErrorKind.BAD_REQUEST)
        return match[1].decode("ascii")

    def _check_stopped(self, stop_checker) -> None:
        if self._cancelled.is_set() or (stop_checker and stop_checker()):
            raise TranslationStoppedError("请求已被终止")

    def _run(self, arguments: list[str], prompt: bytes, timeout: float, stop_checker=None) -> bytes:
        self._check_stopped(stop_checker)
        if len(prompt) > MAX_INPUT_BYTES:
            raise APIError("OpenCode 单次输入过大，请减少每批字幕数量。",
                           fatal=True, kind=ErrorKind.BAD_REQUEST)
        deadline = time.monotonic() + max(0.01, timeout)
        executable = _command_for(self.cli_path)
        if arguments[0] in {"run", "models"}:
            self.version(min(timeout, 15), stop_checker)
        if time.monotonic() >= deadline:
            raise APIError("OpenCode 启动检查超时。", kind=ErrorKind.TIMEOUT)
        OPENCODE_RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="request-", dir=OPENCODE_RUNTIME_DIR) as temporary:
            request_dir = Path(temporary)
            # Both filesystem discovery and Git must stop here. An empty .git
            # directory is ignored by Git, and the CLI's own Git subprocesses
            # can drop GIT_CEILING_DIRECTORIES and discover the application.
            # A minimal unborn repository needs no Git executable or commit.
            git_dir = request_dir / ".git"
            (git_dir / "objects").mkdir(parents=True)
            (git_dir / "refs" / "heads").mkdir(parents=True)
            (git_dir / "HEAD").write_text("ref: refs/heads/isolated\n", encoding="ascii")
            workdir = request_dir / "work"
            workdir.mkdir()
            environment = _environment(request_dir)
            self._check_stopped(stop_checker)
            try:
                process = subprocess.Popen(
                    [executable, *arguments], cwd=workdir, env=environment,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    start_new_session=os.name != "nt",
                )
            except OSError as error:
                raise APIError("无法启动 OpenCode CLI，请检查路径和可执行文件。",
                               fatal=True, kind=ErrorKind.BAD_REQUEST) from error
            try:
                job = WindowsChildJob(process)
            except WindowsJobError as error:
                _terminate(process)
                for pipe in (process.stdin, process.stdout, process.stderr):
                    pipe.close()
                raise APIError("无法建立 OpenCode 子进程清理保护，调用已停止。",
                               fatal=True, kind=ErrorKind.BAD_REQUEST) from error
            output = bytearray()
            diagnostics = bytearray()
            overflow = threading.Event()
            io_error = threading.Event()
            byte_count = 0
            lock = threading.Lock()

            def read(pipe, capture: bytearray) -> None:
                nonlocal byte_count
                try:
                    while chunk := pipe.read(4096):
                        with lock:
                            byte_count += len(chunk)
                            if byte_count > MAX_OUTPUT_BYTES:
                                overflow.set()
                                return
                            capture.extend(chunk)
                except (OSError, ValueError):
                    io_error.set()

            def write() -> None:
                try:
                    process.stdin.write(prompt)
                    process.stdin.close()
                except (OSError, ValueError):
                    io_error.set()

            threads = [
                threading.Thread(target=read, args=(process.stdout, output), daemon=True),
                threading.Thread(target=read, args=(process.stderr, diagnostics), daemon=True),
                threading.Thread(target=write, daemon=True),
            ]
            for thread in threads:
                thread.start()
            try:
                while True:
                    self._check_stopped(stop_checker)
                    if overflow.is_set():
                        raise APIError("OpenCode 输出超过安全上限，调用已停止。",
                                       fatal=True, kind=ErrorKind.BAD_REQUEST)
                    if process.poll() is not None and not any(t.is_alive() for t in threads):
                        break
                    if time.monotonic() >= deadline:
                        raise APIError(f"OpenCode 请求超时（{timeout:g}s）。", kind=ErrorKind.TIMEOUT)
                    self._cancelled.wait(0.05)
                if process.returncode:
                    # Prefer native error events even on nonzero exit.
                    if arguments[0] == "run":
                        try:
                            parse_events(bytes(output))
                        except APIError as error:
                            if error.kind not in {ErrorKind.EMPTY_CONTENT, ErrorKind.SCHEMA}:
                                raise
                    # Recognize only a fixed native diagnostic; arbitrary stderr
                    # may contain subtitle text or credentials and stays private.
                    if b"ServiceUnavailableError: Location plugins did not finish activating" in diagnostics.splitlines():
                        raise APIError("OpenCode CLI 插件初始化未完成，请重试；若持续失败，请在“工具与组件”更新 CLI。",
                                       kind=ErrorKind.UNKNOWN)
                    raise APIError(f"OpenCode CLI 异常退出（退出码 {process.returncode}），请检查 v2 CLI 和模型状态。",
                                   kind=ErrorKind.UNKNOWN)
                if io_error.is_set():
                    raise APIError("OpenCode CLI 输入输出中断。", kind=ErrorKind.NETWORK)
                return bytes(output)
            finally:
                job.close()
                _terminate(process)
                for thread in threads:
                    thread.join(timeout=2)
                for pipe in (process.stdin, process.stdout, process.stderr):
                    pipe.close()

    def list_models(self, timeout: int = 30) -> list[str]:
        output = self._run(["models", "--standalone"], b"", timeout)
        try:
            models = sorted({line.strip() for line in output.decode("utf-8-sig").splitlines()
                             if line.strip().startswith("opencode/") and not any(c.isspace() for c in line.strip())})
        except UnicodeError as error:
            raise APIError("OpenCode 模型目录编码无效。", kind=ErrorKind.SCHEMA) from error
        if not models:
            raise APIError("OpenCode 未返回模型目录；请检查 CLI 版本与网络。", kind=ErrorKind.EMPTY_CONTENT)
        return models

    def check_connection(self, timeout: int = 30) -> None:
        self.list_models(timeout)

    def chat(self, system_prompt: str, user_prompt: str, *, model: str,
             force_json: bool, json_schema: dict | None, timeout: float,
             stop_checker=None, **_ignored) -> str:
        if not model.strip() or model.startswith("-"):
            raise APIError("请填写完整的 OpenCode 模型名称。", fatal=True, kind=ErrorKind.BAD_REQUEST)
        instructions = system_prompt
        if force_json:
            instructions += "\nReturn only valid JSON, without Markdown fences."
            if json_schema:
                instructions += "\nRequired JSON schema:\n" + json.dumps(json_schema, ensure_ascii=False)
        # stdin preserves Unicode, newlines and large subtitle batches without
        # exposing text on the command line or hitting Windows argv limits.
        prompt = (instructions + "\n\nUser input:\n" + user_prompt).encode("utf-8")
        output = self._run(["run", "--standalone", "--format", "json", "--model", model],
                           prompt, timeout, stop_checker)
        return parse_events(output)
