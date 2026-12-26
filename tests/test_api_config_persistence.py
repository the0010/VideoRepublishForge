from __future__ import annotations

import logging
import json
import os
from pathlib import Path

import pytest

from core.llm.types import (
    APIConfig,
    PROVIDER_CODEX_LOCAL,
    PROVIDER_LM_STUDIO,
    PROVIDER_NVIDIA_NIM,
    PROVIDER_OPENAI_COMPATIBLE,
    PROVIDER_OPENCODE_LOCAL,
    PROVIDER_OPENCODE_ZEN,
    REQUEST_ENDPOINT_CHAT,
    REQUEST_ENDPOINT_EXACT,
    REQUEST_ENDPOINT_RESPONSES,
    build_backup_config,
    resolved_backup_provider,
)
from gui.api_settings_form import ApiSettingsForm


def test_endpoint_selections_persist_for_main_and_backup(tmp_path: Path, qtbot) -> None:
    path = tmp_path / "api_config.json"
    config = APIConfig(
        base_url="https://main.example/v1",
        backup_provider=PROVIDER_OPENAI_COMPATIBLE,
        backup_base_url="https://backup.example/v1",
    )
    form = ApiSettingsForm(config)
    qtbot.addWidget(form)
    form.config_changed.connect(lambda: config.save(str(path)))

    assert config.request_endpoint == REQUEST_ENDPOINT_CHAT
    form.request_endpoint_combo.setCurrentText("自动补充 /v1/responses")
    form.backup_request_endpoint_combo.setCurrentText("直接使用填写地址")

    assert config.request_endpoint == REQUEST_ENDPOINT_RESPONSES
    assert config.backup_request_endpoint == REQUEST_ENDPOINT_EXACT
    loaded = APIConfig.load(str(path))
    assert loaded.request_endpoint == REQUEST_ENDPOINT_RESPONSES
    assert loaded.backup_request_endpoint == REQUEST_ENDPOINT_EXACT
    form.shutdown()


def test_previous_full_urls_load_as_exact_endpoint(tmp_path: Path) -> None:
    path = tmp_path / "api_config.json"
    path.write_text(json.dumps({
        "base_url": "https://main.example/v1/chat/completions",
        "backup_base_url": "https://backup.example/v1/responses",
    }), encoding="utf-8")

    loaded = APIConfig.load(str(path))

    assert loaded.request_endpoint == REQUEST_ENDPOINT_EXACT
    assert loaded.backup_request_endpoint == REQUEST_ENDPOINT_EXACT


def test_api_config_save_replaces_the_file_atomically(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "api_config.json"
    original = APIConfig(model="old-model", api_key="old-secret")
    original.save(str(path))
    old_bytes = path.read_bytes()

    def fail_replace(source, destination):
        assert Path(destination) == path
        assert Path(source).parent == path.parent
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", fail_replace)

    with pytest.raises(OSError, match="replace failure"):
        APIConfig(model="new-model", api_key="new-secret").save(str(path))

    assert path.read_bytes() == old_bytes
    assert APIConfig.load(str(path)) == original
    assert list(tmp_path.glob("*.tmp")) == []


def test_codex_api_config_is_ready_without_url_and_round_trips_cli_and_backup_provider(
    tmp_path: Path,
) -> None:
    path = tmp_path / "api_config.json"
    config = APIConfig(
        provider=PROVIDER_CODEX_LOCAL,
        model="gpt-6-luna",
        codex_cli_path=r"C:\\Codex\\codex.exe",
        backup_enabled=True,
        backup_provider=PROVIDER_OPENAI_COMPATIBLE,
        backup_base_url="https://backup.example/v1",
        backup_model="backup-model",
    )

    assert config.is_ready()
    config.save(str(path))
    loaded = APIConfig.load(str(path))

    assert loaded.provider == PROVIDER_CODEX_LOCAL
    assert loaded.codex_cli_path == config.codex_cli_path
    assert loaded.backup_provider == PROVIDER_OPENAI_COMPATIBLE
    assert loaded.is_ready()


def test_codex_legacy_primary_backup_and_provider_tables_normalize_without_losing_values(tmp_path):
    legacy = "Codex (local)"
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({
        "provider": legacy, "model": "explicit-old-model", "backup_enabled": True,
        "backup_provider": legacy, "backup_model": "explicit-backup-model",
        "provider_api_keys": {legacy: "synthetic-key"},
        "backup_provider_api_keys": {legacy: "synthetic-backup"},
        "backup_provider_base_urls": {legacy: "https://retained.invalid"},
    }), encoding="utf-8")
    config = APIConfig.load(str(path))
    assert config.provider == config.backup_provider == PROVIDER_CODEX_LOCAL
    assert config.model == "explicit-old-model" and config.backup_model == "explicit-backup-model"
    assert config.provider_api_keys == {PROVIDER_CODEX_LOCAL: "synthetic-key"}
    assert config.backup_provider_api_keys == {PROVIDER_CODEX_LOCAL: "synthetic-backup"}
    assert config.backup_provider_base_urls == {PROVIDER_CODEX_LOCAL: "https://retained.invalid"}
    assert build_backup_config(config).provider == PROVIDER_CODEX_LOCAL
    assert build_backup_config(config).model == "explicit-backup-model"
    config.save(str(path))
    assert legacy not in path.read_text(encoding="utf-8")


