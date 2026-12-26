from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt5.QtWidgets import QDialog, QWidget

from gui.component_update_presenter import ComponentUpdateAction
from gui.pages import components_settings_page as page_module
from gui.pages.components_settings_page import ComponentsSettingsPage
from subforge_app.components import (
    ArtifactCandidate,
    ComponentCandidate,
    ComponentKind,
    ComponentService,
    HealthState,
    OperationPhase,
    OperationSnapshot,
    ResolvedComponent,
    ResolutionSource,
    SourceKind,
)
from subforge_app.components import installer as installer_module
from subforge_app.components import package_leases as package_leases_module
from subforge_app.components import providers as providers_module
from subforge_app.components.catalog import COMPONENT_CATALOG
from subforge_app.components.installer import install_component_files, maintain_component_packages
from subforge_app.components.models import LicenseInfo
from subforge_app.components.speech_models import (
    SPEECH_MODEL_ENTRIES,
    SPEECH_MODELS_LOCK_PATH,
    SPEECH_MODEL_COMPONENT_SPECS,
    SpeechModelCatalogEntry,
    SpeechModelFile,
    SpeechModelIntegrityError,
    load_speech_model_catalog,
    resolve_speech_model,
    validate_model_directory,
)
from subforge_app.components.providers import OfficialSourceProvider, ProviderResponseError
from subforge_app.components.package_leases import acquire_package_lease


EXPECTED_REVISIONS = {
    "qwen3-asr-0.6b": "5eb144179a02acc5e5ba31e748d22b0cf3e303b0",
    "qwen3-asr-1.7b": "7278e1e70fe206f11671096ffdd38061171dd6e5",
    "qwen3-forced-aligner-0.6b": "c7cbfc2048c462b0d63a45797104fc9db3ad62b7",
}
EXPECTED_FILENAMES = {
    "qwen3-asr-0.6b": {
        "README.md", "chat_template.json", "config.json", "generation_config.json",
        "merges.txt", "model.safetensors", "preprocessor_config.json",
        "tokenizer_config.json", "vocab.json",
    },
    "qwen3-asr-1.7b": {
        "README.md", "chat_template.json", "config.json", "generation_config.json",
        "merges.txt", "model-00001-of-00002.safetensors",
        "model-00002-of-00002.safetensors", "model.safetensors.index.json",
        "preprocessor_config.json", "tokenizer_config.json", "vocab.json",
    },
    "qwen3-forced-aligner-0.6b": {
        "README.md", "chat_template.json", "config.json", "generation_config.json",
        "merges.txt", "model.safetensors", "preprocessor_config.json",
        "tokenizer_config.json", "vocab.json",
    },
}


def _synthetic_model_files(entry, *, bad_index: bool = False):
    files = {item.filename for item in entry.files}
    shards = sorted(name for name in files if name.endswith(".safetensors"))
    payloads: dict[str, bytes] = {}
    for filename in files:
        if filename == "config.json":
            payloads[filename] = b'{"model_type":"qwen"}'
        elif filename == "model.safetensors.index.json":
            names = shards[:1] + (["unexpected.safetensors"] if bad_index else shards[1:])
            payloads[filename] = json.dumps(
                {"weight_map": {f"tensor_{index}": name for index, name in enumerate(names)}}
            ).encode("utf-8")
        elif filename.endswith(".json"):
            payloads[filename] = b"{}"
        else:
            payloads[filename] = f"fixture:{filename}".encode("utf-8")
    return payloads


def _write_synthetic_model_directory(root: Path, entry, *, bad_index: bool = False):
    root.mkdir(parents=True)
    payloads = _synthetic_model_files(entry, bad_index=bad_index)
    artifacts = []
    for filename in sorted(payloads):
        payload = payloads[filename]
        (root / filename).write_bytes(payload)
        artifacts.append(
            {
                "filename": filename,
                "sha256": hashlib.sha256(payload).hexdigest(),
                "size": len(payload),
                "source_type": "direct",
            }
        )
    return payloads, {"artifacts": artifacts}


