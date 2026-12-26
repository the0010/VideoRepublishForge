"""``BiliSubtitleList`` / ``BiliSubtitleRow`` 的离线 Qt 用例。

不访问网络、不读项目 ``state/``；文件全部落在 ``tmp_path``。

这里盯住的核心是：语言下拉的取值必须是 ``media_sink.bili.subtitles`` 认证过的裸
ISO 639-1 代码。B站的字幕接口对 ``zh-CN`` / ``en-US`` 直接返回 ``79011 不合法的
语言``，而一个手写的下拉框最容易在这里悄悄写回 BCP-47。
"""

from __future__ import annotations

from gui.components import bili_subtitle_list as list_module
from gui.components.bili_subtitle_list import (
    LANGUAGE_CHOICES,
    SETTINGS_LANGUAGE_CODES,
    BiliSubtitleList,
    BiliSubtitleRow,
    subtitle_language_for,
)
from media_sink.bili.subtitles import VERIFIED_LANGUAGES
from media_sink.models import SubtitleTrack


def _list(qtbot) -> BiliSubtitleList:
    widget = BiliSubtitleList()
    qtbot.addWidget(widget)
    return widget


def _srt(tmp_path, name: str = "sub.srt") -> str:
    path = tmp_path / name
    path.write_text("1\n00:00:01,000 --> 00:00:02,000\n文本\n", encoding="utf-8")
    return str(path)


# ------------------------------------------------------------------ 语言代码


def test_language_choices_match_the_verified_set() -> None:
    codes = [code for code, _label in LANGUAGE_CHOICES]
    assert set(codes) == set(VERIFIED_LANGUAGES)
    assert len(codes) == len(set(codes))


def test_no_bcp47_code_can_be_selected() -> None:
    """回归钉：下拉里一旦出现 ``zh-CN``，投稿的字幕就会被静默地全部拒掉。"""
    codes = {code for code, _label in LANGUAGE_CHOICES}
    for rejected in ("zh-CN", "zh-Hans", "en-US", "zh-cn", "ai-zh"):
        assert rejected not in codes
    assert "zh" in codes, "简体中文是裸 zh"


def test_first_choice_is_simplified_chinese() -> None:
    assert LANGUAGE_CHOICES[0][0] == "zh"
    assert LANGUAGE_CHOICES[1][0] == "en"


# ---------------------------------------------------------------------- 行为


def test_starts_empty_so_uploads_do_not_wait_for_transcoding(qtbot) -> None:
    widget = _list(qtbot)
    assert widget.rows == ()
    assert widget.tracks() == ()
    assert "未添加字幕" in widget.hint_label.text()


def test_stable_object_names(qtbot) -> None:
    widget = _list(qtbot)
    row = widget.add_row()
    assert widget.add_button.objectName() == "biliSubtitleAddButton"
    assert widget.hint_label.objectName() == "biliSubtitleHintLabel"
    assert row.language_combo.objectName() == "biliSubtitleLanguageCombo"
    assert row.path_edit.objectName() == "biliSubtitlePathEdit"
    assert row.browse_button.objectName() == "biliSubtitleBrowseButton"
    assert row.remove_button.objectName() == "biliSubtitleRemoveButton"


def test_rows_without_a_path_are_not_tracks(qtbot, tmp_path) -> None:
    widget = _list(qtbot)
    widget.add_row()
    assert widget.tracks() == ()
    widget.rows[0].set_path(_srt(tmp_path))
    assert widget.tracks() == (SubtitleTrack(path=_srt(tmp_path), lan="zh"),)


def test_second_row_defaults_to_the_next_unused_language(qtbot) -> None:
    widget = _list(qtbot)
    first = widget.add_row()
    second = widget.add_row()
    assert first.lan == "zh"
    assert second.lan == "en", "译文 + 原文 的常见组合不该还要手动改下拉"


def test_remove_row_drops_it_from_tracks(qtbot, tmp_path) -> None:
    widget = _list(qtbot)
    widget.add_row(lan="zh", path=_srt(tmp_path, "zh.srt"))
    keep = widget.add_row(lan="en", path=_srt(tmp_path, "en.srt"))
    widget.remove_row(widget.rows[0])
    assert widget.rows == (keep,)
    assert [track.lan for track in widget.tracks()] == ["en"]


