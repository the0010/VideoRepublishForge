import pytest

from subforge_app.application import workspace as workspace_module
from subforge_app.application.workspace import DocumentWorkspace
from subforge_app.frontend_bridge.protocol import ProtocolError


def make_workspace(tmp_path, count=8, size=100):
    path = tmp_path / "paging.srt"
    path.write_text("\n\n".join(
        f"{i + 1}\n00:00:{i:02},000 --> 00:00:{i:02},900\n" + "字" * size
        for i in range(count)
    ) + "\n", encoding="utf-8")
    workspace = DocumentWorkspace()
    imported = workspace.import_files({"paths": [str(path)]})["imported"][0]
    return workspace, imported["document_id"]


def collect(workspace, document_id, mode="all"):
    offset = 0
    rows = []
    pages = []
    while True:
        page = workspace.rows({"document_id": document_id, "offset": offset, "limit": 200, "filter": mode})
        pages.append(page)
        rows.extend(page["rows"])
        assert page["next_offset"] == offset + len(page["rows"])
        if not page["has_more"]:
            return rows, pages
        assert page["next_offset"] > offset
        offset = page["next_offset"]


def test_short_pages_return_contiguous_cursor_and_end(tmp_path, monkeypatch):
    workspace, document_id = make_workspace(tmp_path)
    monkeypatch.setattr(workspace_module, "PAGE_BYTE_BUDGET", 1400)
    rows, pages = collect(workspace, document_id)
    assert len(pages) > 1
    assert [r["number"] for r in rows] == list(range(1, 9))
    assert pages[-1]["next_offset"] == pages[-1]["total"] == 8
    assert not pages[-1]["has_more"]


def test_cursor_counts_filtered_rows_not_original_positions(tmp_path, monkeypatch):
    workspace, document_id = make_workspace(tmp_path)
    initial = workspace.rows({"document_id": document_id})["rows"]
    for row in initial[::2]:
        workspace.edit({"document_id": document_id, "row_id": row["row_id"], "expected_revision": row["revision"], "value": "译文"})
    monkeypatch.setattr(workspace_module, "PAGE_BYTE_BUDGET", 1400)
    rows, pages = collect(workspace, document_id, "untranslated")
    assert [r["number"] for r in rows] == [2, 4, 6, 8]
    assert pages[-1]["next_offset"] == 4


def test_oversized_single_row_fails_explicitly_instead_of_returning_a_stalled_cursor(tmp_path, monkeypatch):
    workspace, document_id = make_workspace(tmp_path, count=1, size=100)
    monkeypatch.setattr(workspace_module, "PAGE_BYTE_BUDGET", 20)
    with pytest.raises(ProtocolError) as error:
        workspace.rows({"document_id": document_id})
    assert error.value.code == "row_too_large"
