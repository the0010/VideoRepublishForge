from __future__ import annotations

import sys

import pytest

from subforge_app.frontend_launch import dispatch_frontend, parse_frontend_arguments
from subforge_app.local_data_paths import (
    LOCAL_DATA_DIR, frontend_winui_build_paths, frontend_winui_development_executable,
)


def test_explicit_qt_preserves_qt_arguments(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["main.py", "--frontend", "qt", "-style", "Fusion"])
    assert dispatch_frontend(sys.argv[1:]) is None
    assert sys.argv == ["main.py", "-style", "Fusion"]


@pytest.mark.parametrize("arguments", [
    ["--frontend", "invalid"], ["--frontend", "qt", "--synthetic"], ["--frontend", "qt", "--winui-executable", "x.exe"],
    ["--frontend", "winui", "--synthetic", "--unknown"], ["--frontend", "winui", "--unknown"],
])
def test_invalid_winui_launch_arguments_are_rejected(arguments):
    with pytest.raises(SystemExit) as error:
        parse_frontend_arguments(arguments)
    assert error.value.code == 2


def test_winui_selector_dispatches_before_gui_imports(monkeypatch):
    import subforge_app.frontend_bridge.host_process as host
    calls = []
    monkeypatch.setattr(host, "run_synthetic_host", lambda **kwargs: calls.append(kwargs) or 7)
    assert dispatch_frontend(["--frontend", "winui", "--synthetic"]) == 7
    assert calls == [{"executable": None}]


def test_winui_without_synthetic_dispatches_to_the_production_host(monkeypatch):
    import subforge_app.frontend_bridge.host_process as host
    calls = []
    monkeypatch.setattr(host, "run_production_host", lambda **kwargs: calls.append(kwargs) or 5)
    monkeypatch.setattr(host, "run_synthetic_host", lambda **kwargs: pytest.fail("synthetic host must not run"))
    assert dispatch_frontend(["--frontend", "winui"]) == 5
    assert calls == [{"executable": None}]


def test_default_launch_selects_the_winui_production_host(monkeypatch):
    import subforge_app.frontend_bridge.host_process as host
    calls = []
    monkeypatch.setattr(host, "run_production_host", lambda **kwargs: calls.append(kwargs) or 5)
    assert dispatch_frontend([]) == 5
    assert calls == [{"executable": None}]


def test_qt_only_arguments_need_the_explicit_qt_frontend():
    with pytest.raises(SystemExit):
        parse_frontend_arguments(["-style", "Fusion"])
    assert parse_frontend_arguments(["--frontend", "qt", "-style", "Fusion"]).remaining == ["-style", "Fusion"]


def test_missing_executable_prints_build_instructions_and_exits_nonzero(monkeypatch, capsys, tmp_path):
    import subforge_app.frontend_bridge.host_process as host
    import subforge_app.local_data_paths as paths
    monkeypatch.setattr(paths, "find_frontend_winui_executable", lambda: None)
    assert host.run_production_host() == 2
    message = capsys.readouterr().err
    assert "build.ps1" in message and "main.py" in message
    assert host.run_production_host(executable=tmp_path / "missing.exe") == 2


def test_executable_candidates_prefer_release_then_self_contained():
    from subforge_app.local_data_paths import frontend_winui_executable_candidates
    candidates = frontend_winui_executable_candidates()
    assert candidates[0].parts[-4:-1] == ("Release", "net8.0-windows10.0.19041.0", "win-x64")
    assert [c.parent.name for c in candidates] == ["win-x64", "net8.0-windows10.0.19041.0"] * 2
    assert all(c.is_relative_to(LOCAL_DATA_DIR / "build" / "winui") for c in candidates)


def test_newest_build_wins_over_a_stale_leftover(tmp_path):
    import os
    from subforge_app.local_data_paths import find_frontend_winui_executable
    stale = tmp_path / "stale" / "x.exe"
    fresh = tmp_path / "fresh" / "x.exe"
    for path, stamp in ((stale, 1_000_000_000), (fresh, 2_000_000_000)):
        path.parent.mkdir()
        path.write_bytes(b"MZ")
        os.utime(path, (stamp, stamp))
    assert find_frontend_winui_executable((stale, fresh, tmp_path / "none.exe")) == fresh
    assert find_frontend_winui_executable((tmp_path / "none.exe",)) is None


def test_development_paths_stay_under_managed_root():
    for path in frontend_winui_build_paths().values():
        from pathlib import Path
        assert Path(path).is_relative_to(LOCAL_DATA_DIR)
    executable = frontend_winui_development_executable()
    assert executable.is_relative_to(LOCAL_DATA_DIR / "build" / "winui")
    assert "x64" in executable.parts
    assert executable.name == "VideoRepublishForge.Frontend.exe"
    with pytest.raises(ValueError):
        frontend_winui_development_executable("../../escape")
