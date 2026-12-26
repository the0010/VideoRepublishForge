from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import os
import sys
import threading
import time
import types
import zipfile
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from subforge_app.components import (
    ArtifactCandidate,
    ComponentCandidate,
    ComponentService,
    ComponentServiceError,
    InvalidOperationStateError,
    OperationNotFoundError,
    OperationPhase,
    SourceKind,
    candidate_package_identity,
)
from subforge_app.components.installer import (
    InstallError,
    install_component_files,
    read_active_package,
    read_active_package_info,
)
from subforge_app.components.catalog import COMPONENT_CATALOG
from subforge_app.components.hunspell_catalog import HunspellArchiveMetadata
from subforge_app.components import service as service_module
from subforge_app.components.transfer import (
    CancellationToken,
    DownloadCancelled,
    SizeMismatchError,
    download_file,
)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def artifact(
    filename: str, data: bytes, source_type: str = "direct"
) -> ArtifactCandidate:
    return ArtifactCandidate(
        url=f"https://downloads.example/{filename}",
        filename=filename,
        sha256=digest(data),
        size=len(data),
        source_type=source_type,
    )


def candidate(
    component_id: str,
    values: list[tuple[str, bytes, str]],
    *,
    source_kind: SourceKind = SourceKind.OFFICIAL,
    version: str = "v1",
) -> ComponentCandidate:
    return ComponentCandidate(
        component_id=component_id,
        version=version,
        artifacts=tuple(artifact(*value) for value in values),
        source_kind=source_kind,
    )


class Provider:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def resolve(self, component_id):
        self.calls.append(component_id)
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


class Downloader:
    def __init__(self, content_by_url):
        self.content_by_url = content_by_url
        self.calls = []

    def __call__(
        self,
        url,
        destination,
        expected_sha256,
        *,
        expected_size,
        cancellation_token,
        progress,
    ):
        self.calls.append((url, Path(destination), expected_size))
        cancellation_token.raise_if_cancelled()
        data = self.content_by_url[url]
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        progress(len(data), expected_size)
        cancellation_token.raise_if_cancelled()
        return destination


def service_for(tmp_path, provider, data, **kwargs):
    kwargs.setdefault("health_check", lambda _package: True)
    return ComponentService(
        provider,
        download=Downloader(data),
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        **kwargs,
    )


def candidate_data(
    value: ComponentCandidate, payloads: list[bytes]
) -> dict[str, bytes]:
    return {
        item.url: payload
        for item, payload in zip(value.artifacts, payloads, strict=True)
    }


def test_candidate_package_identity_preserves_artifact_order_and_ignores_source():
    first = candidate(
        "ffmpeg",
        [
            ("ffmpeg.exe", b"ffmpeg", "direct"),
            ("ffprobe.zip", b"ffprobe", "zip"),
        ],
        source_kind=SourceKind.OFFICIAL,
    )
    fallback = dataclasses.replace(first, source_kind=SourceKind.FALLBACK)

    expected = {
        "artifacts": [
            {
                "filename": "ffmpeg.exe",
                "sha256": digest(b"ffmpeg"),
                "size": len(b"ffmpeg"),
                "source_type": "direct",
            },
            {
                "filename": "ffprobe.zip",
                "sha256": digest(b"ffprobe"),
                "size": len(b"ffprobe"),
                "source_type": "zip",
            },
        ]
    }
    assert candidate_package_identity(first) == expected
    assert candidate_package_identity(fallback) == expected
    assert ComponentService._candidate_identity(first) == expected


def test_official_success_returns_immutable_ready_snapshot_and_installs_single_file(
    tmp_path,
):
    payload = b"yt-dlp"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    events = []
    service = service_for(
        tmp_path,
        Provider(resolved),
        candidate_data(resolved, [payload]),
        callback=events.append,
    )

    checked = service.check("yt-dlp")
    completed = service.install(checked.operation_id)

    assert checked.phase is OperationPhase.READY
    assert completed.phase is OperationPhase.COMPLETE
    assert completed.bytes_done == completed.bytes_total == len(payload)
    assert events[-1] == completed
    package = read_active_package(
        "yt-dlp", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
    )
    assert (package / "yt-dlp.exe").read_bytes() == payload
    assert OperationPhase.VERIFYING in [event.phase for event in events]
    with pytest.raises(FrozenInstanceError):
        checked.phase = OperationPhase.FAILED


def test_official_failure_stops_for_consent_without_constructing_fallback(tmp_path):
    factory_calls = []

    def factory(*args, **kwargs):
        factory_calls.append((args, kwargs))
        raise AssertionError("fallback must not be accessed")

    service = ComponentService(
        Provider(RuntimeError("official unavailable")),
        fallback_provider_factory=factory,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    snapshot = service.check("yt-dlp", fallback_available=True)

    assert snapshot.phase is OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT
    assert snapshot.error == "official unavailable"
    assert factory_calls == []


def test_official_failure_without_available_fallback_fails_directly(tmp_path):
    events = []
    factory_calls = []

    def factory(*args, **kwargs):
        factory_calls.append((args, kwargs))
        raise AssertionError("fallback must not be accessed")

    service = ComponentService(
        Provider(RuntimeError("official unavailable")),
        fallback_provider_factory=factory,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        callback=events.append,
    )

    snapshot = service.check("hunspell:en_US", fallback_available=False)

    assert snapshot.phase is OperationPhase.FAILED
    assert snapshot.error == "official unavailable"
    assert OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT not in {
        event.phase for event in events
    }
    assert OperationPhase.CANCELLED not in {event.phase for event in events}
    assert factory_calls == []


def test_retry_official_and_explicit_fallback_consent(tmp_path):
    official_value = candidate("yt-dlp", [("yt-dlp.exe", b"official", "direct")])
    official = Provider(RuntimeError("down"), official_value)
    service = service_for(
        tmp_path, official, candidate_data(official_value, [b"official"])
    )
    waiting = service.check("yt-dlp", fallback_available=True)

    retried = service.retry_official(waiting.operation_id)

    assert retried.phase is OperationPhase.READY
    assert official.calls == ["yt-dlp", "yt-dlp"]

    fallback_value = candidate(
        "yt-dlp",
        [("yt-dlp.exe", b"fallback", "direct")],
        source_kind=SourceKind.FALLBACK,
    )
    factory_calls = []

    def factory(*, user_consented):
        factory_calls.append(user_consented)
        return Provider(fallback_value)

    fallback_service = service_for(
        tmp_path / "fallback",
        Provider(RuntimeError("down")),
        candidate_data(fallback_value, [b"fallback"]),
        fallback_provider_factory=factory,
    )
    waiting = fallback_service.check("yt-dlp", fallback_available=True)

    approved = fallback_service.approve_fallback(waiting.operation_id)

    assert approved.phase is OperationPhase.READY
    assert approved.candidate.source_kind is SourceKind.FALLBACK
    assert factory_calls == [True]


def test_invalid_state_transitions_are_rejected(tmp_path):
    resolved = candidate("yt-dlp", [("yt-dlp.exe", b"tool", "direct")])
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [b"tool"])
    )
    ready = service.check("yt-dlp")

    with pytest.raises(InvalidOperationStateError):
        service.approve_fallback(ready.operation_id)
    with pytest.raises(InvalidOperationStateError):
        service.retry_official(ready.operation_id)


def test_terminal_operation_history_is_bounded_but_recent_snapshots_remain_usable(
    tmp_path,
):
    payload = b"tool"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    service = ComponentService(
        Provider(*([resolved] * 5)),
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        operation_history_limit=3,
    )
    operation_ids = []
    for _ in range(5):
        ready = service.check("yt-dlp")
        operation_ids.append(ready.operation_id)
        assert service.cancel(ready.operation_id).phase is OperationPhase.CANCELLED

    assert len(service._operations) == 3
    with pytest.raises(OperationNotFoundError):
        service.snapshot(operation_ids[0])
    assert service.snapshot(operation_ids[-1]).phase is OperationPhase.CANCELLED
    assert service.cancel(operation_ids[-1]).phase is OperationPhase.CANCELLED


def test_arbitrary_hunspell_artifacts_are_activated_as_one_package(tmp_path):
    aff = b"SET UTF-8"
    dic = b"1\nword"
    resolved = candidate(
        "hunspell:fr",
        [("fr.aff", aff, "direct"), ("fr.dic", dic, "direct")],
    )
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [aff, dic])
    )

    result = service.install(service.check("hunspell:fr").operation_id)

    assert result.phase is OperationPhase.COMPLETE
    package = read_active_package(
        "hunspell:fr",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )
    assert (package / "fr.aff").read_bytes() == aff
    assert (package / "fr.dic").read_bytes() == dic


