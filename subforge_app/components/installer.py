"""Safe extraction and transactional installation of managed components."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import unicodedata
import uuid
import zipfile
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from subforge_app.local_data_paths import COMPONENT_ACTIVE_DIR, COMPONENT_PACKAGES_DIR

from .file_locks import LockTimeout, shared_lock
from .package_leases import try_acquire_exclusive_package_lease
from .models import (
    InstalledFileInfo,
    InstalledPackageInfo,
    InstalledPackageOrigin,
)


RECEIPT_FILENAME = "receipt.json"
STAGING_MARKER_FILENAME = ".linguaforge-staging.json"
STAGING_MAX_AGE_SECONDS = 24 * 60 * 60
_REMOVAL_RECEIPT_KEY = "linguaforge_removal"
_REMOVAL_RECEIPT_MARKER = {"schema": 1, "kind": "linguaforge-component-removal"}
#: receipt 的结构化字段，附加元数据不得覆盖，否则会破坏收据校验。
_RESERVED_RECEIPT_KEYS = frozenset(
    {
        "component",
        "version",
        "source_type",
        "installed_at",
        "files",
        "artifacts",
        "package_identity",
        _REMOVAL_RECEIPT_KEY,
    }
)
_LOGGER = logging.getLogger(__name__)
_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
#: Windows 保留设备名：以这些名字（含任意扩展名）打开的是设备而不是文件。
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)
#: 哈希缓存按绝对路径累积，必须设上限，否则长时间运行的进程会无限增长。
_HASH_CACHE_MAX_ENTRIES = 512
_HASH_CACHE: OrderedDict[Path, tuple[tuple[int, int, int, int, int], str]] = (
    OrderedDict()
)
_HASH_CACHE_LOCK = threading.Lock()


class InstallError(Exception):
    """A component installation could not be completed."""


class UnsafeArchiveError(InstallError):
    """A ZIP archive violates extraction safety policy."""


class PackageExistsError(InstallError):
    """The immutable component version already exists."""


class HealthCheckError(InstallError):
    """The newly activated component failed its health check."""


class ActivePointerError(InstallError):
    """The active component pointer could not be read or repaired."""


@dataclass(frozen=True)
class ExtractionLimits:
    max_files: int = 10_000
    max_file_size: int = 4 * 1024 * 1024 * 1024
    max_total_size: int = 4 * 1024 * 1024 * 1024
    max_compression_ratio: float = 200.0

    def __post_init__(self) -> None:
        if self.max_files <= 0:
            raise ValueError("max_files must be positive")
        if self.max_file_size <= 0 or self.max_total_size <= 0:
            raise ValueError("size limits must be positive")
        if self.max_compression_ratio <= 0:
            raise ValueError("max_compression_ratio must be positive")


DEFAULT_EXTRACTION_LIMITS = ExtractionLimits()
SPEECH_MODEL_EXTRACTION_LIMITS = ExtractionLimits(
    max_files=100,
    max_file_size=5 * 1024 * 1024 * 1024,
    max_total_size=8 * 1024 * 1024 * 1024,
)


@dataclass(frozen=True)
class ExtractedMember:
    """One extracted ZIP member and the identity of the bytes actually written."""

    name: str
    size: int
    sha256: str


def _validate_identifier(value: str, label: str) -> str:
    if value in {".", ".."} or _SAFE_IDENTIFIER_RE.fullmatch(value) is None:
        raise ValueError(f"Invalid {label}: {value!r}")
    return value


def _validate_component_id(value: str) -> str:
    if (
        not value
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or "\x00" in value
    ):
        raise ValueError(f"Invalid component name: {value!r}")
    return value


def _component_path_id(component: str) -> str:
    return quote(component, safe="-_.")


def _normalize_archive_path(name: str, *, allow_glob: bool = False) -> str:
    if not name or "\x00" in name:
        raise UnsafeArchiveError("Archive contains an empty or NUL path")
    normalized_separators = name.replace("\\", "/")
    if normalized_separators.startswith("/") or normalized_separators.startswith("//"):
        raise UnsafeArchiveError(f"Absolute or UNC path is not allowed: {name!r}")
    raw_parts = normalized_separators.rstrip("/").split("/")
    if not raw_parts or any(part in {"", ".", ".."} for part in raw_parts):
        raise UnsafeArchiveError(
            f"Ambiguous or traversing path is not allowed: {name!r}"
        )
    for part in raw_parts:
        if ":" in part:
            raise UnsafeArchiveError(f"Drive and ADS paths are not allowed: {name!r}")
        if not allow_glob and (part.endswith(" ") or part.endswith(".")):
            raise UnsafeArchiveError(f"Windows-ambiguous path is not allowed: {name!r}")
        if part.split(".")[0].strip().upper() in _WINDOWS_RESERVED_NAMES:
            # 打开 ``NUL``/``CON``/``COM1`` 得到的是设备而不是文件：写入被丢弃，
            # 但摘要与大小校验照常通过，调用方会拿到一份磁盘上并不存在的清单。
            raise UnsafeArchiveError(
                f"Windows reserved device name is not allowed: {name!r}"
            )
    normalized = "/".join(raw_parts)
    if PurePosixPath(normalized).is_absolute():
        raise UnsafeArchiveError(f"Absolute path is not allowed: {name!r}")
    return normalized


def _collision_key(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def _is_symlink_or_special(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0xFFFF
    file_type = stat.S_IFMT(mode)
    return file_type not in {0, stat.S_IFREG, stat.S_IFDIR}


def _matches_allowlist(path: str, patterns: tuple[str, ...] | None) -> bool:
    return patterns is None or any(
        fnmatch.fnmatchcase(path, pattern) for pattern in patterns
    )


def _is_reparse_stat(value: os.stat_result) -> bool:
    attributes = getattr(value, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(value.st_mode) or bool(attributes & reparse_flag)


def _reject_reparse_chain(path: Path) -> None:
    """Reject existing symlinks/junctions in a lexical path chain.

    This closes common Windows junction/reparse attacks, but a same-user process
    can still race path checks and opens because Python does not expose a portable
    Windows openat-style API for directory-handle-relative extraction.
    """

    absolute = Path(os.path.abspath(path))
    chain = tuple(reversed((absolute, *absolute.parents)))
    for item in chain:
        try:
            item_stat = item.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise UnsafeArchiveError(
                f"Could not inspect extraction path: {item}"
            ) from exc
        if _is_reparse_stat(item_stat):
            raise UnsafeArchiveError(
                f"Reparse points are not allowed in extraction paths: {item}"
            )


def _validate_expected_identity(
    expected_sha256: str | None, expected_size: int | None, *, allow_empty: bool = False
) -> tuple[str | None, int | None]:
    if expected_sha256 is not None:
        if (
            not isinstance(expected_sha256, str)
            or _SHA256_RE.fullmatch(expected_sha256.lower()) is None
        ):
            raise ValueError(
                "expected_sha256 must be a 64-character hexadecimal digest"
            )
        expected_sha256 = expected_sha256.lower()
    if expected_size is not None and (
        type(expected_size) is not int or expected_size < (0 if allow_empty else 1)
    ):
        if allow_empty:
            raise ValueError("expected_size must be a non-negative integer")
        raise ValueError("expected_size must be a positive integer")
    return expected_sha256, expected_size


def _stream_identity(stream: Any) -> tuple[int, str]:
    stream.seek(0)
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(64 * 1024):
        size += len(chunk)
        digest.update(chunk)
    stream.seek(0)
    return size, digest.hexdigest()


def _verify_stream_identity(
    stream: Any,
    *,
    expected_sha256: str | None,
    expected_size: int | None,
    label: str,
) -> tuple[int, str]:
    size, digest = _stream_identity(stream)
    if expected_size is not None and size != expected_size:
        raise InstallError(f"{label} failed expected-size verification")
    if expected_sha256 is not None and digest != expected_sha256:
        raise InstallError(f"{label} failed SHA-256 verification")
    return size, digest


def _extract_validated_members(
    bundle: zipfile.ZipFile,
    destination_path: Path,
    *,
    patterns: tuple[str, ...] | None,
    required: set[str],
    limits: ExtractionLimits,
) -> list[ExtractedMember]:
    selected: list[tuple[zipfile.ZipInfo, str]] = []
    nodes: dict[str, tuple[str, str]] = {}
    explicit_nodes: set[str] = set()
    file_count = 0
    total_size = 0

    for info in bundle.infolist():
        normalized = _normalize_archive_path(info.filename)
        is_directory = info.is_dir()
        if info.flag_bits & 0x1:
            raise UnsafeArchiveError(
                f"Encrypted ZIP member is not supported: {info.filename!r}"
            )
        if _is_symlink_or_special(info):
            raise UnsafeArchiveError(
                f"Symlink or special ZIP member is not allowed: {info.filename!r}"
            )

        parts = normalized.split("/")
        for index in range(1, len(parts)):
            parent = "/".join(parts[:index])
            key = _collision_key(parent)
            existing = nodes.get(key)
            if existing is not None and (existing[0] != parent or existing[1] != "dir"):
                raise UnsafeArchiveError(
                    f"Case or file/directory path conflict: {info.filename!r}"
                )
            nodes.setdefault(key, (parent, "dir"))

        key = _collision_key(normalized)
        kind = "dir" if is_directory else "file"
        existing = nodes.get(key)
        if existing is not None:
            implicit_directory = (
                existing == (normalized, "dir")
                and kind == "dir"
                and key not in explicit_nodes
            )
            if not implicit_directory:
                raise UnsafeArchiveError(
                    f"Duplicate or case-conflicting path: {info.filename!r}"
                )
        nodes[key] = (normalized, kind)
        explicit_nodes.add(key)

        if is_directory:
            continue
        file_count += 1
        total_size += info.file_size
        if file_count > limits.max_files:
            raise UnsafeArchiveError("ZIP exceeds the file-count limit")
        if info.file_size > limits.max_file_size:
            raise UnsafeArchiveError(
                f"ZIP member exceeds the size limit: {info.filename!r}"
            )
        if total_size > limits.max_total_size:
            raise UnsafeArchiveError("ZIP exceeds the total uncompressed-size limit")
        ratio = info.file_size / max(info.compress_size, 1)
        if ratio > limits.max_compression_ratio:
            raise UnsafeArchiveError(
                f"ZIP member exceeds the compression-ratio limit: {info.filename!r}"
            )
        if _matches_allowlist(normalized, patterns):
            selected.append((info, normalized))

    selected_names = {name for _, name in selected}
    missing = required - selected_names
    if missing:
        raise InstallError(
            f"Required files are missing or not allowed: {sorted(missing)!r}"
        )
    if not selected:
        raise InstallError("No files selected for extraction")

    destination_path.mkdir(parents=True, exist_ok=True)
    _reject_reparse_chain(destination_path)
    root = destination_path.resolve()
    extracted: list[ExtractedMember] = []
    for info, normalized in selected:
        output_path = destination_path.joinpath(*normalized.split("/"))
        _reject_reparse_chain(output_path.parent)
        resolved_output = output_path.resolve(strict=False)
        if root != resolved_output and root not in resolved_output.parents:
            raise UnsafeArchiveError(
                f"ZIP member escapes destination: {info.filename!r}"
            )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        _reject_reparse_chain(output_path.parent)
        written = 0
        written_digest = hashlib.sha256()
        with bundle.open(info, "r") as source, output_path.open("xb") as output:
            while chunk := source.read(64 * 1024):
                written += len(chunk)
                if written > info.file_size or written > limits.max_file_size:
                    raise UnsafeArchiveError(
                        f"ZIP member exceeds its declared size: {info.filename!r}"
                    )
                written_digest.update(chunk)
                output.write(chunk)
        if written != info.file_size:
            raise UnsafeArchiveError(
                f"ZIP member size does not match metadata: {info.filename!r}"
            )
        extracted.append(
            ExtractedMember(
                name=normalized, size=written, sha256=written_digest.hexdigest()
            )
        )
    return extracted


def _extract_zip_members(
    archive: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    allowlist: Iterable[str] | None = None,
    required_files: Iterable[str] = (),
    limits: ExtractionLimits = DEFAULT_EXTRACTION_LIMITS,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
    _owned_staging_component: str | None = None,
    _owned_staging_token: str | None = None,
) -> tuple[ExtractedMember, ...]:
    """Extract like :func:`safe_extract_zip` and report per-member identity.

    The returned digests are computed from the bytes actually written to disk, so
    a caller can bind the extracted files to the verified archive without reading
    them back.
    """

    expected_sha256, expected_size = _validate_expected_identity(
        expected_sha256, expected_size
    )
    patterns = (
        tuple(_normalize_archive_path(item, allow_glob=True) for item in allowlist)
        if allowlist is not None
        else None
    )
    required = {_normalize_archive_path(item) for item in required_files}
    destination_path = Path(destination)
    _reject_reparse_chain(destination_path)
    if (_owned_staging_component is None) != (_owned_staging_token is None):
        raise ValueError("Owned staging extraction requires a component and token")
    destination_exists = destination_path.exists()
    entries = tuple(destination_path.iterdir()) if destination_exists else ()
    if _owned_staging_component is not None:
        if not destination_exists or not _owned_staging_directory_is_current(
            destination_path,
            entries,
            component=_owned_staging_component,
            owner_token=_owned_staging_token,
        ):
            raise InstallError("Owned component staging marker is invalid")
    elif entries:
        raise InstallError("Extraction destination must be absent or empty")

    selected: list[ExtractedMember] = []

    try:
        with Path(archive).open("rb") as archive_stream:
            _verify_stream_identity(
                archive_stream,
                expected_sha256=expected_sha256,
                expected_size=expected_size,
                label="ZIP artifact",
            )
            with zipfile.ZipFile(archive_stream, "r") as bundle:
                selected = _extract_validated_members(
                    bundle,
                    destination_path,
                    patterns=patterns,
                    required=required,
                    limits=limits,
                )
    except (zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise UnsafeArchiveError("Invalid ZIP archive") from exc
    except Exception:
        if destination_path.exists() and _owned_staging_component is None:
            shutil.rmtree(destination_path, ignore_errors=True)
        raise

    return tuple(selected)


def extract_zip_members(
    archive: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    allowlist: Iterable[str] | None = None,
    required_files: Iterable[str] = (),
    limits: ExtractionLimits = DEFAULT_EXTRACTION_LIMITS,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
) -> tuple[ExtractedMember, ...]:
    """Extract like :func:`safe_extract_zip` and report per-member identity.

    Public extraction always requires an absent or empty destination. The managed
    installer uses a private helper that admits only its newly created staging
    marker while keeping that marker until it writes the receipt.
    """

    return _extract_zip_members(
        archive,
        destination,
        allowlist=allowlist,
        required_files=required_files,
        limits=limits,
        expected_sha256=expected_sha256,
        expected_size=expected_size,
    )


def _extract_zip_members_into_owned_staging(
    archive: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    component: str,
    owner_token: str,
    allowlist: Iterable[str] | None = None,
    required_files: Iterable[str] = (),
    limits: ExtractionLimits = DEFAULT_EXTRACTION_LIMITS,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
) -> tuple[ExtractedMember, ...]:
    """Extract into this transaction's staging directory, preserving its marker."""

    return _extract_zip_members(
        archive,
        destination,
        allowlist=allowlist,
        required_files=required_files,
        limits=limits,
        expected_sha256=expected_sha256,
        expected_size=expected_size,
        _owned_staging_component=component,
        _owned_staging_token=owner_token,
    )


