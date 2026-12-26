"""Regression guards for pytest isolation and lane metadata."""

from __future__ import annotations

import inspect
import hashlib
import json
import logging
import os
import sys
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import tests.conftest as test_infrastructure
import tests.test_pipeline_integrity as test_pipeline_integrity
from subforge_app import logging_setup


def _marker_names(function) -> set[str]:
    return {marker.name for marker in getattr(function, "pytestmark", ())}


def test_video_title_translation_stays_in_the_serial_lane() -> None:
    function = (
        test_pipeline_integrity.test_two_videos_can_have_their_titles_translated_at_the_same_time
    )

    source = inspect.getsource(function)
    assert "waitUntil" in source and "_request_current_video_title" in source, (
        "正向对照：这仍是依赖真实视频标题 QThread 事件交付与短超时的用例"
    )
    assert "serial" in _marker_names(function)


@pytest.mark.parametrize("operation", [
    "listdir", "scandir", "read", "hash", "write", "mkdir", "rmdir", "remove", "rename-from", "rename-to",
])
def test_real_components_are_blocked_before_payload_access_or_changes(monkeypatch, tmp_path, operation):
    root = tmp_path / "installed-components"
    root.mkdir()
    payload = root / "model.bin"
    payload.write_bytes(b"synthetic component")
    empty = root / "empty"
    empty.mkdir()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside component tree")
    monkeypatch.setattr(test_infrastructure, "_REAL_COMPONENTS_DIR", root)
    with pytest.raises(AssertionError, match="access real components"):
        if operation == "listdir":
            os.listdir(root)
        elif operation == "scandir":
            with os.scandir(root):
                pass
        elif operation == "read":
            payload.read_bytes()
        elif operation == "hash":
            with payload.open("rb") as stream:
                hashlib.file_digest(stream, "sha256")
        elif operation == "write":
            payload.write_bytes(b"overwrite")
        elif operation == "mkdir":
            (root / "new").mkdir()
        elif operation == "rmdir":
            empty.rmdir()
        elif operation == "remove":
            payload.unlink()
        elif operation == "rename-from":
            payload.rename(tmp_path / "moved.bin")
        else:
            outside.rename(root / "incoming.bin")


def test_user_file_probe_excludes_components_and_component_defaults_are_isolated():
    from subforge_app import local_data_paths
    from subforge_app.components.resolver import ComponentResolver

    assert test_infrastructure._REAL_COMPONENTS_DIR not in test_infrastructure._REAL_PERSISTENT_TREES
    assert local_data_paths.COMPONENTS_DIR == test_infrastructure._COMPONENTS_TMP_DIR
    assert ComponentResolver().managed_root == test_infrastructure._COMPONENTS_TMP_DIR


@pytest.mark.serial
@pytest.mark.skipif(sys.platform != "win32", reason="Windows backup script")
def test_backup_removes_provider_key_maps_from_portable_configuration(tmp_path):
    from core.llm.types import API_SECRET_FIELDS

    script = Path(__file__).resolve().parents[1] / "Backup-LinguaForge.ps1"
    # Exercise the real backup script against a tiny synthetic installation.
    for name in ("core", "gui", "media_sink", "media_source", "resources", "subforge_app", "tests", "whisper_transcribe"):
        (tmp_path / name).mkdir()
    for name in (".gitignore", "AGENTS.md", "Backup-LinguaForge.bat", "LinguaForge-Qt.bat", "LinguaForge-WinUI.bat", "README.md", "main.py", "requirements.txt", "requirements-dev.txt", "pytest.ini", "whisper_transcribe.py"):
        (tmp_path / name).write_text("synthetic source\n", encoding="utf-8")
    backup_script = tmp_path / script.name
    backup_script.write_bytes(script.read_bytes())
    configuration = tmp_path / "local_data" / "config"
    configuration.mkdir(parents=True)
    payload = {name: "synthetic-credential" for name in API_SECRET_FIELDS}
    payload["provider_api_keys"] = {"OpenAI-Compatible": "synthetic-primary-credential"}
    payload["backup_provider_api_keys"] = {"other": "synthetic-backup-credential"}
    payload["model"] = "portable-model"
    (configuration / "api_config.json").write_text(json.dumps(payload), encoding="utf-8")
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(backup_script)],
        capture_output=True, text=True, timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr
    archive = next((tmp_path / "backups").glob("LinguaForge-config-*.zip"))
    with zipfile.ZipFile(archive) as saved:
        api_file = next(name for name in saved.namelist() if name.endswith("/api_config.json"))
        assert json.loads(saved.read(api_file)) == {"model": "portable-model"}
    assert json.loads((configuration / "api_config.json").read_text(encoding="utf-8")) == payload


