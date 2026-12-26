"""分段启动：`MainWindow(defer_startup=True)` 与一次性构造必须等价。

入口在隐藏窗口上分段准备，页面、设置与会话恢复完成后才显示。这里钉住首次显示的
可用性以及两条路径的页面、导航项与接线等价，耗时由独立性能测量覆盖。

另一半是粒度。决定观感的不是补建总时长，而是最长的那一步——补建全在主线程，
一步有多长窗口就有多久不重绘。耗时同样不可测，能钉的是它的结构前提：一步只长
一个分栏 / 一个子页，谁也不许把整页塞回一步里。
"""

from __future__ import annotations

import logging

import pytest
from PyQt5.QtCore import QEvent, QObject, QSettings, Qt
from PyQt5.QtGui import QCloseEvent
from PyQt5.QtTest import QSignalSpy
from PyQt5.QtWidgets import QApplication

from gui.main_window import _STARTUP_STEPS, MainWindow
from gui.translation_workspace_controller import TranslationWorkspaceController
from gui.pages.bili_upload_page import BiliUploadPage
from gui.translation_session_manager import TranslationSessionManager
from media_source.embedded_metadata import VideoMetadata
from subforge_app.user_settings import UserSettingsStore
from tests.support import TEST_QSETTINGS_ORG, TEST_USER_SETTINGS_APP
from tests.test_window_backdrop_ui import backdrop_ui
from gui.pages.components_settings_page import BUILD_CHUNKS as COMPONENT_CHUNKS
from gui.pages.settings_page import BUILD_STEPS as SETTINGS_STEPS, SettingsPage, TAB_SPECS
from gui.pages.whisper_transcribe_page import (
    ADVANCED_CHUNKS,
    BUILD_STEPS as WHISPER_STEPS,
    SUBPAGE_SPECS,
    WhisperTranscribePage,
)


def _drain_startup(qtbot, window) -> None:
    """等补建的那几轮 QTimer.singleShot 跑完。"""
    qtbot.waitUntil(lambda: window._startup_step == len(_STARTUP_STEPS), timeout=30000)


def _step_by_step(window):
    """一步一步推进补建，每步之后把刚跑完的那一项交出去。"""
    for entry in _STARTUP_STEPS:
        window._advance_startup_step()
        yield entry


def test_deferred_construction_only_builds_the_workspace_page(qtbot):
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)

    assert window.stackedWidget.count() == 1
    assert hasattr(window, "workspace_page")
    for later in (
        "whisper_transcribe_page",
        "online_video_page",
        "bili_upload_page",
        "settings_page",
    ):
        assert not hasattr(window, later)


@pytest.mark.serial
@pytest.mark.parametrize("restore_result", [None, RuntimeError("catalog unavailable")])
def test_ready_display_waits_for_restoration_and_keeps_saved_maximized_state(
    qtbot, monkeypatch, backdrop_ui, restore_result,
):
    import gui.main_window as main_window_module

    settings = QSettings(main_window_module._QSETTINGS_ORG, main_window_module._QSETTINGS_APP)
    settings.setValue("maximized", True)
    callbacks = []
    monkeypatch.setattr(BiliUploadPage, "restore_video_session", lambda self, callback: callback(True))
    monkeypatch.setattr(
        TranslationSessionManager, "restore_catalog_async",
        lambda self, callback: callbacks.append(callback),
    )
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)
    shows = []

    class ShowProbe(QObject):
        def eventFilter(self, watched, event):
            if watched is window and event.type() == QEvent.Show:
                shows.append((window._startup_complete, window.workspace_page.isEnabled(),
                              window.stackedWidget.count(), window.translation_controller._workspace_restoring,
                              window._backdrop_controller.is_active, window.isMaximized()))
            return False

    probe = ShowProbe(window)
    window.installEventFilter(probe)
    settled = QSignalSpy(window.startup_settled)
    window.show_when_ready()
    window.show_when_ready(activate=True)
    _run_every_startup_step(window)
    QApplication.processEvents()
    assert callbacks and window.translation_controller._workspace_restoring
    assert not window.isVisible()
    assert shows == []
    assert list(settled) == []
    assert window._startup_activate_requested

    callbacks[0](restore_result)
    qtbot.waitUntil(window.isVisible)
    assert shows == [(True, True, 5, False, True, True)]
    assert len(settled) == 1
    assert not window._startup_activate_requested
    if isinstance(restore_result, Exception):
        assert "字幕恢复失败" in window.workspace_page.log_text.toPlainText()


