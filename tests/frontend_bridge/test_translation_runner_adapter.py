"""The real ``BatchTranslateWorker`` thread feeding the production service.

Only the model call is replaced (``gui.worker.Translator``); the worker, its Qt signals,
the run snapshot, the queue and the host-thread ``tick`` are the production ones.
"""

from __future__ import annotations

import time

import pytest
from PyQt5.QtCore import QCoreApplication

import gui.worker as worker_module
from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.settings import MemorySettingsStore
from subforge_app.application.workspace import WorkspaceStore
from subforge_app.progress_events import PHASE_SETTLED, TranslationProgress
from core.llm.types import APIConfig

SRT = "".join(
    f"{n}\n00:00:0{n},000 --> 00:00:0{n},900\nLine {n}\n\n" for n in range(1, 5)
)

pytestmark = pytest.mark.serial


class ScriptedTranslator:
    """Stands in for the model call; honours stop() like the real Translator."""

    gate = None

    def __init__(self, **kwargs):
        self.batch_callback = kwargs["batch_callback"]
        self.progress_callback = kwargs["progress_callback"]
        self.existing = dict(kwargs["existing_translations"])
        self.committed_translations = {}
        self._stop_flag = False
        self.stopped_early = False

    def stop(self):
        self._stop_flag = True

    def progress_snapshot(self):
        return TranslationProgress()

    def translate(self, subtitles, selected_ids=None):
        from core.llm.types import TranslationStoppedError

        targets = [s for s in subtitles if selected_ids is None or s.id in selected_ids]
        result = dict(self.existing)
        for index, subtitle in enumerate(targets, 1):
            if self._stop_flag:
                raise TranslationStoppedError("stop")
            if type(self).gate is not None and index == 2:
                type(self).gate.wait(5)
                if self._stop_flag:
                    raise TranslationStoppedError("stop")
            text = f"译文{subtitle.id}"
            result[subtitle.id] = text
            self.committed_translations[subtitle.id] = text
            self.batch_callback({"translations": {subtitle.id: text}})
            self.progress_callback(TranslationProgress(target_count=len(targets), settled_count=index,
                                                       succeeded_count=index))
        return result


@pytest.fixture
def service(tmp_path, monkeypatch, qapp):
    monkeypatch.setattr(worker_module, "Translator", ScriptedTranslator)
    api_path = tmp_path / "api.json"
    APIConfig(provider="OpenAI-Compatible", base_url="http://localhost:1/v1", model="m", api_key="k").save(str(api_path))
    (tmp_path / "a.srt").write_text(SRT, encoding="utf-8")
    return ProductionApplicationService(
        settings_store=MemorySettingsStore(), api_config_path=str(api_path),
        workspace_store=WorkspaceStore(tmp_path / "ws.json"), terms_loader=lambda preset: (None, None))


def pump(service, until, timeout=15.0):
    # The shared test application (``qapp`` via the ``service`` fixture): a QCoreApplication created and
    # dropped here would delete process-wide Qt objects (qfluentwidgets' qconfig) later GUI tests need.
    app = QCoreApplication.instance()
    events = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        events.extend(service.tick())
        if until(events):
            return events
        time.sleep(0.01)
    raise AssertionError(f"timed out; events={[e['event'] for e in events]}")


def terminal(events):
    return [e for e in events if e["event"] == "tasks.changed" and e["payload"]["terminal"]]


def test_real_worker_thread_completes_a_run(service, tmp_path):
    imported = service.methods["documents.import_files"]({"paths": [str(tmp_path / "a.srt")]})
    document_id = imported["imported"][0]["document_id"]
    started = service.methods["translation.start"]({"scope": "current", "document_id": document_id})
    assert started["status"] == "started"
    events = pump(service, lambda items: bool(terminal(items)))
    final = terminal(events)[0]["payload"]
    assert final["state"] == "completed" and final["completed"] == 4
    rows = service.methods["documents.rows"]({"document_id": document_id})["rows"]
    assert [row["translation"] for row in rows] == ["译文1", "译文2", "译文3", "译文4"]
    assert any(e["event"] == "documents.rows_changed" for e in events)
    service.close(2.0)


def test_stop_interrupts_the_real_worker_and_keeps_finished_rows(service, tmp_path):
    import threading

    ScriptedTranslator.gate = threading.Event()
    try:
        imported = service.methods["documents.import_files"]({"paths": [str(tmp_path / "a.srt")]})
        document_id = imported["imported"][0]["document_id"]
        task = service.methods["translation.start"]({"scope": "current", "document_id": document_id})["task"]
        pump(service, lambda items: any(e["event"] == "documents.rows_changed" for e in items))
        service.methods["tasks.cancel"]({"task_id": task["task_id"], "run_id": task["run_id"]})
        events = pump(service, lambda items: bool(terminal(items)))
        assert terminal(events)[0]["payload"]["state"] == "cancelled"
        rows = service.methods["documents.rows"]({"document_id": document_id})["rows"]
        assert rows[0]["translation"] == "译文1" and rows[3]["status"] == "pending"
    finally:
        ScriptedTranslator.gate.set()
        ScriptedTranslator.gate = None
        service.close(2.0)