def test_user_file_escape_probe_detects_changes_and_accepts_a_clean_control() -> None:
    before = {"ui_settings.json": (10, 100), "api_config.json": None}
    clean = dict(before)
    changed = {**before, "ui_settings.json": (11, 101)}

    assert test_infrastructure.escaped_user_files(before, clean) == []
    assert test_infrastructure.escaped_user_files(before, changed) == ["ui_settings.json"]
    assert test_infrastructure.escaped_user_files(before, {**before, "new.bin": (1, 2)}) == [
        "new.bin"
    ]
    fixture = test_infrastructure.assert_user_files_untouched
    assert fixture._fixture_function_marker.autouse is True


def test_recursive_signature_detects_nested_additions_changes_and_deletions(tmp_path) -> None:
    root = tmp_path / "real-tree"
    nested = root / "managed" / "asset.bin"
    nested.parent.mkdir(parents=True)
    nested.write_bytes(b"old")
    before = test_infrastructure._recursive_path_signature(root)

    nested.write_bytes(b"changed-size")
    added = root / "managed" / "receipt.json"
    added.write_text("{}", encoding="utf-8")
    changed = test_infrastructure._recursive_path_signature(root)
    escaped = test_infrastructure.escaped_user_files(before, changed)
    assert str(nested) in escaped
    assert str(added) in escaped

    nested.unlink()
    after_delete = test_infrastructure._recursive_path_signature(root)
    assert str(nested) in test_infrastructure.escaped_user_files(changed, after_delete)


def test_default_persistence_constructors_are_sandboxed_by_the_autouse_fixture(
    isolated_persistent_storage,
) -> None:
    from media_source.auth.auth_service import AuthService
    from media_source.models import OnlineVideoSettings
    from media_source.partial_registry import PartialDownloadRegistry
    from gui.pages import whisper_transcribe_page

    sandbox = isolated_persistent_storage
    auth = AuthService(OnlineVideoSettings())
    registry = PartialDownloadRegistry()
    runner = whisper_transcribe_page.YtDlpRunner(OnlineVideoSettings())

    for path in (auth.sentinel.state_dir, registry.state_dir, runner.app_root):
        assert path == sandbox or sandbox in path.parents, path


def test_process_default_ui_snapshot_never_points_at_the_project_file(
    isolated_persistent_storage,
) -> None:
    from subforge_app import local_data_paths, user_settings

    assert local_data_paths.UI_SETTINGS_PATH == (
        test_infrastructure._PROCESS_TEST_ROOT / "ui_settings.json"
    )
    assert user_settings._LEGACY_SETTINGS_PATH == isolated_persistent_storage / "ui_settings.json"
    assert user_settings._LEGACY_SETTINGS_PATH != test_infrastructure._REAL_UI_SETTINGS_PATH


def test_user_settings_returns_to_the_process_test_baseline_after_a_local_override(
    isolated_persistent_storage,
) -> None:
    from subforge_app import user_settings

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(user_settings, "_QSETTINGS_ORG", "temporary-test-org")
        patch.setattr(user_settings, "_QSETTINGS_APP", "temporary-test-app")
        temporary_store = user_settings.UserSettingsStore()
        assert temporary_store._settings.organizationName() == "temporary-test-org"
        assert temporary_store._settings.applicationName() == "temporary-test-app"

    restored_store = user_settings.UserSettingsStore()

    assert restored_store._settings.organizationName() == test_infrastructure.TEST_QSETTINGS_ORG
    assert restored_store._settings.applicationName() == test_infrastructure.TEST_USER_SETTINGS_APP
    assert restored_store._legacy_path == isolated_persistent_storage / "ui_settings.json"
    assert restored_store._legacy_path != test_infrastructure._REAL_UI_SETTINGS_PATH