def test_codex_blank_model_is_ready_for_primary_and_backup_and_migrates_direct_callers():
    from core.llm.types import has_backup_configuration

    config = APIConfig(provider="Codex (local)", backup_provider="Codex (local)", backup_enabled=True)
    assert config.is_ready() and has_backup_configuration(config)
    assert build_backup_config(config).is_ready()
    assert config.provider == config.backup_provider == PROVIDER_CODEX_LOCAL
    assert not APIConfig(provider=PROVIDER_OPENCODE_LOCAL).is_ready()


@pytest.mark.parametrize("invalid", [None, 123, ["not-a-model"]])
def test_codex_follow_config_accepts_empty_text_but_not_malformed_model_values(invalid):
    from core.llm.types import has_backup_configuration

    config = APIConfig(provider=PROVIDER_CODEX_LOCAL, model=invalid,
                       backup_provider=PROVIDER_CODEX_LOCAL, backup_model=invalid, backup_enabled=True)
    assert not config.is_ready()
    assert not has_backup_configuration(config)


def test_codex_qt_primary_and_backup_switch_to_following_cli_model(qtbot):
    config = APIConfig(provider=PROVIDER_OPENAI_COMPATIBLE, model="old", backup_model="old-backup")
    form = ApiSettingsForm(config)
    qtbot.addWidget(form)
    form.provider_combo.setCurrentText(PROVIDER_CODEX_LOCAL)
    form.backup_enabled_chk.setChecked(True)
    form.backup_provider_combo.setCurrentText(PROVIDER_CODEX_LOCAL)
    assert config.model == config.backup_model == ""
    assert config.provider == config.backup_provider == PROVIDER_CODEX_LOCAL
    assert form.codex_cli_card.isHidden() is False
    assert form.backup_base_url_card.isHidden()
    assert "CC Switch" in form.codex_cli_path_edit.toolTip()
    form.shutdown()


def test_codex_qt_blank_models_survive_loading_and_fetch_with_saved_custom_models(qtbot):
    config = APIConfig(provider=PROVIDER_CODEX_LOCAL, backup_provider=PROVIDER_CODEX_LOCAL,
                       backup_enabled=True, custom_models=["old-openai-model"])
    form = ApiSettingsForm(config)
    qtbot.addWidget(form)
    assert form.model_picker.current_model() == form.backup_model_picker.current_model() == ""
    for picker in (form.model_picker, form.backup_model_picker):
        picker._on_fetch_done(["current-flash-model"])
        assert picker.current_model() == ""
    assert config.model == config.backup_model == ""
    for combo in (form.provider_combo, form.backup_provider_combo):
        assert combo.width() >= combo.fontMetrics().horizontalAdvance(PROVIDER_CODEX_LOCAL) + 40
    form.shutdown()


