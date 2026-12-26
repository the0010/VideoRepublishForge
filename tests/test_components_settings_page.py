from __future__ import annotations

import threading
from pathlib import Path

import pytest
from PyQt5.QtCore import QThread, QThreadPool, QTimer, Qt
from PyQt5.QtWidgets import QDialog, QWidget
from qfluentwidgets import EditableComboBox, FluentIcon

from gui.component_update_presenter import (
    ComponentUpdateAction,
    ComponentUpdatePresenter,
)
from gui.components.component_update_card import ComponentUpdateCard
from gui.pages.components_settings_page import ComponentCheckOrigin, ComponentsSettingsPage
from gui.pages import components_settings_page as page_module
from gui.platform_actions import OpenFolderResult
from subforge_app.components import (
    COMPONENT_CATALOG,
    ArtifactCandidate,
    ComponentCandidate,
    HealthState,
    ComponentVersionChoice,
    InstalledFileInfo,
    InstalledPackageInfo,
    InstalledPackageOrigin,
    OperationPhase,
    OperationSnapshot,
    ResolvedComponent,
    ResolutionSource,
    SourceKind,
    candidate_package_identity,
)
from subforge_app.components.hunspell_catalog import (
    INSTALLABLE_HUNSPELL_ENTRIES,
)
from subforge_app.components.whisper_models import SUPPORTED_WHISPER_MODELS


pytestmark = pytest.mark.serial


def _candidate(component_id: str, source=SourceKind.OFFICIAL) -> ComponentCandidate:
    return ComponentCandidate(
        component_id=component_id,
        version="test-v1",
        artifacts=(
            ArtifactCandidate(
                url="https://example.test/component.bin",
                filename="component.bin",
                sha256="0" * 64,
                size=100,
                source_type="direct",
            ),
        ),
        source_kind=source,
    )


def _managed_resolution(
    component_id: str, *, package_identity
) -> ResolvedComponent:
    root = Path("C:/components") / component_id.replace(":", "-")
    package = InstalledPackageInfo(
        component_id=component_id,
        version="installed-v1",
        package_root=root,
        files=(InstalledFileInfo("component.bin", 100, "0" * 64),),
        package_identity=package_identity,
        source_kind=InstalledPackageOrigin.OFFICIAL,
    )
    return ResolvedComponent(
        spec=COMPONENT_CATALOG[component_id],
        source=ResolutionSource.MANAGED,
        health=HealthState.AVAILABLE,
        root=root,
        files=(root / "component.bin",),
        managed_health=HealthState.AVAILABLE,
        managed_package=package,
    )


class FakeSettingsStore:
    pass


class FakeResolver:
    def __init__(self, gui_thread) -> None:
        self.gui_thread = gui_thread
        self.calls = []
        self.installed = set()
        self.failures = set()
        self.sources = {
            "yt-dlp": ResolutionSource.EXPLICIT,
            "ffmpeg": ResolutionSource.LEGACY,
            "deno": ResolutionSource.PATH,
            "pot-provider": ResolutionSource.MANAGED,
        }

    def resolve(self, component_id):
        self.calls.append((component_id, QThread.currentThread()))
        if component_id in self.failures:
            raise RuntimeError("resolver refresh failed")
        source = (
            ResolutionSource.MANAGED
            if component_id in self.installed
            else self.sources.get(component_id, ResolutionSource.MISSING)
        )
        available = source is not ResolutionSource.MISSING
        path = Path("C:/components") / component_id.replace(":", "-") / "asset.bin"
        return ResolvedComponent(
            spec=COMPONENT_CATALOG[component_id],
            source=source,
            health=HealthState.AVAILABLE if available else HealthState.MISSING,
            root=path.parent if available else None,
            files=(path,) if available else (),
        )


class FakeService:
    def __init__(
        self,
        callback,
        *,
        mode="ready",
        installed=None,
    ) -> None:
        self.callback = callback
        self.mode = mode
        self.installed = installed
        self.calls = []
        self.started = threading.Event()
        self.release = threading.Event()
        self._snapshot = None
        self._lock = threading.Lock()
        self.fallback_availability = []

    def _set(self, snapshot):
        with self._lock:
            self._snapshot = snapshot
        if self.callback is not None:
            self.callback(snapshot)
        return snapshot

    def check(self, component_id, *, fallback_available):
        self.calls.append(("check", QThread.currentThread()))
        self.fallback_availability.append(fallback_available)
        operation_id = f"operation-{id(self)}"
        mode = self.mode.get(component_id, "ready") if isinstance(self.mode, dict) else self.mode
        self._set(OperationSnapshot(operation_id, component_id))
        self._set(
            OperationSnapshot(
                operation_id, component_id, OperationPhase.QUERYING_UPSTREAM
            )
        )
        self.started.set()
        if mode == "exception":
            raise RuntimeError("component check crashed")
        if mode == "slow":
            self.release.wait(3)
            with self._lock:
                if self._snapshot.phase is OperationPhase.CANCELLED:
                    return self._snapshot
        if mode == "awaiting":
            if not fallback_available:
                return self._set(
                    OperationSnapshot(
                        operation_id,
                        component_id,
                        OperationPhase.FAILED,
                        error="official endpoint unavailable",
                    )
                )
            return self._set(
                OperationSnapshot(
                    operation_id,
                    component_id,
                    OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
                    error="official endpoint unavailable",
                )
            )
        if mode == "failed":
            return self._set(
                OperationSnapshot(
                    operation_id,
                    component_id,
                    OperationPhase.FAILED,
                    error="component check failed",
                )
            )
        return self._set(
            OperationSnapshot(
                operation_id,
                component_id,
                OperationPhase.READY,
                candidate=_candidate(component_id),
            )
        )

    def install(self, operation_id):
        self.calls.append(("install", QThread.currentThread()))
        current = self.snapshot(operation_id)
        self._set(
            OperationSnapshot(
                operation_id,
                current.component_id,
                OperationPhase.DOWNLOADING,
                candidate=current.candidate,
                bytes_done=50,
                bytes_total=100,
            )
        )
        if self.installed is not None:
            self.installed.add(current.component_id)
        return self._set(
            OperationSnapshot(
                operation_id,
                current.component_id,
                OperationPhase.COMPLETE,
                candidate=current.candidate,
                bytes_done=100,
                bytes_total=100,
            )
        )

    def install_from_local_artifacts(self, operation_id, selected_paths):
        self.local_paths = tuple(selected_paths)
        self.calls.append(("install_local", QThread.currentThread()))
        return self.install(operation_id)

    def approve_fallback(self, operation_id):
        self.calls.append(("approve_fallback", QThread.currentThread()))
        current = self.snapshot(operation_id)
        return self._set(
            OperationSnapshot(
                operation_id,
                current.component_id,
                OperationPhase.READY,
                candidate=_candidate(current.component_id, SourceKind.FALLBACK),
            )
        )

    def retry_official(self, operation_id):
        self.calls.append(("retry_official", QThread.currentThread()))
        current = self.snapshot(operation_id)
        return self._set(
            OperationSnapshot(
                operation_id,
                current.component_id,
                OperationPhase.READY,
                candidate=_candidate(current.component_id),
            )
        )

    def cancel(self, operation_id):
        self.calls.append(("cancel", QThread.currentThread()))
        current = self.snapshot(operation_id)
        self.release.set()
        return self._set(
            OperationSnapshot(
                operation_id,
                current.component_id,
                OperationPhase.CANCELLED,
                candidate=current.candidate,
                error="cancelled by user",
            )
        )

    def snapshot(self, operation_id):
        with self._lock:
            assert self._snapshot.operation_id == operation_id
            return self._snapshot


class FakeServiceFactory:
    def __init__(self, *, mode="ready", installed=None) -> None:
        self.mode = mode
        self.installed = installed
        self.services = []

    def __call__(self, *, callback=None):
        service = FakeService(
            callback,
            mode=self.mode,
            installed=self.installed,
        )
        self.services.append(service)
        return service


class NoCallbackFakeServiceFactory:
    def __init__(self, *, mode="ready", installed=None) -> None:
        self.mode = mode
        self.installed = installed
        self.services = []

    def __call__(self):
        service = FakeService(
            None,
            mode=self.mode,
            installed=self.installed,
        )
        self.services.append(service)
        return service


class KwargsFakeServiceFactory(FakeServiceFactory):
    def __call__(self, **kwargs):
        service = FakeService(
            kwargs.get("callback"),
            mode=self.mode,
            installed=self.installed,
        )
        self.services.append(service)
        return service


