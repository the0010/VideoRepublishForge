"""Isolation of the business smoke entry, including dirty and untracked sources."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.frontend_bridge import run_smoke
from tests.frontend_bridge.smoke_snapshot import _source_bytes, create_snapshot, require_snapshot, source_path_allowed


@pytest.mark.parametrize("path", [
    "subforge_app/application/production.py", "frontend/winui/NewPage.xaml.cs",
    "tests/frontend_bridge/test_new.py", ".gitignore", "resources/frontend_protocol/new.json",
    "media_sink/bili/credential.py", "subforge_app/bili_drafts.py",
    "gui/video_submission_session_persistence.py",
    "api_config.example.json", ".env.example",
])
def test_snapshot_includes_uncommitted_text_source_paths(path):
    assert source_path_allowed(path)


@pytest.mark.parametrize("path", [
    "local_data/config/api_config.json", "state/online_video/tasks.json", ".venv/a.py",
    "frontend/winui/bin/Output.json", "frontend/winui/New.dll", "resources/private.png",
    "api_config.json", "credential.json", "cookies.meta.json", "terms.json", ".env",
    "tests/../../private.py", "D:/private.py", "tools/payload.txt", "unknown/private.txt",
    "private.json", "notes.txt",
])
def test_snapshot_excludes_runtime_secrets_payloads_and_path_escape(path):
    assert not source_path_allowed(path)


def test_smoke_lanes_are_ordered_and_stop_at_first_failure(tmp_path):
    calls = []

    def runner(command, *, check, timeout):
        calls.append((command, check, timeout))
        return SimpleNamespace(returncode=7 if len(calls) == 2 else 0)

    assert run_smoke.run_stages(tmp_path, tmp_path, csharp=True, runner=runner) == 7
    assert [call[0][call[0].index("--_stage") + 1] for call in calls] == ["parallel", "serial"]
    assert all(not check and timeout == 300 for _, check, timeout in calls)
    assert [item["exit_code"] for item in json.loads((tmp_path / "results.json").read_text())] == [0, 7]


def test_smoke_watchdog_preserves_timeout_and_stops(tmp_path, capsys):
    def runner(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    assert run_smoke.run_stages(tmp_path, tmp_path, csharp=True, runner=runner) == 124
    assert "origin=lane-watchdog" in capsys.readouterr().err
    assert len(json.loads((tmp_path / "results.json").read_text())) == 1


def test_internal_stage_rejects_a_non_snapshot_directory(tmp_path):
    with pytest.raises(FileNotFoundError):
        require_snapshot(tmp_path)


def test_text_extension_does_not_allow_a_binary_payload(tmp_path):
    (tmp_path / "main.py").write_bytes(b"binary\0payload")
    with pytest.raises(ValueError, match="Binary content"):
        _source_bytes(tmp_path, "main.py")


@pytest.mark.serial
def test_git_snapshot_preserves_dirty_untracked_and_deleted_files_without_user_data(tmp_path):
    source, target = tmp_path / "source", tmp_path / "snapshot"
    # Clone only existing immutable Git objects. No commit, stage or reset is
    # performed in the user's checkout, and this fixture creates no commits.
    subprocess.check_output([
        "git", "clone", "--local", "--shared", "--no-hardlinks", "--no-checkout",
        str(run_smoke.ROOT), str(source),
    ], stderr=subprocess.PIPE)

    def git(*args):
        return subprocess.check_output(["git", "-C", str(source), *args], stderr=subprocess.PIPE)

    git("read-tree", "HEAD")
    (source / ".gitignore").write_text("local_data/\n.venv/\n", encoding="utf-8")
    (source / "main.py").write_text("edited = True\n", encoding="utf-8")
    (source / "tests").mkdir()
    (source / "tests/untracked.py").write_text("new = True\n", encoding="utf-8")
    (source / "local_data").mkdir()
    (source / "local_data/private.json").write_text('{"secret":"never-copy"}', encoding="utf-8")
    (source / "api_config.json").write_text('{"api_key":"never-copy"}', encoding="utf-8")
    before = git("status", "--porcelain=v1", "-z")
    marker = create_snapshot(source, target, python=Path(sys.executable))
    assert (target / "main.py").read_text() == "edited = True\n"
    assert (target / "tests/untracked.py").is_file()
    assert not (target / "README.md").exists()
    assert not (target / "local_data").exists()
    assert not (target / "api_config.json").exists()
    assert marker["deleted"] > 0
    assert require_snapshot(target)["source"] == str(source.resolve())
    assert git("status", "--porcelain=v1", "-z") == before
