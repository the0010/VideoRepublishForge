"""Synchronous, Qt-free coordination of component discovery and installation."""

from __future__ import annotations

import fnmatch
import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from collections import deque
from collections.abc import Callable, Container, Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path, PurePath, PurePosixPath
from typing import Any

from subforge_app.local_data_paths import (
    COMPONENT_ACTIVE_DIR,
    COMPONENT_DOWNLOADS_DIR,
    COMPONENT_PACKAGES_DIR,
)

from .catalog import COMPONENT_CATALOG
from .hunspell_catalog import HUNSPELL_CATALOG
from .installer import (
    DEFAULT_EXTRACTION_LIMITS,
    SPEECH_MODEL_EXTRACTION_LIMITS,
    InstallError,
    extract_zip_members,
    install_component_files,
)
from .installer import ExtractionLimits
from .speech_models import (
    speech_model_entry_for_component,
    validate_model_directory,
)
from .runtime_catalog import runtime_profile_for_component
from subforge_app.speech.runtime import (
    runtime_package_identity,
    runtime_tree_files,
    validate_runtime_directory,
    validate_runtime_staging,
)
from .models import (
    ArtifactCandidate,
    ComponentCandidate,
    ComponentKind,
    ComponentSpec,
    OperationPhase,
    OperationSnapshot,
    SourceKind,
    candidate_package_identity,
)
from .providers import (
    BundledFallbackManifestProvider,
    ComponentVersionChoice,
    OfficialSourceProvider,
)
from .transfer import (
    CancellationToken,
    DownloadCancelled,
    HashMismatchError,
    SizeMismatchError,
    download_file,
    target_lock,
)


_LOGGER = logging.getLogger(__name__)

RUNTIME_EXTRACTION_LIMITS = ExtractionLimits(
    max_files=50_000,
    max_file_size=8 * 1024 * 1024 * 1024,
    max_total_size=12 * 1024 * 1024 * 1024,
)
# Official wheels include small repetitive test datasets (pooch and SciPy).
# A ratio alone misclassifies these; larger members still require <= 200:1,
# and all members count toward the unchanged profile-wide extraction limits.
_RUNTIME_COMPRESSION_RATIO_ALLOWANCE = 1024 * 1024

SnapshotCallback = Callable[[OperationSnapshot], None]
FallbackProviderFactory = Callable[..., Any]
DownloadFunction = Callable[..., Path]
InstallFunction = Callable[..., Path]


def _call_provider_resolve(
    provider: Any,
    component_id: str,
    cancellation_token: CancellationToken,
    *,
    version: str | None = None,
) -> Any:
    """Call the cancellation-aware provider protocol with legacy compatibility.

    Signature binding decides whether an old fake/provider accepts the keyword;
    exceptions raised by the provider body are never used for that decision.
    """

    resolve = provider.resolve
    try:
        signature = inspect.signature(resolve)
    except (TypeError, ValueError):
        kwargs = {"cancellation_token": cancellation_token}
        if version is not None:
            kwargs["version"] = version
        return resolve(component_id, **kwargs)
    kwargs = {"cancellation_token": cancellation_token}
    if version is not None:
        kwargs["version"] = version
    try:
        signature.bind(component_id, **kwargs)
    except TypeError:
        if version is not None:
            try:
                signature.bind(component_id, version=version)
            except TypeError as exc:
                raise ComponentServiceError(
                    "The selected official source does not support historical versions"
                ) from exc
            return resolve(component_id, version=version)
        try:
            signature.bind(component_id, cancellation_token=cancellation_token)
        except TypeError:
            return resolve(component_id)
        return resolve(component_id)
    return resolve(component_id, **kwargs)


def _call_provider_available_versions(
    provider: Any, component_id: str, cancellation_token: CancellationToken | None
) -> Any:
    """Call version history with cancellation while retaining old provider fakes."""

    method = getattr(provider, "available_versions", None)
    if not callable(method):
        return None
    if cancellation_token is not None:
        cancellation_token.raise_if_cancelled()
    try:
        signature = inspect.signature(method)
    except (TypeError, ValueError):
        return method(component_id, cancellation_token=cancellation_token)
    try:
        signature.bind(component_id, cancellation_token=cancellation_token)
    except TypeError:
        try:
            signature.bind(component_id)
        except TypeError as exc:
            raise ComponentServiceError(
                "The official source exposes an invalid version history method"
            ) from exc
        result = method(component_id)
    else:
        result = method(component_id, cancellation_token=cancellation_token)
    if cancellation_token is not None:
        cancellation_token.raise_if_cancelled()
    return result


#: AFF 指令行形如 ``SET UTF-8`` / ``SFX A Y 1``：全大写关键字打头。
_AFF_DIRECTIVE_RE = re.compile(r"^[A-Z][A-Z0-9_]*(?:\s|$)")
#: Hunspell 的编码名不总是 Python 的 codec 名，能对上的在这里映射。对不上的
#: 名字（ISCII-DEVANAGARI 等）不能因此判定词典损坏，见 _decode_dictionary_bytes。
_AFF_ENCODING_ALIASES = {
    "microsoft-cp1251": "cp1251",
    "tis620-2533": "tis-620",
}
#: 缺少 ``SET`` 时 Hunspell 的默认编码是 ISO8859-1，不是 UTF-8。按 UTF-8 解会
#: 把不写 SET、正文含重音字节的老 fr/de/es 词典误判成损坏。
_AFF_DEFAULT_ENCODING = "iso8859-1"
#: 文本类词典文件里合法的控制字节，只有这几个空白符。
_TEXT_CONTROL_BYTES = frozenset(b"\t\n\v\f\r")
#: 取消/失败的下载会刻意保留 ``<sha256>.part`` 以便续传，但一直留着的话，一次取消
#: 掉的 3 GB 模型会永久占着下载目录。一天足够覆盖"当天改主意再点一次"的续传场景，
#: 再长就只是磁盘占用了。回收时机见 :func:`prune_download_artifacts` 的调用方：
#: 组件页每次「检查」，以及 `main.py` 的启动维护——后者保证关掉程序也会被清掉。
_DOWNLOAD_CACHE_MAX_AGE_SECONDS = 24 * 60 * 60
#: 终态操作不再持有任何 ``.part``，只有这些相位需要保护自己的在途文件。
_ACTIVE_PHASES = frozenset(
    {
        OperationPhase.IDLE,
        OperationPhase.QUERYING_UPSTREAM,
        OperationPhase.QUERYING_FALLBACK,
        OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
        OperationPhase.READY,
        OperationPhase.DOWNLOADING,
        OperationPhase.VERIFYING,
        OperationPhase.INSTALLING,
        OperationPhase.CANCELLING,
    }
)
# 只有已经领取安装工作的操作会实际读取成品文件。READY 不能算占用：它若直接
# 取消，没有后续 finally 可替一次失败操作回收之前跳过的共享成品。
_ARTIFACT_USE_PHASES = frozenset(
    {
        OperationPhase.DOWNLOADING,
        OperationPhase.VERIFYING,
        OperationPhase.INSTALLING,
        OperationPhase.CANCELLING,
    }
)
_HEALTH_CHECK_TIMEOUTS = {"whisper-cpu": 30.0, "whisper-cuda": 60.0}
_TERMINAL_PHASES = frozenset(
    {OperationPhase.CANCELLED, OperationPhase.COMPLETE, OperationPhase.FAILED}
)


def _declared_aff_encoding(raw: bytes) -> str:
    """Return the encoding an AFF file declares with its ``SET`` directive."""
    for line in raw.splitlines()[:64]:
        text = line.decode("ascii", "ignore").strip()
        if text.upper().startswith("SET "):
            declared = text[4:].strip().casefold()
            if declared:
                return _AFF_ENCODING_ALIASES.get(declared, declared)
            break
    return _AFF_DEFAULT_ENCODING


def _reject_binary_content(raw: bytes, label: str) -> None:
    """Reject bytes no text-based Hunspell file can legitimately contain.

    这条规则不依赖编码：即使 ``SET`` 声明了一个 Python 不认识的编码名而走了
    latin-1 退路（latin-1 永远解得开，拦不住任何东西），二进制垃圾仍然会在
    这里被拦下，不会拿到免检牌。
    """
    if any(byte < 32 and byte not in _TEXT_CONTROL_BYTES for byte in raw):
        raise InstallError(f"Hunspell {label} contains binary control bytes")


def _decode_dictionary_bytes(raw: bytes, encoding: str, label: str) -> str:
    try:
        return raw.decode(encoding)
    except LookupError:
        # 声明了 Python 不认识的编码名。Hunspell 的合法编码名并不都有对应的
        # Python codec，这不足以判定词典损坏，退回按字节解释继续做结构校验。
        return raw.decode("latin-1")
    except UnicodeDecodeError as exc:
        raise InstallError(
            f"Hunspell {label} cannot be decoded as its declared {encoding!r} encoding"
        ) from exc