def _make_page(qtbot, *, mode="ready"):
    owner = QWidget()
    owner._settings_store = FakeSettingsStore()
    gui_thread = QThread.currentThread()
    resolver = FakeResolver(gui_thread)
    factory = FakeServiceFactory(mode=mode, installed=resolver.installed)
    page = ComponentsSettingsPage(
        owner,
        service_factory=factory,
        resolver=resolver,
        parent=owner,
    )
    qtbot.addWidget(owner)
    owner.show()
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    return owner, page, resolver, factory


def _record_applied_phases(monkeypatch, page, component_id):
    phases = []
    presenter = page._presenters[component_id]
    apply_snapshot = presenter.apply_snapshot

    def record(snapshot, *, expected_operation_id=None):
        phases.append(snapshot.phase)
        return apply_snapshot(
            snapshot, expected_operation_id=expected_operation_id
        )

    monkeypatch.setattr(presenter, "apply_snapshot", record)
    return phases


def _set_current_snapshot(page, component_id, snapshot, service=None):
    if service is not None:
        page._services[component_id] = service
    page._operation_ids[component_id] = snapshot.operation_id
    presenter = page._presenters[component_id]
    presenter.expect_operation(snapshot.operation_id)
    assert presenter.apply_snapshot(
        snapshot, expected_operation_id=snapshot.operation_id
    )
    page._rows[component_id].apply(presenter.view_state)


def test_failed_build_chunk_is_retryable(qtbot, monkeypatch):
    owner = QWidget()
    owner._settings_store = FakeSettingsStore()
    page = ComponentsSettingsPage(owner, parent=owner, defer_build=True)
    qtbot.addWidget(owner)
    attempts = []

    def fail_once(key):
        attempts.append(key)
        if len(attempts) == 1:
            raise RuntimeError("temporary build failure")

    monkeypatch.setattr(page, "_build_component_group", fail_once)

    with pytest.raises(RuntimeError, match="temporary build failure"):
        page.build_chunk("tools")
    assert "tools" not in page._built_chunks

    page.build_chunk("tools")
    assert attempts == ["tools", "tools"]
    assert "tools" in page._built_chunks


def test_version_history_request_is_cancellable_on_row_change_and_shutdown(qtbot):
    owner = QWidget()
    owner._settings_store = FakeSettingsStore()
    service_calls = []

    class VersionHistoryService:
        def available_versions(self, component_id, *, cancellation_token=None):
            service_calls.append((component_id, cancellation_token))
            return ()

    service = VersionHistoryService()
    page = ComponentsSettingsPage(
        owner,
        service_factory=lambda *, callback: service,
        resolver=FakeResolver(QThread.currentThread()),
        parent=owner,
        defer_build=True,
    )
    qtbot.addWidget(owner)
    presenter = ComponentUpdatePresenter("engine")
    card = ComponentUpdateCard(FluentIcon.APPLICATION, presenter.view_state)
    qtbot.addWidget(card)
    page._rows["engine"] = card
    page._presenters["engine"] = presenter
    submitted = []
    page._submit = lambda _component_id, _action, operation, **_kwargs: submitted.append(
        operation
    )

    page._request_version_history(card)
    first_request_id, first_token = page._version_history_requests["engine"]
    assert first_request_id
    assert not first_token.is_cancelled
    assert submitted[0]() == ()
    assert service_calls == [("engine", first_token)]

    # Whisper rows are reused as the catalog selection changes. Exercise the
    # actual row-switch handler that retires a history request.
    previous_id = "whisper-model:base"
    next_id = "whisper-model:small"
    page._rows.pop("engine")
    page._presenters.pop("engine")
    page._rows[previous_id] = card
    page._presenters[previous_id] = ComponentUpdatePresenter(previous_id)
    page.whisper_model_row = card
    page.whisper_model_selector = EditableComboBox()
    page.whisper_model_selector.addItem("base", userData=previous_id)
    page.whisper_model_selector.addItem("small", userData=next_id)
    page.whisper_model_selector.setCurrentIndex(1)
    page.refresh_resolution = lambda _component_id: None
    page._on_whisper_model_selection_changed(1)

    assert first_token.is_cancelled
    assert card.component_id == next_id

    page._request_version_history(card)
    _second_request_id, second_token = page._version_history_requests[next_id]
    page.shutdown()

    assert second_token.is_cancelled
    assert page._version_history_requests == {}


def test_selected_history_version_is_checked_and_install_guard_matches_it(qtbot):
    owner = QWidget()
    owner._settings_store = FakeSettingsStore()
    resolver = FakeResolver(QThread.currentThread())

    class VersionAwareService(FakeService):
        def __init__(self, callback):
            super().__init__(callback, installed=resolver.installed)
            self.requested_versions = []

        def check(self, component_id, *, fallback_available, version=None):
            self.calls.append(("check", QThread.currentThread()))
            self.fallback_availability.append(fallback_available)
            self.requested_versions.append(version)
            operation_id = f"history-{id(self)}"
            return self._set(
                OperationSnapshot(
                    operation_id,
                    component_id,
                    OperationPhase.READY,
                    candidate=_candidate(component_id),
                    requested_version=version,
                )
            )

    class VersionAwareFactory:
        def __init__(self):
            self.services = []

        def __call__(self, *, callback=None):
            service = VersionAwareService(callback)
            self.services.append(service)
            return service

    factory = VersionAwareFactory()
    page = ComponentsSettingsPage(
        owner,
        service_factory=factory,
        resolver=resolver,
        parent=owner,
    )
    qtbot.addWidget(owner)
    owner.show()
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    row = page.rows["yt-dlp"]
    choice = ComponentVersionChoice("historical-tag", "2026-09-25 · historical-tag")
    page._version_choices_cache["yt-dlp"] = (choice,)
    row.apply_version_choices((choice,))
    row.version_selector.setCurrentIndex(1)

    qtbot.waitUntil(
        lambda: row.state.operation_phase is OperationPhase.READY
        and row.state.requested_version == "historical-tag"
        and page.active_task_count == 0
    )
    service = page._services["yt-dlp"]
    assert service.requested_versions == ["historical-tag"]
    assert service.fallback_availability == [False]
    assert row.primary_button.text() == "安装所选版本"

    expected_action = row.state.primary_action
    assert expected_action is not None
    page._selected_versions["yt-dlp"] = "different-tag"
    row.primary_button.click()
    assert not any(action == "install" for action, _thread in service.calls)

    page._selected_versions["yt-dlp"] = "historical-tag"
    row.primary_button.click()
    qtbot.waitUntil(
        lambda: any(action == "install" for action, _thread in service.calls)
        and page.active_task_count == 0
    )
    assert sum(action == "install" for action, _thread in service.calls) == 1


def test_deferred_page_can_submit_before_catalog_selectors_exist(qtbot):
    owner = QWidget()
    owner._settings_store = FakeSettingsStore()
    page = ComponentsSettingsPage(owner, parent=owner, defer_build=True)
    qtbot.addWidget(owner)

    page._submit("hunspell:en_US", "probe", lambda: None)
    page._submit("whisper-model:small", "probe", lambda: None)

    qtbot.waitUntil(lambda: page.active_task_count == 0)


def test_catalog_rows_are_grouped_and_resolved_in_background(qtbot):
    _owner, page, resolver, _factory = _make_page(qtbot)

    expected_rows = {
        component_id
        for component_id in COMPONENT_CATALOG
        if not component_id.startswith(("hunspell:", "whisper-model:"))
    } | {"hunspell:en_US"}
    expected_rows.add("whisper-model:large-v3-turbo")
    assert set(page.rows) == expected_rows
    assert len(page.rows) == len(expected_rows)
    assert {component_id for component_id, _thread in resolver.calls} == set(
        expected_rows
    )
    assert all(
        thread is not resolver.gui_thread for _component, thread in resolver.calls
    )
    assert page.rows["yt-dlp"].state.current_source_text == "显式路径"
    assert page.rows["ffmpeg"].state.current_source_text == "旧版路径"
    assert page.rows["deno"].state.current_source_text == "系统 PATH"
    assert page.rows["pot-provider"].state.current_source_text == "托管安装"


