"""Qt parity: appearance/preview settings, window state, diagnostics, API extras (A01-A05, W01-W07).

Everything uses injected stand-ins: in-memory settings, temporary files and a scripted API checker.
"""

from __future__ import annotations

import json
import time

import pytest

from core.llm.types import APIConfig
from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.settings import MemorySettingsStore
from subforge_app.application.workspace import WorkspaceStore
from subforge_app.frontend_bridge.protocol import ProtocolError


class Catalog:
    def __init__(self, model, supported=(), default=""):
        self.model, self.supported_efforts, self.default_effort = model, tuple(supported), default


@pytest.fixture
def service(tmp_path):
    api_path = tmp_path / "api_config.json"
    APIConfig(provider="OpenAI-Compatible", base_url="https://example.invalid/v1", model="m", api_key="sk-secret-1234").save(str(api_path))
    checks = []
    svc = ProductionApplicationService(
        settings_store=MemorySettingsStore(), api_config_path=str(api_path),
        workspace_store=WorkspaceStore(tmp_path / "workspace.json"), terms_loader=lambda preset: (None, None),
        api_tools_options={"checker": lambda candidate: checks.append(candidate.model),
                           "model_lister": lambda candidate: [Catalog("gpt-a", ("low", "high"), "high"), "plain"]},
        window_options={"path": tmp_path / "window.json"},
    )
    svc.checks = checks
    return svc


def call(service, method, **payload):
    return service.methods[method](payload)