def safe_extract_zip(
    archive: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    allowlist: Iterable[str] | None = None,
    required_files: Iterable[str] = (),
    limits: ExtractionLimits = DEFAULT_EXTRACTION_LIMITS,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
) -> tuple[str, ...]:
    """Validate an entire ZIP, then extract only allowed regular files.

    Allowlist entries use case-sensitive shell-style patterns. Required entries
    are exact normalized archive paths and must also be selected by the allowlist.
    """

    return tuple(
        member.name
        for member in extract_zip_members(
            archive,
            destination,
            allowlist=allowlist,
            required_files=required_files,
            limits=limits,
            expected_sha256=expected_sha256,
            expected_size=expected_size,
        )
    )


def _stat_identity(value: os.stat_result) -> tuple[int, int, int, int]:
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)


def _cache_identity(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _hash_file(path: Path, *, use_cache: bool = False) -> str:
    cache_key = Path(os.path.abspath(path))
    path_stat = path.stat()
    identity = _stat_identity(path_stat)
    cache_identity = _cache_identity(path_stat)
    if use_cache:
        with _HASH_CACHE_LOCK:
            cached = _HASH_CACHE.get(cache_key)
            if cached is not None and cached[0] == cache_identity:
                _HASH_CACHE.move_to_end(cache_key)
        if cached is not None and cached[0] == cache_identity:
            return cached[1]

    with path.open("rb") as stream:
        before = _stat_identity(os.fstat(stream.fileno()))
        _size, digest = _stream_identity(stream)
        after = _stat_identity(os.fstat(stream.fileno()))
    final_stat = path.stat()
    if before != after or identity != before or _stat_identity(final_stat) != before:
        raise OSError(f"File changed while hashing: {path}")
    if use_cache:
        with _HASH_CACHE_LOCK:
            _HASH_CACHE[cache_key] = (_cache_identity(final_stat), digest)
            _HASH_CACHE.move_to_end(cache_key)
            while len(_HASH_CACHE) > _HASH_CACHE_MAX_ENTRIES:
                _HASH_CACHE.popitem(last=False)
    return digest


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    _atomic_write_bytes(
        path,
        (json.dumps(value, ensure_ascii=True, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        ),
    )


def _publish_lock(component: str, package_root: Path):
    """One OS-level publish lock per component, shared with every other process.

    发布区不是「新建一个目录」那么简单：目标发布、指针替换、健康检查回滚和历史包
    prune 必须一起是一个临界区。只有进程内锁时，两个共享同一组件库的进程可以各读到
    旧指针、各自激活不同版本，再各自按自己看到的「上一个版本」prune 掉对方刚激活的
    那个目录——指针留在盘上，指向的目录已经没了（调查报告 N-17）。

    锁文件放在 ``packages/.locks/`` 下：与包目录同卷（``os.rename`` 的前提），又不
    在任何一个组件的包目录里，不会被 prune 或 receipt 校验看见。
    """

    key = os.path.normcase(
        os.path.abspath(os.fspath(package_root / _component_path_id(component)))
    )
    lock_root = package_root / ".locks"
    _reject_reparse_chain(package_root)
    _reject_reparse_chain(lock_root)
    lock_path = (
        lock_root / f"{_component_path_id(component)}.publish.lock"
    )
    return shared_lock(f"publish:{key}", lock_path)


def _pointer_path(active_root: Path, component: str) -> Path:
    return active_root / f"{_component_path_id(component)}.json"


def _pointer_version(pointer_bytes: bytes | None) -> str | None:
    if not pointer_bytes:
        return None
    try:
        payload = json.loads(pointer_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if isinstance(payload, dict):
        version = payload.get("package")
        if isinstance(version, str) and version:
            return version
    return None


def _is_plain_directory(path: Path) -> bool:
    try:
        value = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(value.st_mode) and not _is_reparse_stat(value)


def _tree_has_reparse_point(path: Path) -> bool:
    try:
        _reject_reparse_chain(path)
        for child in path.rglob("*"):
            if _is_reparse_stat(child.lstat()):
                return True
    except (OSError, InstallError):
        return True
    return False


def _read_active_pointer_version(
    component: str, active_root: Path
) -> str | None:
    """Read the small pointer without hashing its potentially huge package."""

    pointer_path = _pointer_path(active_root, component)
    try:
        _reject_reparse_chain(active_root)
        _reject_reparse_chain(pointer_path)
        pointer_stat = pointer_path.lstat()
        if (
            not stat.S_ISREG(pointer_stat.st_mode)
            or _is_reparse_stat(pointer_stat)
            or pointer_stat.st_size > 64 * 1024
        ):
            return None
        version = _pointer_version(pointer_path.read_bytes())
        if version is None:
            return None
        return _validate_identifier(version, "component version")
    except (OSError, InstallError, ValueError):
        return None


def _has_package_receipt_header(
    package_path: Path, component: str, version: str
) -> bool:
    """Cheaply detect a possible owned package without reading its payloads."""

    receipt_path = package_path / RECEIPT_FILENAME
    try:
        _reject_reparse_chain(package_path)
        receipt_stat = receipt_path.lstat()
        if (
            not stat.S_ISREG(receipt_stat.st_mode)
            or _is_reparse_stat(receipt_stat)
            or receipt_stat.st_size > 1024 * 1024
        ):
            return False
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, InstallError, UnicodeError, json.JSONDecodeError):
        return False
    return (
        isinstance(receipt, dict)
        and receipt.get("component") == component
        and receipt.get("version") == version
        and isinstance(receipt.get("files"), list)
        and bool(receipt["files"])
    )


def _owned_staging_directory_is_current(
    staging: Path,
    entries: tuple[Path, ...],
    *,
    component: str | None,
    owner_token: str | None,
) -> bool:
    if (
        component is None
        or owner_token is None
        or not staging.name.startswith(".i-")
        or not _is_plain_directory(staging)
        or len(entries) != 1
        or entries[0].name != STAGING_MARKER_FILENAME
    ):
        return False
    return _staging_marker_is_valid(
        entries[0],
        component=component,
        component_root=staging.parent,
        cutoff=time.time() + 5.0,
        expected_owner_pid=os.getpid(),
        expected_owner_token=owner_token,
    )


def _staging_marker_is_valid(
    marker_path: Path,
    *,
    component: str,
    component_root: Path,
    cutoff: float,
    expected_owner_pid: int | None = None,
    expected_owner_token: str | None = None,
) -> bool:
    try:
        marker_stat = marker_path.lstat()
        if not stat.S_ISREG(marker_stat.st_mode) or _is_reparse_stat(marker_stat):
            return False
        if marker_stat.st_size > 1024 * 1024:
            return False
        if marker_stat.st_mtime > cutoff:
            return False
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        if (
            not isinstance(marker, dict)
            or type(marker.get("schema")) is not int
            or marker["schema"] != 1
        ):
            return False
        if marker.get("kind") != "linguaforge-component-staging":
            return False
        if marker.get("component") != component:
            return False
        created_at = marker.get("created_at")
        if (
            isinstance(created_at, bool)
            or not isinstance(created_at, (int, float))
            or not 0 <= created_at <= cutoff
        ):
            return False
        owner = marker.get("owner")
        if (
            not isinstance(owner, dict)
            or type(owner.get("pid")) is not int
            or owner["pid"] <= 0
            or not isinstance(owner.get("token"), str)
            or re.fullmatch(r"[0-9a-f]{32}", owner["token"]) is None
            or (
                expected_owner_pid is not None
                and owner["pid"] != expected_owner_pid
            )
            or (
                expected_owner_token is not None
                and owner["token"] != expected_owner_token
            )
        ):
            return False
        target = marker.get("target")
        if not isinstance(target, dict) or target.get("component") != component:
            return False
        version = target.get("package")
        if not isinstance(version, str):
            return False
        _validate_identifier(version, "component version")
        expected_target = component_root / version
        target_path = target.get("path")
        if (
            not isinstance(target_path, str)
            or os.path.normcase(os.path.abspath(target_path))
            != os.path.normcase(os.path.abspath(expected_target))
        ):
            return False
        manifest = marker.get("manifest")
        if (
            not isinstance(manifest, dict)
            or not isinstance(manifest.get("package_identity"), dict)
            or not manifest["package_identity"]
            or manifest.get("source_type") not in {"direct", "zip"}
            or not isinstance(manifest.get("receipt_metadata"), dict)
        ):
            return False
        return True
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
    ):
        return False


def _staging_receipt_is_valid(
    package_path: Path, component: str
) -> bool:
    """Recognize the complete package left between marker removal and rename."""

    receipt_path = package_path / RECEIPT_FILENAME
    try:
        receipt_stat = receipt_path.lstat()
        if (
            not stat.S_ISREG(receipt_stat.st_mode)
            or _is_reparse_stat(receipt_stat)
            or receipt_stat.st_size > 1024 * 1024
        ):
            return False
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if (
            not isinstance(receipt, dict)
            or receipt.get("component") != component
            or receipt.get("source_type") not in {"direct", "zip"}
            or not isinstance(receipt.get("package_identity"), dict)
            or not receipt["package_identity"]
            or not isinstance(receipt.get("installed_at"), str)
            or not isinstance(receipt.get("files"), list)
            or not receipt["files"]
        ):
            return False
        version = receipt.get("version")
        if not isinstance(version, str):
            return False
        _validate_identifier(version, "component version")
        installed_at = datetime.fromisoformat(
            receipt["installed_at"].replace("Z", "+00:00")
        )
        if installed_at.tzinfo is None or installed_at.utcoffset() is None:
            return False

        valid_receipt = _read_valid_receipt(
            package_path, component, version, allow_pending_removal=True
        )
        if valid_receipt is None or not _package_tree_has_only_receipt_entries(
            package_path, valid_receipt, allow_pending_removal=True
        ):
            return False
        _package_info_from_receipt(package_path, valid_receipt)
        return True
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
    ):
        return False