def test_hunspell_pair_failure_never_activates_a_partial_package(tmp_path):
    aff = b"SET UTF-8"
    dic = b"1\nword"
    resolved = candidate(
        "hunspell:fr",
        [("fr.aff", aff, "direct"), ("fr.dic", dic, "direct")],
    )
    service = service_for(
        tmp_path,
        Provider(resolved),
        candidate_data(resolved, [aff, b"corrupt"]),
    )

    result = service.install(service.check("hunspell:fr").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert not (tmp_path / "active/hunspell%3Afr.json").exists()


def zip_bytes(entries: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return output.getvalue()


def controlled_hunspell_archive(
    monkeypatch,
    bundle: bytes,
    *,
    aff_member: str = "dictionaries/source.aff",
    dic_member: str = "dictionaries/source.dic",
    metadata_digest: str | None = None,
) -> ComponentCandidate:
    metadata = HunspellArchiveMetadata(
        filename="pl_PL.zip",
        size=len(bundle),
        sha256=metadata_digest or digest(bundle),
        aff_member=aff_member,
        dic_member=dic_member,
    )
    entry = dataclasses.replace(
        service_module.HUNSPELL_CATALOG["pl_PL"], archive=metadata
    )
    monkeypatch.setattr(service_module, "HUNSPELL_CATALOG", {"pl_PL": entry})
    return candidate("hunspell:pl_PL", [("pl_PL.zip", bundle, "zip")])


def test_hunspell_archive_extracts_only_exact_members_and_renames_pair(
    tmp_path, monkeypatch
):
    aff = b"SET UTF-8\n"
    dic = b"1\nword\n"
    bundle = zip_bytes(
        {
            "dictionaries/source.aff": aff,
            "dictionaries/source.dic": dic,
            "other/source.aff": b"ignored aff",
            "hyph_pl_PL.dic": b"ignored hyphenation",
        }
    )
    resolved = controlled_hunspell_archive(monkeypatch, bundle)
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [bundle])
    )

    result = service.install(service.check("hunspell:pl_PL").operation_id)

    assert result.phase is OperationPhase.COMPLETE
    package = read_active_package(
        "hunspell:pl_PL",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )
    assert (package / "pl_PL.aff").read_bytes() == aff
    assert (package / "pl_PL.dic").read_bytes() == dic
    assert {path.name for path in package.iterdir()} == {
        "pl_PL.aff",
        "pl_PL.dic",
        "receipt.json",
    }


def test_hunspell_archive_rejects_missing_exact_member_without_activation(
    tmp_path, monkeypatch
):
    bundle = zip_bytes(
        {
            "dictionaries/source.aff": b"SET UTF-8\n",
            "wrong/source.dic": b"1\nword\n",
        }
    )
    resolved = controlled_hunspell_archive(monkeypatch, bundle)
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [bundle])
    )

    result = service.install(service.check("hunspell:pl_PL").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert "missing" in result.error
    assert not (tmp_path / "active/hunspell%3Apl_PL.json").exists()


def test_hunspell_archive_rejects_duplicate_exact_member_without_activation(
    tmp_path, monkeypatch
):
    output = io.BytesIO()
    with pytest.warns(UserWarning, match="Duplicate name"):
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("source.aff", b"SET UTF-8\n")
            archive.writestr("source.aff", b"SET UTF-8\n")
            archive.writestr("source.dic", b"1\nword\n")
    bundle = output.getvalue()
    resolved = controlled_hunspell_archive(
        monkeypatch,
        bundle,
        aff_member="source.aff",
        dic_member="source.dic",
    )
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [bundle])
    )

    result = service.install(service.check("hunspell:pl_PL").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert "Duplicate" in result.error
    assert not (tmp_path / "active/hunspell%3Apl_PL.json").exists()


def test_hunspell_archive_candidate_must_match_catalog_identity(
    tmp_path, monkeypatch
):
    bundle = zip_bytes(
        {"source.aff": b"SET UTF-8\n", "source.dic": b"1\nword\n"}
    )
    resolved = controlled_hunspell_archive(
        monkeypatch,
        bundle,
        aff_member="source.aff",
        dic_member="source.dic",
        metadata_digest="f" * 64,
    )
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [bundle])
    )

    result = service.install(service.check("hunspell:pl_PL").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert "controlled catalog identity" in result.error
    assert not (tmp_path / "active/hunspell%3Apl_PL.json").exists()


def test_ffmpeg_zip_publishes_only_controlled_binaries_to_package_root(tmp_path):
    bundle = zip_bytes(
        {
            "ffmpeg-build/bin/ffmpeg.exe": b"ffmpeg",
            "ffmpeg-build/bin/ffprobe.exe": b"ffprobe",
            "ffmpeg-build/doc/readme.txt": b"ignored",
        }
    )
    resolved = candidate("ffmpeg", [("ffmpeg.zip", bundle, "zip")], version="v2")
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [bundle])
    )

    result = service.install(service.check("ffmpeg").operation_id)

    assert result.phase is OperationPhase.COMPLETE
    package = read_active_package(
        "ffmpeg", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
    )
    assert (package / "ffmpeg.exe").read_bytes() == b"ffmpeg"
    assert (package / "ffprobe.exe").read_bytes() == b"ffprobe"
    assert {path.name for path in package.iterdir()} == {
        "ffmpeg.exe",
        "ffprobe.exe",
        "receipt.json",
    }


@pytest.mark.parametrize(
    ("component_id", "archive_entries", "expected_files"),
    [
        (
            "deno",
            {"deno.exe": b"deno", "README.md": b"ignored"},
            {"deno.exe"},
        ),
        (
            "whisper-cpu",
            {
                "Release/whisper-cli.exe": b"cli",
                "Release/whisper.dll": b"whisper",
                "Release/ggml.dll": b"ggml",
                "Release/ggml-base.dll": b"base",
                "Release/ggml-cpu.dll": b"cpu",
                "Release/example.exe": b"ignored",
            },
            {
                "whisper-cli.exe",
                "whisper.dll",
                "ggml.dll",
                "ggml-base.dll",
                "ggml-cpu.dll",
            },
        ),
    ],
)
def test_other_zip_bundles_publish_only_catalog_files_at_root(
    tmp_path, component_id, archive_entries, expected_files
):
    bundle = zip_bytes(archive_entries)
    resolved = candidate(component_id, [("bundle.zip", bundle, "zip")])
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [bundle])
    )

    result = service.install(service.check(component_id).operation_id)

    assert result.phase is OperationPhase.COMPLETE
    package = read_active_package(
        component_id,
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )
    assert {path.name for path in package.iterdir()} == expected_files | {
        "receipt.json"
    }


def test_whisper_zip_keeps_all_cpu_backend_variants(tmp_path):
    entries = {
        "Release/whisper-cli.exe": b"cli",
        "Release/whisper.dll": b"whisper",
        "Release/ggml.dll": b"ggml",
        "Release/ggml-base.dll": b"base",
        "Release/ggml-cpu-x64.dll": b"x64",
        "Release/ggml-cpu-zen4.dll": b"zen4",
        "Release/readme.txt": b"ignored",
    }
    bundle = zip_bytes(entries)
    resolved = candidate("whisper-cpu", [("bundle.zip", bundle, "zip")])
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [bundle])
    )

    result = service.install(service.check("whisper-cpu").operation_id)

    assert result.phase is OperationPhase.COMPLETE
    package = read_active_package(
        "whisper-cpu",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )
    assert {path.name for path in package.iterdir()} == {
        "whisper-cli.exe",
        "whisper.dll",
        "ggml.dll",
        "ggml-base.dll",
        "ggml-cpu-x64.dll",
        "ggml-cpu-zen4.dll",
        "receipt.json",
    }


def test_whisper_zip_without_a_cpu_backend_is_rejected(tmp_path):
    bundle = zip_bytes(
        {
            "Release/whisper-cli.exe": b"cli",
            "Release/whisper.dll": b"whisper",
            "Release/ggml.dll": b"ggml",
            "Release/ggml-base.dll": b"base",
        }
    )
    resolved = candidate("whisper-cpu", [("bundle.zip", bundle, "zip")])
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [bundle])
    )

    result = service.install(service.check("whisper-cpu").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert "ggml-cpu*.dll" in result.error


def test_whisper_cuda_zip_keeps_cpu_variants_and_cuda_runtime(tmp_path):
    entries = {
        "Release/whisper-cli.exe": b"cli",
        "Release/whisper.dll": b"whisper",
        "Release/ggml.dll": b"ggml",
        "Release/ggml-base.dll": b"base",
        "Release/ggml-cpu-x64.dll": b"x64",
        "Release/ggml-cpu-zen4.dll": b"zen4",
        "Release/ggml-cuda.dll": b"cuda",
        "Release/cudart64_12.dll": b"cudart",
        "Release/cublas64_12.dll": b"cublas",
        "Release/cublasLt64_12.dll": b"cublas-lt",
    }
    bundle = zip_bytes(entries)
    resolved = candidate("whisper-cuda", [("bundle.zip", bundle, "zip")])
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [bundle])
    )

    result = service.install(service.check("whisper-cuda").operation_id)

    assert result.phase is OperationPhase.COMPLETE
    package = read_active_package(
        "whisper-cuda",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )
    assert {path.name for path in package.iterdir()} == {
        *(path.rsplit("/", 1)[-1] for path in entries),
        "receipt.json",
    }


def test_pot_bundle_maps_real_upstream_assets_to_strict_runtime_layout(tmp_path):
    executable = b"pot executable"
    plugin = zip_bytes(
        {
            "yt_dlp_plugins/extractor/getpot_bgutil_http.py": b"http",
            "yt_dlp_plugins/extractor/getpot_bgutil_cli.py": b"cli",
            "yt_dlp_plugins/extractor/getpot_bgutil.py": b"base",
        }
    )
    resolved = candidate(
        "pot-provider",
        [
            ("bgutil-pot-windows-x86_64.exe", executable, "direct"),
            ("bgutil-ytdlp-pot-provider-rs.zip", plugin, "zip"),
        ],
    )
    service = service_for(
        tmp_path,
        Provider(resolved),
        candidate_data(resolved, [executable, plugin]),
    )

    result = service.install(service.check("pot-provider").operation_id)

    assert result.phase is OperationPhase.COMPLETE
    package = read_active_package(
        "pot-provider",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )
    assert package is not None
    assert (package / "bgutil-pot-provider.exe").read_bytes() == executable
    extractor = (
        package
        / "yt-dlp-plugins"
        / "bgutil-ytdlp-pot-provider"
        / "yt_dlp_plugins"
        / "extractor"
    )
    assert {path.name for path in extractor.iterdir()} == {
        "getpot_bgutil.py",
        "getpot_bgutil_http.py",
        "getpot_bgutil_cli.py",
    }


