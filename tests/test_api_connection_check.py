"""The independent API check must remain usable without starting translation."""

from __future__ import annotations

import pytest

from core.llm.types import APIConfig, PROVIDER_CODEX_LOCAL, PROVIDER_OPENAI_COMPATIBLE
from gui.api_connection_check import ApiConnectionCheckCard


@pytest.mark.serial
def test_manual_check_probes_primary_and_backup_and_auto_toggle(qtbot, monkeypatch):
    seen = []

    def check(config, *, timeout=30):
        seen.append((config.base_url, timeout))

    monkeypatch.setattr("gui.api_connection_check.check_api_connection", check)
    config = APIConfig(
        provider=PROVIDER_OPENAI_COMPATIBLE,
        base_url="https://main.example.test/v1",
        model="main-model",
        backup_enabled=True,
        backup_provider=PROVIDER_OPENAI_COMPATIBLE,
        backup_base_url="https://backup.example.test/v1",
        backup_model="backup-model",
    )
    card = ApiConnectionCheckCard(config)
    qtbot.addWidget(card)
    try:
        card.auto_check_box.setChecked(False)
        assert config.auto_check_connection is False
        card.auto_check()
        assert seen == []

        card.run_check()
        qtbot.waitUntil(lambda: card._worker is None, timeout=5000)
        assert seen == [
            ("https://main.example.test/v1", 30),
            ("https://backup.example.test/v1", 30),
        ]
        assert "主 API：模型列表可访问（推理未验证）" in card.status_label.toolTip()
        assert "备用 API：模型列表可访问（推理未验证）" in card.status_label.toolTip()
    finally:
        card.shutdown()


@pytest.mark.serial
def test_codex_check_reports_local_setup_instead_of_claiming_remote_access(qtbot, monkeypatch):
    seen = []
    monkeypatch.setattr("gui.api_connection_check.check_api_connection", lambda c: seen.append(c.provider))
    config = APIConfig(provider=PROVIDER_CODEX_LOCAL, backup_provider=PROVIDER_CODEX_LOCAL, backup_enabled=True)
    card = ApiConnectionCheckCard(config)
    qtbot.addWidget(card)
    try:
        card.run_check()
        qtbot.waitUntil(lambda: card._worker is None, timeout=5000)
        assert seen == [PROVIDER_CODEX_LOCAL, PROVIDER_CODEX_LOCAL]
        assert "主 API：本机配置已读取（接口与推理未验证）" in card.status_label.toolTip()
        assert "备用 API：本机配置已读取（接口与推理未验证）" in card.status_label.toolTip()
    finally:
        card.shutdown()
