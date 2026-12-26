"""源码归档白名单的存在性门禁（N-07）。

README 的发布流程用 ``Copy-Item -LiteralPath`` 逐项复制白名单，缺一项就整条流程
失败；`resources/hunspell/` 是第三方词典数据，发布时必须保留其许可证说明。

除文末标 ``serial`` 的备份脚本用例外，这些用例只读项目树和 README，不联网、不写任何文件，也不真的执行发布流程；
备份脚本用例在 ``tmp_path`` 的合成项目树里运行 Backup-LinguaForge.ps1，不触碰真实项目与 ``backups/``。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from subforge_app.local_data_paths import PROJECT_ROOT


README_PATH = PROJECT_ROOT / "README.md"

#: 必须随源码发布的第三方许可证。声明位置见 `media_sink/bili/client.py` 的模块
#: 头与 README 的「本机工具与模型」一节。
REQUIRED_LICENSE_FILES: tuple[str, ...] = (
    "THIRD_PARTY_LICENSES/README.md",
    "THIRD_PARTY_LICENSES/biliup-MIT.txt",
    "THIRD_PARTY_LICENSES/FluentYTDL-notice.md",
    "THIRD_PARTY_LICENSES/subtitleedit-MIT.txt",
    "THIRD_PARTY_LICENSES/hunspell-en_US-notice.txt",
    "resources/hunspell/README_en_US.txt",
)


def test_common_word_resource_and_notice_are_in_release_whitelist():
    from core.terms.common_words_en import (
        COMMON_WORDS_EN_CONTENT_SHA256,
        COMMON_WORDS_EN_VERSION,
    )
    assert (PROJECT_ROOT / "core" / "terms" / "common_words_en.py").is_file()
    assert "core/" in _block_after("白名单根目录：")
    assert "core/terms/common_words_en.py" in _readme()
    assert "内置词表" in _readme()
    assert COMMON_WORDS_EN_VERSION and COMMON_WORDS_EN_CONTENT_SHA256


def _readme() -> str:
    return README_PATH.read_text(encoding="utf-8")


def _block_after(heading: str) -> tuple[str, ...]:
    """Return the entries of the ```text``` block that follows *heading*."""
    text = _readme()
    index = text.index(heading)
    match = re.search(r"```text\n(.*?)```", text[index:], re.DOTALL)
    assert match is not None, f"README 的「{heading}」后面没有代码块了"
    return tuple(line.strip() for line in match.group(1).splitlines() if line.strip())


def _powershell_array(name: str) -> tuple[str, ...]:
    match = re.search(rf"\${name} = @\((.*?)\)\n", _readme())
    assert match is not None, f"README 的发布脚本里找不到 ${name}"
    return tuple(re.findall(r'"([^"]+)"', match.group(1)))


def test_every_whitelisted_root_file_exists() -> None:
    names = _block_after("白名单根文件：")

    assert names, "前提：白名单真的列了东西"
    missing = [name for name in names if not (PROJECT_ROOT / name).is_file()]
    assert missing == [], f"白名单声明了不存在的根文件，发布流程会直接失败：{missing}"


def test_every_whitelisted_root_directory_exists() -> None:
    names = _block_after("白名单根目录：")

    assert names, "前提：白名单真的列了东西"
    missing = [
        name for name in names if not (PROJECT_ROOT / name.rstrip("/")).is_dir()
    ]
    assert missing == [], f"白名单声明了不存在的根目录，发布流程会直接失败：{missing}"


@pytest.mark.parametrize("relative", REQUIRED_LICENSE_FILES)
def test_the_required_third_party_license_files_exist(relative: str) -> None:
    path = PROJECT_ROOT / relative

    assert path.is_file(), f"缺少必须随源码发布的许可证文件：{relative}"
    assert path.stat().st_size > 0


def test_the_project_license_is_gpl3_and_released() -> None:
    text = (PROJECT_ROOT / "LICENSE").read_text(encoding="utf-8")

    assert "GNU GENERAL PUBLIC LICENSE" in text
    assert "Version 3, 29 June 2007" in text
    assert "LICENSE" in _block_after("白名单根文件：")


def test_the_dictionary_notice_names_its_origin_and_license() -> None:
    text = (PROJECT_ROOT / "resources/hunspell/README_en_US.txt").read_text(
        encoding="utf-8"
    )

    assert "en_US.aff" in text and "en_US.dic" in text
    assert "LGPL" in text
    assert "aoo-mozilla-en-dict" in text


def test_required_license_files_are_reachable_from_the_whitelist() -> None:
    """许可证必须落在白名单覆盖的目录里，否则复制流程根本带不上它们。"""
    directories = tuple(name.rstrip("/") for name in _block_after("白名单根目录："))

    for relative in REQUIRED_LICENSE_FILES:
        top = relative.split("/", 1)[0]
        assert top in directories, f"{relative} 不在任何白名单根目录下"


def test_the_release_script_copies_exactly_the_whitelist() -> None:
    """脚本和清单必须同步：两处各自维护时，漏的那一处才是实际执行的那一处。"""
    assert _powershell_array("files") == _block_after("白名单根文件：")
    assert _powershell_array("dirs") == tuple(
        name.rstrip("/") for name in _block_after("白名单根目录：")
    )


@pytest.mark.parametrize(
    "name", ["local_data", "state", "api_config.json", "translation", "video_submission"]
)
def test_the_release_script_still_refuses_the_local_data_roots(name: str) -> None:
    """禁入项只能变严不能变松；本地数据的两个根必须一直在拒绝清单里。"""
    forbidden = re.search(r"\$forbidden = .*?\n(?:.*?\n)*?if \(\$forbidden\)", _readme())

    assert forbidden is not None, "前提：README 里还有禁入项检查"
    assert f'"{name}"' in forbidden.group(0)


def test_private_video_sessions_remain_excluded_outside_the_runtime_root() -> None:
    forbidden = re.search(r"\$forbidden = .*?\n(?:.*?\n)*?if \(\$forbidden\)", _readme())
    assert forbidden is not None
    assert '"video_submission_session*.json"' in forbidden.group(0)
    ignore_rules = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "local_data/" in ignore_rules
    assert "video_submission_session*.json" in ignore_rules
    assert "*.json" not in ignore_rules


# ---------------------------------------------------------------------------
# WinUI 前端（frontend/）源码发布规则，计划 §8.1–8.3。
#
# frontend/ 目前尚未创建，所以它只能是**可选**白名单根目录：必需目录缺失会让
# 发布流程和备份脚本整体失败（见上面的存在性门禁），可选目录缺失则静默跳过。
# ---------------------------------------------------------------------------

BACKUP_SCRIPT_PATH = PROJECT_ROOT / "Backup-LinguaForge.ps1"
GITIGNORE_PATH = PROJECT_ROOT / ".gitignore"

#: 构建或 IDE 绕过受管输出时可能落进 frontend/ 的生成目录。
FRONTEND_GENERATED_NAMES: frozenset[str] = frozenset(
    {
        "bin",
        "obj",
        ".vs",
        ".nuget",
        ".dotnet",
        "packages",
        "publish",
        "artifacts",
        "TestResults",
    }
)
#: 必须一直被 frontend/ 拒绝的二进制与构建/打包产物后缀（抽样底线，不是全集）。
FRONTEND_REQUIRED_FORBIDDEN_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ico",
        ".ttf", ".otf", ".woff", ".woff2",
        ".mp4", ".wav", ".zip", ".7z", ".pdf",
        ".obj", ".lib", ".pdb", ".nupkg", ".snupkg", ".msix", ".appx", ".pri",
        ".binlog", ".user", ".suo", ".snk", ".onnx", ".gguf",
    }
)
#: XAML/SVG/项目/脚本等纯文本源码必须一直被允许。
FRONTEND_ALLOWED_EXTENSIONS: frozenset[str] = frozenset(
    {".xaml", ".svg", ".cs", ".csproj", ".sln", ".slnx", ".props", ".ps1", ".json", ".md", ".txt"}
)


def _backup_script() -> str:
    return BACKUP_SCRIPT_PATH.read_text(encoding="utf-8")


def _quoted_items(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r'"([^"]+)"', text))


def _backup_array(name: str) -> tuple[str, ...]:
    match = re.search(rf"\${name} = @\((.*?)\)\n", _backup_script(), re.DOTALL)
    assert match is not None, f"Backup-LinguaForge.ps1 里找不到 ${name}"
    return _quoted_items(match.group(1))


def _readme_frontend_names(anchor: str) -> tuple[str, ...]:
    """README 发布脚本里紧跟在 *anchor* 之后的第一个 ``-in @(...)`` 列表。"""
    text = _readme()
    index = text.index(anchor)
    match = re.search(r"-in @\((.*?)\)", text[index:], re.DOTALL)
    assert match is not None, f"README 发布脚本的 {anchor} 之后没有 -in 列表"
    return _quoted_items(match.group(1))


def _gitignore_rules() -> list[str]:
    return [
        line.strip()
        for line in GITIGNORE_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_frontend_is_an_optional_not_a_required_whitelist_root() -> None:
    optional = tuple(
        name.rstrip("/") for name in _block_after("白名单可选根目录（")
    )
    required = tuple(name.rstrip("/") for name in _block_after("白名单根目录："))

    assert optional == ("frontend",)
    assert "frontend" not in required
    assert "frontend" not in _powershell_array("dirs")
    assert _powershell_array("optionalDirs") == optional


def test_frontend_whitelist_does_not_break_the_existing_exact_whitelist() -> None:
    # frontend 缺席的检出里，必需白名单与脚本仍必须一一对应。
    assert _powershell_array("dirs") == tuple(
        name.rstrip("/") for name in _block_after("白名单根目录：")
    )
    assert "frontend" not in _powershell_array("files")


def test_the_release_script_copies_the_optional_frontend_only_when_it_exists() -> None:
    text = _readme()

    assert re.search(
        r"\$optionalDirs \| Where-Object \{ Test-Path -LiteralPath \$_ -PathType Container \}"
        r" \| ForEach-Object \{ Copy-Item -LiteralPath \$_ -Destination \$releaseRoot -Recurse \}",
        text,
    ), "README 发布脚本必须只在 frontend/ 存在时才复制它"


def test_the_backup_script_treats_frontend_as_optional() -> None:
    required = _backup_array("sourceDirectories")
    optional = _backup_array("optionalSourceDirectories")

    assert "frontend" not in required
    assert "frontend" in optional
    assert "THIRD_PARTY_LICENSES" in optional
    # 已有的必需目录一个都不能因此丢失。
    assert tuple(required) == _powershell_array("dirs")[1:]


def test_readme_and_backup_script_agree_on_frontend_generated_names() -> None:
    readme_names = set(_readme_frontend_names('$frontendRelease = Join-Path'))
    backup_names = set(_backup_array("frontendGeneratedNames"))

    assert readme_names == backup_names == set(FRONTEND_GENERATED_NAMES)


def test_readme_and_backup_script_agree_on_frontend_forbidden_extensions() -> None:
    readme_ext = set(_readme_frontend_names("$frontendForbidden = Get-ChildItem"))
    backup_ext = set(_backup_array("frontendForbiddenExtensions"))

    assert readme_ext == backup_ext
    assert FRONTEND_REQUIRED_FORBIDDEN_EXTENSIONS <= backup_ext
    assert all(ext == ext.lower() and ext.startswith(".") for ext in backup_ext)


def test_frontend_plain_text_source_extensions_are_never_forbidden() -> None:
    forbidden = set(_backup_array("frontendForbiddenExtensions"))

    assert forbidden.isdisjoint(FRONTEND_ALLOWED_EXTENSIONS)


def test_frontend_checks_are_scoped_and_leave_the_existing_checks_alone() -> None:
    script = _backup_script()
    readme = _readme()

    # 生成目录清除与二进制拒绝只作用于 frontend/ 子树，不能顺手全局删 bin/obj。
    assert "Get-ChildItem -LiteralPath $frontendStaging -Recurse" in script
    assert "Get-ChildItem -LiteralPath $frontendRelease -Recurse" in readme
    for name in ("bin", "obj", ".vs", "packages"):
        assert name not in _backup_array("generatedNames")
        assert name not in _backup_array("forbiddenNames")
    # 既有禁入项只能变严不能变松。
    for name in ("local_data", "state", "api_config.json", "tools", "backups"):
        assert name in _backup_array("forbiddenNames")
    assert re.search(
        r"\$forbiddenEntries = .*?\(__pycache__\|local_data\|state\|Cpp\|CppCuBlas\|tools\|backups",
        script,
        re.DOTALL,
    )


@pytest.mark.parametrize(
    "rule",
    [
        "frontend/**/bin/",
        "frontend/**/obj/",
        "frontend/**/.vs/",
        "frontend/**/*.user",
        "frontend/**/*.suo",
        "frontend/**/*.pdb",
        "frontend/**/*.nupkg",
        ".vs/",
    ],
)
def test_gitignore_guards_frontend_build_leftovers(rule: str) -> None:
    assert rule in _gitignore_rules()


def test_gitignore_frontend_guards_do_not_loosen_existing_exclusions() -> None:
    rules = _gitignore_rules()

    assert "local_data/" in rules
    assert "*.json" not in rules
    assert "!*.example.json" in rules
    for binary in ("*.exe", "*.dll", "*.png", "*.ico", "*.zip", "*.bin", "*.ttf"):
        assert binary in rules, f"二进制排除 {binary} 不能被放宽"
    # frontend 相关的规则只能是忽略，不能出现把二进制重新放行的否定规则。
    negations = [rule for rule in rules if rule.startswith("!") and "frontend" in rule]
    assert negations == []
    assert "!local_data/" not in rules
    # 不得用泛化的 bin/obj/packages 规则误伤其他目录。
    for broad in ("bin/", "obj/", "packages/", "publish/", "artifacts/"):
        assert broad not in rules


def test_frontend_path_constants_are_documented_in_the_readme() -> None:
    text = _readme()

    for location in (
        "local_data/build/winui/",
        "local_data/cache/nuget/",
        "local_data/cache/dotnet/",
        "local_data/components/frontend_winui/<版本>/<架构>/",
        "local_data/components/downloads/frontend_winui/",
        "local_data/logs/frontend/",
    ):
        assert location in text, f"README 缺少 WinUI 受管路径 {location}"
    assert "原型与桥接宿主不读取真实配置" in text


def test_winui_application_icon_is_generated_at_build_time_and_never_committed_or_released() -> None:
    """The .ico of the WinUI front end is a build product (plan section 4.1): generated from the SVG under local_data/build/winui."""
    from subforge_app.local_data_paths import (
        APP_ICON_PATH, FRONTEND_WINUI_APP_ICON_PATH, FRONTEND_WINUI_BUILD_DIR, LOCAL_DATA_DIR,
    )

    assert FRONTEND_WINUI_APP_ICON_PATH.is_relative_to(FRONTEND_WINUI_BUILD_DIR)
    assert FRONTEND_WINUI_BUILD_DIR.is_relative_to(LOCAL_DATA_DIR)
    assert APP_ICON_PATH.suffix == ".svg"
    # the generator is plain text below frontend/, which the release whitelist and the backup script carry as a whole ...
    generator = PROJECT_ROOT / "frontend" / "winui" / "branding" / "make_icon.py"
    assert generator.is_file() and generator.suffix == ".py"
    assert "frontend" in _backup_array("optionalSourceDirectories") and "frontend" in _powershell_array("optionalDirs")
    # ... while no image of any kind may sit in the source tree, and both ignore rules and release checks name .ico
    assert not [path for path in (PROJECT_ROOT / "frontend").rglob("*") if path.suffix.lower() in {".ico", ".png"}]
    assert ".ico" in _readme_frontend_names("$frontendForbidden = Get-ChildItem")
    assert ".ico" in _backup_array("frontendForbiddenExtensions")
    rules = _gitignore_rules()
    assert "*.ico" in rules and "local_data/" in rules
    readme = _readme()
    assert "frontend/winui/branding/make_icon.py" in readme
    assert "local_data/build/winui/branding/VideoRepublishForge.ico" in readme


# ---------------------------------------------------------------------------
# 备份脚本的真实执行：在合成项目树里跑一遍 Backup-LinguaForge.ps1。
# 起 PowerShell 与 tar.exe 子进程，按 AGENTS.md 属于 serial lane。
# ---------------------------------------------------------------------------

_BACKUP_ROOT_FILES = (
    ".gitignore", "AGENTS.md", "Backup-LinguaForge.bat", "LICENSE", "LinguaForge-Qt.bat", "LinguaForge-WinUI.bat",
    "README.md", "main.py", "requirements.txt", "requirements-dev.txt",
    "pytest.ini", "whisper_transcribe.py",
)
_BACKUP_ROOT_DIRS = (
    "core", "gui", "media_sink", "media_source", "resources", "subforge_app",
    "tests", "whisper_transcribe", "THIRD_PARTY_LICENSES",
)


def _system_tar() -> Path | None:
    root = os.environ.get("SystemRoot")
    if not root:
        return None
    candidate = Path(root) / "System32" / "tar.exe"
    return candidate if candidate.is_file() else None


def _make_backup_project(root: Path, *, frontend: dict[str, bytes] | None) -> None:
    root.mkdir()
    shutil.copy2(BACKUP_SCRIPT_PATH, root / "Backup-LinguaForge.ps1")
    for name in _BACKUP_ROOT_FILES:
        (root / name).write_text("x\n", encoding="utf-8")
    for name in _BACKUP_ROOT_DIRS:
        (root / name).mkdir()
        (root / name / "a.txt").write_text("x\n", encoding="utf-8")
    for relative, data in (frontend or {}).items():
        target = root / "frontend" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _run_backup(root: Path, scratch: Path) -> subprocess.CompletedProcess[bytes]:
    tar = _system_tar()
    powershell = shutil.which("powershell")
    if tar is None or powershell is None:
        pytest.skip("需要 Windows PowerShell 与系统自带的 tar.exe")
    temp = scratch / "temp"
    temp.mkdir()
    env = dict(os.environ)
    # PATH 里的 Git Bash tar 不认识 Windows 盘符路径；脚本要的是系统 bsdtar。
    env["PATH"] = str(tar.parent) + os.pathsep + env.get("PATH", "")
    env["TEMP"] = env["TMP"] = str(temp)
    return subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(root / "Backup-LinguaForge.ps1")],
        cwd=root,
        env=env,
        capture_output=True,
        timeout=180,
    )


def _source_archive_names(root: Path) -> list[str]:
    archives = sorted((root / "backups").glob("LinguaForge-source-*.zip"))
    assert len(archives) == 1
    tar = _system_tar()
    assert tar is not None
    listing = subprocess.run(
        [str(tar), "-tf", str(archives[0])], capture_output=True, timeout=60, check=True
    ).stdout.decode("utf-8", "replace")
    return [line.strip() for line in listing.splitlines() if line.strip()]


@pytest.mark.serial
def test_backup_script_keeps_frontend_text_source_and_drops_build_leftovers(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    _make_backup_project(
        root,
        frontend={
            "winui/global.json": b"{}\n",
            "winui/App/Views/Main.xaml": b"<Page/>\n",
            "winui/App/Assets/icon.svg": b"<svg/>\n",
            "winui/branding/make_icon.py": b"print('icon')\n",
            "winui/App/bin/Debug/App.dll": b"MZ",
            "winui/App/obj/project.assets.json": b"{}\n",
            ".vs/state.suo": b"x",
        },
    )

    result = _run_backup(root, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    names = _source_archive_names(root)
    frontend = [n.split("/", 1)[1] for n in names if "/frontend/" in n]
    assert "frontend/winui/global.json" in frontend
    assert "frontend/winui/App/Views/Main.xaml" in frontend
    assert "frontend/winui/App/Assets/icon.svg" in frontend
    assert "frontend/winui/branding/make_icon.py" in frontend  # the icon generator is source; its output is not
    assert not [n for n in frontend if re.search(r"(^|/)(bin|obj|\.vs)(/|$)", n)]
    assert not [n for n in frontend if n.lower().endswith((".dll", ".suo"))]


@pytest.mark.serial
@pytest.mark.parametrize(
    "binary",
    [
        "winui/App/Assets/Logo.PNG", "winui/App/Assets/app.ico", "winui/x.nupkg",
        "winui/branding/VideoRepublishForge.ico",  # what make_icon.py generates must never be copied into the source tree
    ],
)
def test_backup_script_refuses_binary_files_inside_frontend(
    tmp_path: Path, binary: str
) -> None:
    root = tmp_path / "project"
    _make_backup_project(
        root, frontend={"winui/global.json": b"{}\n", binary: b"\x89PNG"}
    )

    result = _run_backup(root, tmp_path)

    assert result.returncode != 0
    assert not list((root / "backups").glob("LinguaForge-source-*.zip"))


@pytest.mark.serial
def test_backup_script_still_works_without_a_frontend_directory(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _make_backup_project(root, frontend=None)

    result = _run_backup(root, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not [n for n in _source_archive_names(root) if "/frontend" in n]
