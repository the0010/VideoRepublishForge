from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from PyQt5.QtCore import QTimer, Qt
from PyQt5.QtWidgets import QDialog, QLineEdit, QTextEdit
from qfluentwidgets import ComboBox, FluentIcon, SettingCard

from gui.component_update_presenter import (
    ComponentUpdateAction,
    ComponentUpdatePresenter,
)
from gui.components.component_update_card import ComponentUpdateCard
from gui.components.component_update_details_dialog import ComponentUpdateDetailsDialog
from subforge_app.components import (
    ArtifactCandidate,
    ComponentCandidate,
    ComponentKind,
    ComponentVersionChoice,
    ComponentSpec,
    HealthState,
    InstalledFileInfo,
    InstalledPackageInfo,
    InstalledPackageOrigin,
    LicenseInfo,
    OperationPhase,
    OperationSnapshot,
    RequiredFile,
    ResolvedComponent,
    ResolutionSource,
    SourceKind,
    candidate_package_identity,
)


SPEC = ComponentSpec(
    id="engine",
    display_name="Engine",
    kind=ComponentKind.EXECUTABLE,
    required_files=(RequiredFile("engine.exe", executable=True),),
)


def _candidate(
    digest: str = "a" * 64,
    *,
    source: SourceKind = SourceKind.OFFICIAL,
) -> ComponentCandidate:
    return ComponentCandidate(
        component_id="engine",
        version="candidate-v2",
        artifacts=(
            ArtifactCandidate(
                url="https://downloads.example/engine-v2.exe",
                filename="engine-v2.exe",
                sha256=digest,
                size=2 * 1024 * 1024,
                source_type="direct",
            ),
        ),
        source_kind=source,
        license=LicenseInfo("Example License", "https://example.test/license"),
    )


def _package(candidate: ComponentCandidate | None = None) -> InstalledPackageInfo:
    identity = candidate_package_identity(candidate) if candidate is not None else {
        "artifacts": [
            {
                "filename": "engine-v1.exe",
                "sha256": "b" * 64,
                "size": 1024,
                "source_type": "direct",
            }
        ]
    }
    return InstalledPackageInfo(
        component_id="engine",
        version="installed-v1",
        package_root=Path("C:/managed/engine/installed-v1"),
        files=(InstalledFileInfo("engine.exe", 12, "f" * 64),),
        package_identity=identity,
        source_kind=InstalledPackageOrigin.OFFICIAL,
    )


def _managed_resolution() -> ResolvedComponent:
    package = _package()
    return ResolvedComponent(
        spec=SPEC,
        source=ResolutionSource.MANAGED,
        health=HealthState.AVAILABLE,
        root=package.package_root,
        files=(package.package_root / "engine.exe",),
        managed_health=HealthState.AVAILABLE,
        managed_package=package,
    )


def _ready_presenter(*, source: SourceKind = SourceKind.OFFICIAL):
    candidate = _candidate(source=source)
    presenter = ComponentUpdatePresenter("engine", _managed_resolution())
    presenter.apply_snapshot(
        OperationSnapshot(
            "operation",
            "engine",
            OperationPhase.READY,
            candidate=candidate,
        )
    )
    return presenter


def test_card_is_one_compact_setting_card_rendered_from_complete_state(qtbot):
    presenter = _ready_presenter()
    card = ComponentUpdateCard(FluentIcon.APPLICATION, presenter.view_state)
    qtbot.addWidget(card)

    assert isinstance(card, SettingCard)
    assert card.state is presenter.view_state
    assert card.titleLabel.text() == "Engine"
    assert card.contentLabel.text() == "当前 installed-v1 · 可用 candidate-v2"
    assert card.primary_button.text() == "立即更新"
    assert card.import_button.isEnabled()
    assert not card.folder_button.isHidden()
    assert not card.details_button.isHidden()
    assert card.cancel_button is not card.primary_button
    assert card.progress_bar.isHidden()


