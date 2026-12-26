"""页面同步重构合并后的跨页一致性：工作区分割条、左列表焦点框、深色任务行描边、投稿内容头。"""

from __future__ import annotations

import re

import pytest
from PyQt5.QtWidgets import QListWidget, QSplitter, QVBoxLayout

from gui.components.workspace_shell import WorkspaceSurface
from gui.design_tokens import PANE_ROW_LIST_NAMES, surface_row_line_color, swiss_colors


@pytest.mark.parametrize("dark", [False, True])
def test_every_workspace_splitter_shares_one_theme_rule(dark):
    from gui.fluent_theme import DARK_QSS, LIGHT_QSS

    qss = DARK_QSS if dark else LIGHT_QSS
    line = swiss_colors(dark).line
    rule = re.search(
        r"QFrame\[swissSurface=true\] QSplitter::handle:horizontal \{([^}]*)\}", qss
    )
    assert rule is not None
    assert "background-color: transparent" in rule.group(1)
    assert f"border-left: 1px solid {line}" in rule.group(1)
    # 不再按某一页的 objectName 单独定义把手。
    assert "translationPaneSplitter::handle" not in qss


def test_submission_page_uses_a_plain_splitter_like_the_other_workspaces():
    from gui.pages import bili_upload_page

    assert not hasattr(bili_upload_page, "_PaneSplitter")
    assert not hasattr(bili_upload_page, "_PaneSplitterHandle")


def test_pane_lists_draw_no_outer_focus_frame_but_other_lists_keep_it(qtbot):
    from gui.fluent_theme import _widget_style_builder

    from PyQt5.QtWidgets import QWidget

    host = QWidget()
    qtbot.addWidget(host)
    surface = WorkspaceSurface(host)
    layout = QVBoxLayout(surface)
    pane = QListWidget()
    pane.setObjectName("transcriptionInputList")
    other = QListWidget()
    other.setObjectName("someOrdinaryList")
    layout.addWidget(pane)
    layout.addWidget(other)
    for dark in (False, True):
        accent = swiss_colors(dark).accent
        pane_qss = _widget_style_builder(pane)(pane, dark)
        other_qss = _widget_style_builder(other)(other, dark)
        assert re.search(r":focus \{ background-color: transparent; border: none; \}", pane_qss)
        assert re.search(
            rf":focus \{{ background-color: transparent; border: 1px solid {accent}; \}}", other_qss
        )


def test_every_pane_row_list_is_named_in_the_theme_list(qtbot):
    from gui.components.online_parse_result_list import OnlineParseResultList, OnlineTaskFilterList
    from gui.components.submission_record_list import SubmissionRecordList
    from gui.components.transcription_input_list import TranscriptionInputList

    widgets = [
        TranscriptionInputList(), OnlineParseResultList(), OnlineTaskFilterList(),
        SubmissionRecordList(),
    ]
    for widget in widgets:
        qtbot.addWidget(widget)
    lists = [
        widgets[0], widgets[1].list_widget, widgets[2].list_widget,
        widgets[3].list_widget,
    ]
    assert all(isinstance(item, QListWidget) for item in lists)
    assert {item.objectName() for item in lists} <= PANE_ROW_LIST_NAMES
    assert "translationDocumentList" in PANE_ROW_LIST_NAMES
    # 设置导航不再是 QListWidget（自绘行 + 滑动指示器），自行绘制焦点环。
    assert "settingsNavigationList" not in PANE_ROW_LIST_NAMES


def test_dark_task_row_outline_is_more_visible_and_light_is_unchanged():
    light = swiss_colors(False)
    dark = swiss_colors(True)
    assert surface_row_line_color(False) == light.line

    def luminance(color: str) -> int:
        value = color.lstrip("#")
        return sum(int(value[index:index + 2], 16) for index in (0, 2, 4))

    row_line = surface_row_line_color(True)
    assert row_line != dark.line
    assert luminance(dark.line) < luminance(row_line) < luminance(dark.muted)


def test_workspace_splitters_are_plain_qsplitters_on_a_surface(qtbot):
    from tests.test_bili_upload_ui import _page

    page = _page(qtbot)
    splitter = page.record_splitter
    assert type(splitter) is QSplitter
    parent = splitter.parentWidget()
    while parent is not None and not parent.property("swissSurface"):
        parent = parent.parentWidget()
    assert isinstance(parent, WorkspaceSurface)


def test_submission_content_header_names_the_draft_and_the_video_file(qtbot, tmp_path):
    from media_source.embedded_metadata import VideoMetadata
    from tests.test_bili_upload_ui import _page

    page = _page(qtbot)
    page._launch_media_discovery = lambda *_args: None
    page._recommendations.check_automatic = lambda *, delay_ms: None
    title = page.video_summary_path_label
    video = page.video_summary_source_title_label
    other = page.video_summary_submission_title_label

    assert title.text() == "未命名稿件"
    assert video.text() == "未选择视频文件"

    page.record_metadata(VideoMetadata(
        key="https://example.test/header", title="Source title",
        source_url="https://example.test/header", origin="online",
    ))
    page.archive_form.title_edit.clear()
    page.source_form.title_edit.setText("Source title")
    assert title.text() == "Source title"
    assert video.text() == "未选择视频文件"
    assert other.text() == "稿件标题：未填写"

    page.archive_form.title_edit.setText("投稿标题")
    path = tmp_path / "episode.mp4"
    page.archive_form.video_path_edit.setText(str(path))
    assert title.text() == "投稿标题"
    assert video.text() == "视频：episode.mp4"
    assert video.toolTip() == str(path)
    assert other.text() == "原标题：Source title"
    # 只改显示：表单里的标题与路径原样保留。
    assert page.archive_form.title_edit.text() == "投稿标题"
    assert page.source_form.title_edit.text() == "Source title"
