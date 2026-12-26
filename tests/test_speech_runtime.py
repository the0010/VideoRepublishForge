from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path, PureWindowsPath
from types import MappingProxyType, SimpleNamespace
from urllib.parse import quote

import pytest
from PyQt5.QtWidgets import QWidget

from gui.pages import components_settings_page as page_module
from gui.pages.components_settings_page import ComponentsSettingsPage
from subforge_app.components import (
    ArtifactCandidate,
    ComponentCandidate,
    ComponentService,
    LicenseInfo,
    OperationPhase,
    SourceKind,
)
from subforge_app.components import service as service_module
from subforge_app.components.installer import InstallError, install_component_files
from subforge_app.components.package_leases import acquire_package_lease
from subforge_app.components.providers import OfficialSourceProvider, ProviderResponseError
from subforge_app.components.transfer import DownloadCancelled
from subforge_app.components.runtime_catalog import (
    RUNTIME_PROFILES,
    RuntimeCatalogError,
    RuntimeProfile,
    RuntimeWheel,
    _validate_url,
    _wheel_tags_compatible,
    get_runtime_profile,
    load_runtime_catalog,
    runtime_download_links,
)
from subforge_app.speech import runtime as runtime_module


def test_frozen_profiles_pin_every_compatible_wheel_and_remain_isolated():
    assert set(RUNTIME_PROFILES) == {
        "qwen-transformers-4.57.6",
    }
    qwen = RUNTIME_PROFILES["qwen-transformers-4.57.6"]
    assert len(qwen.files) == 51
    assert qwen.component_id == "speech-runtime:qwen-transformers-4.57.6"
    assert qwen.torch == "2.9.1+cu128"
    assert qwen.transformers == "4.57.6"
    assert qwen.version == qwen.lock_digest[:16]
    assert hashlib.sha256(qwen.raw_profile_json.encode("utf-8")).hexdigest() == qwen.lock_digest
    assert next(
        item["official_code_commit"]
        for item in qwen.raw_profile["files"]
        if item["name"] == "qwen-asr"
    ) == "7c6daf77a2421100f5fb066495372c00129d39ff"
    requirements_root = Path(__file__).resolve().parents[1] / "resources" / "speech"
    for profile, filename in (
        (qwen, "requirements-qwen.txt"),
    ):
        lines = (requirements_root / filename).read_text(encoding="utf-8").splitlines()
        assert "--require-hashes" in lines
        assert "--no-index" in lines
        for wheel in profile.files:
            assert any(
                wheel.url in line and f"--hash=sha256:{wheel.sha256}" in line
                for line in lines
            )
    for profile in (qwen,):
        assert len(profile.raw_profile["files"]) == len(profile.files)
        assert all(len(wheel.sha256) == 64 and wheel.size > 0 for wheel in profile.files)
        assert all(wheel.url.startswith("https://") and wheel.filename.endswith(".whl") for wheel in profile.files)
        assert all(isinstance(wheel.license, str) and wheel.license.strip() for wheel in profile.files)
    assert {name for name, _url in runtime_download_links(qwen.profile_id)} == {
        wheel.filename for wheel in qwen.files
    }