@pytest.mark.parametrize(
    "entries",
    [
        {
            "wrapped/yt_dlp_plugins/extractor/getpot_bgutil.py": b"base",
            "wrapped/yt_dlp_plugins/extractor/getpot_bgutil_http.py": b"http",
            "wrapped/yt_dlp_plugins/extractor/getpot_bgutil_cli.py": b"cli",
        },
        {
            "yt_dlp_plugins/extractor/getpot_bgutil.py": b"base",
            "yt_dlp_plugins/extractor/getpot_bgutil_http.py": b"http",
            "yt_dlp_plugins/extractor/getpot_bgutil_cli.py": b"cli",
            "other/getpot_bgutil.py": b"unexpected controlled result",
        },
    ],
)
def test_pot_bundle_rejects_unknown_or_extra_controlled_zip_layout(tmp_path, entries):
    executable = b"pot executable"
    plugin = zip_bytes(entries)
    resolved = candidate(
        "pot-provider",
        [
            ("bgutil-pot-windows-x86_64.exe", executable, "direct"),
            ("bgutil-ytdlp-pot-provider-rs.zip", plugin, "zip"),
        ],
    )
    service = service_for(
        tmp_path,
        Provider(resolved),
        candidate_data(resolved, [executable, plugin]),
    )

    result = service.install(service.check("pot-provider").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert "POT Provider ZIP has an unknown layout" in result.error
    assert not (tmp_path / "active/pot-provider.json").exists()


def test_unknown_zip_layout_fails_without_activation(tmp_path):
    bundle = zip_bytes(
        {"unexpected/ffmpeg.exe": b"ffmpeg", "unexpected/ffprobe.exe": b"ffprobe"}
    )
    resolved = candidate("ffmpeg", [("ffmpeg.zip", bundle, "zip")])
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [bundle])
    )

    result = service.install(service.check("ffmpeg").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert not (tmp_path / "active/ffmpeg.json").exists()


@pytest.mark.parametrize(
    ("declared_payload", "downloaded_payload", "error_text"),
    [
        (b"correct", b"corrUpt", "SHA-256"),
        (b"correct", b"short", "expected-size"),
    ],
)
def test_hash_and_size_errors_fail_without_activation(
    tmp_path, declared_payload, downloaded_payload, error_text
):
    resolved = candidate("yt-dlp", [("yt-dlp.exe", declared_payload, "direct")])
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [downloaded_payload])
    )

    result = service.install(service.check("yt-dlp").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert error_text in result.error
    assert not (tmp_path / "active/yt-dlp.json").exists()


def test_local_artifact_install_uses_the_candidate_transaction_without_downloading(
    tmp_path,
):
    payload = b"trusted local yt-dlp"
    resolved = candidate(
        "yt-dlp", [("yt-dlp.exe", payload, "direct")], version="v2"
    )
    events = []
    service = service_for(
        tmp_path,
        Provider(resolved),
        {},
        callback=events.append,
    )
    selected = tmp_path / "renamed-offline-package.bin"
    selected.write_bytes(payload)
    ready = service.check("yt-dlp")

    result = service.install_from_local_artifacts(ready.operation_id, [selected])

    assert result.phase is OperationPhase.COMPLETE
    assert result.bytes_done == result.bytes_total == len(payload)
    assert service._download.calls == []
    assert selected.read_bytes() == payload
    operation_phases = [
        event.phase for event in events if event.operation_id == ready.operation_id
    ]
    assert OperationPhase.VERIFYING in operation_phases
    assert OperationPhase.DOWNLOADING not in operation_phases
    package = read_active_package(
        "yt-dlp", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
    )
    assert (package / "yt-dlp.exe").read_bytes() == payload
    info = read_active_package_info(
        "yt-dlp", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
    )
    assert info is not None
    assert info.package_identity == candidate_package_identity(resolved)
    receipt = json.loads((package / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["source_kind"] == SourceKind.OFFICIAL.value


@pytest.mark.parametrize(
    ("selected_payloads", "error_text"),
    [
        ([], "count"),
        ([b"short"], "expected-size"),
        ([b"corrUpt"], "SHA-256"),
    ],
)
def test_local_artifact_identity_errors_leave_the_previous_package_untouched(
    tmp_path, selected_payloads, error_text
):
    old_source = tmp_path / "old.exe"
    old_source.write_bytes(b"old")
    old_package = install_component_files(
        "yt-dlp",
        "v1",
        [(old_source, "yt-dlp.exe")],
        required_files=("yt-dlp.exe",),
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )
    declared = b"correct"
    resolved = candidate(
        "yt-dlp", [("yt-dlp.exe", declared, "direct")], version="v2"
    )
    service = service_for(tmp_path, Provider(resolved), {})
    selected = []
    for index, payload in enumerate(selected_payloads):
        path = tmp_path / f"selected-{index}.bin"
        path.write_bytes(payload)
        selected.append(path)
    ready = service.check("yt-dlp")

    result = service.install_from_local_artifacts(ready.operation_id, selected)

    assert result.phase is OperationPhase.FAILED
    assert error_text in result.error
    assert service._download.calls == []
    assert not (tmp_path / "packages/yt-dlp/v2").exists()
    assert (
        read_active_package(
            "yt-dlp", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
        )
        == old_package
    )
    assert (old_package / "yt-dlp.exe").read_bytes() == b"old"
    assert [path.read_bytes() for path in selected] == selected_payloads


def test_local_multifile_candidate_is_all_or_nothing_and_order_independent(tmp_path):
    old_ffmpeg = tmp_path / "old-ffmpeg.exe"
    old_ffprobe = tmp_path / "old-ffprobe.exe"
    old_ffmpeg.write_bytes(b"old ffmpeg")
    old_ffprobe.write_bytes(b"old ffprobe")
    old_package = install_component_files(
        "ffmpeg",
        "v1",
        [(old_ffmpeg, "ffmpeg.exe"), (old_ffprobe, "ffprobe.exe")],
        required_files=("ffmpeg.exe", "ffprobe.exe"),
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )
    ffmpeg = b"new ffmpeg"
    ffprobe = b"new ffprobe"
    resolved = candidate(
        "ffmpeg",
        [
            ("ffmpeg.exe", ffmpeg, "direct"),
            ("ffprobe.exe", ffprobe, "direct"),
        ],
        version="v2",
    )
    service = service_for(tmp_path, Provider(resolved, resolved), {})
    selected_ffmpeg = tmp_path / "first-local.bin"
    selected_ffprobe = tmp_path / "second-local.bin"
    corrupt_ffprobe = tmp_path / "corrupt-local.bin"
    selected_ffmpeg.write_bytes(ffmpeg)
    selected_ffprobe.write_bytes(ffprobe)
    corrupt_ffprobe.write_bytes(b"bad ffprobe")

    failed = service.install_from_local_artifacts(
        service.check("ffmpeg").operation_id,
        [selected_ffmpeg, corrupt_ffprobe],
    )

    assert failed.phase is OperationPhase.FAILED
    assert "SHA-256" in failed.error
    assert not (tmp_path / "packages/ffmpeg/v2").exists()
    assert (
        read_active_package(
            "ffmpeg", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
        )
        == old_package
    )
    assert (old_package / "ffmpeg.exe").read_bytes() == b"old ffmpeg"
    assert (old_package / "ffprobe.exe").read_bytes() == b"old ffprobe"

    completed = service.install_from_local_artifacts(
        service.check("ffmpeg").operation_id,
        [selected_ffprobe, selected_ffmpeg],
    )

    assert completed.phase is OperationPhase.COMPLETE
    package = read_active_package(
        "ffmpeg", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
    )
    assert (package / "ffmpeg.exe").read_bytes() == ffmpeg
    assert (package / "ffprobe.exe").read_bytes() == ffprobe
    assert service._download.calls == []


def test_local_zip_still_uses_controlled_safe_extraction(tmp_path):
    bundle = zip_bytes(
        {
            "ffmpeg-build/bin/ffmpeg.exe": b"ffmpeg",
            "../ffprobe.exe": b"escaped",
        }
    )
    resolved = candidate("ffmpeg", [("ffmpeg.zip", bundle, "zip")], version="v2")
    service = service_for(tmp_path, Provider(resolved), {})
    selected = tmp_path / "offline-ffmpeg.zip"
    selected.write_bytes(bundle)

    result = service.install_from_local_artifacts(
        service.check("ffmpeg").operation_id, [selected]
    )

    assert result.phase is OperationPhase.FAILED
    assert "traversing" in result.error
    assert selected.read_bytes() == bundle
    assert not (tmp_path / "active/ffmpeg.json").exists()
    assert not (tmp_path / "downloads/ffprobe.exe").exists()


def test_local_health_check_failure_rolls_back_and_preserves_selected_source(tmp_path):
    old_source = tmp_path / "old.exe"
    old_source.write_bytes(b"old")
    old_package = install_component_files(
        "yt-dlp",
        "v1",
        [(old_source, "yt-dlp.exe")],
        required_files=("yt-dlp.exe",),
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )
    payload = b"new local package"
    resolved = candidate(
        "yt-dlp", [("yt-dlp.exe", payload, "direct")], version="v2"
    )
    selected = tmp_path / "offline.exe"
    selected.write_bytes(payload)
    service = service_for(
        tmp_path,
        Provider(resolved),
        {},
        health_check=lambda _package: False,
    )

    result = service.install_from_local_artifacts(
        service.check("yt-dlp").operation_id, [selected]
    )

    assert result.phase is OperationPhase.FAILED
    assert "rolled back" in result.error
    assert selected.read_bytes() == payload
    assert not (tmp_path / "packages/yt-dlp/v2").exists()
    assert (
        read_active_package(
            "yt-dlp", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
        )
        == old_package
    )


def test_verify_download_removes_invalid_shared_cache_only_while_target_is_locked(
    tmp_path, monkeypatch
):
    cached = tmp_path / "artifacts" / ("a" * 64)
    cached.parent.mkdir()
    cached.write_bytes(b"bad")
    held = False
    real_unlink = Path.unlink

    class Guard:
        def __enter__(self):
            nonlocal held
            held = True

        def __exit__(self, *_args):
            nonlocal held
            held = False

    monkeypatch.setattr(service_module, "target_lock", lambda path: Guard())

    def checked_unlink(path, *args, **kwargs):
        assert held
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", checked_unlink)

    with pytest.raises(SizeMismatchError):
        ComponentService._verify_download(cached, 4, "b" * 64)

    assert not cached.exists()


class StreamingResponse:
    status_code = 200
    headers = {"Content-Length": "6"}
    url = "https://downloads.example/yt-dlp.exe"

    def iter_content(self, chunk_size):
        yield b"abc"
        yield b"def"

    def close(self):
        return None


class StreamingSession:
    def get(self, url, **kwargs):
        return StreamingResponse()


def test_cancel_during_download_keeps_part_and_never_activates(tmp_path):
    payload = b"abcdef"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    holder = {}

    def callback(snapshot):
        service = holder.get("service")
        if (
            service is not None
            and snapshot.phase is OperationPhase.DOWNLOADING
            and snapshot.bytes_done == 3
        ):
            service.cancel(snapshot.operation_id)

    def transfer(*args, **kwargs):
        return download_file(
            *args,
            **kwargs,
            session=StreamingSession(),
            retries=0,
        )

    service = ComponentService(
        Provider(resolved),
        download=transfer,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        callback=callback,
        health_check=lambda _package: True,
    )
    holder["service"] = service
    ready = service.check("yt-dlp")

    result = service.install(ready.operation_id)

    assert result.phase is OperationPhase.CANCELLED
    assert (
        tmp_path / f"downloads/artifacts/{digest(payload)}.part"
    ).read_bytes() == b"abc"
    assert not (tmp_path / "active/yt-dlp.json").exists()


def test_install_failure_keeps_previous_package_active(tmp_path):
    old_artifact = tmp_path / "old.exe"
    old_artifact.write_bytes(b"old")
    old_package = install_component_files(
        "yt-dlp",
        "v1",
        [(old_artifact, "yt-dlp.exe")],
        required_files=("yt-dlp.exe",),
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )
    payload = b"new"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")], version="v2")
    service = service_for(
        tmp_path,
        Provider(resolved),
        candidate_data(resolved, [payload]),
        health_check=lambda _package: False,
    )

    result = service.install(service.check("yt-dlp").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert "rolled back" in result.error
    assert (
        read_active_package(
            "yt-dlp", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
        )
        == old_package
    )
    assert isinstance(result.error, str)


def test_install_failure_reclaims_completed_download(tmp_path):
    payload = b"component"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])

    def failing_installer(*_args, **_kwargs):
        raise InstallError("installation failed")

    service = service_for(
        tmp_path,
        Provider(resolved),
        candidate_data(resolved, [payload]),
        installer=failing_installer,
    )

    result = service.install(service.check("yt-dlp").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert not (tmp_path / f"downloads/artifacts/{digest(payload)}").exists()


def test_cancel_after_download_reclaims_completed_download(tmp_path):
    payload = b"component"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    holder = {}

    def callback(snapshot):
        if snapshot.phase is OperationPhase.VERIFYING:
            holder["service"].cancel(snapshot.operation_id)

    service = service_for(
        tmp_path,
        Provider(resolved),
        candidate_data(resolved, [payload]),
        callback=callback,
    )
    holder["service"] = service

    result = service.install(service.check("yt-dlp").operation_id)

    assert result.phase is OperationPhase.CANCELLED
    assert not (tmp_path / f"downloads/artifacts/{digest(payload)}").exists()


def test_queued_install_returns_cancelled_after_ready_operation_is_cancelled(tmp_path):
    payload = b"component"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [payload])
    )
    ready = service.check("yt-dlp")

    cancelled = service.cancel(ready.operation_id)
    queued_result = service.install(ready.operation_id)

    assert cancelled.phase is OperationPhase.CANCELLED
    assert queued_result.phase is OperationPhase.CANCELLED
    assert service._download.calls == []


@pytest.mark.serial
def test_failed_operation_does_not_reclaim_artifact_used_by_another_install(tmp_path):
    payload = b"component"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    entered = threading.Event()
    release = threading.Event()

    def installer(*args, **kwargs):
        if threading.current_thread().name == "shared-artifact-install":
            entered.set()
            assert release.wait(5)
            return install_component_files(*args, **kwargs)
        raise InstallError("other operation failed")

    service = service_for(
        tmp_path,
        Provider(resolved, resolved),
        candidate_data(resolved, [payload]),
        installer=installer,
    )
    first = service.check("yt-dlp")
    second = service.check("yt-dlp")
    outcomes = []
    worker = threading.Thread(
        name="shared-artifact-install",
        target=lambda: outcomes.append(service.install(second.operation_id)),
    )
    worker.start()
    assert entered.wait(5)

    shared = tmp_path / f"downloads/artifacts/{digest(payload)}"
    failed_outcomes = []
    failing_worker = threading.Thread(
        target=lambda: failed_outcomes.append(service.install(first.operation_id))
    )
    failing_worker.start()
    failing_worker.join(0.5)

    assert failing_worker.is_alive()
    assert shared.exists()
    release.set()
    worker.join(5)
    failing_worker.join(5)
    assert not worker.is_alive()
    assert not failing_worker.is_alive()
    assert outcomes[0].phase is OperationPhase.COMPLETE
    assert failed_outcomes[0].phase is OperationPhase.FAILED
    assert not shared.exists()


@pytest.mark.serial
def test_two_services_hold_the_shared_artifact_lock_until_install_use_finishes(tmp_path):
    payload = b"component"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    entered = threading.Event()
    release = threading.Event()
    first_results = []
    second_results = []

    def blocking_installer(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return install_component_files(*args, **kwargs)

    def failing_installer(*_args, **_kwargs):
        raise InstallError("second service failed")

    common = {
        "downloads_dir": tmp_path / "downloads",
        "packages_dir": tmp_path / "packages",
        "active_dir": tmp_path / "active",
        "health_check": lambda _package: True,
    }
    first_service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [payload])),
        installer=blocking_installer,
        **common,
    )
    second_service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [payload])),
        installer=failing_installer,
        **common,
    )
    first_id = first_service.check("yt-dlp").operation_id
    second_id = second_service.check("yt-dlp").operation_id
    first = threading.Thread(
        target=lambda: first_results.append(first_service.install(first_id))
    )
    second = threading.Thread(
        target=lambda: second_results.append(second_service.install(second_id))
    )
    first.start()
    assert entered.wait(5)
    second.start()
    shared = tmp_path / f"downloads/artifacts/{digest(payload)}"

    second.join(0.5)
    assert second.is_alive()
    assert shared.exists()

    release.set()
    first.join(5)
    second.join(5)
    assert first_results[0].phase is OperationPhase.COMPLETE
    assert second_results[0].phase is OperationPhase.FAILED