def test_frozen_speech_catalog_has_exact_models_revisions_and_flat_files():
    assert {entry.model_id: entry.revision for entry in SPEECH_MODEL_ENTRIES} == EXPECTED_REVISIONS
    assert {entry.model_id: {item.filename for item in entry.files} for entry in SPEECH_MODEL_ENTRIES} == EXPECTED_FILENAMES
    assert len(SPEECH_MODEL_ENTRIES) == 3
    for entry in SPEECH_MODEL_ENTRIES:
        spec = SPEECH_MODEL_COMPONENT_SPECS[entry.component_id]
        assert spec.id == f"speech-model:{entry.model_id}"
        assert spec.kind is ComponentKind.MODEL
        assert spec.install_category == "speech-model"
        assert {item.relative_path for item in spec.required_files} == EXPECTED_FILENAMES[entry.model_id]
        assert spec.legacy_candidates == ()
        assert spec.path_names == ()
        assert all("/" not in item.relative_path and "\\" not in item.relative_path for item in spec.required_files)


def test_qwen_1_7b_requires_both_shards_and_exact_index_references(tmp_path):
    entry = next(item for item in SPEECH_MODEL_ENTRIES if item.model_id == "qwen3-asr-1.7b")
    shard_names = {name for name in EXPECTED_FILENAMES[entry.model_id] if name.endswith(".safetensors")}
    assert shard_names == {
        "model-00001-of-00002.safetensors",
        "model-00002-of-00002.safetensors",
    }
    assert "model.safetensors.index.json" in EXPECTED_FILENAMES[entry.model_id]

    valid_root = tmp_path / "valid"
    _payloads, identity = _write_synthetic_model_directory(valid_root, entry)
    assert validate_model_directory(entry.model_id, valid_root, expected_identity=identity) == valid_root

    invalid_root = tmp_path / "invalid"
    _payloads, invalid_identity = _write_synthetic_model_directory(
        invalid_root, entry, bad_index=True
    )
    with pytest.raises(SpeechModelIntegrityError, match="index"):
        validate_model_directory(entry.model_id, invalid_root, expected_identity=invalid_identity)


def test_same_size_model_changes_require_hash_check_only_during_install(tmp_path, monkeypatch):
    entry = SPEECH_MODEL_ENTRIES[0]
    root = tmp_path / "model"
    payloads, identity = _write_synthetic_model_directory(root, entry)
    assert validate_model_directory(entry.model_id, root, expected_identity=identity) == root
    original = payloads["config.json"]
    changed = original.replace(b"qwen", b"evil")
    assert len(changed) == len(original)
    (root / "config.json").write_bytes(changed)
    with monkeypatch.context() as patch:
        patch.setattr(
            "subforge_app.components.speech_models._sha256_path",
            lambda _path: pytest.fail("Daily model validation must not read payload hashes"),
        )
        assert validate_model_directory(entry.model_id, root, expected_identity=identity) == root
    with pytest.raises(SpeechModelIntegrityError, match="SHA-256"):
        validate_model_directory(
            entry.model_id, root, expected_identity=identity, verify_hashes=True
        )


def test_model_size_change_is_rejected_without_hashing(tmp_path, monkeypatch):
    entry = SPEECH_MODEL_ENTRIES[0]
    root = tmp_path / "model"
    _payloads, identity = _write_synthetic_model_directory(root, entry)
    monkeypatch.setattr(
        "subforge_app.components.speech_models._sha256_path",
        lambda _path: pytest.fail("Daily model validation must not read payload hashes"),
    )
    weight = next(root.glob("*.safetensors"))
    weight.write_bytes(weight.read_bytes() + b"changed size")
    with pytest.raises(SpeechModelIntegrityError, match="size"):
        validate_model_directory(entry.model_id, root, expected_identity=identity)


