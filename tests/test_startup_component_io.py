"""Startup must not hash optional gigabyte-sized components behind a hidden page."""

from __future__ import annotations

import threading

import pytest
from PyQt5.QtCore import QThread
from PyQt5.QtWidgets import QWidget

from gui.pages.components_settings_page import BUILD_CHUNKS, ComponentsSettingsPage
from subforge_app.components import installer
from subforge_app.components.models import OperationPhase
from subforge_app.components.resolver import ComponentResolver
from tests.test_components_settings_page import (
    FakeResolver, FakeService, FakeServiceFactory, FakeSettingsStore, _managed_resolution,
)


pytestmark = pytest.mark.serial


def _page(qtbot, resolver=None):
    owner = QWidget()
    owner._settings_store = FakeSettingsStore()
    resolver = resolver or FakeResolver(QThread.currentThread())
    factory = FakeServiceFactory()
    page = ComponentsSettingsPage(
        owner, parent=owner, resolver=resolver,
        service_factory=factory, defer_build=True,
    )
    qtbot.addWidget(owner)
    for chunk in BUILD_CHUNKS:
        page.build_chunk(chunk)
    page.finish_build()
    return owner, page, resolver, factory


def test_hidden_build_and_preference_restore_do_not_read_component_payloads(qtbot):
    owner, page, resolver, _factory = _page(qtbot)
    page.select_whisper_model("small")
    page.select_hunspell("fr")
    page.finish_build()
    assert resolver.calls == []
    assert page.active_task_count == 0

    owner.show()
    page.show()
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    expected = set(page.rows)
    assert {component_id for component_id, _ in resolver.calls} == expected
    assert len(resolver.calls) == len(expected)
    page.hide()
    page.show()
    assert len(resolver.calls) == len(expected)


def test_initial_verifications_are_serial_and_pause_when_hidden(qtbot):
    started, release = threading.Event(), threading.Event()

    class BlockingResolver(FakeResolver):
        def resolve(self, component_id):
            if not started.is_set():
                started.set()
                assert release.wait(10)
            return super().resolve(component_id)

    resolver = BlockingResolver(QThread.currentThread())
    owner, page, _, _factory = _page(qtbot, resolver)
    owner.show()
    page.show()
    try:
        qtbot.waitUntil(started.is_set)
        assert page.active_task_count == 1
        page.hide()
    finally:
        release.set()
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    assert len(resolver.calls) == 1
    assert page._initial_resolutions
    page.show()
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    assert len(resolver.calls) == len(page.rows)


def test_hidden_auto_check_keeps_upstream_results_until_local_verification(qtbot):
    owner, page, resolver, factory = _page(qtbot)
    page._wall_clock = lambda: 100_000.0
    page.apply_component_update_settings({"auto_check_enabled": True})
    page.maybe_schedule_auto_check()
    qtbot.waitUntil(lambda: not page._check_all_active and page.active_task_count == 0)
    assert factory.services
    assert resolver.calls == []
    assert set(page._check_all_results.values()) == {"pending_resolution"}
    assert "本地安装待校验" in page.component_updates_overview.contentLabel.text()
    operations = dict(page._check_all_operation_ids)
    snapshots = {key: value.snapshot for key, value in page._presenters.items()}
    assert page.component_update_settings["last_success_at"] == 100_000.0

    owner.show()
    page.show()
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    assert "pending_resolution" not in page._check_all_results.values()
    assert "本地安装待校验" not in page.component_updates_overview.contentLabel.text()
    assert page._check_all_operation_ids == operations
    assert {key: value.snapshot for key, value in page._presenters.items()} == snapshots


def test_hidden_and_visible_inventory_both_read_zero_payload_bytes(
    qtbot, tmp_path, monkeypatch,
):
    resolver = ComponentResolver(app_root=tmp_path, which=lambda _name: None)
    sources = []
    for name in ("ffmpeg.exe", "ffprobe.exe"):
        path = tmp_path / name
        path.write_bytes(b"synthetic component" * 4096)
        sources.append((path, name))
    installer.install_component_files(
        "ffmpeg", "test-v1", sources,
        packages_dir=resolver.managed_root / "packages",
        active_dir=resolver.managed_root / "active",
    )
    installer._HASH_CACHE.clear()
    real_identity = installer._stream_identity
    reads = []

    def identity(stream):
        size, digest = real_identity(stream)
        reads.append(size)
        return size, digest

    monkeypatch.setattr(installer, "_stream_identity", identity)
    owner, page, _, _factory = _page(qtbot, resolver)
    assert reads == []
    owner.show()
    page.show()
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    assert reads == []
    assert page._presenters["ffmpeg"].resolved.available


def test_shutdown_discards_unstarted_inventory(qtbot):
    owner, page, resolver, _factory = _page(qtbot)
    page.shutdown()
    owner.show()
    page.show()
    assert not page._initial_resolutions
    assert resolver.calls == []


def test_initial_resolution_failure_does_not_stall_remaining_rows(qtbot):
    class FailingResolver(FakeResolver):
        def resolve(self, component_id):
            if component_id == "yt-dlp":
                raise OSError("synthetic unreadable package")
            return super().resolve(component_id)

    owner, page, resolver, _factory = _page(qtbot, FailingResolver(QThread.currentThread()))
    owner.show()
    page.show()
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    assert len(resolver.calls) == len(page.rows) - 1
    assert page.rows["yt-dlp"].state.error_details
    assert not page._initial_resolutions


