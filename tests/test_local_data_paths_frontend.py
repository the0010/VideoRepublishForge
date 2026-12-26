"""WinUI 前端受管路径常量（计划 §8.1）的单元测试。

只做纯路径计算断言：不创建目录、不读取文件、不访问组件载荷。``conftest.py`` 会把
``COMPONENTS_DIR`` 等常量改指向每进程临时目录，而新常量在模块导入时已按真实
``LOCAL_DATA_DIR`` 推出，因此期望值一律从 ``LOCAL_DATA_DIR`` 手工拼出。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from subforge_app import local_data_paths as paths
from subforge_app.local_data_paths import (
    DOTNET_CACHE_DIR,
    FRONTEND_LOGS_DIR,
    FRONTEND_WINUI_BUILD_DIR,
    FRONTEND_WINUI_COMPONENT_DIR,
    FRONTEND_WINUI_DOWNLOAD_DIR,
    LOCAL_DATA_DIR,
    NUGET_CACHE_DIR,
    PROJECT_ROOT,
    frontend_winui_component_dir,
)


_EXPECTED: dict[str, Path] = {
    "FRONTEND_WINUI_BUILD_DIR": LOCAL_DATA_DIR / "build" / "winui",
    "NUGET_CACHE_DIR": LOCAL_DATA_DIR / "cache" / "nuget",
    "DOTNET_CACHE_DIR": LOCAL_DATA_DIR / "cache" / "dotnet",
    "FRONTEND_WINUI_COMPONENT_DIR": LOCAL_DATA_DIR / "components" / "frontend_winui",
    "FRONTEND_WINUI_DOWNLOAD_DIR": (
        LOCAL_DATA_DIR / "components" / "downloads" / "frontend_winui"
    ),
    "FRONTEND_LOGS_DIR": LOCAL_DATA_DIR / "logs" / "frontend",
}


@pytest.mark.parametrize("name", sorted(_EXPECTED))
def test_frontend_path_constants_have_the_planned_locations(name: str) -> None:
    assert getattr(paths, name) == _EXPECTED[name]


@pytest.mark.parametrize("name", sorted(_EXPECTED))
def test_frontend_path_constants_live_only_under_local_data(name: str) -> None:
    value = getattr(paths, name)

    assert value.is_absolute()
    assert value.relative_to(LOCAL_DATA_DIR) != Path(".")
    # 不是源码树里的 frontend/，也不在 resources/ 下。
    assert PROJECT_ROOT / "frontend" not in value.parents
    assert paths.RESOURCES_DIR not in value.parents


def test_frontend_path_constants_are_distinct() -> None:
    values = [
        FRONTEND_WINUI_BUILD_DIR,
        NUGET_CACHE_DIR,
        DOTNET_CACHE_DIR,
        FRONTEND_WINUI_COMPONENT_DIR,
        FRONTEND_WINUI_DOWNLOAD_DIR,
        FRONTEND_LOGS_DIR,
    ]

    assert len(set(values)) == len(values)


def test_existing_local_data_layout_is_unchanged() -> None:
    assert LOCAL_DATA_DIR == PROJECT_ROOT / "local_data"
    assert paths.LOGS_DIR == LOCAL_DATA_DIR / "logs"
    assert paths.SPEECH_CACHE_DIR == LOCAL_DATA_DIR / "speech_cache"
    assert paths.SPEECH_LOGS_DIR == LOCAL_DATA_DIR / "logs" / "speech"
    assert paths.TEMP_DIR == LOCAL_DATA_DIR / "temp"
    assert paths.CONFIG_DIR == LOCAL_DATA_DIR / "config"
    assert paths.OPENCODE_DOWNLOAD_DIR == (
        LOCAL_DATA_DIR / "components" / "downloads" / "opencode_cli"
    )


def test_component_dir_is_version_then_architecture_below_the_component_root() -> None:
    result = frontend_winui_component_dir("1.2.3", "x64")

    assert result == FRONTEND_WINUI_COMPONENT_DIR / "1.2.3" / "x64"
    assert result == LOCAL_DATA_DIR / "components" / "frontend_winui" / "1.2.3" / "x64"


def test_component_dir_distinguishes_versions_and_architectures() -> None:
    assert frontend_winui_component_dir("1.0.0", "x64") != frontend_winui_component_dir(
        "1.0.1", "x64"
    )
    assert frontend_winui_component_dir("1.0.0", "x64") != frontend_winui_component_dir(
        "1.0.0", "arm64"
    )


@pytest.mark.parametrize(
    "version", ["1", "1.2.3", "1.0.0-preview.1+build.5", "2026.10.25", "v1_rc"]
)
def test_component_dir_accepts_ordinary_version_strings(version: str) -> None:
    assert frontend_winui_component_dir(version, "x64").parent.name == version


@pytest.mark.parametrize("architecture", ["x64", "x86", "arm64"])
def test_component_dir_only_computes_the_architecture_segment(architecture: str) -> None:
    # 接受某个字符串不等于声明支持该架构；支持范围由构建与部署验证决定。
    assert frontend_winui_component_dir("1.0.0", architecture).name == architecture


def test_component_dir_with_app_root_uses_that_roots_local_data(tmp_path: Path) -> None:
    result = frontend_winui_component_dir("1.0.0", "x64", app_root=tmp_path)

    assert result == (
        tmp_path / "local_data" / "components" / "frontend_winui" / "1.0.0" / "x64"
    )
    # 只计算路径：不创建任何目录。
    assert not (tmp_path / "local_data").exists()


def test_component_dir_with_the_real_project_root_matches_the_default() -> None:
    assert frontend_winui_component_dir(
        "1.0.0", "x64", app_root=PROJECT_ROOT
    ) == frontend_winui_component_dir("1.0.0", "x64")


@pytest.mark.parametrize(
    "bad",
    [
        "",
        ".",
        "..",
        "../x",
        "..\\x",
        "a/b",
        "a\\b",
        "/abs",
        "C:",
        "C:\\x",
        " 1.0",
        "1.0 ",
        "1 .0",
        "1.0.",
        ".hidden",
        "-1",
        "a:b",
        "a*b",
        "a?b",
        "a|b",
        "a<b",
        "版本",
        "x" * 65,
        "con",
        "CON",
        "nul.txt",
        "com1",
        "LPT9",
        "aux.1",
    ],
)
@pytest.mark.parametrize("position", ["version", "architecture"])
def test_component_dir_rejects_unsafe_segments(bad: str, position: str) -> None:
    args = ("1.0.0", bad) if position == "architecture" else (bad, "x64")

    with pytest.raises(ValueError):
        frontend_winui_component_dir(*args)


@pytest.mark.parametrize("bad", [None, 1, b"1.0", Path("1.0")])
def test_component_dir_rejects_non_string_segments(bad: object) -> None:
    with pytest.raises(ValueError):
        frontend_winui_component_dir(bad, "x64")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        frontend_winui_component_dir("1.0.0", bad)  # type: ignore[arg-type]


def test_component_dir_result_never_escapes_the_component_root() -> None:
    result = frontend_winui_component_dir("1.0.0", "x64")

    assert FRONTEND_WINUI_COMPONENT_DIR in result.parents
    assert result.relative_to(FRONTEND_WINUI_COMPONENT_DIR).parts == ("1.0.0", "x64")
