from __future__ import annotations

import ast
import configparser
import contextlib
import logging
import os
import sys
import tempfile
import threading
import traceback
import weakref
from pathlib import Path

import pytest
from PyQt5 import sip
from PyQt5.QtCore import QCoreApplication, QEvent, QSettings, pyqtSignal as Signal
from PyQt5.QtWidgets import QWidget


class _InlineSessionDispatcher:
    """Deterministic task boundary for ordinary Qt widget tests."""

    def call(self, function):
        return function()

    def submit(self, function, callback):
        try:
            value = function()
        except BaseException as error:
            value = error
        callback(value)


@pytest.fixture(autouse=True)
def controlled_translation_session_dispatcher(request, monkeypatch):
    if request.node.get_closest_marker("serial") is not None:
        return
    from gui.translation_session_manager import TranslationSessionManager
    monkeypatch.setattr(TranslationSessionManager, "dispatcher_factory", _InlineSessionDispatcher)
    import gui.video_submission_session_persistence as video_persistence
    import gui.subtitle_video_link_controller as video_links
    monkeypatch.setattr(video_persistence, "DEFAULT_WRITER_DISPATCHER_FACTORY",
                        lambda: _InlineSessionDispatcher().submit)
    monkeypatch.setattr(video_links, "DEFAULT_LINK_DISPATCHER_FACTORY",
                        lambda: _InlineSessionDispatcher().submit)

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from subforge_app import logging_setup
from tests.support import (
    TEST_MAIN_WINDOW_APP,
    TEST_QSETTINGS_ORG,
    TEST_USER_SETTINGS_APP,
)

# 磁盘日志改指临时目录，必须在任何测试模块导入之前完成——导入期就调用
# configure_logging() 的模块（例如 main.py）会让处理器早于夹具建好。跑测试不该
# 往用户的 local_data/ 里写东西。每个 xdist worker 使用独立目录，避免多进程同时
# 轮转同一个日志文件。
_WORKER_ID = os.environ.get("PYTEST_XDIST_WORKER", "master")
_PROCESS_TEST_ROOT_PARENT = Path(tempfile.gettempdir()) / "linguaforge-pytest"
_PROCESS_TEST_ROOT_PARENT.mkdir(parents=True, exist_ok=True)
_PROCESS_TEST_ROOT = Path(
    tempfile.mkdtemp(
        prefix=f"{_WORKER_ID}-{os.getpid()}-",
        dir=_PROCESS_TEST_ROOT_PARENT,
    )
)
_LOG_TMP_DIR = _PROCESS_TEST_ROOT / "logs"
logging_setup.LOG_DIR = _LOG_TMP_DIR
logging_setup.LOG_PATH = _LOG_TMP_DIR / "subforge.log"

from subforge_app import local_data_paths