def test_winui_api_service_accepts_legacy_names_and_exposes_only_canonical_provider(tmp_path):
    from subforge_app.application.api_config import ApiConfigService

    service = ApiConfigService(str(tmp_path / "api.json"), config=APIConfig(model="http-model", backup_model="http-backup"))
    result = service.update({"expected_revision": 0, "changes": {
        "provider": "Codex (local)", "backup_provider": "Codex (local)", "backup_enabled": True,
    }})
    assert result["config"]["provider"] == result["config"]["backup_provider"] == PROVIDER_CODEX_LOCAL
    assert result["config"]["model"] == result["config"]["backup_model"] == ""
    assert result["ready"]
    names = [p["name"] for p in result["providers"]]
    assert PROVIDER_CODEX_LOCAL in names and "Codex (local)" not in names


@pytest.mark.parametrize("provider", [PROVIDER_OPENAI_COMPATIBLE, PROVIDER_OPENCODE_ZEN])
@pytest.mark.parametrize("model", ["deepseek-v4.1-flash-free", "big-pickle", "z-ai/glm-5.3-flash"])
def test_zen_http_config_keeps_models_credentials_and_backup(tmp_path, provider, model):
    path = tmp_path / "api_config.json"
    original = APIConfig(
        provider=provider, base_url="https://opencode.ai/zen/v1/",
        api_key="primary-key", model=model,
        provider_api_keys={PROVIDER_NVIDIA_NIM: "cached-nvidia-key"},
        backup_enabled=True, backup_provider=provider,
        backup_base_url="https://opencode.ai/zen/v1", backup_model=model,
        backup_api_key="backup-key",
        backup_provider_api_keys={PROVIDER_NVIDIA_NIM: "cached-backup-key"},
    )
    original.save(str(path))
    loaded = APIConfig.load(str(path))
    assert loaded.provider == loaded.backup_provider == PROVIDER_OPENCODE_ZEN
    assert (loaded.base_url, loaded.api_key, loaded.model) == (
        original.base_url, original.api_key, original.model,
    )
    assert loaded.provider_api_keys == original.provider_api_keys
    assert loaded.backup_provider_api_keys == original.backup_provider_api_keys
    backup = build_backup_config(loaded)
    assert backup.provider == PROVIDER_OPENCODE_ZEN
    assert (backup.base_url, backup.api_key, backup.model) == (
        original.backup_base_url, original.backup_api_key, original.backup_model,
    )
    loaded.save(str(path))
    assert APIConfig.load(str(path)) == loaded


@pytest.mark.parametrize("base_url", [
    "http://opencode.ai/zen/v1", "https://sub.opencode.ai/zen/v1",
    "https://evilopencode.ai/zen/v1", "https://opencode.ai.evil/zen/v1",
    "https://opencode.ai/zen/v1.evil", "https://opencode.ai/zen/v1?query=1",
    "https://opencode.ai/zen/v1#fragment", "https://user@opencode.ai/zen/v1",
])
def test_zen_recognition_requires_exact_official_https_root(tmp_path, base_url):
    path = tmp_path / "api_config.json"
    original = APIConfig(base_url=base_url, api_key="keep-key", model="big-pickle")
    original.save(str(path))
    assert APIConfig.load(str(path)) == original


def test_zen_recognition_preserves_inherited_non_zen_backup(tmp_path):
    path = tmp_path / "api_config.json"
    original = APIConfig(
        base_url="https://opencode.ai/zen/v1", model="big-pickle",
        backup_enabled=True, backup_base_url="https://backup.example/v1",
        backup_model="backup-model", backup_api_key="backup-key",
    )
    original.save(str(path))
    loaded = APIConfig.load(str(path))
    assert loaded.provider == PROVIDER_OPENCODE_ZEN
    assert resolved_backup_provider(loaded) == PROVIDER_OPENAI_COMPATIBLE
    assert build_backup_config(loaded).api_key == "backup-key"


@pytest.mark.parametrize("provider", [PROVIDER_NVIDIA_NIM, PROVIDER_OPENCODE_LOCAL])
def test_zen_restoration_does_not_change_explicit_other_providers(tmp_path, provider):
    path = tmp_path / "api_config.json"
    config = APIConfig(provider=provider, base_url="https://opencode.ai/zen/v1", model="opencode/big-pickle")
    config.save(str(path))
    assert APIConfig.load(str(path)) == config


