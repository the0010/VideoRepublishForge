"""Small, function-scoped hosts for translation logic tests.

Use the real page, controller, session manager and MainWindow configuration
methods. Only the surrounding application shell and unrelated pages are absent.
Window construction, cross-page wiring, settings persistence and themes belong
to the MainWindow integration tests, not to this harness.
"""

from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QWidget,
)

from core.llm.types import APIConfig
from gui.main_window import MainWindow
from gui.pages.translation_workspace_page import TranslationWorkspacePage
from gui.pages.whisper_transcribe_page import WhisperTranscribePage
from gui.translation_session_manager import TranslationSessionManager
from gui.translation_workspace_controller import TranslationWorkspaceController
from subforge_app.glossary_manager import GlossaryManager
from subforge_app.proper_noun_manager import ProperNounManager
from subforge_app.user_settings import default_user_settings


class TranslationHost(QWidget):
    _get_batch_config = MainWindow._get_batch_config
    _get_glossary_mode = MainWindow._get_glossary_mode
    _policy_config = MainWindow._policy_config
    _source_rules = MainWindow._source_rules
    _build_translate_config = MainWindow._build_translate_config
    _log = MainWindow._log
    _sync_glossary_ui = MainWindow._sync_glossary_ui
    _sync_proper_noun_ui = MainWindow._sync_proper_noun_ui

    def __init__(self):
        super().__init__()
        defaults = default_user_settings()
        self.api_config = APIConfig()
        self.glossary = GlossaryManager()
        self.proper_noun_manager = ProperNounManager()
        self._use_glossary_preference = defaults["use_glossary"]
        self._use_proper_noun_preference = defaults["use_proper_nouns"]
        self.glossary_count_label = QLabel(self)
        self.proper_noun_count_label = QLabel(self)
        self._close_requested = False
        self._session_flush_token = 0
        self.preview_appearance_requests = []

        for name, key in {
            "chk_force_json": "force_json",
            "chk_auto_retry": "auto_retry",
            "chk_use_glossary": "use_glossary",
            "chk_use_proper_nouns": "use_proper_nouns",
            "chk_glossary_force_all": "glossary_prompt_force_all",
            "chk_proper_noun_force_all": "proper_noun_prompt_force_all",
            "chk_remove_terminal_period": "remove_terminal_period",
            "chk_low_cost_mode": "low_cost_mode",
            "chk_skip_duplicate_subtitles": "skip_duplicate_subtitles",
            "chk_translation_resume_enabled": "translation_resume_enabled",
            "chk_auto_export": "batch_auto_export",
            "chk_pack_export": "batch_pack_export",
            "chk_translate_filename": "translate_filename",
            "radio_keep_wrap": "preserve_model_linebreaks",
        }.items():
            control = QCheckBox(self)
            control.setChecked(defaults[key])
            setattr(self, name, control)
        for name in ("radio_prompt_only", "radio_replace_only"):
            setattr(self, name, QCheckBox(self))

        for name, key, scale in (
            ("batch_limit_spin", "batch_limit", 1),
            ("batch_thread_spin", "batch_thread_count", 1),
            ("context_size_spin", "context_size", 1),
            ("target_chars_spin", "target_visual_chars", 1),
            ("hard_max_chars_spin", "hard_max_visual_chars", 1),
            ("glossary_similarity_spin", "glossary_prompt_similarity", 100),
            ("glossary_min_chars_spin", "glossary_prompt_min_matching_chars", 1),
            ("proper_noun_similarity_spin", "proper_noun_prompt_similarity", 100),
            ("proper_noun_min_chars_spin", "proper_noun_prompt_min_matching_chars", 1),
            ("duplicate_subtitle_threshold_spin", "duplicate_subtitle_threshold", 1),
        ):
            control = QSpinBox(self)
            control.setRange(0, 100000)
            control.setValue(round(defaults[key] * scale))
            setattr(self, name, control)
        self.source_lang_combo = QComboBox(self)
        self.source_lang_combo.addItem(defaults["source_lang"])
        self.target_lang_combo = QComboBox(self)
        self.target_lang_combo.addItem(defaults["target_lang"])
        self.batch_mode_combo = QComboBox(self)
        self.batch_mode_combo.addItems(["tokens", "chars", "fixed"])
        self.batch_mode_combo.setCurrentIndex(defaults["batch_mode_index"])
        self.context_revision_combo = QComboBox(self)
        self.context_revision_combo.addItem("context", defaults["context_revision"])
        self.batch_output_edit = QLineEdit(self)
        self.btn_batch_output_browse = QPushButton(self)
        self._sync_glossary_ui()
        self._sync_proper_noun_ui()

        self.workspace_page = TranslationWorkspacePage(self)
        self.workspace_page.build()
        controller = self.translation_controller = TranslationWorkspaceController(
            self, self.workspace_page
        )
        controller._wire_translation_page()
        # Exercise real session bookkeeping and writes in conftest's temporary
        # paths with its inline dispatcher. Startup/video discovery is outside
        # these tests; no application restore sequence or other pages are built.
        controller._workspace_activation_token = 0
        controller._workspace_pending_document_id = None
        manager = controller._translation_session_manager = TranslationSessionManager(
            controller._document_manager,
            enabled=self.chk_translation_resume_enabled.isChecked(),
            parent=self,
        )
        manager.catalog_changed.connect(controller._update_batch_list)
        self.chk_translation_resume_enabled.toggled.connect(manager.set_enabled)
        for control in (self.target_chars_spin, self.hard_max_chars_spin):
            control.valueChanged.connect(controller._on_post_process_settings_changed)
        self.radio_keep_wrap.toggled.connect(controller._on_post_process_settings_changed)
        controller._render_translation_capabilities()

    def _on_preview_appearance_flyout_changed(self, lines, font_size):
        self.preview_appearance_requests.append((lines, font_size))


@pytest.fixture
def translation_workspace(qtbot, request, monkeypatch):
    # These tests use conftest's ordinary-lane inline session dispatcher. Real
    # writer/worker lifetimes retain their serial MainWindow coverage.
    assert request.node.get_closest_marker("serial") is None
    assert TranslationSessionManager.dispatcher_factory is not None

    def forbid_full_window(*_args, **_kwargs):
        pytest.fail("Translation logic tests must not construct a MainWindow")

    monkeypatch.setattr(MainWindow, "__init__", forbid_full_window)
    host = TranslationHost()
    qtbot.addWidget(host)
    try:
        yield host
    finally:
        manager = host.translation_controller._translation_session_manager
        manager.shutdown()
        QCoreApplication.processEvents()
        assert not manager.busy
        host.close()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


class _TranscriptionProducer:
    """Only the input contract read by the controller's handoff handlers.

    These are the product's preference/warning accessors. No jobs, threads,
    signals or page lifecycle are simulated; those retain integration coverage.
    """

    is_auto_translate_results_enabled = (
        WhisperTranscribePage.is_auto_translate_results_enabled
    )
    duplicate_warning_for_output = WhisperTranscribePage.duplicate_warning_for_output

    def __init__(self, parent):
        self._settings_snapshot = None
        self._duplicate_warning_outputs = {}
        self._transcription_session_active = False
        self.auto_translate_results_check = QCheckBox(parent)
        self.auto_translate_results_check.setChecked(
            default_user_settings()["whisper_transcribe"]["auto_translate_results"]
        )


@pytest.fixture
def translation_with_producers(translation_workspace):
    from media_source.settings import load_online_video_settings

    host = translation_workspace
    host.whisper_transcribe_page = _TranscriptionProducer(host)
    host.online_video_page = SimpleNamespace(settings=load_online_video_settings())
    return host