# These assignments must precede test-module imports because component and
# dictionary modules import the paths by value.
_REAL_UI_SETTINGS_PATH = local_data_paths.UI_SETTINGS_PATH
_REAL_ONLINE_VIDEO_STATE_DIR = local_data_paths.ONLINE_VIDEO_STATE_DIR
_REAL_ONLINE_VIDEO_TASKS_PATH = local_data_paths.ONLINE_VIDEO_TASKS_PATH
_REAL_TRANSLATION_STATE_DIR = local_data_paths.TRANSLATION_STATE_DIR
_REAL_TRANSLATION_SESSION_PATH = local_data_paths.TRANSLATION_SESSION_PATH
_REAL_TRANSLATION_DOCUMENTS_DIR = local_data_paths.TRANSLATION_DOCUMENTS_DIR
_REAL_VIDEO_SUBMISSION_STATE_DIR = local_data_paths.VIDEO_SUBMISSION_STATE_DIR
_REAL_VIDEO_SUBMISSION_SESSION_PATH = local_data_paths.VIDEO_SUBMISSION_SESSION_PATH
_REAL_COMPONENTS_DIR = local_data_paths.COMPONENTS_DIR
_REAL_PERSISTENT_TREES = (
    local_data_paths.DICTIONARIES_DIR,
    local_data_paths.TERM_PRESETS_DIR,
    _REAL_TRANSLATION_STATE_DIR,
    _REAL_VIDEO_SUBMISSION_STATE_DIR,
)
_COMPONENTS_TMP_DIR = _PROCESS_TEST_ROOT / "components"
local_data_paths.COMPONENTS_DIR = _COMPONENTS_TMP_DIR
local_data_paths.UI_SETTINGS_PATH = _PROCESS_TEST_ROOT / "ui_settings.json"
local_data_paths.TERM_PRESETS_DIR = _PROCESS_TEST_ROOT / "term_presets"
local_data_paths.TERM_PRESETS_INDEX_PATH = local_data_paths.TERM_PRESETS_DIR / "index.json"
local_data_paths.COMPONENT_DOWNLOADS_DIR = _COMPONENTS_TMP_DIR / "downloads"
local_data_paths.COMPONENT_PACKAGES_DIR = _COMPONENTS_TMP_DIR / "packages"
local_data_paths.COMPONENT_ACTIVE_DIR = _COMPONENTS_TMP_DIR / "active"
local_data_paths.COMPONENT_STATE_DIR = _COMPONENTS_TMP_DIR / "state"
local_data_paths.DICTIONARIES_DIR = _PROCESS_TEST_ROOT / "dictionaries"
# 投稿草稿与 B 站凭据同样按值被 BiliDraftStore / BiliCredentialStore 解析；
# 不重定向的话跑测试会往开发者自己的 local_data/bili_upload/ 里写草稿和 Cookie。
local_data_paths.BILI_UPLOAD_STATE_DIR = _PROCESS_TEST_ROOT / "bili_upload"
local_data_paths.BILI_DRAFTS_PATH = (
    local_data_paths.BILI_UPLOAD_STATE_DIR / "bili_drafts.json"
)
local_data_paths.ONLINE_VIDEO_STATE_DIR = _PROCESS_TEST_ROOT / "online_video"
local_data_paths.ONLINE_VIDEO_TASKS_PATH = local_data_paths.ONLINE_VIDEO_STATE_DIR / "tasks.json"
local_data_paths.ONLINE_VIDEO_PARTIALS_PATH = local_data_paths.ONLINE_VIDEO_STATE_DIR / "partials.json"
local_data_paths.ONLINE_VIDEO_COOKIES_PATH = local_data_paths.ONLINE_VIDEO_STATE_DIR / "cookies.txt"
local_data_paths.ONLINE_VIDEO_COOKIES_METADATA_PATH = (
    local_data_paths.ONLINE_VIDEO_STATE_DIR / "cookies.meta.json"
)
local_data_paths.TRANSLATION_STATE_DIR = _PROCESS_TEST_ROOT / "translation"
local_data_paths.TRANSLATION_SESSION_PATH = (
    local_data_paths.TRANSLATION_STATE_DIR / "session.json"
)
local_data_paths.TRANSLATION_DOCUMENTS_DIR = (
    local_data_paths.TRANSLATION_STATE_DIR / "documents"
)
local_data_paths.VIDEO_SUBMISSION_STATE_DIR = _PROCESS_TEST_ROOT / "video_submission"
local_data_paths.VIDEO_SUBMISSION_SESSION_PATH = (
    local_data_paths.VIDEO_SUBMISSION_STATE_DIR / "video_submission_session.json"
)
local_data_paths.WINUI_SUBMISSION_SESSION_PATH = (
    local_data_paths.VIDEO_SUBMISSION_STATE_DIR / "winui_submission_session.json"
)

from subforge_app import user_settings as _user_settings

# Fixture-level monkeypatches are undone before pytest-qt finishes flushing
# queued events. Keep the safe identity as this process's default so a delayed
# callback cannot fall back to the developer's real registry namespace.
_user_settings._QSETTINGS_ORG = TEST_QSETTINGS_ORG
_user_settings._QSETTINGS_APP = TEST_USER_SETTINGS_APP

_original_user_settings_init = _user_settings.UserSettingsStore.__init__
_original_os_replace = os.replace
_original_qsettings_sync = QSettings.sync
_USER_SNAPSHOT_RESTORE_ACTIVE = False


def _protected_user_settings_error(operation: str, detail: str) -> AssertionError:
    return AssertionError(
        "Test attempted to write protected user settings: "
        f"operation={operation} pid={os.getpid()} "
        f"thread={threading.current_thread().name} detail={detail}\n"
        "origin stack:\n"
        + "".join(traceback.format_stack()[:-1])
    )


def _is_user_settings_write_candidate(path) -> bool:
    try:
        normalized = os.path.normcase(os.path.abspath(os.fspath(path)))
    except TypeError:
        return False
    real = os.path.normcase(os.path.abspath(os.fspath(_REAL_UI_SETTINGS_PATH)))
    if normalized == real:
        return True
    candidate = Path(normalized)
    target = Path(real)
    return candidate.parent == target.parent and (
        candidate.name.startswith(f".{target.name}.")
        or candidate.name.startswith(f"{target.stem}.before_")
    )