def test_lock_url_mutation_is_rejected(tmp_path):
    original = json.loads(SPEECH_MODELS_LOCK_PATH.read_text(encoding="utf-8"))
    original["models"][0]["files"][0]["url"] = "https://example.invalid/other"
    changed_path = tmp_path / "models.lock.json"
    changed_path.write_text(json.dumps(original), encoding="utf-8")
    with pytest.raises(ValueError, match="lock checksum"):
        load_speech_model_catalog(changed_path)


def test_model_lock_accepts_checkout_line_ending_conversion(tmp_path):
    raw = SPEECH_MODELS_LOCK_PATH.read_bytes().replace(b"\r\n", b"\n")
    lf_path = tmp_path / "models-lf.json"
    crlf_path = tmp_path / "models-crlf.json"
    lf_path.write_bytes(raw)
    crlf_path.write_bytes(raw.replace(b"\n", b"\r\n"))
    assert load_speech_model_catalog(lf_path) == load_speech_model_catalog(crlf_path)


def test_unknown_model_id_is_rejected_before_path_resolution(tmp_path):
    with pytest.raises(KeyError):
        resolve_speech_model("unknown-model", explicit_path=tmp_path)


def _synthetic_provider_entry():
    revision = EXPECTED_REVISIONS["qwen3-asr-0.6b"]
    config = b'{"model_type":"qwen"}'
    weight_size = 64 * 1024 * 1024 + 1
    weight_digest = "a" * 64
    repository = "Qwen/Qwen3-ASR-0.6B"
    files = (
        SpeechModelFile(
            "config.json",
            hashlib.sha256(config).hexdigest(),
            len(config),
            f"https://huggingface.co/{repository}/resolve/{revision}/config.json",
        ),
        SpeechModelFile(
            "model.safetensors",
            weight_digest,
            weight_size,
            f"https://huggingface.co/{repository}/resolve/{revision}/model.safetensors",
        ),
    )
    entry = SpeechModelCatalogEntry(
        model_id="qwen3-asr-0.6b",
        repository=repository,
        revision=revision,
        files=files,
        license_name="Apache-2.0",
        license_url="https://www.apache.org/licenses/LICENSE-2.0",
        purpose="transcription",
    )
    return entry, config, weight_size, weight_digest


def test_official_provider_returns_verified_multifile_candidate_and_license(monkeypatch):
    entry, config, weight_size, weight_digest = _synthetic_provider_entry()
    siblings = [
        {"rfilename": "config.json"},
        {
            "rfilename": "model.safetensors",
            "lfs": {"sha256": weight_digest, "size": weight_size},
        },
    ]
    provider = OfficialSourceProvider()
    monkeypatch.setattr(
        providers_module,
        "speech_model_entry_for_component",
        lambda component_id: entry if component_id == entry.component_id else None,
    )
    monkeypatch.setattr(
        provider,
        "_get_json",
        lambda _url: {"sha": entry.revision, "siblings": siblings},
    )
    byte_calls = []

    def get_bytes(url):
        byte_calls.append(url)
        return config

    monkeypatch.setattr(provider, "_get_bytes", get_bytes)

    candidate = provider.resolve(entry.component_id)

    assert candidate.version == entry.revision
    assert [item.filename for item in candidate.artifacts] == [
        "config.json", "model.safetensors"
    ]
    assert [(item.sha256, item.size, item.source_type) for item in candidate.artifacts] == [
        (entry.files[0].sha256, len(config), "direct"),
        (weight_digest, weight_size, "direct"),
    ]
    assert candidate.license == LicenseInfo(
        "Apache-2.0", "https://www.apache.org/licenses/LICENSE-2.0"
    )
    assert byte_calls == [entry.files[0].url]


def test_official_provider_rejects_floating_revision_names(monkeypatch):
    entry, _config, _weight_size, _weight_digest = _synthetic_provider_entry()
    provider = OfficialSourceProvider()
    monkeypatch.setattr(
        providers_module,
        "speech_model_entry_for_component",
        lambda component_id: entry if component_id == entry.component_id else None,
    )
    with pytest.raises(ProviderResponseError, match="exact official SHA"):
        provider.resolve(entry.component_id, version="main")


