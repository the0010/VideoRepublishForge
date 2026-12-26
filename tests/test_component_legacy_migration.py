"""把旧根（``tools/``、``Cpp/``、``CppCuBlas/``）下手工摆放的组件收编进托管库。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from subforge_app.components.catalog import COMPONENT_CATALOG
from subforge_app.components.installer import install_component_files, read_active_package
from subforge_app.components.legacy_migration import (
    LEGACY_ROOT_NAMES,
    MIGRATABLE_COMPONENTS,
    migrate_legacy_tools,
)
from subforge_app.components.resolver import ComponentResolver


def write(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def migrate(app_root: Path):
    managed = app_root / "local_data" / "components"
    return migrate_legacy_tools(
        app_root=app_root,
        packages_dir=managed / "packages",
        active_dir=managed / "active",
    )


def active(app_root: Path, component_id: str) -> Path | None:
    managed = app_root / "local_data" / "components"
    return read_active_package(
        component_id,
        packages_dir=managed / "packages",
        active_dir=managed / "active",
    )


def test_a_hand_placed_executable_becomes_a_managed_package(tmp_path):
    legacy = write(tmp_path / "tools" / "yt-dlp.exe", b"yt-dlp")

    report = migrate(tmp_path)

    entry = next(item for item in report.components if item.component_id == "yt-dlp")
    assert entry.action == "imported"
    assert not legacy.exists()
    package = active(tmp_path, "yt-dlp")
    assert package is not None
    assert (package / "yt-dlp.exe").read_bytes() == b"yt-dlp"


def test_dry_run_previews_an_import_without_creating_or_deleting(tmp_path):
    legacy = write(tmp_path / "tools" / "yt-dlp.exe", b"yt-dlp")
    managed = tmp_path / "local_data" / "components"

    report = migrate_legacy_tools(
        app_root=tmp_path,
        packages_dir=managed / "packages",
        active_dir=managed / "active",
        components=("yt-dlp",),
        dry_run=True,
    )

    entry = report.components[0]
    assert entry.action == "would_import"
    assert entry.removed == (legacy.resolve(),)
    assert legacy.exists()
    assert not (managed / "packages").exists()
    assert not (managed / "active").exists()


def test_every_legacy_copy_of_the_same_component_is_removed(tmp_path):
    flat = write(tmp_path / "tools" / "yt-dlp.exe", b"yt-dlp")
    nested = write(tmp_path / "tools" / "yt-dlp" / "yt-dlp.exe", b"yt-dlp-old")

    report = migrate(tmp_path)

    assert not flat.exists()
    assert not nested.exists()
    # 副本清空后，因此空掉的目录也一并回收，但 tools/ 本身留着。
    assert not nested.parent.exists()
    assert (tmp_path / "tools").is_dir()
    entry = next(item for item in report.components if item.component_id == "yt-dlp")
    assert set(entry.removed) == {flat.resolve(), nested.resolve()}
    # B-14：只有一份被导入，另一份是未经校验就删掉的冗余副本——两类必须分得开。
    package = active(tmp_path, "yt-dlp")
    assert package is not None
    imported_bytes = (package / "yt-dlp.exe").read_bytes()
    not_imported = nested if imported_bytes == b"yt-dlp" else flat
    assert entry.redundant_removed == (not_imported.resolve(),)
    assert report.redundant_removed == (not_imported.resolve(),)


def test_a_bundle_migrates_as_one_package(tmp_path):
    write(tmp_path / "tools" / "ffmpeg.exe", b"ffmpeg")
    write(tmp_path / "tools" / "ffprobe.exe", b"ffprobe")

    migrate(tmp_path)

    package = active(tmp_path, "ffmpeg")
    assert package is not None
    assert (package / "ffmpeg.exe").read_bytes() == b"ffmpeg"
    assert (package / "ffprobe.exe").read_bytes() == b"ffprobe"
    assert not (tmp_path / "tools" / "ffmpeg.exe").exists()
    assert not (tmp_path / "tools" / "ffprobe.exe").exists()


def test_an_incomplete_bundle_is_left_untouched(tmp_path):
    """少一个必需文件就不算一份可用副本：既不收编，更不能删。"""

    lone = write(tmp_path / "tools" / "ffmpeg.exe", b"ffmpeg")

    report = migrate(tmp_path)

    entry = next(item for item in report.components if item.component_id == "ffmpeg")
    assert entry.action == "skipped"
    assert lone.read_bytes() == b"ffmpeg"
    assert active(tmp_path, "ffmpeg") is None


def test_the_readme_layout_of_pot_provider_migrates_as_one_package(tmp_path):
    write(tmp_path / "tools" / "pot-provider" / "bgutil-pot-provider.exe", b"exe")
    plugins = (
        tmp_path
        / "tools"
        / "yt-dlp"
        / "yt-dlp-plugins"
        / "bgutil-ytdlp-pot-provider"
        / "yt_dlp_plugins"
        / "extractor"
    )
    for name in ("getpot_bgutil.py", "getpot_bgutil_http.py", "getpot_bgutil_cli.py"):
        write(plugins / name, name.encode())

    migrate(tmp_path)

    package = active(tmp_path, "pot-provider")
    assert package is not None
    # 包内始终是规范的扁平布局，与用户手工摆的分居布局无关。
    assert (package / "bgutil-pot-provider.exe").read_bytes() == b"exe"
    assert (
        package
        / "yt-dlp-plugins"
        / "bgutil-ytdlp-pot-provider"
        / "yt_dlp_plugins"
        / "extractor"
        / "getpot_bgutil.py"
    ).read_bytes() == b"getpot_bgutil.py"
    assert not plugins.exists()


def test_a_redundant_copy_is_removed_when_a_managed_version_already_exists(tmp_path):
    write(tmp_path / "tools" / "yt-dlp.exe", b"first")
    migrate(tmp_path)
    installed = active(tmp_path, "yt-dlp")
    stale = write(tmp_path / "tools" / "yt-dlp.exe", b"stale-copy")

    report = migrate(tmp_path)

    entry = next(item for item in report.components if item.component_id == "yt-dlp")
    assert entry.action == "cleaned"
    assert not stale.exists()
    # 已生效的托管版本不会被旧副本顶掉。
    assert active(tmp_path, "yt-dlp") == installed
    assert (installed / "yt-dlp.exe").read_bytes() == b"first"


def test_an_old_receipt_does_not_allow_cleaning_files_required_by_the_current_spec(
    tmp_path,
):
    managed = tmp_path / "local_data" / "components"
    old_executable = write(tmp_path / "old-bgutil-pot-provider.exe", b"old-exe")
    old_package = install_component_files(
        "pot-provider",
        "old-spec",
        [(old_executable, "bgutil-pot-provider.exe")],
        required_files=("bgutil-pot-provider.exe",),
        packages_dir=managed / "packages",
        active_dir=managed / "active",
    )
    legacy_files = [
        write(
            tmp_path / "tools" / "pot-provider" / "bgutil-pot-provider.exe",
            b"new-exe",
        )
    ]
    plugins = (
        tmp_path
        / "tools"
        / "yt-dlp"
        / "yt-dlp-plugins"
        / "bgutil-ytdlp-pot-provider"
        / "yt_dlp_plugins"
        / "extractor"
    )
    for name in ("getpot_bgutil.py", "getpot_bgutil_http.py", "getpot_bgutil_cli.py"):
        legacy_files.append(write(plugins / name, name.encode()))

    report = migrate(tmp_path)

    entry = next(
        item for item in report.components if item.component_id == "pot-provider"
    )
    assert entry.action == "failed"
    assert entry.package == old_package
    assert entry.removed == ()
    assert all(path.is_file() for path in legacy_files)
    assert active(tmp_path, "pot-provider") == old_package


def test_nothing_to_migrate_is_a_no_op(tmp_path):
    report = migrate(tmp_path)

    assert [item.action for item in report.components] == ["skipped"] * len(
        MIGRATABLE_COMPONENTS
    )
    assert report.changed is False
    assert report.removed_paths == ()


def test_unrelated_files_under_tools_are_never_touched(tmp_path):
    """内置词典与维护脚本不属于任何组件，迁移不得碰它们。"""

    dictionary = write(tmp_path / "tools" / "hunspell" / "en_US.aff", b"aff")
    script = write(tmp_path / "tools" / "archive" / "helper.py", b"print()")
    write(tmp_path / "tools" / "yt-dlp.exe", b"yt-dlp")

    migrate(tmp_path)

    assert dictionary.read_bytes() == b"aff"
    assert script.read_bytes() == b"print()"


def test_the_migrated_component_resolves_as_managed(tmp_path):
    write(tmp_path / "tools" / "deno" / "deno.exe", b"deno")

    migrate(tmp_path)

    resolver = ComponentResolver(
        app_root=tmp_path, managed_root=tmp_path / "local_data" / "components"
    )
    resolved = resolver.resolve("deno")
    assert resolved.available
    assert resolved.source.value == "managed"


def test_migration_is_idempotent(tmp_path):
    write(tmp_path / "tools" / "yt-dlp.exe", b"yt-dlp")

    first = migrate(tmp_path)
    second = migrate(tmp_path)

    assert first.changed is True
    assert second.changed is False
    packages = tmp_path / "local_data" / "components" / "packages" / "yt-dlp"
    assert len(list(packages.iterdir())) == 1


def test_a_failed_import_keeps_the_legacy_files(tmp_path, monkeypatch):
    legacy = write(tmp_path / "tools" / "yt-dlp.exe", b"yt-dlp")

    def explode(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(
        "subforge_app.components.legacy_migration.install_component_files", explode
    )

    report = migrate(tmp_path)

    entry = next(item for item in report.components if item.component_id == "yt-dlp")
    assert entry.action == "failed"
    assert legacy.read_bytes() == b"yt-dlp"
    assert report.failures == (entry,)


@pytest.mark.parametrize("component_id", MIGRATABLE_COMPONENTS)
def test_every_migratable_component_declares_a_legacy_root_layout(component_id):
    """收编列表里的每一项都必须真的在某个旧根下有候选路径。

    否则它永远只会返回 ``skipped``，列表里多出来的名字就成了假承诺。
    """

    spec = COMPONENT_CATALOG[component_id]
    assert any(
        candidate == root or candidate.startswith(f"{root}/")
        for candidate in spec.legacy_candidates
        for root in LEGACY_ROOT_NAMES
    )


def test_whisper_cpp_bundle_is_adopted_from_the_cpp_directory(tmp_path):
    """``Cpp/`` 与 ``tools/`` 同权：整套 whisper.cpp CPU 运行时会被收编并删除。"""

    legacy = {
        name: write(tmp_path / "Cpp" / name, name.encode())
        for name in (
            "whisper-cli.exe",
            "whisper.dll",
            "ggml.dll",
            "ggml-base.dll",
            "ggml-cpu.dll",
        )
    }
    stranger = write(tmp_path / "Cpp" / "libopenblas.dll", b"not a component file")

    report = migrate(tmp_path)

    entry = next(
        item for item in report.components if item.component_id == "whisper-cpu"
    )
    assert entry.action == "imported"
    package = active(tmp_path, "whisper-cpu")
    assert package is not None
    for name in legacy:
        assert (package / name).read_bytes() == name.encode()
        assert not legacy[name].exists()
    # 清单不认识的文件原样留下：收编不是整目录搬迁。
    assert stranger.read_bytes() == b"not a component file"


def test_whisper_model_under_cpp_models_is_adopted(tmp_path):
    """模型的旧候选是一个文件路径（``Cpp/Models/<名>.bin``），也必须能收编。"""

    legacy = write(tmp_path / "Cpp" / "Models" / "base.bin", b"model")

    report = migrate(tmp_path)

    entry = next(
        item
        for item in report.components
        if item.component_id == "whisper-model:base"
    )
    assert entry.action == "imported"
    package = active(tmp_path, "whisper-model:base")
    assert package is not None
    assert (package / "base.bin").read_bytes() == b"model"
    assert not legacy.exists()


def test_removal_stays_inside_the_matching_legacy_root(tmp_path):
    """候选横跨 ``Cpp/`` 与 ``CppCuBlas/`` 时，两个根下的副本都要按各自的根删。"""

    cpp = write(tmp_path / "Cpp" / "ggml-silero-v6.2.0.bin", b"vad")
    cublas = write(tmp_path / "CppCuBlas" / "ggml-silero-v6.2.0.bin", b"vad")

    report = migrate(tmp_path)

    entry = next(
        item
        for item in report.components
        if item.component_id == "whisper-vad:silero"
    )
    assert entry.action == "imported"
    assert not cpp.exists()
    assert not cublas.exists()
    # 第一个候选根被导入，另一个根下的同名副本只算冗余删除。
    assert entry.redundant_removed == (cublas.resolve(),)


def test_a_half_deleted_legacy_bundle_is_cleaned_up_on_the_next_run(tmp_path):
    """N-16：上次只删掉一半，残下的文件必须在下次启动继续删。

    残留再也凑不成一份完整 bundle。要求完整才清理，等于要求它永远留着。
    """

    write(tmp_path / "tools" / "ffmpeg.exe", b"ffmpeg")
    write(tmp_path / "tools" / "ffprobe.exe", b"ffprobe")
    migrate(tmp_path)
    assert active(tmp_path, "ffmpeg") is not None
    # 上一次删除只成功了一半：ffprobe.exe 当时被占用。
    residue = write(tmp_path / "tools" / "ffprobe.exe", b"ffprobe")

    report = migrate(tmp_path)

    entry = next(item for item in report.components if item.component_id == "ffmpeg")
    assert entry.action == "cleaned"
    assert entry.error is None
    assert not residue.exists()
    assert entry.removed == (residue.resolve(),)
    assert entry.redundant_removed == (residue.resolve(),)


def test_cleanup_never_touches_files_no_component_manifest_declares(tmp_path):
    """逐个枚举不等于整目录搬迁：清单不认识的文件仍然原样留下。"""

    write(tmp_path / "tools" / "ffmpeg.exe", b"ffmpeg")
    write(tmp_path / "tools" / "ffprobe.exe", b"ffprobe")
    migrate(tmp_path)
    write(tmp_path / "tools" / "ffprobe.exe", b"ffprobe")
    stranger = write(tmp_path / "tools" / "SDL2.dll", b"not a component file")

    migrate(tmp_path)

    assert stranger.read_bytes() == b"not a component file"


def test_a_partial_legacy_copy_is_kept_when_nothing_is_managed_yet(tmp_path):
    """没有可用的托管副本时，残缺的旧副本既不收编也绝不删。"""

    lone = write(tmp_path / "tools" / "ffprobe.exe", b"ffprobe")

    report = migrate(tmp_path)

    entry = next(item for item in report.components if item.component_id == "ffmpeg")
    assert entry.action == "skipped"
    assert lone.read_bytes() == b"ffprobe"


@pytest.mark.serial
@pytest.mark.skipif(
    os.name != "nt", reason="POSIX unlink succeeds while a file is still open"
)
def test_a_delete_blocked_by_a_real_file_lock_resumes_after_the_lock_is_released(
    tmp_path,
):
    """N-16 验收：解除占用并重启后，清理继续。"""

    write(tmp_path / "tools" / "ffmpeg.exe", b"ffmpeg")
    residue = write(tmp_path / "tools" / "ffprobe.exe", b"ffprobe")

    with residue.open("rb"):
        blocked = migrate(tmp_path)
        first = next(
            item for item in blocked.components if item.component_id == "ffmpeg"
        )
        assert first.action == "imported"
        assert first.error is not None
        assert residue.exists()

    resumed = migrate(tmp_path)

    entry = next(item for item in resumed.components if item.component_id == "ffmpeg")
    assert entry.action == "cleaned"
    assert not residue.exists()