def test_runtime_catalog_rejects_unknown_hosts_and_incompatible_wheel_tags(tmp_path):
    with pytest.raises(RuntimeCatalogError, match="official allowlist"):
        _validate_url("https://evil.example/x.whl", "x.whl")
    torch_filename = "torch-2.9.1+cu128-cp312-cp312-win_amd64.whl"
    torch_url = (
        "https://download-r2.pytorch.org/whl/cu128/"
        "torch-2.9.1%2Bcu128-cp312-cp312-win_amd64.whl"
    )
    assert _validate_url(torch_url, torch_filename) == torch_url
    with pytest.raises(RuntimeCatalogError, match="official allowlist"):
        _validate_url(
            torch_url.replace(
                "download-r2.pytorch.org", "download-r2.pytorch.org.evil.example"
            ),
            torch_filename,
        )
    assert _wheel_tags_compatible("numpy-2.0-cp312-cp312-win_amd64.whl", "cp312", "win_amd64")
    assert _wheel_tags_compatible("safetensors-1.0-cp310-abi3-win_amd64.whl", "cp312", "win_amd64")
    assert not _wheel_tags_compatible("future-1.0-cp313-abi3-win_amd64.whl", "cp312", "win_amd64")
    assert _wheel_tags_compatible("wheel-1.0-py3-none-any.whl", "cp312", "win_amd64")
    assert not _wheel_tags_compatible("bad-1.0-cp311-cp311-win_amd64.whl", "cp312", "win_amd64")
    with pytest.raises(KeyError):
        get_runtime_profile("unknown-runtime")

    lock_path = Path(__file__).resolve().parents[1] / "resources" / "speech" / "runtimes.lock.json"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["profiles"][0]["files"][0]["url"] = "https://evil.example/a.whl"
    mutated = tmp_path / "runtimes.lock.json"
    mutated.write_text(json.dumps(lock), encoding="utf-8")
    with pytest.raises(RuntimeCatalogError, match="checksum"):
        load_runtime_catalog(mutated)

    source_lock = Path(__file__).resolve().parents[1] / "resources" / "speech" / "runtimes.lock.json"
    normalized = source_lock.read_bytes().replace(b"\r\n", b"\n")
    lf_path = tmp_path / "runtime-lf.json"
    crlf_path = tmp_path / "runtime-crlf.json"
    lf_path.write_bytes(normalized)
    crlf_path.write_bytes(normalized.replace(b"\n", b"\r\n"))
    assert load_runtime_catalog(lf_path) == load_runtime_catalog(crlf_path)


def _runtime_marker(profile):
    return {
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
                "filename": wheel.filename,
                "sha256": wheel.sha256,
                "size": wheel.size,
                "source_type": "direct",
            }
            for wheel in profile.files
        ],
    }


