from __future__ import annotations

import json
from pathlib import Path

from subforge_app.components import (
    ComponentResolver,
    HealthState,
    ResolutionSource,
)
from subforge_app.components.installer import install_component_files


def _write_yt_dlp(root: Path, filename: str = "yt-dlp.exe") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    executable = root / filename
    executable.write_bytes(b"local test executable")
    return executable


def _managed_install(resolver: ComponentResolver, version: str = "v1") -> Path:
    source = _write_yt_dlp(resolver.managed_root / "sources" / version)
    package = install_component_files(
        "yt-dlp",
        version,
        [(source, "yt-dlp.exe")],
        required_files=("yt-dlp.exe",),
        packages_dir=resolver.managed_root / "packages",
        active_dir=resolver.managed_root / "active",
    )
    return package / "yt-dlp.exe"


def test_find_relative_files_returns_empty_tuple_on_os_error(
    tmp_path: Path, monkeypatch
):
    root = tmp_path / "unreadable"
    root.mkdir()

    def raise_os_error(_path: Path):
        raise OSError("directory cannot be read")

    monkeypatch.setattr(Path, "iterdir", raise_os_error)

    assert ComponentResolver._find_relative_files(root, "yt-dlp.exe") == ()


def test_resolution_priority_explicit_then_override_then_managed(tmp_path: Path):
    app_root = tmp_path / "app"
    managed_root = tmp_path / "managed"
    explicit = _write_yt_dlp(tmp_path / "explicit")
    override = _write_yt_dlp(tmp_path / "override")
    _write_yt_dlp(app_root / "tools" / "yt-dlp")
    path_tool = _write_yt_dlp(tmp_path / "path")
    resolver = ComponentResolver(
        app_root=app_root,
        managed_root=managed_root,
        overrides={"yt-dlp": override},
        which=lambda _: str(path_tool),
    )
    managed = _managed_install(resolver)

    result = resolver.resolve("yt-dlp", explicit=explicit)
    assert result.source is ResolutionSource.EXPLICIT
    assert result.path == explicit.resolve()

    result = resolver.resolve("yt-dlp")
    assert result.source is ResolutionSource.USER_OVERRIDE
    assert result.path == override.resolve()

    resolver = ComponentResolver(
        app_root=app_root,
        managed_root=managed_root,
        which=lambda _: str(path_tool),
    )
    result = resolver.resolve("yt-dlp")
    assert result.source is ResolutionSource.MANAGED
    assert result.path == managed.resolve()
    assert result.managed_health is HealthState.AVAILABLE
    assert result.managed_package is not None
    assert result.managed_package.version == "v1"
    assert result.reported_version == "v1"


def test_external_source_exposes_the_shadowed_managed_package(tmp_path: Path):
    resolver = ComponentResolver(
        app_root=tmp_path / "app",
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )
    _managed_install(resolver, "managed-v1")
    explicit = _write_yt_dlp(tmp_path / "explicit")

    result = resolver.resolve("yt-dlp", explicit=explicit)

    assert result.source is ResolutionSource.EXPLICIT
    assert result.path == explicit.resolve()
    assert result.reported_version is None
    assert result.managed_health is HealthState.AVAILABLE
    assert result.managed_package is not None
    assert result.managed_package.version == "managed-v1"
    assert result.managed_package.package_identity is not None


def test_invalid_existing_candidate_is_distinct_from_a_missing_candidate(tmp_path: Path):
    existing = tmp_path / "existing"
    existing.mkdir()
    resolver = ComponentResolver(
        app_root=tmp_path / "empty-app",
        managed_root=tmp_path / "empty-managed",
        which=lambda _: None,
    )

    invalid = resolver.resolve("yt-dlp", explicit=existing)
    missing = resolver.resolve("yt-dlp", explicit=tmp_path / "absent")

    assert invalid.source is ResolutionSource.EXPLICIT
    assert invalid.health is HealthState.INVALID
    assert invalid.root == existing.resolve()
    assert invalid.diagnostics[-1].code == "component_invalid"
    assert missing.source is ResolutionSource.MISSING
    assert missing.health is HealthState.MISSING
    assert missing.diagnostics[-1].code == "component_missing"