def test_speech_model_version_history_contains_only_checked_sha_revisions(monkeypatch):
    entry, _config, _weight_size, _weight_digest = _synthetic_provider_entry()
    provider = OfficialSourceProvider()
    monkeypatch.setattr(
        providers_module,
        "speech_model_entry_for_component",
        lambda component_id: entry if component_id == entry.component_id else None,
    )
    revisions = ("b" * 40, entry.revision, "c" * 40)

    def resolve(_entry, *, revision=None):
        selected = revision or ("a" * 40)
        digest = selected[0] * 64
        artifacts = tuple(
            ArtifactCandidate(
                url=f"https://huggingface.co/{entry.repository}/resolve/{selected}/{item.filename}",
                filename=item.filename,
                sha256=digest,
                size=1,
                source_type="direct",
            )
            for item in entry.files
        )
        return ComponentCandidate(
            entry.component_id,
            selected,
            artifacts,
            SourceKind.OFFICIAL,
            LicenseInfo(entry.license_name, entry.license_url),
        )

    monkeypatch.setattr(provider, "_resolve_speech_model", resolve)
    monkeypatch.setattr(
        provider,
        "_get_json_list",
        lambda _url: [{"id": item} for item in revisions],
    )

    choices = provider.available_versions(entry.component_id)

    assert choices is not None
    assert {item.version for item in choices} == set(revisions)
    assert len(choices) <= 10
    assert all(len(item.version) == 40 for item in choices)


def _candidate_for_entry(entry):
    payloads = _synthetic_model_files(entry)
    artifacts = tuple(
        ArtifactCandidate(
            url=f"https://huggingface.co/{entry.repository}/resolve/{entry.revision}/{filename}",
            filename=filename,
            sha256=hashlib.sha256(payload).hexdigest(),
            size=len(payload),
            source_type="direct",
        )
        for filename, payload in sorted(payloads.items())
    )
    candidate = ComponentCandidate(
        component_id=entry.component_id,
        version=entry.revision,
        artifacts=artifacts,
        source_kind=SourceKind.OFFICIAL,
        license=LicenseInfo(entry.license_name, entry.license_url),
    )
    return candidate, {
        item.sha256: payloads[item.filename] for item in artifacts
    }


class _SingleCandidateProvider:
    def __init__(self, candidate):
        self.candidate = candidate

    def resolve(self, component_id, *, version=None, cancellation_token=None):
        assert component_id == self.candidate.component_id
        return self.candidate


