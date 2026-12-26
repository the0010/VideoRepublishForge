"""Small, testable platform actions used by GUI controllers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PyQt5.QtCore import QUrl
from PyQt5.QtGui import QDesktopServices

from subforge_app.components import ResolvedComponent, ResolutionSource


_EXTERNAL_SOURCES = frozenset(
    {
        ResolutionSource.EXPLICIT,
        ResolutionSource.USER_OVERRIDE,
        ResolutionSource.LEGACY,
        ResolutionSource.PATH,
    }
)


@dataclass(frozen=True, slots=True)
class OpenFolderResult:
    """Frozen outcome of one request to open a local component directory."""

    path: Path | None
    opened: bool
    error: str | None = None


def select_component_folder(resolved: ResolvedComponent | None) -> Path | None:
    """Purely select the local directory appropriate for a resolution.

    Managed resolutions prefer the validated receipt package root. External
    resolutions point at the current primary file's parent; a root-only
    resolution points at that root itself. Missing components have no target.
    """

    if resolved is None or resolved.source is ResolutionSource.MISSING:
        return None

    if resolved.source is ResolutionSource.MANAGED:
        package = resolved.managed_package
        if package is not None and package.receipt_valid:
            return Path(package.package_root)
        return Path(resolved.root) if resolved.root is not None else None

    if resolved.source in _EXTERNAL_SOURCES:
        primary = resolved.path
        if primary is not None:
            return Path(primary).parent
        return Path(resolved.root) if resolved.root is not None else None

    return None


def open_component_folder(
    resolved: ResolvedComponent | None,
    *,
    opener: Callable[[QUrl], bool] | None = None,
    exists: Callable[[Path], bool] | None = None,
) -> OpenFolderResult:
    """Open the selected directory and return an error value instead of raising."""

    path = select_component_folder(resolved)
    if path is None:
        return OpenFolderResult(None, False, "当前组件没有可打开的本地目录。")

    path_exists = exists or (lambda value: value.exists())
    try:
        if not path_exists(path):
            return OpenFolderResult(path, False, f"目录不存在：{path}")
    except (OSError, RuntimeError, ValueError) as error:
        detail = str(error).strip() or error.__class__.__name__
        return OpenFolderResult(path, False, f"无法检查组件目录：{detail}")

    open_url = opener or QDesktopServices.openUrl
    try:
        opened = bool(open_url(QUrl.fromLocalFile(str(path))))
    except (OSError, RuntimeError, ValueError) as error:
        detail = str(error).strip() or error.__class__.__name__
        return OpenFolderResult(path, False, f"无法打开组件目录：{detail}")
    if not opened:
        return OpenFolderResult(path, False, f"系统未能打开目录：{path}")
    return OpenFolderResult(path, True, None)


__all__ = (
    "OpenFolderResult",
    "open_component_folder",
    "select_component_folder",
)