def _is_protected_persistent_path(path) -> bool:
    """Return whether a write targets a real persistent user-data tree."""
    try:
        candidate = Path(os.path.normcase(os.path.abspath(os.fspath(path))))
    except (TypeError, ValueError, OSError):
        return False
    roots = (
        _REAL_TRANSLATION_STATE_DIR,
        _REAL_VIDEO_SUBMISSION_STATE_DIR,
    )
    for root in roots:
        try:
            normalized_root = Path(
                os.path.normcase(os.path.abspath(os.fspath(root)))
            )
            candidate.relative_to(normalized_root)
        except (ValueError, OSError):
            continue
        return True
    return False


def _guard_user_settings_file_writes(event, args):
    if event == "open":
        path, mode, flags = args
        writing = bool(
            isinstance(mode, str) and any(flag in mode for flag in "wax+")
        ) or bool(
            isinstance(flags, int)
            and flags
            & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        )
        if (
            writing
            and _is_user_settings_write_candidate(path)
            and not _USER_SNAPSHOT_RESTORE_ACTIVE
        ):
            raise _protected_user_settings_error(
                "open", f"path={path!r} mode={mode!r} flags={flags!r}"
            )
        if (
            writing
            and _is_protected_persistent_path(path)
            and not _USER_SNAPSHOT_RESTORE_ACTIVE
        ):
            raise AssertionError(
                "Test attempted to write a protected translation/video session: "
                f"pid={os.getpid()} thread={threading.current_thread().name} "
                f"path={path!r}\norigin stack:\n"
                + "".join(traceback.format_stack()[:-1])
            )
    elif (
        event == "os.rename"
    ):
        if _is_user_settings_write_candidate(args[1]) and not _USER_SNAPSHOT_RESTORE_ACTIVE:
            raise _protected_user_settings_error(
                "rename", f"source={args[0]!r} destination={args[1]!r}"
            )
        if (
            (_is_protected_persistent_path(args[1]) or _is_protected_persistent_path(args[0]))
            and not _USER_SNAPSHOT_RESTORE_ACTIVE
        ):
            raise AssertionError(
                "Test attempted to rename protected translation/video session data: "
                f"source={args[0]!r} destination={args[1]!r}\norigin stack:\n"
                + "".join(traceback.format_stack()[:-1])
            )
    elif event in {"os.remove", "os.rmdir", "os.mkdir"}:
        path = args[0]
        if _is_protected_persistent_path(path) and not _USER_SNAPSHOT_RESTORE_ACTIVE:
            raise AssertionError(
                "Test attempted to change protected translation/video session tree: "
                f"event={event} path={path!r}\norigin stack:\n"
                + "".join(traceback.format_stack()[:-1])
            )


sys.addaudithook(_guard_user_settings_file_writes)


def _guard_real_component_access(event, args):
    """Never enumerate or read installed user components, including for hashes.

    Tests exercise installation and integrity checks with synthetic tmp_path
    packages. A missed path redirection must fail before touching real payloads.
    """
    if event not in {
        "open", "os.listdir", "os.scandir", "os.walk",
        "os.mkdir", "os.rmdir", "os.remove", "os.rename",
    } or not args:
        return
    for path in args[:2] if event == "os.rename" else args[:1]:
        try:
            candidate = Path(os.path.normcase(os.path.abspath(os.fsdecode(path))))
            root = Path(os.path.normcase(os.path.abspath(os.fspath(_REAL_COMPONENTS_DIR))))
            candidate.relative_to(root)
        except (TypeError, ValueError, OSError):
            continue
        raise AssertionError(
            "Test attempted to access real components: "
            f"event={event} path={candidate}\norigin stack:\n"
            + "".join(traceback.format_stack()[:-1])
        )


sys.addaudithook(_guard_real_component_access)


def _guard_user_settings_init(self, legacy_path=None, online_video_legacy_path=None):
    organization = _user_settings._QSETTINGS_ORG
    application = _user_settings._QSETTINGS_APP
    if organization == "SubForge" and application == "UserSettings":
        raise _protected_user_settings_error(
            "UserSettingsStore.__init__",
            f"organization={organization!r} application={application!r}",
        )
    effective_legacy_path = legacy_path or _user_settings._LEGACY_SETTINGS_PATH
    if effective_legacy_path == _REAL_UI_SETTINGS_PATH:
        raise _protected_user_settings_error(
            "UserSettingsStore.__init__", f"legacy_path={effective_legacy_path!s}"
        )
    _original_user_settings_init(self, legacy_path, online_video_legacy_path)


_user_settings.UserSettingsStore.__init__ = _guard_user_settings_init