def test_new_operation_resumes_sha_addressed_partial_and_cleans_consumed_file(
    tmp_path,
):
    payload = b"abcdef"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])

    class Response:
        def __init__(self, status_code, chunks, headers):
            self.status_code = status_code
            self.chunks = chunks
            self.headers = headers
            self.url = resolved.artifacts[0].url

        def iter_content(self, chunk_size):
            yield from self.chunks

        def close(self):
            return None

    class Session:
        def __init__(self):
            self.responses = [
                Response(
                    200,
                    [b"abc", b"def"],
                    {"Content-Length": "6", "ETag": '"v1"'},
                ),
                Response(
                    206,
                    [b"def"],
                    {
                        "Content-Length": "3",
                        "Content-Range": "bytes 3-5/6",
                        "ETag": '"v1"',
                    },
                ),
            ]
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return self.responses.pop(0)

    session = Session()
    first_operation = None
    holder = {}

    def callback(snapshot):
        if (
            snapshot.operation_id == first_operation
            and snapshot.phase is OperationPhase.DOWNLOADING
            and snapshot.bytes_done == 3
        ):
            holder["service"].cancel(snapshot.operation_id)

    def transfer(*args, **kwargs):
        return download_file(*args, **kwargs, session=session, retries=0)

    service = ComponentService(
        Provider(resolved, resolved),
        download=transfer,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        callback=callback,
        health_check=lambda _package: True,
    )
    holder["service"] = service
    first = service.check("yt-dlp")
    first_operation = first.operation_id

    assert service.install(first.operation_id).phase is OperationPhase.CANCELLED
    part = tmp_path / f"downloads/artifacts/{digest(payload)}.part"
    assert part.read_bytes() == b"abc"
    unrelated = tmp_path / "downloads/artifacts/unrelated.part"
    unrelated.write_bytes(b"keep")

    second = service.check("yt-dlp")
    assert second.operation_id != first.operation_id
    assert service.install(second.operation_id).phase is OperationPhase.COMPLETE

    assert session.calls[1][1]["headers"]["Range"] == "bytes=3-"
    assert not part.exists()
    assert not (tmp_path / f"downloads/artifacts/{digest(payload)}").exists()
    assert unrelated.read_bytes() == b"keep"