@pytest.mark.serial
@pytest.mark.parametrize(
    ("component_id", "name", "installed", "available"),
    (
        ("deno", "Deno", "v2.5.4", "v2.6.0"),
        ("yt-dlp", "yt-dlp", "2026.09.26", "2026.10.02"),
    ),
)
def test_short_component_names_show_complete_version_summaries(
    qtbot, component_id, name, installed, available
):
    summary = f"当前 {installed} · 可用 {available}"
    state = replace(
        _ready_presenter().view_state,
        component_id=component_id,
        name=name,
        installed_version=installed,
        available_version=available,
        summary_text=summary,
        summary_tooltip=summary,
    )
    card = ComponentUpdateCard(FluentIcon.APPLICATION, state)
    qtbot.addWidget(card)
    card.setFixedWidth(1100)
    card.show()
    qtbot.waitExposed(card)
    qtbot.waitUntil(lambda: card.contentLabel.contentsRect().width() > 0)

    width = card.contentLabel.contentsRect().width()
    assert card.contentLabel.text() == summary
    assert card.contentLabel.fontMetrics().horizontalAdvance(summary) <= width
    assert card.contentLabel.toolTip() == summary
    assert card.state.summary_text == summary


def test_card_emits_enums_and_never_uses_button_copy_as_the_action(qtbot):
    presenter = _ready_presenter()
    card = ComponentUpdateCard(FluentIcon.APPLICATION, presenter.view_state)
    qtbot.addWidget(card)
    actions = []
    card.action_requested.connect(actions.append)

    assert card.state.primary_action is ComponentUpdateAction.UPDATE
    card.primary_button.setText("这段文案不是业务状态")
    card.primary_button.click()
    card.details_button.setText("任意详情文案")
    card.details_button.click()

    assert actions == [
        ComponentUpdateAction.UPDATE,
        ComponentUpdateAction.DETAILS,
    ]
    assert all(isinstance(action, ComponentUpdateAction) for action in actions)


def test_primary_copy_is_an_independent_display_concern(qtbot):
    presenter = _ready_presenter()
    card = ComponentUpdateCard(FluentIcon.APPLICATION, presenter.view_state)
    qtbot.addWidget(card)

    assert card.primary_button.text() == "立即更新"
    assert card.contentLabel.text() == "当前 installed-v1 · 可用 candidate-v2"


def test_version_selector_uses_fluent_menu_entrypoint_and_verified_choice(qtbot, monkeypatch):
    presenter = _ready_presenter()
    card = ComponentUpdateCard(FluentIcon.APPLICATION, presenter.view_state)
    qtbot.addWidget(card)
    requests = []
    selections = []
    card.version_history_requested.connect(lambda: requests.append("requested"))
    card.version_selection_changed.connect(selections.append)
    monkeypatch.setattr(ComboBox, "_showComboMenu", lambda _self: None)

    # ComboBox is a QPushButton in QFluent Widgets; the user click reaches this
    # private menu entry point rather than QComboBox.showPopup().
    card.version_selector._toggleComboMenu()

    assert requests == ["requested"]
    assert card.version_selector.itemData(1) == "__loading__"
    assert card.version_selector.items[1].isEnabled is False

    choice = ComponentVersionChoice("v1.2.0", "2026-09-25 · v1.2.0")
    card.apply_version_choices((choice,))
    card.version_selector.setCurrentIndex(1)

    assert card.selected_version == "v1.2.0"
    assert selections == ["v1.2.0"]


@pytest.mark.serial
def test_open_fluent_menu_refresh_uses_new_items_without_retrying_history(
    qtbot,
):
    card = ComponentUpdateCard(FluentIcon.APPLICATION, _ready_presenter().view_state)
    qtbot.addWidget(card)
    card.show()
    qtbot.waitExposed(card)
    requests = []
    card.version_history_requested.connect(lambda: requests.append("requested"))
    selector = card.version_selector
    # Exercise actual native visibility, menu actions and painting. Overriding
    # QWidget.isVisible on a hidden Fluent control caused later native SVG
    # paints to crash and could not verify the actual popup lifecycle.
    selector._toggleComboMenu()
    qtbot.waitUntil(card._version_menu_is_open, timeout=1000)
    loading_menu = selector.dropMenu
    try:
        assert [action.text() for action in loading_menu.actions()] == [
            "最新版本", "正在读取历史版本…"
        ]
        assert not loading_menu.actions()[1].isEnabled()

        card.set_version_history_failed()
        qtbot.waitUntil(
            lambda: card._version_menu_is_open()
            and selector.dropMenu is not loading_menu,
            timeout=1000,
        )
        failed_menu = selector.dropMenu
        assert [action.text() for action in failed_menu.actions()] == [
            "最新版本", "读取失败，重新展开重试"
        ]
        assert not failed_menu.actions()[1].isEnabled()
        assert requests == ["requested"]

        choice = ComponentVersionChoice("old-tag", "2026-09-25 · old-tag")
        card.apply_version_choices((choice,))
        qtbot.waitUntil(
            lambda: card._version_menu_is_open()
            and selector.dropMenu is not failed_menu,
            timeout=1000,
        )
        assert [action.text() for action in selector.dropMenu.actions()] == [
            "最新版本", choice.label
        ]
        selector.dropMenu.actions()[1].trigger()
        assert card.selected_version == "old-tag"
        assert requests == ["requested"]
    finally:
        selector._closeComboMenu()


