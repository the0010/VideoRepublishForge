"""Terms domain on a temporary preset catalog: no real terms.json, no component payload."""

from __future__ import annotations

import json

import pytest

from core.terms.presets import TermPresetCatalog
from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.settings import MemorySettingsStore
from subforge_app.application.workspace import WorkspaceStore
from subforge_app.frontend_bridge.protocol import ProtocolError


def make(tmp_path, busy=False):
    catalog = TermPresetCatalog(default_path=tmp_path / "terms.json", presets_dir=tmp_path / "presets",
                                index_path=tmp_path / "presets.json")
    service = ProductionApplicationService(
        settings_store=MemorySettingsStore(), workspace_store=WorkspaceStore(tmp_path / "ws.json"),
        terms_loader=lambda preset: (None, None),
        online_options={"services_factory": lambda s: (_ for _ in ()).throw(RuntimeError("off")),
                        "task_store": type("S", (), {"load": lambda self: [], "save": lambda self, r: None, "notice": ""})(),
                        "partials": type("P", (), {"record": lambda *a, **k: None, "forget": lambda *a, **k: None,
                                                   "register_pending": lambda *a, **k: None, "entries": lambda s: ()})(),
                        "output_dir": str(tmp_path)},
        speech_options={"process_factory": None, "work_root": tmp_path / "w", "preflight_checks": lambda *a: []},
        terms_options={"catalog": catalog})
    return service, catalog


def call(service, method, **payload):
    return service.methods[method](payload)


def answer(service, result, option):
    decision = result["decision"]
    call(service, "decisions.respond", decision_id=decision["decision_id"], scope=decision["scope"], option=option)
    return decision["decision_id"]


def test_rows_can_be_added_edited_filtered_moved_and_deleted_in_the_product_format(tmp_path):
    service, catalog = make(tmp_path)
    assert call(service, "terms.state")["current_id"] == "default"
    assert call(service, "terms.upsert", table="proper_nouns", source="Wembuu", target="温布")["status"] == "saved"
    call(service, "terms.upsert", table="proper_nouns", source="Kaelthorn", target="")
    with pytest.raises(ProtocolError) as error:
        call(service, "terms.upsert", table="proper_nouns", source=" wembuu ", target="x")
    assert error.value.code == "duplicate_term"
    call(service, "terms.upsert", table="proper_nouns", index=1, source="Kaelthorn", target="凯尔", enable=False)
    listing = call(service, "terms.list", table="proper_nouns", query="凯")
    assert listing["matched"] == 1 and listing["rows"][0]["enable"] is False and listing["rows"][0]["index"] == 1
    call(service, "terms.move", table="proper_nouns", index=1, direction="up")
    assert [r["source"] for r in call(service, "terms.list", table="proper_nouns")["rows"]] == ["Kaelthorn", "Wembuu"]
    call(service, "terms.delete", table="proper_nouns", indexes=[0])
    document = json.loads((tmp_path / "terms.json").read_text(encoding="utf-8"))
    assert document["format"] == "subforge.terms" and [r["source"] for r in document["proper_nouns"]] == ["Wembuu"]
    assert call(service, "terms.state")["counts"]["proper_nouns"] == 1


def test_saving_common_words_needs_a_one_use_decision_for_this_save_only(tmp_path):
    service, _ = make(tmp_path)
    asked = call(service, "terms.upsert", table="glossary", source="the", target="THE")
    assert asked["status"] == "needs_decision" and asked["kind"] == "common_words" and asked["warnings"]
    assert call(service, "terms.list", table="glossary")["total"] == 0  # nothing saved before the answer
    decision_id = answer(service, asked, "proceed")
    saved = call(service, "terms.upsert", table="glossary", source="the", target="THE", decision_id=decision_id)
    assert saved["status"] == "saved" and call(service, "terms.list", table="glossary")["total"] == 1
    with pytest.raises(ProtocolError) as error:  # the answer is used up
        call(service, "terms.upsert", table="glossary", source="the", target="THE", index=0, decision_id=decision_id)
    assert error.value.code == "decision_required"
    again = call(service, "terms.upsert", table="glossary", source="and", target="AND")
    assert again["status"] == "needs_decision"  # the next save asks again
    disable = answer(service, again, "disable")
    call(service, "terms.upsert", table="glossary", source="and", target="AND", decision_id=disable)
    rows = call(service, "terms.list", table="glossary")["rows"]
    assert [r["enable"] for r in rows] == [False, False]  # "disable" switches every risky enabled row off
    cancelled = call(service, "terms.upsert", table="glossary", source="but", target="BUT")
    cancel_id = answer(service, cancelled, "cancel")
    assert call(service, "terms.upsert", table="glossary", source="but", target="BUT", decision_id=cancel_id)["status"] == "cancelled"
    assert call(service, "terms.list", table="glossary")["total"] == 2