@pytest.mark.serial
@pytest.mark.parametrize("failing_stage", ["settings", "restore"])
def test_failed_preparation_still_displays_the_degraded_workspace(
    qtbot, monkeypatch, backdrop_ui, failing_stage,
):
    if failing_stage == "settings":
        monkeypatch.setattr(
            SettingsPage, "build_step",
            lambda *args: (_ for _ in ()).throw(RuntimeError("broken tab")),
        )
    else:
        def fail_restoration(window):
            window.translation_controller._workspace_restoring = True
            raise RuntimeError("restore unavailable")

        monkeypatch.setattr(TranslationWorkspaceController, "_restore_translation_workspace", fail_restoration)
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)
    window.show_when_ready()
    _run_every_startup_step(window)
    qtbot.waitUntil(window.isVisible)

    assert window._startup_settled
    assert not window._startup_complete
    assert window.workspace_page.isEnabled()
    assert "部分界面初始化失败" in window.workspace_page.log_text.toPlainText()


def test_close_during_hidden_preparation_cancels_the_pending_display(qtbot):
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)
    window.show_when_ready(activate=True)
    window.close()
    window._maybe_finish_startup_preparation()
    window._show_prepared_window()

    assert window._startup_aborted
    assert not window.isVisible()
    assert not window._startup_settled


@pytest.mark.serial
def test_initial_wallpaper_preferences_are_applied_before_children_and_decode_once(
    qtbot, monkeypatch, tmp_path, backdrop_ui,
):
    from PyQt5.QtGui import QColor, QImage
    from gui.window_background import WindowBackgroundImage

    path = tmp_path / "wallpaper.png"
    image = QImage(24, 16, QImage.Format_RGB32)
    image.fill(QColor("#345678"))
    assert image.save(str(path))
    store = UserSettingsStore()
    data = store.load()
    data.update(window_background_image_path=str(path), window_surface_opacity=37,
                window_control_opacity=42, window_background_opacity=28)
    store.save(data)
    loads = []
    before_children = []
    original_load = WindowBackgroundImage.load
    original_init_ui = MainWindow._init_ui

    def load(background, source):
        loads.append(source)
        original_load(background, source)

    def init_ui(window):
        before_children.append((window.property("_vrfBackgroundActive"),
                                window.property("_vrfSurfaceOpacity"),
                                window.property("_vrfControlOpacity")))
        original_init_ui(window)

    monkeypatch.setattr(WindowBackgroundImage, "load", load)
    monkeypatch.setattr(MainWindow, "_init_ui", init_ui)
    window = MainWindow()
    qtbot.addWidget(window)
    assert before_children == [(True, 37, 42)]
    assert loads == [str(path)]

    data = store.load()
    data["window_surface_opacity"] = 19
    store.save(data)
    window._load_ui_settings()
    assert window.property("_vrfSurfaceOpacity") == 19
    assert loads == [str(path)]