def test_real_user_settings_identity_is_rejected_before_constructing_storage(
    monkeypatch,
) -> None:
    from subforge_app import user_settings

    constructed = []

    def record_constructor(*args, **kwargs) -> None:
        constructed.append((args, kwargs))

    monkeypatch.setattr(user_settings, "_QSETTINGS_ORG", "SubForge")
    monkeypatch.setattr(user_settings, "_QSETTINGS_APP", "UserSettings")
    monkeypatch.setattr(test_infrastructure, "_original_user_settings_init", record_constructor)

    with pytest.raises(
        AssertionError, match="Test attempted to write protected user settings"
    ) as caught:
        user_settings.UserSettingsStore()

    message = str(caught.value)
    assert constructed == []
    assert "operation=UserSettingsStore.__init__" in message
    assert f"pid={os.getpid()}" in message
    assert "thread=MainThread" in message
    assert "organization='SubForge' application='UserSettings'" in message
    assert "origin stack:" in message


def test_real_ui_snapshot_writes_are_blocked_with_the_origin_stack(
    monkeypatch, tmp_path
) -> None:
    protected = tmp_path / "ui_settings.json"
    monkeypatch.setattr(test_infrastructure, "_REAL_UI_SETTINGS_PATH", protected)

    with pytest.raises(
        AssertionError, match="Test attempted to write protected user settings"
    ) as caught:
        protected.write_text("test pollution", encoding="utf-8")

    message = str(caught.value)
    assert f"pid={os.getpid()}" in message
    assert "thread=MainThread" in message
    assert "test_real_ui_snapshot_writes_are_blocked_with_the_origin_stack" in message
    assert not protected.exists()


def test_pristine_logging_state_restores_levels_and_removed_handlers() -> None:
    root = logging.getLogger()
    original_level = root.level
    gui_logger = logging.getLogger("gui")
    original_gui_level = gui_logger.level
    sentinel = logging.StreamHandler(sys.stdout)
    root.addHandler(sentinel)
    try:
        with test_infrastructure.pristine_logging_state():
            logging_setup.configure_logging(level=logging.WARNING)
            assert root.level == logging.WARNING
            assert sentinel not in root.handlers, (
                "正向对照：configure_logging 必须真实移除原 stdout handler"
            )

        assert root.level == original_level
        assert gui_logger.level == original_gui_level
        assert sentinel in root.handlers
    finally:
        if sentinel in root.handlers:
            root.removeHandler(sentinel)
        sentinel.close()


def _declared_markers() -> list[str]:
    """`pytest.ini` 的 `markers =` 段里声明的 marker 名（不含说明文字）。"""
    import configparser
    from pathlib import Path

    parser = configparser.ConfigParser()
    parser.read(Path(__file__).resolve().parent.parent / "pytest.ini", encoding="utf-8")
    raw = parser.get("pytest", "markers")
    return [line.split(":", 1)[0].strip() for line in raw.splitlines() if line.strip()]


def test_every_declared_marker_is_actually_used() -> None:
    """`--strict-markers` 只防「用了没声明」，防不住「声明了没用」。

    一个零使用的 marker 是死配置：它让人以为存在一个 `-m <name>` 的可用切片，
    实际选出来永远是空集。
    """
    declared = _declared_markers()
    assert set(declared) == {"network", "real_components_page", "serial"}

    config = SimpleNamespace(
        inipath=Path(__file__).resolve().parent.parent / "pytest.ini"
    )
    items = [
        _CollectedItem(
            __file__,
            "test_marker_metadata",
            markers=tuple(SimpleNamespace(name=name) for name in declared),
        )
    ]
    assert test_infrastructure.unused_declared_markers(config, items) == []

    items[0]._markers = tuple(
        marker for marker in items[0]._markers if marker.name != "network"
    )
    assert test_infrastructure.unused_declared_markers(config, items) == ["network"]