def test_invalid_explicit_and_override_fall_back_with_diagnostics(tmp_path: Path):
    legacy = _write_yt_dlp(tmp_path / "app" / "tools" / "yt-dlp")
    resolver = ComponentResolver(
        app_root=tmp_path / "app",
        managed_root=tmp_path / "managed",
        overrides={"yt-dlp": tmp_path / "bad-override"},
        which=lambda _: None,
    )

    result = resolver.resolve("yt-dlp", explicit=tmp_path / "bad-explicit")

    assert result.source is ResolutionSource.LEGACY
    assert result.path == legacy.resolve()
    assert [(item.source, item.code) for item in result.diagnostics] == [
        (ResolutionSource.EXPLICIT, "candidate_not_found"),
        (ResolutionSource.USER_OVERRIDE, "candidate_not_found"),
    ]


def test_strict_override_reports_a_missing_user_default_without_fallback(tmp_path: Path):
    legacy = _write_yt_dlp(tmp_path / "app" / "tools" / "yt-dlp")
    resolver = ComponentResolver(
        app_root=tmp_path / "app",
        managed_root=tmp_path / "managed",
        overrides={"yt-dlp": tmp_path / "missing-user-default"},
        which=lambda _: None,
        strict_overrides=True,
    )

    result = resolver.resolve("yt-dlp")

    assert legacy.exists()
    assert result.source is ResolutionSource.USER_OVERRIDE
    assert result.health is HealthState.INVALID
    assert result.root == (tmp_path / "missing-user-default").resolve()
    assert result.diagnostics[-1].code == "candidate_not_found"


def test_legacy_precedes_path_and_filename_matching_is_case_insensitive(tmp_path: Path):
    legacy = _write_yt_dlp(tmp_path / "app" / "tools" / "yt-dlp", filename="YT-DLP.EXE")
    path_tool = _write_yt_dlp(tmp_path / "path")
    resolver = ComponentResolver(
        app_root=tmp_path / "app",
        managed_root=tmp_path / "managed",
        which=lambda _: str(path_tool),
    )

    result = resolver.resolve("yt-dlp")

    assert result.source is ResolutionSource.LEGACY
    assert result.path == legacy.resolve()


def test_flat_legacy_yt_dlp_executable_is_resolved(tmp_path: Path):
    app_root = tmp_path / "app"
    flat = _write_yt_dlp(app_root / "tools")
    resolver = ComponentResolver(
        app_root=app_root,
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )

    result = resolver.resolve("yt-dlp")

    assert result.source is ResolutionSource.LEGACY
    assert result.path == flat.resolve()


def test_invalid_first_legacy_candidate_falls_back_to_flat_yt_dlp(tmp_path: Path):
    app_root = tmp_path / "app"
    invalid_first = app_root / "tools" / "yt-dlp" / "yt-dlp.exe"
    invalid_first.mkdir(parents=True)
    flat = _write_yt_dlp(app_root / "tools")
    resolver = ComponentResolver(
        app_root=app_root,
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )

    result = resolver.resolve("yt-dlp")

    assert result.source is ResolutionSource.LEGACY
    assert result.path == flat.resolve()
    assert any(
        item.source is ResolutionSource.LEGACY
        and item.candidate == invalid_first
        and item.code == "candidate_missing_files"
        for item in result.diagnostics
    )


def test_path_is_used_after_other_sources(tmp_path: Path):
    path_tool = _write_yt_dlp(tmp_path / "path")
    resolver = ComponentResolver(
        app_root=tmp_path / "empty-app",
        managed_root=tmp_path / "empty-managed",
        which=lambda command: str(path_tool) if command == "yt-dlp" else None,
    )

    result = resolver.resolve("yt-dlp")

    assert result.source is ResolutionSource.PATH
    assert result.path == path_tool.resolve()
    assert result.available