def test_service_uses_large_extraction_limits_only_for_speech_models(tmp_path):
    speech_entry = SPEECH_MODEL_ENTRIES[0]
    speech_candidate, speech_payloads = _candidate_for_entry(speech_entry)
    deno_candidate = ComponentCandidate(
        component_id="deno",
        version="v1.0.0",
        artifacts=(
            ArtifactCandidate(
                url="https://example.test/deno.exe",
                filename="deno.exe",
                sha256=hashlib.sha256(b"d").hexdigest(),
                size=1,
                source_type="direct",
            ),
        ),
        source_kind=SourceKind.OFFICIAL,
    )
    deno_payloads = {hashlib.sha256(b"d").hexdigest(): b"d"}
    captured = []

    def run_install(candidate, payloads):
        def download(_url, destination, digest, *, expected_size, progress, **_kwargs):
            destination = Path(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            data = payloads[digest]
            assert len(data) == expected_size
            destination.write_bytes(data)
            progress(len(data), expected_size)
            return destination

        def installer(component_id, _version, _files, **kwargs):
            captured.append((component_id, kwargs["limits"]))
            return tmp_path / "unused-package"

        service = ComponentService(
            _SingleCandidateProvider(candidate),
            download=download,
            installer=installer,
            downloads_dir=tmp_path / f"downloads-{candidate.component_id.replace(':', '_')}",
            packages_dir=tmp_path / f"packages-{candidate.component_id.replace(':', '_')}",
            active_dir=tmp_path / f"active-{candidate.component_id.replace(':', '_')}",
            disk_usage=lambda _path: SimpleNamespace(free=100_000_000_000),
        )
        ready = service.check(candidate.component_id)
        assert ready.phase is OperationPhase.READY
        finished = service.install(ready.operation_id)
        assert finished.phase is OperationPhase.COMPLETE

    run_install(speech_candidate, speech_payloads)
    run_install(deno_candidate, deno_payloads)

    assert captured[0][0] == speech_entry.component_id
    assert captured[0][1].max_file_size == 5 * 1024 * 1024 * 1024
    assert captured[0][1].max_total_size == 8 * 1024 * 1024 * 1024
    assert captured[0][1].max_files == 100
    assert captured[1] == ("deno", installer_module.DEFAULT_EXTRACTION_LIMITS)


def test_held_model_package_lease_skips_pruning_until_released(tmp_path, monkeypatch):
    monkeypatch.setattr(
        package_leases_module, "COMPONENT_STATE_DIR", tmp_path / "component-state"
    )
    packages = tmp_path / "packages"
    active = tmp_path / "active"
    packages.mkdir()
    active.mkdir()

    def install(version: str, content: bytes):
        source = tmp_path / f"source-{version}.exe"
        source.write_bytes(content)
        return install_component_files(
            "yt-dlp",
            version,
            [(source, "yt-dlp.exe", hashlib.sha256(content).hexdigest(), len(content))],
            allowlist=("yt-dlp.exe",),
            required_files=("yt-dlp.exe",),
            packages_dir=packages,
            active_dir=active,
        )

    old_package = install("1.0.0", b"old")
    lease = acquire_package_lease(old_package, owner_pid=12345)
    new_package = install("2.0.0", b"new")
    assert new_package.is_dir()
    assert old_package.is_dir()

    lease.release()
    removed = maintain_component_packages(
        packages_dir=packages,
        active_dir=active,
        component_ids=("yt-dlp",),
    )
    assert old_package in removed
    assert not old_package.exists()


@pytest.mark.serial
def test_component_page_shows_only_qwen_models_and_official_links(
    qtbot, monkeypatch
):
    owner = QWidget()
    page = ComponentsSettingsPage(
        owner, resolver=object(), parent=owner, defer_build=True
    )
    qtbot.addWidget(owner)
    page.build_chunk("whisper")

    assert set(page.speech_model_rows) == set(EXPECTED_REVISIONS)
    for entry in SPEECH_MODEL_ENTRIES:
        details = []
        monkeypatch.setattr(page_module, "exec_modal", lambda dialog, *_args: details.append(dialog))
        page._show_component_details(entry.component_id)
        qtbot.addWidget(details[0])
        official = details[0].findChild(
            page_module.PushButton, f"speechModelOfficialLink_{entry.model_id}"
        )
        assert official.property("officialModelUrl") == entry.model_page_url
        file_button = details[0].findChild(
            page_module.PushButton, f"speechModelFiles_{entry.model_id}"
        )
        assert tuple(file_button.property("officialArtifactUrls")) == tuple(
            item.url for item in entry.files
        )
        assert page.speech_model_rows[entry.model_id].findChild(
            page_module.PushButton, f"speechModelFiles_{entry.model_id}"
        ) is None
        details[0].close()
        dialog = page_module._SpeechModelFilesDialog(entry)
        qtbot.addWidget(dialog)
        links = [
            label.text()
            for label in dialog.findChildren(page_module.QLabel)
            if "href=" in label.text()
        ]
        assert len(links) == len(entry.files)
        assert all(entry.revision in link for link in links)
        dialog.close()

    try:
        from subforge_app.components.runtime_catalog import RUNTIME_PROFILES
    except ImportError:
        RUNTIME_PROFILES = None
    if RUNTIME_PROFILES is not None:
        expected_runtime_ids = {
            "speech-runtime:qwen-transformers-4.57.6",
        }
        assert set(page.speech_runtime_rows) == expected_runtime_ids

    page.shutdown()
    owner.close()