def _write_minimal_runtime_tree(root: Path, profile, *, marker=None):
    root.mkdir(parents=True)
    marker = _runtime_marker(profile) if marker is None else marker
    (root / "runtime-profile.json").write_text(
        json.dumps(marker, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    files = {
        "torch/__init__.py": b"__version__ = '2.9.1+cu128'\n",
        "transformers/__init__.py": b"__version__ = '4.57.6'\n",
        "torch/LICENSE": b"PyTorch license fixture\n",
    }
    if profile.profile_id.startswith("qwen-"):
        files["qwen_asr/__init__.py"] = b"class Qwen3ASRModel: pass\n"
    for relative, contents in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
    return files


def test_runtime_staging_requires_exact_marker_and_required_modules(tmp_path):
    profile = RUNTIME_PROFILES["qwen-transformers-4.57.6"]
    root = tmp_path / "stage"
    _write_minimal_runtime_tree(root, profile)
    assert runtime_module.validate_runtime_staging(profile.profile_id, root) == root

    bad = tmp_path / "bad-marker"
    marker = _runtime_marker(profile)
    marker["lock_digest"] = "0" * 64
    _write_minimal_runtime_tree(bad, profile, marker=marker)
    with pytest.raises(runtime_module.SpeechRuntimeError, match="marker"):
        runtime_module.validate_runtime_staging(profile.profile_id, bad)

    missing = tmp_path / "missing-module"
    _write_minimal_runtime_tree(missing, profile)
    (missing / "torch" / "__init__.py").unlink()
    with pytest.raises(runtime_module.SpeechRuntimeError, match="missing required modules"):
        runtime_module.validate_runtime_staging(profile.profile_id, missing)


def _publish_runtime_fixture(tmp_path, monkeypatch, profile, *, package_identity=None):
    packages = tmp_path / "packages"
    monkeypatch.setattr(runtime_module, "COMPONENT_PACKAGES_DIR", packages)
    stage = tmp_path / "source"
    files = _write_minimal_runtime_tree(stage, profile)
    names = ["runtime-profile.json", *files]
    sources = []
    for relative in names:
        source = tmp_path / f"source-{len(sources)}"
        source.write_bytes((stage / relative).read_bytes())
        sources.append((source, relative, hashlib.sha256(source.read_bytes()).hexdigest(), source.stat().st_size))
    identity = package_identity or runtime_module.runtime_package_identity(profile.profile_id)
    package = install_component_files(
        profile.component_id,
        profile.version,
        sources,
        allowlist=tuple(names),
        required_files=tuple(names),
        package_identity=identity,
        packages_dir=packages,
        active_dir=tmp_path / "active",
    )
    return package


def test_runtime_directory_checks_receipt_and_sizes_without_payload_hashes(tmp_path, monkeypatch):
    profile = RUNTIME_PROFILES["qwen-transformers-4.57.6"]
    package = _publish_runtime_fixture(tmp_path, monkeypatch, profile)
    assert runtime_module.validate_runtime_directory(profile.profile_id, package) == package

    torch_init = package / "torch" / "__init__.py"
    original_torch_init = torch_init.read_bytes()
    changed_torch_init = original_torch_init.replace(b"2.9.1", b"2.9.2")
    assert len(changed_torch_init) == len(original_torch_init)
    torch_init.write_bytes(changed_torch_init)
    monkeypatch.setattr(
        "subforge_app.components.installer._hash_file",
        lambda *_args, **_kwargs: pytest.fail("Daily runtime validation must not hash payloads"),
    )
    assert runtime_module.validate_runtime_directory(profile.profile_id, package) == package

    torch_init.write_bytes(changed_torch_init + b"changed size")
    with pytest.raises(runtime_module.SpeechRuntimeError, match="receipt"):
        runtime_module.validate_runtime_directory(profile.profile_id, package)

    missing_root = (
        tmp_path
        / "packages-missing"
        / quote(profile.component_id, safe="-_.")
        / profile.version
    )
    monkeypatch.setattr(runtime_module, "COMPONENT_PACKAGES_DIR", missing_root.parents[1])
    _write_minimal_runtime_tree(missing_root, profile)
    with pytest.raises(runtime_module.SpeechRuntimeError, match="receipt"):
        runtime_module.validate_runtime_directory(profile.profile_id, missing_root)


def test_runtime_receipt_must_name_the_locked_wheel_identity(tmp_path, monkeypatch):
    profile = RUNTIME_PROFILES["qwen-transformers-4.57.6"]
    wrong = {
        "artifacts": [
            {
                "filename": "unexpected.whl",
                "sha256": "b" * 64,
                "size": 1,
                "source_type": "direct",
            }
        ]
    }
    package = _publish_runtime_fixture(
        tmp_path, monkeypatch, profile, package_identity=wrong
    )
    with pytest.raises(runtime_module.SpeechRuntimeError, match="receipt"):
        runtime_module.validate_runtime_directory(profile.profile_id, package)


@pytest.mark.parametrize(
    ("member_name", "size"),
    [
        ("pooch/tests/data/large-data.txt", 102_077),
        ("scipy/stats/tests/data/nist_anova/SmLs06.dat", 541_674),
    ],
)
def test_runtime_wheel_accepts_small_highly_compressed_official_test_data(
    tmp_path, member_name, size
):
    wheel = tmp_path / "runtime.whl"
    with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(member_name, b"0" * size)
    with zipfile.ZipFile(wheel) as archive:
        member = archive.getinfo(member_name)
        assert member.file_size > 200 * member.compress_size
    assert ComponentService._validate_runtime_wheel_archive(wheel) == (1, size)


def test_runtime_wheel_still_rejects_large_highly_compressed_members(tmp_path):
    wheel = tmp_path / "runtime.whl"
    with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("oversized-data.txt", b"0" * (1024 * 1024 + 1))
    with pytest.raises(InstallError, match="compression-ratio limit"):
        ComponentService._validate_runtime_wheel_archive(wheel)


def test_runtime_small_compressed_members_still_count_toward_total_limit(
    tmp_path, monkeypatch
):
    from dataclasses import replace

    wheel = tmp_path / "runtime.whl"
    with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("first.txt", b"0" * 100_000)
        archive.writestr("second.txt", b"0" * 100_000)
    monkeypatch.setattr(
        service_module,
        "RUNTIME_EXTRACTION_LIMITS",
        replace(service_module.RUNTIME_EXTRACTION_LIMITS, max_total_size=150_000),
    )
    with pytest.raises(InstallError, match="unpacked-size limit"):
        ComponentService._validate_runtime_wheel_archive(wheel)


def _tiny_profile_and_wheels(tmp_path):
    contents = {
        "alpha-1.0.dist-info/METADATA": b"Name: alpha\nVersion: 1.0\n",
        "alpha-1.0.dist-info/licenses/LICENSE": b"MIT\n",
    }
    wheel_path = tmp_path / "alpha-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for relative, data in contents.items():
            archive.writestr(relative, data)
    raw = wheel_path.read_bytes()
    wheel = RuntimeWheel(
        name="alpha",
        version="1.0",
        filename=wheel_path.name,
        url=f"https://files.pythonhosted.org/packages/aa/{wheel_path.name}",
        sha256=hashlib.sha256(raw).hexdigest(),
        size=len(raw),
        license="MIT",
    )
    profile = RuntimeProfile(
        profile_id="qwen-transformers-4.57.6",
        component_id="speech-runtime:qwen-transformers-4.57.6",
        version="a" * 16,
        display_name="Synthetic Qwen runtime",
        files=(wheel,),
        python_abi="cp312",
        platform="win_amd64",
        device="cuda",
        dtype="bfloat16",
        torch="2.9.1+cu128",
        transformers="4.57.6",
        lock_digest="a" * 64,
        raw_profile=MappingProxyType({}),
        raw_profile_json="{}",
    )
    return profile, wheel_path


class _CandidateProvider:
    def __init__(self, candidate):
        self.candidate = candidate

    def resolve(self, component_id, *, version=None, cancellation_token=None):
        assert component_id == self.candidate.component_id
        return self.candidate


def _service_for_fake_profile(tmp_path, profile, wheel_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    contents = wheel_path.read_bytes()
    artifact = ArtifactCandidate(
        url=profile.files[0].url,
        filename=profile.files[0].filename,
        sha256=profile.files[0].sha256,
        size=profile.files[0].size,
        source_type="direct",
    )
    candidate = ComponentCandidate(
        component_id=profile.component_id,
        version=profile.version,
        artifacts=(artifact,),
        source_kind=SourceKind.OFFICIAL,
        license=LicenseInfo("MIT", "https://pypi.org/"),
    )
    service = ComponentService(
        _CandidateProvider(candidate),
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        disk_usage=lambda _path: SimpleNamespace(free=100_000_000_000),
    )
    ready = service.check(profile.component_id)
    assert ready.phase is OperationPhase.READY
    downloaded = tmp_path / "downloaded.whl"
    downloaded.write_bytes(contents)
    return service, ready.operation_id, candidate, [downloaded]


def test_runtime_install_command_is_offline_targeted_and_receipt_covers_all_files(
    tmp_path, monkeypatch
):
    profile, wheel_path = _tiny_profile_and_wheels(tmp_path)
    service, operation_id, candidate, downloaded = _service_for_fake_profile(
        tmp_path, profile, wheel_path
    )
    fake_identity = {
        "artifacts": [
            {
                "filename": profile.files[0].filename,
                "sha256": profile.files[0].sha256,
                "size": profile.files[0].size,
                "source_type": "direct",
            }
        ]
    }
    monkeypatch.setattr(service_module, "runtime_package_identity", lambda _profile: fake_identity)
    monkeypatch.setattr(
        service_module,
        "validate_runtime_staging",
        lambda _profile, path, **_kwargs: Path(path),
    )
    commands = []

    class FakePopen:
        def __init__(self, command, **kwargs):
            commands.append((command, kwargs))
            if "--target" in command:
                target = Path(command[command.index("--target") + 1])
                files = {
                    "torch/__init__.py": b"__version__='2.9.1+cu128'\n",
                    "transformers/__init__.py": b"__version__='4.57.6'\n",
                    "qwen_asr/__init__.py": b"# synthetic\n",
                    "alpha-1.0.dist-info/licenses/LICENSE": b"MIT\n",
                    "disabled.pth": b"raise RuntimeError('must remain inert')\n",
                }
                for relative, contents in files.items():
                    path = target / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(contents)
            self.returncode = 0
            self.pid = 12345

        def poll(self):
            return self.returncode

    def collect(_profile_id, path):
        root = Path(path)
        return tuple(
            (item.relative_to(root).as_posix(), item, item.stat().st_size)
            for item in sorted(root.rglob("*"))
            if item.is_file()
        )

    monkeypatch.setattr(service_module.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(service_module, "runtime_tree_files", collect)
    before_path = list(sys.path)
    before_environment = dict(os.environ)

    package_files, required_files, staging_dirs = service._prepare_runtime_package_files(
        candidate, downloaded, operation_id, profile
    )

    command, options = next(
        item for item in commands if "install" in item[0]
    )
    assert command[0] == sys.executable
    assert "-B" in command
    assert command[command.index("install") + 1: command.index("--target")] == [
        "--no-index", "--no-deps", "--no-compile", "--no-cache-dir",
        "--disable-pip-version-check", "--no-warn-script-location",
    ]
    target = Path(command[command.index("--target") + 1])
    assert target.parent.name == ".r"
    assert options["env"]["PYTHONNOUSERSITE"] == "1"
    assert options["env"]["PIP_CONFIG_FILE"] == os.devnull
    operation_root = Path(options["cwd"])
    for key in ("TEMP", "TMP", "TMPDIR"):
        assert Path(options["env"][key]).samefile(operation_root / "t")
    assert Path(options["env"]["PIP_BUILD_TRACKER"]).samefile(
        operation_root / "pip-build-tracker"
    )
    # Longest header in the locked Windows torch wheel, including pip's
    # temporary layout on the reported installation root (LongPathsEnabled=0).
    windows_temp = PureWindowsPath(
        r"D:\workspace\LinguaForge\local_data\components\downloads"
    ).joinpath(*Path(options["env"]["TEMP"]).relative_to(service.downloads_dir).parts)
    longest_header = windows_temp / (
        "pip-target-12345678/lib/python/torch/include/ATen/native/transformers/"
        "cuda/mem_eff_attention/iterators/predicated_tile_access_iterator_residual_last.h"
    )
    assert len(str(longest_header)) < 260
    probe_command, _probe_options = next(
        item for item in commands if any("runtime_probe.py" in value for value in item[0])
    )
    assert "-I" in probe_command and "-S" in probe_command
    assert set(required_files) == {relative for relative, _path, _size in collect("", target)}
    assert "alpha-1.0.dist-info/licenses/LICENSE" in required_files
    assert "disabled.pth" in required_files
    assert any(item[1] == "runtime-profile.json" for item in package_files)
    assert staging_dirs == [target.parent]
    assert sys.path == before_path
    assert dict(os.environ) == before_environment


def test_runtime_cancellation_and_pip_failure_leave_no_active_package(tmp_path, monkeypatch):
    profile, wheel_path = _tiny_profile_and_wheels(tmp_path)
    service, operation_id, candidate, downloaded = _service_for_fake_profile(
        tmp_path, profile, wheel_path
    )
    monkeypatch.setattr(
        service_module,
        "runtime_package_identity",
        lambda _profile: {
            "artifacts": [
                {
                    "filename": profile.files[0].filename,
                    "sha256": profile.files[0].sha256,
                    "size": profile.files[0].size,
                    "source_type": "direct",
                }
            ]
        },
    )
    terminated = []

    class PendingPopen:
        def __init__(self, command, **kwargs):
            target = Path(command[command.index("--target") + 1])
            target.mkdir(parents=True, exist_ok=True)
            self.returncode = None
            self.pid = 12345
            self.cancel_on_poll = True
            self.cancelled = False

        def poll(self):
            if self.cancel_on_poll and not self.cancelled:
                self.cancelled = True
                service.cancel(operation_id)
            return self.returncode

    monkeypatch.setattr(service_module.subprocess, "Popen", PendingPopen)
    monkeypatch.setattr(
        service,
        "_terminate_runtime_installer",
        lambda process: terminated.append(process) or setattr(process, "returncode", -9),
    )
    with pytest.raises(DownloadCancelled, match="cancelled"):
        service._prepare_runtime_package_files(candidate, downloaded, operation_id, profile)
    assert terminated
    assert not (tmp_path / "active").exists()
    assert not (tmp_path / "downloads" / operation_id / ".r").exists()

    failure_root = tmp_path / "failure"
    failed_service, failed_id, failed_candidate, failed_downloads = _service_for_fake_profile(
        failure_root, profile, wheel_path
    )
    monkeypatch.setattr(
        service_module,
        "validate_runtime_staging",
        lambda _profile, path, **_kwargs: Path(path),
    )

    class FailedPopen(PendingPopen):
        def __init__(self, command, **kwargs):
            super().__init__(command, **kwargs)
            self.cancel_on_poll = False
            self.returncode = 7

    monkeypatch.setattr(service_module.subprocess, "Popen", FailedPopen)
    with pytest.raises(InstallError, match="exit code 7"):
        failed_service._prepare_runtime_package_files(
            failed_candidate, failed_downloads, failed_id, profile
        )
    assert not (failure_root / "active").exists()
    assert not (failure_root / "downloads" / failed_id / ".r").exists()


def test_runtime_provider_returns_only_the_frozen_profile_candidate():
    profile = RUNTIME_PROFILES["qwen-transformers-4.57.6"]
    provider = OfficialSourceProvider(github_token="")
    candidate = provider.resolve(profile.component_id)
    assert candidate.version == profile.version
    assert [(item.filename, item.sha256, item.size, item.source_type) for item in candidate.artifacts] == [
        (wheel.filename, wheel.sha256, wheel.size, "direct") for wheel in profile.files
    ]
    assert provider.available_versions(profile.component_id) == (
        page_module.ComponentVersionChoice(profile.version, f"{profile.display_name} · 官方冻结"),
    )
    with pytest.raises(ProviderResponseError, match="fixed by the shipped wheel lock"):
        provider.resolve(profile.component_id, version="latest")


@pytest.mark.serial
def test_runtime_details_show_all_locked_download_links(qtbot, monkeypatch):
    owner = QWidget()
    page = ComponentsSettingsPage(owner, resolver=object(), parent=owner, defer_build=True)
    qtbot.addWidget(owner)
    page.build_chunk("whisper")
    assert set(page.speech_runtime_rows) == {
        "speech-runtime:qwen-transformers-4.57.6",
    }
    for profile in RUNTIME_PROFILES.values():
        details = []
        monkeypatch.setattr(page_module, "exec_modal", lambda dialog, *_args: details.append(dialog))
        page._show_component_details(profile.component_id)
        qtbot.addWidget(details[0])
        button = details[0].findChild(
            page_module.PushButton,
            "speechRuntimeFiles_" + profile.component_id.replace(":", "_"),
        )
        assert button is not None
        assert tuple(button.property("officialArtifactUrls")) == tuple(
            wheel.url for wheel in profile.files
        )
        details[0].close()
        dialog = page_module._SpeechRuntimeFilesDialog(profile.display_name, profile.files)
        qtbot.addWidget(dialog)
        labels = [
            item.text()
            for item in dialog.findChildren(page_module.QLabel)
            if "href=" in item.text()
        ]
        assert len(labels) == len(profile.files)
        dialog.close()
    page.shutdown()
    owner.close()


@pytest.mark.serial
def test_dependency_free_resolver_bootstrap_does_not_import_requests():
    project_root = Path(__file__).resolve().parents[1]
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from subforge_app.components.resolver import ComponentResolver; "
        "assert ComponentResolver is not None; assert 'requests' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", code, str(project_root)],
        cwd=project_root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