@pytest.mark.real_components_page
def test_desktop_startup_leaves_real_component_page_inventory_idle(qtbot, monkeypatch):
    from gui.main_window import MainWindow
    from gui.pages import components_settings_page as page_module

    resolver = FakeResolver(QThread.currentThread())
    monkeypatch.setattr(page_module, "configured_component_resolver", lambda: resolver)
    monkeypatch.setattr(MainWindow, "_queue_component_update_auto_check", lambda self: None)
    monkeypatch.setattr(MainWindow, "_schedule_api_connection_check", lambda self: None)
    window = MainWindow(defer_startup=True)
    qtbot.addWidget(window)
    window.show_when_ready()
    qtbot.waitUntil(lambda: window._startup_settled, timeout=30000)
    page = window.settings_page.components_page
    assert window.isVisible()
    assert page.active_task_count == 0
    assert resolver.calls == []
    window.stackedWidget.setAnimationEnabled(False)
    window.switchTo(window.settings_page)
    window.settings_page.show_route("components")
    qtbot.waitUntil(lambda: len(resolver.calls) == len(page.rows) and page.active_task_count == 0)


def test_failed_deferred_verification_settles_auto_check_summary(qtbot):
    class FailingResolver(FakeResolver):
        def resolve(self, component_id):
            if component_id == "yt-dlp":
                raise OSError("synthetic unreadable package")
            return super().resolve(component_id)

    owner, page, _, _factory = _page(qtbot, FailingResolver(QThread.currentThread()))
    page.apply_component_update_settings({"auto_check_enabled": True})
    page.maybe_schedule_auto_check()
    qtbot.waitUntil(lambda: not page._check_all_active and page.active_task_count == 0)
    owner.show()
    page.show()
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    assert page._check_all_results["yt-dlp"] == "failed"
    assert "pending_resolution" not in page._check_all_results.values()


def test_local_inventory_is_not_blocked_by_queued_network_queries(qtbot):
    owner, page, resolver, _factory = _page(qtbot)
    release = threading.Event()
    started = []

    class SlowService(FakeService):
        def check(self, component_id, **kwargs):
            started.append(component_id)
            assert release.wait(10)
            return super().check(component_id, **kwargs)

    page._service_factory = lambda callback: SlowService(callback)
    page.apply_component_update_settings({"auto_check_enabled": True})
    page.maybe_schedule_auto_check()
    try:
        qtbot.waitUntil(lambda: len(started) == len(page.rows))
        owner.show()
        page.show()
        qtbot.waitUntil(lambda: len(resolver.calls) == len(page.rows))
        assert len(started) == len(page.rows)
        assert all(presenter.resolved is not None for presenter in page._presenters.values())
    finally:
        release.set()
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    assert "pending_resolution" not in page._check_all_results.values()


def test_selector_change_after_hidden_auto_check_does_not_leave_stale_pending_result(qtbot):
    owner, page, resolver, _factory = _page(qtbot)
    page.apply_component_update_settings({"auto_check_enabled": True})
    page.maybe_schedule_auto_check()
    qtbot.waitUntil(lambda: not page._check_all_active and page.active_task_count == 0)
    previous = page.selected_whisper_model_id
    page.select_whisper_model("small")
    assert previous not in page._check_all_results
    owner.show()
    page.show()
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    assert previous not in {component_id for component_id, _ in resolver.calls}
    assert "pending_resolution" not in page._check_all_results.values()
    assert "本地安装待校验" not in page.component_updates_overview.contentLabel.text()


def test_delayed_local_assessment_does_not_repeat_auto_update_notice(qtbot, monkeypatch):
    from gui.pages import components_settings_page as page_module

    owner, page, _, _factory = _page(qtbot)
    presenter = page._presenters["deno"]
    page.rows["deno"].apply(presenter.apply_resolution(
        _managed_resolution("deno", package_identity={"different": True})
    ))
    notices = []
    monkeypatch.setattr(page_module.InfoBar, "info", lambda **kwargs: notices.append(kwargs))
    page.apply_component_update_settings({"auto_check_enabled": True})
    page.maybe_schedule_auto_check()
    qtbot.waitUntil(lambda: not page._check_all_active and page.active_task_count == 0)
    assert [notice["title"] for notice in notices] == ["发现组件更新"]
    owner.show()
    page.show()
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    assert [notice["title"] for notice in notices] == ["发现组件更新"]


def test_local_failure_does_not_retire_in_flight_official_query(qtbot):
    class FailingResolver(FakeResolver):
        def resolve(self, component_id):
            if component_id == "yt-dlp":
                raise OSError("synthetic unreadable package")
            return super().resolve(component_id)

    owner, page, resolver, _factory = _page(qtbot, FailingResolver(QThread.currentThread()))
    release = threading.Event()
    started = []

    class SlowService(FakeService):
        def _set(self, snapshot):
            result = super()._set(snapshot)
            if (snapshot.component_id == "yt-dlp"
                    and snapshot.phase is OperationPhase.QUERYING_UPSTREAM):
                started.append(snapshot.component_id)
                assert release.wait(10)
            return result

    page._service_factory = lambda callback: SlowService(callback)
    page.apply_component_update_settings({"auto_check_enabled": True})
    page.maybe_schedule_auto_check()
    try:
        qtbot.waitUntil(lambda: bool(started))
        qtbot.waitUntil(lambda: page._presenters["yt-dlp"].snapshot is not None)
        owner.show()
        page.show()
        qtbot.waitUntil(lambda: len(resolver.calls) == len(page.rows) - 1)
        qtbot.waitUntil(lambda: page.rows["yt-dlp"].state.error_details is not None)
        assert page._presenters["yt-dlp"].snapshot is not None
    finally:
        release.set()
    qtbot.waitUntil(lambda: not page._check_all_active and page.active_task_count == 0)
    assert page._check_all_results["yt-dlp"] == "failed"