def _guard_os_replace(source, destination):
    if _is_user_settings_write_candidate(destination):
        raise _protected_user_settings_error(
            "os.replace", f"source={source!r} destination={destination!r}"
        )
    return _original_os_replace(source, destination)


os.replace = _guard_os_replace


def _guard_qsettings_sync(self):
    organization = self.organizationName()
    application = self.applicationName()
    if organization == "SubForge" and application == "UserSettings":
        raise _protected_user_settings_error(
            "QSettings.sync",
            f"organization={organization!r} application={application!r}",
        )
    return _original_qsettings_sync(self)


QSettings.sync = _guard_qsettings_sync

from subforge_app.local_data_paths import (
    API_CONFIG_PATH,
    LEGACY_GLOSSARY_PATH,
    LEGACY_ONLINE_VIDEO_SETTINGS_PATH,
    LEGACY_PROPER_NOUNS_PATH,
    TERMS_PATH,
)

_ONLINE_VIDEO_STATE_DIR = Path(_PROJECT_ROOT) / "state" / "online_video"

_USER_DATA_PATHS = (
    API_CONFIG_PATH,
    LEGACY_GLOSSARY_PATH,
    LEGACY_PROPER_NOUNS_PATH,
    TERMS_PATH,
    _REAL_UI_SETTINGS_PATH,
    _REAL_TRANSLATION_SESSION_PATH,
    _REAL_VIDEO_SUBMISSION_SESSION_PATH,
    LEGACY_ONLINE_VIDEO_SETTINGS_PATH,
    # The developer's real YouTube session lives here. isolated_persistent_storage
    # redirects every writer below, but these stay in the snapshot as a last
    # resort: a session that loses the redirection must not lose the cookies.
    _ONLINE_VIDEO_STATE_DIR / "cookies.txt",
    _ONLINE_VIDEO_STATE_DIR / "cookies.meta.json",
    _ONLINE_VIDEO_STATE_DIR / "partials.json",
    # Current managed state lives under local_data; retain snapshots for both
    # locations so a missed redirection cannot change real cookies or tasks.
    _REAL_ONLINE_VIDEO_TASKS_PATH,
    _REAL_ONLINE_VIDEO_STATE_DIR / "cookies.txt",
    _REAL_ONLINE_VIDEO_STATE_DIR / "cookies.meta.json",
    _REAL_ONLINE_VIDEO_STATE_DIR / "partials.json",
)
_USER_DATA_SNAPSHOTS: dict[Path, bytes | None] = {}