def pump(service, predicate, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        service.tick()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition not reached")


# ---- W01-W05: appearance settings ----------------------------------------------------------------
def test_settings_view_exposes_appearance_preview_presets_and_dictionary_selection(service):
    view = call(service, "settings.get")
    for key in ("window_background_enabled", "window_background_opacity", "window_surface_opacity",
                "window_control_opacity", "window_background_blur_radius", "window_popup_blur_radius",
                "window_popup_opacity", "window_background_image_path", "preview_visible_lines",
                "preview_font_size", "accent_color", "font_bold", "spell_dictionary_ids"):
        assert key in view["settings"], key
    assert [item["key"] for item in view["appearance_presets"]] == ["soft", "image"]
    assert [item["lines"] for item in view["preview_density"]] == [2, 3, 5]


def test_appearance_changes_are_validated_normalized_and_saved_as_one_complete_transaction(service, tmp_path):
    changes = {"accent_color": "#ABC", "font_bold": True, "window_surface_opacity": 40,
               "window_popup_blur_radius": 12, "preview_visible_lines": 5, "preview_font_size": 16,
               "window_background_image_path": str(tmp_path / "wallpaper.png"), "spell_dictionary_ids": ["en_US", "en_US", "en_GB"]}
    updated = call(service, "settings.update", expected_revision=0, changes=changes)
    assert updated["settings"]["accent_color"] == "#aabbcc"
    assert updated["settings"]["spell_dictionary_ids"] == ["en_US", "en_GB"]
    saved = service.settings.store.load()
    assert saved["window_surface_opacity"] == 40 and saved["preview_font_size"] == 16 and "bili_upload" in saved


def test_a_single_changed_value_is_merged_into_the_complete_structure_and_the_stale_revision_is_refused(service):
    """The WinUI settings write each change as it happens (like Qt): one value per request, the host writes the complete normalized structure."""
    before = service.settings.store.load()
    first = call(service, "settings.update", expected_revision=0, changes={"batch_limit": 40})
    assert first["revision"] == 1 and first["settings"]["batch_limit"] == 40
    saved = service.settings.store.load()
    # nothing else changed and nothing was dropped: the stored structure still has every group and every other value
    assert set(saved) == set(before)
    assert {key: value for key, value in saved.items() if key != "batch_limit"} == {key: value for key, value in before.items() if key != "batch_limit"}
    # a second write with the revision the page held before (another page wrote in between) is refused, and the retry with the current one succeeds
    with pytest.raises(ProtocolError) as error:
        call(service, "settings.update", expected_revision=0, changes={"context_size": 7})
    assert error.value.code == "revision_conflict"
    assert call(service, "settings.get")["revision"] == 1 and service.settings.store.load()["batch_limit"] == 40
    second = call(service, "settings.update", expected_revision=1, changes={"context_size": 7})
    assert second["revision"] == 2
    saved = service.settings.store.load()
    assert saved["batch_limit"] == 40 and saved["context_size"] == 7 and set(saved) == set(before)


def test_a_refused_value_changes_nothing_and_names_its_field(service):
    before = service.settings.store.load()
    with pytest.raises(ProtocolError) as error:
        call(service, "settings.update", expected_revision=0, changes={"batch_limit": 40, "preview_font_size": 8})
    assert error.value.code == "invalid_setting"
    assert "preview_font_size" in str(error.value)
    assert service.settings.store.load() == before and call(service, "settings.get")["revision"] == 0


def test_the_api_revision_conflict_is_reported_the_same_way_and_a_key_is_never_returned(service):
    view = call(service, "api.get")
    with pytest.raises(ProtocolError) as error:
        call(service, "api.update", expected_revision=view["revision"] + 5, changes={"timeout": 60})
    assert error.value.code == "revision_conflict"
    updated = call(service, "api.update", expected_revision=view["revision"], changes={"timeout": 60}, secrets={"api_key": "sk-new-5678"})
    assert updated["config"]["timeout"] == 60
    assert "sk-new-5678" not in json.dumps(updated) and "sk-secret-1234" not in json.dumps(updated)
    assert updated["secrets"]["api_key"]["configured"] is True


def test_winui_background_mode_defaults_to_legacy_is_saved_completely_and_rejects_unknown_values(service):
    assert call(service, "settings.get")["settings"]["winui_background_mode"] == "legacy"
    before = service.settings.store.load()
    updated = call(service, "settings.update", expected_revision=0, changes={"theme": "dark", "winui_background_mode": "mica"})
    assert updated["settings"]["winui_background_mode"] == "mica"
    saved = service.settings.store.load()
    assert saved["winui_background_mode"] == "mica" and set(saved) == set(before)
    with pytest.raises(ProtocolError) as error:
        call(service, "settings.update", expected_revision=1, changes={"winui_background_mode": "glass"})
    assert error.value.code == "invalid_setting"
    assert service.settings.store.load()["winui_background_mode"] == "mica"


@pytest.mark.parametrize("changes", [
    {"accent_color": "red"}, {"accent_color": "#12345"}, {"window_background_opacity": 101},
    {"window_background_blur_radius": 65}, {"preview_visible_lines": 4}, {"preview_font_size": 8},
    {"window_background_image_path": "relative.png"}, {"spell_dictionary_ids": "en_US"},
    {"spell_dictionary_ids": [""]}, {"window_popup_opacity": True},
])
def test_appearance_rejects_out_of_range_values(service, changes):
    with pytest.raises(ProtocolError) as error:
        call(service, "settings.update", expected_revision=0, changes=changes)
    assert error.value.code == "invalid_setting"
    assert call(service, "settings.get")["revision"] == 0


# ---- W06: window state -----------------------------------------------------------------------------
def test_window_state_round_trips_and_rejects_garbage(service, tmp_path):
    assert call(service, "window.get_state")["state"] is None
    saved = call(service, "window.save_state", x=-20, y=30, width=1280, height=800, maximized=True)
    assert saved["state"]["maximized"] is True
    assert call(service, "window.get_state")["state"] == {"x": -20, "y": 30, "width": 1280, "height": 800, "maximized": True}
    for bad in ({"width": 10}, {"x": "1"}, {"height": 10**9}):
        payload = {"x": 0, "y": 0, "width": 900, "height": 700, **bad}
        with pytest.raises(ProtocolError):
            call(service, "window.save_state", **payload)
    (tmp_path / "window.json").write_text("not json", encoding="utf-8")
    assert call(service, "window.get_state")["state"] is None
    assert "window.save_state" in service.side_effect_methods


# ---- W07: UI stall diagnostics ---------------------------------------------------------------------
def test_ui_stall_reports_are_bounded_and_contain_no_user_content(service):
    for index in range(30):
        call(service, "diagnostics.ui_stall", duration_ms=2000 + index, page="x" * 200, recovered=index % 2 == 0)
    stalls = call(service, "diagnostics.state")["stalls"]
    assert len(stalls) == 20 and len(stalls[0]["page"]) == 64
    with pytest.raises(ProtocolError):
        call(service, "diagnostics.ui_stall", duration_ms=5)


# ---- A01-A05 ---------------------------------------------------------------------------------------
def test_custom_models_cli_paths_and_backup_endpoint_are_editable(service, tmp_path):
    view = call(service, "api.get")
    assert "custom_models" in view["config"] and "custom_models" not in view["qt_only_fields"]
    updated = call(service, "api.update", expected_revision=0, changes={
        "custom_models": ["z-model", "a-model", "a-model"], "codex_cli_path": "C:\\tools\\codex.exe",
        "opencode_cli_path": "C:\\tools\\opencode.exe", "backup_request_endpoint": "responses"})
    assert updated["config"]["custom_models"] == ["a-model", "z-model"]
    saved = APIConfig.load(str(tmp_path / "api_config.json"))
    assert saved.custom_models == ["a-model", "z-model"] and saved.backup_request_endpoint == "responses"
    for bad in ({"custom_models": "x"}, {"custom_models": [""]}, {"custom_models": ["a"] * 501},
                {"backup_request_endpoint": "nope"}):
        with pytest.raises(ProtocolError):
            call(service, "api.update", expected_revision=1, changes=bad)
    cleared = call(service, "api.update", expected_revision=1, changes={"custom_models": []})
    assert cleared["config"]["custom_models"] == []


def test_codex_effort_catalog_is_published_per_model(service):
    call(service, "api.fetch_models", side="main")
    pump(service, lambda: not service.api_tools.state()["fetching"])
    state = call(service, "api.tools_state")
    assert state["models"]["main"] == ["gpt-a", "plain"]
    assert state["efforts"]["main"] == {"gpt-a": {"supported": ["low", "high"], "default": "high"}}
    # a Codex-advertised effort outside the generic list is accepted as a plain lowercase token
    updated = call(service, "api.update", expected_revision=0, changes={"reasoning_effort": "ultra"})
    assert updated["config"]["reasoning_effort"] == "ultra"
    with pytest.raises(ProtocolError):
        call(service, "api.update", expected_revision=1, changes={"reasoning_effort": "Bad Value!"})


def test_saved_api_changes_run_the_automatic_check_only_when_armed_and_enabled(service):
    call(service, "api.update", expected_revision=0, changes={"model": "m2"})
    assert service.checks == []  # not armed: tests and synthetic runs never reach the network
    service.start_background_checks()
    pump(service, lambda: len(service.checks) == 1 and not service.api_tools.state()["checking"])
    call(service, "api.update", expected_revision=1, changes={"model": "m3"})
    pump(service, lambda: len(service.checks) == 2 and not service.api_tools.state()["checking"])
    assert service.checks[-1] == "m3"
    call(service, "api.update", expected_revision=2, changes={"auto_check_connection": False})
    pump(service, lambda: not service.api_tools.state()["checking"])
    count = len(service.checks)
    call(service, "api.update", expected_revision=3, changes={"model": "m4"})
    time.sleep(0.1)
    service.tick()
    assert len(service.checks) == count
    assert json.dumps(call(service, "api.tools_state")).count("sk-secret-1234") == 0


# ---- B-H1: the prompt minimum match length is 0-50, like the Qt spin boxes ---------------------------------------------
_MIN_MATCH_KEYS = ("glossary_prompt_min_matching_chars", "proper_noun_prompt_min_matching_chars")


@pytest.mark.parametrize("key", _MIN_MATCH_KEYS)
@pytest.mark.parametrize("value", [0, 1, 5, 50])
def test_prompt_minimum_match_accepts_zero_through_fifty(service, key, value):
    updated = call(service, "settings.update", expected_revision=0, changes={key: value})
    assert updated["settings"][key] == value
    assert service.settings.store.load()[key] == value


@pytest.mark.parametrize("key", _MIN_MATCH_KEYS)
@pytest.mark.parametrize("value", [-1, 51, 100, True, 2.5, "5"])
def test_prompt_minimum_match_rejects_everything_else(service, key, value):
    with pytest.raises(ProtocolError) as error:
        call(service, "settings.update", expected_revision=0, changes={key: value})
    assert error.value.code == "invalid_setting"
    assert call(service, "settings.get")["revision"] == 0


def test_prompt_minimum_match_range_matches_the_qt_settings_normalizer():
    """The host range is the range of the Qt spin boxes (gui/pages/terms_page.py): 0 through 50, for both tables."""
    from subforge_app.application import settings as host_settings

    for key in _MIN_MATCH_KEYS:
        assert host_settings._INTEGER_RANGES[key] == (0, 50)


# ---- W8 / D-H9: provider kinds -------------------------------------------------------------------------
def test_providers_carry_a_kind_that_tells_the_page_which_controls_apply(service):
    providers = {item["name"]: item for item in call(service, "api.get")["providers"]}
    assert providers["Codex (local-CC-Switch-compatible)"]["kind"] == "codex" and providers["Codex (local-CC-Switch-compatible)"]["local_cli"] is True
    assert providers["OpenCode (local)"]["kind"] == "opencode" and providers["OpenCode (local)"]["local_cli"] is True
    assert providers["OpenAI-Compatible"]["kind"] == "compatible"
    assert providers["NVIDIA NIM"]["kind"] == "compatible" and providers["OpenCode Zen"]["kind"] == "compatible"
    assert providers["LM Studio"]["kind"] == "hosted"
    assert {item["kind"] for item in providers.values()} <= {"codex", "opencode", "compatible", "hosted"}
    assert "sk-secret-1234" not in json.dumps(call(service, "api.get"))