def test_set_tracks_replaces_everything(qtbot, tmp_path) -> None:
    widget = _list(qtbot)
    widget.add_row(lan="ja", path=_srt(tmp_path, "ja.srt"))
    widget.set_tracks((SubtitleTrack(path=_srt(tmp_path, "zh.srt"), lan="zh"),))
    assert [(t.lan, t.path) for t in widget.tracks()] == [
        ("zh", _srt(tmp_path, "zh.srt"))
    ]


def test_changed_fires_on_add_remove_and_edit(qtbot, tmp_path) -> None:
    widget = _list(qtbot)
    seen: list[int] = []
    widget.changed.connect(lambda: seen.append(1))

    row = widget.add_row()
    assert len(seen) >= 1
    before = len(seen)
    row.set_path(_srt(tmp_path))
    assert len(seen) > before
    before = len(seen)
    widget.remove_row(row)
    assert len(seen) > before


# ---------------------------------------------------------------------- 校验


def test_missing_file_is_reported(qtbot, tmp_path) -> None:
    widget = _list(qtbot)
    widget.add_row(lan="zh", path=str(tmp_path / "nope.srt"))
    assert any("不存在" in problem for problem in widget.errors())


def test_empty_file_is_reported(qtbot, tmp_path) -> None:
    empty = tmp_path / "empty.srt"
    empty.write_text("", encoding="utf-8")
    widget = _list(qtbot)
    widget.add_row(lan="zh", path=str(empty))
    assert any("空的" in problem for problem in widget.errors())


def test_duplicate_language_is_reported(qtbot, tmp_path) -> None:
    widget = _list(qtbot)
    widget.add_row(lan="zh", path=_srt(tmp_path, "a.srt"))
    widget.add_row(lan="zh", path=_srt(tmp_path, "b.srt"))
    assert any("重复" in p or "覆盖" in p for p in widget.errors())


def test_a_good_row_has_no_errors(qtbot, tmp_path) -> None:
    widget = _list(qtbot)
    widget.add_row(lan="zh", path=_srt(tmp_path))
    assert widget.errors() == ()


# ------------------------------------------------------------------ 文件对话框


def test_browse_uses_the_wrapped_file_dialog(qtbot, monkeypatch, tmp_path) -> None:
    chosen = _srt(tmp_path)
    calls: list[tuple[str, str]] = []

    def fake_open(_parent, caption, _directory, file_filter):
        calls.append((caption, file_filter))
        return chosen, file_filter

    monkeypatch.setattr(list_module.FileDialog, "getOpenFileName", fake_open)
    widget = _list(qtbot)
    row = widget.add_row()
    row.browse_button.click()

    assert calls == [("选择字幕文件", list_module.SUBTITLE_FILTER)]
    assert row.path == chosen


def test_cancelling_the_dialog_leaves_the_path_alone(qtbot, monkeypatch) -> None:
    monkeypatch.setattr(
        list_module.FileDialog,
        "getOpenFileName",
        lambda *_a, **_k: ("", ""),
    )
    widget = _list(qtbot)
    row = widget.add_row(lan="zh", path="C:/keep/me.srt")
    row.browse_button.click()
    assert row.path == "C:/keep/me.srt"


def test_remove_button_removes_its_own_row(qtbot) -> None:
    widget = _list(qtbot)
    widget.add_row()
    second = widget.add_row()
    second.remove_button.click()
    assert len(widget.rows) == 1


def test_row_track_is_none_while_the_path_is_blank(qtbot) -> None:
    row = BiliSubtitleRow()
    qtbot.addWidget(row)
    assert row.track() is None
    assert row.file_error() is None


def test_settings_language_map_only_yields_codes_the_combo_offers() -> None:
    from gui.main_window import LANGUAGES

    codes = {code for code, _label in LANGUAGE_CHOICES}
    assert set(SETTINGS_LANGUAGE_CODES.values()) <= codes
    # 键必须是设置页真的能选到的目标语言名，否则映射永远命中不了。
    assert set(SETTINGS_LANGUAGE_CODES) <= {name.casefold() for name in LANGUAGES}


def test_settings_language_lookup_is_forgiving_but_never_guesses() -> None:
    assert subtitle_language_for(" simplified chinese ") == "zh"
    assert subtitle_language_for("Traditional Chinese") == "zh-Hant"
    # B 站没验证过的目标语言不硬猜代码，交给用户在下拉框里选。
    assert subtitle_language_for("French") == ""
    assert subtitle_language_for("") == ""
