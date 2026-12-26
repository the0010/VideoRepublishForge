from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest
from PyQt5.QtCore import QObject, QPoint, Qt, pyqtSignal as Signal
from PyQt5.QtGui import QTextCursor
from PyQt5.QtWidgets import QApplication, QBoxLayout, QLabel, QVBoxLayout, QWidget
from qfluentwidgets import CheckBox, InfoBar, InfoBarPosition, PushButton

from gui.components.online_video_parameter_dialog import OnlineVideoParameterDialog
from gui.components.online_video_settings_dialog import OnlineVideoSettingsDialog
from gui.components import online_video_settings_dialog as online_video_settings_dialog_module
from gui.pages import online_video_page as online_video_page_module
from gui.pages import whisper_transcribe_page as whisper_transcribe_page_module
from gui.online_video_queue import DownloadTaskState
from gui.pages.online_video_page import OnlineVideoPage, SubtitleHandoff
from gui.pages.whisper_transcribe_page import WhisperTranscribePage
from media_source.auth.auth_service import AuthSource
from media_source.auth.cookie_sentinel import CookieStatus
from media_source.errors import (
    CancelledError,
    ExecutableNotFoundError,
    FormatUnavailableError,
)
from media_source.models import (
    DownloadResult,
    DownloadSelection,
    ExecutionProfile,
    MediaFormat,
    MediaInfo,
    OnlineVideoSettings,
    ProgressInfo,
    SubtitleTrack,
)
from media_source.partial_registry import PartialDownloadRegistry
from media_source.settings import load_online_video_settings, save_online_video_settings
from tests.test_online_video_queue import _FakeDownloadWorker, _ServiceStub


def _media() -> MediaInfo:
    return MediaInfo(
        source_url="https://example.test/watch",
        media_id="video-id",
        title="Example video",
        duration_seconds=125,
        formats=(
            MediaFormat("video", "https://cdn.test/video", "mp4", vcodec="avc1", height=720),
            MediaFormat("audio", "https://cdn.test/audio", "m4a", acodec="mp4a", abr=128, language="en"),
        ),
    )


def _media_at_url(url: str, title: str) -> MediaInfo:
    source = _media()
    return MediaInfo(
        source_url=url,
        media_id=title.lower().replace(" ", "-"),
        title=title,
        duration_seconds=source.duration_seconds,
        formats=source.formats,
    )


def _subtitled_media() -> MediaInfo:
    """同一语言既有作者字幕又有自动字幕，还带一条重复格式——线上的常态。"""
    media = _media()
    return MediaInfo(
        source_url=media.source_url,
        media_id=media.media_id,
        title=media.title,
        duration_seconds=media.duration_seconds,
        formats=media.formats,
        subtitles=(
            SubtitleTrack("en", "https://cdn.test/en.vtt", "vtt"),
            SubtitleTrack("en", "https://cdn.test/en.json3", "json3"),
            SubtitleTrack("en", "https://cdn.test/en.auto.vtt", "vtt", automatic=True),
            SubtitleTrack("ja", "https://cdn.test/ja.vtt", "vtt"),
        ),
    )


def _subtitle_selection(language: str = "en", automatic: bool = False) -> DownloadSelection:
    return DownloadSelection(
        None, None, "srt",
        subtitle_only=True,
        subtitle_languages=(language,),
        subtitle_automatic=automatic,
    )


def _media_with_subtitles(language: str = "en", automatic: bool = False) -> DownloadSelection:
    """「下载视频 + 在线字幕」：媒体流照选，字幕只是替掉了本地转录。"""
    return DownloadSelection(
        "video", "audio", "mp4",
        subtitle_languages=(language,),
        subtitle_automatic=automatic,
    )


def _sized_media() -> MediaInfo:
    """一路给出精确 filesize，一路只有码率——线上解析结果的常态。"""
    return MediaInfo(
        source_url="https://example.test/watch",
        media_id="video-id",
        title="Example video",
        duration_seconds=100,
        formats=(
            MediaFormat(
                "video", "https://cdn.test/video", "mp4",
                vcodec="avc1", height=720, filesize=8 * 1024 * 1024,
            ),
            MediaFormat(
                "audio", "https://cdn.test/audio", "m4a",
                acodec="mp4a", abr=128, language="en",
            ),
        ),
    )


class _WhisperStub:
    def __init__(self) -> None:
        self.queued: list[str] = []
        self.transcribed: list[str] = []
        self.producer_events: list[tuple[str, bool]] = []

    def add_media_to_queue(self, path: str) -> bool:
        self.queued.append(path)
        return True

    def import_and_transcribe_media(self, path: str) -> bool:
        self.transcribed.append(path)
        return True

    def set_external_producer_active(self, producer_id: str, active: bool) -> None:
        self.producer_events.append((producer_id, active))


class _ParseWorkerStub:
    """A controllable parse worker for cancellation and close-abort lifecycle tests."""

    def __init__(self, *, running: bool = True) -> None:
        self.running = running
        self.cancelled = False
        self.deleted = False

    def cancel(self) -> None:
        self.cancelled = True

    def wait(self, _timeout: int) -> None:
        return None

    def isRunning(self) -> bool:  # noqa: N802 - Qt API name
        return self.running

    def deleteLater(self) -> None:  # noqa: N802 - Qt API name
        self.deleted = True


class _SignalParseWorker(QObject):
    """Controllable QObject replacement for the page's QThread parse worker."""

    completed = Signal(object)
    failed = Signal(object)
    finished = Signal()

    def __init__(self, parser, url: str, *, use_cookies: bool, parent=None) -> None:
        super().__init__(parent)
        self.url = url
        self.use_cookies = use_cookies
        self.started = False
        self.cancelled = False

    def start(self) -> None:
        self.started = True

    def cancel(self) -> None:
        self.cancelled = True

    def complete(self, media: MediaInfo) -> None:
        self.completed.emit(media)
        self.finished.emit()

    def fail(self, error: Exception) -> None:
        self.failed.emit(error)
        self.finished.emit()


def test_settings_dialog_retains_selected_cookie_source(qtbot):
    dialog = OnlineVideoSettingsDialog(OnlineVideoSettings())
    qtbot.addWidget(dialog)

    dialog.auth_source_combo.setCurrentIndex(dialog.auth_source_combo.findText("Google Chrome"))

    assert dialog.auth_source_combo.currentData() == AuthSource.CHROME.value
    assert dialog._settings().auth_source == AuthSource.CHROME.value


def test_settings_dialog_round_trips_advanced_tool_overrides(qtbot):
    settings = OnlineVideoSettings(
        yt_dlp_path="C:/custom/yt-dlp.exe",
        ffmpeg_path="C:/custom/ffmpeg.exe",
        ffprobe_path="C:/custom/ffprobe.exe",
        proxy="http://proxy.test:8080",
    )
    dialog = OnlineVideoSettingsDialog(settings)
    qtbot.addWidget(dialog)

    assert dialog._settings() == settings


def test_settings_dialog_preserves_winui_default_output_when_editing_other_options(qtbot):
    dialog = OnlineVideoSettingsDialog(OnlineVideoSettings(output_dir="C:/saved/downloads", retries=3))
    qtbot.addWidget(dialog)
    dialog.retries_spin.setValue(5)
    assert dialog._settings().output_dir == "C:/saved/downloads"
    assert dialog._settings().retries == 5


def test_settings_dialog_round_trips_the_pre_parse_cookie_refresh_switch(qtbot):
    dialog = OnlineVideoSettingsDialog(
        OnlineVideoSettings(auth_source=AuthSource.CHROME.value, auth_refresh_before_parse=True)
    )
    qtbot.addWidget(dialog)

    assert dialog.auth_refresh_before_parse_checkbox.isChecked()
    assert dialog._settings().auth_refresh_before_parse is True

    dialog.auth_refresh_before_parse_checkbox.setChecked(False)

    assert dialog._settings().auth_refresh_before_parse is False


def test_settings_dialog_loads_and_saves_the_subtitle_cleanup_switch(qtbot, monkeypatch):
    settings = OnlineVideoSettings(
        normalize_online_subtitles=True,
        proxy="http://proxy.test:8080",
        max_concurrent_downloads=5,
    )
    dialog = OnlineVideoSettingsDialog(settings)
    qtbot.addWidget(dialog)
    saved: list[OnlineVideoSettings] = []
    monkeypatch.setattr(
        online_video_settings_dialog_module,
        "save_online_video_settings",
        saved.append,
    )

    assert dialog.normalize_online_subtitles_checkbox.isChecked() is True
    assert dialog._settings().normalize_online_subtitles is True

    dialog.normalize_online_subtitles_checkbox.setChecked(False)
    assert dialog._settings().normalize_online_subtitles is False
    dialog._save()

    assert saved == [replace(settings, normalize_online_subtitles=False)]
    dialog.load(settings)
    assert dialog.normalize_online_subtitles_checkbox.isChecked() is True
    assert dialog._settings().normalize_online_subtitles is True


def test_subtitle_cleanup_is_only_in_online_video_settings(qtbot, monkeypatch):
    settings = OnlineVideoSettings(normalize_online_subtitles=True)
    monkeypatch.setattr(online_video_page_module, "load_online_video_settings", lambda: settings)
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    assert not page.auth_card.findChildren(CheckBox)
    assert not hasattr(page, "normalize_online_subtitles_checkbox")
    dialog = OnlineVideoSettingsDialog(settings)
    qtbot.addWidget(dialog)
    assert dialog.normalize_online_subtitles_checkbox.isChecked()
    page.shutdown()


def test_settings_dialog_explains_component_management_and_optional_overrides(qtbot):
    dialog = OnlineVideoSettingsDialog(OnlineVideoSettings())
    qtbot.addWidget(dialog)

    text = "\n".join(label.text() for label in dialog.findChildren(QLabel))
    from gui.setting_cards import FormSettingSection

    assert [group.titleLabel.text() for group in dialog.findChildren(FormSettingSection)] == [
        "登录与 Cookie", "下载与网络", "下载结果与自动化", "YouTube 访问令牌", "自定义工具路径"
    ]
    assert "通常留空" in text
    assert "设置 → 工具与组件" in text


def test_parameter_dialog_emits_selected_download_request(qtbot, tmp_path: Path):
    dialog = OnlineVideoParameterDialog(
        _media(),
        output_dir=str(tmp_path),
        preferred_audio_languages=("en",),
    )
    qtbot.addWidget(dialog)
    requests = []
    dialog.download_requested.connect(lambda *args: requests.append(args))

    dialog._request_download("queue")

    assert len(requests) == 1
    selection, output_dir, filename, action, download_thumbnail = requests[0]
    assert selection == DownloadSelection("video", "audio", "mp4")
    assert output_dir == str(tmp_path)
    assert filename == "Example video"
    assert action == "queue"
    assert download_thumbnail is True


def test_parameter_dialog_allows_disabling_thumbnail(qtbot, tmp_path: Path):
    dialog = OnlineVideoParameterDialog(
        _media(),
        output_dir=str(tmp_path),
        preferred_audio_languages=("en",),
        download_thumbnail=False,
    )
    qtbot.addWidget(dialog)
    requests = []
    dialog.download_requested.connect(lambda *args: requests.append(args))

    dialog.download_thumbnail_checkbox.setChecked(False)
    dialog._request_download("queue")

    assert len(requests) == 1
    assert requests[0][4] is False

    dialog2 = OnlineVideoParameterDialog(
        _media(),
        output_dir=str(tmp_path),
        preferred_audio_languages=("en",),
    )
    qtbot.addWidget(dialog2)
    assert dialog2.download_thumbnail_checkbox.isChecked() is True