def test_zen_selection_and_keys_survive_switching_local_and_restart(tmp_path, qtbot):
    path = tmp_path / "api_config.json"
    config = APIConfig()
    form = ApiSettingsForm(config)
    qtbot.addWidget(form)
    try:
        form.provider_combo.setCurrentText(PROVIDER_OPENCODE_ZEN)
        assert config.base_url == "https://opencode.ai/zen/v1"
        assert config.model == "deepseek-v4-flash-free"
        assert not form.base_url_card.isHidden() and not form.api_key_card.isHidden()
        assert form.opencode_cli_card.isHidden()
        form.api_key_edit.setText("zen-key")
        form.api_key_edit.editingFinished.emit()
        form.provider_combo.setCurrentText(PROVIDER_OPENCODE_LOCAL)
        assert config.api_key == ""
        form.provider_combo.setCurrentText(PROVIDER_OPENCODE_ZEN)
        assert form.api_key_edit.text() == "zen-key"
        form.backup_enabled_chk.setChecked(True)
        form.backup_provider_combo.setCurrentText(PROVIDER_OPENCODE_ZEN)
        form.backup_api_key_edit.setText("backup-zen-key")
        form.backup_api_key_edit.editingFinished.emit()
        form.backup_provider_combo.setCurrentText(PROVIDER_OPENCODE_LOCAL)
        assert form.backup_api_key_edit.text() == ""
        form.backup_provider_combo.setCurrentText(PROVIDER_OPENCODE_ZEN)
        assert form.backup_api_key_edit.text() == "backup-zen-key"
        config.save(str(path))
        loaded = APIConfig.load(str(path))
        assert loaded.provider == loaded.backup_provider == PROVIDER_OPENCODE_ZEN
        assert loaded.api_key == "zen-key" and loaded.backup_api_key == "backup-zen-key"
    finally:
        form.shutdown()


def test_codex_primary_keeps_legacy_http_backup_and_explicit_codex_backup() -> None:
    legacy_http_backup = APIConfig(
        provider=PROVIDER_CODEX_LOCAL,
        model="gpt-6-luna",
        backup_enabled=True,
        backup_base_url="https://backup.example/v1",
        backup_api_key="backup-secret",
        backup_model="backup-model",
    )
    http_backup = build_backup_config(legacy_http_backup)
    assert http_backup.provider == PROVIDER_OPENAI_COMPATIBLE
    assert http_backup.base_url == "https://backup.example/v1"
    assert http_backup.api_key == "backup-secret"

    codex_backup = build_backup_config(
        APIConfig(
            provider=PROVIDER_OPENAI_COMPATIBLE,
            base_url="https://primary.example/v1",
            model="primary-model",
            backup_enabled=True,
            backup_provider=PROVIDER_CODEX_LOCAL,
            backup_base_url="https://stale.example/v1",
            backup_api_key="stale-secret",
            backup_model="gpt-6-astra",
            codex_cli_path="codex.exe",
        )
    )
    assert codex_backup.provider == PROVIDER_CODEX_LOCAL
    assert codex_backup.base_url == ""
    assert codex_backup.api_key == ""
    assert codex_backup.codex_cli_path == "codex.exe"
    assert codex_backup.model == "gpt-6-astra"


def test_corrupt_api_config_is_warned_and_preserved_for_diagnosis(
    tmp_path: Path, caplog
) -> None:
    path = tmp_path / "api_config.json"
    corrupt = b'{"api_key": "still-sensitive", broken'
    path.write_bytes(corrupt)

    with caplog.at_level(logging.WARNING, logger="core.llm.types"):
        loaded = APIConfig.load(str(path))

    diagnostic = tmp_path / "api_config.json.corrupt.bak"
    assert loaded == APIConfig()
    assert "API 配置加载失败" in caplog.text
    assert str(path) in caplog.text
    assert diagnostic.read_bytes() == corrupt
    assert path.read_bytes() == corrupt