def test_import_replace_export_and_presets(tmp_path):
    service, catalog = make(tmp_path)
    source = tmp_path / "in.json"
    source.write_text(json.dumps([{"source": "Zorblax", "target": "佐", "enable": True}]), encoding="utf-8")
    result = call(service, "terms.import_file", table="glossary", path=str(source))
    assert result["status"] == "saved" and result["imported"] == 1
    call(service, "terms.import_file", table="glossary", path=str(source), mode="append")
    assert call(service, "terms.list", table="glossary")["total"] == 1  # same source is skipped
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ProtocolError):
        call(service, "terms.import_file", table="glossary", path=str(bad))
    out = tmp_path / "out.json"
    call(service, "terms.export_file", table="glossary", path=str(out))
    assert json.loads(out.read_text(encoding="utf-8"))[0]["source"] == "Zorblax"
    doc = tmp_path / "doc.json"
    call(service, "terms.export_file", table="glossary", path=str(doc), format="document")
    assert json.loads(doc.read_text(encoding="utf-8"))["format"] == "subforge.terms"

    state = call(service, "terms.preset_create", name="漫画")
    assert state["current_id"] != "default" and state["counts"]["glossary"] == 0
    assert service.settings.values()["current_term_preset_id"] == state["current_id"]
    call(service, "terms.upsert", table="proper_nouns", source="OnlyHere", target="x")
    copied = call(service, "terms.preset_copy", name="漫画 副本")
    assert copied["counts"]["proper_nouns"] == 1 and len(copied["presets"]) == 3
    call(service, "terms.preset_activate", preset_id="default")
    assert call(service, "terms.state")["counts"]["glossary"] == 1
    with pytest.raises(ProtocolError):
        call(service, "terms.preset_delete", preset_id="default")
    call(service, "terms.preset_delete", preset_id=copied["current_id"])
    assert len(call(service, "terms.state")["presets"]) == 2


def test_presets_cannot_change_while_a_translation_runs(tmp_path, monkeypatch):
    service, _ = make(tmp_path)
    monkeypatch.setattr(service.registry.get("translation"), "busy", lambda: True)
    with pytest.raises(ProtocolError) as error:
        call(service, "terms.preset_create", name="x")
    assert error.value.code == "task_running"
    with pytest.raises(ProtocolError):
        call(service, "terms.upsert", table="proper_nouns", source="a", target="b")


# ---- E01-E03: whole-table drafts, inline rows and per-row common-word decisions ------------------------
def stage(service, table, rows, staging_id="draft-1", chunk=2):
    for offset in range(0, max(len(rows), 1), chunk):
        call(service, "terms.stage_rows", table=table, staging_id=staging_id, offset=offset, rows=rows[offset:offset + chunk])
    return {"table": table, "staging_id": staging_id, "count": len(rows)}


def test_a_whole_table_draft_is_saved_in_one_transaction_and_refused_when_stale(tmp_path):
    service, _ = make(tmp_path)
    call(service, "terms.upsert", table="proper_nouns", source="Wembuu", target="温布")
    listing = call(service, "terms.list", table="proper_nouns")
    digest = listing["digest"]
    rows = [{"source": "Kaelthorn", "target": "凯尔", "enable": True},
            {"source": "Wembuu", "target": "温布", "enable": False},
            {"source": "Zorblax", "target": "", "enable": True}]
    handle = stage(service, "proper_nouns", rows)
    # nothing is saved before the final command: the draft lives only in the staging area
    assert call(service, "terms.list", table="proper_nouns")["total"] == 1
    saved = call(service, "terms.replace_table", expected_digest=digest, **handle)
    assert saved["status"] == "saved" and saved["saved"] == 3 and saved["digest"] != digest
    kept = call(service, "terms.list", table="proper_nouns")["rows"]
    assert [(r["source"], r["target"], r["enable"]) for r in kept] == [(r["source"], r["target"], r["enable"]) for r in rows]
    document = json.loads((tmp_path / "terms.json").read_text(encoding="utf-8"))
    assert [r["source"] for r in document["proper_nouns"]] == ["Kaelthorn", "Wembuu", "Zorblax"]
    # the staging area is used up, and a draft built on an older table is refused
    with pytest.raises(ProtocolError) as error:
        call(service, "terms.replace_table", expected_digest=saved["digest"], **handle)
    assert error.value.code == "staging_incomplete"
    stale = stage(service, "proper_nouns", rows[:1], staging_id="draft-2")
    with pytest.raises(ProtocolError) as error:
        call(service, "terms.replace_table", expected_digest=digest, **stale)
    assert error.value.code == "revision_conflict"
    assert call(service, "terms.list", table="proper_nouns")["total"] == 3