def test_parameter_dialog_shows_a_size_for_every_stream_and_for_the_selection(
    qtbot, tmp_path: Path
):
    """没有大小的画质列表逼用户先下完才知道下了多大。"""
    dialog = OnlineVideoParameterDialog(
        _sized_media(),
        output_dir=str(tmp_path),
        preferred_audio_languages=("en",),
    )
    qtbot.addWidget(dialog)

    # 精确值不加「约」，码率推算出来的要加。
    assert "| 8.0 MB |" in dialog.video_combo.itemText(0)
    assert "| 约 1.5 MB |" in dialog.audio_combo.itemText(0)
    # 合并下载的总量是两路之和，任何单独一行都给不出这个数。
    assert dialog.size_label.text() == "约 9.5 MB"

    dialog.audio_only_checkbox.setChecked(True)

    assert dialog.size_label.text() == "约 1.5 MB"


def test_parameter_dialog_says_unknown_instead_of_zero_when_no_size_is_available(
    qtbot, tmp_path: Path
):
    """反向对照：源里既没有 filesize 也没有码率时不得显示 0 B。"""
    dialog = OnlineVideoParameterDialog(
        _media(),
        output_dir=str(tmp_path),
        preferred_audio_languages=("en",),
    )
    qtbot.addWidget(dialog)

    assert "| 未知 |" in dialog.video_combo.itemText(0)
    assert dialog.size_label.text() == "未知"


class _QueuedPage:
    """An OnlineVideoPage whose queue launches inert stub workers."""

    def __init__(self, qtbot, tmp_path: Path, whisper: _WhisperStub | None = None) -> None:
        self.whisper = whisper or _WhisperStub()
        self.log: list[tuple[str, str]] = []
        self.workers: dict[str, _FakeDownloadWorker] = {}
        self.service = _ServiceStub()
        self.tmp_path = tmp_path
        self.page = OnlineVideoPage(self.whisper)
        qtbot.addWidget(self.page)
        self.page.queue._worker_factory = self._factory

    def _factory(self, task):
        worker = _FakeDownloadWorker(task, self.log)
        self.workers[task.task_id] = worker
        return worker

    def submit(
        self,
        name: str,
        action: str,
        selection: DownloadSelection | None = None,
        media: MediaInfo | None = None,
    ) -> str:
        task_id = self.page.queue.submit(
            self.service,
            media or _media(),
            selection or DownloadSelection("video", "audio", "mp4"),
            str(self.tmp_path), name, action,
        )
        assert task_id is not None
        return task_id

    def complete(
        self,
        task_id: str,
        name: str,
        selection: DownloadSelection | None = None,
        suffix: str = ".mp4",
        subtitle_path: str = "",
    ) -> None:
        path = str(self.tmp_path / f"{name}{suffix}")
        self.workers[task_id].emit_completed(
            DownloadResult(
                path,
                selection or DownloadSelection("video", "audio", "mp4"),
                True,
                subtitle_path=subtitle_path,
            )
        )


def test_online_views_preserve_parse_results_and_queue_controls_follow_state(qtbot, tmp_path):
    harness = _QueuedPage(qtbot, tmp_path)
    page = harness.page
    page._on_parse_completed(_media())
    selected = page._selected_result_id
    page.url_edit.setText("https://example.test/watch")
    assert not page.pause_all_action.isEnabled()
    assert not page.clear_finished_action.isEnabled()
    task_id = harness.submit("Example", "queue")
    page.show_view("queue")
    assert page._current_view() == "queue"
    assert "1" in page.view_navigation.items["queue"].text()
    assert page.pause_all_action.isEnabled()
    page.queue.pause(task_id)
    assert page.resume_all_action.isEnabled()
    page.show_view("parse")
    assert page._selected_result_id == selected
    assert page.title_label.text() == "Example video"
    assert page.url_edit.text() == "https://example.test/watch"
    page.shutdown()


def test_parse_cancel_reuses_command_position_and_new_download_opens_queue(qtbot, tmp_path):
    harness = _QueuedPage(qtbot, tmp_path)
    page = harness.page
    page._set_parse_busy(True)
    assert page.parse_command_stack.currentWidget() is page.cancel_parse_button
    page._set_parse_busy(False)
    assert page.parse_command_stack.currentWidget() is page.parse_button
    page._media = _media()
    page._enqueue_download(DownloadSelection("video", "audio", "mp4"), str(tmp_path),
                           "Example", "queue", False)
    assert page._current_view() == "queue"
    assert not page.queue_notice_label.isHidden()
    assert "已加入下载队列" in page.queue_notice_label.text()
    page.shutdown()


def _accepting_receiver(imported: list[str]):
    """一个照常导入成功的接收端：记下路径并回执 accept。

    交接是要回执的（N-09）：不回执就等于接收端把这份字幕拒了，页面照实说。
    """

    def receive(handoff: SubtitleHandoff) -> None:
        imported.append(handoff.path)
        handoff.accept()

    return receive


def test_media_card_reports_the_download_size_of_the_default_quality(qtbot, tmp_path: Path):
    """解析完只报流数量，用户在点开下载参数前对下载量一无所知。"""
    harness = _QueuedPage(qtbot, tmp_path)

    harness.page._on_parse_completed(_sized_media())

    # 大小随画质变化，所以必须和它归属的画质一起报。
    assert harness.page.size_label.text() == "约 9.5 MB（默认 720p mp4）"

    harness.page._on_parse_completed(_media())

    assert harness.page.size_label.text() == "未知（默认 720p mp4）"
    harness.page.shutdown()


@pytest.mark.serial
def test_media_card_reflows_in_place_at_compact_content_width(qtbot, monkeypatch):
    """合成解析结果在窄宽间重排，保留当前结果、输入与原控件。"""
    opened_parameters: list[OnlineVideoPage] = []
    monkeypatch.setattr(
        OnlineVideoPage,
        "open_parameters",
        lambda instance: opened_parameters.append(instance),
    )
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    page._on_parse_completed(_media_at_url("https://example.test/synthetic", "Synthetic clip"))
    page.url_edit.setText("https://example.test/next")
    selected_result_id = page._selected_result_id
    controls = (
        page.thumbnail_label,
        page.title_label,
        page.parse_results_combo,
        page.parameters_button,
        page._media_details_row,
    )

    # The explorer layout measures the right content pane: a narrow page folds the
    # link pane into a drawer and stacks the cover above the details.
    page.resize(520, 620)
    page.show()
    qtbot.waitUntil(
        lambda: page._media_details_row.direction() == QBoxLayout.TopToBottom
    )
    QApplication.processEvents()
    assert page.is_pane_collapsed("parse")
    assert page.parameters_button.isVisible()
    assert page._media_details_row.itemAt(0).widget() is page.thumbnail_label
    assert page.url_edit.text() == "https://example.test/next"
    assert page._selected_result_id == selected_result_id

    page.resize(1100, 760)
    qtbot.waitUntil(
        lambda: page._media_details_row.direction() == QBoxLayout.LeftToRight
    )
    QApplication.processEvents()
    assert all(
        actual is expected
        for actual, expected in zip(
            (
                page.thumbnail_label,
                page.title_label,
                page.parse_results_combo,
                page.parameters_button,
                page._media_details_row,
            ),
            controls,
        )
    )
    assert page.parameters_button.text() == "加入下载队列…"
    assert page.parameters_button.isVisible()
    # The next step sits in the parse view's status bar, below the details.
    assert page.parse_status_bar.isAncestorOf(page.parameters_button)
    assert page.rect().contains(
        page.parameters_button.rect().translated(page.parameters_button.mapTo(page, QPoint()))
    )
    page.parameters_button.click()
    assert opened_parameters == [page]
    assert list(page.queue.tasks()) == []
    assert page.url_edit.text() == "https://example.test/next"
    assert page._selected_result_id == selected_result_id
    page.shutdown()


def test_batch_parse_keeps_each_outcome_and_does_not_steal_the_selected_result(qtbot):
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    good_a = "https://example.test/a"
    bad = "https://example.test/bad"
    good_b = "https://example.test/c"
    malformed = "https://[broken"
    parsed_urls: list[str] = []

    def parse_item(url: str, *, use_cookies: bool) -> None:
        parsed_urls.append(url)
        if url == good_b:
            # While this background item is running, keep the failed record selected.
            failed_id = page._batch_result_ids[1]
            page.parse_results_combo.setCurrentIndex(page.parse_results_combo.findData(failed_id))
        if url == bad:
            page._on_parse_failed(RuntimeError("remote endpoint refused this video"))
        else:
            title = "长标题视频 A" if url == good_a else "长标题视频 C"
            page._on_parse_completed(_media_at_url(url, title))
        page._start_next_batch_item()

    page._begin_parse = parse_item
    page.url_edit.setText("\n".join((good_a, bad, good_b, malformed)))

    page.start_parse()

    assert parsed_urls == [good_a, bad, good_b]
    assert [page._parse_results[key].state for key in page._batch_result_ids] == [
        "success", "error", "success", "error"
    ]
    assert page.parse_results_combo.count() == 4
    assert page.parse_results_combo.currentData() == page._batch_result_ids[1]
    assert "remote endpoint refused this video" in page.selected_result_message.text()
    assert "https://example.test/bad" in page.selected_result_message.text()
    assert not page.parameters_button.isEnabled()
    assert not page.reparse_button.isHidden()
    assert "成功 2" in page.parse_progress_label.text()
    assert "失败 2" in page.parse_progress_label.text()

    page.parse_results_combo.setCurrentIndex(
        page.parse_results_combo.findData(page._batch_result_ids[0])
    )
    assert page.title_label.text() == "长标题视频 A"
    assert page.parameters_button.isEnabled()
    page.shutdown()


def test_batch_preparse_cookie_refresh_runs_once_for_the_whole_batch(qtbot):
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    page._rebuild_services(
        OnlineVideoSettings(
            auth_source=AuthSource.CHROME.value,
            auth_refresh_before_parse=True,
        )
    )
    refreshes: list[bool] = []
    parsed_urls: list[str] = []
    page._start_cookie_refresh = lambda: (refreshes.append(True), True)[1]

    def parse_item(url: str, *, use_cookies: bool) -> None:
        parsed_urls.append(url)
        page._on_parse_completed(_media_at_url(url, url.rsplit("/", 1)[-1]))
        page._start_next_batch_item()

    page._begin_parse = parse_item
    page.url_edit.setText("https://example.test/one\nhttps://example.test/two")
    page.start_parse()

    assert refreshes == [True]
    assert parsed_urls == []
    assert page._pending_parse == ("https://example.test/one", True)

    page._on_cookie_refresh_completed(
        CookieStatus(Path("cookies.txt"), AuthSource.CHROME.value, True, "valid")
    )

    assert parsed_urls == ["https://example.test/one", "https://example.test/two"]
    assert refreshes == [True]
    assert all(page._parse_results[key].state == "success" for key in page._batch_result_ids)
    page.shutdown()


def test_add_and_replace_url_buttons_use_clipboard(qtbot, monkeypatch):
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    original = "https://example.test/first\nhttps://example.test/second"
    pasted = "https://example.test/third\nhttps://example.test/fourth"
    assert page.add_urls_button.text() == "粘贴并添加"
    assert page.replace_urls_button.text() == "粘贴并替换"

    page.url_edit.setText(original)
    cursor = page.url_edit.textCursor()
    cursor.select(QTextCursor.Document)
    page.url_edit.setTextCursor(cursor)
    clipboard = type("Clipboard", (), {"text": lambda self: f"  {pasted}  "})()
    monkeypatch.setattr(online_video_page_module.QApplication, "clipboard", lambda: clipboard)

    page.add_urls_button.click()

    assert page.url_edit.text() == f"{original}\n{pasted}"

    replacement = "https://example.test/replacement-one\nhttps://example.test/replacement-two"
    clipboard = type("Clipboard", (), {"text": lambda self: f"  {replacement}  "})()
    page.url_edit.setText("https://example.test/old")
    page.replace_urls_button.click()
    assert page.url_edit.text() == replacement
    page.shutdown()


