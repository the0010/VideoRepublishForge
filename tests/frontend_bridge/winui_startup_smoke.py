"""Repeatable WinUI prototype startup-stability smoke (manual; not collected by pytest).

Launches the development EXE N times per mode and reports how each run ended.
A run counts as stable only if the child is still alive when the timeout expires
(it is then killed as an owned child); any earlier exit is abnormal and counted
by exit code (e.g. 0xC0000374 heap corruption). Exits non-zero on any abnormal run.

Modes: ``plain`` (inherited-free stdio, no bridge) and ``bridge`` (piped stdio plus
``--bridge-session``; no host answers the handshake, which is enough for startup).
It reads no user config or components and writes nothing to disk. Do not run it
while the EXE is being rebuilt.

    .\\.venv\\Scripts\\python.exe tests\\frontend_bridge\\winui_startup_smoke.py --runs 20
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
MODES = ("plain", "bridge")
STDERR_TAIL_BYTES = 2048


def _drain(stream, tail: bytearray) -> None:
    """Consume a pipe so the child never blocks; keep only a bounded tail."""
    try:
        while True:
            chunk = stream.read1(4096)
            if not chunk:
                return
            tail[:] = (tail + chunk)[-STDERR_TAIL_BYTES:]
    except (OSError, ValueError):
        return


def _kill_owned_tree(process: subprocess.Popen) -> None:
    if process.poll() is None:
        # /T only reaches processes descended from this child's own pid.
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                       stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=15)
        if process.poll() is None:
            process.kill()


def run_once(executable: Path, mode: str, timeout: float) -> dict:
    from subforge_app.frontend_bridge.host_process import format_exit_code, sanitize_stderr_tail

    command = [str(executable)]
    options: dict = {"cwd": str(executable.parent)}
    if mode == "bridge":
        command += ["--bridge-session", uuid.uuid4().hex]
        options.update(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    else:
        options.update(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    stderr_tail = bytearray()
    started = time.monotonic()
    process = subprocess.Popen(command, **options)
    reader = threading.Thread(target=_drain, args=(process.stderr, stderr_tail), daemon=True)
    reader.start()
    drain_out = None
    if mode == "bridge":
        drain_out = threading.Thread(target=_drain, args=(process.stdout, bytearray()), daemon=True)
        drain_out.start()
    try:
        code = process.wait(timeout=timeout)
        outcome = "exited"
    except subprocess.TimeoutExpired:
        code = None
        outcome = "alive"
    finally:
        _kill_owned_tree(process)
        process.wait(timeout=15)
        for thread in (reader, drain_out):
            if thread is not None:
                thread.join(timeout=5)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
    return {
        "mode": mode,
        "outcome": outcome,
        "exit_code": None if code is None else format_exit_code(code),
        "abnormal": outcome == "exited",
        "seconds": round(time.monotonic() - started, 2),
        "stderr_tail": sanitize_stderr_tail(bytes(stderr_tail)),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--exe", type=Path, help="EXE to launch (default: development Debug build)")
    parser.add_argument("--configuration", choices=("Debug", "Release"), default="Debug")
    parser.add_argument("--runs", type=int, default=10, help="launches per mode (default 10)")
    parser.add_argument("--modes", default=",".join(MODES), help="comma list of: plain,bridge")
    parser.add_argument("--timeout", type=float, default=5.0, help="seconds a run must stay alive (default 5)")
    parser.add_argument("--delay", type=float, default=0.5, help="seconds between launches")
    options = parser.parse_args(argv)

    modes = [mode.strip() for mode in options.modes.split(",") if mode.strip()]
    if not modes or any(mode not in MODES for mode in modes) or options.runs < 1 or options.timeout <= 0:
        parser.error("invalid --modes, --runs or --timeout")
    from subforge_app.local_data_paths import frontend_winui_development_executable

    executable = (options.exe or frontend_winui_development_executable(options.configuration)).resolve()
    if executable.suffix.lower() != ".exe" or not executable.is_file():
        print(f"EXE not found: {executable}", file=sys.stderr)
        return 2

    results: list[dict] = []
    for mode in modes:
        for index in range(1, options.runs + 1):
            result = {"run": index, **run_once(executable, mode, options.timeout)}
            results.append(result)
            print(json.dumps(result, ensure_ascii=False), flush=True)
            time.sleep(options.delay)
    crashes: dict[str, int] = {}
    for result in results:
        if result["abnormal"]:
            crashes[result["exit_code"]] = crashes.get(result["exit_code"], 0) + 1
    summary = {
        "summary": True, "executable": str(executable), "runs": len(results),
        "stable": sum(not r["abnormal"] for r in results),
        "abnormal": sum(r["abnormal"] for r in results), "abnormal_by_exit_code": crashes,
    }
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return 1 if summary["abnormal"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