@pytest.mark.serial
def test_reset_version_choices_cancels_reopen_after_native_popup_destruction(qtbot):
    card = ComponentUpdateCard(FluentIcon.APPLICATION, _ready_presenter().view_state)
    qtbot.addWidget(card)
    card.show()
    qtbot.waitExposed(card)
    selector = card.version_selector
    selector._toggleComboMenu()
    qtbot.waitUntil(card._version_menu_is_open, timeout=1000)
    menu = selector.dropMenu

    with qtbot.waitSignal(menu.destroyed, timeout=1000):
        card.apply_version_choices((ComponentVersionChoice("old-tag", "old-tag"),))
        card.reset_version_choices()
    processed = []
    QTimer.singleShot(0, lambda: processed.append(True))
    qtbot.waitUntil(lambda: bool(processed), timeout=1000)

    assert selector.dropMenu is None
    assert selector.count() == 1
    assert card.selected_version is None


def test_version_history_updates_clear_a_stale_deleted_menu_reference(qtbot):
    card = ComponentUpdateCard(FluentIcon.APPLICATION, _ready_presenter().view_state)
    qtbot.addWidget(card)

    class DeletedMenu:
        def isVisible(self):
            raise RuntimeError("wrapped C/C++ object has been deleted")

    selector = card.version_selector
    selector.dropMenu = DeletedMenu()
    card.apply_version_choices(
        (ComponentVersionChoice("old-tag", "2026-09-25 · old-tag"),)
    )
    assert selector.dropMenu is None

    selector.dropMenu = DeletedMenu()
    card.set_version_history_failed()
    assert selector.dropMenu is None


def test_long_path_is_kept_in_read_only_details_without_expanding_the_row(qtbot):
    long_root = Path("C:/") / ("nested-" + "x" * 400)
    resolved = ResolvedComponent(
        spec=SPEC,
        source=ResolutionSource.PATH,
        health=HealthState.AVAILABLE,
        root=long_root,
        files=(long_root / "engine.exe",),
        reported_version="external-v1",
    )
    candidate = _candidate()
    presenter = ComponentUpdatePresenter("engine", resolved)
    presenter.apply_snapshot(
        OperationSnapshot(
            "operation", "engine", OperationPhase.READY, candidate=candidate
        )
    )
    card = ComponentUpdateCard(FluentIcon.APPLICATION, presenter.view_state)
    qtbot.addWidget(card)

    full_path = presenter.view_state.resolution_path
    assert full_path is not None
    assert full_path not in card.contentLabel.text()
    dialog = ComponentUpdateDetailsDialog(
        presenter.view_state, presenter.resolved, presenter.snapshot
    )
    qtbot.addWidget(dialog)
    assert dialog.field_labels["path"].toolTip() == full_path


@pytest.mark.serial
def test_long_summary_is_elided_but_its_tooltip_keeps_the_full_value(qtbot):
    state = _ready_presenter().view_state
    summary = "当前 v2.5.4 · 可用 v2.6.0"
    state = replace(state, summary_text=summary, summary_tooltip=summary)
    card = ComponentUpdateCard(FluentIcon.APPLICATION, state)
    qtbot.addWidget(card)
    card.setFixedWidth(1100)
    card.contentLabel.setFixedWidth(80)
    card.show()
    qtbot.waitExposed(card)
    qtbot.waitUntil(lambda: card.contentLabel.contentsRect().width() > 0)

    full_summary = card.state.summary_text
    width = card.contentLabel.contentsRect().width()
    expected_elided = card.contentLabel.fontMetrics().elidedText(
        full_summary, Qt.TextElideMode.ElideRight, width
    )
    assert width < 120
    assert card.contentLabel.text() == expected_elided
    assert card.contentLabel.text() != full_summary
    assert card.contentLabel.fontMetrics().horizontalAdvance(
        card.contentLabel.text()
    ) <= width
    assert card.contentLabel.toolTip() == full_summary
    assert card._summary_text == full_summary

    card.contentLabel.setMinimumWidth(0)
    card.contentLabel.setMaximumWidth(16_777_215)
    card.updateGeometry()
    qtbot.waitUntil(
        lambda: card.contentLabel.contentsRect().width() > width
        and card.contentLabel.text() == full_summary
    )
    assert card.contentLabel.toolTip() == full_summary

    extreme_summary = f"当前 {'release-' + 'v' * 2_000} · 可用 {'release-' + 'v' * 2_000}"
    minimum_size_hint = card.minimumSizeHint()
    fixed_height = card.height()
    extreme_state = replace(
        card.state,
        summary_text=extreme_summary,
        summary_tooltip=extreme_summary,
    )
    card.apply(extreme_state)
    qtbot.waitUntil(
        lambda: card.contentLabel.text()
        == card.contentLabel.fontMetrics().elidedText(
            extreme_summary,
            Qt.TextElideMode.ElideRight,
            card.contentLabel.contentsRect().width(),
        )
    )

    assert card._summary_text == extreme_summary
    assert card.contentLabel.toolTip() == extreme_summary
    assert card.minimumSizeHint().width() <= minimum_size_hint.width()
    assert card.height() == fixed_height


