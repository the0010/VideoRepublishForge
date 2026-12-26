from __future__ import annotations

import json
import hashlib
import multiprocessing
import os
import shutil
import time
import zipfile
from pathlib import Path
from dataclasses import FrozenInstanceError

import pytest

from subforge_app.components import installer
from subforge_app.components.file_locks import LockTimeout
from subforge_app.components.installer import (
    ActivePointerError,
    HealthCheckError,
    InstallError,
    PackageExistsError,
    install_component,
    install_component_files,
    read_active_package,
    read_active_package_info,
)
from subforge_app.components.models import (
    ComponentKind,
    ComponentSpec,
    InstalledPackageOrigin,
    RequiredFile,
    ResolutionSource,
)
from subforge_app.components.resolver import ComponentResolver


ENGINE_SPEC = ComponentSpec(
    id="engine",
    display_name="Engine",
    kind=ComponentKind.EXECUTABLE,
    required_files=(RequiredFile("bin/engine.exe", executable=True),),
)


def fail_pointer_rollback_only(pointer_path, rollback_version):
    """只让「把指针写回旧版本」这一次 ``_atomic_write_bytes`` 失败。

    ``_atomic_write_bytes`` 同时承担 receipt 写入（``_atomic_write_json`` 转调它）与
    指针推进，整体打桩会让 2.0.0 在发布阶段就失败，根本走不到健康检查后的回滚分支。
    这里只拦「目标是指针文件、且内容是旧版本」的那一次写，即回滚本身。
    """

    real_write = installer._atomic_write_bytes

    def _write(path, data):
        if path == pointer_path and rollback_version.encode() in data:
            raise OSError("injected rollback failure")
        return real_write(path, data)

    return _write


def install_direct(tmp_path, version, content, **kwargs):
    artifact = tmp_path / f"artifact-{version}.bin"
    artifact.write_bytes(content)
    packages = tmp_path / "packages"
    active = tmp_path / "active"
    result = install_component(
        "engine",
        version,
        artifact,
        source_type="direct",
        direct_filename="bin/engine.exe",
        required_files=("bin/engine.exe",),
        packages_dir=packages,
        active_dir=active,
        **kwargs,
    )
    return result, packages, active


def copy_receipted_package_as(package, component_root, version):
    copied = component_root / version
    shutil.copytree(package, copied)
    receipt_path = copied / installer.RECEIPT_FILENAME
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["version"] = version
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    return copied