def test_api_form_edit_and_config_changed_save_preserve_github_token(
    tmp_path: Path, qtbot
) -> None:
    path = tmp_path / "api_config.json"
    APIConfig(
        base_url="https://old.example/v1",
        model="old-model",
        github_token="github-secret",
    ).save(str(path))
    loaded = APIConfig.load(str(path))
    form = ApiSettingsForm(loaded)
    qtbot.addWidget(form)
    saves = []

    def save_config() -> None:
        loaded.save(str(path))
        saves.append(True)

    form.config_changed.connect(save_config)
    form.base_url_edit.setText("https://new.example/v1")
    form.base_url_edit.editingFinished.emit()

    assert saves == [True]
    reloaded = APIConfig.load(str(path))
    assert reloaded.base_url == "https://new.example/v1"
    assert reloaded.github_token == "github-secret"


def _model_names(picker) -> list[str]:
    return [picker.combo.itemText(index) for index in range(picker.combo.count())]


def test_api_form_can_remove_all_persisted_models_from_both_pickers(qtbot) -> None:
    """清空按钮移除整份用户模型列表，且不能留下主/备用 UI 不一致。"""
    config = APIConfig(
        model="primary-custom",
        backup_model="backup-custom",
        custom_models=["primary-custom", "backup-custom", "gpt-4o"],
    )
    form = ApiSettingsForm(config)
    qtbot.addWidget(form)
    saved: list[list[str]] = []
    form.config_changed.connect(lambda: saved.append(list(config.custom_models)))

    form.model_picker._on_delete_all()

    for picker in (form.model_picker, form.backup_model_picker):
        names = _model_names(picker)
        assert "primary-custom" not in names
        assert "backup-custom" not in names
        assert "gpt-4o" not in names
    assert config.custom_models == []
    assert saved == [[]]
    assert form.model_picker.status_label.text() == "已移除 3 个模型"


def test_api_form_has_no_builtin_model_presets(qtbot) -> None:
    form = ApiSettingsForm(APIConfig())
    qtbot.addWidget(form)

    assert _model_names(form.model_picker) == []
    assert _model_names(form.backup_model_picker) == []


def test_api_form_keeps_configured_model_when_it_is_not_in_the_list(qtbot) -> None:
    form = ApiSettingsForm(APIConfig(model="configured-but-unlisted"))
    qtbot.addWidget(form)

    assert _model_names(form.model_picker) == []
    assert form.model_picker.current_model() == "configured-but-unlisted"


def test_api_form_codex_provider_hides_http_fields_and_restores_other_provider_state(
    qtbot,
) -> None:
    config = APIConfig(
        base_url="https://gateway.example/v1",
        api_key="sk-user-secret",
        model="openai-model",
        try_reasoning_effort=True,
        reasoning_effort="none",
    )
    form = ApiSettingsForm(config)
    qtbot.addWidget(form)

    form.provider_combo.setCurrentText(PROVIDER_CODEX_LOCAL)
    assert config.provider == PROVIDER_CODEX_LOCAL
    assert config.model == ""
    assert config.is_ready()
    assert config.api_key == ""
    assert config.provider_api_keys[PROVIDER_OPENAI_COMPATIBLE] == "sk-user-secret"
    assert form.base_url_card.isHidden()
    assert form.api_key_card.isHidden()
    assert form.reasoning_effort_combo.currentText() == "low"
    assert form.backup_provider_combo.currentText() == PROVIDER_OPENAI_COMPATIBLE

    from core.llm.codex_app_server import CodexModel

    form._codex_catalogs["main"] = {
        "gpt-6-luna": CodexModel(
            "gpt-6-luna", "GPT-6-Luna", ("low", "medium", "high", "xhigh", "max"), "medium"
        ),
        "gpt-6-astra": CodexModel(
            "gpt-6-astra",
            "GPT-6-Astra",
            ("low", "medium", "high", "xhigh", "max", "ultra"),
            "medium",
        ),
    }
    form.model_picker.combo.setText("gpt-6-astra")
    form.try_reasoning_chk.setChecked(True)
    form._sync_codex_efforts()
    assert [
        form.reasoning_effort_combo.itemText(index)
        for index in range(form.reasoning_effort_combo.count())
    ] == ["low", "medium", "high", "xhigh", "max", "ultra"]
    form.reasoning_effort_combo.setCurrentText("ultra")

    form.provider_combo.setCurrentText(PROVIDER_OPENAI_COMPATIBLE)
    assert form.api_key_edit.text() == "sk-user-secret"
    assert form.reasoning_effort_combo.findText("none") >= 0
    assert form.reasoning_effort_combo.currentText() == "none"


