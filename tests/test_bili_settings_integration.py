"""统一视频投稿页的可复用设置与完整用户设置回归测试。"""

from __future__ import annotations

import json

import pytest

from gui.main_window import MainWindow
from media_source.embedded_metadata import VideoMetadata
from media_sink.settings import (
    DEFAULT_UPLOAD_SETTINGS,
    upload_settings_to_mapping,
)
from subforge_app.user_settings import UserSettingsStore, default_user_settings


def test_bili_upload_defaults_are_part_of_complete_user_settings() -> None:
    assert default_user_settings()["bili_upload"] == upload_settings_to_mapping(
        DEFAULT_UPLOAD_SETTINGS
    )


def test_bili_upload_section_is_normalized_and_prunes_unknown_keys() -> None:
    store = UserSettingsStore()
    data = store.load()
    data["bili_upload"] = {
        "default_tid": "24",
        "default_copyright": 9,
        "default_tags": [" 动画 ", "动画", "MAD"],
        "default_source": " https://example.test/source ",
        "line": "invalid-line",
        "threads": 99,
        "credential_dir": "state/custom-bili",
        "retired": "drop-me",
    }

    store.save(data)
    section = store.load()["bili_upload"]

    assert section == {
        "default_tid": 24,
        "default_copyright": 2,
        "default_tags": ["动画", "动画", "MAD"],
        "default_source": "https://example.test/source",
        "line": "AUTO",
        "threads": 16,
        "credential_dir": "state/custom-bili",
    }


@pytest.mark.serial
@pytest.mark.parametrize("auto_title", [False, True])
def test_main_window_persists_unified_submission_defaults_without_session_content(
    qtbot, monkeypatch, tmp_path, auto_title
) -> None:
    store = UserSettingsStore()
    initial = store.load()
    initial["future_settings"] = {"marker": "keep-complete-structure"}
    initial["bili_recommendations"]["auto_title"] = auto_title
    store.save(initial)

    window = MainWindow()
    qtbot.addWidget(window)
    page = window.bili_upload_page
    monkeypatch.setattr(page, "_launch_media_discovery", lambda *_args: None)
    page.apply_video_form_settings(
        {
            "title_template": "【${TRtitle}】",
            "description_template": "${desc}",
            "tag_groups": [
                '{"name":"常用","tags":["${name}"],"default":true}'
            ],
        }
    )
    page.record_metadata(
        VideoMetadata(
            key="https://example.test/session-only",
            title="Session source title",
            description="Session source description",
            source_url="https://example.test/session-only",
            uploader="Uploader",
            media_path="",
            origin="online",
        )
    )
    page.archive_form.title_edit.setText("Session final title")
    page.archive_form.video_path_edit.setText(str(tmp_path / "session-only.mp4"))
    expected_video_form = page.serialize_video_form_settings()
    expected_upload = page.serialize_settings()

    window._save_ui_settings()

    saved = store.load()
    assert saved["video_form"] == expected_video_form
    assert saved["bili_upload"] == expected_upload
    assert saved["future_settings"] == {"marker": "keep-complete-structure"}
    # Qt edits its three exposed recommendation choices without clearing the
    # explicit title request choice saved by the optional WinUI front end.
    assert saved["bili_recommendations"]["auto_title"] is auto_title
    serialized = json.dumps(saved, ensure_ascii=False)
    for session_value in (
        "Session source title",
        "Session source description",
        "Session final title",
        "https://example.test/session-only",
        str(tmp_path / "session-only.mp4"),
    ):
        assert session_value not in serialized
    window.close()
