from __future__ import annotations

from subforge_app.components import COMPONENT_CATALOG, ComponentKind
from subforge_app.components.hunspell_catalog import INSTALLABLE_HUNSPELL_ENTRIES
from subforge_app.components.whisper_models import SUPPORTED_WHISPER_MODELS
from subforge_app.components.speech_models import SPEECH_MODEL_ENTRIES
from subforge_app.components.catalog import WHISPER_CUDA_ABI_MAJOR


EXPECTED_NON_HUNSPELL_COMPONENTS = {
    "yt-dlp",
    "ffmpeg",
    "deno",
    "pot-provider",
    "whisper-cpu",
    "whisper-cuda",
    "whisper-vad:silero",
} | {entry.component_id for entry in SPEECH_MODEL_ENTRIES}

try:
    from subforge_app.components.runtime_catalog import RUNTIME_PROFILES
except ImportError:
    RUNTIME_PROFILES = {}
EXPECTED_NON_HUNSPELL_COMPONENTS |= {
    profile.component_id for profile in RUNTIME_PROFILES.values()
}


def test_catalog_contains_first_component_batch_with_install_metadata():
    expected_hunspell = {entry.component_id for entry in INSTALLABLE_HUNSPELL_ENTRIES}
    expected_models = {entry.component_id for entry in SUPPORTED_WHISPER_MODELS}
    assert set(COMPONENT_CATALOG) == (
        EXPECTED_NON_HUNSPELL_COMPONENTS | expected_models | expected_hunspell
    )
    for component_id, spec in COMPONENT_CATALOG.items():
        assert spec.id == component_id
        assert spec.display_name
        assert spec.required_files
        assert spec.install_category
        assert not hasattr(spec, "checksum")


def test_catalog_describes_bundles_and_paired_dictionary_files():
    ffmpeg = COMPONENT_CATALOG["ffmpeg"]
    assert ffmpeg.kind is ComponentKind.BUNDLE
    assert "FFprobe" in ffmpeg.display_name
    assert [item.relative_path for item in ffmpeg.required_files] == [
        "ffmpeg.exe",
        "ffprobe.exe",
    ]
    assert ffmpeg.version_args == ("-version",)

    pot_provider = COMPONENT_CATALOG["pot-provider"]
    assert [item.relative_path for item in pot_provider.required_files] == [
        "bgutil-pot-provider.exe",
        "yt-dlp-plugins/bgutil-ytdlp-pot-provider/yt_dlp_plugins/extractor/getpot_bgutil.py",
        "yt-dlp-plugins/bgutil-ytdlp-pot-provider/yt_dlp_plugins/extractor/getpot_bgutil_http.py",
        "yt-dlp-plugins/bgutil-ytdlp-pot-provider/yt_dlp_plugins/extractor/getpot_bgutil_cli.py",
    ]

    dictionary = COMPONENT_CATALOG["hunspell:en_US"]
    assert dictionary.kind is ComponentKind.DICTIONARY
    assert {item.relative_path for item in dictionary.required_files} == {
        "en_US.dic",
        "en_US.aff",
    }


def test_every_installable_hunspell_pair_has_a_dynamic_component_spec():
    for entry in INSTALLABLE_HUNSPELL_ENTRIES:
        spec = COMPONENT_CATALOG[entry.component_id]
        assert spec.kind is ComponentKind.DICTIONARY
        assert {item.relative_path for item in spec.required_files} == {
            f"{entry.dictionary_id}.aff",
            f"{entry.dictionary_id}.dic",
        }


def test_every_supported_whisper_model_has_a_dynamic_component_spec():
    for entry in SUPPORTED_WHISPER_MODELS:
        spec = COMPONENT_CATALOG[entry.component_id]
        assert spec.kind is ComponentKind.MODEL
        assert [item.relative_path for item in spec.required_files] == [
            entry.local_filename
        ]
        assert spec.legacy_candidates == (f"Cpp/Models/{entry.local_filename}",)


def test_whisper_bundles_accept_old_and_multi_backend_cpu_layouts():
    for component_id in ("whisper-cpu", "whisper-cuda"):
        cpu = next(
            required
            for required in COMPONENT_CATALOG[component_id].required_files
            if required.relative_path == "ggml-cpu*.dll"
        )
        assert cpu.allow_multiple is True


def test_whisper_cuda_runtime_files_are_bound_to_the_catalog_abi():
    paths = {
        item.relative_path for item in COMPONENT_CATALOG["whisper-cuda"].required_files
    }

    assert WHISPER_CUDA_ABI_MAJOR == 12
    assert f"cudart64_{WHISPER_CUDA_ABI_MAJOR}.dll" in paths
    assert f"cublas64_{WHISPER_CUDA_ABI_MAJOR}.dll" in paths
    assert f"cublasLt64_{WHISPER_CUDA_ABI_MAJOR}.dll" in paths


def test_pot_provider_declares_both_real_layouts_without_changing_install_paths():
    """`relative_path` 必须继续是托管安装/receipt/健康检查用的那套扁平布局。

    README 的手工布局只能靠 `alt_relative_paths` 补一个查找位置；把它写进
    `relative_path` 会同时改掉 `service._extract_controlled_zip` 的落盘目标与
    `_package_required_files` 的健康检查判据。
    """
    from subforge_app.components import COMPONENT_CATALOG as CATALOG

    spec = CATALOG["pot-provider"]
    assert [item.relative_path for item in spec.required_files] == [
        "bgutil-pot-provider.exe",
        "yt-dlp-plugins/bgutil-ytdlp-pot-provider/yt_dlp_plugins/extractor/getpot_bgutil.py",
        "yt-dlp-plugins/bgutil-ytdlp-pot-provider/yt_dlp_plugins/extractor/getpot_bgutil_http.py",
        "yt-dlp-plugins/bgutil-ytdlp-pot-provider/yt_dlp_plugins/extractor/getpot_bgutil_cli.py",
    ]
    # 每个必需文件都恰好多出一个「README 布局」候选位置，且都相对同一个公共根 `tools/`。
    assert [item.alt_relative_paths for item in spec.required_files] == [
        ("pot-provider/bgutil-pot-provider.exe",),
        (
            "yt-dlp/yt-dlp-plugins/bgutil-ytdlp-pot-provider/"
            "yt_dlp_plugins/extractor/getpot_bgutil.py",
        ),
        (
            "yt-dlp/yt-dlp-plugins/bgutil-ytdlp-pot-provider/"
            "yt_dlp_plugins/extractor/getpot_bgutil_http.py",
        ),
        (
            "yt-dlp/yt-dlp-plugins/bgutil-ytdlp-pot-provider/"
            "yt_dlp_plugins/extractor/getpot_bgutil_cli.py",
        ),
    ]
    assert spec.legacy_candidates == ("tools/pot-provider", "tools")
    for item in spec.required_files:
        assert item.search_paths == (item.relative_path, *item.alt_relative_paths)


def test_required_file_rejects_escaping_alternatives():
    import pytest

    from subforge_app.components.models import RequiredFile

    with pytest.raises(ValueError):
        RequiredFile("a.exe", alt_relative_paths=("../a.exe",))
    with pytest.raises(ValueError):
        RequiredFile("a.exe", alt_relative_paths=("sub*dir/a.exe",))
    assert RequiredFile("a.exe").alt_relative_paths == ()
