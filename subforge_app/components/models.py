"""Dependency-free component catalog and resolution data models."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePath
from typing import Any
from urllib.parse import urlsplit


class ComponentKind(str, Enum):
    EXECUTABLE = "executable"
    BUNDLE = "bundle"
    MODEL = "model"
    DICTIONARY = "dictionary"


class ResolutionSource(str, Enum):
    EXPLICIT = "explicit"
    USER_OVERRIDE = "user_override"
    MANAGED = "managed"
    LEGACY = "legacy"
    PATH = "path"
    MISSING = "missing"


class HealthState(str, Enum):
    AVAILABLE = "available"
    INVALID = "invalid"
    MISSING = "missing"


class OperationPhase(str, Enum):
    IDLE = "idle"
    QUERYING_UPSTREAM = "querying_upstream"
    UPSTREAM_FAILED_AWAITING_CONSENT = "upstream_failed_awaiting_consent"
    QUERYING_FALLBACK = "querying_fallback"
    READY = "ready"
    DOWNLOADING = "downloading"
    VERIFYING = "verifying"
    INSTALLING = "installing"
    COMPLETE = "complete"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    FAILED = "failed"

    # Compatibility aliases for callers using the original coarse phases.
    RESOLVING = QUERYING_UPSTREAM
    ACTIVATING = INSTALLING


class SourceKind(str, Enum):
    OFFICIAL = "official"
    FALLBACK = "fallback"


class InstalledPackageOrigin(str, Enum):
    OFFICIAL = "official"
    FALLBACK = "fallback"
    LEGACY_TOOLS = "legacy_tools"
    UNKNOWN = "unknown"


class _FrozenMapping(Mapping[str, Any]):
    """Recursively immutable JSON mapping with order-independent equality."""

    __slots__ = ("_items",)

    def __init__(self, items: tuple[tuple[str, Any], ...]) -> None:
        object.__setattr__(self, "_items", items)

    def __setattr__(self, _name: str, _value: Any) -> None:
        raise TypeError("Package identity is immutable")

    def __delattr__(self, _name: str) -> None:
        raise TypeError("Package identity is immutable")

    def __getitem__(self, key: str) -> Any:
        for item_key, value in self._items:
            if item_key == key:
                return value
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return (key for key, _value in self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Mapping):
            return NotImplemented
        try:
            return self._items == _freeze_mapping(other)._items
        except (TypeError, ValueError):
            return False

    def __hash__(self) -> int:
        return hash(self._items)

    def __repr__(self) -> str:
        return repr(dict(self._items))


def _freeze_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _freeze_mapping(value)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json(item) for item in value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ValueError("Package identity must contain JSON-compatible values")


def _freeze_mapping(value: Mapping[str, Any]) -> _FrozenMapping:
    items: list[tuple[str, Any]] = []
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError("Package identity keys must be strings")
        items.append((key, _freeze_json(item)))
    return _FrozenMapping(tuple(sorted(items, key=lambda pair: pair[0])))


def freeze_package_identity(
    value: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """Return a recursively immutable, safely comparable package identity."""

    if value is None:
        return None
    if not isinstance(value, Mapping) or not value:
        raise ValueError("Package identity must be a non-empty mapping")
    return _freeze_mapping(value)


def _validate_https_url(url: str, label: str) -> None:
    if not isinstance(url, str):
        raise ValueError(f"{label} must be an absolute HTTPS URL")
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(f"{label} must be an absolute HTTPS URL")


@dataclass(frozen=True, slots=True)
class ArtifactCandidate:
    url: str
    filename: str
    sha256: str
    size: int
    source_type: str

    def __post_init__(self) -> None:
        _validate_https_url(self.url, "Artifact URL")
        if not isinstance(self.filename, str):
            raise ValueError("Artifact filename must be a plain filename")
        filename = PurePath(self.filename)
        if (
            not self.filename
            or filename.name != self.filename
            or self.filename in {".", ".."}
            or any(character in self.filename for character in "/\\:\x00")
            or self.filename.endswith((" ", "."))
        ):
            raise ValueError("Artifact filename must be a plain filename")
        if not isinstance(self.sha256, str):
            raise ValueError("Artifact SHA-256 must be 64 hexadecimal characters")
        digest = self.sha256.lower()
        if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise ValueError("Artifact SHA-256 must be 64 hexadecimal characters")
        if type(self.size) is not int or self.size <= 0:
            raise ValueError("Artifact size must be a positive integer")
        if self.source_type not in {"direct", "zip"}:
            raise ValueError("Artifact source_type must be 'direct' or 'zip'")
        object.__setattr__(self, "sha256", digest)


@dataclass(frozen=True, slots=True)
class LicenseInfo:
    name: str
    url: str

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("License name must not be empty")
        _validate_https_url(self.url, "License URL")


@dataclass(frozen=True, slots=True)
class ComponentCandidate:
    component_id: str
    version: str
    artifacts: tuple[ArtifactCandidate, ...]
    source_kind: SourceKind
    license: LicenseInfo | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.component_id, str)
            or not self.component_id
            or "/" in self.component_id
            or "\\" in self.component_id
        ):
            raise ValueError("Component candidate ID must be a path-safe name")
        if not isinstance(self.version, str) or not self.version.strip():
            raise ValueError("Component candidate version must not be empty")
        artifacts = tuple(self.artifacts)
        if not artifacts:
            raise ValueError("Component candidate must contain at least one artifact")
        if not all(isinstance(item, ArtifactCandidate) for item in artifacts):
            raise ValueError("Component candidate artifacts are invalid")
        filenames = [item.filename.casefold() for item in artifacts]
        if len(filenames) != len(set(filenames)):
            raise ValueError("Component candidate artifact filenames must be unique")
        if not isinstance(self.source_kind, SourceKind):
            raise ValueError("Component candidate source_kind is invalid")
        if self.license is not None and not isinstance(self.license, LicenseInfo):
            raise ValueError("Component candidate license is invalid")
        object.__setattr__(self, "artifacts", artifacts)


def candidate_package_identity(candidate: ComponentCandidate) -> dict[str, Any]:
    """Return the stable receipt identity for a candidate in artifact order."""

    if not isinstance(candidate, ComponentCandidate):
        raise ValueError("Candidate package identity requires a ComponentCandidate")
    return {
        "artifacts": [
            {
                "filename": artifact.filename,
                "sha256": artifact.sha256,
                "size": artifact.size,
                "source_type": artifact.source_type,
            }
            for artifact in candidate.artifacts
        ],
    }


@dataclass(frozen=True, slots=True)
class InstalledFileInfo:
    path: str
    size: int
    sha256: str

    def __post_init__(self) -> None:
        relative = PurePath(self.path)
        if not self.path or relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Installed file path must stay inside the package root")
        if type(self.size) is not int or self.size < 0:
            raise ValueError("Installed file size must be a non-negative integer")
        if not isinstance(self.sha256, str) or re.fullmatch(
            r"[0-9a-f]{64}", self.sha256
        ) is None:
            raise ValueError("Installed file SHA-256 must be lowercase hexadecimal")

    @property
    def relative_path(self) -> str:
        return self.path


@dataclass(frozen=True, slots=True)
class InstalledPackageInfo:
    component_id: str
    version: str
    package_root: Path
    files: tuple[InstalledFileInfo, ...]
    package_identity: Mapping[str, Any] | None = None
    source_kind: InstalledPackageOrigin = InstalledPackageOrigin.UNKNOWN
    installed_at: str | None = None
    receipt_valid: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.component_id, str) or not self.component_id:
            raise ValueError("Installed package component ID must not be empty")
        if not isinstance(self.version, str) or not self.version:
            raise ValueError("Installed package version must not be empty")
        if not isinstance(self.source_kind, InstalledPackageOrigin):
            raise ValueError("Installed package source kind is invalid")
        if self.installed_at is not None and not isinstance(self.installed_at, str):
            raise ValueError("Installed package timestamp must be text")
        if not isinstance(self.package_root, Path):
            object.__setattr__(self, "package_root", Path(self.package_root))
        files = tuple(self.files)
        if not files or not all(isinstance(item, InstalledFileInfo) for item in files):
            raise ValueError("Installed package files are invalid")
        if type(self.receipt_valid) is not bool:
            raise ValueError("Installed package receipt_valid must be a boolean")
        object.__setattr__(
            self, "package_identity", freeze_package_identity(self.package_identity)
        )
        object.__setattr__(self, "files", files)

    @property
    def origin(self) -> InstalledPackageOrigin:
        return self.source_kind


#: 终态：已经没有任何东西可取消了。
_UNCANCELLABLE_PHASES = frozenset(
    {OperationPhase.COMPLETE, OperationPhase.CANCELLED, OperationPhase.FAILED}
)


@dataclass(frozen=True, slots=True)
class OperationSnapshot:
    """Immutable observable state for one component operation."""

    operation_id: str
    component_id: str
    phase: OperationPhase = OperationPhase.IDLE
    candidate: ComponentCandidate | None = None
    error: str | None = None
    bytes_done: int = 0
    bytes_total: int | None = None
    #: 安装已经进入原子提交区：取消从此被拒绝，界面必须停止提供取消（N-20）。
    committing: bool = False
    #: The official release tag explicitly selected for this check/install. ``None``
    #: means the moving latest release selected by automatic and ordinary checks.
    requested_version: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.operation_id, str) or not self.operation_id:
            raise ValueError("Operation ID must not be empty")
        if not isinstance(self.component_id, str) or not self.component_id:
            raise ValueError("Component ID must not be empty")
        if not isinstance(self.phase, OperationPhase):
            raise ValueError("Operation phase is invalid")
        if self.candidate is not None and not isinstance(
            self.candidate, ComponentCandidate
        ):
            raise ValueError("Operation candidate is invalid")
        if self.requested_version is not None and (
            not isinstance(self.requested_version, str) or not self.requested_version
        ):
            raise ValueError("Operation requested_version must be non-empty text")
        if self.error is not None and not isinstance(self.error, str):
            raise ValueError("Operation error must be text")
        if type(self.bytes_done) is not int or self.bytes_done < 0:
            raise ValueError("Operation bytes_done must be a non-negative integer")
        if self.bytes_total is not None and (
            type(self.bytes_total) is not int or self.bytes_total < 0
        ):
            raise ValueError("Operation bytes_total must be a non-negative integer")
        if self.bytes_total is not None and self.bytes_done > self.bytes_total:
            raise ValueError("Operation progress exceeds its total")
        if type(self.committing) is not bool:
            raise ValueError("Operation committing must be a boolean")

    @property
    def cancellable(self) -> bool:
        """Would a cancel request still be accepted for this operation?

        取消是否可用是操作自己的状态，不是界面能从相位猜出来的东西：``installing``
        既可能仍在准备文件（可取消），也可能已经越过原子提交点（必须拒绝）。两边
        各猜一次就会出现「按钮还在、点了报安装失败」的那种错报。
        """

        if self.committing:
            return False
        return self.phase not in _UNCANCELLABLE_PHASES

    @property
    def error_text(self) -> str | None:
        """Descriptive alias for integrations that name the field explicitly."""

        return self.error


@dataclass(frozen=True, slots=True)
class RequiredFile:
    """A required path relative to a component package root.

    A glob is allowed in the final path segment for versioned assets such as
    Silero models. Matching is case-insensitive so Windows package layouts are
    handled consistently even when tests run on another platform.

    ``alt_relative_paths`` lists additional places the *same* file may sit under
    the candidate root. It exists because one component can be laid out two
    different ways: a managed package puts everything under one flat root, while
    the manual layout README documents spreads the same bundle over sibling
    directories. Alternatives only widen where a file is looked for -- every
    required file must still be found under a single candidate root, so a partial
    installation keeps resolving to ``missing``. ``relative_path`` stays the
    canonical location: installation, receipts and health checks all use it.
    """

    relative_path: str
    executable: bool = False
    alt_relative_paths: tuple[str, ...] = ()
    allow_multiple: bool = False

    def __post_init__(self) -> None:
        if type(self.allow_multiple) is not bool:
            raise ValueError("Required file allow_multiple must be a boolean")
        if self.allow_multiple and not any(
            character in PurePath(self.relative_path).name for character in "*?["
        ):
            raise ValueError("Multiple required files must use a filename glob")
        alternatives = tuple(self.alt_relative_paths)
        for value in (self.relative_path, *alternatives):
            path = PurePath(value)
            if not value or path.is_absolute() or ".." in path.parts:
                raise ValueError(
                    "Required file paths must stay inside the package root"
                )
            if any(character in part for part in path.parts[:-1] for character in "*?["):
                raise ValueError("Required file globs are only allowed in the filename")
        object.__setattr__(self, "alt_relative_paths", alternatives)

    @property
    def search_paths(self) -> tuple[str, ...]:
        """Every relative location this file may occupy, canonical one first."""

        return (self.relative_path, *self.alt_relative_paths)


@dataclass(frozen=True, slots=True)
class ComponentSpec:
    id: str
    display_name: str
    kind: ComponentKind
    required_files: tuple[RequiredFile, ...]
    version_args: tuple[str, ...] = ()
    install_category: str = "asset"
    path_names: tuple[str, ...] = ()
    legacy_candidates: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.id or "/" in self.id or "\\" in self.id:
            raise ValueError("Component IDs must be non-empty path-safe names")
        required_files = tuple(self.required_files)
        if not required_files:
            raise ValueError("A component must declare at least one required file")
        if not all(isinstance(item, RequiredFile) for item in required_files):
            raise ValueError(
                "Component required_files must contain RequiredFile values"
            )
        object.__setattr__(self, "required_files", required_files)


@dataclass(frozen=True, slots=True)
class ResolutionDiagnostic:
    code: str
    message: str
    source: ResolutionSource
    candidate: Path | None = None


@dataclass(frozen=True, slots=True)
class ResolvedComponent:
    spec: ComponentSpec
    source: ResolutionSource
    health: HealthState
    root: Path | None = None
    files: tuple[Path, ...] = ()
    diagnostics: tuple[ResolutionDiagnostic, ...] = ()
    managed_health: HealthState = HealthState.MISSING
    managed_package: InstalledPackageInfo | None = None
    reported_version: str | None = None

    @property
    def component_id(self) -> str:
        return self.spec.id

    @property
    def available(self) -> bool:
        return self.health is HealthState.AVAILABLE

    @property
    def path(self) -> Path | None:
        """Primary runnable or asset path, when the component is available."""

        return self.files[0] if self.files else None
