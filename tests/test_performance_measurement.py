from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess

import pytest


_MODULE_PATH = Path(__file__).parent / "performance" / "measure_desktop.py"
_ORIGINAL_POPEN = subprocess.Popen
_SPEC = importlib.util.spec_from_file_location("linguaforge_measure_desktop", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
measure_desktop = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(measure_desktop)


def test_source_snapshot_copies_only_utf8_text_and_excludes_local_data(tmp_path: Path) -> None:
    root = tmp_path / "source"
    destination = tmp_path / "snapshot"
    (root / "gui").mkdir(parents=True)
    (root / "resources" / "hunspell").mkdir(parents=True)
    (root / "local_data").mkdir()
    (root / "other").mkdir()
    (root / "main.py").write_text("main = True\n", encoding="utf-8")
    (root / "gui" / "view.py").write_text("view = True\n", encoding="utf-8")
    (root / "gui" / "theme.qss").write_text("QWidget { color: #fff; }\n", encoding="utf-8")
    (root / "gui" / "binary.exe").write_bytes(b"MZ\x00binary")
    (root / "resources" / "hunspell" / "en_US.dic").write_text("1\nexample\n", encoding="utf-8")
    (root / "resources" / "hunspell" / "en_US.aff").write_text("SET UTF-8\n", encoding="utf-8")
    (root / "local_data" / "api_config.json").write_text('{"api_key":"secret"}\n', encoding="utf-8")
    (root / "other" / "not_copied.py").write_text("outside = True\n", encoding="utf-8")

    copied = measure_desktop.copy_source_snapshot(
        root,
        destination,
        [
            "main.py",
            "gui/view.py",
            "gui/theme.qss",
            "gui/binary.exe",
            "resources/hunspell/en_US.dic",
            "resources/hunspell/en_US.aff",
            "local_data/api_config.json",
            "other/not_copied.py",
        ],
    )

    assert set(copied) == {
        "main.py",
        "gui/view.py",
        "gui/theme.qss",
        "resources/hunspell/en_US.dic",
        "resources/hunspell/en_US.aff",
    }
    assert (destination / "gui" / "view.py").is_file()
    assert (destination / "resources" / "hunspell" / "en_US.dic").is_file()
    assert not (destination / "gui" / "binary.exe").exists()
    assert not (destination / "local_data").exists()
    assert not (destination / "other").exists()


def test_source_snapshot_rejects_paths_that_escape_the_repository(tmp_path: Path) -> None:
    root = tmp_path / "source"
    destination = tmp_path / "snapshot"
    root.mkdir()
    (tmp_path / "outside.py").write_text("outside = True\n", encoding="utf-8")

    with pytest.raises(measure_desktop.SourceCopyError, match="source_path_escape"):
        measure_desktop.copy_source_snapshot(root, destination, ["../outside.py"])


def test_source_snapshot_rejects_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "source"
    destination = tmp_path / "snapshot"
    (root / "gui").mkdir(parents=True)
    outside = tmp_path / "outside.py"
    outside.write_text("outside = True\n", encoding="utf-8")
    link = root / "gui" / "linked.py"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable on this Windows host")

    with pytest.raises(measure_desktop.SourceCopyError, match="source_symlink"):
        measure_desktop.copy_source_snapshot(root, destination, ["gui/linked.py"])


def test_source_snapshot_rejects_nul_payloads(tmp_path: Path) -> None:
    root = tmp_path / "source"
    destination = tmp_path / "snapshot"
    (root / "gui").mkdir(parents=True)
    (root / "gui" / "nul.py").write_bytes(b"code\x00payload")
    with pytest.raises(measure_desktop.SourceCopyError, match="source_binary_nul"):
        measure_desktop.copy_source_snapshot(root, destination, ["gui/nul.py"])


def test_source_snapshot_rejects_non_utf8_payloads(tmp_path: Path) -> None:
    root = tmp_path / "source"
    destination = tmp_path / "snapshot"
    (root / "gui").mkdir(parents=True)
    (root / "gui" / "encoding.py").write_bytes(b"\xff\xfe\x80")
    with pytest.raises(measure_desktop.SourceCopyError, match="source_not_utf8"):
        measure_desktop.copy_source_snapshot(root, destination, ["gui/encoding.py"])


def test_measurement_statistics_use_interpolated_p95_and_raw_repeat_count() -> None:
    assert measure_desktop.summarize_samples([1, 2, 3, 4, 5]) == {
        "median": 3.0,
        "p95": 4.8,
        "max": 5.0,
        "repeat": 5,
    }
    assert measure_desktop.summarize_samples([]) == {
        "median": None,
        "p95": None,
        "max": None,
        "repeat": 0,
    }
    assert measure_desktop._percentile([10, 20, 30], 0) == 10
    assert measure_desktop._percentile([10, 20, 30], 1) == 30


def test_settings_namespace_is_unique_per_child_identity() -> None:
    first = measure_desktop.qsettings_identity(1234)
    second = measure_desktop.qsettings_identity(1234)
    assert first != second
    assert all("Perf-1234-" in part for part in first)


@pytest.mark.serial
def test_measurement_import_preserves_subprocess_popen_class() -> None:
    assert subprocess.Popen is _ORIGINAL_POPEN
    assert isinstance(subprocess.Popen, type)


@pytest.mark.serial
def test_external_io_block_keeps_popen_as_a_class() -> None:
    originals = measure_desktop._block_external_io()
    try:
        assert originals["popen_class"] is _ORIGINAL_POPEN
        assert subprocess.Popen is _ORIGINAL_POPEN
        assert isinstance(subprocess.Popen, type)
    finally:
        socket.socket.connect = originals["socket_connect"]
        socket.socket.connect_ex = originals["socket_connect_ex"]
        socket.create_connection = originals["create_connection"]
        for name, original in originals["subprocess"].items():
            setattr(subprocess, name, original)


@pytest.mark.serial
def test_measurement_timeout_is_reported_as_failure(monkeypatch, tmp_path: Path) -> None:
    args = argparse.Namespace(
        scenario="S0",
        repeat=1,
        diagnostics="on",
        output=tmp_path / "timeout.json",
    )
    monkeypatch.setattr(measure_desktop, "_performance_dir", lambda: tmp_path)

    def timeout_launch(**kwargs):
        raise subprocess.TimeoutExpired("synthetic-measurement", 240)

    monkeypatch.setattr(measure_desktop, "_launch_one", timeout_launch)

    assert measure_desktop.run_parent(args) == 1
    report = json.loads(args.output.read_text(encoding="utf-8"))
    assert len(report["raw_runs"]) == 1
    assert report["raw_runs"][0]["failure"] == "child_timeout"
    assert report["raw_runs"][0]["status"] == "failed"
    assert report["raw_runs"][0]["warmup"] is True
    assert report["statistics"]["S0"] == {}