def test_primary_action_stays_disabled_until_local_resolution_finishes(qtbot):
    owner = QWidget()
    owner._settings_store = FakeSettingsStore()
    resolver = FakeResolver(QThread.currentThread())
    factory = FakeServiceFactory(installed=resolver.installed)
    page = ComponentsSettingsPage(
        owner,
        service_factory=factory,
        resolver=resolver,
        parent=owner,
    )
    qtbot.addWidget(owner)

    row = page.rows["yt-dlp"]
    assert row.primary_button.isEnabled() is False
    row.primary_button.click()
    assert factory.services == []

    qtbot.waitUntil(lambda: page.active_task_count == 0)
    assert row.primary_button.isEnabled() is True
    assert row.state.primary_action is ComponentUpdateAction.CHECK


def test_callback_service_snapshots_are_not_reapplied_from_task_return(
    qtbot, monkeypatch
):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    component_id = "yt-dlp"
    phases = _record_applied_phases(monkeypatch, page, component_id)

    page.check_component(component_id)
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    qtbot.waitUntil(
        lambda: page.rows[component_id].state.operation_phase is OperationPhase.READY
    )

    assert phases == [
        OperationPhase.IDLE,
        OperationPhase.QUERYING_UPSTREAM,
        OperationPhase.READY,
    ]


def test_kwargs_factory_that_forwards_callback_is_callback_authoritative(
    qtbot, monkeypatch
):
    owner = QWidget()
    owner._settings_store = FakeSettingsStore()
    resolver = FakeResolver(QThread.currentThread())
    factory = KwargsFakeServiceFactory(installed=resolver.installed)
    page = ComponentsSettingsPage(
        owner,
        service_factory=factory,
        resolver=resolver,
        parent=owner,
    )
    qtbot.addWidget(owner)
    owner.show()
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    component_id = "yt-dlp"
    phases = _record_applied_phases(monkeypatch, page, component_id)

    page.check_component(component_id)
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert phases == [
        OperationPhase.IDLE,
        OperationPhase.QUERYING_UPSTREAM,
        OperationPhase.READY,
    ]


def test_no_callback_service_uses_returned_snapshot_as_fallback(qtbot, monkeypatch):
    owner = QWidget()
    owner._settings_store = FakeSettingsStore()
    resolver = FakeResolver(QThread.currentThread())
    factory = NoCallbackFakeServiceFactory(installed=resolver.installed)
    page = ComponentsSettingsPage(
        owner,
        service_factory=factory,
        resolver=resolver,
        parent=owner,
    )
    qtbot.addWidget(owner)
    owner.show()
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    component_id = "yt-dlp"
    phases = _record_applied_phases(monkeypatch, page, component_id)

    page.check_component(component_id)
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert phases == [OperationPhase.READY]
    assert page.rows[component_id].state.operation_phase is OperationPhase.READY


def test_whisper_models_use_one_filterable_row_and_can_select_any_model(qtbot):
    _owner, page, resolver, _factory = _make_page(qtbot)

    assert page.selected_whisper_model_id == "whisper-model:large-v3-turbo"
    assert page.whisper_model_selector.count() == len(SUPPORTED_WHISPER_MODELS)
    assert len([key for key in page.rows if key.startswith("whisper-model:")]) == 1

    page.select_whisper_model("small")
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert page.selected_whisper_model_id == "whisper-model:small"
    assert "whisper-model:large-v3-turbo" not in page.rows
    assert page.rows["whisper-model:small"] is page.whisper_model_row
    assert any(
        component_id == "whisper-model:small" for component_id, _ in resolver.calls
    )


@pytest.mark.parametrize(
    ("selector_name", "selected_name"),
    (
        ("whisper_model_selector", "selected_whisper_model_id"),
        ("hunspell_selector", "selected_hunspell_id"),
    ),
)
def test_catalog_selector_rejects_keyboard_free_text(
    qtbot, selector_name, selected_name
):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    selector = getattr(page, selector_name)
    original_id = getattr(page, selected_name)
    original_text = selector.currentText()
    original_count = selector.count()

    selector.setFocus()
    qtbot.keyClick(selector, Qt.Key_A, modifier=Qt.ControlModifier)
    qtbot.keyClicks(selector, "not-in-the-catalog")
    qtbot.keyClick(selector, Qt.Key_Return)

    assert getattr(page, selected_name) == original_id
    assert selector.currentText() == original_text
    assert selector.count() == original_count


def test_hunspell_uses_one_filterable_row_and_can_select_any_language(qtbot):
    _owner, page, resolver, _factory = _make_page(qtbot)

    assert page.selected_hunspell_id == "hunspell:en_US"
    assert page.hunspell_selector.count() == len(INSTALLABLE_HUNSPELL_ENTRIES)
    assert len([key for key in page.rows if key.startswith("hunspell:")]) == 1

    page.select_hunspell("fr")
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert page.selected_hunspell_id == "hunspell:fr"
    assert "hunspell:en_US" not in page.rows
    assert page.rows["hunspell:fr"] is page.hunspell_row
    assert any(component_id == "hunspell:fr" for component_id, _ in resolver.calls)


def test_hunspell_archive_dictionaries_are_selectable_without_manual_download_hint(
    qtbot,
):
    _owner, page, resolver, _factory = _make_page(qtbot)

    page.select_hunspell("pl_PL")
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert page.selected_hunspell_id == "hunspell:pl_PL"
    assert page.hunspell_selector.count() == len(INSTALLABLE_HUNSPELL_ENTRIES) == 93
    assert not hasattr(page, "hunspell_excluded_label")
    assert any(component_id == "hunspell:pl_PL" for component_id, _ in resolver.calls)


def test_switching_hunspell_retires_and_cancels_the_replaced_operation(qtbot):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    old_id = "hunspell:en_US"
    operation_id = "replaced-operation"
    snapshot = OperationSnapshot(
        operation_id, old_id, OperationPhase.QUERYING_UPSTREAM
    )
    service = FakeService(None)
    service._set(snapshot)
    page._services[old_id] = service
    page._apply_snapshot((old_id, snapshot))
    page._prompted_operations.add(operation_id)
    page._refreshed_operations.add(operation_id)
    page._notified_install_operations.add(operation_id)
    page._fallback_prompt_queue.append((old_id, snapshot, service))

    page.select_hunspell("fr")
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert any(name == "cancel" for name, _thread in service.calls)
    assert old_id not in page._services
    assert old_id not in page._operation_ids
    assert operation_id not in page._prompted_operations
    assert operation_id not in page._refreshed_operations
    assert operation_id not in page._notified_install_operations
    assert not any(item[0] == old_id for item in page._fallback_prompt_queue)


def test_replaced_service_is_cancelled_when_its_first_snapshot_arrives_late(qtbot):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    component_id = "hunspell:en_US"
    old_service = page._make_service(component_id)
    page._services[component_id] = old_service

    page.select_hunspell("fr")
    old_service._set(
        OperationSnapshot(
            "late-operation", component_id, OperationPhase.QUERYING_UPSTREAM
        )
    )
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert any(name == "cancel" for name, _thread in old_service.calls)
    assert component_id not in page._services
    assert component_id not in page._operation_ids


def test_unreadable_hunspell_catalog_disables_the_card_without_a_fake_component(
    qtbot, monkeypatch
):
    monkeypatch.setattr(page_module, "INSTALLABLE_HUNSPELL_ENTRIES", ())

    _owner, page, _resolver, _factory = _make_page(qtbot)

    assert page.selected_hunspell_id == ""
    assert not any(key.startswith("hunspell:") for key in page.rows)
    assert "清单不可用" in page.hunspell_catalog_error_label.text()
    assert not hasattr(page, "hunspell_selector")


def test_empty_whisper_catalog_disables_the_card_without_a_none_component(
    qtbot, monkeypatch
):
    monkeypatch.setattr(page_module, "SUPPORTED_WHISPER_MODELS", ())

    _owner, page, _resolver, _factory = _make_page(qtbot)

    assert page.selected_whisper_model_id == ""
    assert "None" not in page.rows
    assert not any(key.startswith("whisper-model:") for key in page.rows)
    assert "清单不可用" in page.whisper_catalog_error_label.text()
    assert not hasattr(page, "whisper_model_selector")
    assert not hasattr(page, "whisper_model_row")