def test_corrupt_managed_pointer_falls_back_and_reports_diagnostic(tmp_path: Path):
    legacy = _write_yt_dlp(tmp_path / "app" / "tools" / "yt-dlp")
    resolver = ComponentResolver(
        app_root=tmp_path / "app",
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )
    pointer = resolver.active_pointer_path("yt-dlp")
    pointer.parent.mkdir(parents=True)
    pointer.write_text("{broken", encoding="utf-8")

    result = resolver.resolve("yt-dlp")

    assert result.source is ResolutionSource.LEGACY
    assert result.path == legacy.resolve()
    assert any(
        item.code == "managed_pointer_invalid_json" for item in result.diagnostics
    )
    assert result.managed_health is HealthState.INVALID
    assert result.managed_package is None


def test_invalid_managed_receipt_is_finally_reported_as_invalid(tmp_path: Path):
    resolver = ComponentResolver(
        app_root=tmp_path / "empty-app",
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )
    package = resolver.managed_package_root("yt-dlp") / "v1"
    _write_yt_dlp(package)
    pointer = resolver.active_pointer_path("yt-dlp")
    pointer.parent.mkdir(parents=True)
    pointer.write_text(json.dumps({"package": "v1"}), encoding="utf-8")

    result = resolver.resolve("yt-dlp")

    assert result.source is ResolutionSource.MANAGED
    assert result.health is HealthState.INVALID
    assert result.managed_health is HealthState.INVALID
    assert result.managed_package is None
    assert result.diagnostics[-1].code == "component_invalid"


def test_managed_pointer_cannot_escape_component_package_root(tmp_path: Path):
    outside = _write_yt_dlp(tmp_path / "managed" / "packages" / "other")
    legacy = _write_yt_dlp(tmp_path / "app" / "tools" / "yt-dlp")
    resolver = ComponentResolver(
        app_root=tmp_path / "app",
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )
    pointer = resolver.active_pointer_path("yt-dlp")
    pointer.parent.mkdir(parents=True)
    pointer.write_text(json.dumps({"package": "../other"}), encoding="utf-8")

    result = resolver.resolve("yt-dlp")

    assert outside.exists()
    assert result.source is ResolutionSource.LEGACY
    assert result.path == legacy.resolve()
    assert any(item.code == "managed_pointer_escape" for item in result.diagnostics)


def test_missing_result_contains_final_diagnostic(tmp_path: Path):
    resolver = ComponentResolver(
        app_root=tmp_path / "app",
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )

    result = resolver.resolve("yt-dlp")

    assert result.source is ResolutionSource.MISSING
    assert result.health is HealthState.MISSING
    assert result.path is None
    assert result.diagnostics[-1].code == "component_missing"


def test_managed_package_without_receipt_falls_back_to_legacy(tmp_path: Path):
    legacy = _write_yt_dlp(tmp_path / "app" / "tools" / "yt-dlp")
    resolver = ComponentResolver(
        app_root=tmp_path / "app",
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )
    package = resolver.managed_package_root("yt-dlp") / "v1"
    _write_yt_dlp(package)
    pointer = resolver.active_pointer_path("yt-dlp")
    pointer.parent.mkdir(parents=True)
    pointer.write_text(json.dumps({"package": "v1"}), encoding="utf-8")

    result = resolver.resolve("yt-dlp")

    assert result.source is ResolutionSource.LEGACY
    assert result.path == legacy.resolve()
    assert any(item.code == "managed_receipt_invalid" for item in result.diagnostics)