def _package_tree_has_only_receipt_entries(
    package_path: Path,
    receipt: Mapping[str, Any],
    *,
    allow_pending_removal: bool = False,
) -> bool:
    """Reject extra directories and non-regular entries before deleting a package."""

    try:
        expected_files = {RECEIPT_FILENAME}
        expected_directories: set[str] = set()
        for item in receipt["files"]:
            relative = _normalize_archive_path(item["path"])
            expected_files.add(relative)
            parent = PurePosixPath(relative).parent
            while parent.parts:
                expected_directories.add(parent.as_posix())
                parent = parent.parent

        actual_files: set[str] = set()
        actual_directories: set[str] = set()
        _reject_reparse_chain(package_path)
        for path in package_path.rglob("*"):
            path_stat = path.lstat()
            if _is_reparse_stat(path_stat):
                return False
            relative = path.relative_to(package_path).as_posix()
            if stat.S_ISDIR(path_stat.st_mode):
                actual_directories.add(relative)
            elif stat.S_ISREG(path_stat.st_mode):
                actual_files.add(relative)
            else:
                return False
        if (
            allow_pending_removal
            and _receipt_has_pending_removal(receipt)
        ):
            return (
                actual_files <= expected_files
                and RECEIPT_FILENAME in actual_files
                and actual_directories <= expected_directories
            )
        return (
            actual_files == expected_files
            and actual_directories == expected_directories
        )
    except (
        OSError,
        InstallError,
        KeyError,
        TypeError,
        ValueError,
    ):
        return False


