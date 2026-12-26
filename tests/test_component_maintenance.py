"""启动维护：收编旧组件、清空失效的手填路径、回收未完成的下载。"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from subforge_app.components import maintenance as maintenance_module
from subforge_app.components import installer
from subforge_app.components.maintenance import run_startup_maintenance
from subforge_app.components.installer import install_component_files
from subforge_app.components.service import prune_download_artifacts


def test_frontend_staging_root_survives_unrelated_download_cleanup(tmp_path):
    import os
    import time

    staging = tmp_path / "frontend_winui"
    staging.mkdir()
    artifact = staging / "pending.txt"
    artifact.write_text("synthetic frontend download", encoding="utf-8")
    old = time.time() - 30 * 24 * 3600
    os.utime(staging, (old, old))
    obsolete = tmp_path / "expired-operation"
    obsolete.mkdir()
    os.utime(obsolete, (old, old))

    removed = prune_download_artifacts(tmp_path)

    assert artifact.read_text(encoding="utf-8") == "synthetic frontend download"
    assert staging not in removed
    assert obsolete in removed


def age(path: Path, seconds: float) -> Path:
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))
    return path


def artifact(root: Path, name: str, *, seconds: float = 0.0) -> Path:
    artifacts = root / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    path = artifacts / name
    path.write_bytes(b"partial")
    return age(path, seconds)


def marked_staging(
    component_root: Path, component: str, version: str, *, seconds: float
) -> Path:
    staging = component_root / f".i-{version}"
    staging.mkdir(parents=True)
    stamp = time.time() - seconds
    marker = {
        "schema": 1,
        "kind": "linguaforge-component-staging",
        "component": component,
        "created_at": stamp,
        "owner": {"pid": os.getpid(), "token": "b" * 32},
        "target": {
            "component": component,
            "package": version,
            "path": str((component_root / version).absolute()),
        },
        "manifest": {
            "source_type": "direct",
            "package_identity": {"artifacts": []},
            "receipt_metadata": {},
        },
    }
    marker_path = staging / installer.STAGING_MARKER_FILENAME
    marker_path.write_text(json.dumps(marker), encoding="utf-8")
    os.utime(marker_path, (stamp, stamp))
    os.utime(staging, (stamp, stamp))
    return staging


def test_an_abandoned_partial_is_reclaimed_after_a_day(tmp_path):
    stale = artifact(tmp_path, "a" * 64 + ".part", seconds=48 * 3600)
    meta = artifact(tmp_path, "a" * 64 + ".part.meta", seconds=48 * 3600)

    removed = prune_download_artifacts(tmp_path)

    assert not stale.exists()
    assert not meta.exists()
    assert set(removed) == {stale, meta}


def test_a_resumable_partial_from_this_session_is_kept(tmp_path):
    fresh = artifact(tmp_path, "b" * 64 + ".part", seconds=60)
    finished = artifact(tmp_path, "c" * 64, seconds=90 * 24 * 3600)

    removed = prune_download_artifacts(tmp_path)

    assert fresh.exists()
    assert finished.exists()  # 内容寻址的成品不是残片，永远不动
    assert removed == []


def test_meta_without_its_partial_goes_immediately(tmp_path):
    """没有 .part 可续的续传元数据是纯垃圾，不必等空置时长。"""

    orphan = artifact(tmp_path, "d" * 64 + ".part.meta", seconds=60)

    removed = prune_download_artifacts(tmp_path)

    assert not orphan.exists()
    assert removed == [orphan]


def test_meta_with_its_partial_follows_the_partial(tmp_path):
    part = artifact(tmp_path, "e" * 64 + ".part", seconds=60)
    meta = artifact(tmp_path, "e" * 64 + ".part.meta", seconds=60)

    prune_download_artifacts(tmp_path)

    assert part.exists()
    assert meta.exists()


def test_a_partial_owned_by_an_in_flight_download_is_protected(tmp_path):
    owned = artifact(tmp_path, "f" * 64 + ".part", seconds=90 * 24 * 3600)

    removed = prune_download_artifacts(tmp_path, protected_digests={"f" * 64})

    assert owned.exists()
    assert removed == []


def test_a_crashed_extraction_directory_is_reclaimed(tmp_path):
    """解包目录正常由 install 的 finally 删；崩溃时留下的按空置时长回收。"""

    leftover = tmp_path / "0123456789abcdef"
    (leftover / "extract-0").mkdir(parents=True)
    (leftover / "extract-0" / "payload.bin").write_bytes(b"x")
    age(leftover, 48 * 3600)
    live = tmp_path / "fedcba9876543210"
    live.mkdir()

    removed = prune_download_artifacts(tmp_path)

    assert not leftover.exists()
    assert live.exists()
    assert removed == [leftover]


def test_a_running_operation_directory_is_never_reclaimed(tmp_path):
    running = tmp_path / "0123456789abcdef"
    running.mkdir()
    age(running, 48 * 3600)

    removed = prune_download_artifacts(
        tmp_path, protected_operations={"0123456789abcdef"}
    )

    assert running.exists()
    assert removed == []


def test_maintenance_migrates_and_prunes_in_one_pass(tmp_path, monkeypatch):
    app_root = tmp_path / "app"
    managed = app_root / "local_data" / "components"
    legacy = app_root / "tools" / "yt-dlp.exe"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"yt-dlp")
    downloads = tmp_path / "downloads"
    stale = artifact(downloads, "a" * 64 + ".part", seconds=48 * 3600)
    monkeypatch.setattr(
        maintenance_module, "migrate_legacy_tools", _migration_into(managed)
    )

    report = run_startup_maintenance(
        app_root=app_root,
        downloads_dir=downloads,
        packages_dir=managed / "packages",
        active_dir=managed / "active",
    )

    assert not legacy.exists()
    assert not stale.exists()
    assert report.pruned_downloads == (stale,)
    assert report.migration is not None and report.migration.changed


def test_a_failing_migration_still_prunes_downloads(tmp_path, monkeypatch):
    downloads = tmp_path / "downloads"
    stale = artifact(downloads, "a" * 64 + ".part", seconds=48 * 3600)

    def explode(**_kwargs):
        raise RuntimeError("migration exploded")

    monkeypatch.setattr(maintenance_module, "migrate_legacy_tools", explode)

    report = run_startup_maintenance(
        app_root=tmp_path,
        downloads_dir=downloads,
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    assert report.migration is None
    assert not stale.exists()


def test_settings_are_only_touched_when_files_were_removed(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        maintenance_module, "_clear_dangling_tool_paths", lambda: calls.append(1) or ()
    )

    run_startup_maintenance(
        app_root=tmp_path / "empty",
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    assert calls == []


def test_startup_reclaims_only_old_owned_component_staging(tmp_path):
    packages = tmp_path / "packages"
    active = tmp_path / "active"
    source = tmp_path / "yt-dlp.exe"
    source.write_bytes(b"yt-dlp")
    install_component_files(
        "yt-dlp",
        "1.0.0",
        [(source, "yt-dlp.exe", hashlib.sha256(b"yt-dlp").hexdigest(), 6)],
        required_files=("yt-dlp.exe",),
        packages_dir=packages,
        active_dir=active,
    )
    component_root = packages / "yt-dlp"
    stale = marked_staging(component_root, "yt-dlp", "2.0.0", seconds=48 * 3600)
    fresh = marked_staging(component_root, "yt-dlp", "3.0.0", seconds=60)
    unknown = component_root / ".i-user-data"
    unknown.mkdir()
    (unknown / "keep.txt").write_text("unknown", encoding="utf-8")
    old_stamp = time.time() - 48 * 3600
    os.utime(unknown, (old_stamp, old_stamp))

    report = run_startup_maintenance(
        app_root=tmp_path / "app",
        downloads_dir=tmp_path / "downloads",
        packages_dir=packages,
        active_dir=active,
    )

    assert report.pruned_staging == (stale,)
    assert not stale.exists()
    assert fresh.is_dir()
    assert unknown.is_dir()


def test_the_startup_hook_never_blocks_launch(monkeypatch):
    """维护是启动的附带动作，不是前置条件：炸了也必须继续把窗口拉起来。"""
    import main as app_main

    def explode(*_args, **_kwargs):
        raise RuntimeError("maintenance exploded")

    monkeypatch.setattr(maintenance_module, "run_startup_maintenance", explode)

    app_main._run_startup_maintenance()  # 不抛即为通过


def _migration_into(managed: Path):
    from subforge_app.components.legacy_migration import migrate_legacy_tools

    def run(**kwargs):
        return migrate_legacy_tools(
            packages_dir=managed / "packages",
            active_dir=managed / "active",
            **kwargs,
        )

    return run