def test_local_metadata_discovered_before_submission_page_build_is_not_lost(
    qtbot, monkeypatch, tmp_path
):
    """早于统一投稿页构建的转录元数据仍进入同一会话和选择器。"""
    monkeypatch.setattr(
        WhisperTranscribePage, "_start_orphan_temp_sweep_async", lambda self: None
    )
    monkeypatch.setattr(
        BiliUploadPage, "_launch_media_discovery", lambda *_args: None
    )
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)

    finish_whisper = next(
        index
        for index, entry in enumerate(_STARTUP_STEPS)
        if entry[0] == "_finish_whisper_transcribe_page"
    )
    for _ in range(finish_whisper - window._startup_step + 1):
        window._advance_startup_step()
    assert window._startup_step == finish_whisper + 1

    assert hasattr(window, "whisper_transcribe_page")
    assert not hasattr(window, "bili_upload_page")
    media_path = tmp_path / "first-import.mp4"
    media_path.write_bytes(b"video")
    metadata = VideoMetadata(
        key=str(media_path),
        title="First Import",
        media_path=str(media_path),
    )
    monkeypatch.setattr(
        window.whisper_transcribe_page,
        "_probe_metadata_async",
        lambda _path: window.whisper_transcribe_page.metadata_discovered.emit(metadata),
    )

    window.whisper_transcribe_page._add_input_paths([str(media_path)])

    assert window.whisper_transcribe_page.input_list.currentItem() is None
    assert window._pending_video_metadata == [metadata]
    submission_step = next(
        index
        for index, entry in enumerate(_STARTUP_STEPS)
        if entry[0] == "_build_bili_upload_page"
    )
    steps_until_submission = submission_step - window._startup_step + 1
    assert steps_until_submission > 0
    for _ in range(steps_until_submission):
        window._advance_startup_step()

    assert window._pending_video_metadata == [metadata]
    window.complete_startup()
    page = window.bili_upload_page
    assert page.archive_selector.count() == 1
    assert page.source_form.title_edit.text() == "First Import"
    assert page.archive_form.selection().video_path == str(media_path)
    assert window._pending_video_metadata == []


@pytest.mark.serial
def test_the_workspace_page_is_frozen_until_the_rest_is_in_place(qtbot):
    """补建期间翻译页的按钮接的是读设置页控件的方法，禁用是唯一安全的状态。"""
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)

    assert window.workspace_page.isEnabled() is False

    _drain_startup(qtbot, window)
    assert window.workspace_page.isEnabled() is True


@pytest.mark.serial
def test_deferred_startup_ends_up_where_synchronous_construction_starts(qtbot):
    deferred = MainWindow(defer_startup=True)
    qtbot.addWidget(deferred)
    _drain_startup(qtbot, deferred)

    synchronous = MainWindow()
    qtbot.addWidget(synchronous)

    assert deferred.stackedWidget.count() == synchronous.stackedWidget.count()
    assert [
        deferred.stackedWidget.widget(i).objectName()
        for i in range(deferred.stackedWidget.count())
    ] == [
        synchronous.stackedWidget.widget(i).objectName()
        for i in range(synchronous.stackedWidget.count())
    ]
    # 导航项顺序也要一致：主题按钮与「设置」项共用 bottomLayout，顺序反了看得出来。
    assert list(deferred.navigationInterface.items) == list(
        synchronous.navigationInterface.items
    )
    assert deferred.theme_toggle_button.text() == synchronous.theme_toggle_button.text()


@pytest.mark.parametrize("attribute", ["chk_use_glossary", "batch_mode_combo", "settings_page"])
def test_complete_startup_finishes_the_remaining_steps_on_demand(qtbot, attribute):
    """需要在补建完成前访问设置页控件的调用方靠它把半成品补完。

    关闭路径不再走这里：`closeEvent` 改成中止补建，见
    `test_close_aborts_the_startup_chain_instead_of_finishing_it`。
    """
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)

    window.complete_startup()

    assert window._startup_step == len(_STARTUP_STEPS)
    assert hasattr(window, attribute)


def test_every_startup_step_names_a_main_window_method():
    """步骤表的每一项是 `(方法名, *实参)`；写错方法名要在这里炸，而不是启动时。"""
    for entry in _STARTUP_STEPS:
        name, *_args = entry
        assert callable(getattr(MainWindow, name, None)), name