def _receipt_has_pending_removal(receipt: Mapping[str, Any]) -> bool:
    marker = receipt.get(_REMOVAL_RECEIPT_KEY)
    return (
        isinstance(marker, dict)
        and type(marker.get("schema")) is int
        and marker == _REMOVAL_RECEIPT_MARKER
    )


def _mark_package_removal(package_path: Path, receipt: dict[str, Any]) -> None:
    """Retain the complete file manifest until a partial deletion can finish."""

    if not _receipt_has_pending_removal(receipt):
        receipt[_REMOVAL_RECEIPT_KEY] = dict(_REMOVAL_RECEIPT_MARKER)
        _atomic_write_json(package_path / RECEIPT_FILENAME, receipt)


def _remove_owned_directory(
    root: Path,
    proof_filename: str,
    *,
    expected_files: Iterable[str] | None = None,
) -> None:
    """Delete payloads before their ownership proof, preserving proof on failure.

    Unlike rmtree, this cannot remove a marker/receipt before encountering a
    locked payload. Receipt-based callers also reject any newly added file.
    """

    _reject_reparse_chain(root)
    if not _is_plain_directory(root):
        raise UnsafeArchiveError("Cleanup root is not a plain directory")
    proof_path = root / proof_filename
    proof_stat = proof_path.lstat()
    if (
        not stat.S_ISREG(proof_stat.st_mode)
        or _is_reparse_stat(proof_stat)
        or proof_stat.st_size > 1024 * 1024
    ):
        raise UnsafeArchiveError("Cleanup ownership proof is invalid")
    proof_bytes = proof_path.read_bytes()
    allowed = set(expected_files) if expected_files is not None else None
    allowed_directories: set[str] = set()
    for relative in allowed or ():
        parent = PurePosixPath(relative).parent
        while parent.parts:
            allowed_directories.add(parent.as_posix())
            parent = parent.parent
    files: list[Path] = []
    directories: list[Path] = []
    for path in root.rglob("*"):
        path_stat = path.lstat()
        if _is_reparse_stat(path_stat):
            raise UnsafeArchiveError("Cleanup contains a reparse point")
        if stat.S_ISDIR(path_stat.st_mode):
            if (
                allowed is not None
                and path.relative_to(root).as_posix() not in allowed_directories
            ):
                raise UnsafeArchiveError("Cleanup contains an unrecorded directory")
            directories.append(path)
        elif stat.S_ISREG(path_stat.st_mode):
            if path == proof_path:
                continue
            if allowed is not None and path.relative_to(root).as_posix() not in allowed:
                raise UnsafeArchiveError("Cleanup contains an unrecorded file")
            files.append(path)
        else:
            raise UnsafeArchiveError("Cleanup contains a non-regular entry")
    for path in sorted(files):
        _reject_reparse_chain(path)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise UnsafeArchiveError("Cleanup payload is no longer a regular file")
        path.unlink()
    for path in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        _reject_reparse_chain(path)
        if not _is_plain_directory(path):
            raise UnsafeArchiveError("Cleanup directory changed before removal")
        path.rmdir()
    _reject_reparse_chain(proof_path)
    if proof_path.read_bytes() != proof_bytes:
        raise UnsafeArchiveError("Cleanup ownership proof changed before removal")
    proof_path.unlink()
    try:
        root.rmdir()
    except OSError:
        # Restore exclusively, without overwriting anything another process added.
        # A crash in the final unlink/rmdir window can leave only an empty folder.
        _reject_reparse_chain(root)
        with proof_path.open("xb") as stream:
            stream.write(proof_bytes)
        raise