def test_missing_component_requires_explicit_install_after_check(qtbot, monkeypatch):
    _owner, page, resolver, factory = _make_page(qtbot)
    row = page.rows["whisper-cpu"]
    phases = _record_applied_phases(monkeypatch, page, "whisper-cpu")
    installed = []
    success_notifications = []
    page.component_installed.connect(installed.append)
    monkeypatch.setattr(
        page_module.InfoBar,
        "success",
        lambda **kwargs: success_notifications.append(kwargs),
    )

    assert row.state.primary_action is ComponentUpdateAction.CHECK
    assert row.state.health is HealthState.MISSING
    resolve_count = len(resolver.calls)
    row.primary_button.click()
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    service = factory.services[-1]
    assert [name for name, _thread in service.calls] == ["check"]
    assert row.state.primary_action is ComponentUpdateAction.INSTALL
    assert installed == []

    row.primary_button.click()
    qtbot.waitUntil(lambda: len(resolver.calls) > resolve_count)
    qtbot.waitUntil(lambda: row.state.current_source_text == "托管安装")
    qtbot.waitUntil(lambda: installed == ["whisper-cpu"])
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    service_calls = {name: thread for name, thread in service.calls}
    assert service_calls.keys() >= {"check", "install"}
    assert service_calls["check"] is not resolver.gui_thread
    assert service_calls["install"] is not resolver.gui_thread
    assert row.state.health is HealthState.AVAILABLE
    assert row.state.primary_action is ComponentUpdateAction.CHECK
    assert installed == ["whisper-cpu"]
    assert phases.count(OperationPhase.READY) == 1
    assert phases.count(OperationPhase.COMPLETE) == 1
    assert len(success_notifications) == 1
    assert success_notifications[0]["title"] == "组件安装完成"


def test_installed_component_checks_before_user_decides_to_install_update(qtbot):
    _owner, page, _resolver, factory = _make_page(qtbot)
    row = page.rows["yt-dlp"]

    assert row.state.health is HealthState.AVAILABLE
    assert row.state.primary_action is ComponentUpdateAction.CHECK
    row.primary_button.click()
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    service = factory.services[-1]
    assert [name for name, _thread in service.calls] == ["check"]
    assert row.state.primary_action is ComponentUpdateAction.INSTALL_MANAGED_COPY
    assert row.primary_button.isVisible()

    row.primary_button.click()
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    assert [name for name, _thread in service.calls] == ["check", "install"]


def test_repeated_primary_click_does_not_start_duplicate_operations(qtbot):
    _owner, page, _resolver, factory = _make_page(qtbot, mode="slow")
    row = page.rows["deno"]

    row.primary_button.click()
    row.primary_button.click()
    qtbot.waitUntil(lambda: factory.services and factory.services[-1].started.is_set())

    assert len(factory.services) == 1
    qtbot.waitUntil(lambda: row.cancel_button.isVisible())
    row.cancel_button.click()
    qtbot.waitUntil(lambda: page.active_task_count == 0)


def test_complete_does_not_signal_when_the_resolver_refresh_fails(qtbot):
    _owner, page, resolver, factory = _make_page(qtbot)
    resolver.failures.add("whisper-cpu")
    installed = []
    page.component_installed.connect(installed.append)
    row = page.rows["whisper-cpu"]

    row.primary_button.click()
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    row.primary_button.click()
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert any(name == "install" for name, _thread in factory.services[-1].calls)
    assert installed == []


def test_fallback_requires_explicit_choice(qtbot, monkeypatch):
    _owner, page, _resolver, factory = _make_page(
        qtbot, mode="awaiting"
    )
    row = page.rows["yt-dlp"]
    phases = _record_applied_phases(monkeypatch, page, "yt-dlp")

    monkeypatch.setattr(page, "_ask_fallback_action", lambda _snapshot: "cancel")
    row.primary_button.click()
    qtbot.waitUntil(
        lambda: any(name == "cancel" for name, _thread in factory.services[-1].calls)
    )
    assert factory.services[-1].fallback_availability == [True]
    assert not any(
        name == "approve_fallback"
        for service in factory.services
        for name, _thread in service.calls
    )

    monkeypatch.setattr(page, "_ask_fallback_action", lambda _snapshot: "fallback")
    qtbot.waitUntil(lambda: row.primary_button.isVisible())
    row.primary_button.click()
    qtbot.waitUntil(
        lambda: any(
            name == "approve_fallback" for name, _thread in factory.services[-1].calls
        )
    )
    approval_thread = next(
        thread
        for name, thread in factory.services[-1].calls
        if name == "approve_fallback"
    )
    assert approval_thread is not QThread.currentThread()
    qtbot.waitUntil(lambda: row.primary_button.isVisible())
    assert not any(
        name == "install" for name, _thread in factory.services[-1].calls
    )
    row.primary_button.click()
    qtbot.waitUntil(
        lambda: any(name == "install" for name, _thread in factory.services[-1].calls)
    )
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    assert phases.count(OperationPhase.CANCELLED) == 1
    assert phases.count(OperationPhase.READY) == 1
    assert phases.count(OperationPhase.COMPLETE) == 1


def test_component_without_bundled_fallback_fails_without_consent_or_cancel(
    qtbot, monkeypatch
):
    _owner, page, _resolver, factory = _make_page(qtbot, mode="awaiting")
    row = page.rows["hunspell:en_US"]
    rendered_phases = []
    original_apply = row.apply

    def record_phase(state):
        rendered_phases.append(state.operation_phase)
        original_apply(state)

    monkeypatch.setattr(row, "apply", record_phase)
    monkeypatch.setattr(
        page,
        "_ask_fallback_action",
        lambda _snapshot: pytest.fail("unsupported fallback was offered"),
    )

    row.primary_button.click()
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert row.primary_button.isVisible()
    service = factory.services[-1]
    assert service.fallback_availability == [False]
    assert service.snapshot(row.operation_id).phase is OperationPhase.FAILED
    assert [name for name, _thread in service.calls] == ["check"]
    assert OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT not in rendered_phases
    assert OperationPhase.CANCELLING not in rendered_phases
    assert OperationPhase.CANCELLED not in rendered_phases


@pytest.mark.parametrize(
    "contents",
    (
        "not json",
        "[]",
        '{"schema": 1, "components": {}}',
        '{"schema": 1, "components": [{"id": 7}]}',
        '{"schema": 1, "components": [{"id": "deno"}, {"id": "deno"}]}',
    ),
)
def test_malformed_bundled_manifest_disables_fallback_without_breaking_page(
    qtbot, monkeypatch, tmp_path, contents
):
    manifest_path = tmp_path / "fallback_manifest.json"
    manifest_path.write_text(contents, encoding="utf-8")
    monkeypatch.setattr(
        page_module, "BUNDLED_FALLBACK_MANIFEST_PATH", manifest_path
    )

    _owner, page, _resolver, _factory = _make_page(qtbot)

    assert page._fallback_component_ids == frozenset()


def test_fallback_prompts_are_serial_when_a_second_snapshot_reenters(qtbot, monkeypatch):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    first_id, second_id = "yt-dlp", "deno"
    first = OperationSnapshot(
        "first-operation",
        first_id,
        OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
        error="first failed",
    )
    second = OperationSnapshot(
        "second-operation",
        second_id,
        OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
        error="second failed",
    )
    first_service = FakeService(None)
    second_service = FakeService(None)
    first_service._set(first)
    second_service._set(second)
    page._services.update({first_id: first_service, second_id: second_service})
    depth = 0
    maximum_depth = 0
    prompted = []

    def ask(snapshot):
        nonlocal depth, maximum_depth
        depth += 1
        maximum_depth = max(maximum_depth, depth)
        prompted.append(snapshot.operation_id)
        if snapshot.operation_id == first.operation_id:
            page._apply_snapshot((second_id, second))
        depth -= 1
        return "cancel"

    monkeypatch.setattr(page, "_ask_fallback_action", ask)

    page._apply_snapshot((first_id, first))
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert prompted == [first.operation_id, second.operation_id]
    assert maximum_depth == 1
    assert page._fallback_prompt_active is False


def test_fallback_prompts_are_fifo_during_a_real_nested_event_loop(qtbot, monkeypatch):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    first_id, second_id = "yt-dlp", "deno"
    first = OperationSnapshot(
        "first-operation",
        first_id,
        OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
        error="first failed",
    )
    second = OperationSnapshot(
        "second-operation",
        second_id,
        OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
        error="second failed",
    )
    first_service = FakeService(None)
    second_service = FakeService(None)
    first_service._set(first)
    second_service._set(second)
    page._services.update({first_id: first_service, second_id: second_service})
    depth = 0
    maximum_depth = 0
    prompted = []

    def ask(snapshot):
        nonlocal depth, maximum_depth
        dialog = QDialog(page)
        depth += 1
        maximum_depth = max(maximum_depth, depth)
        prompted.append(snapshot.operation_id)
        if snapshot.operation_id == first.operation_id:
            QTimer.singleShot(0, lambda: page._apply_snapshot((second_id, second)))
        QTimer.singleShot(0, dialog.reject)
        dialog.exec()
        depth -= 1
        return "cancel"

    monkeypatch.setattr(page, "_ask_fallback_action", ask)

    page._apply_snapshot((first_id, first))
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert prompted == [first.operation_id, second.operation_id]
    assert maximum_depth == 1
    assert page._fallback_prompt_active is False


