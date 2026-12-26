"""Explicit UAC helper that communicates only through private result files."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from .cookie_sentinel import CookieSentinel


UAC_SECURITY_RESIDUAL = (
    "Python-level naming and symlink/reparse checks are applied; this does not "
    "establish Windows ACL/ownership guarantees or eliminate hard-link/TOCTOU races."
)
_REQUEST_NAME = re.compile(r"uac-([0-9a-f]{32})\.request\.json", re.ASCII)
_BROWSER_ALLOWLIST = frozenset(
    {"edge", "chrome", "chromium", "brave", "opera", "opera_gx", "vivaldi", "arc"}
)
_HELPER_RESULT_CATEGORIES = frozenset(
    {
        "success",
        "cookie_rejected",
        "invalid_request",
        "unsupported_browser",
        "unsafe_request_path",
        "helper_exception",
    }
)
_MAX_REQUEST_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class UacRefreshResult:
    success: bool
    reason: str = ""
    category: str = ""
    residual_risk: str = UAC_SECURITY_RESIDUAL


@dataclass(frozen=True, slots=True)
class _ProtocolPaths:
    request: Path
    result: Path
    app_root: Path


class _RequestRejected(Exception):
    def __init__(self, category: str, reason: str) -> None:
        super().__init__(reason)
        self.category = category


class UacCookieRefresher:
    """Run an elevated, short-lived managed-cookie import only on explicit request."""

    def __init__(self, sentinel: CookieSentinel, *, launcher: Callable[[Path], bool] | None = None) -> None:
        self.sentinel = sentinel
        self._launcher = launcher or self._launch_elevated_helper

    def refresh_from_file(self, source_path: str | Path, *, timeout_seconds: int = 30) -> UacRefreshResult:
        source = Path(os.path.abspath(Path(source_path)))
        return self._refresh({"source_path": str(source)}, timeout_seconds=timeout_seconds)

    def refresh_browser(self, browser: str, *, timeout_seconds: int = 30) -> UacRefreshResult:
        if browser not in _BROWSER_ALLOWLIST:
            return UacRefreshResult(
                False,
                f"Browser source is not allowed for elevated refresh: {browser!r}.",
                "unsupported_browser",
            )
        return self._refresh({"browser": browser}, timeout_seconds=timeout_seconds)

    def _refresh(self, payload: dict[str, str], *, timeout_seconds: int) -> UacRefreshResult:
        self.sentinel.state_dir.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex
        request_path = self.sentinel.state_dir / f"uac-{token}.request.json"
        result_path = self.sentinel.state_dir / f"uac-{token}.result.json"
        _atomic_write_json(request_path, payload)
        try:
            try:
                launched = self._launcher(request_path)
            except Exception as error:
                return UacRefreshResult(
                    False,
                    f"Elevated refresh launcher failed: {type(error).__name__}: {error}",
                    "launcher_exception",
                )
            if not launched:
                return UacRefreshResult(
                    False,
                    "Elevated refresh could not be started or was denied.",
                    "launch_failed",
                )
            deadline = time.monotonic() + timeout_seconds
            while time.monotonic() < deadline:
                if result_path.exists():
                    if _is_reparse_point(result_path):
                        return UacRefreshResult(
                            False,
                            "Elevated refresh result is a symlink or reparse point.",
                            "unsafe_result_path",
                        )
                    try:
                        result_payload = json.loads(result_path.read_text(encoding="utf-8"))
                        if not isinstance(result_payload, dict):
                            raise ValueError("Result must be a JSON object.")
                        success = result_payload["success"]
                        category = result_payload["category"]
                        reason = result_payload["reason"]
                        if (
                            not isinstance(success, bool)
                            or not isinstance(category, str)
                            or not isinstance(reason, str)
                        ):
                            raise ValueError("Result fields have invalid types.")
                        if category not in _HELPER_RESULT_CATEGORIES:
                            raise ValueError("Result category is not recognized.")
                        if success != (category == "success"):
                            raise ValueError("Result success and category disagree.")
                    except (KeyError, OSError, ValueError, json.JSONDecodeError):
                        return UacRefreshResult(
                            False,
                            "Elevated refresh returned an invalid structured result.",
                            "invalid_result",
                        )
                    return UacRefreshResult(
                        success,
                        reason if not success else "",
                        category,
                    )
                time.sleep(0.1)
            return UacRefreshResult(False, "Elevated refresh timed out.", "timeout")
        finally:
            request_path.unlink(missing_ok=True)
            result_path.unlink(missing_ok=True)

    @staticmethod
    def _launch_elevated_helper(request_path: Path) -> bool:
        if os.name != "nt":
            return False
        parameters = subprocess.list2cmdline(
            ["-m", "media_source.auth.uac_refresh", "--helper", "--request", str(request_path)]
        )
        result = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, parameters, None, 0)
        return result > 32


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Publish one complete protocol message in the target directory."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _derive_protocol_paths(request_path: Path) -> _ProtocolPaths:
    if not request_path.is_absolute() or request_path != Path(os.path.abspath(request_path)):
        raise _RequestRejected("invalid_request_path", "Request path must be absolute and normalized.")
    match = _REQUEST_NAME.fullmatch(request_path.name)
    if match is None:
        raise _RequestRejected("invalid_request_path", "Request filename does not match the UAC protocol.")
    if request_path.parent.name != "online_video" or request_path.parent.parent.name != "local_data":
        raise _RequestRejected("invalid_request_path", "Request path is outside the fixed local-data layout.")
    token = match.group(1)
    return _ProtocolPaths(
        request_path,
        request_path.with_name(f"uac-{token}.result.json"),
        request_path.parent.parent.parent,
    )


def _is_reparse_point(path: Path) -> bool:
    try:
        metadata = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(metadata.st_mode):
        return True
    attributes = getattr(metadata, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_flag)


def _reject_reparse_protocol_path(paths: _ProtocolPaths) -> None:
    for path in (
        paths.request,
        paths.request.parent,
        paths.request.parent.parent,
        paths.app_root,
    ):
        if _is_reparse_point(path):
            raise _RequestRejected(
                "unsafe_request_path",
                f"Request path or its fixed state layout contains a symlink/reparse point: {path}",
            )


def _read_request(request_path: Path) -> Mapping[str, Any]:
    try:
        if request_path.stat().st_size > _MAX_REQUEST_BYTES:
            raise _RequestRejected("invalid_request", "UAC request exceeds the size limit.")
        raw = request_path.read_bytes()
        if len(raw) > _MAX_REQUEST_BYTES:
            raise _RequestRejected("invalid_request", "UAC request exceeds the size limit.")
        request = json.loads(raw.decode("utf-8"))
    except _RequestRejected:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise _RequestRejected(
            "invalid_request", f"UAC request could not be read: {type(error).__name__}: {error}"
        ) from error
    if not isinstance(request, dict):
        raise _RequestRejected("invalid_request", "UAC request must be a JSON object.")
    return request


def _validate_request(request: Mapping[str, Any]) -> tuple[str, str]:
    keys = set(request)
    if keys == {"browser"}:
        browser = request["browser"]
        if not isinstance(browser, str) or browser not in _BROWSER_ALLOWLIST:
            raise _RequestRejected(
                "unsupported_browser",
                f"Browser source is not in the elevated refresh allowlist: {browser!r}.",
            )
        return "browser", browser
    if keys == {"source_path"}:
        source_path = request["source_path"]
        if not isinstance(source_path, str) or not source_path or not Path(source_path).is_absolute():
            raise _RequestRejected("invalid_request", "Source path must be a non-empty absolute path.")
        return "source_path", source_path
    raise _RequestRejected(
        "invalid_request",
        "UAC request must contain exactly one supported operation and no path-control fields.",
    )


def _helper_payload(success: bool, category: str, reason: str = "") -> dict[str, Any]:
    return {
        "success": success,
        "category": category,
        "reason": reason,
        "residual_risk": UAC_SECURITY_RESIDUAL,
    }


def _run_helper(request_path: Path) -> int:
    try:
        paths = _derive_protocol_paths(request_path)
    except _RequestRejected:
        return 2

    try:
        _reject_reparse_protocol_path(paths)
        operation, value = _validate_request(_read_request(paths.request))
        sentinel = CookieSentinel(paths.app_root)
        if operation == "browser":
            import rookiepy

            extractor = getattr(rookiepy, value, None)
            if extractor is None:
                raise _RequestRejected(
                    "unsupported_browser",
                    f"rookiepy does not support the allowed browser source: {value}.",
                )
            cookies = [
                dict(cookie) if isinstance(cookie, dict) else {
                    key: getattr(cookie, key)
                    for key in ("name", "value", "domain", "path", "expires", "expiry", "secure")
                    if hasattr(cookie, key)
                }
                for cookie in extractor(["youtube.com", "google.com", "googleapis.com"])
            ]
            status = sentinel.install_browser_cookies(cookies, source=value)
        else:
            status = sentinel.install_from_file(Path(value), source="uac_refresh")
        payload = _helper_payload(
            status.valid,
            "success" if status.valid else "cookie_rejected",
            "" if status.valid else status.reason or "Elevated cookie validation failed.",
        )
    except _RequestRejected as error:
        payload = _helper_payload(False, error.category, str(error))
    except Exception as error:
        payload = _helper_payload(
            False,
            "helper_exception",
            f"Elevated refresh helper failed: {type(error).__name__}: {error}",
        )

    try:
        _atomic_write_json(paths.result, payload)
    except Exception:
        return 1
    return 0 if payload["success"] else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--helper", action="store_true")
    parser.add_argument("--request")
    arguments = parser.parse_args()
    raise SystemExit(_run_helper(Path(arguments.request)) if arguments.helper and arguments.request else 2)