def test_same_size_managed_content_remains_resolvable(tmp_path: Path):
    _write_yt_dlp(tmp_path / "app" / "tools" / "yt-dlp")
    resolver = ComponentResolver(
        app_root=tmp_path / "app",
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )
    managed = _managed_install(resolver)
    managed.write_bytes(b"X" * len(managed.read_bytes()))

    result = resolver.resolve("yt-dlp")

    assert result.source is ResolutionSource.MANAGED
    assert result.path == managed.resolve()
    assert not any(item.code == "managed_receipt_invalid" for item in result.diagnostics)


# ---------------------------------------------------------------------------
# POT Provider：README 的手工布局与托管布局都必须解析（批次 5 / E-4）
# ---------------------------------------------------------------------------
_POT_PLUGIN_NAMES = (
    "getpot_bgutil.py",
    "getpot_bgutil_http.py",
    "getpot_bgutil_cli.py",
)


def _write_pot_readme_layout(
    app_root: Path,
    *,
    with_executable: bool = True,
    plugins: tuple[str, ...] = _POT_PLUGIN_NAMES,
) -> Path | None:
    """按 README 的目录树摆放：exe 在 `tools/pot-provider/`，插件在 `tools/yt-dlp/…`。"""
    plugin_dir = (
        app_root
        / "tools"
        / "yt-dlp"
        / "yt-dlp-plugins"
        / "bgutil-ytdlp-pot-provider"
        / "yt_dlp_plugins"
        / "extractor"
    )
    plugin_dir.mkdir(parents=True, exist_ok=True)
    for name in plugins:
        (plugin_dir / name).write_text("# plugin", encoding="utf-8")
    if not with_executable:
        return None
    executable_dir = app_root / "tools" / "pot-provider"
    executable_dir.mkdir(parents=True, exist_ok=True)
    executable = executable_dir / "bgutil-pot-provider.exe"
    executable.write_bytes(b"pot provider")
    return executable


def _write_pot_flat_layout(root: Path) -> Path:
    """托管安装的布局：exe 与插件同在一个 package root 下。"""
    plugin_dir = (
        root
        / "yt-dlp-plugins"
        / "bgutil-ytdlp-pot-provider"
        / "yt_dlp_plugins"
        / "extractor"
    )
    plugin_dir.mkdir(parents=True, exist_ok=True)
    for name in _POT_PLUGIN_NAMES:
        (plugin_dir / name).write_text("# plugin", encoding="utf-8")
    root.mkdir(parents=True, exist_ok=True)
    executable = root / "bgutil-pot-provider.exe"
    executable.write_bytes(b"pot provider")
    return executable


def test_pot_provider_resolves_the_manual_layout_documented_in_readme(tmp_path: Path):
    """README 教的布局装齐后必须可用。

    旧实现把四个 `required_files` 全部要求在同一个 root 下，而唯一的 legacy 候选
    `tools/pot-provider` 只有 exe，于是四个文件全在也返回 missing；
    `pot_manager` 拿到 `path is None` 直接降级，PO Token 鉴权对用户静默失效。
    """
    app_root = tmp_path / "app"
    executable = _write_pot_readme_layout(app_root)
    resolver = ComponentResolver(
        app_root=app_root,
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )

    result = resolver.resolve("pot-provider")

    assert result.source is ResolutionSource.LEGACY
    assert result.health is HealthState.AVAILABLE
    # `.path` 是 `pot_manager` 真正要启动的那个 exe。
    assert result.path == executable.resolve()
    assert [item.name for item in result.files[1:]] == list(_POT_PLUGIN_NAMES)


def test_pot_provider_still_resolves_a_flat_bundle_under_the_legacy_directory(
    tmp_path: Path,
):
    """整包被手工摆进 `tools/pot-provider/` 的扁平布局照旧命中，且不带回退诊断。"""
    app_root = tmp_path / "app"
    executable = _write_pot_flat_layout(app_root / "tools" / "pot-provider")
    resolver = ComponentResolver(
        app_root=app_root,
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )

    result = resolver.resolve("pot-provider")

    assert result.source is ResolutionSource.LEGACY
    assert result.path == executable.resolve()
    assert result.diagnostics == ()