def test_fallback_choice_is_discarded_when_operation_finishes_during_modal(
    qtbot, monkeypatch
):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    component_id = "deno"
    awaiting = OperationSnapshot(
        "operation",
        component_id,
        OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
        error="failed",
    )
    complete = OperationSnapshot(
        "operation", component_id, OperationPhase.COMPLETE
    )
    service = FakeService(None)
    service._set(awaiting)
    page._services[component_id] = service

    def ask(_snapshot):
        dialog = QDialog(page)

        def finish_operation():
            service._set(complete)
            dialog.reject()

        QTimer.singleShot(0, finish_operation)
        dialog.exec()
        return "cancel"

    monkeypatch.setattr(page, "_ask_fallback_action", ask)

    page._apply_snapshot((component_id, awaiting))
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert not any(name == "cancel" for name, _thread in service.calls)


def test_queued_fallback_is_discarded_when_service_is_replaced(qtbot, monkeypatch):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    first_id, second_id = "yt-dlp", "deno"
    first = OperationSnapshot(
        "first-operation",
        first_id,
        OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
        error="first failed",
    )
    second = OperationSnapshot(
        "second-operation",
        second_id,
        OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
        error="second failed",
    )
    first_service = FakeService(None)
    stale_service = FakeService(None)
    replacement_service = FakeService(None)
    first_service._set(first)
    stale_service._set(second)
    replacement_service._set(second)
    page._services.update({first_id: first_service, second_id: stale_service})
    prompted = []

    def ask(snapshot):
        dialog = QDialog(page)
        prompted.append(snapshot.operation_id)
        if snapshot.operation_id == first.operation_id:

            def replace_service():
                page._apply_snapshot((second_id, second))
                page._services[second_id] = replacement_service
                dialog.reject()

            QTimer.singleShot(0, replace_service)
        else:
            QTimer.singleShot(0, dialog.reject)
        dialog.exec()
        return "cancel"

    monkeypatch.setattr(page, "_ask_fallback_action", ask)

    page._apply_snapshot((first_id, first))
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert prompted == [first.operation_id]
    assert not any(name == "cancel" for name, _thread in stale_service.calls)
    assert not any(name == "cancel" for name, _thread in replacement_service.calls)


def test_closing_page_during_fallback_modal_invalidates_the_queue(qtbot, monkeypatch):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    component_id = "deno"
    awaiting = OperationSnapshot(
        "operation",
        component_id,
        OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
        error="failed",
    )
    service = FakeService(None)
    service._set(awaiting)
    page._services[component_id] = service

    def ask(_snapshot):
        dialog = QDialog(page)

        def close_page():
            page.close()
            dialog.reject()

        QTimer.singleShot(0, close_page)
        dialog.exec()
        return "fallback"

    monkeypatch.setattr(page, "_ask_fallback_action", ask)

    page._apply_snapshot((component_id, awaiting))

    assert page._alive is False
    assert page._fallback_prompt_queue == []
    assert page._fallback_prompt_active is False
    assert [name for name, _thread in service.calls] == ["cancel"]


def test_active_check_can_be_cancelled(qtbot, monkeypatch):
    _owner, page, resolver, factory = _make_page(qtbot, mode="slow")
    row = page.rows["ffmpeg"]
    phases = _record_applied_phases(monkeypatch, page, "ffmpeg")

    row.primary_button.click()
    qtbot.waitUntil(lambda: factory.services and factory.services[-1].started.is_set())
    qtbot.waitUntil(lambda: row.cancel_button.isVisible())
    row.cancel_button.click()
    qtbot.waitUntil(lambda: row.primary_button.isVisible())
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    cancel_thread = next(
        thread for name, thread in factory.services[-1].calls if name == "cancel"
    )
    assert cancel_thread is not resolver.gui_thread
    assert phases.count(OperationPhase.CANCELLED) == 1
    # Narrow cards elide the visual summary; retain the complete terminal
    # state and its accessible description regardless of the available width.
    assert "已取消" in row.state.summary_text
    assert row.contentLabel.toolTip() == row.state.summary_tooltip


def test_component_page_has_no_manual_fallback_manifest_configuration(qtbot):
    _owner, page, _resolver, _factory = _make_page(qtbot)

    assert not hasattr(page, "fallback_url_edit")
    assert not hasattr(page, "save_fallback_button")


def test_closing_page_cancels_work_without_owned_qthread(qtbot):
    _owner, page, _resolver, factory = _make_page(qtbot, mode="slow")
    row = page.rows["deno"]

    row.primary_button.click()
    qtbot.waitUntil(lambda: factory.services and factory.services[-1].started.is_set())
    page.close()
    qtbot.waitUntil(lambda: factory.services[-1].release.is_set())
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert page._alive is False
    assert any(name == "cancel" for name, _thread in factory.services[-1].calls)
    assert page.findChildren(QThread) == []


def test_stale_service_callback_cancels_its_own_operation_after_shutdown(qtbot):
    _owner, page, _resolver, factory = _make_page(qtbot)
    component_id = "deno"
    old_service = page._make_service(component_id)
    new_service = page._make_service(component_id)
    page._services[component_id] = new_service
    page._operation_ids[component_id] = "new-operation"
    page._alive = False

    old_service._set(
        OperationSnapshot(
            "old-operation", component_id, OperationPhase.QUERYING_UPSTREAM
        )
    )

    assert any(name == "cancel" for name, _thread in old_service.calls)
    assert not any(name == "cancel" for name, _thread in new_service.calls)
    assert page._operation_ids[component_id] == "new-operation"


def test_replaced_service_cannot_claim_the_new_operation_slot(qtbot):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    component_id = "deno"
    row = page.rows[component_id]
    old_service = page._make_service(component_id)
    new_service = page._make_service(component_id)
    page._services[component_id] = new_service
    page._operation_ids.pop(component_id, None)
    row.apply(page._presenters[component_id].clear_operation())

    old_service._set(
        OperationSnapshot(
            "old-operation", component_id, OperationPhase.QUERYING_UPSTREAM
        )
    )
    qtbot.wait(0)

    assert row.operation_id is None
    assert component_id not in page._operation_ids


def test_replaced_check_task_result_cannot_claim_new_service_ownership(
    qtbot, monkeypatch
):
    _owner, page, _resolver, factory = _make_page(qtbot)
    component_id = "deno"
    row = page.rows[component_id]
    queued = []
    monkeypatch.setattr(page._pool, "start", queued.append)

    page.check_component(component_id)
    old_service = factory.services[-1]
    page.check_component(component_id)
    new_service = factory.services[-1]

    queued[0].run()

    assert page._services[component_id] is new_service
    assert old_service is not new_service
    assert row.operation_id is None
    assert component_id not in page._operation_ids


def test_stale_ready_snapshot_cannot_trigger_automatic_install(qtbot):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    component_id = "deno"
    old_service = page._make_service(component_id)
    new_service = page._make_service(component_id)
    page._services[component_id] = new_service

    old_service._set(
        OperationSnapshot(
            "old-operation",
            component_id,
            OperationPhase.READY,
            candidate=_candidate(component_id),
        )
    )
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert not any(name == "install" for name, _thread in old_service.calls)
    assert not any(name == "install" for name, _thread in new_service.calls)
    assert page.rows[component_id].operation_id is None


def test_stale_install_refresh_cannot_notify_or_update_the_current_operation(qtbot):
    _owner, page, resolver, _factory = _make_page(qtbot)
    component_id = "deno"
    old_service = FakeService(None)
    new_service = FakeService(None)
    current = OperationSnapshot(
        "new-operation", component_id, OperationPhase.QUERYING_UPSTREAM
    )
    _set_current_snapshot(page, component_id, current, new_service)
    original_resolution = page.rows[component_id].state.resolution_path
    installed = []
    page.component_installed.connect(installed.append)
    stale_resolution = resolver.resolve(component_id)

    page._task_succeeded(
        (
            component_id,
            "resolve_installed:old-operation",
            stale_resolution,
            old_service,
            "old-operation",
            page_module._SnapshotDeliveryMode.NONE,
        )
    )

    assert installed == []
    assert page.rows[component_id].state.resolution_path == original_resolution