@pytest.mark.serial
def test_only_one_concurrent_install_can_claim_ready_operation(tmp_path):
    payload = b"component"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    entered = threading.Event()
    release = threading.Event()

    def blocking_download(
        url,
        destination,
        expected_sha256,
        *,
        expected_size,
        cancellation_token,
        progress,
    ):
        entered.set()
        assert release.wait(5)
        destination = Path(destination)
        destination.write_bytes(payload)
        progress(len(payload), len(payload))
        return destination

    service = ComponentService(
        Provider(resolved),
        download=blocking_download,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        health_check=lambda _package: True,
    )
    operation_id = service.check("yt-dlp").operation_id
    outcomes = []

    def run_install():
        try:
            outcomes.append(service.install(operation_id))
        except Exception as error:
            outcomes.append(error)

    first = threading.Thread(target=run_install)
    first.start()
    assert entered.wait(5)
    second = threading.Thread(target=run_install)
    second.start()
    second.join(5)
    release.set()
    first.join(5)

    assert sum(isinstance(value, InvalidOperationStateError) for value in outcomes) == 1
    assert (
        sum(
            getattr(value, "phase", None) is OperationPhase.COMPLETE
            for value in outcomes
        )
        == 1
    )


def test_cancel_before_commit_prevents_installer_from_running(tmp_path):
    payload = b"component"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    holder = {}
    installer_calls = []

    def callback(snapshot):
        if snapshot.phase is OperationPhase.INSTALLING:
            holder["service"].cancel(snapshot.operation_id)

    def unexpected_installer(*args, **kwargs):
        installer_calls.append((args, kwargs))
        raise AssertionError("installer must not run after cancellation")

    service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [payload])),
        installer=unexpected_installer,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        callback=callback,
        health_check=lambda _package: True,
    )
    holder["service"] = service

    result = service.install(service.check("yt-dlp").operation_id)

    assert result.phase is OperationPhase.CANCELLED
    assert installer_calls == []
    assert not (tmp_path / "active/yt-dlp.json").exists()


@pytest.mark.serial
def test_cancel_is_rejected_after_commit_region_starts(tmp_path):
    payload = b"component"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    entered = threading.Event()
    release = threading.Event()

    def blocking_installer(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return install_component_files(*args, **kwargs)

    service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [payload])),
        installer=blocking_installer,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        health_check=lambda _package: True,
    )
    operation_id = service.check("yt-dlp").operation_id
    outcomes = []
    worker = threading.Thread(
        target=lambda: outcomes.append(service.install(operation_id))
    )
    worker.start()
    assert entered.wait(5)

    with pytest.raises(InvalidOperationStateError, match="commit"):
        service.cancel(operation_id)

    release.set()
    worker.join(5)
    assert outcomes[0].phase is OperationPhase.COMPLETE
    assert service.snapshot(operation_id).phase is OperationPhase.COMPLETE


def test_final_direct_copy_rejects_same_length_toctou_replacement(tmp_path):
    payload = b"good"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])

    def replacing_installer(component, version, files, **kwargs):
        source = Path(files[0][0])
        source.write_bytes(b"evil")
        return install_component_files(component, version, files, **kwargs)

    service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [payload])),
        installer=replacing_installer,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        health_check=lambda _package: True,
    )

    result = service.install(service.check("yt-dlp").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert "changed" in result.error
    assert not (tmp_path / "active/yt-dlp.json").exists()


def test_default_model_health_check_accepts_nonempty_required_file(tmp_path):
    payload = b"declared-nonempty"
    resolved = candidate(
        "whisper-model:large-v3-turbo",
        [("large-v3-turbo.bin", payload, "direct")],
    )

    service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [payload])),
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    result = service.install(service.check(resolved.component_id).operation_id)

    assert result.phase is OperationPhase.COMPLETE


def test_large_v3_install_passes_bounded_limits_that_cover_the_official_model(
    tmp_path, monkeypatch
):
    official_size = 3_090_000_000
    payload = b"model-placeholder"
    resolved = ComponentCandidate(
        component_id="whisper-model:large-v3",
        version="v1",
        artifacts=(
            ArtifactCandidate(
                url="https://downloads.example/ggml-large-v3.bin",
                filename="ggml-large-v3.bin",
                sha256=digest(payload),
                size=official_size,
                source_type="direct",
            ),
        ),
        source_kind=SourceKind.OFFICIAL,
    )
    installer_calls = []

    def recording_installer(component, version, files, *, limits, **kwargs):
        installer_calls.append((component, version, files, limits, kwargs))
        return tmp_path / "packages/whisper-model%3Alarge-v3/v1"

    service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [payload])),
        installer=recording_installer,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        health_check=lambda _package: True,
    )
    monkeypatch.setattr(service, "_verify_download", lambda *_args: None)

    result = service.install(service.check(resolved.component_id).operation_id)

    assert result.phase is OperationPhase.COMPLETE
    limits = installer_calls[0][3]
    assert official_size <= limits.max_file_size <= 4 * 1024**3
    assert official_size <= limits.max_total_size <= 4 * 1024**3


def test_install_fails_before_downloading_when_peak_download_space_is_insufficient(
    tmp_path,
):
    declared_size = 3_400_000_000
    payload = b"placeholder"
    resolved = ComponentCandidate(
        component_id="whisper-cuda",
        version="v1",
        artifacts=(
            ArtifactCandidate(
                url="https://downloads.example/whisper-cuda.zip",
                filename="whisper-cuda.zip",
                sha256=digest(payload),
                size=declared_size,
                source_type="zip",
            ),
        ),
        source_kind=SourceKind.OFFICIAL,
    )
    downloader = Downloader(candidate_data(resolved, [payload]))
    service = ComponentService(
        Provider(resolved),
        download=downloader,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        disk_usage=lambda _path: types.SimpleNamespace(free=1_000_000_000),
    )

    result = service.install(service.check("whisper-cuda").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert "Insufficient disk space before download" in result.error
    assert "ENOSPC" in result.error
    assert "3,400,000,000" in result.error
    assert downloader.calls == []


def test_zip_install_checks_uncompressed_space_before_extraction(tmp_path):
    bundle = zip_bytes(
        {
            "build/bin/ffmpeg.exe": b"f" * 80,
            "build/bin/ffprobe.exe": b"p" * 80,
        }
    )
    resolved = candidate("ffmpeg", [("ffmpeg.zip", bundle, "zip")])
    available = iter((10_000, 100))
    installer_calls = []
    service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [bundle])),
        installer=lambda *args, **kwargs: installer_calls.append((args, kwargs)),
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        disk_usage=lambda _path: types.SimpleNamespace(free=next(available)),
        health_check=lambda _package: True,
    )

    result = service.install(service.check("ffmpeg").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert "before extraction" in result.error
    assert "160 bytes" in result.error
    assert installer_calls == []


def test_zip_install_checks_package_copy_space_before_installation(tmp_path):
    bundle = zip_bytes(
        {
            "build/bin/ffmpeg.exe": b"f" * 80,
            "build/bin/ffprobe.exe": b"p" * 80,
        }
    )
    resolved = candidate("ffmpeg", [("ffmpeg.zip", bundle, "zip")])
    available = iter((10_000, 10_000, 100))
    installer_calls = []
    service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [bundle])),
        installer=lambda *args, **kwargs: installer_calls.append((args, kwargs)),
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        disk_usage=lambda _path: types.SimpleNamespace(free=next(available)),
        health_check=lambda _package: True,
    )

    result = service.install(service.check("ffmpeg").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert "before installation" in result.error
    assert "160 bytes" in result.error
    assert installer_calls == []


def test_default_model_health_check_rejects_empty_required_file(tmp_path):
    package = tmp_path / "package"
    package.mkdir()
    (package / "large-v3-turbo.bin").touch()

    with pytest.raises(InstallError, match="must not be empty"):
        ComponentService._default_health_check(
            COMPONENT_CATALOG["whisper-model:large-v3-turbo"], package
        )


def test_default_executable_health_check_runs_version_args_hidden(
    tmp_path, monkeypatch
):
    package = tmp_path / "package"
    package.mkdir()
    executable = package / "yt-dlp.exe"
    executable.write_bytes(b"executable")
    calls = []

    class Result:
        returncode = 0

    monkeypatch.setattr(
        service_module.subprocess,
        "run",
        lambda command, **kwargs: calls.append((command, kwargs)) or Result(),
    )

    assert ComponentService._default_health_check(COMPONENT_CATALOG["yt-dlp"], package)
    assert calls[0][0] == [str(executable), "--version"]
    assert calls[0][1]["timeout"] == 10
    if service_module.os.name == "nt":
        assert (
            calls[0][1]["creationflags"] == service_module.subprocess.CREATE_NO_WINDOW
        )
        assert "startupinfo" in calls[0][1]


def test_pot_provider_health_check_never_starts_its_service_executable(
    tmp_path, monkeypatch
):
    package = tmp_path / "package"
    extractor = (
        package
        / "yt-dlp-plugins/bgutil-ytdlp-pot-provider/yt_dlp_plugins/extractor"
    )
    extractor.mkdir(parents=True)
    (package / "bgutil-pot-provider.exe").write_bytes(b"trusted executable")
    for name in (
        "getpot_bgutil.py",
        "getpot_bgutil_http.py",
        "getpot_bgutil_cli.py",
    ):
        (extractor / name).write_bytes(b"plugin")
    monkeypatch.setattr(
        service_module.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("POT health check started service mode"),
    )

    assert ComponentService._default_health_check(
        COMPONENT_CATALOG["pot-provider"], package
    )


def test_whisper_cuda_loader_timeout_is_inconclusive_after_layout_validation(
    tmp_path, monkeypatch
):
    package = tmp_path / "package"
    package.mkdir()
    for name in (
        "whisper-cli.exe",
        "whisper.dll",
        "ggml.dll",
        "ggml-base.dll",
        "ggml-cpu-x64.dll",
        "ggml-cuda.dll",
        "cudart64_12.dll",
        "cublas64_12.dll",
        "cublasLt64_12.dll",
    ):
        (package / name).write_bytes(b"validated")
    calls = []

    def time_out(command, **kwargs):
        calls.append((command, kwargs))
        raise service_module.subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(service_module.subprocess, "run", time_out)

    assert ComponentService._default_health_check(
        COMPONENT_CATALOG["whisper-cuda"], package
    )
    assert calls[0][1]["timeout"] == 60


def test_whisper_cuda_observable_loader_failure_is_not_activated(
    tmp_path, monkeypatch
):
    package = tmp_path / "package"
    package.mkdir()
    for name in (
        "whisper-cli.exe",
        "whisper.dll",
        "ggml.dll",
        "ggml-base.dll",
        "ggml-cpu.dll",
        "ggml-cuda.dll",
        "cudart64_12.dll",
        "cublas64_12.dll",
        "cublasLt64_12.dll",
    ):
        (package / name).write_bytes(b"validated")

    monkeypatch.setattr(
        service_module.subprocess,
        "run",
        lambda *_args, **_kwargs: types.SimpleNamespace(returncode=1),
    )

    assert not ComponentService._default_health_check(
        COMPONENT_CATALOG["whisper-cuda"], package
    )


def test_default_hunspell_health_check_accepts_a_sound_pair_without_spylls(
    tmp_path, monkeypatch
):
    package = tmp_path / "package"
    package.mkdir()
    (package / "fr.aff").write_text("SET UTF-8\n", encoding="utf-8")
    (package / "fr.dic").write_text("1\nword\n", encoding="utf-8")
    monkeypatch.setitem(sys.modules, "spylls", None)
    monkeypatch.delitem(sys.modules, "spylls.hunspell", raising=False)

    assert ComponentService._default_health_check(
        COMPONENT_CATALOG["hunspell:fr"], package
    )


@pytest.mark.parametrize(
    ("aff", "dic"),
    [
        pytest.param(b"", b"1\nword\n", id="empty-aff"),
        pytest.param(b"SET UTF-8\n", b"", id="empty-dic"),
        pytest.param(b"\x00\x01\x02\x03", b"1\nword\n", id="binary-garbage-aff"),
        pytest.param(b"SET UTF-8\n", b"not-a-count\nword\n", id="dic-without-count"),
        pytest.param(b"# only a comment\n", b"1\nword\n", id="aff-without-directive"),
        pytest.param(b"SET UTF-8\n\xff\xfe bad\n", b"1\nword\n", id="undecodable-aff"),
    ],
)
def test_default_hunspell_health_check_rejects_broken_pair_without_spylls(
    tmp_path, monkeypatch, aff, dic
):
    package = tmp_path / "package"
    package.mkdir()
    (package / "fr.aff").write_bytes(aff)
    (package / "fr.dic").write_bytes(dic)
    monkeypatch.setitem(sys.modules, "spylls", None)
    monkeypatch.delitem(sys.modules, "spylls.hunspell", raising=False)

    with pytest.raises(InstallError):
        ComponentService._default_health_check(
            COMPONENT_CATALOG["hunspell:fr"], package
        )


def test_corrupt_dictionary_is_not_activated_when_spylls_is_unavailable(
    tmp_path, monkeypatch
):
    aff = b"\x00\x01\x02\x03"
    dic = b"1\nword\n"
    resolved = candidate(
        "hunspell:fr",
        [("fr.aff", aff, "direct"), ("fr.dic", dic, "direct")],
    )
    monkeypatch.setitem(sys.modules, "spylls", None)
    monkeypatch.delitem(sys.modules, "spylls.hunspell", raising=False)

    service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [aff, dic])),
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    result = service.install(service.check(resolved.component_id).operation_id)

    assert result.phase is OperationPhase.FAILED
    assert not (tmp_path / "active/hunspell%3Afr.json").exists()