def test_deferred_startup_logs_a_failed_step_and_keeps_scheduling(
    qtbot, monkeypatch, caplog
):
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)
    scheduled = []
    monkeypatch.setattr(
        window,
        "_advance_startup_step",
        lambda: (_ for _ in ()).throw(RuntimeError("broken startup chunk")),
    )
    monkeypatch.setattr(window, "_schedule_next_startup_step", lambda: scheduled.append(1))

    with caplog.at_level(logging.ERROR, logger="gui.main_window"):
        window._run_next_startup_step()

    assert scheduled == [1]
    assert "broken startup chunk" in caplog.text


def _run_every_startup_step(window) -> None:
    """把整张步骤表按真实路径（`_run_next_startup_step`）跑完。

    直接调 `_advance_startup_step` 会让失败逃到调用方，掩盖「链条继续往下走」
    这件事；补建实际走的是带 try 的那一层。
    """
    while window._startup_step < len(_STARTUP_STEPS):
        window._run_next_startup_step()


def test_a_failed_startup_step_still_unfreezes_the_workspace(qtbot, monkeypatch):
    """一处失败不能换来一个永久禁用、且不作任何解释的界面（N-11）。

    设置分栏建不出来时，后续 attach 与收尾会连锁失败，收尾最后一行的解冻永远
    跑不到——翻译页保持 disabled，用户什么都点不了。
    """
    monkeypatch.setattr(
        SettingsPage,
        "build_step",
        lambda self, window, step: (_ for _ in ()).throw(RuntimeError("broken tab")),
    )
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)
    assert window.workspace_page.isEnabled() is False

    _run_every_startup_step(window)

    assert window.workspace_page.isEnabled() is True
    assert window._startup_failures
    # 控件上还是构造默认值，这次绝不能把它们写回存储。
    assert window._startup_complete is False
    assert "部分界面初始化失败" in window.workspace_page.log_text.toPlainText()


def test_a_failed_page_build_skips_the_steps_that_depend_on_it(qtbot, monkeypatch):
    """依赖缺失的步骤不该再跑一遍去抛 AttributeError，把第一现场淹掉（N-11）。"""
    monkeypatch.setattr(
        MainWindow,
        "_build_online_video_page",
        lambda self: (_ for _ in ()).throw(RuntimeError("no online video page")),
    )
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)

    _run_every_startup_step(window)

    assert not hasattr(window, "online_video_page")
    # 依赖在线视频页的统一投稿页被跳过，设置页照常建好。
    assert not hasattr(window, "bili_upload_page")
    assert hasattr(window, "settings_page")
    skipped = {step: detail for step, detail in window._startup_failures}
    assert "online_video_page" in skipped["_build_bili_upload_page"]
    assert window.workspace_page.isEnabled() is True


def test_a_clean_deferred_startup_records_no_failure(qtbot):
    """降级路径的对照：一切正常时既不降级，也照常允许写回设置。"""
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)

    _run_every_startup_step(window)

    assert window._startup_failures == []
    assert window._startup_complete is True
    assert window.workspace_page.isEnabled() is True
    assert "部分界面初始化失败" not in window.workspace_page.log_text.toPlainText()


@pytest.mark.serial
def test_component_auto_check_is_queued_after_settings_restore(qtbot, monkeypatch):
    """The page may only start network work in a later event-loop turn."""

    window = MainWindow()
    qtbot.addWidget(window)
    page = window.settings_page.components_page
    calls = []
    monkeypatch.setattr(
        page,
        "maybe_schedule_auto_check",
        lambda: calls.append(window._startup_complete),
    )

    qtbot.waitUntil(lambda: bool(calls))
    assert calls == [True]


def test_unified_submission_page_builds_after_online_video_before_settings():
    names = [entry[0] for entry in _STARTUP_STEPS]

    assert names.index("_build_online_video_page") < names.index(
        "_build_bili_upload_page"
    ) < names.index("_build_settings_page")