def test_install_captures_operation_id_when_submitted(qtbot, monkeypatch):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    component_id = "deno"
    row = page.rows[component_id]
    calls = []

    class InstallRecorder:
        def install(self, operation_id):
            calls.append(operation_id)

    service = InstallRecorder()
    submitted = OperationSnapshot(
        "submitted-operation",
        component_id,
        OperationPhase.READY,
        candidate=_candidate(component_id),
    )
    _set_current_snapshot(page, component_id, submitted, service)
    queued = []
    monkeypatch.setattr(page._pool, "start", queued.append)

    assert row.state.primary_action is ComponentUpdateAction.INSTALL_MANAGED_COPY
    page._handle_action(component_id, row.state.primary_action)
    presenter = page._presenters[component_id]
    presenter.expect_operation("later-operation")
    presenter.apply_snapshot(
        OperationSnapshot(
            "later-operation", component_id, OperationPhase.QUERYING_UPSTREAM
        ),
        expected_operation_id="later-operation",
    )
    row.apply(presenter.view_state)
    queued[0].run()

    assert calls == ["submitted-operation"]


def test_install_action_must_match_the_current_ready_capability(qtbot, monkeypatch):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    component_id = "deno"
    candidate = _candidate(component_id)
    presenter = page._presenters[component_id]
    page.rows[component_id].apply(
        presenter.apply_resolution(
            _managed_resolution(
                component_id,
                package_identity=candidate_package_identity(candidate),
            )
        )
    )
    service = FakeService(None)
    _set_current_snapshot(
        page,
        component_id,
        OperationSnapshot(
            "ready-operation", component_id, OperationPhase.READY, candidate=candidate
        ),
        service,
    )
    queued = []
    monkeypatch.setattr(page._pool, "start", queued.append)

    assert page.rows[component_id].state.primary_action is ComponentUpdateAction.CHECK
    page._handle_action(component_id, ComponentUpdateAction.INSTALL)
    assert queued == []


def test_shadowed_managed_install_does_not_signal_component_installed(qtbot, monkeypatch):
    owner, page, resolver, _factory = _make_page(qtbot)
    component_id = "deno"
    operation_id = "install-operation"
    service = FakeService(None)
    _set_current_snapshot(
        page,
        component_id,
        OperationSnapshot(operation_id, component_id, OperationPhase.COMPLETE),
        service,
    )
    installed = []
    warnings = []
    successes = []
    page.component_installed.connect(installed.append)
    monkeypatch.setattr(page_module.InfoBar, "warning", lambda **kwargs: warnings.append(kwargs))
    monkeypatch.setattr(page_module.InfoBar, "success", lambda **kwargs: successes.append(kwargs))

    page._task_succeeded(
        (
            component_id,
            f"resolve_installed:{operation_id}",
            resolver.resolve(component_id),
            service,
            operation_id,
            page_module._SnapshotDeliveryMode.NONE,
        )
    )

    assert installed == []
    assert successes == []
    assert warnings[0]["title"] == "托管副本尚未生效"
    assert warnings[0]["parent"] is owner


def test_unhealthy_managed_resolution_does_not_report_install_success(qtbot, monkeypatch):
    owner, page, _resolver, _factory = _make_page(qtbot)
    component_id = "deno"
    operation_id = "install-operation"
    service = FakeService(None)
    _set_current_snapshot(
        page,
        component_id,
        OperationSnapshot(operation_id, component_id, OperationPhase.COMPLETE),
        service,
    )
    installed = []
    errors = []
    page.component_installed.connect(installed.append)
    monkeypatch.setattr(page_module.InfoBar, "error", lambda **kwargs: errors.append(kwargs))

    page._task_succeeded(
        (
            component_id,
            f"resolve_installed:{operation_id}",
            ResolvedComponent(
                spec=COMPONENT_CATALOG[component_id],
                source=ResolutionSource.MANAGED,
                health=HealthState.INVALID,
                managed_health=HealthState.INVALID,
            ),
            service,
            operation_id,
            page_module._SnapshotDeliveryMode.NONE,
        )
    )

    assert installed == []
    assert errors[0]["title"] == "组件安装未生效"
    assert errors[0]["parent"] is owner


def test_cancel_captures_operation_id_when_submitted(qtbot, monkeypatch):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    component_id = "deno"
    row = page.rows[component_id]
    calls = []

    class CancelRecorder:
        def cancel(self, operation_id):
            calls.append(operation_id)

    service = CancelRecorder()
    submitted = OperationSnapshot(
        "submitted-operation", component_id, OperationPhase.QUERYING_UPSTREAM
    )
    _set_current_snapshot(page, component_id, submitted, service)
    queued = []
    monkeypatch.setattr(page._pool, "start", queued.append)

    page._handle_action(component_id, ComponentUpdateAction.CANCEL)
    presenter = page._presenters[component_id]
    presenter.expect_operation("later-operation")
    presenter.apply_snapshot(
        OperationSnapshot(
            "later-operation", component_id, OperationPhase.QUERYING_UPSTREAM
        ),
        expected_operation_id="later-operation",
    )
    row.apply(presenter.view_state)
    queued[0].run()

    assert calls == ["submitted-operation"]


def test_operation_error_notification_is_visible_temporary_and_deduplicated(
    qtbot, monkeypatch
):
    owner, page, _resolver, factory = _make_page(qtbot)
    component_id = "deno"
    service = factory()
    operation_id = "failed-operation"
    _set_current_snapshot(
        page,
        component_id,
        OperationSnapshot(
            operation_id, component_id, OperationPhase.QUERYING_UPSTREAM
        ),
        service,
    )
    notifications = []
    monkeypatch.setattr(
        page_module.InfoBar,
        "error",
        lambda **kwargs: notifications.append(kwargs),
    )
    payload = (component_id, "install", "download failed", service, operation_id)

    page._task_failed(payload)
    # 同一操作的第二条失败必须被去重。第二条用的也是 install：取消被拒绝走的是
    # 另一条路径（N-20），它根本不产生「组件操作失败」通知。
    page._task_failed(payload)

    assert len(notifications) == 1
    assert notifications[0]["parent"] is owner
    assert notifications[0]["duration"] == 6000
    assert page.rows[component_id].contentLabel.toolTip() == "download failed"


def test_manual_check_result_notifications_are_deduplicated_by_operation(
    qtbot, monkeypatch
):
    _owner, page, _resolver, factory = _make_page(qtbot)
    successes = []
    updates = []
    monkeypatch.setattr(
        page_module.InfoBar,
        "success",
        lambda **kwargs: successes.append(kwargs),
    )
    monkeypatch.setattr(
        page_module.InfoBar,
        "info",
        lambda **kwargs: updates.append(kwargs),
    )

    latest_id = "yt-dlp"
    latest_candidate = _candidate(latest_id)
    latest_presenter = page._presenters[latest_id]
    page._rows[latest_id].apply(
        latest_presenter.apply_resolution(
            _managed_resolution(
                latest_id,
                package_identity=candidate_package_identity(latest_candidate),
            )
        )
    )
    page.check_component(latest_id)
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    latest_service = factory.services[-1]
    page._apply_snapshot((latest_id, latest_service._snapshot, latest_service))

    update_id = "deno"
    update_presenter = page._presenters[update_id]
    page._rows[update_id].apply(
        update_presenter.apply_resolution(
            _managed_resolution(update_id, package_identity={"different": True})
        )
    )
    page.check_component(update_id)
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    update_service = factory.services[-1]
    page._apply_snapshot((update_id, update_service._snapshot, update_service))

    assert [item["title"] for item in successes] == ["组件已是最新"]
    assert [item["title"] for item in updates] == ["发现组件更新"]


def test_failed_snapshot_notification_is_operation_scoped_and_deduplicated(
    qtbot, monkeypatch
):
    owner, page, _resolver, factory = _make_page(qtbot)
    component_id = "deno"
    service = factory()
    failed = OperationSnapshot(
        "failed-snapshot-operation",
        component_id,
        OperationPhase.FAILED,
        error="official check failed",
    )
    page._services[component_id] = service
    notifications = []
    monkeypatch.setattr(
        page_module.InfoBar,
        "error",
        lambda **kwargs: notifications.append(kwargs),
    )

    page._apply_snapshot((component_id, failed, service))
    page._apply_snapshot((component_id, failed, service))

    assert len(notifications) == 1
    assert notifications[0]["parent"] is owner
    assert notifications[0]["title"] == "组件操作失败"
    assert notifications[0]["content"] == "official check failed"