@pytest.mark.serial
def test_summary_tracks_progress_and_action_layout_changes_without_card_resize(qtbot):
    ready = _ready_presenter().view_state
    card = ComponentUpdateCard(FluentIcon.APPLICATION, ready)
    qtbot.addWidget(card)
    card.setFixedWidth(1100)
    card.show()
    qtbot.waitExposed(card)
    outer_width = card.width()

    downloading_summary = f"正在下载 {'release-' + 'd' * 300}"
    downloading = replace(
        ready,
        operation_phase=OperationPhase.DOWNLOADING,
        show_progress=True,
        primary_action=None,
        secondary_actions=(ComponentUpdateAction.DETAILS, ComponentUpdateAction.CANCEL),
        cancellable=True,
        summary_text=downloading_summary,
        summary_tooltip=downloading_summary,
    )
    card.apply(downloading)
    qtbot.waitUntil(
        lambda: not card.progress_bar.isHidden()
        and card.primary_button.isHidden()
        and card.contentLabel.contentsRect().width() > 0
        and card.contentLabel.text()
        == card.contentLabel.fontMetrics().elidedText(
            downloading_summary,
            Qt.TextElideMode.ElideRight,
            card.contentLabel.contentsRect().width(),
        )
    )
    downloading_width = card.contentLabel.contentsRect().width()
    assert card.width() == outer_width
    assert card._summary_text == downloading_summary
    assert card.state.summary_text == downloading_summary
    assert card.contentLabel.toolTip() == downloading_summary

    selected_summary = f"当前 {'release-' + 'v' * 300} · 可用 {'release-' + 'v' * 300}"
    selected = replace(
        ready,
        selected_version=True,
        show_progress=False,
        summary_text=selected_summary,
        summary_tooltip=selected_summary,
    )
    card.apply(selected)
    qtbot.waitUntil(
        lambda: card.progress_bar.isHidden()
        and not card.primary_button.isHidden()
        and card.primary_button.text() == "安装所选版本"
        and card.contentLabel.contentsRect().width() > 0
        and card.contentLabel.text()
        == card.contentLabel.fontMetrics().elidedText(
            selected_summary,
            Qt.TextElideMode.ElideRight,
            card.contentLabel.contentsRect().width(),
        )
    )
    selected_width = card.contentLabel.contentsRect().width()
    assert selected_width != downloading_width
    assert card.width() == outer_width
    assert card._summary_text == selected_summary
    assert card.state.summary_text == selected_summary
    assert card.contentLabel.toolTip() == selected_summary


def test_unknown_total_is_indeterminate_then_terminal_is_determinate(qtbot):
    candidate = _candidate()
    presenter = ComponentUpdatePresenter("engine", _managed_resolution())
    presenter.apply_snapshot(
        OperationSnapshot(
            "operation",
            "engine",
            OperationPhase.DOWNLOADING,
            candidate=candidate,
            bytes_done=128,
            bytes_total=None,
        )
    )
    card = ComponentUpdateCard(FluentIcon.APPLICATION, presenter.view_state)
    qtbot.addWidget(card)

    assert card.progress_bar.minimum() == 0
    assert card.progress_bar.maximum() == 0
    assert not card.progress_bar.isHidden()

    presenter.apply_snapshot(
        OperationSnapshot(
            "operation",
            "engine",
            OperationPhase.COMPLETE,
            candidate=candidate,
            bytes_done=1024,
            bytes_total=1024,
        )
    )
    card.apply(presenter.view_state)

    assert card.progress_bar.minimum() == 0
    assert card.progress_bar.maximum() == 100
    assert card.progress_bar.value() == 100
    assert card.progress_bar.isHidden()