def test_the_settings_build_steps_attach_every_tab_in_order():
    """分栏进容器的顺序就是分栏从左到右的顺序，中途插一步都会挪位置。"""
    attached = [
        step.partition(":")[0]
        for step in SETTINGS_STEPS
        if step.endswith(":attach") or step == f"components:{COMPONENT_CHUNKS[0]}"
    ]
    assert attached == [key for key, _, _ in TAB_SPECS]
    # 组件栏不走「造内容再挂」那两步，它是挂完空壳再逐块填。
    assert [step.partition(":")[2] for step in SETTINGS_STEPS
            if step.startswith("components:")] == list(COMPONENT_CHUNKS)


def test_the_whisper_build_steps_cover_every_subpage_and_advanced_chunk():
    assert [step for step in WHISPER_STEPS if ":" not in step] == [
        route_key for route_key, _, _ in SUBPAGE_SPECS
    ]
    assert [step.partition(":")[2] for step in WHISPER_STEPS
            if step.startswith("advanced:")] == list(ADVANCED_CHUNKS)


def test_no_startup_step_grows_more_than_one_whisper_subpage(qtbot):
    """五个子页一次建完是补建里最贵的一块，拆开之后不许再合回去。"""
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)

    counts = []
    for entry in _step_by_step(window):
        if entry[0] == "_build_whisper_step":
            counts.append(len(window.whisper_transcribe_page.sub_navigation.items))
        if entry[0] == "_finish_whisper_transcribe_page":
            break

    assert max(b - a for a, b in zip(counts, counts[1:])) <= 1
    assert counts[-1] == len(SUBPAGE_SPECS)


def test_no_startup_step_grows_more_than_one_settings_tab(qtbot):
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)

    counts = []
    for entry in _step_by_step(window):
        if entry[0] == "_build_settings_step":
            counts.append(window.settings_page.stack.count())

    assert max(b - a for a, b in zip(counts, counts[1:])) <= 1
    assert counts[-1] == len(TAB_SPECS)


@pytest.mark.serial
def test_the_settings_tabs_end_up_in_the_same_order_as_synchronous_construction(qtbot):
    """分栏是分两步（造内容、挂容器）补上去的，顺序错了只会在这里看得出来。"""
    deferred = MainWindow(defer_startup=True)
    qtbot.addWidget(deferred)
    _drain_startup(qtbot, deferred)

    synchronous = MainWindow()
    qtbot.addWidget(synchronous)

    assert list(deferred.settings_page.navigation.items) == list(
        synchronous.settings_page.navigation.items
    )
    assert list(deferred.whisper_transcribe_page.sub_navigation.items) == list(
        synchronous.whisper_transcribe_page.sub_navigation.items
    )
    assert deferred.settings_page.navigation.current_route() == "api"


def _settings_group_snapshot() -> dict[str, str]:
    """把隔离出来的 QSettings 里 settings 组整组读成一个可对比的平铺字典。"""
    settings = QSettings(TEST_QSETTINGS_ORG, TEST_USER_SETTINGS_APP)
    settings.sync()
    settings.beginGroup("settings")
    try:
        return {key: repr(settings.value(key)) for key in settings.allKeys()}
    finally:
        settings.endGroup()


def test_close_aborts_the_startup_chain_instead_of_finishing_it(qtbot):
    """关窗曾经先把剩下的页面全建完（本机实测最多 2.9 秒的「点了没反应」）。

    补出来的页面唯一的用途就是马上被销毁，所以现在改成中止：关完之后剩余步骤
    必须原样留在那里，一步都不许再跑。
    """
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)
    remaining_before = len(_STARTUP_STEPS) - window._startup_step
    assert remaining_before > 0

    window.close()

    assert window._startup_aborted is True
    assert len(_STARTUP_STEPS) - window._startup_step == remaining_before
    assert not hasattr(window, "settings_page")
    # 中止标记一旦置位，排在队列里的那一轮 singleShot 也必须空转。
    window._run_next_startup_step()
    assert len(_STARTUP_STEPS) - window._startup_step == remaining_before