def test_api_form_remove_all_reports_when_no_custom_models_exist(qtbot) -> None:
    form = ApiSettingsForm(APIConfig())
    qtbot.addWidget(form)
    saved: list[bool] = []
    form.config_changed.connect(lambda: saved.append(True))

    form.model_picker._on_delete_all()

    assert saved == []
    assert form.model_picker.status_label.text() == "列表中没有可移除的模型"


def test_main_provider_keys_remain_separate_after_restart(tmp_path: Path, qtbot) -> None:
    path = tmp_path / "api_config.json"
    config = APIConfig(
        provider=PROVIDER_OPENAI_COMPATIBLE,
        base_url="https://first.example/v1",
        api_key="sk-primary",
        model="model",
    )
    form = ApiSettingsForm(config)
    qtbot.addWidget(form)
    form.config_changed.connect(lambda: config.save(str(path)))

    form.provider_combo.setCurrentText(PROVIDER_NVIDIA_NIM)
    assert form.api_key_edit.text() == ""
    form.api_key_edit.setText("nvapi-second")
    form.api_key_edit.editingFinished.emit()
    form.provider_combo.setCurrentText(PROVIDER_OPENAI_COMPATIBLE)
    assert form.api_key_edit.text() == "sk-primary"
    form.shutdown()

    loaded = APIConfig.load(str(path))
    assert loaded.provider_api_keys[PROVIDER_NVIDIA_NIM] == "nvapi-second"
    reopened = ApiSettingsForm(loaded)
    qtbot.addWidget(reopened)
    reopened.provider_combo.setCurrentText(PROVIDER_NVIDIA_NIM)
    assert reopened.api_key_edit.text() == "nvapi-second"
    reopened.shutdown()


def test_backup_provider_restores_own_url_and_key_after_restart(tmp_path: Path, qtbot) -> None:
    path = tmp_path / "api_config.json"
    config = APIConfig(
        backup_provider=PROVIDER_OPENAI_COMPATIBLE,
        backup_base_url="https://custom.example/v1",
        backup_api_key="sk-custom",
        backup_model="backup-model",
    )
    form = ApiSettingsForm(config)
    qtbot.addWidget(form)
    form.config_changed.connect(lambda: config.save(str(path)))

    form.backup_provider_combo.setCurrentText(PROVIDER_NVIDIA_NIM)
    assert form.backup_base_url_edit.text() == "https://integrate.api.nvidia.com/v1"
    assert form.backup_api_key_edit.text() == ""
    form.backup_api_key_edit.setText("nvapi-backup")
    form.backup_api_key_edit.editingFinished.emit()
    form.backup_provider_combo.setCurrentText(PROVIDER_LM_STUDIO)
    assert form.backup_base_url_edit.text() == "http://localhost:1234/v1"
    assert form.backup_api_key_edit.text() == "lm-studio"
    form.backup_provider_combo.setCurrentText(PROVIDER_OPENAI_COMPATIBLE)
    assert form.backup_base_url_edit.text() == "https://custom.example/v1"
    assert form.backup_api_key_edit.text() == "sk-custom"
    form.shutdown()

    loaded = APIConfig.load(str(path))
    assert loaded.backup_provider_api_keys[PROVIDER_NVIDIA_NIM] == "nvapi-backup"
    reopened = ApiSettingsForm(loaded)
    qtbot.addWidget(reopened)
    reopened.backup_provider_combo.setCurrentText(PROVIDER_NVIDIA_NIM)
    assert reopened.backup_base_url_edit.text() == "https://integrate.api.nvidia.com/v1"
    assert reopened.backup_api_key_edit.text() == "nvapi-backup"
    reopened.shutdown()