@pytest.mark.parametrize("button_name", ["add_urls_button", "replace_urls_button"])
@pytest.mark.parametrize("clipboard_text", ["", " \n\t "])
def test_url_clipboard_buttons_ignore_empty_or_whitespace(qtbot, monkeypatch, button_name, clipboard_text: str):
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    original = "https://example.test/first\nhttps://example.test/second"
    page.url_edit.setText(original)
    clipboard = type("Clipboard", (), {"text": lambda self: clipboard_text})()
    monkeypatch.setattr(online_video_page_module.QApplication, "clipboard", lambda: clipboard)

    getattr(page, button_name).click()

    assert page.url_edit.text() == original
    page.shutdown()


def test_cancelled_row_reparse_does_not_retry_that_task_for_a_later_video(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    page = harness.page
    page._rebuild_services(
        OnlineVideoSettings(
            auth_source=AuthSource.CHROME.value,
            auth_refresh_before_parse=True,
        )
    )
    task_id = harness.submit("row-reparse", "queue")
    harness.workers[task_id].emit_failed(FormatUnavailableError("format changed"))
    page._start_cookie_refresh = lambda: True
    retries: list[str] = []
    page._retry_with_reparsed_media = lambda _task_id, media: retries.append(media.source_url)

    page._on_row_action(task_id, "reparse")

    assert page._reparse_then_retry_task == task_id
    assert page._pending_parse == ("https://example.test/watch", True)
    page.cancel_parse()
    assert page._reparse_then_retry_task is None

    page.settings = OnlineVideoSettings(
        auth_source=AuthSource.CHROME.value,
        auth_refresh_before_parse=False,
    )

    def begin_parse(url: str, *, use_cookies: bool) -> None:
        page._parse_generation += 1
        page._on_parse_completed(_media_at_url(url, "Unrelated video"), page._parse_generation)
        page._start_next_batch_item()

    page._begin_parse = begin_parse
    page.url_edit.setText("https://example.test/unrelated")
    page.start_parse()

    assert retries == []
    assert page._reparse_then_retry_task is None
    assert page._parse_results[page._batch_result_ids[0]].media.source_url == (
        "https://example.test/unrelated"
    )
    harness.page.shutdown()


def test_active_row_reparse_cancel_clears_retry_target_before_the_next_parse(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    page = harness.page
    task_id = harness.submit("active-row-reparse", "queue")
    harness.workers[task_id].emit_failed(FormatUnavailableError("format changed"))
    worker = _ParseWorkerStub()
    retries: list[str] = []
    page._retry_with_reparsed_media = lambda _task_id, media: retries.append(media.source_url)

    def begin_parse(url: str, *, use_cookies: bool) -> None:
        page._parse_generation += 1
        page._parse_worker = worker

    page._begin_parse = begin_parse
    page._on_row_action(task_id, "reparse")
    assert page._reparse_then_retry_task == task_id

    page.cancel_parse()
    assert page._reparse_then_retry_task is None
    worker.running = False
    page._clear_parse_worker(worker)

    def begin_later_parse(url: str, *, use_cookies: bool) -> None:
        page._parse_generation += 1
        page._on_parse_completed(_media_at_url(url, "Unrelated video"), page._parse_generation)
        page._start_next_batch_item()

    page._begin_parse = begin_later_parse
    page.url_edit.setText("https://example.test/unrelated")
    page.start_parse()

    assert retries == []
    assert page._reparse_then_retry_task is None
    harness.page.shutdown()


def test_cancel_marks_the_batch_and_ignores_a_late_parse_result(qtbot):
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    worker = _ParseWorkerStub()
    retries: list[str] = []
    page._retry_with_reparsed_media = lambda _task_id, media: retries.append(media.source_url)

    def begin_parse(url: str, *, use_cookies: bool) -> None:
        page._parse_generation += 1
        page._parse_worker = worker

    page._begin_parse = begin_parse
    page.url_edit.setText("https://example.test/current\nhttps://example.test/next")
    page.start_parse()
    stale_generation = page._parse_generation
    current_result_id = page._active_result_id
    page._reparse_then_retry_task = "old-download-task"

    page.cancel_parse()

    assert worker.cancelled
    assert [page._parse_results[key].state for key in page._batch_result_ids] == [
        "cancelled", "cancelled"
    ]
    assert page._reparse_then_retry_task is None
    page._on_parse_completed(
        _media_at_url("https://example.test/current", "Late completion"), stale_generation
    )
    assert page._parse_results[current_result_id].state == "cancelled"
    assert page.title_label.text() == "-"

    worker.running = False
    page._clear_parse_worker(worker)
    assert not page._batch_active
    assert page.parse_button.isEnabled()

    def begin_later_parse(url: str, *, use_cookies: bool) -> None:
        page._parse_generation += 1
        page._on_parse_completed(_media_at_url(url, "Later video"), page._parse_generation)
        page._start_next_batch_item()

    page._begin_parse = begin_later_parse
    page.url_edit.setText("https://example.test/later")
    page.start_parse()
    assert retries == []
    page.shutdown()


def test_parse_worker_signals_advance_batch_without_changing_the_selection(qtbot, monkeypatch):
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    workers: list[_SignalParseWorker] = []

    def worker_factory(parser, url: str, *, use_cookies: bool, parent=None):
        worker = _SignalParseWorker(parser, url, use_cookies=use_cookies, parent=parent)
        workers.append(worker)
        return worker

    monkeypatch.setattr(online_video_page_module, "_ParseWorker", worker_factory)
    page.url_edit.setText("https://example.test/one\nhttps://example.test/two")
    page.start_parse()

    assert [worker.url for worker in workers] == ["https://example.test/one"]
    first_result_id = page._active_result_id
    workers[0].complete(_media_at_url(workers[0].url, "One"))

    assert [worker.url for worker in workers] == [
        "https://example.test/one", "https://example.test/two"
    ]
    assert page._parse_results[first_result_id].state == "success"
    assert page._parse_results[page._active_result_id].state == "parsing"
    # The newly parsed video does not replace the first result selected by the user.
    assert page.parse_results_combo.currentData() == first_result_id

    workers[1].fail(RuntimeError("second video failed"))
    assert not page._batch_active
    assert page._parse_results[page._batch_result_ids[1]].state == "error"
    assert "解析完成" in page.parse_progress_label.text()
    page.shutdown()


def test_aborted_close_keeps_parse_results_cancelled_and_restores_controls(qtbot):
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    worker = _ParseWorkerStub()

    def begin_parse(url: str, *, use_cookies: bool) -> None:
        page._parse_generation += 1
        page._parse_worker = worker

    page._begin_parse = begin_parse
    page.url_edit.setText("https://example.test/current\nhttps://example.test/next")
    page.start_parse()

    assert page.shutdown() is False
    assert [page._parse_results[key].state for key in page._batch_result_ids] == [
        "cancelled", "cancelled"
    ]
    page.cancel_shutdown()
    assert page._shutting_down is False
    assert page.parse_button.isEnabled() is False  # The old worker still owns the parse slot.

    worker.running = False
    page._clear_parse_worker(worker)
    assert page.parse_button.isEnabled()
    assert page.cancel_parse_button.isEnabled() is False
    assert page.shutdown() is True


def test_parameter_dialog_queues_its_captured_media_and_keeps_all_task_rows(
    qtbot, tmp_path: Path, monkeypatch
):
    harness = _QueuedPage(qtbot, tmp_path)
    page = harness.page
    media_a = _media_at_url("https://example.test/a", "Video A")
    media_b = _media_at_url("https://example.test/b", "Video B")
    result_a = page._new_parse_result(media_a.source_url)
    result_a.state = "success"
    result_a.media = media_a
    result_b = page._new_parse_result(media_b.source_url)
    result_b.state = "success"
    result_b.media = media_b
    page._selected_result_id = result_a.result_id
    page._refresh_parse_results_combo()
    page._render_selected_result()
    page._default_output_dir = lambda: str(tmp_path)
    shown = 0

    def present(dialog, *_args) -> None:
        nonlocal shown
        if shown == 0:
            page.parse_results_combo.setCurrentIndex(
                page.parse_results_combo.findData(result_b.result_id)
            )
        shown += 1
        dialog._request_download("queue")

    monkeypatch.setattr(online_video_page_module, "exec_modal", present)

    page.open_parameters()
    page.open_parameters()

    tasks = list(page.queue.tasks())
    assert len(tasks) == 2
    assert [task.media for task in tasks] == [media_a, media_b]
    assert len(page._task_rows) == 2
    assert result_a.download_state == "queued"
    assert result_b.download_state == "queued"
    page.shutdown()


def test_download_completion_hands_media_to_selected_whisper_action(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)

    queued_id = harness.submit("Example", "queue")
    transcribe_id = harness.submit("Example-2", "transcribe")
    harness.complete(queued_id, "Example")
    harness.complete(transcribe_id, "Example-2")

    assert harness.whisper.queued == [str(tmp_path / "Example.mp4")]
    assert harness.whisper.transcribed == [str(tmp_path / "Example-2.mp4")]
    harness.page.shutdown()


@pytest.mark.parametrize("action", ["queue", "transcribe", "subtitle"])
def test_committed_download_is_restart_safe_before_downstream_callbacks(
    qtbot, tmp_path: Path, monkeypatch, action: str
):
    harness = _QueuedPage(qtbot, tmp_path)
    page = harness.page
    selection = _subtitle_selection() if action == "subtitle" else None
    task_id = harness.submit("Finished", "transcribe" if action == "transcribe" else "queue",
                             selection=selection)
    observed = []

    def inspect_snapshot(*_args):
        # Simulate restarting while a downstream callback occupies the GUI:
        # no timer or QThread.finished event has had a chance to run yet.
        (record,) = page._task_store.load()
        assert record["state"] == "completed"
        assert record["result_output_path"].endswith("Finished.srt" if selection else "Finished.mp4")
        observed.append(record)
        return False

    page.metadata_discovered.connect(inspect_snapshot)
    page.subtitle_ready.connect(inspect_snapshot)
    monkeypatch.setattr(harness.whisper, "add_media_to_queue", inspect_snapshot)
    monkeypatch.setattr(harness.whisper, "import_and_transcribe_media", inspect_snapshot)
    harness.complete(task_id, "Finished", selection=selection, suffix=".srt" if selection else ".mp4")

    assert len(observed) == 2
    (record,) = page._task_store.load()
    assert record["handoff_note"] == page.queue.task(task_id).handoff_note
    restored = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(restored)
    task = restored.queue.task(task_id)
    assert task.effective_state is DownloadTaskState.COMPLETED
    assert task.result.output_path == record["result_output_path"]
    assert task.worker is None
    assert task.needs_reparse is False
    assert restored.queue.counts()[DownloadTaskState.SUSPENDED] == 0
    assert restored._task_rows[task_id].buttons["retry"].isHidden()
    restored.shutdown()
    page.shutdown()


def test_transcribe_downloads_hold_whisper_producer_open_until_the_last_task_settles(
    qtbot, tmp_path: Path
):
    harness = _QueuedPage(qtbot, tmp_path)

    first = harness.submit("A", "transcribe")
    second = harness.submit("B", "transcribe")

    assert harness.whisper.producer_events == [("online-video", True)]

    harness.complete(first, "A")

    assert harness.whisper.producer_events == [("online-video", True)]

    harness.complete(second, "B")

    assert harness.whisper.producer_events == [
        ("online-video", True),
        ("online-video", False),
    ]
    harness.page.shutdown()


def _reparsed_media() -> MediaInfo:
    """The same video re-parsed later: identical qualities, brand new format IDs."""
    return MediaInfo(
        source_url="https://example.test/watch",
        media_id="video-id",
        title="Example video",
        duration_seconds=125,
        formats=(
            MediaFormat("video-2024", "https://cdn.test/video", "mp4", vcodec="avc1", height=720),
            MediaFormat("audio-2024", "https://cdn.test/audio", "m4a", acodec="mp4a", abr=128, language="en"),
        ),
    )


def _downgraded_media() -> MediaInfo:
    """A re-parse where the previously selected 720p quality is simply gone."""
    return MediaInfo(
        source_url="https://example.test/watch",
        media_id="video-id",
        title="Example video",
        duration_seconds=125,
        formats=(
            MediaFormat("video-360", "https://cdn.test/video", "mp4", vcodec="avc1", height=360),
            MediaFormat("audio-2024", "https://cdn.test/audio", "m4a", acodec="mp4a", abr=128, language="en"),
        ),
    )


def test_late_cancel_never_hands_the_media_to_whisper(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("Example", "transcribe")

    harness.workers[task_id].cancel()
    harness.complete(task_id, "Example")

    task = harness.page.queue.task(task_id)
    assert harness.whisper.transcribed == []
    assert harness.whisper.queued == []
    assert task.effective_state is DownloadTaskState.CANCELLED
    # The commit had already finished, so the row must admit the file exists.
    assert "文件已保存" in harness.page._task_rows[task_id].status_label.text()
    harness.page.shutdown()


def test_reparse_retry_rebinds_format_ids_instead_of_reusing_stale_ones(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("Example", "queue")
    old_sandbox = _write_sandbox(harness.page.queue.task(task_id))
    harness.workers[task_id].emit_failed(FormatUnavailableError("Requested format is not available"))
    harness.page._reparse_then_retry_task = task_id

    harness.page._on_parse_completed(_reparsed_media())

    task = harness.page.queue.task(task_id)
    assert task.selection.video_format_id == "video-2024"
    assert task.selection.audio_format_id == "audio-2024"
    assert task.media.formats[0].format_id == "video-2024"
    assert task.effective_state is not DownloadTaskState.FAILED
    assert Path(task.sandbox) != old_sandbox
    assert old_sandbox.is_dir()
    assert old_sandbox in [entry.task_dir for entry in harness.page._partials.entries()]
    Path(task.sandbox).mkdir(parents=True)
    (Path(task.sandbox) / "video.mp4.part").write_bytes(b"partial")
    entries = harness.page._partials.entries()
    assert {entry.task_dir for entry in entries} == {
        old_sandbox,
        Path(task.sandbox),
    }
    assert all(entry.title == "Example video" for entry in entries)
    assert all(entry.source_url == "https://example.test/watch" for entry in entries)
    harness.page.shutdown()


def test_reparse_without_an_equivalent_quality_refuses_to_retry_with_stale_ids(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("Example", "queue")
    harness.workers[task_id].emit_failed(FormatUnavailableError("Requested format is not available"))
    harness.page._reparse_then_retry_task = task_id

    harness.page._on_parse_completed(_downgraded_media())

    task = harness.page.queue.task(task_id)
    assert task.effective_state is DownloadTaskState.FAILED, "a stale ID must never be re-submitted"
    assert task.selection.video_format_id == "video"
    assert "重新选择" in harness.page.status_label.text()
    harness.page.shutdown()


def test_task_reparses_run_serially_and_keep_each_cookie_choice(
    qtbot, tmp_path: Path, monkeypatch
):
    harness = _QueuedPage(qtbot, tmp_path)
    page = harness.page
    monkeypatch.setattr(online_video_page_module, "_ParseWorker", _SignalParseWorker)
    first = harness.submit("first", "queue")
    second = harness.submit("second", "queue")
    for task_id in (first, second):
        harness.workers[task_id].emit_failed(FormatUnavailableError("format changed"))
    page.queue.task(first).use_cookies = False
    page.queue.task(second).use_cookies = True

    page._request_task_reparse(first)
    page._request_task_reparse(second)
    first_worker = page._parse_worker
    assert first_worker is not None and first_worker.use_cookies is False
    page._request_task_reparse(first)
    assert page._pending_task_reparse_ids == [second]
    assert page._parse_worker is first_worker
    first_worker.complete(_reparsed_media())
    qtbot.wait(20)

    second_worker = page._parse_worker
    assert second_worker is not None and second_worker.use_cookies is True
    second_worker.complete(_reparsed_media())
    qtbot.wait(20)

    assert page._pending_task_reparse_ids == []
    assert page._reparse_then_retry_task is None
    assert page.queue.task(first).effective_state is DownloadTaskState.RUNNING
    assert page.queue.task(second).effective_state is DownloadTaskState.RUNNING
    page.shutdown()


def test_stale_task_reparse_ids_are_dropped_before_an_active_worker_can_change_media(
    qtbot, tmp_path: Path, monkeypatch
):
    harness = _QueuedPage(qtbot, tmp_path)
    page = harness.page
    monkeypatch.setattr(online_video_page_module, "_ParseWorker", _SignalParseWorker)
    active_id = harness.submit("active", "queue")
    page.queue.task(active_id).needs_reparse = True
    attached_id = harness.submit("attached", "queue")
    attached_worker = harness.workers[attached_id]
    attached_worker.failed.emit(FormatUnavailableError("format changed"))
    attached_task = page.queue.task(attached_id)
    attached_task.needs_reparse = True
    valid_id = harness.submit("valid", "queue")
    harness.workers[valid_id].emit_failed(FormatUnavailableError("format changed"))
    page.queue.task(valid_id).use_cookies = False
    page._pending_task_reparse_ids[:] = [
        "missing-task-id", active_id, attached_id, valid_id
    ]

    page._start_next_task_reparse()

    assert page._pending_task_reparse_ids == []
    assert page._reparse_then_retry_task == valid_id
    assert page._parse_worker is not None
    assert page._parse_worker.use_cookies is False
    assert page.queue.task(active_id).media.source_url == "https://example.test/watch"
    page.cancel_parse()
    page._parse_worker.finished.emit()
    attached_worker.finished.emit()
    harness.page.shutdown()


def test_resume_all_does_not_queue_an_inflight_task_reparse_twice(
    qtbot, tmp_path: Path, monkeypatch
):
    harness = _QueuedPage(qtbot, tmp_path)
    page = harness.page
    monkeypatch.setattr(online_video_page_module, "_ParseWorker", _SignalParseWorker)
    task_id = harness.submit("suspended", "queue")
    page.queue.suspend(task_id)
    harness.workers[task_id].emit_failed(CancelledError())
    page.queue.task(task_id).needs_reparse = True

    page._resume_all()
    first_worker = page._parse_worker
    page._resume_all()

    assert first_worker is not None
    assert page._parse_worker is first_worker
    assert page._pending_task_reparse_ids == []
    page.cancel_parse()
    first_worker.finished.emit()
    harness.page.shutdown()


def test_batch_start_does_not_queue_an_inflight_task_reparse_twice(
    qtbot, tmp_path: Path, monkeypatch
):
    harness = _QueuedPage(qtbot, tmp_path)
    page = harness.page
    monkeypatch.setattr(online_video_page_module, "_ParseWorker", _SignalParseWorker)
    task_id = harness.submit("failed", "queue")
    harness.workers[task_id].emit_failed(FormatUnavailableError("format changed"))
    page.queue.task(task_id).needs_reparse = True
    page._selected_task_ids.add(task_id)

    page._batch_start_selected()
    first_worker = page._parse_worker
    page._batch_start_selected()

    assert first_worker is not None
    assert page._parse_worker is first_worker
    assert page._pending_task_reparse_ids == []
    page.cancel_parse()
    first_worker.finished.emit()
    harness.page.shutdown()


def test_cancelling_task_reparse_clears_followups_and_ignores_late_media(
    qtbot, tmp_path: Path, monkeypatch
):
    harness = _QueuedPage(qtbot, tmp_path)
    page = harness.page
    monkeypatch.setattr(online_video_page_module, "_ParseWorker", _SignalParseWorker)
    first = harness.submit("first", "queue")
    second = harness.submit("second", "queue")
    for task_id in (first, second):
        harness.workers[task_id].emit_failed(FormatUnavailableError("format changed"))
    retries: list[str] = []
    page._retry_with_reparsed_media = lambda task_id, _media: retries.append(task_id)

    page._request_task_reparse(first)
    page._request_task_reparse(second)
    worker = page._parse_worker
    assert worker is not None
    page.cancel_parse()
    assert page._reparse_then_retry_task is None
    assert page._pending_task_reparse_ids == []

    worker.complete(_reparsed_media())
    qtbot.wait(20)
    assert retries == []
    page.shutdown()


def test_task_details_are_plain_text_and_redacted(qtbot, tmp_path: Path, monkeypatch):
    harness = _QueuedPage(qtbot, tmp_path)
    harness.page._rebuild_services(OnlineVideoSettings(po_token="private-value"))
    task_id = harness.submit("details", "queue")
    harness.workers[task_id].emit_failed(
        FormatUnavailableError("sk-secret-token token=private-value")
    )
    captured: list[object] = []
    monkeypatch.setattr(
        online_video_page_module,
        "exec_modal",
        lambda dialog, *_args: captured.append(dialog),
    )

    harness.page._on_row_action(task_id, "details")

    assert len(captured) == 1
    dialog = captured[0]
    text = dialog.text_edit.toPlainText()
    assert dialog.text_edit.isReadOnly()
    assert "失败摘要" in text
    assert "输出目录" in text
    assert "sk-secret-token" not in text
    assert "private-value" not in text
    harness.page.shutdown()


def test_terminal_worker_still_protects_shared_sandbox_and_duplicate_submission(
    qtbot, tmp_path: Path
):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("same-name", "queue")
    sandbox = _write_sandbox(harness.page.queue.task(task_id))
    worker = harness.workers[task_id]
    # Leave the worker attached after the terminal cancellation signal.
    worker.failed.emit(CancelledError())

    assert harness.page.queue.task(task_id).effective_state is DownloadTaskState.CANCELLED
    assert harness.page._delete_task_cache(harness.page.queue.task(task_id)) is False
    duplicate = harness.page.queue.submit(
        harness.service,
        _media(),
        DownloadSelection("video", "audio", "mp4"),
        str(tmp_path),
        "same-name",
        "queue",
    )
    assert duplicate is None
    assert sandbox.is_dir()

    worker._running = False
    worker.finished.emit()
    harness.page.shutdown()


def test_progress_updates_are_coalesced_into_one_row_repaint_per_tick(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("Example", "queue")
    row = harness.page._task_rows[task_id]
    calls: list[object] = []
    row.apply = lambda task: calls.append(task)

    for index in range(20):
        harness.workers[task_id].progress.emit(ProgressInfo("download", float(index)))

    assert calls == []
    harness.page._flush_dirty_rows()
    assert len(calls) == 1

    # A state transition must not wait out the 200ms repaint tick.
    harness.complete(task_id, "Example")

    assert len(calls) > 1
    harness.page.shutdown()


def test_queue_action_does_not_navigate_and_transcribe_navigates_once_per_drain(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    harness.page._rebuild_services(OnlineVideoSettings(auto_switch_to_result_page=True))
    navigations: list[int] = []
    harness.page.request_whisper_page.connect(lambda: navigations.append(1))

    first = harness.submit("A", "queue")
    second = harness.submit("B", "transcribe")
    third = harness.submit("C", "transcribe")
    harness.complete(first, "A")
    assert navigations == []

    harness.complete(second, "B")
    harness.complete(third, "C")

    assert navigations == [1]

    # The queue drained in between, so the next transcribe download may switch again.
    fourth = harness.submit("D", "transcribe")
    harness.complete(fourth, "D")

    assert navigations == [1, 1]
    harness.page.shutdown()


def test_auto_switch_setting_disabled_never_navigates(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    harness.page._rebuild_services(OnlineVideoSettings(auto_switch_to_result_page=False))
    navigations: list[int] = []
    harness.page.request_whisper_page.connect(lambda: navigations.append(1))

    task_id = harness.submit("A", "transcribe")
    harness.complete(task_id, "A")

    assert harness.whisper.transcribed == [str(tmp_path / "A.mp4")]
    assert navigations == []
    harness.page.shutdown()


def test_settings_save_defers_service_rebuild_while_tasks_are_active(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("A", "queue")
    service_before = harness.page.download_service

    harness.page._rebuild_services(OnlineVideoSettings(max_concurrent_downloads=5))

    # The concurrency limit applies immediately; the destructive rebuild waits.
    assert harness.page.queue.max_concurrent == 5
    assert harness.page._pending_settings is not None
    assert harness.page.download_service is service_before

    harness.complete(task_id, "A")

    assert harness.page._pending_settings is None
    assert harness.page.download_service is not service_before
    harness.page.shutdown()


def test_settings_page_concurrency_preserves_deferred_settings(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("A", "queue")
    service_before = harness.page.download_service

    harness.page._rebuild_services(
        OnlineVideoSettings(max_concurrent_downloads=7, proxy="http://pending.test:8080")
    )

    assert not hasattr(harness.page, "concurrency_spin")
    assert harness.page.queue.max_concurrent == 7
    assert harness.page._pending_settings is not None
    assert harness.page._pending_settings.max_concurrent_downloads == 7
    assert harness.page._pending_settings.proxy == "http://pending.test:8080"

    harness.complete(task_id, "A")

    assert harness.page.download_service is not service_before
    assert harness.page.settings.max_concurrent_downloads == 7
    assert harness.page.settings.proxy == "http://pending.test:8080"
    harness.page.shutdown()


def test_subtitle_cleanup_dialog_preserves_pending_settings_until_queue_is_idle(
    qtbot, tmp_path: Path
):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("A", "queue")
    service_before = harness.page.download_service
    pending = replace(
        harness.page.settings,
        normalize_online_subtitles=False,
        proxy="http://pending.test:8080",
        max_concurrent_downloads=7,
    )
    harness.page._rebuild_services(pending)

    dialog = OnlineVideoSettingsDialog(harness.page._pending_settings)
    qtbot.addWidget(dialog)
    dialog.settings_saved.connect(harness.page._rebuild_services)
    dialog.normalize_online_subtitles_checkbox.setChecked(True)
    dialog._save()

    saved = load_online_video_settings()
    assert saved.normalize_online_subtitles is True
    assert harness.page.download_service is service_before
    assert harness.page._pending_settings.normalize_online_subtitles is True
    assert harness.page._pending_settings.proxy == "http://pending.test:8080"
    assert harness.page._pending_settings.max_concurrent_downloads == 7

    harness.complete(task_id, "A")

    assert harness.page.download_service is not service_before
    assert harness.page.settings.normalize_online_subtitles is True
    assert harness.page.settings.proxy == "http://pending.test:8080"
    assert harness.page.settings.max_concurrent_downloads == 7
    harness.page.shutdown()


def test_download_task_controls_use_fluent_checkbox_and_split_actions(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("A", "queue")
    row = harness.page._task_rows[task_id]

    assert isinstance(row.selection_checkbox, CheckBox)
    assert row.menu_actions["cancel"].isVisible()
    assert not hasattr(row, "more_button")
    assert not hasattr(harness.page, "batch_more_button")
    assert not hasattr(harness.page, "concurrency_spin")
    assert "并行上限" not in harness.page.queue_summary_label.text()

    row.selection_checkbox.setChecked(True)
    assert not harness.page.batch_toolbar.isHidden()
    assert not hasattr(harness.page, "batch_more_menu")
    assert hasattr(harness.page, "batch_remove_record_button")
    assert hasattr(harness.page, "batch_delete_cache_button")
    harness.page.shutdown()


def test_duplicate_submission_is_rejected_by_the_page(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    harness.submit("A", "queue")

    duplicate = harness.page.queue.submit(
        harness.service,
        _media(),
        DownloadSelection("video", "audio", "mp4"),
        str(tmp_path),
        "A",
        "queue",
    )

    assert duplicate is None
    harness.page.shutdown()


def _write_sandbox(task, size: int = 4096) -> Path:
    """Materialise the .part sandbox a real yt-dlp run would have created."""
    sandbox = Path(task.sandbox)
    sandbox.mkdir(parents=True, exist_ok=True)
    (sandbox / "video.mp4.part").write_bytes(b"\0" * size)
    return sandbox


def test_suspending_a_download_keeps_its_bytes_and_offers_a_manual_resume(
    qtbot, tmp_path: Path
):
    harness = _QueuedPage(qtbot, tmp_path)
    harness.service.resumable_bytes = 4096
    task_id = harness.submit("A", "queue")
    task = harness.page.queue.task(task_id)
    sandbox = _write_sandbox(task)

    harness.page._on_row_action(task_id, "suspend")
    harness.workers[task_id].emit_failed(CancelledError())

    assert task.effective_state is DownloadTaskState.SUSPENDED
    assert sandbox.is_dir(), "a break-point stop must never delete the .part files"
    assert [entry.task_dir for entry in harness.page._partials.entries()] == [sandbox]
    row = harness.page._task_rows[task_id]
    assert row.buttons["retry"].text() == "继续下载"
    assert not row.buttons["retry"].isHidden()
    assert "可续传" not in row.status_label.text()
    assert "断点续传" in row.status_label.text()
    harness.page.shutdown()


def test_resuming_a_suspended_download_keeps_its_recovery_record(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("A", "queue")
    _write_sandbox(harness.page.queue.task(task_id))
    harness.page._on_row_action(task_id, "suspend")
    harness.workers[task_id].emit_failed(CancelledError())
    assert harness.page._partials.entries()

    harness.page._on_row_action(task_id, "retry")

    task = harness.page.queue.task(task_id)
    assert task.effective_state is DownloadTaskState.RUNNING
    assert [entry.task_dir for entry in harness.page._partials.entries()] == [
        Path(task.sandbox)
    ]
    assert harness.page._partial_entry_widgets == {}
    harness.page.shutdown()


def test_completed_task_removal_preserves_output_without_claiming_cache(
    qtbot, tmp_path: Path, monkeypatch
):
    harness = _QueuedPage(qtbot, tmp_path)
    try:
        task_id = harness.submit("A", "queue")
        output_path = tmp_path / "A.mp4"
        output_bytes = b"completed output"
        output_path.write_bytes(output_bytes)
        sandbox = Path(harness.page.queue.task(task_id).sandbox)
        harness.complete(task_id, "A")

        assert harness.page.queue.task(task_id).effective_state is DownloadTaskState.COMPLETED
        assert not sandbox.exists()
        assert harness.page._partials.entries() == ()
        row = harness.page._task_rows[task_id]
        remove_button = row.buttons["remove"]
        assert row.menu_actions["remove"].isVisible()
        assert remove_button.text() == "移除记录"
        assert "缓存" not in remove_button.toolTip()
        assert "文件" in remove_button.toolTip()
        assert not row.menu_actions["delete_cache"].isVisible()

        captured: list[object] = []
        monkeypatch.setattr(
            online_video_page_module,
            "exec_modal",
            lambda dialog, *_args: captured.append(dialog),
        )
        harness.page._on_row_action(task_id, "details")
        assert len(captured) == 1
        details_text = captured[0].text_edit.toPlainText()
        assert str(output_path) in details_text
        assert "缓存目录：" not in details_text

        harness.page._on_row_action(task_id, "remove")

        assert harness.page.queue.task(task_id) is None
        assert output_path.read_bytes() == output_bytes
        assert "已下载的文件已保留" in harness.page.status_label.text()
        assert "缓存" not in harness.page.status_label.text()
    finally:
        harness.page.shutdown()


def test_batch_remove_completed_tasks_preserves_outputs_without_claiming_cache(
    qtbot, tmp_path: Path
):
    harness = _QueuedPage(qtbot, tmp_path)
    try:
        first = harness.submit("A", "queue")
        second = harness.submit("B", "queue")
        first_path = tmp_path / "A.mp4"
        second_path = tmp_path / "B.mp4"
        first_bytes = b"first completed output"
        second_bytes = b"second completed output"
        first_path.write_bytes(first_bytes)
        second_path.write_bytes(second_bytes)
        harness.complete(first, "A")
        harness.complete(second, "B")

        harness.page._task_rows[first].selection_checkbox.setChecked(True)
        harness.page._task_rows[second].selection_checkbox.setChecked(True)
        assert harness.page.batch_remove_record_button.text() == "仅移除记录"

        harness.page._batch_remove_selected(delete_cache=False)

        assert harness.page.queue.task(first) is None
        assert harness.page.queue.task(second) is None
        assert first_path.read_bytes() == first_bytes
        assert second_path.read_bytes() == second_bytes
        assert "缓存" not in harness.page.status_label.text()
    finally:
        harness.page.shutdown()


def test_removing_a_suspended_row_keeps_its_preserved_bytes(
    qtbot, tmp_path: Path
):
    harness = _QueuedPage(qtbot, tmp_path)
    try:
        task_id = harness.submit("A", "queue")
        sandbox = _write_sandbox(harness.page.queue.task(task_id))
        harness.page._on_row_action(task_id, "suspend")
        harness.workers[task_id].emit_failed(CancelledError())

        assert harness.page._task_rows[task_id].buttons["remove"].text() == "仅移除记录，保留缓存"

        harness.page._on_row_action(task_id, "remove")

        assert harness.page.queue.task(task_id) is None
        assert "断点缓存已保留" in harness.page.status_label.text()
        assert sandbox.is_dir()
        assert [entry.task_dir for entry in harness.page._partials.entries()] == [sandbox]
    finally:
        harness.page.shutdown()


def test_clear_finished_keeps_suspended_rows_and_their_bytes(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    done = harness.submit("A", "queue")
    stopped = harness.submit("B", "queue")
    sandbox = _write_sandbox(harness.page.queue.task(stopped))
    harness.complete(done, "A")
    harness.page._on_row_action(stopped, "suspend")
    harness.workers[stopped].emit_failed(CancelledError())

    harness.page.queue.remove_finished()

    assert harness.page.queue.task(done) is None
    assert harness.page.queue.task(stopped) is not None
    assert sandbox.is_dir()
    harness.page.shutdown()


def test_page_surfaces_and_clears_leftover_partial_downloads(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("A", "queue")
    sandbox = _write_sandbox(harness.page.queue.task(task_id))
    harness.page._on_row_action(task_id, "suspend")
    harness.workers[task_id].emit_failed(CancelledError())

    assert not harness.page.partials_label.isHidden()
    assert "未完成下载" in harness.page.partials_label.text()

    harness.page.clear_partial_downloads()

    assert not sandbox.exists()
    assert harness.page.partials_label.isHidden()
    assert "已清理 1 项" in harness.page.status_label.text()
    harness.page.shutdown()


def test_startup_refresh_keeps_an_old_retained_cache_until_explicit_cleanup(
    qtbot, tmp_path: Path
):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("old-cache", "queue")
    sandbox = _write_sandbox(harness.page.queue.task(task_id))
    harness.page._on_row_action(task_id, "suspend")
    harness.workers[task_id].emit_failed(CancelledError())
    old = 1.0
    os.utime(sandbox, (old, old))

    harness.page._reclaim_stale_partials()

    assert sandbox.is_dir()
    assert [entry.task_dir for entry in harness.page._partials.entries()] == [sandbox]
    harness.page.shutdown()


def test_prior_partial_download_shows_title_and_fills_its_url_without_parsing(
    qtbot, tmp_path: Path
):
    output_dir = tmp_path / "previous-output"
    sandbox = output_dir / ".subforge_temp" / "task_previous"
    sandbox.mkdir(parents=True)
    (sandbox / "previous.mp4.part").write_bytes(b"partial")
    source_url = "https://example.test/watch?v=previous"
    PartialDownloadRegistry(tmp_path).record(
        sandbox,
        output_dir=str(output_dir),
        filename="fallback-name",
        source_url=source_url,
        title="Previous video title",
    )

    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    page._media = _media()
    page.parameters_button.setEnabled(True)
    page.url_edit.setText("https://example.test/current")

    assert len(page._partial_entry_widgets) == 1
    row = next(iter(page._partial_entry_widgets.values()))
    assert "Previous video title" in [label.text() for label in row.findChildren(QLabel)]
    assert source_url in [label.text() for label in row.findChildren(QLabel)]
    fill_button = next(
        button for button in row.findChildren(PushButton) if button.text() == "填入解析框"
    )

    page.show_view("queue")
    qtbot.mouseClick(fill_button, Qt.LeftButton)

    assert page._current_view() == "parse"
    assert page.url_edit.text() == source_url
    assert page._media is None
    assert not page.parameters_button.isEnabled()
    assert page._parse_worker is None
    assert "点击“解析视频”" in page.status_label.text()
    page.shutdown()


def test_current_queue_task_is_not_duplicated_in_prior_partial_list(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("A", "queue")
    _write_sandbox(harness.page.queue.task(task_id))

    harness.page._refresh_partials_summary()

    assert harness.page._partials.entries()
    assert harness.page._partial_entry_widgets == {}
    harness.page.shutdown()


def test_running_download_bytes_are_not_announced_as_retained_residue(
    qtbot, tmp_path: Path
):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("A", "queue")
    sandbox = _write_sandbox(harness.page.queue.task(task_id))
    harness.page._partials.record(sandbox)

    harness.page._refresh_partials_summary()

    assert harness.page.partials_label.isHidden()
    assert harness.page.clear_partials_button.isHidden()

    harness.page._on_row_action(task_id, "suspend")
    harness.workers[task_id].emit_failed(CancelledError())

    assert not harness.page.partials_label.isHidden()
    assert "保留了 1 项" in harness.page.partials_label.text()
    harness.page.shutdown()


def test_clearing_residue_never_touches_a_running_download(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("A", "queue")
    sandbox = _write_sandbox(harness.page.queue.task(task_id))
    harness.page._partials.record(sandbox)

    harness.page.clear_partial_downloads()

    assert sandbox.is_dir()
    assert "正在下载" in harness.page.status_label.text()
    harness.page.shutdown()


def test_shutdown_registers_the_sandboxes_it_deliberately_preserved(
    qtbot, tmp_path: Path
):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("A", "queue")
    sandbox = _write_sandbox(harness.page.queue.task(task_id))

    harness.page.shutdown()

    assert sandbox.is_dir()
    assert [entry.task_dir for entry in harness.page._partials.entries()] == [sandbox]


def test_page_enables_cookie_refresh_for_selected_cookie_source(qtbot):
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)

    page._rebuild_services(OnlineVideoSettings(auth_source=AuthSource.CHROME.value))

    assert not page.refresh_cookie_action.isHidden()
    page.shutdown()


def test_parse_waits_for_the_configured_cookie_refresh(qtbot):
    """开了「每次解析前先刷新」后，解析必须排在刷新结果之后，用的是当前保存的来源。"""
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    page._rebuild_services(
        OnlineVideoSettings(
            auth_source=AuthSource.CHROME.value,
            auth_refresh_before_parse=True,
        )
    )
    refreshes: list[bool] = []
    parses: list[tuple[str, bool]] = []
    notices: list[tuple[str, str]] = []
    page._start_cookie_refresh = lambda: (refreshes.append(True), True)[1]
    page._begin_parse = lambda url, *, use_cookies: parses.append((url, use_cookies))
    page._notify_cookie_refresh = lambda level, title, content, **_kwargs: notices.append(
        (level.__name__, title)
    )
    page.url_edit.setText("https://example.test/watch")

    page.start_parse()

    assert refreshes == [True]
    assert parses == []
    assert page._pending_parse == ("https://example.test/watch", True)
    assert not page.parse_button.isEnabled()

    page._on_cookie_refresh_completed(
        CookieStatus(Path("cookies.txt"), AuthSource.CHROME.value, True, "valid")
    )

    assert parses == [("https://example.test/watch", True)]
    assert page._pending_parse is None
    assert notices == [("success", "Cookie 已刷新")]
    page.shutdown()


def test_degraded_parse_refreshes_pot_status_and_explains_the_result(qtbot):
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    reason = "本地 POT Provider 已启动，但 yt-dlp 没有获得 mweb 所需的 GVS PO Token。"
    page.pot_manager.report_degraded(reason)
    source = _media()
    media = MediaInfo(
        source_url=source.source_url,
        media_id=source.media_id,
        title=source.title,
        duration_seconds=source.duration_seconds,
        formats=source.formats,
        execution_profile=ExecutionProfile(
            used_cookies=False,
            used_pot_provider=False,
            degradation_reason=reason,
        ),
    )

    page._on_parse_completed(media)

    assert reason in page.status_label.text()
    assert reason in page.pot_status_label.text()
    page.shutdown()


def test_a_failed_pre_parse_refresh_still_lets_the_parse_run(qtbot):
    """刷新失败不该把解析卡死：旧 Cookie 仍可能有效，站点的回答比本地判断准。"""
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    page._rebuild_services(
        OnlineVideoSettings(
            auth_source=AuthSource.CHROME.value,
            auth_refresh_before_parse=True,
        )
    )
    parses: list[tuple[str, bool]] = []
    notices: list[tuple[str, str]] = []
    page._start_cookie_refresh = lambda: True
    page._begin_parse = lambda url, *, use_cookies: parses.append((url, use_cookies))
    page._notify_cookie_refresh = lambda level, title, content, **_kwargs: notices.append(
        (level.__name__, title)
    )
    page.url_edit.setText("https://example.test/watch")
    page.start_parse()

    page._on_cookie_refresh_failed(RuntimeError("browser is locked"))

    assert parses == [("https://example.test/watch", True)]
    assert notices == [("error", "刷新 Cookie 失败")]
    page.shutdown()


def test_parse_skips_the_pre_parse_refresh_when_it_cannot_help(qtbot):
    """关掉开关、没有 Cookie 来源，以及「无 Cookie 重试」都不该多刷一次。"""
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    page._start_cookie_refresh = lambda: pytest.fail("这三种情况都不应触发刷新")
    parses: list[tuple[str, bool]] = []

    def begin_parse(url: str, *, use_cookies: bool) -> None:
        parses.append((url, use_cookies))
        result = page._parse_results[page._active_result_id]
        page._mark_result_complete(result, "success", media=_media())
        page._finish_parse_batch()

    page._begin_parse = begin_parse
    page.url_edit.setText("https://example.test/watch")

    page._rebuild_services(
        OnlineVideoSettings(auth_source=AuthSource.CHROME.value, auth_refresh_before_parse=False)
    )
    page.start_parse()
    page._rebuild_services(
        OnlineVideoSettings(auth_source=AuthSource.NONE.value, auth_refresh_before_parse=True)
    )
    page.start_parse()
    page._rebuild_services(
        OnlineVideoSettings(auth_source=AuthSource.CHROME.value, auth_refresh_before_parse=True)
    )
    page.retry_without_cookies()

    assert parses == [
        ("https://example.test/watch", True),
        ("https://example.test/watch", True),
        ("https://example.test/watch", False),
    ]
    assert page._pending_parse is None
    page.shutdown()


def test_cancelling_during_the_pre_parse_refresh_drops_only_the_parse(qtbot):
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    page._rebuild_services(
        OnlineVideoSettings(
            auth_source=AuthSource.CHROME.value,
            auth_refresh_before_parse=True,
        )
    )
    page._start_cookie_refresh = lambda: True
    page._begin_parse = lambda url, *, use_cookies: pytest.fail("取消后不应再解析")
    page._notify_cookie_refresh = lambda *_args, **_kwargs: None
    page.url_edit.setText("https://example.test/watch")
    page.start_parse()

    page.cancel_parse()
    page._on_cookie_refresh_completed(
        CookieStatus(Path("cookies.txt"), AuthSource.CHROME.value, True, "valid")
    )

    assert page._pending_parse is None
    assert page.parse_button.isEnabled()
    page.shutdown()


def test_cookie_refresh_notice_lands_top_right_and_is_redacted(qtbot):
    """失败原因常带着 cookie 路径和用户名，而提示比状态栏更容易被截图发出去。"""
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    page._rebuild_services(
        OnlineVideoSettings(
            auth_source=AuthSource.FILE.value,
            auth_file_path="C:/secret/cookies.txt",
        )
    )

    page._notify_cookie_refresh(
        InfoBar.warning, "Cookie 未更新", "读取 C:/secret/cookies.txt 失败"
    )

    bars = page.window().findChildren(InfoBar)
    assert bars
    assert bars[-1].position == InfoBarPosition.TOP_RIGHT
    assert "C:/secret/cookies.txt" not in bars[-1].contentLabel.text()
    page.shutdown()


def test_the_page_never_reaches_the_real_state_directory(qtbot, tmp_path: Path):
    """守卫 ``tests/conftest.py`` 的 ``isolated_persistent_storage``。

    ``OnlineVideoPage._app_root`` 是从 ``__file__`` 算出来的真实项目根，
    ``_apply_services`` 每次都把它交给 ``CookieSentinel``/``YtDlpRunner``/
    ``PotProviderManager``。只重定向 ``PartialDownloadRegistry`` 时，任何构造
    ``MainWindow`` 的用例都会把开发者真实的 ``state/online_video/cookies.txt``
    纳入可写范围，两个 ``ComponentResolver`` 也会去读真实 ``local_data/components``。
    这条用例把「四件套都落在 tmp_path 里」变成断言，而不是靠读代码维持。
    """
    project_root = Path(__file__).resolve().parents[1]
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    try:
        sandboxed = (
            page.sentinel.state_dir,
            page.sentinel.cookies_path,
            page.sentinel.metadata_path,
            page.runner.app_root,
            page.pot_manager.app_root,
            page._partials.path,
        )
        for path in sandboxed:
            assert tmp_path in path.parents or path == tmp_path, path
            assert project_root not in path.parents, path
        # 真实项目根仍然是页面自己算出来的那一个：断言的是服务被换掉了，
        # 而不是 _app_root 恰好变了。
        assert page._app_root == project_root
    finally:
        page.shutdown()


def test_the_status_label_redacts_more_than_the_three_configured_values(qtbot, tmp_path: Path):
    """状态标签过去只替换 auth_file_path / proxy / po_token 三个配置值。

    真实的失败摘要里带的是临时快照的 cookie 路径（含 Windows 用户名）和带签名的
    查询参数——它们不等于任何一个配置值，所以一个字都没被替换。现在这里与日志、
    异常消息共用 `core.redaction` 的同一张表。
    """
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    try:
        page._rebuild_services(
            OnlineVideoSettings(proxy="http://alice:hunter2@proxy.test:8080")
        )
        page._set_status(
            "ERROR: unable to open cookie file "
            "C:/Users/realname/AppData/Local/Temp/subforge-cookie-xy/cookies.txt; "
            "retry https://cdn.test/v?sig=SIGNED_VALUE; "
            "proxy http://alice:hunter2@proxy.test:8080 refused"
        )

        shown = page.status_label.text()
        # 正向对照：这条状态真的显示出来了，脱敏也真的替换过。
        assert shown.startswith("ERROR: unable to open cookie file ")
        assert "redacted" in shown
        for secret in ("realname", "subforge-cookie-xy", "SIGNED_VALUE", "hunter2"):
            assert secret not in shown, f"{secret!r} 显示在状态标签上: {shown}"
    finally:
        page.shutdown()


def test_the_status_label_keeps_ordinary_messages_intact(qtbot):
    """负向对照的反面：不含秘密的状态文本必须原样显示。"""
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)
    try:
        page._set_status("正在解析 https://example.test/watch")
        assert page.status_label.text() == "正在解析 https://example.test/watch"
    finally:
        page.shutdown()


def test_missing_yt_dlp_directs_user_to_component_settings(qtbot):
    page = OnlineVideoPage(_WhisperStub())
    qtbot.addWidget(page)

    page._on_parse_failed(ExecutableNotFoundError("yt-dlp.exe"))

    assert page.status_label.text() == (
        "未找到 yt-dlp。请前往“设置 -> 工具与组件”安装或配置 yt-dlp。"
    )
    page.shutdown()


def test_default_output_dir_uses_linguaforge_subfolder(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    result = OnlineVideoPage._default_output_dir()

    expected = tmp_path / "Downloads" / "LinguaForge"
    assert result == str(expected)
    assert expected.is_dir()


def test_whisper_page_accepts_downloaded_media_into_queue(qtbot, tmp_path: Path):
    media_path = tmp_path / "download.mp4"
    media_path.write_bytes(b"media")
    page = WhisperTranscribePage()
    qtbot.addWidget(page)

    assert page.add_media_to_queue(str(media_path))
    assert page.input_list.count() == 1
    assert page.input_list.item(0).data(Qt.UserRole) == str(media_path.resolve())


def test_add_media_to_queue_skips_metadata_probe(qtbot, monkeypatch, tmp_path: Path):
    """Downloaded online videos already report metadata via ``-J``; probing
    the just-written file with ffprobe again would be wasted work."""
    calls: list[str] = []
    monkeypatch.setattr(
        WhisperTranscribePage, "_probe_metadata_async", lambda self, path: calls.append(path)
    )
    media_path = tmp_path / "download.mp4"
    media_path.write_bytes(b"media")
    page = WhisperTranscribePage()
    qtbot.addWidget(page)

    assert page.add_media_to_queue(str(media_path))

    assert calls == []


def test_resolve_ffprobe_path_is_cached_across_calls(qtbot, monkeypatch):
    calls: list[str] = []

    class _FakeRunner:
        def __init__(self, settings) -> None:
            pass

        def locate_tool(self, tool: str) -> str:
            calls.append(tool)
            return "ffprobe.exe"

    monkeypatch.setattr(whisper_transcribe_page_module, "YtDlpRunner", _FakeRunner)
    monkeypatch.setattr(whisper_transcribe_page_module, "load_online_video_settings", lambda: None)
    page = WhisperTranscribePage()
    qtbot.addWidget(page)

    assert page._resolve_ffprobe_path() == "ffprobe.exe"
    assert page._resolve_ffprobe_path() == "ffprobe.exe"

    assert calls == ["ffprobe"]


def test_metadata_probes_are_capped_and_queue_drains_as_probes_finish(qtbot, monkeypatch, tmp_path: Path):
    created: list[object] = []

    class _FakeProbeWorker(QObject):
        completed = Signal(object)
        finished = Signal()

        def __init__(self, path: str, ffprobe_path, timeout_seconds: float, parent=None) -> None:
            super().__init__(parent)
            self.path = path
            created.append(self)

        def start(self) -> None:
            pass

        def wait(self, msecs: int = 0) -> bool:
            return True

    monkeypatch.setattr(whisper_transcribe_page_module, "_MetadataProbeWorker", _FakeProbeWorker)
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    monkeypatch.setattr(page, "_resolve_ffprobe_path", lambda: "ffprobe.exe")

    cap = whisper_transcribe_page_module._MAX_CONCURRENT_METADATA_PROBES
    paths = [str(tmp_path / f"f{i}.mp4") for i in range(cap + 2)]
    for p in paths:
        Path(p).write_bytes(b"x")

    page._add_input_paths(paths)

    assert len(created) == cap
    assert len(page._metadata_probe_queue) == 2

    # Finishing one active probe should pump the next queued path in.
    finished_worker = created[0]
    page._on_metadata_probe_finished(finished_worker)

    assert len(created) == cap + 1
    assert len(page._metadata_probe_queue) == 1

    page.shutdown()


def test_removing_a_queued_row_is_not_offered_and_never_deletes_its_bytes(
    qtbot, tmp_path: Path
):
    """The queue refuses to drop a non-terminal task; the sandbox must survive."""
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("A", "queue")
    sandbox = _write_sandbox(harness.page.queue.task(task_id))
    row = harness.page._task_rows[task_id]

    assert not row.menu_actions["remove"].isVisible()

    harness.page._on_row_action(task_id, "remove")

    assert harness.page.queue.task(task_id) is not None
    assert sandbox.is_dir()
    harness.page.shutdown()


def test_removing_a_suspended_row_spares_a_sandbox_a_live_task_shares(
    qtbot, tmp_path: Path
):
    """Re-adding a suspended video is admitted and lands on the same sandbox."""
    harness = _QueuedPage(qtbot, tmp_path)
    first = harness.submit("A", "queue")
    sandbox = _write_sandbox(harness.page.queue.task(first))
    harness.page._on_row_action(first, "suspend")
    harness.workers[first].emit_failed(CancelledError())
    second = harness.submit("A", "queue")
    assert harness.page.queue.task(second).sandbox == str(sandbox)

    harness.page._on_row_action(first, "remove")

    assert harness.page.queue.task(first) is None
    assert sandbox.is_dir(), "the re-added task is downloading into this directory"
    assert [entry.task_dir for entry in harness.page._partials.entries()] == [sandbox]
    harness.page.shutdown()


def test_a_cancel_after_a_suspend_discards_instead_of_preserving(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("A", "queue")
    _write_sandbox(harness.page.queue.task(task_id))

    harness.page._on_row_action(task_id, "suspend")
    row = harness.page._task_rows[task_id]
    harness.page._refresh_row(task_id)
    assert "正在停止" in row.status_label.text()

    harness.page._on_row_action(task_id, "cancel")
    harness.workers[task_id].emit_failed(CancelledError())

    task = harness.page.queue.task(task_id)
    assert task.effective_state is DownloadTaskState.CANCELLED
    assert harness.page._partials.entries() == ()
    harness.page.shutdown()


def test_suspending_a_queued_task_still_registers_its_earlier_bytes(
    qtbot, tmp_path: Path
):
    """A queued task settles synchronously and never reaches _on_task_failed."""
    harness = _QueuedPage(qtbot, tmp_path)
    harness.page.queue.set_max_concurrent(1)
    running = harness.submit("A", "queue")
    queued = harness.submit("B", "queue")
    sandbox = _write_sandbox(harness.page.queue.task(queued))

    harness.page._on_row_action(queued, "suspend")

    assert harness.page.queue.task(queued).effective_state is DownloadTaskState.SUSPENDED
    assert [entry.task_dir for entry in harness.page._partials.entries()] == [sandbox]
    assert harness.page.queue.task(running).effective_state is DownloadTaskState.RUNNING
    harness.page.shutdown()


def test_shutdown_registers_a_queued_task_sitting_on_earlier_bytes(
    qtbot, tmp_path: Path
):
    harness = _QueuedPage(qtbot, tmp_path)
    harness.page.queue.set_max_concurrent(1)
    harness.submit("A", "queue")
    queued = harness.submit("B", "queue")
    sandbox = _write_sandbox(harness.page.queue.task(queued))

    harness.page.shutdown()

    recorded = {entry.task_dir for entry in harness.page._partials.entries()}
    assert sandbox in recorded


def test_cancelling_a_queued_task_discards_its_earlier_bytes(qtbot, tmp_path: Path):
    """No worker means nothing else will ever delete the sandbox."""
    harness = _QueuedPage(qtbot, tmp_path)
    harness.page.queue.set_max_concurrent(1)
    harness.submit("A", "queue")
    queued = harness.submit("B", "queue")
    sandbox = _write_sandbox(harness.page.queue.task(queued))

    harness.page._on_row_action(queued, "cancel")

    assert harness.page.queue.task(queued).effective_state is DownloadTaskState.CANCELLED
    assert not sandbox.exists()
    assert harness.page._partials.entries() == ()
    harness.page.shutdown()


def test_clear_finished_keeps_a_failed_task_sandbox(qtbot, tmp_path: Path):
    """Clearing history removes successes; failed bytes remain recoverable."""
    harness = _QueuedPage(qtbot, tmp_path)
    task_id = harness.submit("A", "queue")
    sandbox = _write_sandbox(harness.page.queue.task(task_id))
    harness.workers[task_id].emit_failed(FormatUnavailableError("boom"))
    assert [entry.task_dir for entry in harness.page._partials.entries()] == [sandbox]

    harness.page._remove_finished()

    assert harness.page.queue.task(task_id) is not None
    assert sandbox.is_dir()
    assert [entry.task_dir for entry in harness.page._partials.entries()] == [sandbox]
    harness.page.shutdown()


def test_queueing_a_download_registers_its_sandbox_root_up_front(qtbot, tmp_path: Path):
    harness = _QueuedPage(qtbot, tmp_path)

    harness.submit("A", "queue")

    assert harness.page._partials._load_roots() == [
        str(Path(tmp_path / ".subforge_temp").absolute())
    ]
    harness.page.shutdown()


def test_wiping_a_shared_sandbox_updates_the_suspended_row_that_advertised_it(
    qtbot, tmp_path: Path
):
    """Two tasks can share one sandbox; the survivor's row must not keep lying."""
    harness = _QueuedPage(qtbot, tmp_path)
    harness.service.resumable_bytes = 4096
    first = harness.submit("A", "queue")
    sandbox = _write_sandbox(harness.page.queue.task(first))
    harness.page._on_row_action(first, "suspend")
    harness.workers[first].emit_failed(CancelledError())
    assert "已保留" in harness.page._task_rows[first].status_label.text()

    second = harness.submit("A", "queue")
    assert harness.page.queue.task(second).sandbox == str(sandbox)
    harness.workers[second].emit_failed(FormatUnavailableError("boom"))
    harness.service.resumable_bytes = 0

    harness.page._on_row_action(second, "delete_cache")

    assert not sandbox.exists()
    assert harness.page.queue.task(first).resumable_bytes == 0
    assert "从头开始" in harness.page._task_rows[first].status_label.text()
    harness.page.shutdown()


# --- 批次 8c：S7 页面与队列 P3 ------------------------------------------------


@pytest.mark.parametrize("bad_dir", ["out", "./out"])
def test_parameter_dialog_refuses_a_relative_output_directory(
    qtbot, tmp_path: Path, bad_dir: str
):
    """S7-5：相对路径会被下载线程的 mkdir 悄悄建在程序当前工作目录下。"""
    dialog = OnlineVideoParameterDialog(
        _media(),
        output_dir=str(tmp_path),
        preferred_audio_languages=("en",),
    )
    qtbot.addWidget(dialog)
    requests = []
    dialog.download_requested.connect(lambda *args: requests.append(args))
    dialog.output_dir_edit.setText(bad_dir)

    dialog._request_download("queue")

    assert requests == []
    assert dialog.error_label.text()


def test_parameter_dialog_refuses_an_output_directory_that_is_a_file(
    qtbot, tmp_path: Path
):
    """S7-5：指向文件时 mkdir 在下载线程里抛底层 OSError，用户看不懂。"""
    target = tmp_path / "not-a-dir.txt"
    target.write_text("x", encoding="utf-8")
    dialog = OnlineVideoParameterDialog(
        _media(),
        output_dir=str(tmp_path),
        preferred_audio_languages=("en",),
    )
    qtbot.addWidget(dialog)
    requests = []
    dialog.download_requested.connect(lambda *args: requests.append(args))
    dialog.output_dir_edit.setText(str(target))

    dialog._request_download("queue")

    assert requests == []
    assert dialog.error_label.text()


def test_parameter_dialog_still_accepts_a_directory_that_does_not_exist_yet(
    qtbot, tmp_path: Path
):
    """正向对照：绝对路径的「还没创建的目录」是正常用法，不得被误拦。"""
    dialog = OnlineVideoParameterDialog(
        _media(),
        output_dir=str(tmp_path),
        preferred_audio_languages=("en",),
    )
    qtbot.addWidget(dialog)
    requests = []
    dialog.download_requested.connect(lambda *args: requests.append(args))
    dialog.output_dir_edit.setText(str(tmp_path / "new" / "nested"))

    dialog._request_download("queue")

    assert len(requests) == 1
    assert requests[0][1] == str(tmp_path / "new" / "nested")


def test_parameter_dialog_offers_one_entry_per_subtitle_language_and_kind(
    qtbot, tmp_path: Path
):
    """yt-dlp 每种格式列一条同语言字幕；照抄会给出四行里两行是重复的。"""
    dialog = OnlineVideoParameterDialog(
        _subtitled_media(),
        output_dir=str(tmp_path),
        preferred_audio_languages=("en",),
    )
    qtbot.addWidget(dialog)

    labels = [dialog.subtitle_combo.itemText(i) for i in range(dialog.subtitle_combo.count())]
    assert labels == [
        "en | 作者提供",
        "ja | 作者提供",
        "en | 自动生成",
    ]
    assert dialog.subtitle_button.isEnabled()


def test_parameter_dialog_disables_the_subtitle_action_without_any_track(
    qtbot, tmp_path: Path
):
    """没有在线字幕时按钮必须是灰的：点下去只会换来一次失败的下载。"""
    dialog = OnlineVideoParameterDialog(
        _media(),
        output_dir=str(tmp_path),
        preferred_audio_languages=("en",),
    )
    qtbot.addWidget(dialog)

    assert dialog.subtitle_button.isEnabled() is False
    assert dialog.subtitle_selection() is None


def test_the_subtitle_action_still_downloads_the_video(qtbot, tmp_path: Path):
    """「跳过转录」跳过的是 Whisper，不是下载：视频流照下，字幕只是替掉转录。"""
    dialog = OnlineVideoParameterDialog(
        _subtitled_media(),
        output_dir=str(tmp_path),
        preferred_audio_languages=("en",),
    )
    qtbot.addWidget(dialog)
    requests: list[tuple] = []
    dialog.download_requested.connect(lambda *args: requests.append(args))
    dialog.subtitle_combo.setCurrentIndex(2)

    dialog._request_download("subtitle")

    selection, _output_dir, _filename, action, thumbnail = requests[0]
    assert action == "subtitle"
    assert selection.subtitle_only is False
    assert (selection.video_format_id, selection.audio_format_id) == ("video", "audio")
    assert selection.subtitle_languages == ("en",)
    assert selection.subtitle_automatic is True
    # 既然视频照常下载，封面这个视频附属品也该跟着用户的勾选走。
    assert thumbnail is True


def test_a_subtitle_download_skips_whisper_and_reaches_the_translation_page(
    qtbot, tmp_path: Path
):
    """在线字幕就是转录结果，再送进 Whisper 等于把它当成媒体重转一遍。"""
    harness = _QueuedPage(qtbot, tmp_path)
    harness.page._rebuild_services(OnlineVideoSettings(auto_switch_to_result_page=True))
    imported: list[str] = []
    discovered: list[tuple[str, str, str]] = []
    metadata: list[object] = []
    whisper_navigations: list[int] = []
    translation_navigations: list[int] = []
    harness.page.subtitle_ready.connect(_accepting_receiver(imported))
    harness.page.subtitle_source_discovered.connect(
        lambda *args: discovered.append(args)
    )
    harness.page.metadata_discovered.connect(metadata.append)
    harness.page.request_whisper_page.connect(lambda: whisper_navigations.append(1))
    harness.page.request_translation_page.connect(lambda: translation_navigations.append(1))

    selection = _subtitle_selection()
    task_id = harness.submit("Example", "subtitle", selection, _subtitled_media())
    harness.complete(task_id, "Example.en", selection, ".srt")

    assert imported == [str(tmp_path / "Example.en.srt")]
    assert discovered == [
        (
            str(tmp_path / "Example.en.srt"),
            "",
            harness.page.queue.task(task_id).media.source_url,
        )
    ]
    assert metadata[0].media_path == ""
    assert harness.whisper.queued == [] and harness.whisper.transcribed == []
    assert translation_navigations == [1] and whisper_navigations == []
    harness.page.shutdown()


def test_a_video_plus_subtitle_task_keeps_the_video_and_skips_whisper(
    qtbot, tmp_path: Path
):
    """两个产物各归各位：视频进元数据/投稿侧，字幕替代转录进翻译队列。"""
    harness = _QueuedPage(qtbot, tmp_path)
    harness.page._rebuild_services(OnlineVideoSettings(auto_switch_to_result_page=True))
    imported: list[str] = []
    metadata: list[object] = []
    discovered: list[tuple[str, str, str]] = []
    translation_navigations: list[int] = []
    harness.page.subtitle_ready.connect(_accepting_receiver(imported))
    harness.page.metadata_discovered.connect(metadata.append)
    harness.page.subtitle_source_discovered.connect(
        lambda *args: discovered.append(args)
    )
    harness.page.request_translation_page.connect(lambda: translation_navigations.append(1))

    selection = _media_with_subtitles()
    task_id = harness.submit("Example", "subtitle", selection, _subtitled_media())
    harness.complete(
        task_id,
        "Example",
        selection,
        subtitle_path=str(tmp_path / "Example.en.srt"),
    )

    assert imported == [str(tmp_path / "Example.en.srt")]
    assert discovered == [
        (
            str(tmp_path / "Example.en.srt"),
            str(tmp_path / "Example.mp4"),
            harness.page.queue.task(task_id).media.source_url,
        )
    ]
    assert metadata[0].media_path == str(tmp_path / "Example.mp4")
    assert harness.whisper.queued == [] and harness.whisper.transcribed == []
    assert translation_navigations == [1]
    harness.page.shutdown()


def test_a_rejected_subtitle_is_not_reported_as_queued(qtbot, tmp_path: Path):
    """接收端拒了这份字幕，页面就不能说「已加入翻译队列」，更不能切过去（N-09）。

    翻译页只认 SRT；页面过去无条件报成功并切页，用户对着一个空队列。
    """
    harness = _QueuedPage(qtbot, tmp_path)
    harness.page._rebuild_services(OnlineVideoSettings(auto_switch_to_result_page=True))
    translation_navigations: list[int] = []
    harness.page.request_translation_page.connect(lambda: translation_navigations.append(1))
    harness.page.subtitle_ready.connect(
        lambda handoff: handoff.reject("在线字幕不是可用的 SRT 文件，未加入翻译队列")
    )

    selection = _subtitle_selection()
    task_id = harness.submit("Example", "subtitle", selection, _subtitled_media())
    harness.complete(task_id, "Example.en", selection, ".srt")

    note = harness.page.queue.task(task_id).handoff_note
    assert "已加入翻译队列" not in note
    assert "在线字幕不是可用的 SRT 文件，未加入翻译队列" in note
    assert translation_navigations == []
    harness.page.shutdown()


def test_a_subtitle_nobody_answered_for_counts_as_not_queued(qtbot, tmp_path: Path):
    """没有回执就是没进队列：默认值必须站在「没成功」那一边（N-09）。"""
    harness = _QueuedPage(qtbot, tmp_path)
    harness.page._rebuild_services(OnlineVideoSettings(auto_switch_to_result_page=True))
    translation_navigations: list[int] = []
    harness.page.request_translation_page.connect(lambda: translation_navigations.append(1))
    harness.page.subtitle_ready.connect(lambda handoff: None)

    selection = _subtitle_selection()
    task_id = harness.submit("Example", "subtitle", selection, _subtitled_media())
    harness.complete(task_id, "Example.en", selection, ".srt")

    assert "已加入翻译队列" not in harness.page.queue.task(task_id).handoff_note
    assert translation_navigations == []
    harness.page.shutdown()


def test_a_video_plus_subtitle_task_reports_a_missing_subtitle(qtbot, tmp_path: Path):
    """字幕没下到时转录已经被跳过了，不说清楚用户会在翻译页空等。"""
    harness = _QueuedPage(qtbot, tmp_path)
    imported: list[str] = []
    harness.page.subtitle_ready.connect(_accepting_receiver(imported))

    selection = _media_with_subtitles()
    task_id = harness.submit("Example", "subtitle", selection, _subtitled_media())
    harness.complete(task_id, "Example", selection)

    assert imported == []
    assert harness.whisper.queued == [] and harness.whisper.transcribed == []
    assert "未获取到在线字幕" in harness.page.queue.task(task_id).handoff_note
    harness.page.shutdown()


def test_a_subtitle_task_never_holds_the_whisper_producer_open(qtbot, tmp_path: Path):
    """转录任务要挡住 Whisper 的输入流关闭，字幕任务不产生任何转录输入。"""
    harness = _QueuedPage(qtbot, tmp_path)

    harness.submit("Example", "subtitle", _subtitle_selection(), _subtitled_media())

    assert harness.whisper.producer_events == []
    harness.page.shutdown()


def test_the_same_video_can_be_queued_for_media_and_for_its_subtitles(
    qtbot, tmp_path: Path
):
    """两者落在不同文件上，重名判据少了「种类」这一维就会拒掉第二次提交。"""
    harness = _QueuedPage(qtbot, tmp_path)

    harness.submit("Example", "transcribe", media=_subtitled_media())
    subtitle_id = harness.page.queue.submit(
        harness.service, _subtitled_media(), _subtitle_selection(),
        str(tmp_path), "Example", "subtitle",
    )

    assert subtitle_id is not None
    harness.page.shutdown()