def test_pot_provider_missing_plugins_are_not_reported_as_available(tmp_path: Path):
    """只有 exe（README 之前的真实状态）仍然必须是 missing，不能放宽成「有一个就算」。"""
    app_root = tmp_path / "app"
    executable_dir = app_root / "tools" / "pot-provider"
    executable_dir.mkdir(parents=True)
    (executable_dir / "bgutil-pot-provider.exe").write_bytes(b"pot provider")
    resolver = ComponentResolver(
        app_root=app_root,
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )

    result = resolver.resolve("pot-provider")

    assert result.source is ResolutionSource.LEGACY
    assert result.health is HealthState.INVALID
    assert result.path is None
    assert result.diagnostics[-1].code == "component_invalid"


def test_pot_provider_partial_plugin_set_is_not_reported_as_available(tmp_path: Path):
    """缺一个插件也不行：多位置查找只是放宽「在哪找」，不放宽「要几个」。"""
    app_root = tmp_path / "app"
    _write_pot_readme_layout(
        app_root, plugins=("getpot_bgutil.py", "getpot_bgutil_http.py")
    )
    resolver = ComponentResolver(
        app_root=app_root,
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )

    result = resolver.resolve("pot-provider")

    assert result.source is ResolutionSource.LEGACY
    assert result.health is HealthState.INVALID
    assert result.path is None
    missing = [
        item for item in result.diagnostics if item.code == "candidate_missing_files"
    ]
    assert missing and "getpot_bgutil_cli.py" in missing[-1].message


def test_pot_provider_plugins_without_the_executable_are_missing(tmp_path: Path):
    """插件在、exe 不在时必须 missing——这正是「插件在、服务端起不来」那个症状的来源。"""
    app_root = tmp_path / "app"
    _write_pot_readme_layout(app_root, with_executable=False)
    resolver = ComponentResolver(
        app_root=app_root,
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )

    result = resolver.resolve("pot-provider")

    assert result.source is ResolutionSource.LEGACY
    assert result.health is HealthState.INVALID
    assert result.path is None
    assert result.diagnostics[-1].code == "component_invalid"


def test_pot_provider_managed_package_still_wins_over_the_manual_layout(tmp_path: Path):
    """探测顺序不变：托管安装仍然排在 legacy 之前。"""
    from subforge_app.components.installer import install_component_files

    app_root = tmp_path / "app"
    _write_pot_readme_layout(app_root)
    resolver = ComponentResolver(
        app_root=app_root,
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )
    staged = resolver.managed_root / "sources" / "v1"
    _write_pot_flat_layout(staged)
    relative = [
        path.relative_to(staged).as_posix()
        for path in sorted(item for item in staged.rglob("*") if item.is_file())
    ]
    package = install_component_files(
        "pot-provider",
        "v1",
        [(staged / name, name) for name in relative],
        required_files=tuple(relative),
        packages_dir=resolver.managed_root / "packages",
        active_dir=resolver.managed_root / "active",
    )

    result = resolver.resolve("pot-provider")

    assert result.source is ResolutionSource.MANAGED
    assert result.path == (package / "bgutil-pot-provider.exe").resolve()


def test_pot_provider_explicit_path_still_wins_over_everything(tmp_path: Path):
    """explicit 仍然是最高优先级：显式指到一个完整的扁平包必须直接命中。"""
    app_root = tmp_path / "app"
    _write_pot_readme_layout(app_root)
    explicit_root = tmp_path / "explicit"
    explicit = _write_pot_flat_layout(explicit_root)
    resolver = ComponentResolver(
        app_root=app_root,
        managed_root=tmp_path / "managed",
        which=lambda _: None,
    )

    result = resolver.resolve("pot-provider", explicit=explicit_root)

    assert result.source is ResolutionSource.EXPLICIT
    assert result.path == explicit.resolve()