def _cleanup_orphan_staging_locked(
    component: str,
    component_root: Path,
    *,
    max_age_seconds: float = STAGING_MAX_AGE_SECONDS,
    now: float | None = None,
) -> tuple[Path, ...]:
    """Reclaim old owned staging folders while holding the publish lock.

    A markerless folder is eligible only when its complete receipt and filesystem
    tree prove it was ready for the immediately following atomic rename.
    """

    now_value = time.time() if now is None else float(now)
    cutoff = now_value - max(0.0, float(max_age_seconds))
    try:
        _reject_reparse_chain(component_root)
        if not _is_plain_directory(component_root):
            return ()
        entries = tuple(sorted(component_root.iterdir()))
    except (OSError, InstallError):
        return ()
    removed: list[Path] = []
    for entry in entries:
        if not entry.name.startswith(".i-") or not _is_plain_directory(entry):
            continue
        try:
            directory_stat = entry.lstat()
            if directory_stat.st_mtime > cutoff or _tree_has_reparse_point(entry):
                continue
            marker = entry / STAGING_MARKER_FILENAME
            receipt = None
            try:
                marker.lstat()
            except FileNotFoundError:
                if not _staging_receipt_is_valid(entry, component):
                    continue
                receipt = json.loads(
                    (entry / RECEIPT_FILENAME).read_text(encoding="utf-8")
                )
            else:
                if not _staging_marker_is_valid(
                    marker,
                    component=component,
                    component_root=component_root,
                    cutoff=cutoff,
                ):
                    continue
            # Recheck immediately before deletion. The publish lock excludes
            # another LinguaForge installer; these checks reject unknown content.
            if not _is_plain_directory(entry) or _tree_has_reparse_point(entry):
                continue
            if receipt is not None:
                _mark_package_removal(entry, receipt)
                _remove_owned_directory(
                    entry,
                    RECEIPT_FILENAME,
                    expected_files=(item["path"] for item in receipt["files"]),
                )
            else:
                _remove_owned_directory(entry, STAGING_MARKER_FILENAME)
        except (OSError, InstallError, ValueError, TypeError, KeyError):
            _LOGGER.warning("Could not reclaim abandoned staging directory %s", entry)
            continue
        removed.append(entry)
    return tuple(removed)


def _prune_validated_packages_locked(
    component: str,
    component_root: Path,
    *,
    package_root: Path,
    active_root: Path,
) -> tuple[Path, ...]:
    """Remove old component packages only after pointer and receipt validation."""

    try:
        _reject_reparse_chain(package_root)
        _reject_reparse_chain(active_root)
        _reject_reparse_chain(component_root)
        entries = tuple(sorted(component_root.iterdir()))
    except (OSError, InstallError):
        return ()
    pointer_version = _read_active_pointer_version(component, active_root)
    if pointer_version is None:
        return ()

    # Most launches have one package per component. Avoid hashing a large active
    # model just to discover that there is no old package to remove.
    candidates: list[Path] = []
    for entry in entries:
        if entry.name.startswith(".") or entry.name == pointer_version:
            continue
        try:
            _validate_identifier(entry.name, "component version")
        except ValueError:
            continue
        if (
            _is_plain_directory(entry)
            and _has_package_receipt_header(entry, component, entry.name)
        ):
            candidates.append(entry)
    if not candidates:
        return ()

    try:
        active_info = read_active_package_info(
            component,
            packages_dir=package_root,
            active_dir=active_root,
            repair=False,
        )
    except (OSError, ActivePointerError, InstallError, ValueError):
        return ()
    if active_info is None or active_info.version != pointer_version:
        return ()
    expected_active = component_root / pointer_version
    if (
        os.path.normcase(os.path.abspath(active_info.package_root))
        != os.path.normcase(os.path.abspath(expected_active))
        or not _is_plain_directory(expected_active)
    ):
        return ()

    removed: list[Path] = []
    for entry in candidates:
        if not _is_plain_directory(entry) or _tree_has_reparse_point(entry):
            continue
        receipt = _read_valid_receipt(
            entry, component, entry.name, allow_pending_removal=True
        )
        if receipt is None or not _package_tree_has_only_receipt_entries(
            entry, receipt, allow_pending_removal=True
        ):
            continue
        # The publish lock keeps an application install from moving the pointer;
        # reread its small file before each delete without rehashing the active
        # package on every iteration.
        if _read_active_pointer_version(component, active_root) != pointer_version:
            break
        if (
            not _is_plain_directory(entry)
            or _tree_has_reparse_point(entry)
            or not _package_tree_has_only_receipt_entries(
                entry, receipt, allow_pending_removal=True
            )
        ):
            continue
        lease = try_acquire_exclusive_package_lease(entry, timeout_seconds=0.0)
        if lease is None:
            continue
        try:
            with lease:
                if _read_active_pointer_version(component, active_root) != pointer_version:
                    break
                if (
                    not _is_plain_directory(entry)
                    or _tree_has_reparse_point(entry)
                    or not _package_tree_has_only_receipt_entries(
                        entry, receipt, allow_pending_removal=True
                    )
                ):
                    continue
                _mark_package_removal(entry, receipt)
                _remove_owned_directory(
                    entry,
                    RECEIPT_FILENAME,
                    expected_files=(item["path"] for item in receipt["files"]),
                )
        except (OSError, InstallError) as exc:
            _LOGGER.warning(
                "Could not remove superseded component package %s: %s", entry, exc
            )
            continue
        removed.append(entry)
    return tuple(removed)


def maintain_component_packages(
    *,
    packages_dir: str | os.PathLike[str] | None = None,
    active_dir: str | os.PathLike[str] | None = None,
    component_ids: Iterable[str] | None = None,
    staging_max_age_seconds: float = STAGING_MAX_AGE_SECONDS,
    lock_timeout_seconds: float = 0.25,
) -> tuple[Path, ...]:
    """Clean old owned staging and validated superseded packages at startup.

    Each component is handled under the same cross-process publish lock as an
    install. A busy publisher is skipped so startup housekeeping stays bounded.
    Only catalog component roots are considered; unrelated files and unknown
    package directories are preserved.
    """

    package_root = (
        Path(packages_dir) if packages_dir is not None else COMPONENT_PACKAGES_DIR
    )
    active_root = Path(active_dir) if active_dir is not None else COMPONENT_ACTIVE_DIR
    try:
        _reject_reparse_chain(package_root)
        _reject_reparse_chain(active_root)
    except InstallError:
        return ()
    try:
        from .catalog import COMPONENT_CATALOG

        selected_components = (
            tuple(COMPONENT_CATALOG)
            if component_ids is None
            else tuple(
                dict.fromkeys(
                    _validate_component_id(value) for value in component_ids
                )
            )
        )
    except Exception:  # noqa: BLE001 - maintenance must never block launch
        _LOGGER.exception("Could not load the component catalog for package cleanup")
        return ()

    removed: list[Path] = []
    for component in selected_components:
        component_root = package_root / _component_path_id(component)
        if not component_root.exists():
            continue
        try:
            _reject_reparse_chain(component_root)
            lock = _publish_lock(component, package_root)
            lock.acquire(timeout=lock_timeout_seconds)
        except (LockTimeout, OSError, InstallError):
            continue
        try:
            removed.extend(
                _cleanup_orphan_staging_locked(
                    component,
                    component_root,
                    max_age_seconds=staging_max_age_seconds,
                )
            )
            removed.extend(
                _prune_validated_packages_locked(
                    component,
                    component_root,
                    package_root=package_root,
                    active_root=active_root,
                )
            )
        finally:
            lock.release()
    return tuple(removed)


