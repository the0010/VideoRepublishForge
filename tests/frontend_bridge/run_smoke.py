"""Offline WinUI business smoke tests, isolated from an already running instance.

By default snapshot all current Git-listed text sources (including untracked
WinUI work), then run ordinary and serial lanes in that independent checkout.
Add --csharp to run C# client contract tests after both Python lanes. This does
not start a native WinUI window, call a real API, or publish a video.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from subforge_app.local_data_paths import FRONTEND_LOGS_DIR, TEMP_DIR
from tests.frontend_bridge.smoke_snapshot import create_snapshot, require_snapshot
from tests.run_tests import TIMEOUT_EXIT_CODE, _run_lane

SMOKE_FILES = (
    "tests/frontend_bridge/test_smoke_entry.py",
    "tests/frontend_bridge/test_api_request_smoke.py",
    "tests/frontend_bridge/test_core_workflow_smoke.py",
)
TIMEOUTS = {"parallel": 300, "serial": 300, "csharp": 300}


def run_stages(checkout: Path, logs: Path, *, csharp: bool, runner=_run_lane) -> int:
    stages = ["parallel", "serial", *(["csharp"] if csharp else [])]
    results = []
    try:
        for stage in stages:
            command = [sys.executable, "-u", str(checkout / "tests/frontend_bridge/run_smoke.py"),
                       "--_stage", stage, "--_logs", str(logs)]
            print(f"[{stage}] isolated WinUI smoke checks", flush=True)
            start = time.monotonic()
            try:
                result = runner(command, check=False, timeout=TIMEOUTS[stage])
                code = result.returncode
                origin = "stage"
            except subprocess.TimeoutExpired as error:
                code, origin = TIMEOUT_EXIT_CODE, "lane-watchdog"
                print(f"stage={stage} origin={origin} timeout={TIMEOUTS[stage]}s "
                      f"cleanup={getattr(error, 'cleanup_failure', None)}", file=sys.stderr, flush=True)
            results.append({"stage": stage, "exit_code": code, "origin": origin,
                            "seconds": round(time.monotonic() - start, 3)})
            if code:
                return code
        return 0
    finally:
        (logs / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")


def _stage(name: str, logs: Path) -> int:
    marker = require_snapshot(ROOT)
    logs = logs.resolve()
    if not logs.is_dir():
        raise ValueError("The smoke log directory must already exist.")
    if name in {"parallel", "serial"}:
        parallel = name == "parallel"
        command = [sys.executable, "-m", "pytest", *SMOKE_FILES, "-q", "-m",
                   "not network and not serial" if parallel else "serial and not network"]
        if parallel:
            command += ["-n", "2"]
    else:
        source = Path(marker["source"])
        sdk_candidates = (source / "local_data/cache/dotnet/sdk/dotnet.exe",
                          source / "local_data/cache/dotnet/dotnet.exe")
        dotnet = next((str(path) for path in sdk_candidates if path.is_file()), None) or shutil.which("dotnet")
        powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
        if not powershell or not dotnet:
            print("C# smoke prerequisites missing: PowerShell and .NET 8 SDK are required.", file=sys.stderr)
            return 2
        command = [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                   str(ROOT / "frontend/winui/build.ps1"), "-Task", "Test",
                   "-PythonExecutable", marker["python"], "-DotnetExecutable", dotnet]
    log_path = logs / f"{name}.log"
    with log_path.open("w", encoding="utf-8") as output:
        code = subprocess.run(command, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT,
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"}, check=False).returncode
    print(f"[{name}] exit={code}; log={log_path}", flush=True)
    if code:
        # Synthetic diagnostics only; bounded output keeps failures reviewable.
        print("\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-65:]), flush=True)
    return code


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csharp", action="store_true", help="Run C# client tests after the Python lanes.")
    parser.add_argument("--_stage", choices=tuple(TIMEOUTS), help=argparse.SUPPRESS)
    parser.add_argument("--_logs", type=Path, help=argparse.SUPPRESS)
    options = parser.parse_args(argv)
    if options._stage:
        if options._logs is None:
            parser.error("Internal stage requires a log directory.")
        return _stage(options._stage, options._logs)
    run_id = uuid.uuid4().hex[:10]
    logs = FRONTEND_LOGS_DIR / "smoke" / run_id
    checkout = TEMP_DIR / "winui-smoke" / run_id
    logs.mkdir(parents=True, exist_ok=False)
    try:
        marker = create_snapshot(ROOT, checkout, python=Path(sys.executable))
        (logs / "snapshot.json").write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
        print(f"Smoke source: {checkout}\nReports: {logs}", flush=True)
        return run_stages(checkout, logs, csharp=options.csharp)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Smoke checks could not complete: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    raise SystemExit(main())