def marked_staging(component_root, component, version, *, age_seconds=48 * 3600):
    staging = component_root / f".i-{version}"
    staging.mkdir(parents=True)
    stamp = time.time() - age_seconds
    marker = {
        "schema": 1,
        "kind": "linguaforge-component-staging",
        "component": component,
        "created_at": stamp,
        "owner": {"pid": os.getpid(), "token": "a" * 32},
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


def test_direct_install_writes_receipt_and_atomically_activates(tmp_path, monkeypatch):
    replacements = []
    real_replace = os.replace

    def recording_replace(source, destination):
        replacements.append((str(source), str(destination)))
        return real_replace(source, destination)

    monkeypatch.setattr(installer.os, "replace", recording_replace)
    package, packages, active = install_direct(tmp_path, "1.0.0", b"version-one")

    receipt = json.loads((package / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["component"] == "engine"
    assert receipt["version"] == "1.0.0"
    assert receipt["files"][0]["path"] == "bin/engine.exe"
    assert json.loads((active / "engine.json").read_text(encoding="utf-8")) == {
        "package": "1.0.0"
    }
    assert (
        read_active_package("engine", packages_dir=packages, active_dir=active)
        == package
    )
    assert any(destination.endswith("engine.json") for _, destination in replacements)


@pytest.mark.parametrize("source_type", ["direct", "zip", "files"])
def test_install_under_deep_root_with_windows_path_limit(
    tmp_path, monkeypatch, source_type
):
    # The final package fits MAX_PATH, but repeating its long version in the
    # staging name (plus a UUID and receipt temporary name) does not.
    packages = tmp_path / "packages"
    packages /= "p" * max(1, 170 - len(str(packages / "engine")) - 1)
    active = tmp_path / "active"
    version = "legacy-" + "a" * 64
    real_mkdir, real_open = Path.mkdir, Path.open

    def limited_mkdir(path, *args, **kwargs):
        if len(str(path.absolute())) >= 260:
            raise OSError(206, "Windows path limit exceeded", str(path))
        return real_mkdir(path, *args, **kwargs)

    def limited_open(path, *args, **kwargs):
        if len(str(path.absolute())) >= 260:
            raise OSError(206, "Windows path limit exceeded", str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", limited_mkdir)
    monkeypatch.setattr(Path, "open", limited_open)
    artifact = tmp_path / "artifact.bin"
    artifact.write_bytes(b"engine")
    kwargs = dict(packages_dir=packages, active_dir=active)
    if source_type == "files":
        package = install_component_files(
            "engine", version, [(artifact, "bin/engine.exe")], **kwargs
        )
    else:
        if source_type == "zip":
            artifact = tmp_path / "artifact.zip"
            with zipfile.ZipFile(artifact, "w") as bundle:
                bundle.writestr("bin/engine.exe", b"engine")
        package = install_component(
            "engine", version, artifact, source_type=source_type,
            direct_filename="bin/engine.exe", **kwargs
        )
    assert (package / "bin/engine.exe").read_bytes() == b"engine"
    assert read_active_package("engine", **kwargs) == package
    assert list(package.parent.iterdir()) == [package]


def test_verified_empty_package_file_is_published_and_receipted(tmp_path):
    source = tmp_path / "empty-init.py"
    source.write_bytes(b"")
    digest = hashlib.sha256(b"").hexdigest()
    package = install_component_files(
        "runtime", "1.0", [(source, "module/__init__.py", digest, 0)],
        packages_dir=tmp_path / "packages", active_dir=tmp_path / "active",
    )
    receipt = json.loads((package / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["files"] == [
        {"path": "module/__init__.py", "sha256": digest, "size": 0}
    ]
    assert read_active_package(
        "runtime", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
    ) == package


@pytest.mark.parametrize(
    ("contents", "digest"),
    [(b"unexpected", hashlib.sha256(b"").hexdigest()), (b"", "f" * 64)],
)
def test_zero_size_package_file_still_requires_exact_size_and_hash(
    tmp_path, contents, digest
):
    source = tmp_path / "empty-init.py"
    source.write_bytes(contents)
    with pytest.raises(InstallError, match="changed while copying"):
        install_component_files(
            "runtime", "1.0", [(source, "module/__init__.py", digest, 0)],
            packages_dir=tmp_path / "packages", active_dir=tmp_path / "active",
        )
    assert not (tmp_path / "active" / "runtime.json").exists()


def test_active_package_info_exposes_immutable_verified_receipt_metadata(tmp_path):
    source = tmp_path / "engine.exe"
    source.write_bytes(b"engine")
    identity = {
        "artifacts": [
            {
                "filename": "engine.exe",
                "sha256": hashlib.sha256(b"engine").hexdigest(),
                "size": 6,
                "source_type": "direct",
            }
        ],
        "nested": {"channels": ["stable", "x64"]},
    }
    package = install_component_files(
        "engine",
        "1.0.0",
        [(source, "bin/engine.exe")],
        required_files=("bin/engine.exe",),
        package_identity=identity,
        receipt_metadata={"source_kind": "official"},
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    info = read_active_package_info(
        "engine", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
    )

    assert info is not None
    assert info.package_root == package
    assert info.component_id == "engine"
    assert info.version == "1.0.0"
    assert info.source_kind is InstalledPackageOrigin.OFFICIAL
    assert info.installed_at
    assert info.package_identity == identity
    assert info.files[0].path == "bin/engine.exe"
    with pytest.raises(FrozenInstanceError):
        info.version = "2.0.0"
    with pytest.raises(TypeError):
        info.package_identity["nested"] = {}
    with pytest.raises(TypeError):
        info.package_identity["nested"]["channels"] = ()


def test_active_package_info_reads_old_receipts_without_optional_metadata(tmp_path):
    package, packages, active = install_direct(tmp_path, "1.0.0", b"old")
    receipt_path = package / "receipt.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt.pop("source_kind", None)
    receipt.pop("package_identity")
    receipt.pop("installed_at")
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

    info = read_active_package_info(
        "engine", packages_dir=packages, active_dir=active, repair=False
    )

    assert info is not None
    assert info.source_kind is InstalledPackageOrigin.UNKNOWN
    assert info.package_identity is None
    assert info.installed_at is None
    assert read_active_package(
        "engine", packages_dir=packages, active_dir=active, repair=False
    ) == info.package_root


def test_active_package_info_maps_legacy_tools_origin(tmp_path):
    source = tmp_path / "engine.exe"
    source.write_bytes(b"engine")
    install_component_files(
        "engine",
        "legacy-v1",
        [(source, "bin/engine.exe")],
        required_files=("bin/engine.exe",),
        receipt_metadata={"source_kind": "legacy-tools"},
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    info = read_active_package_info(
        "engine", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
    )

    assert info is not None
    assert info.origin is InstalledPackageOrigin.LEGACY_TOOLS


def test_health_failure_rolls_back_pointer_without_touching_old_package(tmp_path):
    old_package, packages, active = install_direct(tmp_path, "1.0.0", b"old")
    old_bytes = (old_package / "bin/engine.exe").read_bytes()

    with pytest.raises(HealthCheckError, match="rolled back"):
        install_direct(tmp_path, "2.0.0", b"new", health_check=lambda package: False)

    assert (
        read_active_package("engine", packages_dir=packages, active_dir=active)
        == old_package
    )
    assert (old_package / "bin/engine.exe").read_bytes() == old_bytes
    assert not (packages / "engine/2.0.0").exists()


def test_failure_before_publish_removes_staging_directory(tmp_path, monkeypatch):
    artifact = tmp_path / "artifact.bin"
    artifact.write_bytes(b"component")
    packages = tmp_path / "packages"
    active = tmp_path / "active"

    def fail_receipt(path, value):
        raise OSError("injected receipt failure")

    monkeypatch.setattr(installer, "_atomic_write_json", fail_receipt)
    with pytest.raises(OSError, match="injected"):
        install_component(
            "engine",
            "1.0.0",
            artifact,
            source_type="direct",
            packages_dir=packages,
            active_dir=active,
        )

    component_root = packages / "engine"
    assert component_root.is_dir()
    assert list(component_root.iterdir()) == []


def test_active_pointer_replace_failure_keeps_old_version_active(tmp_path, monkeypatch):
    old_package, packages, active = install_direct(tmp_path, "1.0.0", b"old")
    real_replace = os.replace

    def fail_active_replace(source, destination):
        if str(destination).endswith("engine.json"):
            raise OSError("injected pointer failure")
        return real_replace(source, destination)

    monkeypatch.setattr(installer.os, "replace", fail_active_replace)
    with pytest.raises(OSError, match="pointer failure"):
        install_direct(tmp_path, "2.0.0", b"new")

    assert (
        read_active_package("engine", packages_dir=packages, active_dir=active)
        == old_package
    )
    assert (packages / "engine/2.0.0").is_dir()


def test_existing_immutable_version_is_never_overwritten(tmp_path):
    package, packages, active = install_direct(tmp_path, "1.0.0", b"original")
    second_artifact = tmp_path / "replacement.bin"
    second_artifact.write_bytes(b"replacement")

    with pytest.raises(PackageExistsError):
        install_component(
            "engine",
            "1.0.0",
            second_artifact,
            source_type="direct",
            packages_dir=packages,
            active_dir=active,
        )

    assert (package / "bin/engine.exe").read_bytes() == b"original"


def test_startup_reader_repairs_corrupt_pointer_without_guessing(tmp_path):
    active_dir = tmp_path / "active"
    pointer = active_dir / "engine.json"
    pointer.parent.mkdir(parents=True)
    pointer.write_text("not-json", encoding="utf-8")

    active = read_active_package(
        "engine",
        packages_dir=tmp_path / "packages",
        active_dir=active_dir,
    )

    assert active is None
    assert not pointer.exists()


def test_zip_install_and_existing_resolver_share_managed_layout(tmp_path):
    artifact = tmp_path / "yt-dlp.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("yt-dlp.exe", b"executable")
        archive.writestr("ignored.txt", b"not installed")
    managed = tmp_path / "managed"

    package = install_component(
        "yt-dlp",
        "2026.07.1",
        artifact,
        source_type="zip",
        allowlist=("yt-dlp.exe",),
        required_files=("yt-dlp.exe",),
        packages_dir=managed / "packages",
        active_dir=managed / "active",
    )
    result = ComponentResolver(
        app_root=tmp_path / "empty-app",
        managed_root=managed,
        which=lambda _: None,
    ).resolve("yt-dlp")

    assert package == managed / "packages/yt-dlp/2026.07.1"
    assert result.source is ResolutionSource.MANAGED
    assert result.path == (package / "yt-dlp.exe").resolve()
    assert not (package / "ignored.txt").exists()


def test_zip_install_keeps_its_ownership_marker_through_receipt_creation(
    tmp_path, monkeypatch
):
    artifact = tmp_path / "engine.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("engine.exe", b"executable")
    phases = []
    real_extract = installer._extract_validated_members
    real_receipt_files = installer._receipt_files
    real_write_json = installer._atomic_write_json

    def check_marker(staging, phase):
        assert (Path(staging) / installer.STAGING_MARKER_FILENAME).is_file()
        phases.append(phase)

    def recording_extract(bundle, destination, **kwargs):
        check_marker(destination, "extract")
        return real_extract(bundle, destination, **kwargs)

    def recording_receipt_files(staging):
        check_marker(staging, "receipt_files")
        return real_receipt_files(staging)

    def recording_write_json(path, value):
        if Path(path).name == installer.RECEIPT_FILENAME:
            check_marker(Path(path).parent, "receipt_write")
        return real_write_json(path, value)

    monkeypatch.setattr(installer, "_extract_validated_members", recording_extract)
    monkeypatch.setattr(installer, "_receipt_files", recording_receipt_files)
    monkeypatch.setattr(installer, "_atomic_write_json", recording_write_json)

    package = install_component(
        "engine",
        "zip-v1",
        artifact,
        source_type="zip",
        allowlist=("engine.exe",),
        required_files=("engine.exe",),
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    assert phases == ["extract", "receipt_files", "receipt_write"]
    assert not (package / installer.STAGING_MARKER_FILENAME).exists()


@pytest.mark.parametrize("public_helper", ["extract_zip_members", "safe_extract_zip"])
def test_public_zip_helpers_reject_nonempty_staging_marker_directory(
    tmp_path, public_helper
):
    artifact = tmp_path / "engine.zip"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("engine.exe", b"executable")
    destination = tmp_path / "nonempty"
    destination.mkdir()
    marker = destination / installer.STAGING_MARKER_FILENAME
    marker.write_text("not a public extraction destination", encoding="utf-8")

    with pytest.raises(InstallError, match="destination must be absent or empty"):
        getattr(installer, public_helper)(
            artifact,
            destination,
            allowlist=("engine.exe",),
            required_files=("engine.exe",),
        )

    assert marker.is_file()


def test_component_ids_are_encoded_consistently_with_resolver(tmp_path):
    artifact = tmp_path / "model.bin"
    artifact.write_bytes(b"model")
    managed = tmp_path / "managed"

    package = install_component(
        "whisper-model:large-v3-turbo",
        "1.0",
        artifact,
        source_type="direct",
        direct_filename="large-v3-turbo.bin",
        packages_dir=managed / "packages",
        active_dir=managed / "active",
    )

    assert package.parent.name == "whisper-model%3Alarge-v3-turbo"
    assert (managed / "active/whisper-model%3Alarge-v3-turbo.json").is_file()


def test_installing_one_whisper_model_keeps_other_model_active(tmp_path):
    turbo_artifact = tmp_path / "turbo.bin"
    base_artifact = tmp_path / "base-source.bin"
    turbo_artifact.write_bytes(b"turbo")
    base_artifact.write_bytes(b"base")
    managed = tmp_path / "managed"

    turbo_package = install_component(
        "whisper-model:large-v3-turbo",
        "turbo-v1",
        turbo_artifact,
        source_type="direct",
        direct_filename="large-v3-turbo.bin",
        packages_dir=managed / "packages",
        active_dir=managed / "active",
    )
    base_package = install_component(
        "whisper-model:base",
        "base-v1",
        base_artifact,
        source_type="direct",
        direct_filename="base.bin",
        packages_dir=managed / "packages",
        active_dir=managed / "active",
    )

    resolver = ComponentResolver(
        app_root=tmp_path / "empty-app", managed_root=managed, which=lambda _: None
    )
    assert (
        resolver.resolve("whisper-model:large-v3-turbo").path
        == (turbo_package / "large-v3-turbo.bin").resolve()
    )
    assert (
        resolver.resolve("whisper-model:base").path
        == (base_package / "base.bin").resolve()
    )
    assert len(list((managed / "active").glob("whisper-model%3A*.json"))) == 2


def test_active_receipt_accepts_same_size_changes_without_hashing(tmp_path, monkeypatch):
    package, packages, active = install_direct(tmp_path, "1.0.0", b"original")
    (package / "bin/engine.exe").write_bytes(b"tampered")
    monkeypatch.setattr(
        installer, "_hash_file",
        lambda *_args, **_kwargs: pytest.fail("Daily component checks must not hash payloads"),
    )
    assert read_active_package(
        "engine", packages_dir=packages, active_dir=active, repair=False
    ) == package


def test_active_receipt_rejects_changed_file_size(tmp_path):
    package, packages, active = install_direct(tmp_path, "1.0.0", b"original")
    (package / "bin/engine.exe").write_bytes(b"truncated")

    with pytest.raises(ActivePointerError):
        read_active_package(
            "engine", packages_dir=packages, active_dir=active, repair=False
        )


def test_reinstallation_still_checks_existing_payload_hashes(tmp_path):
    package, _packages, _active = install_direct(tmp_path, "1.0.0", b"original")
    (package / "bin/engine.exe").write_bytes(b"tampered")
    with pytest.raises(PackageExistsError):
        install_direct(tmp_path, "1.0.0", b"original")


def test_receipt_rejects_unrecorded_package_files(tmp_path):
    package, packages, active = install_direct(tmp_path, "1.0.0", b"original")
    (package / "extra.dll").write_bytes(b"unexpected")

    with pytest.raises(ActivePointerError):
        read_active_package(
            "engine", packages_dir=packages, active_dir=active, repair=False
        )


def test_matching_existing_package_is_reactivated_and_health_checked(tmp_path):
    package, packages, active = install_direct(tmp_path, "1.0.0", b"one")
    install_direct(tmp_path, "2.0.0", b"two")
    checked = []

    reactivated, _, _ = install_direct(
        tmp_path,
        "1.0.0",
        b"one",
        health_check=lambda path: checked.append(path) or True,
    )

    assert reactivated == package
    assert checked == [package]
    assert (
        read_active_package("engine", packages_dir=packages, active_dir=active)
        == package
    )


def test_health_failure_removes_new_package_so_same_version_can_retry(tmp_path):
    with pytest.raises(HealthCheckError):
        install_direct(
            tmp_path, "1.0.0", b"component", health_check=lambda _path: False
        )

    package, packages, active = install_direct(
        tmp_path, "1.0.0", b"component", health_check=lambda _path: True
    )

    assert package.is_dir()
    assert (
        read_active_package("engine", packages_dir=packages, active_dir=active)
        == package
    )


def test_direct_install_checks_candidate_identity_from_open_source_handle(tmp_path):
    source = tmp_path / "artifact.bin"
    source.write_bytes(b"evil")
    expected = hashlib.sha256(b"good").hexdigest()

    with pytest.raises(InstallError, match="changed"):
        install_component_files(
            "engine",
            "1.0.0",
            [(source, "engine.exe", expected, 4)],
            required_files=("engine.exe",),
            packages_dir=tmp_path / "packages",
            active_dir=tmp_path / "active",
        )

    assert not (tmp_path / "active/engine.json").exists()


# ---------------------------------------------------------------------------
# 回滚本身失败（批次 5 / E-6）
# ---------------------------------------------------------------------------
def test_pointer_rollback_failure_clears_the_pointer_instead_of_keeping_the_bad_one(
    tmp_path, monkeypatch
):
    """回滚写失败时，指针绝不能停在健康检查已失败的包上。

    `_atomic_write_bytes` 是「先写临时文件再 os.replace」，写失败则 replace 根本不执行，
    指针原样停在新版本；而 `read_active_package()` 只校验 receipt（receipt 完好，
    失败的只是健康检查），于是 resolver 会把坏包当 active 交给应用去跑一个已知跑不起来的
    exe。上一个好版本还在盘上却不再被指向。退一步删掉指针：无指针 = missing。
    """
    old_package, packages, active = install_direct(tmp_path, "1.0.0", b"old")
    pointer = active / "engine.json"

    monkeypatch.setattr(
        installer,
        "_atomic_write_bytes",
        fail_pointer_rollback_only(pointer, "1.0.0"),
    )
    with pytest.raises(HealthCheckError, match="cleared instead"):
        install_direct(tmp_path, "2.0.0", b"new", health_check=lambda package: False)

    assert not pointer.exists()
    assert (
        read_active_package("engine", packages_dir=packages, active_dir=active) is None
    )
    # 健康检查失败的包必须照旧被清除，清理不能挂在「回滚成功」这个前提上。
    assert not (packages / "engine/2.0.0").exists()
    # 上一个好版本仍然完好地留在盘上，重装即可恢复指向。
    assert (old_package / "bin/engine.exe").read_bytes() == b"old"


def test_pointer_rollback_and_clear_both_failing_still_removes_the_failed_package(
    tmp_path, monkeypatch
):
    """连指针都删不掉时仍要报原来的错，但失败包不能留在盘上被当成 active。"""
    _old_package, packages, active = install_direct(tmp_path, "1.0.0", b"old")
    pointer = active / "engine.json"
    real_unlink = installer.Path.unlink

    def fail_pointer_unlink(self, *args, **kwargs):
        if self == pointer:
            raise OSError("injected unlink failure")
        return real_unlink(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(
            installer,
            "_atomic_write_bytes",
            fail_pointer_rollback_only(pointer, "1.0.0"),
        )
        patch.setattr(installer.Path, "unlink", fail_pointer_unlink)
        with pytest.raises(HealthCheckError, match="could not be rolled back"):
            install_direct(tmp_path, "2.0.0", b"new", health_check=lambda package: False)

    assert not (packages / "engine/2.0.0").exists()
    # 指针还指着一个已经不存在的包：resolver 只会得到「无法解析」，而不是一个坏包。
    assert pointer.exists()
    with pytest.raises(ActivePointerError):
        read_active_package(
            "engine", packages_dir=packages, active_dir=active, repair=False
        )


def test_resolver_never_sees_a_health_check_failed_package_as_active(
    tmp_path, monkeypatch
):
    """端到端对照：回滚写失败后，resolver 必须解析不到任何东西。"""

    old_package, packages, active = install_direct(tmp_path, "1.0.0", b"old")
    resolver = ComponentResolver(
        app_root=tmp_path / "app",
        managed_root=tmp_path,
        catalog={"engine": ENGINE_SPEC},
        which=lambda _: None,
    )
    assert resolver.resolve("engine").source is ResolutionSource.MANAGED

    monkeypatch.setattr(
        installer,
        "_atomic_write_bytes",
        fail_pointer_rollback_only(active / "engine.json", "1.0.0"),
    )
    with pytest.raises(HealthCheckError):
        install_direct(tmp_path, "2.0.0", b"new", health_check=lambda package: False)

    result = resolver.resolve("engine")
    assert result.source is ResolutionSource.MISSING
    assert result.path is None
    assert (old_package / "bin/engine.exe").is_file()


def test_superseded_packages_are_pruned_so_only_active_remains(tmp_path):
    """成功激活后不留下旧包；健康检查失败仍会先回滚到原 active。"""

    install_direct(tmp_path, "1.0.0", b"one")
    install_direct(tmp_path, "2.0.0", b"two")
    package_three, packages, active = install_direct(tmp_path, "3.0.0", b"three")

    component_root = packages / "engine"
    assert sorted(entry.name for entry in component_root.iterdir()) == ["3.0.0"]
    assert (
        read_active_package("engine", packages_dir=packages, active_dir=active)
        == package_three
    )
    assert (package_three / "bin/engine.exe").read_bytes() == b"three"


def test_corrupt_pointer_activation_without_health_check_preserves_fallback_history(
    tmp_path,
):
    """A damaged pointer prevents pruning the surviving history during repair."""

    install_direct(tmp_path, "1.0.0", b"one")
    install_direct(tmp_path, "2.0.0", b"two")
    pointer = tmp_path / "active/engine.json"
    pointer.write_text("not-json", encoding="utf-8")

    package_three, packages, active = install_direct(tmp_path, "3.0.0", b"three")

    assert sorted(entry.name for entry in (packages / "engine").iterdir()) == [
        "2.0.0",
        "3.0.0",
    ]
    assert (
        read_active_package("engine", packages_dir=packages, active_dir=active)
        == package_three
    )


def test_pruning_never_touches_a_package_that_failed_activation(tmp_path):
    """失败包被清掉，旧 active 保持完整，已退役版本不会被保留作回滚位。"""

    install_direct(tmp_path, "1.0.0", b"one")
    old_package, packages, active = install_direct(tmp_path, "2.0.0", b"two")

    with pytest.raises(HealthCheckError, match="rolled back"):
        install_direct(tmp_path, "3.0.0", b"three", health_check=lambda package: False)

    assert (
        read_active_package("engine", packages_dir=packages, active_dir=active)
        == old_package
    )
    assert (old_package / "bin/engine.exe").read_bytes() == b"two"
    assert not (packages / "engine/1.0.0").exists()
    assert not (packages / "engine/3.0.0").exists()


def test_reactivating_the_current_package_does_not_delete_the_active_package(
    tmp_path,
):
    package, packages, active = install_direct(tmp_path, "1.0.0", b"one")

    with pytest.raises(HealthCheckError, match="rolled back"):
        install_direct(
            tmp_path,
            "1.0.0",
            b"one",
            health_check=lambda _path: False,
        )

    assert package.is_dir()
    assert read_active_package("engine", packages_dir=packages, active_dir=active) == package


def test_existing_package_health_failure_with_damaged_pointer_keeps_the_package(
    tmp_path,
):
    package, packages, active = install_direct(tmp_path, "1.0.0", b"one")
    pointer = active / "engine.json"
    pointer.write_text("not-json", encoding="utf-8")

    with pytest.raises(HealthCheckError, match="rolled back"):
        install_direct(
            tmp_path,
            "1.0.0",
            b"one",
            health_check=lambda _path: False,
        )

    assert package.is_dir()
    assert not pointer.exists()


def test_staging_marker_survives_receipt_hash_failure_and_is_reclaimed(
    tmp_path, monkeypatch
):
    packages = tmp_path / "packages"
    active = tmp_path / "active"
    artifact = tmp_path / "artifact.bin"
    artifact.write_bytes(b"component")
    real_hash = installer._hash_file
    real_rmtree = installer.shutil.rmtree

    def fail_hashing_staged_file(path, **kwargs):
        target = Path(path)
        staging = next(
            (
                parent
                for parent in target.parents
                if (parent / installer.STAGING_MARKER_FILENAME).is_file()
            ),
            None,
        )
        if staging is not None:
            raise OSError("interrupted while hashing staged files")
        return real_hash(path, **kwargs)

    def preserve_staging(path, *args, **kwargs):
        if Path(path).name.startswith(".i-"):
            return
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(installer, "_hash_file", fail_hashing_staged_file)
    monkeypatch.setattr(installer.shutil, "rmtree", preserve_staging)
    with pytest.raises(OSError, match="interrupted while hashing"):
        install_component(
            "engine",
            "1.0.0",
            artifact,
            source_type="direct",
            direct_filename="bin/engine.exe",
            required_files=("bin/engine.exe",),
            packages_dir=packages,
            active_dir=active,
        )

    staging = next((packages / "engine").glob(".i-*"))
    marker_path = staging / installer.STAGING_MARKER_FILENAME
    assert marker_path.is_file()

    monkeypatch.setattr(installer, "_hash_file", real_hash)
    monkeypatch.setattr(installer.shutil, "rmtree", real_rmtree)
    receipt_files = installer._receipt_files(staging)
    assert {item["path"] for item in receipt_files} == {"bin/engine.exe"}

    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    stamp = time.time() - 48 * 3600
    marker["created_at"] = stamp
    marker_path.write_text(json.dumps(marker), encoding="utf-8")
    os.utime(marker_path, (stamp, stamp))
    os.utime(staging, (stamp, stamp))

    removed = installer.maintain_component_packages(
        packages_dir=packages,
        active_dir=active,
        component_ids=("engine",),
        lock_timeout_seconds=1,
    )

    assert removed == (staging,)
    assert not staging.exists()


def test_startup_package_cleanup_removes_only_old_marked_staging(tmp_path):
    _package, packages, active = install_direct(tmp_path, "1.0.0", b"one")
    component_root = packages / "engine"
    old = marked_staging(component_root, "engine", "2.0.0")
    fresh = marked_staging(
        component_root, "engine", "3.0.0", age_seconds=60
    )
    unknown = component_root / ".i-unrecognized"
    unknown.mkdir()
    (unknown / "keep.txt").write_text("unknown", encoding="utf-8")
    os.utime(unknown, (time.time() - 48 * 3600,) * 2)

    removed = installer.maintain_component_packages(
        packages_dir=packages,
        active_dir=active,
        component_ids=("engine",),
        lock_timeout_seconds=1,
    )

    assert removed == (old,)
    assert not old.exists()
    assert fresh.is_dir()
    assert unknown.is_dir()


def test_startup_package_cleanup_requires_a_valid_pointer_and_receipt(tmp_path):
    package, packages, active = install_direct(tmp_path, "1.0.0", b"one")
    component_root = packages / "engine"
    old_package = component_root / "0.9.0"
    shutil.copytree(package, old_package)
    receipt_path = old_package / installer.RECEIPT_FILENAME
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["version"] = "0.9.0"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    unknown_package = component_root / "manual-copy"
    unknown_package.mkdir()
    (unknown_package / "keep.txt").write_text("user data", encoding="utf-8")
    unknown_file = component_root / "notes.txt"
    unknown_file.write_text("leave alone", encoding="utf-8")

    pointer = active / "engine.json"
    pointer.write_text("not-json", encoding="utf-8")
    removed = installer.maintain_component_packages(
        packages_dir=packages,
        active_dir=active,
        component_ids=("engine",),
        lock_timeout_seconds=1,
    )

    assert removed == ()
    assert package.is_dir()
    assert old_package.is_dir()
    assert unknown_package.is_dir()
    assert unknown_file.is_file()
    assert pointer.read_text(encoding="utf-8") == "not-json"


def test_startup_package_cleanup_prunes_valid_old_packages_and_preserves_unknown(
    tmp_path,
):
    package, packages, active = install_direct(tmp_path, "1.0.0", b"one")
    component_root = packages / "engine"
    old_package = component_root / "0.9.0"
    shutil.copytree(package, old_package)
    receipt_path = old_package / installer.RECEIPT_FILENAME
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["version"] = "0.9.0"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    unknown_package = component_root / "manual-copy"
    unknown_package.mkdir()
    (unknown_package / "keep.txt").write_text("user data", encoding="utf-8")
    unknown_file = component_root / "notes.txt"
    unknown_file.write_text("leave alone", encoding="utf-8")

    removed = installer.maintain_component_packages(
        packages_dir=packages,
        active_dir=active,
        component_ids=("engine",),
        lock_timeout_seconds=1,
    )

    assert removed == (old_package,)
    assert package.is_dir()
    assert not old_package.exists()
    assert unknown_package.is_dir()
    assert unknown_file.is_file()


def test_markerless_complete_staging_is_reclaimed_after_marker_unlink_crash(
    tmp_path,
):
    package, packages, active = install_direct(tmp_path, "1.0.0", b"one")
    staging = packages / "engine" / ".i-ready-but-not-published"
    shutil.copytree(package, staging)
    old_stamp = time.time() - 48 * 3600
    os.utime(staging, (old_stamp, old_stamp))

    removed = installer.maintain_component_packages(
        packages_dir=packages,
        active_dir=active,
        component_ids=("engine",),
        lock_timeout_seconds=1,
    )

    assert removed == (staging,)
    assert not staging.exists()
    assert package.is_dir()


def test_markerless_staging_with_user_file_is_preserved(tmp_path):
    package, packages, active = install_direct(tmp_path, "1.0.0", b"one")
    staging = packages / "engine" / ".i-user-content"
    shutil.copytree(package, staging)
    user_file = staging / "notes.txt"
    user_file.write_text("keep this", encoding="utf-8")
    old_stamp = time.time() - 48 * 3600
    os.utime(staging, (old_stamp, old_stamp))

    removed = installer.maintain_component_packages(
        packages_dir=packages,
        active_dir=active,
        component_ids=("engine",),
        lock_timeout_seconds=1,
    )

    assert removed == ()
    assert user_file.read_text(encoding="utf-8") == "keep this"


def test_superseded_receipt_package_with_extra_user_file_is_preserved(tmp_path):
    active_package, packages, active = install_direct(tmp_path, "2.0.0", b"two")
    old_package = copy_receipted_package_as(
        active_package, packages / "engine", "0.9.0"
    )
    user_file = old_package / "user-notes.txt"
    user_file.write_text("do not remove", encoding="utf-8")

    removed = installer.maintain_component_packages(
        packages_dir=packages,
        active_dir=active,
        component_ids=("engine",),
        lock_timeout_seconds=1,
    )

    assert removed == ()
    assert user_file.read_text(encoding="utf-8") == "do not remove"


def test_superseded_receipt_package_with_extra_empty_directory_is_preserved(
    tmp_path,
):
    active_package, packages, active = install_direct(tmp_path, "2.0.0", b"two")
    old_package = copy_receipted_package_as(
        active_package, packages / "engine", "0.9.0"
    )
    user_directory = old_package / "user-created-empty-directory"
    user_directory.mkdir()

    removed = installer.maintain_component_packages(
        packages_dir=packages,
        active_dir=active,
        component_ids=("engine",),
        lock_timeout_seconds=1,
    )

    assert removed == ()
    assert user_directory.is_dir()


@pytest.mark.parametrize("link_kind", ["file", "directory"])
def test_superseded_receipt_package_with_reparse_point_is_preserved(
    tmp_path, link_kind, monkeypatch
):
    active_package, packages, active = install_direct(tmp_path, "2.0.0", b"two")
    old_package = copy_receipted_package_as(
        active_package, packages / "engine", "0.9.0"
    )
    if link_kind == "file":
        target = tmp_path / "outside.txt"
        target.write_text("outside", encoding="utf-8")
        link = old_package / "user-link.txt"
        is_directory = False
    else:
        target = tmp_path / "outside-directory"
        target.mkdir()
        link = old_package / "user-link-directory"
        is_directory = True
    try:
        link.symlink_to(target, target_is_directory=is_directory)
    except OSError:
        # Windows may deny user-mode symlink creation. Represent the same
        # reparse attribute at this isolated test entry so the cleanup guard is
        # still exercised without requiring machine-wide Developer Mode.
        if is_directory:
            link.mkdir()
        else:
            link.write_text("simulated reparse file", encoding="utf-8")
        link_stat = link.lstat()
        identity = (link_stat.st_dev, link_stat.st_ino, link_stat.st_size)
        real_is_reparse = installer._is_reparse_stat

        def is_reparse(value):
            return (
                (value.st_dev, value.st_ino, value.st_size) == identity
                or real_is_reparse(value)
            )

        monkeypatch.setattr(installer, "_is_reparse_stat", is_reparse)

    removed = installer.maintain_component_packages(
        packages_dir=packages,
        active_dir=active,
        component_ids=("engine",),
        lock_timeout_seconds=1,
    )

    assert removed == ()
    assert old_package.is_dir()
    assert link.exists()


def test_package_maintenance_skips_cleanup_when_publish_lock_is_busy(
    tmp_path, monkeypatch
):
    _package, packages, active = install_direct(tmp_path, "1.0.0", b"one")
    staging = marked_staging(packages / "engine", "engine", "2.0.0")

    class BusyLock:
        def acquire(self, *, timeout=None):
            raise LockTimeout("busy")

        def release(self):
            raise AssertionError("a lock that was not acquired must not be released")

    monkeypatch.setattr(installer, "_publish_lock", lambda *_args: BusyLock())
    removed = installer.maintain_component_packages(
        packages_dir=packages,
        active_dir=active,
        component_ids=("engine",),
        lock_timeout_seconds=0.01,
    )

    assert removed == ()
    assert staging.is_dir()
    assert (packages / "engine" / "1.0.0").is_dir()


def test_package_maintenance_skips_active_package_hashing_when_no_old_candidate_exists(
    tmp_path, monkeypatch
):
    package, packages, active = install_direct(tmp_path, "1.0.0", b"one")
    unknown = packages / "engine" / "unmanaged-data"
    unknown.mkdir()
    (unknown / "keep.txt").write_text("leave alone", encoding="utf-8")

    def unexpected_hash(*_args, **_kwargs):
        raise AssertionError(
            "active receipt should not be hashed without an old package"
        )

    monkeypatch.setattr(installer, "_hash_file", unexpected_hash)
    removed = installer.maintain_component_packages(
        packages_dir=packages,
        active_dir=active,
        component_ids=("engine",),
        lock_timeout_seconds=1,
    )

    assert removed == ()
    assert package.is_dir()
    assert unknown.is_dir()


def test_prune_failure_never_breaks_a_committed_activation(
    tmp_path, monkeypatch, caplog
):
    """清理失败只记日志：激活已经提交，回收不得改变安装结果。"""

    install_direct(tmp_path, "1.0.0", b"one")
    install_direct(tmp_path, "2.0.0", b"two")

    def refuse(path, *args, **kwargs):
        raise OSError("injected prune failure")

    monkeypatch.setattr(installer, "_remove_owned_directory", refuse)
    with caplog.at_level("WARNING", logger=installer.__name__):
        package_three, packages, active = install_direct(
            tmp_path, "3.0.0", b"three"
        )

    assert (
        read_active_package("engine", packages_dir=packages, active_dir=active)
        == package_three
    )
    assert (packages / "engine/2.0.0").is_dir()
    assert not (packages / "engine/1.0.0").exists()
    assert "Could not remove superseded component package" in caplog.text


@pytest.mark.parametrize("remaining_state", ["unchanged", "same-size", "wrong-size", "user-file", "unmarked"])
def test_partial_package_removal_retries_only_receipted_remaining_files(
    tmp_path, monkeypatch, remaining_state
):
    source_a = tmp_path / "old-a.bin"
    source_z = tmp_path / "old-z.bin"
    source_a.write_bytes(b"old engine")
    source_z.write_bytes(b"old runtime")
    packages = tmp_path / "packages"
    active = tmp_path / "active"
    old = install_component_files(
        "engine", "1.0.0",
        [(source_a, "bin/engine.exe"), (source_z, "runtime.dll")],
        packages_dir=packages, active_dir=active,
    )
    original_unlink = Path.unlink

    def locked_runtime(path, *args, **kwargs):
        if path == old / "runtime.dll":
            raise PermissionError("old runtime is still in use")
        return original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", locked_runtime)
        current, _, _ = install_direct(tmp_path, "2.0.0", b"current")

    assert not (old / "bin/engine.exe").exists()
    assert (old / "runtime.dll").read_bytes() == b"old runtime"
    receipt_path = old / installer.RECEIPT_FILENAME
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt[installer._REMOVAL_RECEIPT_KEY] == installer._REMOVAL_RECEIPT_MARKER
    if remaining_state == "same-size":
        (old / "runtime.dll").write_bytes(b"bad runtime")
    elif remaining_state == "wrong-size":
        (old / "runtime.dll").write_bytes(b"bad")
    elif remaining_state == "user-file":
        (old / "notes.txt").write_text("keep my notes", encoding="utf-8")
    elif remaining_state == "unmarked":
        receipt.pop(installer._REMOVAL_RECEIPT_KEY)
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

    removed = installer.maintain_component_packages(
        packages_dir=packages, active_dir=active, component_ids=("engine",),
    )

    assert read_active_package("engine", packages_dir=packages, active_dir=active) == current
    if remaining_state in {"unchanged", "same-size"}:
        assert removed == (old,)
        assert not old.exists()
    else:
        assert removed == ()
        assert receipt_path.is_file()
        assert (old / "runtime.dll").is_file()
        if remaining_state == "user-file":
            assert (old / "notes.txt").read_text(encoding="utf-8") == "keep my notes"


def test_partial_staging_removal_keeps_ownership_marker_for_retry(tmp_path, monkeypatch):
    _package, packages, active = install_direct(tmp_path, "1.0.0", b"one")
    staging = marked_staging(packages / "engine", "engine", "2.0.0")
    (staging / "a.part").write_bytes(b"first")
    (staging / "z.part").write_bytes(b"second")
    # Creating payloads refreshes the directory mtime. Keep this fixture
    # explicitly expired instead of depending on filesystem/wall-clock skew.
    expired_stamp = time.time() - 48 * 3600
    os.utime(staging, (expired_stamp, expired_stamp))
    original_unlink = Path.unlink

    def locked_payload(path, *args, **kwargs):
        if path == staging / "z.part":
            raise PermissionError("staging payload is locked")
        return original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", locked_payload)
        removed = installer.maintain_component_packages(
            packages_dir=packages, active_dir=active, component_ids=("engine",),
            staging_max_age_seconds=0,
        )
    assert removed == ()
    assert not (staging / "a.part").exists()
    assert (staging / "z.part").is_file()
    assert (staging / installer.STAGING_MARKER_FILENAME).is_file()

    # Partial removal refreshes the mtime again; simulate the next aged sweep.
    os.utime(staging, (expired_stamp, expired_stamp))
    removed = installer.maintain_component_packages(
        packages_dir=packages, active_dir=active, component_ids=("engine",),
        staging_max_age_seconds=0,
    )
    assert removed == (staging,)
    assert not staging.exists()


def _publish_holding_the_lock(tmp_path, entered, release):
    """Publish one package in a child process and stall inside the commit region."""

    from subforge_app.components.installer import install_component

    artifact = tmp_path / "child-artifact.bin"
    artifact.write_bytes(b"child")

    def health_check(_package):
        entered.set()
        release.wait(10)
        return True

    install_component(
        "engine",
        "9.9.9",
        artifact,
        source_type="direct",
        direct_filename="bin/engine.exe",
        required_files=("bin/engine.exe",),
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        health_check=health_check,
    )


@pytest.mark.serial
def test_publishing_one_component_excludes_another_process_until_prune_finishes(
    tmp_path,
):
    """N-17：发布/激活/prune 必须在一把跨进程锁里。

    只有进程内锁时，两个共享同一组件库的进程会各自按自己看到的「上一个版本」
    prune，最终指针指向一个已被对方删掉的目录。
    """

    context = multiprocessing.get_context("spawn")
    entered = context.Event()
    release = context.Event()
    child = context.Process(
        target=_publish_holding_the_lock, args=(tmp_path, entered, release)
    )
    lock = installer._publish_lock("engine", tmp_path / "packages")
    try:
        child.start()
        assert entered.wait(10)

        with pytest.raises(LockTimeout):
            lock.acquire(timeout=0.3)

        release.set()
        child.join(10)
        assert child.exitcode == 0
        lock.acquire(timeout=5)
        lock.release()
    finally:
        release.set()
        child.join(10)
        if child.is_alive():
            child.terminate()

    assert read_active_package(
        "engine", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
    ) == (tmp_path / "packages" / "engine" / "9.9.9")


def test_the_publish_lock_file_is_never_mistaken_for_a_package(tmp_path):
    """锁文件不能落在包目录里：prune 和 receipt 校验都不该看见它。"""

    package, packages, _active = install_direct(tmp_path, "1.0.0", b"one")

    lock_path = installer._publish_lock("engine", packages).lock_path

    assert lock_path.is_file()
    assert packages not in package.parents or lock_path.parent == packages / ".locks"
    assert not any(
        item.name.endswith(".lock") for item in (packages / "engine").iterdir()
    )