# --- 批次 8c：S7-7 ------------------------------------------------------------


def test_an_action_for_an_unknown_component_returns_instead_of_raising(qtbot):
    """S7-7：`_rows` 是裸下标，取不到就是槽内 KeyError → PyQt5 下 qFatal + abort。

    紧邻的 `service` 用的是 `.get()`，下一行的守卫本来就是为「拿不到东西就静默
    返回」准备的。这里直接调槽函数，验证它不再把 KeyError 抛出槽外。
    """
    _owner, page, _resolver, _factory = _make_page(qtbot)
    assert "nope:not-a-component" not in page.rows

    page._handle_action("nope:not-a-component", "install")
    page._handle_action("nope:not-a-component", "cancel")
    # `check_component` 同样是裸下标（修前在第一行就抛 KeyError）；它会提交一个
    # 后台检查任务，这里只要求它不抛，并等它自己排空。
    page.check_component("nope:not-a-component")
    qtbot.waitUntil(lambda: page.active_task_count == 0)


def test_a_known_component_still_reaches_its_action(qtbot):
    """正向对照：真实存在的行必须照常走到动作，守卫不能变成「什么都不做」。"""
    _owner, page, _resolver, factory = _make_page(qtbot)
    component_id = "yt-dlp"
    assert component_id in page.rows

    page.check_component(component_id)
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert factory.services, "已知组件没有创建检查服务"
    assert any(name == "check" for name, _thread in factory.services[-1].calls)
    assert component_id in page._services


def test_component_runner_does_not_use_or_change_the_global_pool(qtbot):
    global_pool = QThreadPool.globalInstance()
    global_limit = global_pool.maxThreadCount()

    _owner, page, _resolver, _factory = _make_page(qtbot)

    assert page._pool.parent() is page
    assert not isinstance(page._pool, QThreadPool)
    assert page._pool is not global_pool
    assert global_pool.maxThreadCount() == global_limit


def test_check_all_checks_only_built_cards_isolates_failures_and_summarizes_once(
    qtbot, monkeypatch
):
    _owner, page, _resolver, factory = _make_page(qtbot)
    factory.mode = {"deno": "exception"}
    summaries = []
    individual_errors = []
    monkeypatch.setattr(
        page_module.InfoBar,
        "info",
        lambda **kwargs: summaries.append(kwargs),
    )
    monkeypatch.setattr(
        page_module.InfoBar,
        "error",
        lambda **kwargs: individual_errors.append(kwargs),
    )

    page.check_all_button.click()
    assert page.check_all_button.isEnabled() is False
    qtbot.waitUntil(lambda: page._check_all_active is False)
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    checked = [
        service
        for service in factory.services
        if any(name == "check" for name, _thread in service.calls)
    ]
    assert len(checked) == len(page.rows)
    assert all(
        not any(name in {"install", "install_local"} for name, _thread in service.calls)
        for service in checked
    )
    assert page.check_all_button.isEnabled() is True
    assert len(set(page._check_all_operation_ids.values())) == len(page.rows)
    assert individual_errors == []
    assert len(summaries) == 1
    assert summaries[0]["title"] == "检查全部完成"
    assert "失败或取消 1" in summaries[0]["content"]
    assert f"缺失或待安装 {len(page.rows) - 1}" in summaries[0]["content"]

    deno_service = page._services["deno"]
    page._apply_snapshot(("deno", deno_service._snapshot, deno_service))
    assert len(summaries) == 1


def test_check_all_isolates_a_synchronous_component_submission_failure(
    qtbot, monkeypatch
):
    _owner, page, _resolver, factory = _make_page(qtbot)
    original_check_component = page.check_component
    summaries = []

    def check_component(component_id, *, origin=page_module.ComponentCheckOrigin.MANUAL_SINGLE):
        if component_id == "deno":
            raise RuntimeError("service construction failed")
        return original_check_component(component_id, origin=origin)

    monkeypatch.setattr(page, "check_component", check_component)
    monkeypatch.setattr(
        page_module.InfoBar,
        "info",
        lambda **kwargs: summaries.append(kwargs),
    )

    page.check_all_button.click()
    qtbot.waitUntil(lambda: page._check_all_active is False)
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    checked = [
        service
        for service in factory.services
        if any(name == "check" for name, _thread in service.calls)
    ]
    assert len(checked) == len(page.rows) - 1
    assert "失败或取消 1" in summaries[0]["content"]
    assert "service construction failed" in page.rows["deno"].contentLabel.toolTip()


def test_check_all_never_prompts_for_fallback_or_installs(
    qtbot, monkeypatch
):
    _owner, page, _resolver, factory = _make_page(
        qtbot,
        mode={"yt-dlp": "awaiting", "deno": "awaiting"},
    )
    prompted = []
    summaries = []
    monkeypatch.setattr(
        page,
        "_ask_fallback_action",
        lambda snapshot: prompted.append(snapshot.operation_id) or "cancel",
    )
    monkeypatch.setattr(
        page_module.InfoBar,
        "info",
        lambda **kwargs: summaries.append(kwargs),
    )

    page.check_all_button.click()
    qtbot.waitUntil(lambda: page._check_all_active is False)
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert prompted == []
    assert all(service.fallback_availability == [False] for service in factory.services)
    assert all(
        not any(name in {"install", "install_local"} for name, _thread in service.calls)
        for service in factory.services
    )
    assert "失败或取消 2" in summaries[0]["content"]


def test_check_all_starts_every_component_without_a_concurrency_limit(qtbot):
    _owner, page, _resolver, factory = _make_page(qtbot, mode="slow")

    page.check_all_button.click()
    try:
        qtbot.waitUntil(
            lambda: sum(service.started.is_set() for service in factory.services)
            == len(page.rows)
        )
    finally:
        for service in factory.services:
            service.release.set()
    qtbot.waitUntil(lambda: page._check_all_active is False)
    qtbot.waitUntil(lambda: page.active_task_count == 0)


def test_check_all_skips_an_active_component_without_replacing_its_operation(
    qtbot, monkeypatch
):
    _owner, page, _resolver, factory = _make_page(
        qtbot, mode={"deno": "slow"}
    )
    page.check_component("deno")
    busy_service = factory.services[-1]
    qtbot.waitUntil(lambda: busy_service.started.is_set())
    summaries = []
    monkeypatch.setattr(
        page_module.InfoBar,
        "info",
        lambda **kwargs: summaries.append(kwargs),
    )

    page.check_all_button.click()
    qtbot.waitUntil(lambda: page._check_all_active is False)

    assert page._services["deno"] is busy_service
    assert [name for name, _thread in busy_service.calls] == ["check"]
    assert "忙碌跳过 1" in summaries[0]["content"]

    busy_service.release.set()
    qtbot.waitUntil(lambda: page.active_task_count == 0)


def test_auto_check_requires_applied_settings_and_records_attempt_and_success(qtbot):
    _owner, page, _resolver, factory = _make_page(qtbot)
    page._wall_clock = lambda: 100_000.0
    changed = []
    page.component_update_settings_changed.connect(changed.append)

    page.maybe_schedule_auto_check()
    assert factory.services == []

    page.apply_component_update_settings(
        {
            "auto_check_enabled": True,
            "interval_hours": 24,
            "last_attempt_at": 0.0,
            "last_success_at": 0.0,
        }
    )
    page.maybe_schedule_auto_check()
    qtbot.waitUntil(lambda: page._check_all_active is False)
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert changed[0]["last_attempt_at"] == 100_000.0
    assert changed[-1]["last_success_at"] == 100_000.0
    assert all(service.fallback_availability == [False] for service in factory.services)
    assert all(
        not any(name in {"install", "install_local"} for name, _thread in service.calls)
        for service in factory.services
    )
    assert "最近自动检查完成" in page.component_updates_overview.contentLabel.text()