def test_a_draft_needs_every_chunk_in_order_and_a_source_on_every_row(tmp_path):
    service, _ = make(tmp_path)
    call(service, "terms.stage_rows", table="proper_nouns", staging_id="a", offset=0,
         rows=[{"source": "A", "target": "", "enable": True}])
    with pytest.raises(ProtocolError) as error:
        call(service, "terms.stage_rows", table="proper_nouns", staging_id="a", offset=5, rows=[])
    assert error.value.code == "staging_out_of_order"
    with pytest.raises(ProtocolError) as error:  # the count must match what was received
        call(service, "terms.replace_table", table="proper_nouns", staging_id="a", count=2)
    assert error.value.code == "staging_incomplete"
    with pytest.raises(ProtocolError):
        call(service, "terms.stage_rows", table="proper_nouns", staging_id="b", offset=0, rows=[{"source": "x", "enable": "yes"}])
    blank = stage(service, "proper_nouns", [{"source": "A", "target": "", "enable": True},
                                            {"source": "", "target": "no source", "enable": True}], staging_id="c")
    with pytest.raises(ProtocolError) as error:
        call(service, "terms.replace_table", **blank)
    assert "第 2 行" in error.value.message
    assert call(service, "terms.list", table="proper_nouns")["total"] == 0


def test_the_risk_dialog_lists_rows_and_the_user_closes_only_the_ones_chosen(tmp_path):
    service, _ = make(tmp_path)
    rows = [{"source": "the", "target": "THE", "enable": True}, {"source": "and", "target": "AND", "enable": True},
            {"source": "Zorblax", "target": "佐", "enable": True}]
    handle = stage(service, "glossary", rows)
    asked = call(service, "terms.replace_table", **handle)
    assert asked["status"] == "needs_decision" and asked["kind"] == "common_words"
    risky = {risk["row_index"]: risk for risk in asked["risks"]}
    assert set(risky) == {0, 1} and asked["risks_complete"] and asked["risks_total"] == 2
    assert risky[0]["source"] == "the" and risky[0]["enabled"] and risky[0]["effect"] and risky[0]["matched"]
    assert asked["note"] == "此选择仅对本次保存有效。"
    assert call(service, "terms.list", table="glossary")["total"] == 0  # nothing saved before the answer
    decision_id = answer(service, asked, "disable")
    saved = call(service, "terms.replace_table", disabled_rows=[0], decision_id=decision_id, **handle)
    assert saved["status"] == "saved"
    assert [r["enable"] for r in call(service, "terms.list", table="glossary")["rows"]] == [False, True, True]
    # a row that was not listed as a risk cannot be switched off through the answer
    again = call(service, "terms.replace_table", **stage(service, "glossary", rows, staging_id="d2"))
    decision_id = answer(service, again, "disable")
    with pytest.raises(ProtocolError) as error:
        call(service, "terms.replace_table", disabled_rows=[2], decision_id=decision_id,
             table="glossary", staging_id="d2", count=3)
    assert error.value.code == "invalid_argument"


def test_closing_every_risky_row_is_still_the_default_of_the_disable_answer(tmp_path):
    service, _ = make(tmp_path)
    rows = [{"source": "the", "target": "THE", "enable": True}, {"source": "Zorblax", "target": "佐", "enable": True}]
    handle = stage(service, "glossary", rows)
    asked = call(service, "terms.replace_table", **handle)
    decision_id = answer(service, asked, "disable")
    call(service, "terms.replace_table", decision_id=decision_id, **handle)
    assert [r["enable"] for r in call(service, "terms.list", table="glossary")["rows"]] == [False, True]
    # "keep as is" for the risky rows (restore the original state) is an ordinary proceed
    handle = stage(service, "glossary", rows, staging_id="d3")
    asked = call(service, "terms.replace_table", **handle)
    decision_id = answer(service, asked, "proceed")
    call(service, "terms.replace_table", decision_id=decision_id, **handle)
    assert [r["enable"] for r in call(service, "terms.list", table="glossary")["rows"]] == [True, True]


def test_import_only_fills_the_draft_and_pages_through_the_file(tmp_path):
    service, _ = make(tmp_path)
    source = tmp_path / "in.json"
    source.write_text(json.dumps([{"source": f"Term{i}", "target": str(i), "enable": i % 2 == 0} for i in range(7)]),
                      encoding="utf-8")
    preview = call(service, "terms.import_preview", table="proper_nouns", path=str(source))
    assert preview["total"] == 7 and len(preview["rows"]) == 7 and not preview["has_more"]
    assert call(service, "terms.list", table="proper_nouns")["total"] == 0  # reading a file saves nothing
    page = call(service, "terms.import_rows", table="proper_nouns", import_id=preview["import_id"], offset=5, limit=5)
    assert [r["source"] for r in page["rows"]] == ["Term5", "Term6"] and page["rows"][0]["enable"] is False
    with pytest.raises(ProtocolError) as error:
        call(service, "terms.import_rows", table="proper_nouns", import_id="stale", offset=0)
    assert error.value.code == "import_expired"
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ProtocolError):
        call(service, "terms.import_preview", table="proper_nouns", path=str(bad))


def test_drafts_are_refused_while_a_translation_runs(tmp_path, monkeypatch):
    service, _ = make(tmp_path)
    monkeypatch.setattr(service.registry.get("translation"), "busy", lambda: True)
    with pytest.raises(ProtocolError) as error:
        call(service, "terms.stage_rows", table="proper_nouns", staging_id="a", offset=0, rows=[])
    assert error.value.code == "task_running"
