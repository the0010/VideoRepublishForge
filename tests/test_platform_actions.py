from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from gui import platform_actions
from gui.platform_actions import open_component_folder, select_component_folder
from subforge_app.components import (
    ComponentKind,
    ComponentSpec,
    HealthState,
    InstalledFileInfo,
    InstalledPackageInfo,
    InstalledPackageOrigin,
    RequiredFile,
    ResolvedComponent,
    ResolutionSource,
)


SPEC = ComponentSpec(
    id="engine",
    display_name="Engine",
    kind=ComponentKind.EXECUTABLE,
    required_files=(RequiredFile("engine.exe", executable=True),),
)


def _package(root: Path) -> InstalledPackageInfo:
    return InstalledPackageInfo(
        component_id="engine",
        version="v1",
        package_root=root,
        files=(InstalledFileInfo("engine.exe", 12, "f" * 64),),
        package_identity={
            "artifacts": [
                {
                    "filename": "engine.exe",
                    "sha256": "a" * 64,
                    "size": 12,
                    "source_type": "direct",
                }
            ]
        },
        source_kind=InstalledPackageOrigin.OFFICIAL,
    )


def _resolution(
    source: ResolutionSource,
    *,
    root: Path | None = None,
    files: tuple[Path, ...] = (),
    package: InstalledPackageInfo | None = None,
) -> ResolvedComponent:
    health = HealthState.MISSING if source is ResolutionSource.MISSING else HealthState.AVAILABLE
    return ResolvedComponent(
        spec=SPEC,
        source=source,
        health=health,
        root=root,
        files=files,
        managed_health=(
            HealthState.AVAILABLE if package is not None else HealthState.MISSING
        ),
        managed_package=package,
    )


def test_managed_prefers_the_validated_package_root():
    package_root = Path("C:/managed/engine/v1")
    resolved = _resolution(
        ResolutionSource.MANAGED,
        root=Path("C:/other/root"),
        files=(Path("C:/other/root/engine.exe"),),
        package=_package(package_root),
    )

    assert select_component_folder(resolved) == package_root


@pytest.mark.parametrize(
    "source",
    (
        ResolutionSource.EXPLICIT,
        ResolutionSource.USER_OVERRIDE,
        ResolutionSource.LEGACY,
        ResolutionSource.PATH,
    ),
)
def test_external_sources_open_the_current_primary_file_parent(source):
    primary = Path("C:/external/bin/engine.exe")
    resolved = _resolution(source, root=primary.parent, files=(primary,))

    assert select_component_folder(resolved) == primary.parent


def test_root_only_external_resolution_opens_the_root_itself():
    root = Path("C:/external/model-root")
    resolved = _resolution(ResolutionSource.PATH, root=root)

    assert select_component_folder(resolved) == root


def test_missing_resolution_has_no_folder():
    resolved = _resolution(ResolutionSource.MISSING)

    assert select_component_folder(resolved) is None
    result = open_component_folder(resolved)
    assert result.path is None
    assert result.opened is False
    assert result.error


def test_nonexistent_path_returns_a_frozen_error_without_opening():
    primary = Path("C:/external/bin/engine.exe")
    resolved = _resolution(
        ResolutionSource.EXPLICIT, root=primary.parent, files=(primary,)
    )
    calls = []

    result = open_component_folder(
        resolved,
        exists=lambda _path: False,
        opener=lambda url: calls.append(url) or True,
    )

    assert result.path == primary.parent
    assert result.opened is False
    assert "目录不存在" in result.error
    assert calls == []
    with pytest.raises(FrozenInstanceError):
        result.opened = True


def test_false_open_url_result_is_reported_and_does_not_raise(monkeypatch):
    root = Path("C:/external/bin")
    resolved = _resolution(ResolutionSource.PATH, root=root)
    urls = []
    monkeypatch.setattr(
        platform_actions.QDesktopServices,
        "openUrl",
        lambda url: urls.append(url) or False,
    )

    result = open_component_folder(resolved, exists=lambda _path: True)

    assert len(urls) == 1
    assert urls[0].isLocalFile()
    assert result.path == root
    assert result.opened is False
    assert "系统未能打开" in result.error


def test_open_helper_converts_opener_exceptions_to_results():
    root = Path("C:/external/bin")
    resolved = _resolution(ResolutionSource.PATH, root=root)

    def fail(_url):
        raise OSError("desktop integration unavailable")

    result = open_component_folder(
        resolved,
        exists=lambda _path: True,
        opener=fail,
    )

    assert result.opened is False
    assert "desktop integration unavailable" in result.error
