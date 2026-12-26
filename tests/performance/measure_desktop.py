"""Isolated, opt-in desktop responsiveness measurements.

Each measured launch runs from a text-only source snapshot in its own temporary
application root.  The default CLI never connects to the real project data,
starts a worker, or sends a network request.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping


_SCENARIOS = tuple(f"S{index}" for index in range(8))
_TEXT_EXTENSIONS = frozenset(
    {
        ".py", ".json", ".txt", ".qss", ".svg", ".xml", ".yaml", ".yml",
        ".toml", ".ini", ".cfg", ".csv", ".tsv", ".properties", ".md",
        ".dic", ".aff",
    }
)
_SOURCE_DIRS = frozenset(
    {
        "gui", "core", "subforge_app", "whisper_transcribe", "media_source",
        "media_sink", "resources",
    }
)
_SOURCE_SUFFIXES = (".py", ".json", ".txt", ".qss", ".svg", ".xml", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".csv", ".tsv", ".properties", ".md", ".dic", ".aff")
_METRIC_KEY = re.compile(r"^[a-z][a-z0-9_.-]{0,95}$")


class SourceCopyError(ValueError):
    """The requested source snapshot contains an unsafe or non-text file."""


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _relative_source(root: Path, raw: str | os.PathLike[str]) -> Path | None:
    """Validate a git-listed path, returning None for paths outside the allowlist."""
    candidate_text = os.fspath(raw)
    candidate = Path(candidate_text)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise SourceCopyError("source_path_escape")
    normalized = Path(*[part for part in candidate.parts if part not in ("", ".")])
    if not normalized.parts or normalized.parts[0].casefold() == "local_data":
        return None
    if normalized.as_posix().casefold() != "main.py" and normalized.parts[0].casefold() not in _SOURCE_DIRS:
        return None
    if normalized.suffix.casefold() not in _TEXT_EXTENSIONS:
        return None

    absolute = root / normalized
    cursor = root
    for part in normalized.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise SourceCopyError("source_symlink")
    try:
        resolved = absolute.resolve(strict=True)
    except FileNotFoundError:
        return None
    if not _inside(resolved, root.resolve()):
        raise SourceCopyError("source_path_escape")
    return normalized


def _git_source_paths(root: Path) -> list[str]:
    """Return tracked plus non-ignored working-tree paths, including staged edits."""
    completed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        return [item.decode("utf-8", errors="strict") for item in completed.stdout.split(b"\0") if item]
    except UnicodeDecodeError as exc:
        raise SourceCopyError("source_path_encoding") from exc


def copy_source_snapshot(
    root: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    source_paths: Iterable[str | os.PathLike[str]] | None = None,
) -> list[str]:
    """Copy only allowlisted, UTF-8 text source files into an isolated app root."""
    source_root = Path(root).resolve(strict=True)
    target_root = Path(destination).resolve()
    target_root.mkdir(parents=True, exist_ok=True)
    paths = _git_source_paths(source_root) if source_paths is None else source_paths
    copied: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        relative = _relative_source(source_root, raw)
        if relative is None:
            continue
        key = relative.as_posix()
        if key in seen:
            continue
        seen.add(key)
        source = source_root / relative
        try:
            payload = source.read_bytes()
        except OSError as exc:
            raise SourceCopyError("source_read_failed") from exc
        if b"\0" in payload:
            raise SourceCopyError("source_binary_nul")
        try:
            payload.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise SourceCopyError("source_not_utf8") from exc
        destination_path = target_root / relative
        if not _inside(destination_path.resolve(), target_root):
            raise SourceCopyError("destination_path_escape")
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        destination_path.write_bytes(payload)
        copied.append(key)
    return copied


def qsettings_identity(pid: int, seed: str | None = None) -> tuple[str, str]:
    """Stable, non-user QSettings names isolated per measurement child."""
    token = (seed or uuid.uuid4().hex).lower()
    if not re.fullmatch(r"[a-f0-9]{8,64}", token):
        raise ValueError("invalid_qsettings_seed")
    suffix = f"Perf-{int(pid)}-{token[:12]}"
    return f"LinguaForge-{suffix}", f"UserSettings-{suffix}"


def _percentile(values: Iterable[float], quantile: float) -> float | None:
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return None
    q = min(1.0, max(0.0, float(quantile)))
    position = (len(ordered) - 1) * q
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return ordered[low]
    fraction = position - low
    return ordered[low] + (ordered[high] - ordered[low]) * fraction


def summarize_samples(samples: Iterable[float]) -> dict[str, float | int | None]:
    values = [float(value) for value in samples]
    if not values:
        return {"median": None, "p95": None, "max": None, "repeat": 0}
    return {
        "median": float(statistics.median(values)),
        "p95": float(_percentile(values, 0.95)),
        "max": float(max(values)),
        "repeat": len(values),
    }


def _safe_trace_lines(path: Path) -> list[str]:
    """Keep only bounded, non-path event names and numeric trace fields."""
    output: list[str] = []
    if not path.is_file():
        return output
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return output
    for line in lines:
        try:
            event = json.loads(line)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(event, Mapping):
            continue
        sanitized: dict[str, Any] = {}
        for name_key in ("event", "name", "kind"):
            value = event.get(name_key)
            if isinstance(value, str) and _METRIC_KEY.fullmatch(value):
                sanitized[name_key] = value
        for key, value in event.items():
            if key in {"event", "name", "kind"} or not isinstance(key, str) or not _METRIC_KEY.fullmatch(key):
                continue
            if isinstance(value, bool):
                sanitized[key] = value
            elif isinstance(value, (int, float)) and math.isfinite(float(value)):
                sanitized[key] = value
        if sanitized:
            output.append(json.dumps(sanitized, sort_keys=True, separators=(",", ":")))
    return output


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")


def _performance_dir() -> Path:
    repository_root = Path(__file__).resolve().parents[2]
    if str(repository_root) not in sys.path:
        sys.path.insert(0, str(repository_root))
    from subforge_app import local_data_paths

    configured = getattr(local_data_paths, "PERFORMANCE_DIR", None)
    if configured is not None:
        return Path(configured)
    return Path(local_data_paths.LOCAL_DATA_DIR) / "logs" / "performance"


def _launch_one(
    *,
    source_root: Path,
    scenario: str,
    run_number: int,
    warmup: bool,
    diagnostics: bool,
    artifacts_root: Path,
) -> tuple[dict[str, Any], list[str]]:
    with tempfile.TemporaryDirectory(prefix="linguaforge-measure-") as temp_name:
        temporary = Path(temp_name).resolve()
        app_root = temporary / "app"
        app_root.mkdir()
        copied = copy_source_snapshot(source_root, app_root)
        harness = app_root / "tests" / "performance" / "measure_desktop.py"
        harness.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path(__file__).resolve(), harness)
        # Keep this count in the parent result without ever serializing source paths.
        source_count = len(copied)
        child_result = app_root / "local_data" / "performance_child.json"
        child_result.parent.mkdir(parents=True, exist_ok=True)
        origin_ns = time.perf_counter_ns()
        child_env = os.environ.copy()
        child_env["LINGUAFORGE_PERF"] = "1" if diagnostics else "0"
        child_env["LINGUAFORGE_PERF_SCENARIO"] = scenario
        child_env["LINGUAFORGE_PERF_RUN"] = str(run_number)
        child_env["LINGUAFORGE_PERF_WARMUP"] = "1" if warmup else "0"
        child_env["LINGUAFORGE_PERF_QSETTINGS_SEED"] = uuid.uuid4().hex
        child_env["TMP"] = str(app_root / "local_data" / "temp")
        child_env["TEMP"] = child_env["TMP"]
        child_env["TMPDIR"] = child_env["TMP"]
        isolated_home = str(app_root / "local_data" / "home")
        Path(isolated_home).mkdir(parents=True, exist_ok=True)
        child_env["USERPROFILE"] = isolated_home
        child_env["HOME"] = isolated_home
        child_env["APPDATA"] = str(app_root / "local_data" / "appdata" / "roaming")
        child_env["LOCALAPPDATA"] = str(app_root / "local_data" / "appdata" / "local")
        child_env["XDG_CONFIG_HOME"] = str(app_root / "local_data" / "config-home")
        child_env["XDG_CACHE_HOME"] = str(app_root / "local_data" / "cache-home")
        completed = subprocess.run(
            [
                sys.executable,
                str(harness),
                "--child",
                "--scenario",
                scenario,
                "--clock-origin-ns",
                str(origin_ns),
                "--result",
                str(child_result),
            ],
            cwd=app_root,
            env=child_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=240,
            check=False,
        )
        # Captured diagnostics remain transient with this source snapshot. They
        # are deliberately not copied into the persistent measurement report.
        (app_root / "local_data" / "child.stdout.bin").write_bytes(completed.stdout or b"")
        (app_root / "local_data" / "child.stderr.bin").write_bytes(completed.stderr or b"")
        result: dict[str, Any]
        if not child_result.is_file():
            result = {
                "scenario": scenario,
                "run": run_number,
                "warmup": warmup,
                "status": "failed",
                "failure": "child_process_failed",
                "values": {},
                "child_exit_code": completed.returncode,
            }
        else:
            try:
                loaded = json.loads(child_result.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                loaded = None
            if not isinstance(loaded, dict):
                result = {
                    "scenario": scenario,
                    "run": run_number,
                    "warmup": warmup,
                    "status": "failed",
                    "failure": "child_result_invalid",
                    "values": {},
                    "child_exit_code": completed.returncode,
                }
            else:
                child_status = str(loaded.get("status", "failed"))
                child_failure = loaded.get("failure") if isinstance(loaded.get("failure"), str) else None
                if completed.returncode != 0 and child_status == "ok":
                    child_status = "failed"
                    child_failure = "child_exit_nonzero"
                result = {
                    "scenario": scenario,
                    "run": run_number,
                    "warmup": warmup,
                    "status": child_status,
                    "failure": child_failure,
                    "exception_type": loaded.get("exception_type") if isinstance(loaded.get("exception_type"), str) else None,
                    "child_exit_code": completed.returncode,
                    "runtime": {
                        key: value
                        for key, value in loaded.get("runtime", {}).items()
                        if key in {"python", "pyqt", "qt"}
                        and isinstance(value, str)
                        and re.fullmatch(r"[A-Za-z0-9._+-]{1,40}", value)
                    },
                    "values": {
                        key: float(value)
                        for key, value in loaded.get("values", {}).items()
                        if isinstance(key, str)
                        and _METRIC_KEY.fullmatch(key)
                        and isinstance(value, (int, float))
                        and math.isfinite(float(value))
                    },
                }
        result["source_file_count"] = source_count
        trace_path = app_root / "local_data" / "logs" / "performance" / "trace.jsonl"
        if not trace_path.exists():
            trace_path = app_root / "local_data" / "performance" / "trace.jsonl"
        trace_lines = _safe_trace_lines(trace_path)
        if trace_lines:
            trace_dir = artifacts_root / "trace"
            trace_dir.mkdir(parents=True, exist_ok=True)
            trace_file = trace_dir / f"{scenario.lower()}-run-{run_number:03d}{'-warmup' if warmup else ''}.jsonl"
            trace_file.write_text("\n".join(trace_lines) + "\n", encoding="utf-8")
        metrics_dir = artifacts_root / "metrics"
        metrics_dir.mkdir(parents=True, exist_ok=True)
        metric_name = f"{scenario.lower()}-run-{run_number:03d}{'-warmup' if warmup else ''}.json"
        (metrics_dir / metric_name).write_text(
            json.dumps(result, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        return result, trace_lines


def run_parent(args: argparse.Namespace) -> int:
    source_root = Path(__file__).resolve().parents[2]
    if str(source_root) not in sys.path:
        sys.path.insert(0, str(source_root))
    scenarios = _SCENARIOS if args.scenario == "all" else (args.scenario,)
    performance_dir = _performance_dir()
    output_path = Path(args.output).expanduser() if args.output else performance_dir / f"{_timestamp()}.json"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_root = performance_dir / f"{output_path.stem}-artifacts"
    artifact_root.mkdir(parents=True, exist_ok=True)

    raw_runs: list[dict[str, Any]] = []
    stop = False
    for scenario in scenarios:
        # Each launch owns a fresh source copy, QSettings identity and user-data root.
        for run_number, warmup in [(0, True), *[(index, False) for index in range(1, args.repeat + 1)]]:
            try:
                result, _ = _launch_one(
                    source_root=source_root,
                    scenario=scenario,
                    run_number=run_number,
                    warmup=warmup,
                    diagnostics=args.diagnostics == "on",
                    artifacts_root=artifact_root,
                )
            except SourceCopyError:
                result = {
                    "scenario": scenario,
                    "run": run_number,
                    "warmup": warmup,
                    "status": "failed",
                    "failure": "source_snapshot_rejected",
                    "exception_type": "SourceCopyError",
                    "runtime": {},
                    "values": {},
                }
            except subprocess.TimeoutExpired:
                result = {
                    "scenario": scenario,
                    "run": run_number,
                    "warmup": warmup,
                    "status": "failed",
                    "failure": "child_timeout",
                    "exception_type": "TimeoutExpired",
                    "runtime": {},
                    "values": {},
                }
            raw_runs.append(result)
            if result["status"] != "ok":
                stop = True
                break
        if stop:
            break

    aggregates: dict[str, dict[str, Any]] = {}
    for scenario in scenarios:
        runs = [item for item in raw_runs if item["scenario"] == scenario and not item["warmup"]]
        keys = sorted({key for item in runs for key in item["values"]})
        aggregates[scenario] = {
            key: summarize_samples(
                item["values"][key] for item in runs if key in item["values"]
            )
            for key in keys
        }
    document = {
        "schema_version": 1,
        "created_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scenario": args.scenario,
        "diagnostics": args.diagnostics,
        "repeat": args.repeat,
        "measurement_probe": {"heartbeat_interval_ms": 20, "independent_of_diagnostics": True},
        "statistics": aggregates,
        "raw_runs": raw_runs,
    }
    output_path.write_text(
        json.dumps(document, ensure_ascii=True, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"performance measurement written: {output_path.name}")
    if not all(run["status"] == "ok" for run in raw_runs):
        for run in raw_runs:
            if run["status"] != "ok":
                print(f"measurement failed: {run['scenario']} {run.get('failure') or 'unknown'} {run.get('exception_type') or ''}".rstrip())
                break
        return 1
    return 0


def _install_write_guard(app_root: Path) -> None:
    allowed_root = app_root.resolve()

    def audit(event: str, args: tuple[Any, ...]) -> None:
        if event == "socket.connect":
            raise PermissionError("measurement_network_disabled")
        if event == "subprocess.Popen":
            raise PermissionError("measurement_process_creation_disabled")
        candidates: list[Any] = []
        if event == "open" and args:
            mode = args[1] if len(args) > 1 else "r"
            flags = args[2] if len(args) > 2 else 0
            writing = (
                isinstance(mode, str) and any(flag in mode for flag in "wax+")
            ) or bool(isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            if writing:
                candidates.append(args[0])
        elif event in {"os.remove", "os.unlink", "os.mkdir", "os.rmdir", "os.chmod", "os.chown", "os.truncate"} and args:
            candidates.append(args[0])
        elif event in {"os.rename", "os.replace"} and len(args) >= 2:
            candidates.extend(args[:2])
        elif event in {"os.link", "os.symlink"} and len(args) >= 2:
            candidates.extend(args[:2])
        for candidate in candidates:
            if isinstance(candidate, int):
                continue
            try:
                resolved = Path(os.fsdecode(candidate)).resolve()
            except (OSError, TypeError, ValueError):
                raise PermissionError("measurement_write_path_rejected") from None
            if not _inside(resolved, allowed_root):
                raise PermissionError("measurement_write_path_rejected")

    sys.addaudithook(audit)


def _block_external_io() -> dict[str, Any]:
    """Prevent a child measurement from launching tools or opening sockets."""
    originals: dict[str, Any] = {
        "socket_connect": socket.socket.connect,
        "socket_connect_ex": socket.socket.connect_ex,
        "create_connection": socket.create_connection,
        "popen_class": subprocess.Popen,
        "subprocess": {},
    }

    def denied(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("measurement_external_io_disabled")

    socket.socket.connect = denied  # type: ignore[method-assign]
    socket.socket.connect_ex = denied  # type: ignore[method-assign]
    socket.create_connection = denied  # type: ignore[assignment]
    # Keep Popen a class for asyncio's Windows inheritance; the audit hook above
    # blocks construction without changing that standard-library API shape.
    for name in ("run", "call", "check_call", "check_output"):
        originals["subprocess"][name] = getattr(subprocess, name)
        setattr(subprocess, name, denied)
    return originals


def _restore_subprocess_run(originals: Mapping[str, Any], run: Any) -> None:
    # Restore only the test seam; process creation remains prohibited until exit.
    subprocess.run = run  # type: ignore[assignment]


def _process_memory_mb() -> tuple[float | None, float | None]:
    if os.name != "nt":
        return None, None
    try:
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
            wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        handle = kernel32.GetCurrentProcess()
        ok = psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
        if not ok:
            return None, None
        divisor = 1024.0 * 1024.0
        return counters.WorkingSetSize / divisor, counters.PeakWorkingSetSize / divisor
    except Exception:
        return None, None


def _format_timestamp(total_seconds: int) -> str:
    seconds, millis = divmod(total_seconds * 1000, 1000)
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _write_srt(path: Path, cues: int, source_text: str = "synthetic cue") -> None:
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        for index in range(cues):
            start = index * 2
            stream.write(
                f"{index + 1}\n{_format_timestamp(start)} --> "
                f"{_format_timestamp(start + 1)}\n{source_text} {index % 17}\n\n"
            )


def _metric_name(scenario: str, operation: str, field: str = "duration_ms") -> str:
    return f"{scenario.lower()}.{operation}.{field}"


class _WindowProbe:
    def __init__(self, window: Any, origin_ns: int, values: dict[str, float]):
        from PyQt5.QtCore import QEvent, QObject

        class Filter(QObject):
            def eventFilter(self, watched: Any, event: Any) -> bool:
                if watched is window and event.type() == QEvent.Paint and "s0.first_paint_ms" not in values:
                    values["s0.first_paint_ms"] = (time.perf_counter_ns() - origin_ns) / 1_000_000
                return False

        self.filter = Filter(window)
        window.installEventFilter(self.filter)


def _child_main(args: argparse.Namespace) -> int:
    app_root = Path.cwd().resolve()
    if not _inside(Path(__file__).resolve(), app_root):
        raise RuntimeError("child_root_invalid")
    os.environ["TMP"] = str(app_root / "local_data" / "temp")
    os.environ["TEMP"] = os.environ["TMP"]
    os.environ["TMPDIR"] = os.environ["TMP"]
    isolated_home = app_root / "local_data" / "home"
    isolated_home.mkdir(parents=True, exist_ok=True)
    os.environ["USERPROFILE"] = str(isolated_home)
    os.environ["HOME"] = str(isolated_home)
    (app_root / "local_data" / "temp").mkdir(parents=True, exist_ok=True)
    for directory in (
        app_root / "local_data" / "appdata" / "roaming",
        app_root / "local_data" / "appdata" / "local",
        app_root / "local_data" / "config-home",
        app_root / "local_data" / "cache-home",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    os.environ["APPDATA"] = str(app_root / "local_data" / "appdata" / "roaming")
    os.environ["LOCALAPPDATA"] = str(app_root / "local_data" / "appdata" / "local")
    os.environ["XDG_CONFIG_HOME"] = str(app_root / "local_data" / "config-home")
    os.environ["XDG_CACHE_HOME"] = str(app_root / "local_data" / "cache-home")
    tempfile.tempdir = str(app_root / "local_data" / "temp")
    sys.dont_write_bytecode = True
    _install_write_guard(app_root)
    io_originals = _block_external_io()
    blocked_run = subprocess.run

    values: dict[str, float] = {}
    runtime: dict[str, str] = {"python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"}
    status = "ok"
    failure: str | None = None
    started_cpu = time.process_time()
    origin_ns = int(args.clock_origin_ns)
    exception_type: str | None = None
    callback_samples: dict[str, list[float]] = {}
    app = None
    window = None
    heartbeat_intervals: list[float] = []
    heartbeat_last_ns: int | None = None
    try:
        # Assign a process-specific native settings namespace before main imports it.
        if str(app_root) not in sys.path:
            sys.path.insert(0, str(app_root))
        from subforge_app import user_settings

        namespace_seed = os.environ.get("LINGUAFORGE_PERF_QSETTINGS_SEED", "")
        org, app_name = qsettings_identity(os.getpid(), namespace_seed)
        user_settings._QSETTINGS_ORG = org
        user_settings._QSETTINGS_APP = app_name

        from PyQt5.QtCore import PYQT_VERSION_STR, QT_VERSION_STR, QEvent, QObject, QTimer
        from PyQt5.QtWidgets import QApplication
        from PyQt5.QtCore import QSettings

        import main
        import gui.main_window as main_window_module
        import gui.pages.online_video_page as online_video_module
        import gui.pages.whisper_transcribe_page as whisper_module

        main_window_module._QSETTINGS_ORG = org
        main_window_module._QSETTINGS_APP = f"MainWindow-{app_name}"
        online_video_module.OnlineVideoPage._known_temp_roots = staticmethod(lambda: [])

        def isolated_download_dir() -> str:
            path = app_root / "local_data" / "downloads"
            path.mkdir(parents=True, exist_ok=True)
            return str(path)

        online_video_module.OnlineVideoPage._default_output_dir = staticmethod(isolated_download_dir)
        whisper_scratch = app_root / "local_data" / "temp" / "whisper"
        whisper_scratch.mkdir(parents=True, exist_ok=True)
        whisper_module.scratch_root = lambda: whisper_scratch
        runtime["pyqt"] = PYQT_VERSION_STR
        runtime["qt"] = QT_VERSION_STR
        # Avoid auto-created network checks. The component page itself stays real.
        main.MainWindow._schedule_api_connection_check = lambda self: None
        main.MainWindow._queue_component_update_auto_check = lambda self: None
        main._enable_high_dpi()
        app = QApplication(["LinguaForge-Performance"])
        app.setOrganizationName(org)
        app.setApplicationName(app_name)
        app.setQuitOnLastWindowClosed(False)
        trace = None
        try:
            from subforge_app import performance_trace as trace_module

            trace = trace_module
            trace.start_gui_heartbeat(app)
        except ImportError:
            trace = None

        main._run_startup_maintenance()
        main.apply_fluent_theme(app, main._load_theme_pref())
        window = main.MainWindow(defer_startup=True)
        _WindowProbe(window, origin_ns, values)

        def heartbeat() -> None:
            nonlocal heartbeat_last_ns
            now = time.perf_counter_ns()
            if heartbeat_last_ns is not None:
                heartbeat_intervals.append((now - heartbeat_last_ns) / 1_000_000)
            heartbeat_last_ns = now

        heartbeat_timer = QTimer(app)
        heartbeat_timer.setInterval(20)
        queued_probe_ns = time.perf_counter_ns()

        finished = {"ready": False, "scenario_started": False, "done": False}

        def fail(code: str, error_type: str | None = None) -> None:
            nonlocal status, failure, exception_type
            status, failure = "failed", code
            if error_type:
                safe_name = re.sub(r"[^A-Za-z0-9_]", "", error_type)[:80]
                exception_type = safe_name or "Exception"
            finished["done"] = True
            app.quit()

        def unhandled_exception(exc_type: Any, _exc: Any, _tb: Any) -> None:
            fail("uncaught_qt_callback", getattr(exc_type, "__name__", "Exception"))

        sys.excepthook = unhandled_exception

        def guard_slot(stage: str, callback: Any) -> Any:
            def run(*slot_args: Any) -> Any:
                started = time.perf_counter_ns()
                try:
                    return callback(*slot_args)
                except Exception as exc:
                    fail(stage, type(exc).__name__)
                    return None
                finally:
                    elapsed = (time.perf_counter_ns() - started) / 1_000_000
                    scenario_key = stage.split(".", 1)[0].lower()
                    if re.fullmatch(r"s[0-7]", scenario_key):
                        callback_samples.setdefault(scenario_key, []).append(elapsed)

            return run

        heartbeat_timer.timeout.connect(guard_slot("heartbeat.measurement", heartbeat))
        heartbeat_timer.start()
        QTimer.singleShot(
            0,
            guard_slot(
                "startup.queued_probe",
                lambda: values.setdefault(
                    "desktop.queued_probe_latency_ms",
                    (time.perf_counter_ns() - queued_probe_ns) / 1_000_000,
                ),
            ),
        )

        deadline = QTimer(app)
        deadline.setInterval(100)

        def check_readiness() -> None:
            if finished["done"]:
                return
            if time.perf_counter_ns() - origin_ns > 60_000_000_000:
                fail("startup_deadline")
                return
            if (getattr(window, "_startup_complete", False) and window.workspace_page.isEnabled()
                    and window.isVisible()):
                if not finished["ready"]:
                    finished["ready"] = True
                    values["desktop.home_ready_ms"] = (time.perf_counter_ns() - origin_ns) / 1_000_000
                if not finished["scenario_started"]:
                    finished["scenario_started"] = True
                    deadline.stop()
                    QTimer.singleShot(0, guard_slot(f"{args.scenario}.dispatch", lambda: _run_scenario(args.scenario, window, app, values, origin_ns, trace, guard_slot)))

        deadline.timeout.connect(guard_slot("startup.readiness", check_readiness))
        deadline.start()
        window.show_when_ready()
        QTimer.singleShot(0, guard_slot("startup.readiness", check_readiness))

        app.exec_()
        heartbeat_timer.stop()
        if not finished["done"]:
            # Scenario completion calls quit after all scheduled measurement slots.
            pass
        if not finished["ready"] and status == "ok":
            status, failure = "failed", "startup_not_ready"
        for scenario_key, samples in callback_samples.items():
            if samples:
                values[f"{scenario_key}.callback_max_ms"] = max(samples)
                values[f"{scenario_key}.callback_count"] = float(len(samples))
        if heartbeat_intervals:
            summary = summarize_samples(heartbeat_intervals)
            values["desktop.heartbeat_interval_median_ms"] = float(summary["median"] or 0)
            values["desktop.heartbeat_interval_p95_ms"] = float(summary["p95"] or 0)
            values["desktop.heartbeat_interval_max_ms"] = float(summary["max"] or 0)
            values["desktop.heartbeat_count"] = float(len(heartbeat_intervals))
        cpu_seconds = max(0.0, time.process_time() - started_cpu)
        values["desktop.cpu_seconds"] = cpu_seconds
        current_mb, peak_mb = _process_memory_mb()
        if current_mb is not None:
            values["desktop.working_set_mb"] = current_mb
        if peak_mb is not None:
            values["desktop.peak_working_set_mb"] = peak_mb
    except Exception:
        status, failure = "failed", "child_setup_failed"
        error = sys.exc_info()[1]
        exception_type = re.sub(r"[^A-Za-z0-9_]", "", type(error).__name__)[:80] if error is not None else "Exception"
    finally:
        try:
            if window is not None:
                window.close()
        except Exception:
            pass
        try:
            if app is not None:
                app.processEvents()
        except Exception:
            pass
        # Match the desktop entry point: destroy the widget tree before Qt's
        # global widget registry is torn down at interpreter shutdown.
        if window is not None:
            from PyQt5 import sip

            if not sip.isdeleted(window):
                sip.delete(window)
        try:
            from PyQt5.QtCore import QSettings

            QSettings(org, app_name).clear()
            QSettings(org, app_name).sync()
            QSettings(org, f"MainWindow-{app_name}").clear()
            QSettings(org, f"MainWindow-{app_name}").sync()
            QSettings().clear()
            QSettings().sync()
        except Exception:
            pass
        try:
            if "trace" in locals() and trace is not None:
                trace.shutdown(timeout=1.0)
        except Exception:
            pass
        # Untrusted product shutdown hooks must not acquire real process/network IO.
        subprocess.run = blocked_run  # type: ignore[assignment]

    result_path = Path(args.result)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(
        json.dumps(
            {
                "status": status,
                "failure": failure,
                "exception_type": exception_type,
                "scenario": args.scenario,
                "runtime": runtime,
                "values": values,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )
    return 0 if status == "ok" else 2


def _record(values: dict[str, float], scenario: str, operation: str, started_ns: int, field: str = "duration_ms") -> None:
    values[_metric_name(scenario, operation, field)] = (time.perf_counter_ns() - started_ns) / 1_000_000


def _schedule_sequence(app: Any, scenario: str, stages: list[tuple[str, Any]], done: Any, guard_slot: Any) -> None:
    """Run each operation in a distinct GUI callback, preserving event pumping."""
    from PyQt5.QtCore import QTimer

    def next_stage(index: int = 0) -> None:
        if index >= len(stages):
            done()
            return
        name, callback = stages[index]

        def execute() -> None:
            callback()
            QTimer.singleShot(0, guard_slot(f"{scenario}.{name}", lambda: next_stage(index + 1)))

        QTimer.singleShot(0, guard_slot(f"{scenario}.{name}", execute))

    QTimer.singleShot(0, guard_slot(f"{scenario}.start", next_stage))


def _run_scenario(scenario: str, window: Any, app: Any, values: dict[str, float], origin_ns: int, trace: Any, guard_slot: Any) -> None:
    from PyQt5.QtCore import QTimer

    if trace is not None:
        trace.mark(f"measurement.{scenario.lower()}.begin")
    if scenario == "S0":
        _scenario_s0(window, app, values, done=app.quit, guard_slot=guard_slot)
    elif scenario == "S1":
        _scenario_s1(window, values, done=app.quit, guard_slot=guard_slot)
    elif scenario == "S2":
        _scenario_s2(window, values, done=app.quit, guard_slot=guard_slot)
    elif scenario == "S3":
        _scenario_s3(window, app, values, done=app.quit, guard_slot=guard_slot)
    elif scenario == "S4":
        _scenario_s4(window, values, done=app.quit, guard_slot=guard_slot)
    elif scenario == "S5":
        _scenario_s5(window, app, values, done=app.quit, guard_slot=guard_slot)
    elif scenario == "S6":
        _scenario_s6(window, values, done=app.quit, guard_slot=guard_slot)
    elif scenario == "S7":
        _scenario_s7(window, app, values, done=app.quit, guard_slot=guard_slot)
    else:
        QTimer.singleShot(0, app.quit)


def _scenario_s0(window: Any, app: Any, values: dict[str, float], done: Any, guard_slot: Any) -> None:
    stages: list[tuple[str, Any]] = []
    stack = window.stackedWidget
    pages = [stack.widget(index) for index in range(stack.count())]
    for _index, page in enumerate(pages):
        def switch_first(page: Any = page, index: int = _index) -> None:
            started = time.perf_counter_ns()
            window.switchTo(page)
            values[f"s0.page_{index:02d}_switch_first_ms"] = (time.perf_counter_ns() - started) / 1_000_000
            app.processEvents()

        def switch_again(page: Any = page, index: int = _index) -> None:
            started = time.perf_counter_ns()
            window.switchTo(page)
            values[f"s0.page_{index:02d}_switch_again_ms"] = (time.perf_counter_ns() - started) / 1_000_000
            app.processEvents()

        stages.extend((("page_first", switch_first), ("page_again", switch_again)))

    def title_input() -> None:
        edit = window.bili_upload_page.source_form.title_edit
        sample = "Synthetic performance title 0123456789"
        edit.clear()
        durations: list[float] = []
        for index in range(1, len(sample) + 1):
            started = time.perf_counter_ns()
            edit.setText(sample[:index])
            durations.append((time.perf_counter_ns() - started) / 1_000_000)
        values["s0.title_input_total_ms"] = sum(durations)
        values["s0.title_input_event_count"] = float(len(durations))

    stages.append(("title_input", title_input))
    _schedule_sequence(app, "S0", stages, done, guard_slot)


def _rules(count: int) -> list[Any]:
    from core.terms.matching import Rule

    return [Rule(source=f"source-token-{index:04d}", target=f"target-token-{index:04d}") for index in range(count)]


def _scenario_s1(window: Any, values: dict[str, float], done: Any, guard_slot: Any) -> None:
    from core.terms.matching import apply_pre_replacements
    from gui.document_manager import DocumentManager
    from core.subtitles.model import TranslationInput

    root = Path.cwd() / "local_data" / "temp" / f"s1-{uuid.uuid4().hex}"
    root.mkdir(parents=True, exist_ok=True)
    cases = ((1000, 123), (1000, 1000), (10000, 123), (10000, 1000))
    case_iter = iter(cases)

    def next_case() -> None:
        try:
            cues, rule_count = next(case_iter)
        except StopIteration:
            done()
            return
        case_name = f"c{cues}_r{rule_count}"
        path = root / f"{case_name}.srt"
        rules = _rules(rule_count)
        _write_srt(path, cues, f"source-token-{(cues + rule_count) % rule_count:04d}")
        manager = DocumentManager()
        started = time.perf_counter_ns()
        added = manager.import_paths([str(path)])
        values[f"s1.{case_name}.import_ms"] = (time.perf_counter_ns() - started) / 1_000_000
        document = manager.get(added[0]) if added else None
        if document is None:
            raise RuntimeError("s1_import_failed")
        started = time.perf_counter_ns()
        document.apply_source_rules(rules)
        values[f"s1.{case_name}.apply_source_rules_ms"] = (time.perf_counter_ns() - started) / 1_000_000
        started = time.perf_counter_ns()
        snapshot = TranslationInput.from_document(document)
        values[f"s1.{case_name}.translation_input_ms"] = (time.perf_counter_ns() - started) / 1_000_000
        values[f"s1.{case_name}.frozen_cue_count"] = float(len(snapshot.subtitles))
        sample = "synthetic source-token-0000 line"
        started = time.perf_counter_ns()
        for _ in range(min(cues, 1000)):
            apply_pre_replacements(sample, rules)
        values[f"s1.{case_name}.pure_match_1000_calls_ms"] = (time.perf_counter_ns() - started) / 1_000_000
        from PyQt5.QtCore import QTimer

        QTimer.singleShot(0, guard_slot("S1.next_case", next_case))

    from PyQt5.QtCore import QTimer

    QTimer.singleShot(0, guard_slot("S1.next_case", next_case))


def _scenario_s2(window: Any, values: dict[str, float], done: Any, guard_slot: Any) -> None:
    from core.terms.matching import Rule
    from core.subtitles.model import TranslationInput
    from gui.document_manager import DocumentManager

    root = Path.cwd() / "local_data" / "temp" / f"s2-{uuid.uuid4().hex}"
    root.mkdir(parents=True, exist_ok=True)
    for file_count in (10, 100):
        case_name = f"f{file_count}_c1000"
        paths: list[str] = []
        for index in range(file_count):
            path = root / f"{case_name}-{index:03d}.srt"
            _write_srt(path, 1000, "synthetic subtitle cue")
            paths.append(str(path))
        manager = DocumentManager()
        started = time.perf_counter_ns()
        added = manager.import_paths(paths)
        values[f"s2.{case_name}.import_ms"] = (time.perf_counter_ns() - started) / 1_000_000
        started = time.perf_counter_ns()
        frozen = [TranslationInput.from_document(manager.get(path)) for path in added if manager.get(path) is not None]
        values[f"s2.{case_name}.freeze_ms"] = (time.perf_counter_ns() - started) / 1_000_000
        values[f"s2.{case_name}.file_count"] = float(len(frozen))
        values[f"s2.{case_name}.cue_count"] = float(sum(len(item.subtitles) for item in frozen))
    done()


def _scenario_s3(window: Any, app: Any, values: dict[str, float], done: Any, guard_slot: Any) -> None:
    from media_source.models import DownloadSelection, MediaInfo
    from media_sink.models import ArchiveMeta, UploadSelection, UploadProgress
    from gui.online_video_queue import DownloadTask, DownloadTaskState
    from gui.bili_upload_queue import UploadTask, UploadTaskState
    from media_source.models import MediaFormat, ProgressInfo
    from PyQt5.QtCore import QTimer

    class WorkerStub:
        is_paused = False

        def isRunning(self) -> bool:
            return True

        def cancel(self) -> None:
            return None

        def suspend_for_shutdown(self) -> None:
            return None

        def wait(self, _milliseconds: int = 0) -> bool:
            return True

    download_page = window.online_video_page
    upload_page = window.bili_upload_page
    download_page._task_persist_timer.stop()
    download_page._loading_tasks = True
    original_note_root = getattr(download_page._partials, "note_root", None)
    original_register = download_page._register_partial_metadata
    original_sync_producer = download_page._sync_whisper_producer
    if callable(original_note_root):
        download_page._partials.note_root = lambda *_args, **_kwargs: None
    download_page._register_partial_metadata = lambda *_args, **_kwargs: None
    download_page._sync_whisper_producer = lambda *_args, **_kwargs: None
    counts = (1, 100, 1000)
    phase: dict[str, Any] = {"index": 0, "count": 0, "started": 0, "ids": [], "upload_ids": []}

    def restore() -> None:
        download_page._loading_tasks = False
        download_page._task_persist_timer.stop()
        download_page._register_partial_metadata = original_register
        download_page._sync_whisper_producer = original_sync_producer
        if callable(original_note_root):
            download_page._partials.note_root = original_note_root

    def clear_previous_rows() -> None:
        for _task_id, row in tuple(download_page._task_rows.items()):
            download_page.task_container.removeWidget(row)
            row.deleteLater()
        download_page._task_rows.clear()
        download_page._rendered_states.clear()
        for _task_id, row in tuple(upload_page._task_rows.items()):
            upload_page.task_container.removeWidget(row)
            row.deleteLater()
        upload_page._task_rows.clear()
        upload_page._rendered_states.clear()
        upload_page._rendered_phases.clear()
        download_queue = download_page.queue
        upload_queue = upload_page.queue
        download_queue._tasks.clear()
        download_queue._order.clear()
        download_queue._pending.clear()
        upload_queue._tasks.clear()
        upload_queue._order.clear()
        upload_queue._pending.clear()
        download_page._repaint_timer.stop()

    def setup_count(count: int) -> None:
        clear_previous_rows()
        media = MediaInfo(
            source_url="https://performance.invalid/item",
            media_id="synthetic-item",
            title="Synthetic task",
            duration_seconds=1.0,
            formats=(MediaFormat("v", "https://performance.invalid/media", "mp4", vcodec="h264", acodec="aac"),),
        )
        selection = DownloadSelection("v", None, "mp4")
        upload_meta = ArchiveMeta(title="Synthetic task", tid=1, copyright=1)
        upload_selection = UploadSelection(video_path=str(Path.cwd() / "local_data" / "temp" / "synthetic.mp4"))
        phase["count"] = count
        phase["ids"] = []
        phase["upload_ids"] = []
        phase["started"] = time.perf_counter_ns()
        QTimer.singleShot(
            0,
            guard_slot(
                "S3.setup_row",
                lambda: add_row(0, count, media, selection, upload_meta, upload_selection),
            ),
        )

    def add_row(index: int, count: int, media: Any, selection: Any, upload_meta: Any, upload_selection: Any) -> None:
        if index >= count:
            QTimer.singleShot(0, guard_slot("S3.flush", lambda: finish_setup(count)))
            return
        download_queue = download_page.queue
        upload_queue = upload_page.queue
        worker = WorkerStub()
        task_id = f"perf-download-{count}-{index:04d}"
        task = DownloadTask(
            task_id=task_id,
            key=f"perf-key-{count}-{index:04d}",
            media=media,
            selection=selection,
            output_dir=str(Path.cwd() / "local_data" / "temp"),
            filename=f"synthetic-{index:04d}.mp4",
            action="download",
            download_thumbnail=False,
            use_cookies=False,
            service=download_page.download_service,
            worker=worker,
            started=True,
            progress=ProgressInfo(phase="downloading", percent=0.0, downloaded_bytes=0, total_bytes=100),
        )
        download_queue._tasks[task_id] = task
        download_queue._order.append(task_id)
        upload_id = f"perf-upload-{count}-{index:04d}"
        upload_task = UploadTask(
            task_id=upload_id,
            meta=upload_meta,
            selection=upload_selection,
            service=None,
            worker=worker,
            started=True,
            progress=UploadProgress(phase="transfer", percent=0.0, uploaded_bytes=0, total_bytes=100),
        )
        upload_queue._tasks[upload_id] = upload_task
        upload_queue._order.append(upload_id)
        download_page._on_task_added(task_id)
        upload_page._on_task_added(upload_id)
        phase["ids"].append(task_id)
        phase["upload_ids"].append(upload_id)
        QTimer.singleShot(
            0,
            guard_slot(
                "S3.setup_row",
                lambda: add_row(index + 1, count, media, selection, upload_meta, upload_selection),
            ),
        )

    def finish_setup(count: int) -> None:
        ids = phase["ids"]
        upload_ids = phase["upload_ids"]
        values[f"s3.tasks_{count}.setup_ms"] = (time.perf_counter_ns() - phase["started"]) / 1_000_000
        for index, task_id in enumerate(ids[:10]):
            task = download_page.queue.task(task_id)
            task.progress = ProgressInfo(
                phase="downloading",
                percent=float(index + 1),
                downloaded_bytes=index + 1,
                total_bytes=100,
                filename=task.filename,
            )
            download_page.queue.task_updated.emit(task_id)
            upload_id = upload_ids[index]
            upload_task = upload_page.queue.task(upload_id)
            upload_task.progress = UploadProgress(
                phase="transfer",
                percent=float(index + 1),
                uploaded_bytes=index + 1,
                total_bytes=100,
                filename=upload_task.meta.title,
            )
            upload_page.queue.task_updated.emit(upload_id)
        values[f"s3.tasks_{count}.progress_events"] = float(min(count, 10) * 2)
        started = time.perf_counter_ns()
        download_page._flush_dirty_rows()
        upload_page._flush_dirty_rows()
        download_page.task_search_edit.setText("synthetic")
        download_page.task_sort_combo.setCurrentIndex(1)
        download_page._apply_task_list_controls()
        values[f"s3.tasks_{count}.flush_search_sort_ms"] = (time.perf_counter_ns() - started) / 1_000_000
        download_page._loading_tasks = False
        QTimer.singleShot(0, guard_slot("S3.persist", lambda: finish_persist(count)))

    def finish_persist(count: int) -> None:
        started = time.perf_counter_ns()
        download_page._persist_tasks()
        values[f"s3.tasks_{count}.persist_ms"] = (time.perf_counter_ns() - started) / 1_000_000
        download_page._loading_tasks = True
        for task in download_page.queue.tasks():
            task.worker = None
            task.started = False
            task.final_state = DownloadTaskState.CANCELLED
        for task in upload_page.queue.tasks():
            task.worker = None
            task.started = False
            task.final_state = UploadTaskState.CANCELLED
        download_page._repaint_timer.stop()
        QTimer.singleShot(0, guard_slot("S3.next_count", next_count))

    def next_count() -> None:
        try:
            count = counts[phase["index"]]
        except IndexError:
            restore()
            done()
            return
        phase["index"] += 1
        QTimer.singleShot(0, guard_slot("S3.case_prepare", lambda: setup_count(count)))

    QTimer.singleShot(0, guard_slot("S3.next_count", next_count))


def _scenario_s4(window: Any, values: dict[str, float], done: Any, guard_slot: Any) -> None:
    import subprocess as subprocess_module
    from PyQt5.QtCore import QTimer
    import gui.pages.whisper_transcribe_page as whisper_module

    page = window.whisper_transcribe_page
    root = Path.cwd() / "local_data" / "temp" / f"s4-{uuid.uuid4().hex}"
    root.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    now = time.time()
    for index in range(20):
        path = root / f"synthetic-{index:02d}.mp4"
        path.write_bytes(b"synthetic-media")
        stat = path.stat()
        paths.append(path)
        page._pending_monitor_files[str(path.resolve())] = (
            stat.st_size, stat.st_mtime_ns, now - 10, 0, 0.0
        )
    page._resolve_ffprobe_path = lambda: root / "ffprobe.exe"
    original_run = subprocess_module.run
    counts = {"calls": 0, "inflight": 0, "peak": 0}

    def timeout_run(command: Any, *args: Any, **kwargs: Any) -> Any:
        counts["calls"] += 1
        counts["inflight"] += 1
        counts["peak"] = max(counts["peak"], counts["inflight"])
        timeout = float(kwargs.get("timeout", 3))
        try:
            time.sleep(timeout)
            raise subprocess_module.TimeoutExpired(command, timeout)
        finally:
            counts["inflight"] -= 1

    started = time.perf_counter_ns()

    def trigger_check() -> None:
        nonlocal original_run
        subprocess_module.run = timeout_run
        try:
            page._check_pending_monitor_files()
        finally:
            subprocess_module.run = original_run
        _record(values, "S4", "pending_monitor_check", started)
        values["s4.ffprobe_calls"] = float(counts["calls"])
        values["s4.ffprobe_inflight_peak"] = float(counts["peak"])
        values["s4.pending_file_count"] = float(len(paths))
        done()

    # Enter through the event queue so the always-on GUI heartbeat measures the stall.
    QTimer.singleShot(0, guard_slot("S4.pending_monitor", trigger_check))


def _scenario_s5(window: Any, app: Any, values: dict[str, float], done: Any, guard_slot: Any) -> None:
    from PyQt5.QtCore import QTimer

    page = window.whisper_transcribe_page
    window.switchTo(page)
    page._switch_subpage("task")
    app.processEvents()
    values["s5.log_visible_before"] = float(page.log_area.isVisible())
    burst = [f"\x1b[32msynthetic log line {index:04d}\x1b[0m" for index in range(1000)]
    started = time.perf_counter_ns()
    for line in burst:
        page._append_log(line)
    values["s5.burst_1000_lines_ms"] = (time.perf_counter_ns() - started) / 1_000_000

    def stream() -> None:
        started_stream = time.perf_counter_ns()
        start_ns = time.perf_counter_ns()
        index = {"value": 0}
        timer = QTimer(app)
        timer.setInterval(100)

        def emit_ten() -> None:
            first = time.perf_counter_ns()
            for _ in range(10):
                page._append_log(f"\x1b[36msynthetic stream line {index['value']:05d}\x1b[0m")
                index["value"] += 1
            values["s5.stream_callback_{:03d}_ms".format(index["value"] // 10)] = (time.perf_counter_ns() - first) / 1_000_000
            if time.perf_counter_ns() - start_ns >= 60_000_000_000:
                timer.stop()
                values["s5.stream_60s_elapsed_ms"] = (time.perf_counter_ns() - started_stream) / 1_000_000
                values["s5.stream_line_count"] = float(index["value"])
                scope_started = time.perf_counter_ns()
                page._log_scope = str(Path.cwd() / "synthetic-scope")
                page._render_log_view()
                page._append_log("\x1b[33msynthetic scoped line\x1b[0m")
                values["s5.scope_switch_ms"] = (time.perf_counter_ns() - scope_started) / 1_000_000
                page._log_scope = None
                page._render_log_view()
                page.log_area.hide()
                app.processEvents()
                values["s5.log_visible_hidden"] = float(page.log_area.isVisible())
                page.log_area.show()
                app.processEvents()
                values["s5.log_visible_restored"] = float(page.log_area.isVisible())
                QTimer.singleShot(0, guard_slot("S5.complete", done))

        timer.timeout.connect(guard_slot("S5.log_stream", emit_ten))
        timer.start()

    QTimer.singleShot(0, guard_slot("S5.stream_start", stream))


def _scenario_s6(window: Any, values: dict[str, float], done: Any, guard_slot: Any) -> None:
    from PyQt5.QtCore import QTimer
    from media_source.download_task_store import DownloadTaskStore

    page = window.online_video_page
    store = DownloadTaskStore(Path.cwd() / "local_data" / "temp" / "s6-tasks.json")
    original_store = page._task_store
    original_save = store.save
    page._task_store = store
    calls = {"count": 0, "failures": 0}

    def slow_save(records: Any) -> None:
        time.sleep(0.5)
        calls["count"] += 1
        original_save(records)

    def fail_save(records: Any) -> None:
        time.sleep(0.5)
        calls["count"] += 1
        calls["failures"] += 1
        raise OSError("synthetic persistence failure")

    def restore_save(records: Any) -> None:
        time.sleep(0.5)
        calls["count"] += 1
        original_save(records)

    stages = (("slow", slow_save), ("failure", fail_save), ("recovery", restore_save))
    results: list[float] = []

    def run_stage(index: int = 0) -> None:
        if index >= len(stages):
            page._task_store = original_store
            values["s6.persist_call_count"] = float(calls["count"])
            values["s6.persist_failure_count"] = float(calls["failures"])
            values["s6.ui_response_median_ms"] = float(statistics.median(results)) if results else 0.0
            values["s6.failure_flag_after_recovery"] = float(page._persistence_error_reported)
            done()
            return
        name, save = stages[index]
        store.save = save
        started = time.perf_counter_ns()
        page._persist_tasks()
        elapsed = (time.perf_counter_ns() - started) / 1_000_000
        results.append(elapsed)
        values[f"s6.persist_{name}_ms"] = elapsed
        if name == "failure":
            values["s6.failure_flag_after_error"] = float(page._persistence_error_reported)
        # Record the synchronous UI caller return; save delay is intentionally
        # visible and no worker or cancellation race is introduced here.
        values[f"s6.ui_response_{name}_ms"] = (time.perf_counter_ns() - started) / 1_000_000
        QTimer.singleShot(0, guard_slot(f"S6.{name}", lambda: run_stage(index + 1)))

    QTimer.singleShot(0, guard_slot("S6.start", run_stage))


def _scenario_s7(window: Any, app: Any, values: dict[str, float], done: Any, guard_slot: Any) -> None:
    """Measure material edits and native restore without touching user data."""
    from qfluentwidgets import Theme
    from gui.fluent_theme import set_fluent_theme

    window.stackedWidget.setAnimationEnabled(False)
    window.switchTo(window.settings_page)
    app.processEvents()
    values["s7.acrylic_active"] = float(window._backdrop_controller.is_active)
    stages: list[tuple[str, Any]] = []

    def add(name: str, operation: Any) -> None:
        def measure() -> None:
            started = time.perf_counter_ns()
            operation()
            _record(values, "S7", name, started)
            # Keep caller time distinct from the subsequent layout/paint work.
            started = time.perf_counter_ns()
            app.processEvents()
            _record(values, "S7", name, started, "flush_ms")

        stages.append((name, measure))

    for kind in ("background", "surface", "control"):
        handler = getattr(window, f"_on_{kind}_opacity_changed")
        for opacity in (35, 85, 70):
            add(f"{kind}_{opacity}", lambda handler=handler, value=opacity: handler(value))
    for index in range(2):
        add(f"minimize_{index}", window.showMinimized)
        add(f"restore_{index}", window.showNormal)
    add("theme_dark", lambda: set_fluent_theme(Theme.DARK))
    add("theme_light", lambda: set_fluent_theme(Theme.LIGHT))
    _schedule_sequence(app, "S7", stages, done, guard_slot)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=("all", *_SCENARIOS), default="all")
    parser.add_argument("--repeat", type=int, default=10)
    parser.add_argument("--diagnostics", choices=("on", "off"), default="on")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--clock-origin-ns", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--result", type=Path, help=argparse.SUPPRESS)
    return parser


def main_cli(argv: list[str] | None = None) -> int:
    repository_root = Path(__file__).resolve().parents[2]
    if str(repository_root) not in sys.path:
        sys.path.insert(0, str(repository_root))
    parser = _parser()
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    if args.child:
        if args.scenario == "all" or args.result is None or args.clock_origin_ns <= 0:
            parser.error("invalid private child invocation")
        return _child_main(args)
    return run_parent(args)


if __name__ == "__main__":
    raise SystemExit(main_cli())