def _validate_hunspell_pair(aff_path: Path, dic_path: Path) -> None:
    """Check that an AFF/DIC pair is structurally a dictionary, not garbage.

    这是缺少 spylls 时的替代校验：拦下空文件、二进制垃圾和结构上根本不像
    词典的内容，而不是什么都不查就放行。它只看 AFF 全文和 DIC 首行，**拦不住
    尾部截断**——头部完好的截断包一律放行，真正的解析校验要靠 spylls。
    """
    for path in (aff_path, dic_path):
        if path.stat().st_size <= 0:
            raise InstallError(f"Hunspell dictionary file is empty: {path.name}")

    aff_raw = aff_path.read_bytes()
    _reject_binary_content(aff_raw, "AFF")
    encoding = _declared_aff_encoding(aff_raw)
    aff_text = _decode_dictionary_bytes(aff_raw, encoding, "AFF")
    directives = [
        line.lstrip("﻿").strip()
        for line in aff_text.splitlines()
        if line.strip() and not line.lstrip("﻿").lstrip().startswith("#")
    ]
    if not any(_AFF_DIRECTIVE_RE.match(line) for line in directives):
        raise InstallError("Hunspell AFF contains no parsable directive")

    dic_head_raw = dic_path.read_bytes().split(b"\n", 1)[0]
    _reject_binary_content(dic_head_raw, "DIC")
    dic_head = _decode_dictionary_bytes(dic_head_raw, encoding, "DIC")
    tokens = dic_head.lstrip("﻿").strip().split()
    if not tokens or not tokens[0].isdigit():
        raise InstallError("Hunspell DIC does not start with an entry count")


class ComponentServiceError(Exception):
    """A coordinated component operation could not be completed."""


class OperationNotFoundError(ComponentServiceError, KeyError):
    """The requested operation ID is unknown."""


class InvalidOperationStateError(ComponentServiceError, RuntimeError):
    """An operation method was called from an invalid phase."""


@dataclass
class _Operation:
    snapshot: OperationSnapshot
    token: CancellationToken
    committing: bool = False


_ALLOWED_TRANSITIONS: dict[OperationPhase, frozenset[OperationPhase]] = {
    OperationPhase.IDLE: frozenset(
        {OperationPhase.QUERYING_UPSTREAM, OperationPhase.CANCELLING}
    ),
    OperationPhase.QUERYING_UPSTREAM: frozenset(
        {
            OperationPhase.READY,
            OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
            OperationPhase.FAILED,
            OperationPhase.CANCELLING,
            OperationPhase.CANCELLED,
        }
    ),
    OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT: frozenset(
        {
            OperationPhase.QUERYING_UPSTREAM,
            OperationPhase.QUERYING_FALLBACK,
            OperationPhase.FAILED,
            OperationPhase.CANCELLING,
        }
    ),
    OperationPhase.QUERYING_FALLBACK: frozenset(
        {
            OperationPhase.READY,
            OperationPhase.FAILED,
            OperationPhase.CANCELLING,
            OperationPhase.CANCELLED,
        }
    ),
    OperationPhase.READY: frozenset(
        {
            OperationPhase.DOWNLOADING,
            OperationPhase.VERIFYING,
            OperationPhase.CANCELLING,
        }
    ),
    OperationPhase.DOWNLOADING: frozenset(
        {
            OperationPhase.VERIFYING,
            OperationPhase.CANCELLING,
            OperationPhase.CANCELLED,
            OperationPhase.FAILED,
        }
    ),
    OperationPhase.VERIFYING: frozenset(
        {
            OperationPhase.INSTALLING,
            OperationPhase.CANCELLING,
            OperationPhase.CANCELLED,
            OperationPhase.FAILED,
        }
    ),
    OperationPhase.INSTALLING: frozenset(
        {
            OperationPhase.COMPLETE,
            OperationPhase.CANCELLING,
            OperationPhase.CANCELLED,
            OperationPhase.FAILED,
        }
    ),
    OperationPhase.CANCELLING: frozenset({OperationPhase.CANCELLED}),
    OperationPhase.CANCELLED: frozenset(),
    OperationPhase.COMPLETE: frozenset(),
    OperationPhase.FAILED: frozenset(),
}