def test_closing_mid_build_does_not_touch_any_stored_setting(qtbot):
    """补建期间关窗必须一个设置键都不动。

    这条是整件事的要害：半成品窗口上的设置控件要么不存在，要么拿的是构造默认
    值（`_load_ui_settings` 还没跑）。照常保存等于把用户存过的每一项静默重置成
    默认——比「这次没保存」严重得多。存进去一组明显非默认的取值，关完再逐键对。
    """
    store = UserSettingsStore()
    stored = store.load()
    stored.update({
        "batch_limit": 16,
        "context_size": 2,
        "preview_font_size": 17,
        "target_visual_chars": 21,
        "translate_filename": False,
        "batch_output_dir": r"D:\probe\out",
    })
    store.save(stored)
    before = _settings_group_snapshot()
    assert before, "前置条件：设置组必须已经有内容，否则这条用例证明不了任何事"

    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)
    assert window._startup_complete is False
    window.close()

    assert _settings_group_snapshot() == before
    assert store.load()["batch_limit"] == 16


def test_closing_mid_build_still_saves_what_does_not_come_from_the_settings_page(qtbot):
    """跳过的只有设置类保存；窗口几何这类不依赖设置页控件的照常落盘。"""
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)
    saved: list[str] = []
    window._save_window_state = lambda: saved.append("window_state")
    window.api_config.save = lambda path: saved.append("api_config") if path == window._api_config_save_path else pytest.fail("unfrozen API save path")
    window.glossary.auto_save = lambda: saved.append("glossary")
    window.proper_noun_manager.auto_save = lambda: saved.append("proper_nouns")

    window.close()

    assert saved == ["window_state", "api_config", "proper_nouns"]


def test_closing_mid_build_never_raises_on_a_page_that_was_never_built(qtbot):
    """收尾要能接住「这一页根本不存在」。

    PyQt5 里槽里逃出来的 AttributeError 是 qFatal + abort，不是一条栈回溯，
    所以这里钉的是「关得掉」而不是「报错好看」。
    """
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)
    for page in (
        "whisper_transcribe_page",
        "online_video_page",
        "bili_upload_page",
        "settings_page",
    ):
        assert not hasattr(window, page)

    event = QCloseEvent()
    window.closeEvent(event)

    assert not event.isAccepted()
    assert window._session_flush_complete
    final_event = QCloseEvent()
    window.closeEvent(final_event)
    assert final_event.isAccepted()


def test_closing_with_a_half_built_whisper_page_is_safe(qtbot):
    """语音转字幕页有一个中间状态：外壳建好了、五个子页一个都还没有。

    它是**存在**的，所以 `getattr` 那道门禁放行，`shutdown()` 会一路走到读子页
    控件的 `_stop_monitor`。实测这里会抛 KeyError('settings')，接着是
    AttributeError('auto_status_label')，关窗进程直接 0xC0000409 退出。
    """
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)
    window._advance_startup_step()  # _build_whisper_transcribe_page
    assert hasattr(window, "whisper_transcribe_page")
    assert window.whisper_transcribe_page._build_finished is False

    event = QCloseEvent()
    window.closeEvent(event)

    assert not event.isAccepted()
    assert window._session_flush_complete
    final_event = QCloseEvent()
    window.closeEvent(final_event)
    assert final_event.isAccepted()


@pytest.mark.serial
def test_complete_startup_never_runs_a_step_twice(qtbot):
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)
    _drain_startup(qtbot, window)
    pages = [window.stackedWidget.widget(i) for i in range(window.stackedWidget.count())]

    window.complete_startup()

    assert [
        window.stackedWidget.widget(i) for i in range(window.stackedWidget.count())
    ] == pages