def test_committing_render_has_no_cancel(qtbot):
    candidate = _candidate()
    presenter = ComponentUpdatePresenter("engine", _managed_resolution())
    presenter.apply_snapshot(
        OperationSnapshot(
            "operation",
            "engine",
            OperationPhase.INSTALLING,
            candidate=candidate,
            committing=True,
        )
    )
    card = ComponentUpdateCard(FluentIcon.APPLICATION, presenter.view_state)
    qtbot.addWidget(card)

    assert ComponentUpdateAction.CANCEL not in card.state.secondary_actions
    assert card.cancel_button.isHidden()
    assert "暂不可取消" in card.contentLabel.text()


def test_import_stays_visible_and_explains_why_a_candidate_is_required(qtbot):
    presenter = ComponentUpdatePresenter("engine", _managed_resolution())
    card = ComponentUpdateCard(FluentIcon.APPLICATION, presenter.view_state)
    qtbot.addWidget(card)

    assert not card.import_button.isHidden()
    assert card.import_button.isEnabled() is False
    assert "先检查组件" in card.import_button.toolTip()

    card.apply(_ready_presenter().view_state)
    assert card.import_button.isEnabled()


@pytest.mark.serial
def test_details_dialog_is_native_read_only_and_shows_full_component_facts(qtbot):
    presenter = _ready_presenter(source=SourceKind.FALLBACK)
    failed = OperationSnapshot(
        "operation",
        "engine",
        OperationPhase.READY,
        candidate=presenter.snapshot.candidate,
        error="complete backend error with diagnostic context",
    )
    presenter.apply_snapshot(failed)
    dialog = ComponentUpdateDetailsDialog(
        presenter.view_state,
        presenter.resolved,
        presenter.snapshot,
    )
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.winId()

    assert isinstance(dialog, QDialog)
    assert dialog.isWindow()
    assert dialog.windowHandle() is not None
    assert not dialog.findChildren(QLineEdit)
    assert not dialog.findChildren(QTextEdit)
    assert dialog.field_labels["name"].text() == "Engine"
    assert dialog.field_labels["kind"].text() == "可执行工具"
    assert dialog.field_labels["health"].text() == "available"
    assert dialog.field_labels["managed_version"].text() == "installed-v1"
    assert dialog.field_labels["candidate_version"].text() == "candidate-v2"
    assert dialog.field_labels["candidate_source"].text() == "兜底来源"
    assert "2.0 MiB" in dialog.field_labels["total_size"].text()
    assert "complete backend error" in dialog.error_label.text()
    assert "逐次明确同意" in dialog.fallback_label.text()
    assert "不会被永久记忆" in dialog.fallback_label.text()
    assert "Example License" in dialog.license_label.text()
    assert "https://example.test/license" in dialog.license_label.text()
    assert "engine-v2.exe" in dialog.artifact_labels[0].text()
    assert "https://downloads.example/engine-v2.exe" in dialog.artifact_labels[0].text()
    assert "a" * 64 in dialog.artifact_labels[0].toolTip()
    assert dialog.field_labels["operation_id"].text() == "operation"
    assert dialog.field_labels["committing"].text() == "否"
    assert "engine-v1.exe" in dialog.field_labels["managed_identity"].toolTip()
    assert (
        dialog.artifact_labels[0].textInteractionFlags()
        & Qt.TextInteractionFlag.TextSelectableByMouse
    )


def test_details_explains_single_operation_fallback_consent_before_approval(qtbot):
    presenter = ComponentUpdatePresenter("engine", _managed_resolution())
    presenter.apply_snapshot(
        OperationSnapshot(
            "operation",
            "engine",
            OperationPhase.UPSTREAM_FAILED_AWAITING_CONSENT,
            error="official endpoint unavailable",
        )
    )
    dialog = ComponentUpdateDetailsDialog(
        presenter.view_state, presenter.resolved, presenter.snapshot
    )
    qtbot.addWidget(dialog)

    assert not dialog.fallback_label.isHidden()
    assert "逐次明确同意" in dialog.fallback_label.text()