def _read_valid_receipt(
    package_path: Path,
    component: str,
    version: str,
    *,
    allow_pending_removal: bool = False,
    verify_hashes: bool = False,
) -> dict[str, Any] | None:
    """Check installed file names/sizes; hash payloads only during installation."""
    receipt_path = package_path / RECEIPT_FILENAME
    try:
        _reject_reparse_chain(package_path)
        receipt_stat = receipt_path.lstat()
        if not stat.S_ISREG(receipt_stat.st_mode) or _is_reparse_stat(receipt_stat):
            return None
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, InstallError, UnicodeError, json.JSONDecodeError):
        return None
    if (
        not isinstance(receipt, dict)
        or receipt.get("component") != component
        or receipt.get("version") != version
        or not isinstance(receipt.get("files"), list)
        or not receipt["files"]
    ):
        return None
    try:
        expected: dict[str, tuple[int, str]] = {}
        collision_keys: set[str] = set()
        for entry in receipt["files"]:
            if not isinstance(entry, dict):
                return None
            relative = _normalize_archive_path(entry["path"])
            size = entry["size"]
            digest = entry["sha256"]
            if (
                type(size) is not int
                or size < 0
                or not isinstance(digest, str)
                or _SHA256_RE.fullmatch(digest) is None
                or relative in expected
                or _collision_key(relative) in collision_keys
            ):
                return None
            expected[relative] = (size, digest)
            collision_keys.add(_collision_key(relative))

        actual: dict[str, Path] = {}
        for path in package_path.rglob("*"):
            item_stat = path.lstat()
            if _is_reparse_stat(item_stat):
                return None
            if not stat.S_ISREG(item_stat.st_mode):
                continue
            relative = path.relative_to(package_path).as_posix()
            if relative == RECEIPT_FILENAME:
                continue
            actual[relative] = path
        pending_removal = (
            allow_pending_removal
            and _receipt_has_pending_removal(receipt)
        )
        if set(actual) != set(expected) and not (
            pending_removal and set(actual) <= set(expected)
        ):
            return None
        for relative, path in actual.items():
            expected_size, expected_digest = expected[relative]
            if path.stat().st_size != expected_size:
                return None
            if verify_hashes and _hash_file(path) != expected_digest:
                return None
    except (KeyError, TypeError, OSError, UnsafeArchiveError, ValueError):
        return None
    return receipt


def _valid_receipt(package_path: Path, component: str, version: str) -> bool:
    return _read_valid_receipt(package_path, component, version) is not None


def _receipt_origin(value: Any) -> InstalledPackageOrigin:
    if value == "official":
        return InstalledPackageOrigin.OFFICIAL
    if value == "fallback":
        return InstalledPackageOrigin.FALLBACK
    if value in {"legacy-tools", "legacy_tools"}:
        return InstalledPackageOrigin.LEGACY_TOOLS
    return InstalledPackageOrigin.UNKNOWN


def _package_info_from_receipt(
    package_path: Path, receipt: Mapping[str, Any]
) -> InstalledPackageInfo:
    identity = receipt.get("package_identity")
    if identity is not None and not isinstance(identity, Mapping):
        raise ValueError("Receipt package identity must be an object")
    installed_at = receipt.get("installed_at")
    if installed_at is not None and not isinstance(installed_at, str):
        raise ValueError("Receipt installation timestamp must be text")
    return InstalledPackageInfo(
        component_id=receipt["component"],
        version=receipt["version"],
        package_identity=identity,
        source_kind=_receipt_origin(receipt.get("source_kind")),
        installed_at=installed_at,
        package_root=package_path,
        files=tuple(
            InstalledFileInfo(
                path=entry["path"], size=entry["size"], sha256=entry["sha256"]
            )
            for entry in receipt["files"]
        ),
    )


def read_active_package_info(
    component: str,
    *,
    packages_dir: str | os.PathLike[str] | None = None,
    active_dir: str | os.PathLike[str] | None = None,
    repair: bool = True,
) -> InstalledPackageInfo | None:
    """Return strictly validated active receipt metadata and package contents."""

    component = _validate_component_id(component)
    package_root = (
        Path(packages_dir) if packages_dir is not None else COMPONENT_PACKAGES_DIR
    )
    active_root = Path(active_dir) if active_dir is not None else COMPONENT_ACTIVE_DIR
    pointer_path = _pointer_path(active_root, component)
    try:
        _reject_reparse_chain(package_root)
        _reject_reparse_chain(active_root)
        _reject_reparse_chain(pointer_path)
    except InstallError as exc:
        raise ActivePointerError(
            "Reparse points are not allowed in the active component paths for "
            f"{component!r}"
        ) from exc
    if not pointer_path.exists():
        return None
    try:
        pointer_stat = pointer_path.lstat()
        if not stat.S_ISREG(pointer_stat.st_mode) or _is_reparse_stat(pointer_stat):
            raise ValueError("Active pointer is not a regular file")
        value = json.loads(pointer_path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("Pointer must be an object")
        version = _validate_identifier(value["package"], "component version")
        package_path = package_root / _component_path_id(component) / version
        _reject_reparse_chain(package_path)
        receipt = (
            _read_valid_receipt(package_path, component, version)
            if package_path.is_dir()
            else None
        )
        if receipt is None:
            raise ValueError("Pointer target or receipt is invalid")
        return _package_info_from_receipt(package_path, receipt)
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        if not repair:
            raise ActivePointerError(
                f"Invalid active pointer for {component!r}"
            ) from exc
        try:
            pointer_path.unlink(missing_ok=True)
        except OSError as repair_error:
            raise ActivePointerError(
                f"Could not repair active pointer for {component!r}"
            ) from repair_error
        return None


def read_active_package(
    component: str,
    *,
    packages_dir: str | os.PathLike[str] | None = None,
    active_dir: str | os.PathLike[str] | None = None,
    repair: bool = True,
) -> Path | None:
    """Return a validated active package, removing a broken pointer by default."""

    info = read_active_package_info(
        component,
        packages_dir=packages_dir,
        active_dir=active_dir,
        repair=repair,
    )
    return info.package_root if info is not None else None


def _receipt_files(package_path: Path) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for path in sorted(item for item in package_path.rglob("*") if item.is_file()):
        relative = path.relative_to(package_path).as_posix()
        if relative in {RECEIPT_FILENAME, STAGING_MARKER_FILENAME}:
            continue
        files.append(
            {"path": relative, "size": path.stat().st_size, "sha256": _hash_file(path)}
        )
    return files


def _normalize_package_identity(value: Mapping[str, Any]) -> dict[str, Any]:
    try:
        encoded = json.dumps(value, ensure_ascii=True, sort_keys=True)
        normalized = json.loads(encoded)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "package_identity must contain JSON-compatible values"
        ) from exc
    if not isinstance(normalized, dict) or not normalized:
        raise ValueError("package_identity must be a non-empty mapping")
    return normalized