def test_dictionary_install_succeeds_when_spylls_is_unavailable(tmp_path, monkeypatch):
    aff = b"SET UTF-8\n"
    dic = b"1\nword\n"
    resolved = candidate(
        "hunspell:fr",
        [("fr.aff", aff, "direct"), ("fr.dic", dic, "direct")],
    )
    monkeypatch.setitem(sys.modules, "spylls", None)
    monkeypatch.delitem(sys.modules, "spylls.hunspell", raising=False)

    service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [aff, dic])),
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    result = service.install(service.check(resolved.component_id).operation_id)

    assert result.phase is OperationPhase.COMPLETE


def test_zip_derived_files_are_bound_to_the_verified_archive(tmp_path):
    bundle = zip_bytes(
        {
            "ffmpeg-2024/bin/ffmpeg.exe": b"ffmpeg",
            "ffmpeg-2024/bin/ffprobe.exe": b"ffprobe",
        }
    )
    resolved = candidate("ffmpeg", [("ffmpeg.zip", bundle, "zip")], version="v2")

    def replacing_installer(component, version, files, **kwargs):
        # 解包完成到复制读取之间替换等长内容，必须被解包时算出的摘要拦下。
        Path(files[0][0]).write_bytes(b"EVILEV")
        return install_component_files(component, version, files, **kwargs)

    service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [bundle])),
        installer=replacing_installer,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        health_check=lambda _package: True,
    )

    result = service.install(service.check("ffmpeg").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert "changed" in result.error
    assert not (tmp_path / "active/ffmpeg.json").exists()


def test_same_artifacts_reinstall_idempotently_across_sources(tmp_path):
    payload = b"component"
    official = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    fallback = candidate(
        "yt-dlp",
        [("yt-dlp.exe", payload, "direct")],
        source_kind=SourceKind.FALLBACK,
    )
    data = candidate_data(official, [payload])

    first = service_for(tmp_path, Provider(official), data)
    assert (
        first.install(first.check("yt-dlp").operation_id).phase
        is OperationPhase.COMPLETE
    )

    second = ComponentService(
        Provider(ComponentServiceError("upstream is down")),
        fallback_provider_factory=lambda *_args, **_kwargs: Provider(fallback),
        download=Downloader(data),
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        health_check=lambda _package: True,
    )
    pending = second.check("yt-dlp", fallback_available=True)
    ready = second.approve_fallback(pending.operation_id)
    assert ready.phase is OperationPhase.READY

    result = second.install(ready.operation_id)

    assert result.phase is OperationPhase.COMPLETE
    package = read_active_package(
        "yt-dlp", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
    )
    receipt = json.loads((package / "receipt.json").read_text(encoding="utf-8"))
    # 幂等复用的是首次安装的包，收据仍记录当时的来源，身份比对则不看来源。
    assert receipt["source_kind"] == SourceKind.OFFICIAL.value
    assert "source_kind" not in receipt["package_identity"]


def test_unknown_aff_encoding_is_not_a_free_pass(tmp_path, monkeypatch) -> None:
    """未知编码名会退回 latin-1（永远解得开），二进制内容必须靠内容规则拦下。"""
    package = tmp_path / "package"
    package.mkdir()
    (package / "fr.aff").write_bytes(b"SET NOSUCHENC\n\x00\x01\x02rubbish\x1a")
    (package / "fr.dic").write_bytes(b"1\nword\n")
    monkeypatch.setitem(sys.modules, "spylls", None)
    monkeypatch.delitem(sys.modules, "spylls.hunspell", raising=False)

    with pytest.raises(InstallError):
        ComponentService._default_health_check(
            COMPONENT_CATALOG["hunspell:fr"], package
        )


def test_aff_without_set_falls_back_to_latin1_not_utf8(tmp_path, monkeypatch) -> None:
    """Hunspell 无 SET 时默认 ISO8859-1；按 UTF-8 解会误杀合法的老 fr/de/es 词典。"""
    package = tmp_path / "package"
    package.mkdir()
    # 不写 SET，正文含 latin-1 重音字节，按 UTF-8 解会抛 UnicodeDecodeError。
    (package / "fr.aff").write_bytes(
        b"TRY esianrtolcdum\xe9\xe8\xe0\xe7\nREP 1\nREP a e\n"
    )
    (package / "fr.dic").write_bytes(b"2\nmot\ncl\xe9\n")
    monkeypatch.setitem(sys.modules, "spylls", None)
    monkeypatch.delitem(sys.modules, "spylls.hunspell", raising=False)

    assert ComponentService._default_health_check(
        COMPONENT_CATALOG["hunspell:fr"], package
    )


def _stale_part(root: Path, name: str, *, age_seconds: float) -> Path:
    artifacts = root / "downloads/artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    path = artifacts / name
    path.write_bytes(b"partial")
    stamp = time.time() - age_seconds
    os.utime(path, (stamp, stamp))
    return path


def test_check_reclaims_long_abandoned_part_files(tmp_path):
    """取消的下载刻意保留 .part 以便续传，但过去没有任何路径回收它们：
    一次取消掉的大模型会永久占着下载目录，界面上也看不到它的存在。"""

    payload = b"yt-dlp"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    service = service_for(tmp_path, Provider(resolved), candidate_data(resolved, [payload]))
    stale = _stale_part(tmp_path, f"{'a' * 64}.part", age_seconds=30 * 24 * 3600)
    stale_meta = _stale_part(tmp_path, f"{'a' * 64}.part.meta", age_seconds=30 * 24 * 3600)

    service.check("yt-dlp")

    assert not stale.exists()
    assert not stale_meta.exists()


def test_pruning_keeps_recent_partials_and_never_touches_finished_artifacts(tmp_path):
    """正向对照：仍可续传的新鲜 .part 与内容寻址的成品文件都不得被回收。"""

    payload = b"yt-dlp"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    service = service_for(tmp_path, Provider(resolved), candidate_data(resolved, [payload]))
    fresh = _stale_part(tmp_path, f"{'b' * 64}.part", age_seconds=60)
    finished = _stale_part(tmp_path, "c" * 64, age_seconds=30 * 24 * 3600)

    service.check("yt-dlp")

    assert fresh.exists()
    assert finished.exists()


def test_pruning_never_removes_a_partial_owned_by_an_in_flight_operation(tmp_path):
    """在途操作的 .part 即使 mtime 很旧（续传自上个月的下载）也必须保留。"""

    payload = b"yt-dlp"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    service = service_for(tmp_path, Provider(resolved), candidate_data(resolved, [payload]))
    ready = service.check("yt-dlp")
    assert ready.phase is OperationPhase.READY
    owned = _stale_part(tmp_path, f"{digest(payload)}.part", age_seconds=30 * 24 * 3600)

    removed = service.prune_download_cache()

    assert owned.exists()
    assert removed == []


# --- 批次 8b：S3 P3 ---


def test_cancelling_during_progress_reports_the_cancel_reason_not_a_state_machine_error(
    tmp_path,
):
    """取消恰好插在进度回调的相位判定与快照写入之间时，用户看到的必须是取消原因。"""

    payload = b"abcdef"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    service = service_for(tmp_path, Provider(resolved), candidate_data(resolved, [payload]))
    ready = service.check("yt-dlp")
    operation = service._operations[ready.operation_id]

    real_lock = service._lock

    class _RacingLock:
        """在 `_progress` 第一次松开锁的瞬间把相位推进到 CANCELLING。

        释放计数：1 = `_operation()` 的查表，2 = `_progress` 自己的临界区。
        修复前第 2 次释放之后还要再走一次 `_transition`，那时相位已是
        CANCELLING，于是抛 InvalidOperationStateError。
        """

        def __init__(self):
            self.releases = 0

        def __enter__(self):
            return real_lock.__enter__()

        def __exit__(self, *exc_info):
            result = real_lock.__exit__(*exc_info)
            self.releases += 1
            if self.releases == 2:
                operation.snapshot = dataclasses.replace(
                    operation.snapshot, phase=OperationPhase.CANCELLING
                )
            return result

    operation.snapshot = dataclasses.replace(
        operation.snapshot, phase=OperationPhase.DOWNLOADING
    )
    service._lock = _RacingLock()
    try:
        service._progress(ready.operation_id, 3, 6)
    finally:
        service._lock = real_lock

    assert operation.snapshot.phase is OperationPhase.CANCELLING
    assert operation.snapshot.bytes_done == 3


def test_a_normal_progress_update_still_publishes_the_downloaded_bytes(tmp_path):
    """正向对照：没有竞争时进度必须照常写进快照并通知观察者。"""

    payload = b"abcdef"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    seen = []
    service = service_for(
        tmp_path,
        Provider(resolved),
        candidate_data(resolved, [payload]),
        callback=seen.append,
    )
    ready = service.check("yt-dlp")
    operation = service._operations[ready.operation_id]
    operation.snapshot = dataclasses.replace(
        operation.snapshot, phase=OperationPhase.DOWNLOADING
    )

    service._progress(ready.operation_id, 3, 6)

    assert operation.snapshot.bytes_done == 3
    assert operation.snapshot.bytes_total == 6
    assert operation.snapshot.phase is OperationPhase.DOWNLOADING
    assert seen[-1].bytes_done == 3


def test_a_successful_zip_install_leaves_no_operation_directory_behind(tmp_path):
    bundle = zip_bytes(
        {
            "ffmpeg-build/bin/ffmpeg.exe": b"ffmpeg",
            "ffmpeg-build/bin/ffprobe.exe": b"ffprobe",
        }
    )
    resolved = candidate("ffmpeg", [("ffmpeg.zip", bundle, "zip")], version="v2")
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [bundle])
    )
    ready = service.check("ffmpeg")

    result = service.install(ready.operation_id)

    assert result.phase is OperationPhase.COMPLETE
    assert not (tmp_path / "downloads" / ready.operation_id).exists()
    assert [entry.name for entry in (tmp_path / "downloads").iterdir()] == ["artifacts"]