def prune_download_artifacts(
    downloads_dir: str | os.PathLike[str],
    *,
    max_age_seconds: float = _DOWNLOAD_CACHE_MAX_AGE_SECONDS,
    protected_digests: Container[str] = frozenset(),
    protected_operations: Container[str] = frozenset(),
) -> list[Path]:
    """回收下载目录里的未完成下载，返回真正删掉的路径。

    三类垃圾，成因不同：

    - ``artifacts/<sha256>.part``：取消或失败的下载刻意留着以便续传。空置超过
      ``max_age_seconds`` 才回收；在途下载会持续刷新 mtime，续传中的不会被误删。
    - ``artifacts/<sha256>.part.meta``：只有 ETag 之类的续传元数据。对应的 ``.part``
      已经不在时它就是纯垃圾，不必等空置时长——没有 ``.part`` 可续的元数据毫无用处。
    - ``<operation_id>/``：一次安装的解包目录，正常路径在 ``install`` 的 ``finally``
      里删。进程崩溃或断电时会留下，同样按空置时长回收。

    内容寻址的成品文件（不带 ``.part`` 后缀）永远不动：那是已经校验通过的制品。
    """

    root = Path(downloads_dir)
    cutoff = time.time() - max(0.0, float(max_age_seconds))
    removed: list[Path] = []
    artifact_root = root / "artifacts"
    try:
        entries = sorted(artifact_root.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if not (entry.name.endswith(".part") or entry.name.endswith(".part.meta")):
            continue
        digest = entry.name.split(".", 1)[0]
        if digest in protected_digests:
            continue
        orphan_meta = entry.name.endswith(".part.meta") and not (
            artifact_root / f"{digest}.part"
        ).exists()
        try:
            if not entry.is_file():
                continue
            if not orphan_meta and entry.stat().st_mtime > cutoff:
                continue
            # 删除必须与同目标的下载互斥，且拿到锁后要复核：等锁期间可能有新的
            # 下载刚好续上了这个 .part。
            with target_lock(artifact_root / digest):
                if not orphan_meta and entry.stat().st_mtime > cutoff:
                    continue
                if orphan_meta and (artifact_root / f"{digest}.part").exists():
                    continue
                entry.unlink()
        except OSError:
            continue
        removed.append(entry)

    try:
        leftovers = sorted(item for item in root.iterdir() if item.is_dir())
    except OSError:
        leftovers = []
    for directory in leftovers:
        if directory.name in {"artifacts", "frontend_winui"} or directory.name in protected_operations:
            continue
        try:
            if directory.stat().st_mtime > cutoff:
                continue
            shutil.rmtree(directory)
        except OSError:
            continue
        removed.append(directory)
    return removed


class ComponentService:
    """Coordinate explicit source selection, download, and atomic installation.

    Methods are synchronous. A caller may invoke :meth:`cancel` from another
    thread, or from the snapshot callback, while provider/download work runs.
    """

    def __init__(
        self,
        official_provider: OfficialSourceProvider | None = None,
        *,
        fallback_provider_factory: FallbackProviderFactory = BundledFallbackManifestProvider,
        download: DownloadFunction = download_file,
        installer: InstallFunction = install_component_files,
        downloads_dir: str | os.PathLike[str] | None = None,
        packages_dir: str | os.PathLike[str] | None = None,
        active_dir: str | os.PathLike[str] | None = None,
        callback: SnapshotCallback | None = None,
        health_check: Callable[[Path], bool | None] | None = None,
        catalog: Mapping[str, ComponentSpec] = COMPONENT_CATALOG,
        disk_usage: Callable[[Path], Any] = shutil.disk_usage,
        operation_history_limit: int = 128,
    ) -> None:
        self._official_provider = official_provider or OfficialSourceProvider()
        self._fallback_provider_factory = fallback_provider_factory
        self._download = download
        self._installer = installer
        self.downloads_dir = Path(downloads_dir or COMPONENT_DOWNLOADS_DIR)
        self.packages_dir = Path(packages_dir or COMPONENT_PACKAGES_DIR)
        self.active_dir = Path(active_dir or COMPONENT_ACTIVE_DIR)
        self._callback = callback
        self._health_check = health_check
        self._catalog = catalog
        self._disk_usage = disk_usage
        if type(operation_history_limit) is not int or operation_history_limit <= 0:
            raise ValueError("operation_history_limit must be a positive integer")
        self._operation_history_limit = operation_history_limit
        self._operations: dict[str, _Operation] = {}
        self._terminal_operations: deque[str] = deque()
        self._lock = threading.RLock()

    def prune_download_cache(
        self, *, max_age_seconds: float = _DOWNLOAD_CACHE_MAX_AGE_SECONDS
    ) -> list[Path]:
        """回收本服务下载目录里的未完成下载，保护在途操作正在用的那些。"""

        with self._lock:
            operations = frozenset(self._operations)
        return prune_download_artifacts(
            self.downloads_dir,
            max_age_seconds=max_age_seconds,
            protected_digests=self._pending_artifact_digests(),
            protected_operations=operations,
        )

    def _pending_artifact_digests(self) -> frozenset[str]:
        digests: set[str] = set()
        with self._lock:
            operations = list(self._operations.values())
        for operation in operations:
            snapshot = operation.snapshot
            if snapshot.phase not in _ACTIVE_PHASES:
                continue
            candidate = snapshot.candidate
            if candidate is None:
                continue
            digests.update(artifact.sha256 for artifact in candidate.artifacts)
        return frozenset(digests)

    def check(
        self,
        component_id: str,
        *,
        fallback_available: bool = False,
        version: str | None = None,
    ) -> OperationSnapshot:
        """Query the latest official release or one explicitly selected release.

        Fallback consent is available only for a latest-source check. A historical
        selection always remains attached to the official release it names.
        """

        # 组件中心每次「检查」都顺带扫一次下载缓存：这是唯一由用户触发、又不在
        # 下载热路径上的时机，缓存 GC 失败不得影响检查本身。
        try:
            self.prune_download_cache()
        except Exception:  # noqa: BLE001 - 缓存回收是尽力而为
            pass
        operation_id = uuid.uuid4().hex
        operation = _Operation(
            OperationSnapshot(
                operation_id=operation_id,
                component_id=component_id,
                requested_version=version,
            ),
            CancellationToken(),
        )
        with self._lock:
            self._operations[operation_id] = operation
        self._notify(operation.snapshot)
        self._transition(operation_id, OperationPhase.QUERYING_UPSTREAM)
        return self._resolve_provider(
            operation_id,
            self._official_provider,
            expected_source=SourceKind.OFFICIAL,
            failure_phase=(
                OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT
                if fallback_available and version is None
                else OperationPhase.FAILED
            ),
        )

    def available_versions(
        self,
        component_id: str,
        *,
        cancellation_token: CancellationToken | None = None,
    ) -> tuple[ComponentVersionChoice, ...] | None:
        """Return verified official history for a component, when supported."""

        versions = _call_provider_available_versions(
            self._official_provider, component_id, cancellation_token
        )
        if versions is None:
            return None
        if not isinstance(versions, (list, tuple)) or not all(
            isinstance(item, ComponentVersionChoice) for item in versions
        ):
            raise ComponentServiceError("Official source returned invalid version history")
        return tuple(versions)

    def retry_official(self, operation_id: str) -> OperationSnapshot:
        """Retry the official source after an upstream failure."""

        self._require_phase(
            operation_id, OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT
        )
        self._transition(
            operation_id,
            OperationPhase.QUERYING_UPSTREAM,
            candidate=None,
            error=None,
        )
        return self._resolve_provider(
            operation_id,
            self._official_provider,
            expected_source=SourceKind.OFFICIAL,
            failure_phase=OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
        )

    def approve_fallback(self, operation_id: str) -> OperationSnapshot:
        """Use the bundled fallback only after explicit per-operation consent."""

        self._require_phase(
            operation_id, OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT
        )
        self._transition(
            operation_id,
            OperationPhase.QUERYING_FALLBACK,
            candidate=None,
            error=None,
        )
        operation = self._operation(operation_id)
        if operation.token.is_cancelled:
            return self._cancelled(
                operation_id, DownloadCancelled("Operation cancelled")
            )
        try:
            provider = self._fallback_provider_factory(user_consented=True)
        except Exception as exc:
            if operation.token.is_cancelled:
                return self._cancelled(operation_id, exc)
            return self._transition(
                operation_id, OperationPhase.FAILED, error=self._error_text(exc)
            )
        return self._resolve_provider(
            operation_id,
            provider,
            expected_source=SourceKind.FALLBACK,
            failure_phase=OperationPhase.FAILED,
        )

    def install(self, operation_id: str) -> OperationSnapshot:
        """Download every artifact and install the candidate as one package."""

        started = self._begin_install(operation_id)
        if started is None:
            return self.snapshot(operation_id)
        candidate, total = started

        downloaded: list[Path] = []
        artifact_locks = ExitStack()
        completed = 0
        operation = self._operation(operation_id)
        try:
            destinations = [
                self._download_destination(artifact) for artifact in candidate.artifacts
            ]
            # 先取锁再算空间：锁到手之前谁都不知道缓存里现在有什么，等锁本身也
            # 必须能被取消（N-18）。
            for destination in sorted(set(destinations), key=lambda item: str(item)):
                lock = target_lock(destination)
                lock.acquire(cancellation_token=operation.token)
                artifact_locks.callback(lock.release)
            operation.token.raise_if_cancelled()
            # 只有缺失或无效的制品才会真的产生下载字节。一份完整且摘要正确的缓存
            # 不占任何新增空间，不能拿制品全量去要求下载卷（N-19）。解压和 package
            # copy 的空间门禁不受影响，它们在后面照常执行。
            pending = 0
            for artifact, destination in zip(
                candidate.artifacts, destinations, strict=True
            ):
                operation.token.raise_if_cancelled()
                if not self._cached_artifact_is_valid(destination, artifact):
                    pending += artifact.size
            if pending:
                self._require_disk_space(self.downloads_dir, pending, "download")
            for artifact, destination in zip(
                candidate.artifacts, destinations, strict=True
            ):
                operation.token.raise_if_cancelled()

                def progress(
                    current: int,
                    _artifact_total: int | None,
                    *,
                    offset: int = completed,
                ) -> None:
                    self._progress(operation_id, offset + current, total)

                result = self._download(
                    artifact.url,
                    destination,
                    artifact.sha256,
                    expected_size=artifact.size,
                    cancellation_token=operation.token,
                    progress=progress,
                )
                downloaded.append(Path(result))
                completed += artifact.size
                self._progress(operation_id, completed, total)

            operation.token.raise_if_cancelled()
            self._transition(operation_id, OperationPhase.VERIFYING)
            for artifact, path in zip(candidate.artifacts, downloaded, strict=True):
                operation.token.raise_if_cancelled()
                self._verify_download(path, artifact.size, artifact.sha256)
            return self._install_verified_artifacts(
                operation_id, candidate, downloaded, total
            )
        except DownloadCancelled as exc:
            return self._cancelled(operation_id, exc)
        except Exception as exc:
            if operation.token.is_cancelled and not operation.committing:
                return self._cancelled(operation_id, exc)
            return self._transition(
                operation_id, OperationPhase.FAILED, error=self._error_text(exc)
            )
        finally:
            try:
                self._cleanup_downloaded_files(downloaded, operation_id)
            finally:
                artifact_locks.close()

    def install_from_local_artifacts(
        self,
        operation_id: str,
        selected_paths: Iterable[str | os.PathLike[str]],
    ) -> OperationSnapshot:
        """Install local files only when they exactly match the READY candidate.

        The selected files may be in any order and may have been renamed. They are
        matched as a multiset by exact size and SHA-256, then enter the same
        controlled layout, staging, receipt, publish, health-check, and rollback
        path as downloaded artifacts. User-selected source files are never moved or
        deleted.
        """

        started = self._begin_install(
            operation_id, initial_phase=OperationPhase.VERIFYING
        )
        if started is None:
            return self.snapshot(operation_id)
        candidate, total = started
        operation = self._operation(operation_id)
        try:
            verified = self._verify_local_artifacts(
                candidate, selected_paths, operation.token
            )
            return self._install_verified_artifacts(
                operation_id, candidate, verified, total
            )
        except DownloadCancelled as exc:
            return self._cancelled(operation_id, exc)
        except Exception as exc:
            if operation.token.is_cancelled and not operation.committing:
                return self._cancelled(operation_id, exc)
            return self._transition(
                operation_id, OperationPhase.FAILED, error=self._error_text(exc)
            )

    def _install_verified_artifacts(
        self,
        operation_id: str,
        candidate: ComponentCandidate,
        artifacts: list[Path],
        total: int,
    ) -> OperationSnapshot:
        """Run the shared transaction after all candidate artifacts are trusted."""

        operation = self._operation(operation_id)
        extraction_dirs: list[Path] = []
        try:
            operation.token.raise_if_cancelled()
            extraction_size = sum(
                self._zip_uncompressed_size(path)
                for artifact, path in zip(candidate.artifacts, artifacts, strict=True)
                if artifact.source_type == "zip"
            )
            if extraction_size:
                self._require_disk_space(
                    self.downloads_dir, extraction_size, "extraction"
                )
            package_files, required_files, extraction_dirs = (
                self._prepare_package_files(candidate, artifacts, operation_id)
            )
            installation_size = sum(
                Path(item[0]).stat().st_size for item in package_files
            )
            self._require_disk_space(
                self.packages_dir, installation_size, "installation"
            )
            operation.token.raise_if_cancelled()
            self._transition(operation_id, OperationPhase.INSTALLING)
            self._begin_commit(operation_id)
            spec = self._catalog[candidate.component_id]
            speech_entry = speech_model_entry_for_component(candidate.component_id)
            runtime_profile = runtime_profile_for_component(candidate.component_id)
            if self._health_check is not None:
                health_check = self._health_check
            elif speech_entry is not None:
                expected_identity = candidate_package_identity(candidate)

                def health_check(package: Path) -> bool:
                    validate_model_directory(
                        speech_entry.model_id,
                        package,
                        expected_identity=expected_identity,
                        verify_hashes=True,
                    )
                    return True

            elif runtime_profile is not None:
                expected_identity = candidate_package_identity(candidate)

                def health_check(package: Path) -> bool:
                    validate_runtime_staging(
                        runtime_profile.profile_id,
                        package,
                        expected_identity=expected_identity,
                    )
                    return True

            else:
                health_check = lambda package: self._default_health_check(spec, package)
            self._installer(
                candidate.component_id,
                candidate.version,
                package_files,
                allowlist=required_files,
                required_files=required_files,
                limits=(
                    SPEECH_MODEL_EXTRACTION_LIMITS
                    if speech_entry is not None
                    else RUNTIME_EXTRACTION_LIMITS
                    if runtime_profile is not None
                    else DEFAULT_EXTRACTION_LIMITS
                ),
                packages_dir=self.packages_dir,
                active_dir=self.active_dir,
                health_check=health_check,
                package_identity=candidate_package_identity(candidate),
                receipt_metadata={"source_kind": candidate.source_kind.value},
            )
            return self._transition(
                operation_id,
                OperationPhase.COMPLETE,
                bytes_done=total,
                bytes_total=total,
                error=None,
            )
        finally:
            for directory in extraction_dirs:
                shutil.rmtree(directory, ignore_errors=True)
            # 解包目录挂在 `downloads/<operation_id>/` 下；只删到 `.extract-N`
            # 一层会让每一次含 ZIP 的安装都留下一个空的操作目录，永不回收。
            shutil.rmtree(self.downloads_dir / operation_id, ignore_errors=True)

    @classmethod
    def _verify_local_artifacts(
        cls,
        candidate: ComponentCandidate,
        selected_paths: Iterable[str | os.PathLike[str]],
        cancellation_token: CancellationToken,
    ) -> list[Path]:
        """Return local paths ordered to the candidate's artifact sequence."""

        try:
            selected = tuple(Path(path) for path in selected_paths)
        except (TypeError, ValueError, OSError) as exc:
            raise InstallError("Local artifact paths are invalid") from exc
        if len(selected) != len(candidate.artifacts):
            raise InstallError(
                "Local artifact count does not match the checked candidate: "
                f"expected {len(candidate.artifacts)}, received {len(selected)}"
            )

        normalized_paths: set[str] = set()
        for path in selected:
            normalized = os.path.normcase(os.path.abspath(os.fspath(path)))
            if normalized in normalized_paths:
                raise InstallError("Local artifact paths must be distinct")
            normalized_paths.add(normalized)

        remaining = list(enumerate(candidate.artifacts))
        ordered: list[Path | None] = [None] * len(candidate.artifacts)
        for path in selected:
            cancellation_token.raise_if_cancelled()
            try:
                if not path.is_file():
                    raise InstallError(f"Local artifact does not exist: {path}")
                size = path.stat().st_size
            except InstallError:
                raise
            except OSError as exc:
                raise InstallError(f"Could not inspect local artifact: {path}") from exc

            size_matches = [
                (index, artifact)
                for index, artifact in remaining
                if artifact.size == size
            ]
            if not size_matches:
                raise InstallError(
                    f"Local artifact failed expected-size verification: {path}"
                )
            digest = cls._hash_local_artifact(path, cancellation_token)
            identity_matches = [
                (index, artifact)
                for index, artifact in size_matches
                if artifact.sha256 == digest
            ]
            if not identity_matches:
                raise InstallError(
                    f"Local artifact failed SHA-256 verification: {path}"
                )
            matched_index, matched_artifact = identity_matches[0]
            ordered[matched_index] = path
            remaining.remove((matched_index, matched_artifact))

        if remaining or any(path is None for path in ordered):
            raise InstallError("Local artifacts do not match the checked candidate")
        return [path for path in ordered if path is not None]

    @staticmethod
    def _hash_local_artifact(
        path: Path, cancellation_token: CancellationToken
    ) -> str:
        """Hash a stable local file without trusting a path-only pre-check."""

        try:
            with path.open("rb") as stream:
                before = os.fstat(stream.fileno())
                digest = hashlib.sha256()
                while chunk := stream.read(64 * 1024):
                    cancellation_token.raise_if_cancelled()
                    digest.update(chunk)
                cancellation_token.raise_if_cancelled()
                after = os.fstat(stream.fileno())
            final = path.stat()
        except DownloadCancelled:
            raise
        except OSError as exc:
            raise InstallError(f"Could not read local artifact: {path}") from exc

        def identity(value: os.stat_result) -> tuple[int, int, int, int]:
            return (
                value.st_dev,
                value.st_ino,
                value.st_size,
                value.st_mtime_ns,
            )

        if identity(before) != identity(after) or identity(after) != identity(final):
            raise InstallError(f"Local artifact changed while verifying: {path}")
        return digest.hexdigest()

    @staticmethod
    def _cached_artifact_is_valid(path: Path, artifact: ArtifactCandidate) -> bool:
        """Is this artifact already on disk, complete and digest-correct?

        只在已经持有该目标的 artifact lock 时调用：否则另一个下载可能正在写同一个
        文件，读到的长度和摘要都不代表任何稳定状态。这里从不删除任何东西——无效的
        缓存交给 downloader 处理，它本来就要重新校验一次。
        """

        try:
            if not path.is_file() or path.stat().st_size != artifact.size:
                return False
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                while chunk := stream.read(64 * 1024):
                    digest.update(chunk)
        except OSError:
            return False
        return digest.hexdigest() == artifact.sha256

    def _require_disk_space(self, path: Path, required: int, stage: str) -> None:
        probe = path
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        available = int(self._disk_usage(probe).free)
        if available < required:
            raise InstallError(
                f"Insufficient disk space before {stage}: "
                f"requires {required:,} bytes, {available:,} bytes available "
                "(ENOSPC)"
            )

    @staticmethod
    def _zip_uncompressed_size(path: Path) -> int:
        try:
            with zipfile.ZipFile(path, "r") as archive:
                return sum(
                    info.file_size
                    for info in archive.infolist()
                    if not info.is_dir()
                )
        except (zipfile.BadZipFile, zipfile.LargeZipFile):
            # Controlled extraction below reports the archive-specific error.
            return 0

    def cancel(self, operation_id: str) -> OperationSnapshot:
        """Request cooperative cancellation without deleting resumable parts."""

        operation = self._operation(operation_id)
        with self._lock:
            phase = operation.snapshot.phase
            if phase is OperationPhase.CANCELLED:
                return operation.snapshot
            if phase is OperationPhase.CANCELLING:
                return operation.snapshot
            if phase in {OperationPhase.COMPLETE, OperationPhase.FAILED}:
                raise InvalidOperationStateError(
                    f"Cannot cancel operation while it is {phase.value}"
                )
            if phase is OperationPhase.INSTALLING and operation.committing:
                raise InvalidOperationStateError(
                    "Cannot cancel after the atomic installation commit has started"
                )
            operation.token.cancel()
            cancelling = replace(operation.snapshot, phase=OperationPhase.CANCELLING)
            operation.snapshot = cancelling
            immediate = phase in {
                OperationPhase.IDLE,
                OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
                OperationPhase.READY,
            }
            if immediate:
                cancelled = replace(cancelling, phase=OperationPhase.CANCELLED)
                operation.snapshot = cancelled
        self._notify(cancelling)
        if immediate:
            self._notify(cancelled)
            self._record_terminal(operation_id)
            return cancelled
        return cancelling

    def snapshot(self, operation_id: str) -> OperationSnapshot:
        """Return the current immutable snapshot for an operation."""

        return self._operation(operation_id).snapshot

    def _resolve_provider(
        self,
        operation_id: str,
        provider: Any,
        *,
        expected_source: SourceKind,
        failure_phase: OperationPhase,
    ) -> OperationSnapshot:
        operation = self._operation(operation_id)
        if operation.token.is_cancelled:
            return self._cancelled(
                operation_id, DownloadCancelled("Operation cancelled")
            )
        try:
            candidate = _call_provider_resolve(
                provider,
                operation.snapshot.component_id,
                operation.token,
                version=operation.snapshot.requested_version,
            )
            if not isinstance(candidate, ComponentCandidate):
                raise ComponentServiceError("Provider returned an invalid candidate")
            if candidate.component_id != operation.snapshot.component_id:
                raise ComponentServiceError("Provider returned a different component")
            if candidate.source_kind is not expected_source:
                raise ComponentServiceError("Provider mislabeled the candidate source")
        except DownloadCancelled as exc:
            return self._cancelled(operation_id, exc)
        except Exception as exc:
            if operation.token.is_cancelled:
                return self._cancelled(operation_id, exc)
            return self._transition(
                operation_id, failure_phase, candidate=None, error=self._error_text(exc)
            )
        if operation.token.is_cancelled:
            return self._cancelled(
                operation_id, DownloadCancelled("Operation cancelled")
            )
        return self._transition(
            operation_id, OperationPhase.READY, candidate=candidate, error=None
        )

    def _prepare_package_files(
        self,
        candidate: ComponentCandidate,
        downloaded: list[Path],
        operation_id: str,
    ) -> tuple[list[tuple[Any, ...]], tuple[str, ...], list[Path]]:
        try:
            spec = self._catalog[candidate.component_id]
        except KeyError as exc:
            raise InstallError(
                f"No controlled installation layout for {candidate.component_id!r}"
            ) from exc
        runtime_profile = runtime_profile_for_component(candidate.component_id)
        if runtime_profile is not None:
            return self._prepare_runtime_package_files(
                candidate, downloaded, operation_id, runtime_profile
            )

        package_files: list[tuple[Path, str]] = []
        extraction_dirs: list[Path] = []
        direct: list[tuple[Path, str, str, int]] = []
        # 每个中间文件的期望摘要，直连制品来自候选，ZIP 派生项来自解包时的实写字节。
        direct_expectations: dict[Path, tuple[str | None, int | None]] = {}
        try:
            if candidate.component_id == "pot-provider":
                expected_artifacts = {
                    ("bgutil-pot-windows-x86_64.exe", "direct"),
                    ("bgutil-ytdlp-pot-provider-rs.zip", "zip"),
                }
                actual_artifacts = {
                    (artifact.filename, artifact.source_type)
                    for artifact in candidate.artifacts
                }
                if (
                    actual_artifacts != expected_artifacts
                    or len(candidate.artifacts) != 2
                ):
                    raise InstallError(
                        "POT Provider requires the controlled executable and plugin ZIP"
                    )
            if candidate.component_id.startswith("hunspell:"):
                dictionary_id = candidate.component_id.removeprefix("hunspell:")
                entry = HUNSPELL_CATALOG.get(dictionary_id)
                archive_layout = entry.archive if entry is not None else None
                if archive_layout is not None:
                    expected_artifact = (
                        archive_layout.filename,
                        archive_layout.sha256,
                        archive_layout.size,
                        "zip",
                    )
                    actual_artifacts = tuple(
                        (
                            artifact.filename,
                            artifact.sha256,
                            artifact.size,
                            artifact.source_type,
                        )
                        for artifact in candidate.artifacts
                    )
                    if actual_artifacts != (expected_artifact,):
                        raise InstallError(
                            "Hunspell archive does not match the controlled catalog identity"
                        )
            for index, (artifact, path) in enumerate(
                zip(candidate.artifacts, downloaded, strict=True)
            ):
                if artifact.source_type == "direct":
                    direct.append(
                        (
                            path,
                            "bgutil-pot-provider.exe"
                            if candidate.component_id == "pot-provider"
                            else artifact.filename,
                            artifact.sha256,
                            artifact.size,
                        )
                    )
                    continue
                extraction = self.downloads_dir / operation_id / f".extract-{index}"
                extraction_dirs.append(extraction)
                selected = self._extract_controlled_zip(
                    candidate.component_id, spec, artifact, path, extraction
                )
                for source, destination, member_sha256, member_size in selected:
                    self._add_package_file(package_files, source, destination)
                    direct_expectations[source] = (member_sha256, member_size)

            unmatched_direct: list[tuple[Path, str, str, int]] = []
            for path, filename, expected_sha256, expected_size in direct:
                matches = [
                    required.relative_path
                    for required in spec.required_files
                    if self._matches_required(filename, required.relative_path)
                    and not self._destination_present(
                        package_files, required.relative_path
                    )
                ]
                if len(matches) == 1:
                    destination = filename if self._has_glob(matches[0]) else matches[0]
                    self._add_package_file(package_files, path, destination)
                    direct_expectations[path] = (expected_sha256, expected_size)
                else:
                    unmatched_direct.append(
                        (path, filename, expected_sha256, expected_size)
                    )

            remaining = [
                required.relative_path
                for required in spec.required_files
                if not self._destination_present(package_files, required.relative_path)
            ]
            if (
                len(unmatched_direct) == 1
                and len(remaining) == 1
                and not self._has_glob(remaining[0])
            ):
                self._add_package_file(
                    package_files, unmatched_direct[0][0], remaining[0]
                )
                direct_expectations[unmatched_direct[0][0]] = (
                    unmatched_direct[0][2],
                    unmatched_direct[0][3],
                )
                unmatched_direct.clear()
            if unmatched_direct:
                raise InstallError(
                    "Direct artifacts do not match the controlled component layout"
                )

            required_files: list[str] = []
            for required in spec.required_files:
                matching = [
                    destination
                    for _source, destination in package_files
                    if self._matches_required(destination, required.relative_path)
                ]
                valid_count = bool(matching) if required.allow_multiple else len(matching) == 1
                if not valid_count:
                    qualifier = "at least one" if required.allow_multiple else "exactly one"
                    raise InstallError(
                        f"Controlled package layout requires {qualifier} "
                        f"{required.relative_path!r}"
                    )
                required_files.extend(matching)
            if len(package_files) != len(required_files):
                raise InstallError(
                    "Controlled package layout contains unexpected files"
                )
            installation_files = [
                (source, destination, *direct_expectations.get(source, (None, None)))
                for source, destination in package_files
            ]
            return installation_files, tuple(required_files), extraction_dirs
        except Exception:
            for directory in extraction_dirs:
                shutil.rmtree(directory, ignore_errors=True)
            raise

    @staticmethod
    def _validate_runtime_wheel_archive(path: Path) -> tuple[int, int]:
        """Reject unsafe wheel members and return (member count, unpacked bytes)."""

        try:
            archive = zipfile.ZipFile(path)
        except (OSError, zipfile.BadZipFile) as exc:
            raise InstallError(f"Runtime artifact is not a valid wheel: {path.name}") from exc
        count = 0
        unpacked = 0
        seen: set[str] = set()
        with archive:
            for member in archive.infolist():
                count += 1
                if count > RUNTIME_EXTRACTION_LIMITS.max_files:
                    raise InstallError("Runtime wheel contains too many members")
                raw_name = member.filename
                if (
                    not raw_name
                    or "\\" in raw_name
                    or ":" in raw_name
                    or "\x00" in raw_name
                ):
                    raise InstallError("Runtime wheel contains an unsafe member path")
                relative = raw_name.rstrip("/") if member.is_dir() else raw_name
                parsed = PurePosixPath(relative)
                if (
                    not relative
                    or parsed.is_absolute()
                    or any(part in {"", ".", ".."} for part in parsed.parts)
                    or relative.casefold() in seen
                ):
                    raise InstallError("Runtime wheel contains a traversal or duplicate path")
                seen.add(relative.casefold())
                unix_mode = (member.external_attr >> 16) & 0xFFFF
                file_type = stat.S_IFMT(unix_mode)
                allowed_types = {0, stat.S_IFDIR} if member.is_dir() else {0, stat.S_IFREG}
                if file_type not in allowed_types:
                    raise InstallError("Runtime wheel contains a symlink or special file")
                if (
                    member.file_size < 0
                    or member.file_size > RUNTIME_EXTRACTION_LIMITS.max_file_size
                    or member.compress_size < 0
                ):
                    raise InstallError("Runtime wheel member exceeds an extraction limit")
                if member.file_size > max(
                    _RUNTIME_COMPRESSION_RATIO_ALLOWANCE,
                    200 * max(member.compress_size, 1),
                ):
                    raise InstallError("Runtime wheel member exceeds the compression-ratio limit")
                unpacked += member.file_size
                if unpacked > RUNTIME_EXTRACTION_LIMITS.max_total_size:
                    raise InstallError("Runtime wheel exceeds the unpacked-size limit")
        return count, unpacked

    @staticmethod
    def _terminate_runtime_installer(process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.SubprocessError):
                pass
        else:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except (OSError, ProcessLookupError):
                pass
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                if os.name != "nt":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except (OSError, ProcessLookupError):
                process.kill()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass

    @staticmethod
    def _same_filesystem(left: Path, right: Path) -> bool:
        if os.name == "nt":
            return os.path.splitdrive(os.path.abspath(left))[0].casefold() == os.path.splitdrive(
                os.path.abspath(right)
            )[0].casefold()
        try:
            def existing_parent(path: Path) -> Path:
                current = path
                while not current.exists() and current != current.parent:
                    current = current.parent
                return current

            return os.stat(existing_parent(left)).st_dev == os.stat(existing_parent(right)).st_dev
        except OSError:
            return False

    def _run_runtime_subprocess(
        self,
        command: list[str],
        *,
        operation_id: str,
        cwd: Path,
        environment: dict[str, str],
        failure_message: str,
    ) -> None:
        token = self._operation(operation_id).token
        launch_options: dict[str, Any] = {
            "cwd": str(cwd),
            "env": environment,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            launch_options["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
        else:
            launch_options["start_new_session"] = True
        token.raise_if_cancelled()
        process = subprocess.Popen(command, **launch_options)
        while process.poll() is None:
            if token.is_cancelled:
                self._terminate_runtime_installer(process)
                raise DownloadCancelled("Speech runtime installation cancelled")
            time.sleep(0.1)
        token.raise_if_cancelled()
        if process.returncode != 0:
            raise InstallError(f"{failure_message} (exit code {process.returncode})")

    @staticmethod
    def _runtime_file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _prepare_runtime_package_files(
        self,
        candidate: ComponentCandidate,
        downloaded: list[Path],
        operation_id: str,
        profile,
    ) -> tuple[list[tuple[Any, ...]], tuple[str, ...], list[Path]]:
        expected = {wheel.filename: (wheel.sha256, wheel.size) for wheel in profile.files}
        actual = {
            artifact.filename: (artifact.sha256, artifact.size, artifact.source_type)
            for artifact in candidate.artifacts
        }
        if (
            candidate.source_kind is not SourceKind.OFFICIAL
            or candidate.version != profile.version
            or len(actual) != len(candidate.artifacts)
            or set(actual) != set(expected)
            or any(
                actual[name] != (digest, size, "direct")
                for name, (digest, size) in expected.items()
            )
            or len(downloaded) != len(candidate.artifacts)
        ):
            raise InstallError("Runtime candidate does not match its frozen wheel profile")
        downloaded_by_name = {
            artifact.filename: Path(path)
            for artifact, path in zip(candidate.artifacts, downloaded, strict=True)
        }
        operation_root = self.downloads_dir / operation_id
        # pip adds pip-target-*/lib/python below its temp directory. Keep the
        # staging names short so official PyTorch headers fit Windows MAX_PATH
        # without requiring a system-wide long-path policy change.
        runtime_stage = operation_root / ".r"
        wheels_dir = runtime_stage / "wheels"
        pip_temp_dir = runtime_stage / "t"
        build_tracker_dir = runtime_stage / "pip-build-tracker"
        target = runtime_stage / "target"
        token = self._operation(operation_id).token
        try:
            token.raise_if_cancelled()
            runtime_stage.mkdir(parents=True, exist_ok=False)
            wheels_dir.mkdir()
            pip_temp_dir.mkdir()
            build_tracker_dir.mkdir()
            wheel_sources: list[Path] = []
            unpacked_total = 0
            member_total = 0
            compressed_total = sum(wheel.size for wheel in profile.files)
            for wheel in profile.files:
                token.raise_if_cancelled()
                source = downloaded_by_name[wheel.filename]
                if source.stat().st_size != wheel.size:
                    raise InstallError(f"Runtime wheel size changed: {wheel.filename}")
                if self._runtime_file_sha256(source) != wheel.sha256:
                    raise InstallError(f"Runtime wheel SHA-256 changed: {wheel.filename}")
                member_count, unpacked_size = self._validate_runtime_wheel_archive(source)
                member_total += member_count
                unpacked_total += unpacked_size
                if member_total > RUNTIME_EXTRACTION_LIMITS.max_files:
                    raise InstallError("Runtime profile contains too many wheel members")
                if unpacked_total > RUNTIME_EXTRACTION_LIMITS.max_total_size:
                    raise InstallError("Runtime profile exceeds the unpacked-size limit")

            # Reserve the owned compressed wheel copy, expanded target, and
            # final package copy before writing the first staging byte.
            metadata_reserve = 64 * 1024 * 1024
            final_copy_reserve = unpacked_total + metadata_reserve
            download_reserve = compressed_total + 2 * unpacked_total + metadata_reserve
            if self._same_filesystem(self.downloads_dir, self.packages_dir):
                download_reserve += final_copy_reserve
                final_copy_reserve = 0
            self._require_disk_space(
                self.downloads_dir, download_reserve, "runtime staging"
            )
            if final_copy_reserve:
                self._require_disk_space(
                    self.packages_dir, final_copy_reserve, "runtime package installation"
                )

            for wheel in profile.files:
                token.raise_if_cancelled()
                source = downloaded_by_name[wheel.filename]
                destination = wheels_dir / wheel.filename
                shutil.copyfile(source, destination)
                if (
                    destination.stat().st_size != wheel.size
                    or self._runtime_file_sha256(destination) != wheel.sha256
                ):
                    raise InstallError(f"Staged runtime wheel failed identity check: {wheel.filename}")
                wheel_sources.append(destination)
            token.raise_if_cancelled()
            environment = os.environ.copy()
            for name in (
                "PYTHONPATH",
                "PYTHONHOME",
                "PYTHONUSERBASE",
                "PIP_INDEX_URL",
                "PIP_EXTRA_INDEX_URL",
                "PIP_FIND_LINKS",
                "PIP_TARGET",
                "PIP_PREFIX",
                "PIP_USER",
            ):
                environment.pop(name, None)
            environment.update(
                {
                    "PIP_CONFIG_FILE": os.devnull,
                    "PIP_NO_INDEX": "1",
                    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                    "PYTHONNOUSERSITE": "1",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "TEMP": str(pip_temp_dir),
                    "TMP": str(pip_temp_dir),
                    "TMPDIR": str(pip_temp_dir),
                    "PIP_BUILD_TRACKER": str(build_tracker_dir),
                }
            )
            command = [
                sys.executable,
                "-B",
                "-m",
                "pip",
                "install",
                "--no-index",
                "--no-deps",
                "--no-compile",
                "--no-cache-dir",
                "--disable-pip-version-check",
                "--no-warn-script-location",
                "--target",
                str(target),
                *(str(path.absolute()) for path in wheel_sources),
            ]
            self._run_runtime_subprocess(
                command,
                operation_id=operation_id,
                cwd=runtime_stage,
                environment=environment,
                failure_message="Isolated runtime wheel installation failed",
            )

            for wheel, staged in zip(profile.files, wheel_sources, strict=True):
                if (
                    staged.stat().st_size != wheel.size
                    or self._runtime_file_sha256(staged) != wheel.sha256
                ):
                    raise InstallError(f"Runtime installer changed a wheel: {wheel.filename}")

            marker = {
                "schema_version": 1,
                "profile_id": profile.profile_id,
                "component_id": profile.component_id,
                "version": profile.version,
                "lock_digest": profile.lock_digest,
                "python_abi": profile.python_abi,
                "platform": profile.platform,
                "torch": profile.torch,
                "transformers": profile.transformers,
                "artifacts": [
                    {
                        "filename": item.filename,
                        "sha256": item.sha256,
                        "size": item.size,
                        "source_type": "direct",
                    }
                    for item in profile.files
                ],
            }
            (target / "runtime-profile.json").write_text(
                json.dumps(marker, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
            probe_script = Path(__file__).resolve().parents[1] / "speech" / "runtime_probe.py"
            probe_command = [
                sys.executable,
                "-I",
                "-S",
                "-B",
                str(probe_script),
                "--profile",
                profile.profile_id,
                "--path",
                str(target),
            ]
            self._run_runtime_subprocess(
                probe_command,
                operation_id=operation_id,
                cwd=runtime_stage,
                environment=environment,
                failure_message="Isolated runtime health probe failed",
            )
            validate_runtime_staging(
                profile.profile_id,
                target,
                expected_identity=runtime_package_identity(profile.profile_id),
            )
            installed = runtime_tree_files(profile.profile_id, target)
            package_files: list[tuple[Any, ...]] = []
            required: list[str] = []
            for relative, path, size in installed:
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                package_files.append((path, relative, digest.hexdigest(), size))
                required.append(relative)
            if not package_files or len(package_files) > RUNTIME_EXTRACTION_LIMITS.max_files:
                raise InstallError("Runtime install produced an invalid file set")
            return package_files, tuple(required), [runtime_stage]
        except BaseException:
            shutil.rmtree(runtime_stage, ignore_errors=True)
            raise

    def _extract_controlled_zip(
        self,
        component_id: str,
        spec: ComponentSpec,
        artifact: ArtifactCandidate,
        archive: Path,
        destination: Path,
    ) -> list[tuple[Path, str, str, int | None]]:
        required_names = tuple(item.relative_path for item in spec.required_files)
        if component_id == "ffmpeg":
            patterns = ("*/bin/ffmpeg.exe", "*/bin/ffprobe.exe")
        elif component_id in {"whisper-cpu", "whisper-cuda"}:
            patterns = tuple(
                pattern
                for name in required_names
                for pattern in (name, f"Release/{name}", f"*/Release/{name}")
            )
        elif component_id == "deno":
            patterns = ("deno.exe",)
        elif component_id == "pot-provider":
            patterns = (
                "*/getpot_bgutil.py",
                "*/getpot_bgutil_http.py",
                "*/getpot_bgutil_cli.py",
            )
        elif component_id.startswith("hunspell:"):
            dictionary_id = component_id.removeprefix("hunspell:")
            entry = HUNSPELL_CATALOG.get(dictionary_id)
            archive_layout = entry.archive if entry is not None else None
            if archive_layout is None:
                raise InstallError(
                    f"No controlled Hunspell archive layout for {component_id!r}"
                )
            patterns = (archive_layout.aff_member, archive_layout.dic_member)
        else:
            raise InstallError(
                f"ZIP artifacts are not supported for component {component_id!r}"
            )

        members = extract_zip_members(
            archive,
            destination,
            allowlist=patterns,
            required_files=(
                patterns if component_id.startswith("hunspell:") else ()
            ),
            expected_sha256=artifact.sha256,
            expected_size=artifact.size,
        )
        # 解包时算出的摘要，用来把中间文件绑回已校验的归档身份。
        # 空文件没有正数大小可声明，只保留摘要期望。
        identities = {
            member.name: (member.sha256, member.size or None) for member in members
        }
        selected = tuple(member.name for member in members)
        if component_id == "ffmpeg":
            if any(
                len(PurePosixPath(name).parts) != 3
                or PurePosixPath(name).parts[-2].casefold() != "bin"
                for name in selected
            ):
                raise InstallError("FFmpeg ZIP has an unknown layout")
        elif component_id in {"whisper-cpu", "whisper-cuda"}:
            parents = {PurePosixPath(name).parent.parts for name in selected}
            if len(parents) != 1:
                raise InstallError(
                    "Whisper ZIP required files must share one directory"
                )
            parent = next(iter(parents))
            if parent and not (
                parent == ("Release",) or (len(parent) == 2 and parent[-1] == "Release")
            ):
                raise InstallError("Whisper ZIP has an unknown layout")
        elif component_id == "pot-provider":
            destinations = {
                "yt_dlp_plugins/extractor/getpot_bgutil.py": (
                    "yt-dlp-plugins/bgutil-ytdlp-pot-provider/"
                    "yt_dlp_plugins/extractor/getpot_bgutil.py"
                ),
                "yt_dlp_plugins/extractor/getpot_bgutil_http.py": (
                    "yt-dlp-plugins/bgutil-ytdlp-pot-provider/"
                    "yt_dlp_plugins/extractor/getpot_bgutil_http.py"
                ),
                "yt_dlp_plugins/extractor/getpot_bgutil_cli.py": (
                    "yt-dlp-plugins/bgutil-ytdlp-pot-provider/"
                    "yt_dlp_plugins/extractor/getpot_bgutil_cli.py"
                ),
            }
            if len(selected) != len(destinations) or set(selected) != set(destinations):
                raise InstallError("POT Provider ZIP has an unknown layout")
            return [
                (
                    destination.joinpath(*name.split("/")),
                    destinations[name],
                    *identities[name],
                )
                for name in selected
            ]
        elif component_id.startswith("hunspell:"):
            assert archive_layout is not None
            expected = {archive_layout.aff_member, archive_layout.dic_member}
            if len(selected) != 2 or set(selected) != expected:
                raise InstallError("Hunspell ZIP has an unknown layout")
            destinations = {
                archive_layout.aff_member: f"{dictionary_id}.aff",
                archive_layout.dic_member: f"{dictionary_id}.dic",
            }
            return [
                (
                    destination.joinpath(*name.split("/")),
                    destinations[name],
                    *identities[name],
                )
                for name in selected
            ]
        elif selected != ("deno.exe",):
            raise InstallError("Deno ZIP has an unknown layout")

        mapped: list[tuple[Path, str, str, int | None]] = []
        for name in selected:
            basename = PurePosixPath(name).name
            matches = [
                required
                for required in required_names
                if self._matches_required(basename, required)
            ]
            if len(matches) != 1:
                raise InstallError("ZIP contains an unexpected controlled file")
            output_name = basename if self._has_glob(matches[0]) else matches[0]
            mapped.append(
                (
                    destination.joinpath(*name.split("/")),
                    output_name,
                    *identities[name],
                )
            )
        return mapped

    @staticmethod
    def _add_package_file(
        package_files: list[tuple[Path, str]], source: Path, destination: str
    ) -> None:
        key = destination.casefold()
        if any(existing.casefold() == key for _path, existing in package_files):
            raise InstallError(f"Duplicate controlled package file: {destination!r}")
        package_files.append((source, destination))

    @classmethod
    def _destination_present(
        cls, package_files: list[tuple[Path, str]], required: str
    ) -> bool:
        return any(
            cls._matches_required(destination, required)
            for _source, destination in package_files
        )

    @staticmethod
    def _matches_required(filename: str, required: str) -> bool:
        return fnmatch.fnmatchcase(filename.casefold(), required.casefold())

    @staticmethod
    def _has_glob(path: str) -> bool:
        return any(character in path for character in "*?[")

    def _download_destination(self, artifact: ArtifactCandidate) -> Path:
        filename = artifact.filename
        pure = PurePath(filename)
        if (
            not filename
            or pure.name != filename
            or filename in {".", ".."}
            or any(character in filename for character in "/\\:\x00")
            or filename.endswith((" ", "."))
        ):
            raise ComponentServiceError("Artifact filename must be a plain filename")
        artifact_root = self.downloads_dir / "artifacts"
        artifact_root.mkdir(parents=True, exist_ok=True)
        destination = artifact_root / artifact.sha256
        if destination.parent.resolve() != artifact_root.resolve():
            raise ComponentServiceError(
                "Artifact digest escapes the download directory"
            )
        return destination

    @staticmethod
    def _verify_download(path: Path, expected_size: int, expected_sha256: str) -> None:
        with target_lock(path):
            if not path.is_file():
                raise ComponentServiceError(f"Downloader did not produce a file: {path}")
            if path.stat().st_size != expected_size:
                path.unlink(missing_ok=True)
                raise SizeMismatchError("Downloaded file failed expected-size verification")
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                while chunk := stream.read(64 * 1024):
                    digest.update(chunk)
            if digest.hexdigest() != expected_sha256:
                path.unlink(missing_ok=True)
                raise HashMismatchError("Downloaded file failed SHA-256 verification")

    def _begin_install(
        self,
        operation_id: str,
        *,
        initial_phase: OperationPhase = OperationPhase.DOWNLOADING,
    ) -> tuple[ComponentCandidate, int] | None:
        if initial_phase not in {
            OperationPhase.DOWNLOADING,
            OperationPhase.VERIFYING,
        }:
            raise ValueError("Initial install phase must acquire or verify artifacts")
        operation = self._operation(operation_id)
        with self._lock:
            current = operation.snapshot
            if current.phase is OperationPhase.CANCELLED:
                return None
            if current.phase is not OperationPhase.READY:
                raise InvalidOperationStateError(
                    f"Operation {operation_id!r} is {current.phase.value}, expected ready"
                )
            if operation.token.is_cancelled:
                raise InvalidOperationStateError(
                    "Cancelled operation cannot be installed"
                )
            candidate = current.candidate
            if candidate is None:
                raise InvalidOperationStateError("Ready operation has no candidate")
            total = sum(artifact.size for artifact in candidate.artifacts)
            snapshot = replace(
                current,
                phase=initial_phase,
                bytes_done=0,
                bytes_total=total,
                error=None,
            )
            operation.snapshot = snapshot
        self._notify(snapshot)
        return candidate, total

    def _begin_commit(self, operation_id: str) -> None:
        operation = self._operation(operation_id)
        with self._lock:
            phase = operation.snapshot.phase
            if operation.token.is_cancelled or phase is OperationPhase.CANCELLING:
                raise DownloadCancelled(
                    "Operation cancelled before installation commit"
                )
            if phase is not OperationPhase.INSTALLING:
                raise InvalidOperationStateError(
                    f"Cannot begin installation commit while operation is {phase.value}"
                )
            if operation.committing:
                raise InvalidOperationStateError("Installation commit already started")
            operation.committing = True
            # 提交区必须对观察者可见：界面靠它把「取消」换成「正在提交，暂不可
            # 取消」，而不是继续显示一个必然被拒绝的按钮（N-20）。
            snapshot = replace(operation.snapshot, committing=True)
            operation.snapshot = snapshot
        self._notify(snapshot)

    @staticmethod
    def _candidate_identity(candidate: ComponentCandidate) -> dict[str, Any]:
        """Compatibility wrapper for the public candidate identity function."""

        return candidate_package_identity(candidate)

    def _cleanup_downloaded_files(
        self, downloaded: list[Path], operation_id: str
    ) -> None:
        for path in set(downloaded):
            try:
                # 缓存按内容寻址且跨操作共享。拿到目标锁后再复核活动操作，
                # 避免删除另一安装已经下载完、但仍在校验或提交的输入文件。
                with target_lock(path):
                    with self._lock:
                        in_use = any(
                            other_id != operation_id
                            and operation.snapshot.phase in _ARTIFACT_USE_PHASES
                            and operation.snapshot.candidate is not None
                            and any(
                                artifact.sha256 == path.name
                                for artifact in operation.snapshot.candidate.artifacts
                            )
                            for other_id, operation in self._operations.items()
                        )
                    if in_use:
                        continue
                    path.unlink(missing_ok=True)
            except OSError:
                # Activation has committed; cache cleanup must not rewrite the result state.
                continue

    @classmethod
    def _package_required_files(cls, spec: ComponentSpec, package: Path) -> list[Path]:
        all_files = tuple(path for path in package.rglob("*") if path.is_file())
        selected: list[Path] = []
        for required in spec.required_files:
            matches = [
                path
                for path in all_files
                if cls._matches_required(
                    path.relative_to(package).as_posix(), required.relative_path
                )
            ]
            valid_count = bool(matches) if required.allow_multiple else len(matches) == 1
            if not valid_count:
                qualifier = "at least one" if required.allow_multiple else "exactly one"
                raise InstallError(
                    f"Health check requires {qualifier} {required.relative_path!r}"
                )
            selected.extend(matches)
        return selected

    @classmethod
    def _default_health_check(cls, spec: ComponentSpec, package: Path) -> bool:
        files = cls._package_required_files(spec, package)
        if spec.kind is ComponentKind.MODEL:
            if any(path.stat().st_size <= 0 for path in files):
                raise InstallError("Managed model files must not be empty")
            return True

        if spec.kind is ComponentKind.DICTIONARY:
            try:
                from spylls.hunspell import Dictionary  # type: ignore[import-untyped]
            except ImportError:
                # 缺 spylls 只意味着拼写检查不可用，词典文件本身仍然有效，
                # 因此这里降级为结构校验，而不是让安装失败并回滚。降级绝不能
                # 等于放行：截断或损坏的词典必须在这里就被拦下，否则会带着
                # 合法 receipt 被激活，直到用户真正跑拼写检查才炸。
                Dictionary = None
            aff_files = [path for path in files if path.suffix.casefold() == ".aff"]
            dic_files = [path for path in files if path.suffix.casefold() == ".dic"]
            if (
                len(aff_files) != 1
                or len(dic_files) != 1
                or aff_files[0].with_suffix("") != dic_files[0].with_suffix("")
            ):
                raise InstallError(
                    "Hunspell health check requires one matching AFF/DIC pair"
                )
            _validate_hunspell_pair(aff_files[0], dic_files[0])
            if Dictionary is not None:
                Dictionary.from_files(str(aff_files[0].with_suffix("")))
            return True

        if spec.id == "pot-provider":
            # Older provider builds interpret a nominal version probe as their
            # long-running server path. Candidate hashes, receipt verification,
            # controlled layout, and non-empty files provide a side-effect-free
            # installation check instead.
            if any(path.stat().st_size <= 0 for path in files):
                raise InstallError("POT Provider package files must not be empty")
            return True

        executable = next(
            (
                path
                for path in files
                if any(
                    required.executable
                    and cls._matches_required(
                        path.relative_to(package).as_posix(), required.relative_path
                    )
                    for required in spec.required_files
                )
            ),
            None,
        )
        if executable is None:
            raise InstallError("Executable component has no runnable required file")
        run_options: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "timeout": _HEALTH_CHECK_TIMEOUTS.get(spec.id, 10.0),
            "check": False,
        }
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
            run_options["startupinfo"] = startupinfo
            run_options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            result = subprocess.run(
                [str(executable), *spec.version_args],
                **run_options,
            )
        except subprocess.TimeoutExpired:
            if spec.id in _HEALTH_CHECK_TIMEOUTS:
                return True
            raise
        return result.returncode == 0

    def _progress(self, operation_id: str, done: int, total: int) -> None:
        # 相位判定与快照写入必须在同一个临界区里完成：分成两段的话，取消可以
        # 正好插在中间，随后的 `_transition(DOWNLOADING)` 会从 CANCELLING 出发
        # 抛 InvalidOperationStateError，把内部状态机文案当成取消原因显示给用户。
        # 进度只是同相位的字段更新，不需要走转移校验。
        operation = self._operation(operation_id)
        with self._lock:
            current = operation.snapshot
            if current.phase is not OperationPhase.DOWNLOADING:
                return
            snapshot = replace(
                current,
                bytes_done=min(done, total),
                bytes_total=total,
            )
            operation.snapshot = snapshot
        self._notify(snapshot)

    def _cancelled(self, operation_id: str, error: BaseException) -> OperationSnapshot:
        operation = self._operation(operation_id)
        notifications: list[OperationSnapshot] = []
        with self._lock:
            current = operation.snapshot
            if current.phase is OperationPhase.CANCELLED:
                return current
            if current.phase in {OperationPhase.COMPLETE, OperationPhase.FAILED}:
                return current
            if operation.committing:
                raise InvalidOperationStateError(
                    "Committed installation cannot transition to cancelled"
                )
            if current.phase is not OperationPhase.CANCELLING:
                current = replace(current, phase=OperationPhase.CANCELLING)
                operation.snapshot = current
                notifications.append(current)
            cancelled = replace(
                current,
                phase=OperationPhase.CANCELLED,
                error=self._error_text(error),
            )
            operation.snapshot = cancelled
            notifications.append(cancelled)
        for snapshot in notifications:
            self._notify(snapshot)
        self._record_terminal(operation_id)
        return cancelled

    def _require_phase(
        self, operation_id: str, expected: OperationPhase
    ) -> OperationSnapshot:
        snapshot = self._operation(operation_id).snapshot
        if snapshot.phase is not expected:
            raise InvalidOperationStateError(
                f"Operation {operation_id!r} is {snapshot.phase.value}, expected {expected.value}"
            )
        return snapshot

    def _operation(self, operation_id: str) -> _Operation:
        with self._lock:
            try:
                return self._operations[operation_id]
            except KeyError as exc:
                raise OperationNotFoundError(operation_id) from exc

    def _transition(
        self,
        operation_id: str,
        phase: OperationPhase,
        **changes: Any,
    ) -> OperationSnapshot:
        operation = self._operation(operation_id)
        with self._lock:
            current = operation.snapshot
            if (
                phase is not current.phase
                and phase not in _ALLOWED_TRANSITIONS[current.phase]
            ):
                raise InvalidOperationStateError(
                    f"Invalid operation transition: {current.phase.value} -> {phase.value}"
                )
            snapshot = replace(current, phase=phase, **changes)
            operation.snapshot = snapshot
        self._notify(snapshot)
        if phase in _TERMINAL_PHASES:
            self._record_terminal(operation_id)
        return snapshot

    def _record_terminal(self, operation_id: str) -> None:
        with self._lock:
            operation = self._operations.get(operation_id)
            if (
                operation is None
                or operation.snapshot.phase not in _TERMINAL_PHASES
                or operation_id in self._terminal_operations
            ):
                return
            self._terminal_operations.append(operation_id)
            while len(self._terminal_operations) > self._operation_history_limit:
                expired = self._terminal_operations.popleft()
                expired_operation = self._operations.get(expired)
                if (
                    expired_operation is not None
                    and expired_operation.snapshot.phase in _TERMINAL_PHASES
                ):
                    del self._operations[expired]

    def _notify(self, snapshot: OperationSnapshot) -> None:
        if self._callback is None:
            return
        try:
            self._callback(snapshot)
        except Exception:
            # Observer failures must not corrupt an installation transaction.
            return

    @staticmethod
    def _error_text(error: BaseException) -> str:
        text = str(error).strip()
        return text or error.__class__.__name__