def _activate_package(
    component: str,
    version: str,
    target: Path,
    *,
    package_root: Path,
    active_root: Path,
    health_check: Callable[[Path], bool | None] | None,
    remove_on_health_failure: bool,
) -> Path:
    pointer_path = _pointer_path(active_root, component)
    pointer_existed = pointer_path.exists()
    read_active_package(
        component,
        packages_dir=package_root,
        active_dir=active_root,
        repair=True,
    )
    previous_pointer = pointer_path.read_bytes() if pointer_path.exists() else None
    pointer_was_repaired = pointer_existed and previous_pointer is None
    _atomic_write_json(pointer_path, {"package": version})

    def prune() -> None:
        if pointer_was_repaired:
            # The damaged pointer cannot identify a safe rollback slot. Preserve all
            # existing packages until a later activation has a valid predecessor.
            return
        removed = _prune_validated_packages_locked(
            component,
            package_root / _component_path_id(component),
            package_root=package_root,
            active_root=active_root,
        )
        if removed:
            _LOGGER.info(
                "Pruned %d superseded packages for component %s",
                len(removed),
                component,
            )

    if health_check is None:
        prune()
        return target
    try:
        healthy = health_check(target)
        if healthy is False:
            raise RuntimeError("Health check returned false")
    except Exception as exc:
        # 回滚本身也可能失败（杀软锁住指针文件、磁盘满、权限）。`_atomic_write_bytes`
        # 是「先写临时文件再 os.replace」，写失败则 replace 根本不执行，指针会原样停在
        # 健康检查刚刚失败的那个版本上。而 `read_active_package()` 只校验 receipt
        # （receipt 是完好的，失败的只是健康检查），于是 resolver 会把坏包当 active
        # 交给应用，去跑一个已知跑不起来的 exe/词典，上一个好版本还在盘上却不再被指向。
        # 退一步删掉指针：没有指针 = missing，比指向坏包安全得多。
        pointer_error: OSError | None = None
        pointer_cleared = False
        try:
            if previous_pointer is None:
                pointer_path.unlink(missing_ok=True)
            else:
                _atomic_write_bytes(pointer_path, previous_pointer)
        except OSError as rollback_error:
            pointer_error = rollback_error
            try:
                pointer_path.unlink(missing_ok=True)
            except OSError:
                pointer_cleared = False
            else:
                pointer_cleared = True
        # 失败包的清理不能挂在「回滚成功」这个前提上：任何一条回滚路径都要试着删掉它，
        # 否则一个健康检查失败的包会连同它的完好 receipt 一起留在盘上。
        cleanup_error: OSError | None = None
        previous_version = _pointer_version(previous_pointer)
        if remove_on_health_failure and previous_version != version:
            try:
                lease = try_acquire_exclusive_package_lease(
                    target, timeout_seconds=0.0
                )
                if lease is None:
                    raise OSError("Failed package is in use; cleanup was deferred")
                with lease:
                    shutil.rmtree(target)
            except OSError as error:
                cleanup_error = error
        if pointer_error is not None:
            if not pointer_cleared:
                raise HealthCheckError(
                    "Health check failed and the active pointer could not be rolled back"
                ) from pointer_error
            raise HealthCheckError(
                "Health check failed; the active pointer could not be restored and was "
                f"cleared instead, leaving {component!r} unresolved"
            ) from pointer_error
        if cleanup_error is not None:
            raise HealthCheckError(
                "Health check failed; active component was rolled back but the "
                "failed package could not be removed"
            ) from cleanup_error
        raise HealthCheckError(
            f"Health check failed; active component rolled back from {version!r}"
        ) from exc
    prune()
    return target


def _reactivate_existing_package(
    component: str,
    version: str,
    target: Path,
    *,
    package_identity: dict[str, Any],
    package_root: Path,
    active_root: Path,
    health_check: Callable[[Path], bool | None] | None,
) -> Path:
    receipt = _read_valid_receipt(target, component, version, verify_hashes=True)
    if receipt is None or receipt.get("package_identity") != package_identity:
        raise PackageExistsError(
            f"Immutable package already exists: {component}/{version}"
        )
    return _activate_package(
        component,
        version,
        target,
        package_root=package_root,
        active_root=active_root,
        health_check=health_check,
        remove_on_health_failure=False,
    )


def _publish_component(
    component: str,
    version: str,
    *,
    source_type: str,
    populate: Callable[[Path, str], None],
    receipt_metadata: dict[str, Any],
    package_identity: Mapping[str, Any],
    packages_dir: str | os.PathLike[str] | None,
    active_dir: str | os.PathLike[str] | None,
    health_check: Callable[[Path], bool | None] | None,
) -> Path:
    component = _validate_component_id(component)
    version = _validate_identifier(version, "component version")
    package_root = (
        Path(packages_dir) if packages_dir is not None else COMPONENT_PACKAGES_DIR
    )
    active_root = Path(active_dir) if active_dir is not None else COMPONENT_ACTIVE_DIR
    component_root = package_root / _component_path_id(component)
    target = component_root / version
    package_identity_value = _normalize_package_identity(package_identity)

    _reject_reparse_chain(package_root)
    _reject_reparse_chain(active_root)
    _reject_reparse_chain(component_root)

    with _publish_lock(component, package_root):
        _reject_reparse_chain(package_root)
        _reject_reparse_chain(active_root)
        if target.exists():
            return _reactivate_existing_package(
                component,
                version,
                target,
                package_identity=package_identity_value,
                package_root=package_root,
                active_root=active_root,
                health_check=health_check,
            )
        component_root.mkdir(parents=True, exist_ok=True)
        stale_staging = _cleanup_orphan_staging_locked(component, component_root)
        if stale_staging:
            _LOGGER.info(
                "Reclaimed %d abandoned staging directories for component %s",
                len(stale_staging),
                component,
            )
        # Do not repeat the (potentially long) version in the temporary path.
        # Keep staging beside the target for same-volume atomic publication;
        # mkdtemp reserves a unique short name without a check/create race.
        _reject_reparse_chain(component_root)
        staging = Path(tempfile.mkdtemp(prefix=".i-", dir=component_root))
        _reject_reparse_chain(staging)
        published = False
        staging_owner_token = uuid.uuid4().hex

        try:
            _atomic_write_json(
                staging / STAGING_MARKER_FILENAME,
                {
                    "schema": 1,
                    "kind": "linguaforge-component-staging",
                    "component": component,
                    "created_at": time.time(),
                    "owner": {
                        "pid": os.getpid(),
                        "token": staging_owner_token,
                    },
                    "target": {
                        "component": component,
                        "package": version,
                        "path": str(target.absolute()),
                    },
                    "manifest": {
                        "source_type": source_type,
                        "package_identity": package_identity_value,
                        "receipt_metadata": receipt_metadata,
                    },
                },
            )
            populate(staging, staging_owner_token)
            files = _receipt_files(staging)
            if not files:
                raise InstallError("Component package contains no files")
            receipt = {
                "component": component,
                "version": version,
                "source_type": source_type,
                "installed_at": datetime.now(UTC).isoformat(),
                "files": files,
                **receipt_metadata,
                "package_identity": package_identity_value,
            }
            _atomic_write_json(staging / RECEIPT_FILENAME, receipt)

            if target.exists():
                return _reactivate_existing_package(
                    component,
                    version,
                    target,
                    package_identity=package_identity_value,
                    package_root=package_root,
                    active_root=active_root,
                    health_check=health_check,
                )
            try:
                # Keep the ownership marker through extraction, hashing and
                # receipt writing, then remove it immediately before rename.
                (staging / STAGING_MARKER_FILENAME).unlink()
                os.rename(staging, target)
            except OSError:
                if target.exists():
                    return _reactivate_existing_package(
                        component,
                        version,
                        target,
                        package_identity=package_identity_value,
                        package_root=package_root,
                        active_root=active_root,
                        health_check=health_check,
                    )
                raise
            published = True
            return _activate_package(
                component,
                version,
                target,
                package_root=package_root,
                active_root=active_root,
                health_check=health_check,
                remove_on_health_failure=True,
            )
        finally:
            if not published and staging.exists():
                shutil.rmtree(staging, ignore_errors=True)