def test_a_failed_zip_install_also_leaves_no_operation_directory_behind(tmp_path):
    """失败路径不得留下空操作目录或已完成的内容寻址下载。"""

    bundle = zip_bytes({"unexpected/layout.txt": b"nope"})
    resolved = candidate("ffmpeg", [("ffmpeg.zip", bundle, "zip")])
    service = service_for(
        tmp_path, Provider(resolved), candidate_data(resolved, [bundle])
    )
    ready = service.check("ffmpeg")

    result = service.install(ready.operation_id)

    assert result.phase is OperationPhase.FAILED
    assert not (tmp_path / "downloads" / ready.operation_id).exists()
    assert (tmp_path / "downloads" / "artifacts").is_dir()
    assert not (tmp_path / "downloads" / "artifacts" / digest(bundle)).exists()


@pytest.mark.serial
def test_cancelling_while_waiting_for_the_artifact_lock_reports_a_cancel(tmp_path):
    """N-18：等待另一方持有的 artifact lock 时，取消必须立刻生效。

    等待方过去只在拿到锁之后才检查取消：持锁方还在下载 3 GB 时，界面上的取消
    只能把状态挪到 ``CANCELLING``，线程照旧等到锁释放。
    """

    payload = b"component"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    entered = threading.Event()
    release = threading.Event()
    second_results = []

    def blocking_installer(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return install_component_files(*args, **kwargs)

    common = {
        "downloads_dir": tmp_path / "downloads",
        "packages_dir": tmp_path / "packages",
        "active_dir": tmp_path / "active",
        "health_check": lambda _package: True,
    }
    first_service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [payload])),
        installer=blocking_installer,
        **common,
    )
    second_service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [payload])),
        installer=lambda *_args, **_kwargs: None,
        **common,
    )
    first_id = first_service.check("yt-dlp").operation_id
    second_id = second_service.check("yt-dlp").operation_id
    first = threading.Thread(target=lambda: first_service.install(first_id))
    second = threading.Thread(
        target=lambda: second_results.append(second_service.install(second_id))
    )
    try:
        first.start()
        assert entered.wait(5)
        second.start()
        second.join(0.3)
        assert second.is_alive()

        started = time.monotonic()
        second_service.cancel(second_id)
        second.join(5)
        elapsed = time.monotonic() - started
    finally:
        release.set()
        first.join(5)
        second.join(5)

    assert second_results[0].phase is OperationPhase.CANCELLED
    assert elapsed < 0.5


def test_a_complete_cached_artifact_consumes_no_download_space(tmp_path):
    """N-19：完整且摘要正确的缓存不产生新增下载字节，不能占下载空间预算。"""

    payload = b"yt-dlp-binary"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    downloads = tmp_path / "downloads"
    artifacts = downloads / "artifacts"
    artifacts.mkdir(parents=True)
    (artifacts / digest(payload)).write_bytes(payload)

    service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [payload])),
        downloads_dir=downloads,
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        disk_usage=lambda path: types.SimpleNamespace(
            free=0 if Path(path) == downloads else 1_000_000_000
        ),
        health_check=lambda _package: True,
    )

    result = service.install(service.check("yt-dlp").operation_id)

    assert result.phase is OperationPhase.COMPLETE, result.error
    assert read_active_package(
        "yt-dlp", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
    ) is not None


def test_only_the_missing_artifacts_count_towards_the_download_budget(tmp_path):
    """一半缓存命中时，门禁只按缺失的那一半要求空间。"""

    cached = b"c" * 400
    missing = b"m" * 100
    resolved = candidate(
        "ffmpeg",
        [("ffmpeg.exe", cached, "direct"), ("ffprobe.exe", missing, "direct")],
    )
    downloads = tmp_path / "downloads"
    artifacts = downloads / "artifacts"
    artifacts.mkdir(parents=True)
    (artifacts / digest(cached)).write_bytes(cached)
    free = [len(missing)]

    def disk_usage(path):
        return types.SimpleNamespace(
            free=free[0] if Path(path) == downloads else 1_000_000_000
        )

    def service_with(free_download_bytes):
        free[0] = free_download_bytes
        return ComponentService(
            Provider(resolved),
            download=Downloader(candidate_data(resolved, [cached, missing])),
            downloads_dir=downloads,
            packages_dir=tmp_path / "packages",
            active_dir=tmp_path / "active",
            disk_usage=disk_usage,
            health_check=lambda _package: True,
        )

    tight = service_with(len(missing) - 1)
    refused = tight.install(tight.check("ffmpeg").operation_id)
    assert refused.phase is OperationPhase.FAILED
    assert "Insufficient disk space before download" in refused.error
    assert f"requires {len(missing):,} bytes" in refused.error

    exact = service_with(len(missing))
    result = exact.install(exact.check("ffmpeg").operation_id)
    assert result.phase is OperationPhase.COMPLETE, result.error


def test_a_corrupt_cached_artifact_still_costs_its_full_download_budget(tmp_path):
    """缓存文件在，但摘要不对：它必须重下，空间也必须照常预留。"""

    payload = b"yt-dlp-binary"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    downloads = tmp_path / "downloads"
    artifacts = downloads / "artifacts"
    artifacts.mkdir(parents=True)
    (artifacts / digest(payload)).write_bytes(b"x" * len(payload))

    service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [payload])),
        downloads_dir=downloads,
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        disk_usage=lambda path: types.SimpleNamespace(
            free=0 if Path(path) == downloads else 1_000_000_000
        ),
        health_check=lambda _package: True,
    )

    result = service.install(service.check("yt-dlp").operation_id)

    assert result.phase is OperationPhase.FAILED
    assert "Insufficient disk space before download" in result.error


