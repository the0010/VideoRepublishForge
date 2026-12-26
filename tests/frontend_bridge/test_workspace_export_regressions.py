from pathlib import Path

import pytest

from subforge_app.application.decisions import DecisionRegistry
from subforge_app.application.workspace import DocumentWorkspace
from subforge_app.application.workspace_export import ExportService
from subforge_app.frontend_bridge.protocol import ProtocolError


def make_export(tmp_path, names=("movie.srt", "MOVIE.srt")):
    workspace = DocumentWorkspace()
    paths = []
    for i, name in enumerate(names):
        directory = tmp_path / str(i)
        directory.mkdir()
        path = directory / name
        path.write_text(f"1\n00:00:01,000 --> 00:00:02,000\ncontent-{i}\n", encoding="utf-8")
        paths.append(str(path))
    result = workspace.import_files({"paths": paths})
    ids = [entry["document_id"] for entry in result["imported"]]
    assert len(ids) == len(paths)
    decisions = DecisionRegistry()
    exporter = ExportService(workspace, decisions)
    out = tmp_path / "out"
    out.mkdir()
    payload = {"document_ids": ids, "mode": "original", "output_dir": str(out)}
    return exporter, decisions, payload, out


@pytest.mark.parametrize("names", [("movie.srt", "movie.srt"), ("movie.srt", "MOVIE.srt")])
def test_same_batch_reserves_windows_case_insensitive_names(tmp_path, names):
    exporter, _, payload, _ = make_export(tmp_path, names)
    result = exporter.export(payload)
    files = [Path(item["path"]) for item in result["files"]]
    assert len(files) == 2 and len({str(p).lower() for p in files}) == 2
    assert "content-0" in files[0].read_text(encoding="utf-8")
    assert "content-1" in files[1].read_text(encoding="utf-8")


@pytest.mark.parametrize("choice", ["overwrite", "rename"])
def test_existing_files_and_copies_are_never_reused_within_batch(tmp_path, choice):
    exporter, decisions, payload, out = make_export(tmp_path, ("movie.srt", "movie.srt"))
    original = out / "movie_原文.srt"
    copy = out / "movie_原文 - 副本（1）.srt"
    original.write_text("old original", encoding="utf-8")
    copy.write_text("old copy", encoding="utf-8")
    first = exporter.export(payload)
    decision = first["decision"]
    decisions.respond({**decision, "option": choice})
    result = exporter.export({**payload, "decision_id": decision["decision_id"]})
    files = [Path(item["path"]) for item in result["files"]]
    assert len(files) == 2 and len({str(p).lower() for p in files}) == 2
    assert "content-0" in files[0].read_text(encoding="utf-8")
    assert "content-1" in files[1].read_text(encoding="utf-8")
    assert copy.read_text(encoding="utf-8") == "old copy"
    if choice == "rename":
        assert original.read_text(encoding="utf-8") == "old original"


def test_partial_failure_does_not_release_a_planned_name(tmp_path, monkeypatch):
    exporter, _, payload, _ = make_export(tmp_path, ("movie.srt", "movie.srt"))
    original_write = exporter._write
    def fail_first(entry, mode, destination):
        if entry.document_id == payload["document_ids"][0]:
            raise OSError("synthetic failure")
        original_write(entry, mode, destination)
    monkeypatch.setattr(exporter, "_write", fail_first)
    result = exporter.export(payload)
    assert result["failed"][0]["document_id"] == payload["document_ids"][0]
    assert len(result["files"]) == 1
    assert "副本" in result["files"][0]["path"]
    assert "content-1" in Path(result["files"][0]["path"]).read_text(encoding="utf-8")


def test_new_conflict_cannot_use_an_earlier_overwrite_decision(tmp_path):
    exporter, decisions, payload, out = make_export(tmp_path, ("movie.srt", "movie.srt"))
    (out / "movie_原文.srt").write_text("old", encoding="utf-8")
    asked = exporter.export(payload)
    decision = asked["decision"]
    decisions.respond({**decision, "option": "overwrite"})
    (out / "movie_原文 - 副本（1）.srt").write_text("new conflict", encoding="utf-8")
    with pytest.raises(ProtocolError) as error:
        exporter.export({**payload, "decision_id": decision["decision_id"]})
    assert getattr(error.value, "code", "") == "decision_required"
    assert (out / "movie_原文.srt").read_text(encoding="utf-8") == "old"
    assert (out / "movie_原文 - 副本（1）.srt").read_text(encoding="utf-8") == "new conflict"