def install_component(
    component: str,
    version: str,
    artifact: str | os.PathLike[str],
    *,
    source_type: str,
    direct_filename: str | None = None,
    allowlist: Iterable[str] | None = None,
    required_files: Iterable[str] = (),
    limits: ExtractionLimits = DEFAULT_EXTRACTION_LIMITS,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
    packages_dir: str | os.PathLike[str] | None = None,
    active_dir: str | os.PathLike[str] | None = None,
    health_check: Callable[[Path], bool | None] | None = None,
) -> Path:
    """Publish one direct or ZIP artifact and atomically activate it."""

    source_type = source_type.lower()
    if source_type not in {"direct", "zip"}:
        raise ValueError("source_type must be 'direct' or 'zip'")
    artifact_path = Path(artifact)
    if not artifact_path.is_file():
        raise InstallError(f"Artifact does not exist: {artifact_path}")
    expected_sha256, expected_size = _validate_expected_identity(
        expected_sha256, expected_size
    )
    identity_size = expected_size or artifact_path.stat().st_size
    identity_digest = expected_sha256 or _hash_file(artifact_path)

    def populate(staging: Path, staging_owner_token: str) -> None:
        if source_type == "zip":
            _extract_zip_members_into_owned_staging(
                artifact_path,
                staging,
                component=component,
                owner_token=staging_owner_token,
                allowlist=allowlist,
                required_files=required_files,
                limits=limits,
                expected_sha256=identity_digest,
                expected_size=identity_size,
            )
            return

        filename = _normalize_archive_path(direct_filename or artifact_path.name)
        patterns = (
            tuple(_normalize_archive_path(item, allow_glob=True) for item in allowlist)
            if allowlist is not None
            else None
        )
        required = {_normalize_archive_path(item) for item in required_files}
        if not _matches_allowlist(filename, patterns):
            raise InstallError("Direct artifact is not selected by the allowlist")
        if required - {filename}:
            raise InstallError(
                f"Required files are missing: {sorted(required - {filename})!r}"
            )
        if (
            identity_size > limits.max_file_size
            or identity_size > limits.max_total_size
        ):
            raise InstallError("Direct artifact exceeds the configured size limit")
        output = staging.joinpath(*filename.split("/"))
        output.parent.mkdir(parents=True, exist_ok=True)
        with (
            artifact_path.open("rb") as source,
            output.open("xb") as destination_stream,
        ):
            copied = 0
            copied_digest = hashlib.sha256()
            while chunk := source.read(64 * 1024):
                copied += len(chunk)
                if copied > limits.max_file_size or copied > limits.max_total_size:
                    raise InstallError(
                        "Direct artifact exceeds the configured size limit"
                    )
                copied_digest.update(chunk)
                destination_stream.write(chunk)
        if copied != identity_size or copied_digest.hexdigest() != identity_digest:
            raise InstallError(
                "Direct artifact changed or failed candidate verification"
            )

    return _publish_component(
        component,
        version,
        source_type=source_type,
        populate=populate,
        receipt_metadata={"artifact_sha256": identity_digest},
        package_identity={
            "artifacts": [
                {
                    "filename": direct_filename or artifact_path.name,
                    "sha256": identity_digest,
                    "size": identity_size,
                    "source_type": source_type,
                }
            ]
        },
        packages_dir=packages_dir,
        active_dir=active_dir,
        health_check=health_check,
    )


def install_component_files(
    component: str,
    version: str,
    files: Iterable[tuple[Any, ...]],
    *,
    allowlist: Iterable[str] | None = None,
    required_files: Iterable[str] = (),
    limits: ExtractionLimits = DEFAULT_EXTRACTION_LIMITS,
    package_identity: Mapping[str, Any] | None = None,
    receipt_metadata: Mapping[str, Any] | None = None,
    packages_dir: str | os.PathLike[str] | None = None,
    active_dir: str | os.PathLike[str] | None = None,
    health_check: Callable[[Path], bool | None] | None = None,
) -> Path:
    """Publish several direct files as one indivisible component package."""

    patterns = (
        tuple(_normalize_archive_path(item, allow_glob=True) for item in allowlist)
        if allowlist is not None
        else None
    )
    required = {_normalize_archive_path(item) for item in required_files}
    prepared: list[tuple[Path, str, int, str]] = []
    destinations: dict[str, str] = {}
    total_size = 0

    for item in files:
        if len(item) == 2:
            artifact, direct_filename = item
            candidate_digest = None
            candidate_size = None
        elif len(item) == 4:
            artifact, direct_filename, candidate_digest, candidate_size = item
        else:
            raise ValueError(
                "Each direct file must contain path/name and optional SHA-256/size"
            )
        artifact_path = Path(artifact)
        if not artifact_path.is_file():
            raise InstallError(f"Artifact does not exist: {artifact_path}")
        filename = _normalize_archive_path(direct_filename)
        if not _matches_allowlist(filename, patterns):
            raise InstallError(
                f"Direct artifact is not selected by the allowlist: {filename}"
            )
        key = _collision_key(filename)
        if key in destinations:
            raise InstallError(
                f"Duplicate or case-conflicting direct path: {filename!r}"
            )
        for existing in destinations.values():
            left = _collision_key(existing).split("/")
            right = key.split("/")
            if left == right[: len(left)] or right == left[: len(right)]:
                raise InstallError(f"File/directory direct path conflict: {filename!r}")
        candidate_digest, candidate_size = _validate_expected_identity(
            candidate_digest, candidate_size, allow_empty=True
        )
        size = candidate_size if candidate_size is not None else artifact_path.stat().st_size
        digest = candidate_digest or _hash_file(artifact_path)
        if size > limits.max_file_size:
            raise InstallError(
                f"Direct artifact exceeds the file-size limit: {filename}"
            )
        total_size += size
        if total_size > limits.max_total_size:
            raise InstallError("Direct artifacts exceed the total-size limit")
        destinations[key] = filename
        prepared.append((artifact_path, filename, size, digest))

    if not prepared:
        raise InstallError("At least one direct file is required")
    if len(prepared) > limits.max_files:
        raise InstallError("Direct artifacts exceed the file-count limit")
    missing = required - set(destinations.values())
    if missing:
        raise InstallError(f"Required files are missing: {sorted(missing)!r}")

    def populate(staging: Path, _staging_owner_token: str) -> None:
        for artifact_path, filename, expected_size, expected_digest in prepared:
            output = staging.joinpath(*filename.split("/"))
            output.parent.mkdir(parents=True, exist_ok=True)
            copied = 0
            copied_digest = hashlib.sha256()
            with artifact_path.open("rb") as source, output.open("xb") as destination:
                while chunk := source.read(64 * 1024):
                    copied += len(chunk)
                    if copied > expected_size or copied > limits.max_file_size:
                        raise InstallError(
                            f"Direct artifact changed while copying: {filename}"
                        )
                    copied_digest.update(chunk)
                    destination.write(chunk)
            if copied != expected_size or copied_digest.hexdigest() != expected_digest:
                raise InstallError(f"Direct artifact changed while copying: {filename}")

    metadata: dict[str, Any] = {
        "artifacts": [
            {"path": filename, "sha256": digest, "size": size}
            for _path, filename, size, digest in prepared
        ]
    }
    for key, value in (receipt_metadata or {}).items():
        if key in _RESERVED_RECEIPT_KEYS:
            raise ValueError(f"receipt_metadata must not override {key!r}")
        metadata[key] = value

    return _publish_component(
        component,
        version,
        source_type="direct",
        populate=populate,
        receipt_metadata=metadata,
        package_identity=package_identity
        or {
            "artifacts": [
                {
                    "filename": filename,
                    "sha256": digest,
                    "size": size,
                    "source_type": "direct",
                }
                for _path, filename, size, digest in prepared
            ]
        },
        packages_dir=packages_dir,
        active_dir=active_dir,
        health_check=health_check,
    )
