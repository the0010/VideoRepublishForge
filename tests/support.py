from __future__ import annotations

import os

from PyQt5.QtCore import QSettings as _QtQSettings


TEST_QSETTINGS_ORG = f"SubForgeTest-{os.getpid()}"
TEST_USER_SETTINGS_APP = "UserSettingsTest"
TEST_MAIN_WINDOW_APP = "MainWindowTest"


def test_qsettings(organization: str, application: str) -> _QtQSettings:
    """Map legacy test literals to this pytest process's registry namespace."""
    if organization == "SubForgeTest":
        organization = TEST_QSETTINGS_ORG
    return _QtQSettings(organization, application)


def save_glossary_fixture(manager):
    """Explicitly approve synthetic rules used to prepare a persistence fixture."""
    from core.terms.common_word_risk import check_rules
    from core.terms.glossary_save import SaveDecision, commit_glossary
    rules = manager.rules
    commit_glossary(manager, rules, SaveDecision(check_rules(rules), "save", manager.default_path))


def discard_unsaved_glossary_fixture(window):
    """Drop synthetic unsaved edits at fixture teardown, before closing its UI."""
    from subforge_app.glossary_manager import GlossaryManager
    manager = window.glossary
    if manager.has_pending_changes:
        manager.set_items(GlossaryManager(terms_store=manager._terms_store).rules)
    assert not manager.has_pending_changes, "Fixture glossary differs from its last saved snapshot"