class _ComponentSettingsPageStub(QWidget):
    """Keep unrelated MainWindow tests from starting component background work."""

    component_installed = Signal(str)
    component_update_settings_changed = Signal(dict)

    def __init__(self, _main_window, *, parent=None, **_kwargs):
        super().__init__(parent)

    # 真页面是分块建的（`ComponentsSettingsPage.BUILD_CHUNKS`），`SettingsPage`
    # 会逐块调这两个方法。桩不建任何东西，但接口得对得上，否则连页都建不出来。
    def build_chunk(self, _key: str) -> None:
        pass

    def finish_build(self) -> None:
        pass

    def apply_component_update_settings(self, _section) -> None:
        pass

    def maybe_schedule_auto_check(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


def pytest_sessionstart(session):
    """Snapshot user-owned files in case a delayed GUI cleanup escapes isolation."""
    if hasattr(session.config, "workerinput"):
        return
    _USER_DATA_SNAPSHOTS.update({
        path: path.read_bytes() if path.exists() else None
        for path in _USER_DATA_PATHS
    })


def pytest_sessionfinish(session, exitstatus):
    """Restore user-owned files byte-for-byte only when a test changed them."""
    global _USER_SNAPSHOT_RESTORE_ACTIVE
    QSettings(TEST_QSETTINGS_ORG, TEST_USER_SETTINGS_APP).clear()
    QSettings(TEST_QSETTINGS_ORG, TEST_MAIN_WINDOW_APP).clear()
    if hasattr(session.config, "workerinput"):
        return
    _USER_SNAPSHOT_RESTORE_ACTIVE = True
    try:
        for path, original in _USER_DATA_SNAPSHOTS.items():
            current = path.read_bytes() if path.exists() else None
            if current == original:
                continue
            if original is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(original)
    finally:
        _USER_SNAPSHOT_RESTORE_ACTIVE = False


def _recursive_path_signature(root: Path) -> dict[Path, object]:
    """Return metadata for a real persistence tree without reading its contents."""
    signature: dict[Path, object] = {}
    pending = [root]
    while pending:
        path = pending.pop()
        try:
            stat = path.lstat()
        except OSError as error:
            signature[path] = ("error", type(error).__name__)
            continue
        if path.is_symlink():
            signature[path] = ("symlink", stat.st_size, stat.st_mtime_ns)
            continue
        if path.is_dir():
            signature[path] = ("directory", stat.st_mtime_ns)
            try:
                pending.extend(path.iterdir())
            except OSError as error:
                signature[path] = ("directory-error", stat.st_mtime_ns, type(error).__name__)
            continue
        signature[path] = ("file", stat.st_size, stat.st_mtime_ns)
    return signature


def _user_data_signature() -> dict[Path, object]:
    """Fingerprint user state; installed components are guarded without scanning."""
    signature: dict[Path, object] = {}
    for path in _USER_DATA_PATHS:
        try:
            stat = path.stat()
        except OSError:
            signature[path] = None
        else:
            signature[path] = (stat.st_size, stat.st_mtime_ns)
    for root in _REAL_PERSISTENT_TREES:
        if root.exists() or root.is_symlink():
            signature.update(_recursive_path_signature(root))
        else:
            signature[root] = None
    return signature


def escaped_user_files(before: dict, after: dict) -> list:
    """两次指纹之间发生变化的真实用户文件（排序后的路径字符串）。"""
    return sorted(
        str(path)
        for path in before.keys() | after.keys()
        if before.get(path) != after.get(path)
    )


_WAIT_METHODS = frozenset({"waitSignal", "waitUntil", "waitExposed"})
_THEME_SWITCH_CALLS = frozenset(
    {
        "apply_fluent_theme",
        "set_fluent_theme",
        "setTheme",
        "setThemeColor",
        "_toggle_theme",
    }
)
_SUBPROCESS_CALLS = frozenset(
    {"Popen", "run", "call", "check_call", "check_output"}
)
_COLLECTED_MARKER_NAMES: set[str] = set()


def _dotted_name(node: ast.AST) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _function_risks(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[set[str], set[str]]:
    risks: set[str] = set()
    calls: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            dotted = _dotted_name(child.func)
            name = dotted.rsplit(".", 1)[-1]
            calls.add(name)
            if name in _WAIT_METHODS:
                risks.add(name)
            if name in _THEME_SWITCH_CALLS:
                risks.add(f"theme:{name}")
            if dotted.startswith("subprocess.") and name in _SUBPROCESS_CALLS:
                risks.add(f"subprocess:{name}")
            if name in {"QThread", "Thread"} or dotted.startswith("QThreadPool."):
                risks.add("qt-thread")
        elif isinstance(child, ast.Attribute):
            dotted = _dotted_name(child)
            if dotted.startswith("subprocess.") and child.attr in _SUBPROCESS_CALLS:
                risks.add(f"subprocess:{child.attr}")
        elif isinstance(child, ast.ClassDef):
            if any(_dotted_name(base).endswith("QThread") for base in child.bases):
                risks.add("qt-thread")
    return risks, calls


def scan_test_lane_candidates(tests_dir: Path | None = None) -> dict[tuple[Path, str], set[str]]:
    """AST-scan every test and return timing/global-state candidates by test identity."""
    tests_dir = tests_dir or Path(__file__).resolve().parent
    candidates: dict[tuple[Path, str], set[str]] = {}
    for path in sorted(tests_dir.glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        functions: dict[str, tuple[set[str], set[str]]] = {}
        tests: list[tuple[str, str]] = []
        for top_level in tree.body:
            if isinstance(top_level, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions[top_level.name] = _function_risks(top_level)
                if top_level.name.startswith("test_"):
                    tests.append((top_level.name, top_level.name))
            elif isinstance(top_level, ast.ClassDef):
                for member in top_level.body:
                    if not isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    key = f"{top_level.name}.{member.name}"
                    functions[key] = _function_risks(member)
                    if member.name.startswith("test_"):
                        tests.append((key, f"{top_level.name}::{member.name}"))

        changed = True
        while changed:
            changed = False
            for key, (risks, calls) in functions.items():
                inherited = set().union(
                    *(functions[called][0] for called in calls if called in functions)
                ) if any(called in functions for called in calls) else set()
                if not inherited <= risks:
                    risks.update(inherited)
                    changed = True

        resolved = path.resolve()
        for key, qualified_name in tests:
            risks = functions[key][0]
            if risks:
                candidates[(resolved, qualified_name)] = set(risks)
    return candidates


def serial_marker_offenders(items, candidates=None) -> list[str]:
    """Link AST candidates to pytest's final inherited marker metadata."""
    candidates = candidates or scan_test_lane_candidates()
    offenders: list[str] = []
    for item in items:
        original_name = getattr(item, "originalname", None) or item.name.split("[", 1)[0]
        cls = getattr(item, "cls", None)
        qualified_name = f"{cls.__name__}::{original_name}" if cls else original_name
        risks = candidates.get((Path(str(item.path)).resolve(), qualified_name))
        if risks and not any(item.iter_markers(name="serial")):
            offenders.append(f"{item.nodeid}: {', '.join(sorted(risks))}")
    return offenders


def _declared_marker_names(config) -> set[str]:
    parser = configparser.ConfigParser()
    parser.read(Path(config.inipath), encoding="utf-8")
    return {
        declaration.split(":", 1)[0].strip()
        for declaration in parser.get("pytest", "markers").splitlines()
        if declaration.strip()
    }


def _is_full_test_collection(config) -> bool:
    tests_dir = Path(__file__).resolve().parent
    return len(config.args) == 1 and Path(config.args[0]).resolve() == tests_dir


def unused_declared_markers(config, items) -> list[str]:
    used = {marker.name for item in items for marker in item.iter_markers()}
    return sorted(_declared_marker_names(config) - used)


def pytest_collection_modifyitems(config, items):
    _COLLECTED_MARKER_NAMES.clear()
    _COLLECTED_MARKER_NAMES.update(
        marker.name for item in items for marker in item.iter_markers()
    )
    if _is_full_test_collection(config):
        unused = unused_declared_markers(config, items)
        if unused:
            raise pytest.UsageError(
                "pytest.ini declares markers unused by the full collection: "
                + ", ".join(unused)
            )
    offenders = serial_marker_offenders(items)
    if offenders:
        raise pytest.UsageError(
            "AST lane guard found tests requiring the final serial marker:\n  "
            + "\n  ".join(offenders)
        )


@pytest.fixture(autouse=True)
def assert_user_files_untouched():
    """用例结束时校验真实用户文件没被动过，逃逸当场定位到具体用例。

    `pytest_sessionfinish` 的快照还原是最后一道兜底，它能救回文件，却既报不出
    肇事者、也覆盖不到快照之外的路径——历史上确实抓到过一次
    `ui_settings.json` 被某条更早用例遗留的延迟写入者改掉（后台 QThread 或
    排队中的 Qt 事件），而在单文件重跑里不复现。把只读探针固化成常驻断言之后，
    下一次逃逸会直接让那条用例转红，而不是被静默还原掉。

    比对的是 (size, mtime_ns) 而不是内容：`_USER_DATA_PATHS` 里包含开发者真实的
    YouTube cookies，每条用例读两遍内容既慢又没必要。
    """
    before = _user_data_signature()
    yield
    escaped = escaped_user_files(before, _user_data_signature())
    assert not escaped, (
        "测试写到了真实用户文件（隔离逃逸）：\n  " + "\n  ".join(escaped)
    )


@contextlib.contextmanager
def pristine_logging_state():
    """还原全局 logger 状态，别让「谁先 import main」决定后面用例捕获到什么。

    `main.py` 在**模块导入期**就调 `logging_setup.configure_logging()`：root 被
    调到 INFO、挂上一个 RotatingFileHandler，`gui` 这个 logger 被单独调到 DEBUG。
    三条用例（`test_all.py` 与 `test_single_instance.py`）是在函数体里才
    `import main`，于是哪个 worker 先跑到哪一条，那个进程的 logger 配置就在那一刻
    永久变一次——与 caplog 用例叠加时，「捕获到几条记录」成了执行顺序的函数。

    只还原级别与本项目自己加的处理器，不整体替换 `root.handlers`：pytest 的日志
    捕获处理器是按 setup/call/teardown 阶段挂上来的，整表还原会把它摘掉。
    """
    root = logging.getLogger()
    saved_root_level = root.level
    saved_prefix_levels = {
        name: logging.getLogger(name).level
        for name in logging_setup.DEBUG_LOG_PREFIXES
    }
    saved_handlers = root.handlers[:]
    try:
        yield
    finally:
        root.setLevel(saved_root_level)
        for name, level in saved_prefix_levels.items():
            logging.getLogger(name).setLevel(level)
        # configure_logging() removes any stdout StreamHandler before installing
        # its own. If such a handler existed before the test, merely deleting the
        # newly-created handlers would still leave the process in a different
        # state and make later caplog behaviour import-order dependent.
        for handler in saved_handlers:
            if handler not in root.handlers:
                root.addHandler(handler)
        for handler in root.handlers[:]:
            if any(handler is kept for kept in saved_handlers):
                continue
            is_own = getattr(handler, "_subforge_debug_file", False) or (
                isinstance(handler, logging.StreamHandler)
                and getattr(handler, "stream", None) is sys.stdout
            )
            if is_own:
                root.removeHandler(handler)
                handler.close()


@pytest.fixture(autouse=True)
def pristine_logging_levels():
    """把 `pristine_logging_state()` 挂成每条用例都生效的护栏。"""
    with pristine_logging_state():
        yield


@pytest.fixture(autouse=True)
def isolated_persistent_storage(monkeypatch, request, tmp_path):
    """Keep GUI close handlers and config loaders away from user data."""
    from gui.main_window import MainWindow
    isolated_windows = []
    window_init = MainWindow.__init__
    def register_window(window, *args, **kwargs):
        window_init(window, *args, **kwargs)
        isolated_windows.append(weakref.ref(window))
    monkeypatch.setattr(MainWindow, "__init__", register_window)
    api_config_path = tmp_path / "api_config.json"
    legacy_json_dir = tmp_path / "legacy_json"
    legacy_json_dir.mkdir()
    sandboxed_app_root = tmp_path / "app_root"
    sandboxed_app_root.mkdir()
    monkeypatch.setattr(
        local_data_paths,
        "ONLINE_VIDEO_TASKS_PATH",
        tmp_path / "online_video" / "tasks.json",
    )
    translation_state_dir = tmp_path / "translation"
    monkeypatch.setattr(local_data_paths, "TRANSLATION_STATE_DIR", translation_state_dir)
    monkeypatch.setattr(
        local_data_paths, "TRANSLATION_SESSION_PATH", translation_state_dir / "session.json"
    )
    monkeypatch.setattr(
        local_data_paths, "TRANSLATION_DOCUMENTS_DIR", translation_state_dir / "documents"
    )
    video_submission_dir = tmp_path / "video_submission"
    monkeypatch.setattr(
        local_data_paths, "VIDEO_SUBMISSION_STATE_DIR", video_submission_dir
    )
    monkeypatch.setattr(
        local_data_paths,
        "VIDEO_SUBMISSION_SESSION_PATH",
        video_submission_dir / "video_submission_session.json",
    )
    monkeypatch.setattr(
        local_data_paths,
        "WINUI_SUBMISSION_SESSION_PATH",
        video_submission_dir / "winui_submission_session.json",
    )

    monkeypatch.setattr("subforge_app.user_settings._QSETTINGS_ORG", TEST_QSETTINGS_ORG)
    monkeypatch.setattr("subforge_app.user_settings._QSETTINGS_APP", TEST_USER_SETTINGS_APP)
    monkeypatch.setattr("subforge_app.user_settings._LEGACY_SETTINGS_PATH", tmp_path / "ui_settings.json")
    monkeypatch.setattr(
        "subforge_app.user_settings._LEGACY_ONLINE_VIDEO_SETTINGS_PATH",
        legacy_json_dir / "online_video_settings.json",
    )
    monkeypatch.setattr("gui.main_window._QSETTINGS_ORG", TEST_QSETTINGS_ORG)
    monkeypatch.setattr("gui.main_window._QSETTINGS_APP", TEST_MAIN_WINDOW_APP)
    QSettings(TEST_QSETTINGS_ORG, TEST_USER_SETTINGS_APP).clear()
    QSettings(TEST_QSETTINGS_ORG, TEST_MAIN_WINDOW_APP).clear()
    # 上面这两行绕过 UserSettingsStore 直接清了注册表，`load()` 的进程内缓存对此
    # 一无所知。不清掉的话，下一条用例的第一次 load() 会读到上一条用例的设置。
    from subforge_app.user_settings import clear_user_settings_cache

    clear_user_settings_cache()
    monkeypatch.setattr("core.llm.types._DEFAULT_CONFIG_PATH", str(api_config_path))
    monkeypatch.setattr("core.terms.storage._DEFAULT_TERMS_PATH", tmp_path / "terms.json")
    monkeypatch.setattr("core.terms.presets._DEFAULT_TERMS_PATH", tmp_path / "terms.json")
    monkeypatch.setattr("core.terms.presets._DEFAULT_PRESETS_DIR", tmp_path / "term_presets")
    monkeypatch.setattr("core.terms.presets._DEFAULT_INDEX_PATH", tmp_path / "term_presets" / "index.json")
    monkeypatch.setattr(
        "core.terms.storage._LEGACY_GLOSSARY_PATH",
        legacy_json_dir / "glossary.json",
    )
    monkeypatch.setattr(
        "core.terms.storage._LEGACY_PROPER_NOUNS_PATH",
        legacy_json_dir / "proper_nouns.json",
    )
    # The online-video page sweeps preserved .part sandboxes at construction.
    # Both halves must be redirected: the registry holds the state file, and
    # _known_temp_roots() reaches into the real ~/Downloads/LinguaForge, where a
    # sweep would delete a developer's own week-old suspended download.
    import media_source.partial_registry as partial_registry_module

    monkeypatch.setattr(
        partial_registry_module,
        "_default_app_root",
        lambda: sandboxed_app_root,
    )

    PartialDownloadRegistry = partial_registry_module.PartialDownloadRegistry
    monkeypatch.setattr(
        "gui.pages.online_video_page.PartialDownloadRegistry",
        lambda app_root=None: PartialDownloadRegistry(tmp_path),
    )
    monkeypatch.setattr(
        "gui.pages.online_video_page.OnlineVideoPage._known_temp_roots",
        staticmethod(lambda: []),
    )
    # OnlineVideoPage._app_root is the real project root (it is derived from
    # __file__), and _apply_services hands it to three more services on every
    # construction. Leaving them out puts the developer's real
    # state/online_video/cookies.txt inside the writable surface of any test that
    # builds a MainWindow, and points both ComponentResolvers at the real
    # local_data/components. Each wrapper ignores the app_root it is given: there
    # is exactly one legitimate root under test, and it is this sandbox.
    from media_source.auth.cookie_sentinel import CookieSentinel
    from media_source.auth.pot_manager import PotProviderManager
    from media_source.yt_dlp_runner import YtDlpRunner

    monkeypatch.setattr(
        "media_source.auth.auth_service.CookieSentinel",
        lambda app_root=None: CookieSentinel(app_root or sandboxed_app_root),
    )
    monkeypatch.setattr(
        "gui.pages.online_video_page.CookieSentinel",
        lambda app_root=None: CookieSentinel(sandboxed_app_root),
    )
    monkeypatch.setattr(
        "gui.pages.online_video_page.YtDlpRunner",
        lambda settings, app_root=None, **kwargs: YtDlpRunner(
            settings, sandboxed_app_root, **kwargs
        ),
    )
    monkeypatch.setattr(
        "gui.pages.online_video_page.PotProviderManager",
        lambda settings, app_root=None, **kwargs: PotProviderManager(
            settings, sandboxed_app_root, **kwargs
        ),
    )
    monkeypatch.setattr(
        "gui.pages.whisper_transcribe_page.YtDlpRunner",
        lambda settings, app_root=None, **kwargs: YtDlpRunner(
            settings, app_root or sandboxed_app_root, **kwargs
        ),
    )
    # WhisperTranscribePage 在 __init__ 里无条件清扫暂存目录，MainWindow 的每次
    # 构造都会走到。不重定向的话，跑一次测试就会 unlink 开发者机器上真实
    # %TEMP% 里形状匹配、owner 已死、超过 24 小时的 whisper_in_*.wav ——那是用户
    # 自己没跑完的转录暂存；并行 lane 里两个 worker 还会互删对方的测试文件。
    whisper_scratch = tmp_path / "whisper_scratch"
    whisper_scratch.mkdir()
    monkeypatch.setattr(
        "gui.pages.whisper_transcribe_page.scratch_root",
        lambda: whisper_scratch,
    )
    if request.node.get_closest_marker("real_components_page") is None:
        # Most MainWindow tests only need the tab and installation signal, not
        # native-path scans and QThreadPool work on every window construction.
        monkeypatch.setattr(
            "gui.pages.settings_page.ComponentsSettingsPage",
            _ComponentSettingsPageStub,
        )
    yield tmp_path
    # Close and publish queued flush completions while every path, QSettings
    # identity, and user-file guard still belongs to this test's sandbox.
    application = QCoreApplication.instance()
    if application is not None:
        windows = [ref() for ref in isolated_windows]
        windows = [window for window in windows if window is not None and not sip.isdeleted(window)]
        for window in windows:
            window.close()
        for _ in range(64):
            application.processEvents()
        if request.node.get_closest_marker("serial") is not None:
            import time
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                pending = [window for window in windows if not sip.isdeleted(window)
                           and (getattr(window, "_session_flush_pending", False)
                                or bool(getattr(getattr(getattr(window, "translation_controller", None), "_translation_session_manager", None), "busy", False)))]
                if not pending:
                    break
                application.processEvents()
                time.sleep(0.001)
        application.sendPostedEvents(None, QEvent.DeferredDelete)
        application.processEvents()