def test_auto_check_respects_success_interval_and_failed_attempt_backoff(qtbot):
    _owner, page, _resolver, factory = _make_page(qtbot, mode={"deno": "failed"})
    now = 100_000.0
    page._wall_clock = lambda: now
    page.apply_component_update_settings(
        {
            "auto_check_enabled": True,
            "interval_hours": 24,
            "last_attempt_at": 0.0,
            "last_success_at": now - 25 * 3600,
        }
    )

    page.maybe_schedule_auto_check()
    qtbot.waitUntil(lambda: page._check_all_active is False)
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert page.component_update_settings["last_attempt_at"] == now
    assert page.component_update_settings["last_success_at"] == now - 25 * 3600
    first_count = len(factory.services)
    page.maybe_schedule_auto_check()
    assert len(factory.services) == first_count

    page.apply_component_update_settings(
        {
            "auto_check_enabled": True,
            "interval_hours": 24,
            "last_attempt_at": now - 60,
            "last_success_at": now - 60,
        }
    )
    page.maybe_schedule_auto_check()
    assert len(factory.services) == first_count


def test_auto_check_only_summarizes_available_updates_once(qtbot, monkeypatch):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    page._wall_clock = lambda: 100_000.0
    component_id = "deno"
    presenter = page._presenters[component_id]
    page.rows[component_id].apply(
        presenter.apply_resolution(
            _managed_resolution(component_id, package_identity={"different": True})
        )
    )
    notices = []
    monkeypatch.setattr(
        page_module.InfoBar, "info", lambda **kwargs: notices.append(kwargs)
    )
    page.apply_component_update_settings(
        {
            "auto_check_enabled": True,
            "interval_hours": 24,
            "last_attempt_at": 0.0,
            "last_success_at": 0.0,
        }
    )

    page.maybe_schedule_auto_check()
    qtbot.waitUntil(lambda: page._check_all_active is False)
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert [notice["title"] for notice in notices] == ["发现组件更新"]


def test_manual_single_keeps_fallback_while_batch_and_auto_remain_official_only(
    qtbot, monkeypatch
):
    _owner, page, _resolver, factory = _make_page(qtbot, mode="awaiting")
    prompts = []
    monkeypatch.setattr(
        page, "_ask_fallback_action", lambda snapshot: prompts.append(snapshot) or "cancel"
    )

    page.check_component("yt-dlp", origin=ComponentCheckOrigin.MANUAL_SINGLE)
    qtbot.waitUntil(lambda: bool(prompts))
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    assert factory.services[-1].fallback_availability == [True]

    page.apply_component_update_settings(
        {
            "auto_check_enabled": True,
            "interval_hours": 24,
            "last_attempt_at": 0.0,
            "last_success_at": 0.0,
        }
    )
    page.maybe_schedule_auto_check()
    qtbot.waitUntil(lambda: page._check_all_active is False)
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    assert all(
        service.fallback_availability == [False]
        for service in factory.services[1:]
    )


def test_offline_import_cancel_is_a_noop_and_selection_passes_only_paths(
    qtbot, monkeypatch
):
    _owner, page, _resolver, factory = _make_page(qtbot)
    component_id = "yt-dlp"
    page.check_component(component_id)
    qtbot.waitUntil(lambda: page.active_task_count == 0)
    service = factory.services[-1]
    assert (
        ComponentUpdateAction.IMPORT_LOCAL
        in page.rows[component_id].state.secondary_actions
    )

    monkeypatch.setattr(
        page_module.FileDialog,
        "getOpenFileNames",
        staticmethod(lambda *args, **kwargs: ([], "")),
    )
    page._handle_action(component_id, ComponentUpdateAction.IMPORT_LOCAL)
    assert not any(name == "install_local" for name, _thread in service.calls)

    selected = ("C:/offline/component.bin", "C:/offline/sidecar.bin")
    monkeypatch.setattr(
        page_module.FileDialog,
        "getOpenFileNames",
        staticmethod(lambda *args, **kwargs: (list(selected), "")),
    )
    page._handle_action(component_id, ComponentUpdateAction.IMPORT_LOCAL)
    qtbot.waitUntil(lambda: page.active_task_count == 0)

    assert service.local_paths == selected
    assert any(name == "install_local" for name, _thread in service.calls)


def test_open_folder_action_uses_platform_helper_and_reports_the_result(
    qtbot, monkeypatch
):
    _owner, page, _resolver, _factory = _make_page(qtbot)
    successes = []
    monkeypatch.setattr(
        page_module,
        "open_component_folder",
        lambda _resolved: OpenFolderResult(Path("C:/components/deno"), True),
    )
    monkeypatch.setattr(
        page_module.InfoBar,
        "success",
        lambda **kwargs: successes.append(kwargs),
    )

    page._handle_action("deno", ComponentUpdateAction.OPEN_FOLDER)

    assert len(successes) == 1
    assert successes[0]["title"] == "已打开组件目录"
    assert "deno" in successes[0]["content"]


# --- N-20：不可取消的提交区 ---------------------------------------------------


def _installing_snapshot(component_id, *, committing):
    return OperationSnapshot(
        "commit-operation",
        component_id,
        OperationPhase.INSTALLING,
        candidate=_candidate(component_id),
        bytes_done=100,
        bytes_total=100,
        committing=committing,
    )


def test_the_commit_region_hides_cancel_and_says_it_is_not_cancellable(qtbot):
    """提交区仍显示「取消」，点下去只会拿到一个拒绝，安装其实还在跑。"""

    resolved = FakeResolver(QThread.currentThread()).resolve("yt-dlp")
    presenter = ComponentUpdatePresenter("yt-dlp", resolved)
    presenter.apply_snapshot(_installing_snapshot("yt-dlp", committing=False))
    row = ComponentUpdateCard(FluentIcon.APPLICATION, presenter.view_state)
    qtbot.addWidget(row)

    assert ComponentUpdateAction.CANCEL in row.state.secondary_actions
    assert not row.cancel_button.isHidden()
    assert "正在安装" in row.contentLabel.text()

    presenter.apply_snapshot(_installing_snapshot("yt-dlp", committing=True))
    row.apply(presenter.view_state)
    assert ComponentUpdateAction.CANCEL not in row.state.secondary_actions
    assert row.cancel_button.isHidden()
    assert row.primary_button.isHidden()
    assert "暂不可取消" in row.contentLabel.text()


def test_a_refused_cancel_never_overwrites_the_running_operation(qtbot, monkeypatch):
    """拒绝取消不是安装失败：原操作状态不得被「失败/重试」覆盖。"""

    owner, page, _resolver, factory = _make_page(qtbot)
    component_id = "deno"
    service = factory()
    operation_id = "commit-operation"
    snapshot = _installing_snapshot(component_id, committing=True)
    service._snapshot = snapshot
    row = page.rows[component_id]
    _set_current_snapshot(page, component_id, snapshot, service)
    errors = []
    warnings = []
    monkeypatch.setattr(
        page_module.InfoBar, "error", lambda **kwargs: errors.append(kwargs)
    )
    monkeypatch.setattr(
        page_module.InfoBar, "warning", lambda **kwargs: warnings.append(kwargs)
    )

    page._task_failed(
        (
            component_id,
            "cancel",
            "Cannot cancel after the atomic installation commit has started",
            service,
            operation_id,
        )
    )

    assert errors == []
    assert len(warnings) == 1
    assert warnings[0]["title"] == "无法取消"
    assert warnings[0]["parent"] is owner
    assert row.state.operation_id == operation_id
    assert row.state.operation_phase is OperationPhase.INSTALLING
    assert "暂不可取消" in row.state.summary_text
    assert row.contentLabel.toolTip() == row.state.summary_tooltip
    assert "暂不可取消" in row.contentLabel.toolTip()
    assert row.primary_button.isHidden()
    assert row.cancel_button.isHidden()


def test_an_internal_stale_cancel_rejection_is_not_shown_to_the_user(qtbot, monkeypatch):
    """陈旧服务的自动取消是内部收尾，用户没点过任何东西，不该弹提示。"""

    _owner, page, _resolver, factory = _make_page(qtbot)
    component_id = "deno"
    service = factory()
    operation_id = "commit-operation"
    snapshot = _installing_snapshot(component_id, committing=True)
    service._snapshot = snapshot
    _set_current_snapshot(page, component_id, snapshot, service)
    notifications = []
    monkeypatch.setattr(
        page_module.InfoBar, "error", lambda **kwargs: notifications.append(kwargs)
    )
    monkeypatch.setattr(
        page_module.InfoBar, "warning", lambda **kwargs: notifications.append(kwargs)
    )

    page._task_failed(
        (component_id, "stale_cancel", "already committed", service, operation_id)
    )

    assert notifications == []
