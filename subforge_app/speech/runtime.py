"""Managed speech runtime validation and isolated import setup.

This module uses only the standard library so worker bootstraps can validate a
runtime before adding its isolated wheel tree to ``sys.path``.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from subforge_app.components.runtime_catalog import (
    RuntimeCatalogError,
    RuntimeProfile,
    get_runtime_profile,
)
from subforge_app.local_data_paths import COMPONENT_PACKAGES_DIR


class SpeechRuntimeError(RuntimeError):
    """A speech runtime is missing, damaged, or incompatible."""


# These are the only native DLL search roots the locked PyTorch profiles use.
# A path is added only when it is a regular directory inside the verified tree.
RUNTIME_DLL_DIRECTORIES = (
    "torch/lib",
    "nvidia/cublas/bin",
    "nvidia/cuda_cupti/bin",
    "nvidia/cuda_nvcc/bin",
    "nvidia/cuda_runtime/bin",
    "nvidia/cudnn/bin",
    "nvidia/cufft/bin",
    "nvidia/curand/bin",
    "nvidia/cusolver/bin",
    "nvidia/cusparse/bin",
    "nvidia/nvjitlink/bin",
    "nvidia/nvrtc/bin",
    "nvidia/nvtx/bin",
)
_DLL_HANDLES: list[object] = []
_DLL_PATHS: set[str] = set()
_RUNTIME_MAX_FILES = 50_000
_RUNTIME_MAX_FILE_SIZE = 8 * 1024 * 1024 * 1024
_RUNTIME_MAX_TOTAL_SIZE = 12 * 1024 * 1024 * 1024


def _normalized(path: str | os.PathLike[str]) -> Path:
    return Path(os.path.normcase(os.path.abspath(os.fspath(Path(path).expanduser()))))


def _is_reparse(info: os.stat_result) -> bool:
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(info, "st_file_attributes", 0) & reparse_flag)


def _reject_reparse_chain(path: Path) -> None:
    try:
        for current in reversed((*path.parents, path)):
            info = current.lstat()
            if _is_reparse(info) or stat.S_ISLNK(info.st_mode):
                raise SpeechRuntimeError("Runtime path traverses a reparse point")
    except OSError as exc:
        raise SpeechRuntimeError(f"Runtime path is unavailable: {exc}") from exc


def _expected_artifacts(profile: RuntimeProfile) -> tuple[dict[str, object], ...]:
    return tuple(
        {
            "filename": wheel.filename,
            "sha256": wheel.sha256,
            "size": wheel.size,
            "source_type": "direct",
        }
        for wheel in profile.files
    )


def _plain(value):
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(item) for item in value]
    return value


def runtime_package_identity(profile_id: str) -> dict[str, object]:
    profile = get_runtime_profile(profile_id)
    return {"artifacts": list(_expected_artifacts(profile))}


def runtime_lock_digest(profile_id: str) -> str:
    """Return the complete SHA-256 of the canonical frozen profile JSON."""

    return get_runtime_profile(profile_id).lock_digest


def _expected_marker(profile: RuntimeProfile) -> dict[str, object]:
    return {
        "schema_version": 1,
        "profile_id": profile.profile_id,
        "component_id": profile.component_id,
        "version": profile.version,
        "lock_digest": profile.lock_digest,
        "python_abi": profile.python_abi,
        "platform": profile.platform,
        "torch": profile.torch,
        "transformers": profile.transformers,
        "artifacts": list(_expected_artifacts(profile)),
    }


def _read_runtime_marker(profile: RuntimeProfile, root: Path) -> dict[str, object]:
    marker_path = root / "runtime-profile.json"
    try:
        info = marker_path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or _is_reparse(info)
            or stat.S_ISLNK(info.st_mode)
        ):
            raise SpeechRuntimeError("Runtime profile marker is not a plain file")
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except SpeechRuntimeError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SpeechRuntimeError(f"Runtime profile marker is unavailable: {exc}") from exc
    expected = _expected_marker(profile)
    if not isinstance(marker, dict) or marker != expected:
        raise SpeechRuntimeError("Runtime profile marker does not match the frozen lock")
    return marker


def _walk_regular_files(root: Path) -> tuple[tuple[str, Path, int], ...]:
    result: list[tuple[str, Path, int]] = []
    total_size = 0

    def visit(directory: Path) -> None:
        nonlocal total_size
        try:
            entries = tuple(os.scandir(directory))
        except OSError as exc:
            raise SpeechRuntimeError(f"Cannot enumerate runtime package: {exc}") from exc
        for entry in entries:
            path = directory / entry.name
            try:
                info = path.lstat()
            except OSError as exc:
                raise SpeechRuntimeError(f"Cannot inspect runtime package entry: {exc}") from exc
            if _is_reparse(info) or stat.S_ISLNK(info.st_mode):
                raise SpeechRuntimeError("Runtime package contains a reparse point")
            if stat.S_ISDIR(info.st_mode):
                visit(path)
                continue
            if not stat.S_ISREG(info.st_mode):
                raise SpeechRuntimeError("Runtime package contains a non-regular entry")
            relative = path.relative_to(root).as_posix()
            parsed = PurePosixPath(relative)
            if (
                parsed.is_absolute()
                or ".." in parsed.parts
                or "\\" in relative
                or ":" in relative
            ):
                raise SpeechRuntimeError("Runtime package contains an unsafe relative path")
            if info.st_size > _RUNTIME_MAX_FILE_SIZE:
                raise SpeechRuntimeError("Runtime package file exceeds its size limit")
            total_size += info.st_size
            if len(result) + 1 > _RUNTIME_MAX_FILES or total_size > _RUNTIME_MAX_TOTAL_SIZE:
                raise SpeechRuntimeError("Runtime package exceeds its extraction limits")
            result.append((relative, path, info.st_size))

    visit(root)
    return tuple(result)


def _validate_runtime_tree(profile: RuntimeProfile, root: Path) -> tuple[tuple[str, Path, int], ...]:
    _reject_reparse_chain(root)
    try:
        root_info = root.lstat()
    except OSError as exc:
        raise SpeechRuntimeError(f"Runtime package directory is unavailable: {exc}") from exc
    if not stat.S_ISDIR(root_info.st_mode) or _is_reparse(root_info):
        raise SpeechRuntimeError("Runtime package root is not a plain directory")
    _read_runtime_marker(profile, root)
    files = _walk_regular_files(root)
    names = {relative for relative, _path, _size in files}
    required = {
        "runtime-profile.json",
        "torch/__init__.py",
        "transformers/__init__.py",
    }
    if profile.profile_id.startswith("qwen-"):
        required.add("qwen_asr/__init__.py")
    if not required <= names:
        raise SpeechRuntimeError("Runtime package is missing required modules")
    return files


def validate_runtime_staging(
    profile_id: str,
    path: str | os.PathLike[str],
    *,
    expected_identity: Mapping[str, object] | None = None,
) -> Path:
    """Validate a just-installed staging tree before transactional publication."""

    try:
        profile = get_runtime_profile(profile_id)
    except (RuntimeCatalogError, KeyError) as exc:
        raise SpeechRuntimeError(str(exc)) from exc
    root = _normalized(path)
    _validate_runtime_tree(profile, root)
    if expected_identity is not None and _plain(expected_identity) != runtime_package_identity(profile_id):
        raise SpeechRuntimeError("Runtime candidate identity differs from the lock")
    return root


def runtime_tree_files(
    profile_id: str, path: str | os.PathLike[str]
) -> tuple[tuple[str, Path, int], ...]:
    """Return every safe regular file in a validated staging tree."""

    try:
        profile = get_runtime_profile(profile_id)
    except (RuntimeCatalogError, KeyError) as exc:
        raise SpeechRuntimeError(str(exc)) from exc
    root = _normalized(path)
    return _validate_runtime_tree(profile, root)


def _managed_runtime_root(profile: RuntimeProfile) -> Path:
    return Path(COMPONENT_PACKAGES_DIR) / quote(profile.component_id, safe="-_.") / profile.version


def validate_runtime_directory(
    profile_id: str,
    path: str | os.PathLike[str],
    *,
    expected_identity: Mapping[str, object] | None = None,
) -> Path:
    """Verify an exact managed runtime root, marker, receipt and payload sizes."""

    try:
        profile = get_runtime_profile(profile_id)
    except (RuntimeCatalogError, KeyError) as exc:
        raise SpeechRuntimeError(str(exc)) from exc
    root = _normalized(path)
    managed_root = _normalized(_managed_runtime_root(profile))
    if os.path.normcase(os.path.abspath(os.fspath(root))) != os.path.normcase(
        os.path.abspath(os.fspath(managed_root))
    ):
        raise SpeechRuntimeError("Speech runtimes must resolve to their exact managed package")
    _validate_runtime_tree(profile, root)
    identity = runtime_package_identity(profile_id)
    if expected_identity is not None and _plain(expected_identity) != identity:
        raise SpeechRuntimeError("Runtime package identity differs from the frozen wheel lock")
    from subforge_app.components.installer import _read_valid_receipt

    receipt = _read_valid_receipt(root, profile.component_id, profile.version)
    if receipt is None or receipt.get("package_identity") != identity:
        raise SpeechRuntimeError("Runtime package receipt or payload sizes are invalid")
    return root


def resolve_runtime(profile_id: str, *, resolver=None) -> Path:
    """Return the verified active managed runtime or fail explicitly."""

    try:
        profile = get_runtime_profile(profile_id)
    except (RuntimeCatalogError, KeyError) as exc:
        raise SpeechRuntimeError(str(exc)) from exc
    if resolver is None:
        from subforge_app.components.resolver import ComponentResolver

        resolver = ComponentResolver(strict_overrides=True)
    resolved = resolver.resolve(profile.component_id)
    if (
        not getattr(resolved, "available", False)
        or resolved.root is None
        or getattr(resolved.source, "value", resolved.source) != "managed"
        or resolved.managed_package is None
        or resolved.managed_package.version != profile.version
        or _plain(resolved.managed_package.package_identity)
        != runtime_package_identity(profile_id)
    ):
        raise SpeechRuntimeError(
            f"Required speech runtime {profile.display_name} is not installed or valid"
        )
    return validate_runtime_directory(
        profile_id,
        resolved.root,
        expected_identity=resolved.managed_package.package_identity,
    )


def configure_runtime_path(profile_id: str, path: str | os.PathLike[str]) -> Path:
    """Add one verified managed runtime and its declared DLL directories to this process."""

    profile = get_runtime_profile(profile_id)
    root = validate_runtime_directory(profile_id, path)
    from subforge_app.local_data_paths import SPEECH_CACHE_DIR

    cache_root = Path(SPEECH_CACHE_DIR)
    for name, cache_path in {
        "HF_HOME": cache_root / "huggingface",
        "HF_HUB_CACHE": cache_root / "huggingface" / "hub",
        "TRANSFORMERS_CACHE": cache_root / "huggingface" / "transformers",
        "TORCH_HOME": cache_root / "torch",
        "NUMBA_CACHE_DIR": cache_root / "numba",
        "XDG_CACHE_HOME": cache_root / "xdg",
    }.items():
        os.environ[name] = str(cache_path)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    sys.dont_write_bytecode = True
    root_text = str(root)
    if root_text not in sys.path:
        sys.path.insert(0, root_text)
    add_dll_directory = getattr(os, "add_dll_directory", None)
    if callable(add_dll_directory):
        for relative in RUNTIME_DLL_DIRECTORIES:
            candidate = root.joinpath(*relative.split("/"))
            if not candidate.is_dir():
                continue
            _reject_reparse_chain(candidate)
            key = os.path.normcase(os.path.abspath(os.fspath(candidate)))
            if key in _DLL_PATHS:
                continue
            try:
                _DLL_HANDLES.append(add_dll_directory(str(candidate)))
                _DLL_PATHS.add(key)
            except OSError as exc:
                raise SpeechRuntimeError(f"Cannot configure runtime DLL directory: {exc}") from exc
    return root


__all__ = (
    "RUNTIME_DLL_DIRECTORIES",
    "SpeechRuntimeError",
    "configure_runtime_path",
    "resolve_runtime",
    "runtime_lock_digest",
    "runtime_package_identity",
    "runtime_tree_files",
    "validate_runtime_directory",
    "validate_runtime_staging",
)