@pytest.mark.serial
def test_the_commit_region_is_observable_as_not_cancellable(tmp_path):
    """N-20：提交区必须出现在 snapshot 上，界面不该自己按相位猜。"""

    payload = b"component"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    entered = threading.Event()
    release = threading.Event()
    observed = []

    def blocking_installer(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return install_component_files(*args, **kwargs)

    service = ComponentService(
        Provider(resolved),
        download=Downloader(candidate_data(resolved, [payload])),
        installer=blocking_installer,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
        callback=observed.append,
        health_check=lambda _package: True,
    )
    operation_id = service.check("yt-dlp").operation_id
    outcomes = []
    worker = threading.Thread(
        target=lambda: outcomes.append(service.install(operation_id))
    )
    try:
        worker.start()
        assert entered.wait(5)

        committing = service.snapshot(operation_id)
        assert committing.phase is OperationPhase.INSTALLING
        assert committing.committing is True
        assert committing.cancellable is False
    finally:
        release.set()
        worker.join(5)

    assert outcomes[0].phase is OperationPhase.COMPLETE
    # 提交区的开始必须被广播出去，否则界面永远看不到它。
    assert any(
        snapshot.phase is OperationPhase.INSTALLING and snapshot.committing
        for snapshot in observed
    )
    assert all(
        snapshot.cancellable
        for snapshot in observed
        if snapshot.phase in {OperationPhase.DOWNLOADING, OperationPhase.VERIFYING}
    )


# ---------------------------------------------------------------------------
# Stage 6: cancellation-aware provider protocol compatibility
# ---------------------------------------------------------------------------


def test_service_passes_the_operation_token_to_the_official_provider(tmp_path):
    payload = b"tool"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])

    class TokenAwareProvider:
        def __init__(self):
            self.tokens = []

        def resolve(self, component_id, *, cancellation_token=None):
            assert component_id == "yt-dlp"
            self.tokens.append(cancellation_token)
            return resolved

    provider = TokenAwareProvider()
    service = ComponentService(
        provider,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    snapshot = service.check("yt-dlp")

    assert snapshot.phase is OperationPhase.READY
    assert provider.tokens == [service._operations[snapshot.operation_id].token]
    assert isinstance(provider.tokens[0], CancellationToken)


def test_service_passes_selected_release_and_keeps_it_on_the_operation(tmp_path):
    payload = b"tool"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])

    class VersionAwareProvider:
        def __init__(self):
            self.calls = []

        def resolve(self, component_id, *, version=None, cancellation_token=None):
            self.calls.append((component_id, version, cancellation_token))
            return resolved

    provider = VersionAwareProvider()
    service = ComponentService(
        provider,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    snapshot = service.check("yt-dlp", version="2026.08.01")

    assert snapshot.phase is OperationPhase.READY
    assert snapshot.requested_version == "2026.08.01"
    assert provider.calls[0][0:2] == ("yt-dlp", "2026.08.01")
    assert provider.calls[0][2] is service._operations[snapshot.operation_id].token


def test_historical_version_install_replaces_current_package_and_keeps_request_identity(
    tmp_path,
):
    current_bytes = b"current release"
    historical_bytes = b"historical release"

    def direct_tool(version, payload, url):
        return ComponentCandidate(
            "yt-dlp",
            version,
            (
                ArtifactCandidate(
                    url=url,
                    filename="yt-dlp.exe",
                    sha256=digest(payload),
                    size=len(payload),
                    source_type="direct",
                ),
            ),
            SourceKind.OFFICIAL,
        )

    current = direct_tool(
        "current-v2", current_bytes, "https://downloads.example/current.exe"
    )
    historical = direct_tool(
        "old-v1", historical_bytes, "https://downloads.example/historical.exe"
    )

    class VersionAwareProvider:
        def __init__(self):
            self.calls = []

        def resolve(self, component_id, *, version=None, cancellation_token=None):
            self.calls.append((component_id, version, cancellation_token))
            return historical if version == "old-v1" else current

    provider = VersionAwareProvider()
    service = service_for(
        tmp_path,
        provider,
        {
            current.artifacts[0].url: current_bytes,
            historical.artifacts[0].url: historical_bytes,
        },
    )

    current_check = service.check("yt-dlp")
    current_installed = service.install(current_check.operation_id)
    assert current_installed.phase is OperationPhase.COMPLETE
    current_package = read_active_package(
        "yt-dlp", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
    )
    assert (current_package / "yt-dlp.exe").read_bytes() == current_bytes

    historical_check = service.check(
        "yt-dlp", version="old-v1", fallback_available=True
    )
    assert historical_check.phase is OperationPhase.READY
    assert historical_check.requested_version == "old-v1"
    assert historical_check.candidate.version == "old-v1"

    historical_installed = service.install(historical_check.operation_id)
    active_package = read_active_package(
        "yt-dlp", packages_dir=tmp_path / "packages", active_dir=tmp_path / "active"
    )
    receipt = json.loads(
        (active_package / "receipt.json").read_text(encoding="utf-8")
    )

    assert historical_installed.phase is OperationPhase.COMPLETE
    assert historical_installed.requested_version == "old-v1"
    assert active_package.name == "old-v1"
    assert (active_package / "yt-dlp.exe").read_bytes() == historical_bytes
    assert receipt["version"] == "old-v1"
    assert not current_package.exists()
    assert [call[1] for call in provider.calls] == [None, "old-v1"]


def test_selected_release_failure_never_enters_fallback_consent(tmp_path):
    fallback_calls = []

    class VersionAwareProvider:
        def resolve(self, component_id, *, version=None, cancellation_token=None):
            assert component_id == "yt-dlp"
            assert version == "old-tag"
            raise RuntimeError("historical release unavailable")

    def fallback_factory(**kwargs):
        fallback_calls.append(kwargs)
        raise AssertionError("historical release checks must not use fallback")

    service = ComponentService(
        VersionAwareProvider(),
        fallback_provider_factory=fallback_factory,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    snapshot = service.check(
        "yt-dlp", version="old-tag", fallback_available=True
    )

    assert snapshot.phase is OperationPhase.FAILED
    assert snapshot.requested_version == "old-tag"
    assert fallback_calls == []


def test_version_history_passes_the_callers_cancellation_token(tmp_path):
    calls = []

    class VersionHistoryProvider:
        def available_versions(self, component_id, *, cancellation_token=None):
            calls.append((component_id, cancellation_token))
            return ()

    service = ComponentService(
        VersionHistoryProvider(),
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )
    token = CancellationToken()

    assert service.available_versions("yt-dlp", cancellation_token=token) == ()
    assert calls == [("yt-dlp", token)]


def test_cancelled_version_history_does_not_call_the_provider(tmp_path):
    calls = []

    class VersionHistoryProvider:
        def available_versions(self, component_id, *, cancellation_token=None):
            calls.append(component_id)
            return ()

    service = ComponentService(
        VersionHistoryProvider(),
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )
    token = CancellationToken()
    token.cancel()

    with pytest.raises(DownloadCancelled):
        service.available_versions("yt-dlp", cancellation_token=token)

    assert calls == []


def test_service_passes_the_same_operation_token_to_the_fallback_provider(tmp_path):
    payload = b"fallback"
    resolved = candidate(
        "yt-dlp",
        [("yt-dlp.exe", payload, "direct")],
        source_kind=SourceKind.FALLBACK,
    )

    class TokenAwareFallback:
        def __init__(self):
            self.tokens = []

        def resolve(self, component_id, *, cancellation_token=None):
            assert component_id == "yt-dlp"
            self.tokens.append(cancellation_token)
            return resolved

    fallback = TokenAwareFallback()
    service = ComponentService(
        Provider(RuntimeError("official down")),
        fallback_provider_factory=lambda *, user_consented: fallback,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )
    waiting = service.check("yt-dlp", fallback_available=True)

    snapshot = service.approve_fallback(waiting.operation_id)

    assert snapshot.phase is OperationPhase.READY
    assert fallback.tokens == [service._operations[snapshot.operation_id].token]
    assert isinstance(fallback.tokens[0], CancellationToken)


def test_provider_cancellation_ends_cancelled_without_offering_fallback(tmp_path):
    factory_calls = []

    class CancellingProvider:
        def resolve(self, component_id, *, cancellation_token=None):
            assert component_id == "yt-dlp"
            cancellation_token.cancel()
            raise DownloadCancelled("provider discovery cancelled")

    def fallback_factory(**kwargs):
        factory_calls.append(kwargs)
        raise AssertionError("cancelled discovery must not enter fallback consent")

    service = ComponentService(
        CancellingProvider(),
        fallback_provider_factory=fallback_factory,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    snapshot = service.check("yt-dlp", fallback_available=True)

    assert snapshot.phase is OperationPhase.CANCELLED
    assert snapshot.error == "provider discovery cancelled"
    assert factory_calls == []


def test_legacy_provider_signature_remains_supported(tmp_path):
    payload = b"tool"
    resolved = candidate("yt-dlp", [("yt-dlp.exe", payload, "direct")])
    provider = Provider(resolved)
    service = ComponentService(
        provider,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    snapshot = service.check("yt-dlp")

    assert snapshot.phase is OperationPhase.READY
    assert provider.calls == ["yt-dlp"]


def test_provider_internal_type_error_is_not_mistaken_for_a_legacy_signature(
    tmp_path,
):
    class BrokenProvider:
        def __init__(self):
            self.calls = []

        def resolve(self, component_id, *, cancellation_token=None):
            self.calls.append((component_id, cancellation_token))
            raise TypeError("provider implementation bug")

    provider = BrokenProvider()
    service = ComponentService(
        provider,
        downloads_dir=tmp_path / "downloads",
        packages_dir=tmp_path / "packages",
        active_dir=tmp_path / "active",
    )

    snapshot = service.check("yt-dlp", fallback_available=True)

    assert snapshot.phase is OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT
    assert snapshot.error == "provider implementation bug"
    assert len(provider.calls) == 1
    assert isinstance(provider.calls[0][1], CancellationToken)