def test_pure_logic_single_instance_cases_do_not_occupy_the_serial_lane() -> None:
    """`serial` lane 要独占整台机器，不需要独占的用例不该塞进去。

    两条被移出的用例：一条把 `SingleInstanceGuard` 与 `MainWindow` 都换成了替身，
    另一条只操作一个纯 Python 的窗口替身——都不起进程、不碰真实窗口、无超时判据。
    """
    import tests.test_single_instance as single_instance

    parallel = (
        single_instance.test_duplicate_desktop_launch_exits_before_constructing_main_window,
        single_instance.test_duplicate_activation_preserves_a_minimized_maximized_window,
    )
    for function in parallel:
        assert "serial" not in _marker_names(function), function.__name__

    # 正向对照：真正起子进程的同族用例必须仍在 serial lane 里。
    for name in (
        "test_second_process_cannot_acquire_the_same_application_instance",
        "test_instance_ownership_is_released_after_the_primary_is_killed",
    ):
        function = getattr(single_instance, name)
        assert "subprocess" in inspect.getsource(function) or "_run_instance" in inspect.getsource(
            function
        ), f"正向对照失效：{name} 已经不起子进程了"
        assert "serial" in _marker_names(function), name


class _CollectedItem:
    def __init__(self, path, name, markers=()) -> None:
        self.path = path
        self.name = name
        self.originalname = name
        self.cls = None
        self.nodeid = f"{Path(path).name}::{name}"
        self._markers = tuple(markers)

    def iter_markers(self, name=None):
        return (
            marker
            for marker in self._markers
            if name is None or marker.name == name
        )


def test_ast_lane_scan_covers_waits_threads_subprocess_theme_and_local_helpers(tmp_path) -> None:
    test_file = tmp_path / "test_candidates.py"
    test_file.write_text(
        """
def helper(qtbot):
    qtbot.waitSignal(signal, timeout=1)

def test_waits(qtbot):
    helper(qtbot)
    qtbot.waitUntil(lambda: True)
    qtbot.waitExposed(widget)

def test_thread_and_process():
    QThread()
    QThreadPool.globalInstance()
    threading.Thread(target=work)
    subprocess.Popen([\"tool\"])

def test_theme():
    apply_fluent_theme(app, Theme.DARK)
""",
        encoding="utf-8",
    )

    candidates = test_infrastructure.scan_test_lane_candidates(tmp_path)
    key = lambda name: (test_file.resolve(), name)
    assert candidates[key("test_waits")] >= {"waitSignal", "waitUntil", "waitExposed"}
    assert candidates[key("test_thread_and_process")] >= {
        "qt-thread",
        "subprocess:Popen",
    }
    assert candidates[key("test_theme")] == {"theme:apply_fluent_theme"}


def test_lane_guard_uses_final_collected_marker_metadata(tmp_path) -> None:
    test_file = tmp_path / "test_lane.py"
    test_file.write_text(
        "def test_wait(qtbot):\n    qtbot.waitUntil(lambda: True)\n",
        encoding="utf-8",
    )
    candidates = test_infrastructure.scan_test_lane_candidates(tmp_path)
    unmarked = _CollectedItem(test_file, "test_wait")
    inherited_serial = _CollectedItem(
        test_file,
        "test_wait",
        markers=(SimpleNamespace(name="serial"),),
    )

    offenders = test_infrastructure.serial_marker_offenders([unmarked], candidates)
    assert offenders == ["test_lane.py::test_wait: waitUntil"]
    assert test_infrastructure.serial_marker_offenders(
        [inherited_serial], candidates
    ) == []


def test_the_release_verification_block_does_not_collect_the_network_lane() -> None:
    """全新解压验收必须走编排入口，不能用会收 network lane 的裸 pytest。

    裸 pytest 命令会把 `@pytest.mark.network` 的用例一起收进来：在无外网或
    受防火墙限制的机器上，一份内容完全正确的归档会被判成不合格，而失败原因跟归档
    质量毫无关系。AGENTS.md 的测试约束也要求默认只跑两个非网络 lane。
    """
    from pathlib import Path

    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(
        encoding="utf-8"
    )
    start = readme.index("Fresh-extraction dependency installation failed")
    end = readme.index("Fresh-extraction tests failed")
    block = readme[start:end]

    # 正向对照：确实截到了验收流程那一段，而不是一段空字符串。
    assert "Push-Location" in block, "锚点已失效，下面的断言会恒真"
    assert "run_tests.py" in block, "验收流程没有走编排入口"

    command_lines = [
        line for line in block.splitlines() if line.strip().startswith("&")
    ]
    assert command_lines, "验收流程里一条命令都没有"
    for line in command_lines:
        assert "pytest" not in line, f"验收流程仍在用会收 network lane 的裸 pytest: {line.strip()}"
