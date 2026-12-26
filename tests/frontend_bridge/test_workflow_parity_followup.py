"""Operation-bound persistence, exact subtitle handoff and bounded host cover previews.

All network/thread execution is replaced with inline or held callbacks. These tests use no widgets,
real credentials, components, external service or Qt session files.
"""

from __future__ import annotations

import base64
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.llm.types import APIConfig
from media_source.models import MediaFormat
from media_source.yt_dlp_runner import YtDlpRunner
from subforge_app.application import online_domain, thumbnail_preview
from subforge_app.application.decisions import DecisionRegistry
from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.settings import MemorySettingsStore
from subforge_app.application.submission_domain import Entry, SubmissionDomain
from subforge_app.application.tasks import TaskRegistry
from subforge_app.application.translation_domain import TranslationDomain
from subforge_app.application.workspace import DocumentWorkspace, WorkspaceStore
from tests.frontend_bridge.test_online_parity import InlineThread, ParseResult, make_media, make_service
from tests.frontend_bridge.test_parity_translation import FakeRunner, FlakyStore, SRT


def translation(tmp_path):
    values = MemorySettingsStore().load()
    values.update(batch_auto_export=False, batch_pack_export=False, translate_filename=False)
    workspace = DocumentWorkspace()
    source = tmp_path / "source.srt"
    source.write_text(SRT, encoding="utf-8")
    doc_id = workspace.import_files({"paths": [str(source)]})["imported"][0]["document_id"]
    clock = {"now": 100.0}
    domain = TranslationDomain(
        workspace=workspace, settings_values=lambda: values,
        api_config=lambda: APIConfig(provider="OpenAI-Compatible", base_url="https://example.invalid/v1", model="m", api_key="test"),
        tasks=TaskRegistry(), decisions=DecisionRegistry(), accepts_tasks=lambda: True,
        terms_loader=lambda _: (None, None), runner_factory=FakeRunner,
        store=FlakyStore(tmp_path / "workspace.json"), clock=lambda: clock["now"])
    return domain, workspace.get(doc_id), clock


def test_operation_binding_is_saved_before_work_and_survives_interruption(tmp_path):
    domain, entry, clock = translation(tmp_path)
    reply = domain.start({"document_id": entry.document_id})
    first = domain.store.load()["documents"][0]["operation"]
    assert first["operation_id"] == reply["task"]["files"][0]["operation_id"]
    assert first["run_id"] == reply["task"]["run_id"]
    assert first["target_ids"] == [1, 2, 3, 4] and first["generation"] == 1
    runner = FakeRunner.instances[-1]
    runner.batch({1: "你好"})
    clock["now"] += 5
    domain.tick()
    saved = domain.store.load()
    assert saved["documents"][0]["operation"]["completed_ids"] == [1]
    restored = DocumentWorkspace()
    restored.restore(saved)
    assert restored.get(entry.document_id).operation["status"] == "interrupted"
    runner.finish(stopped=True)
    domain.tick()
    domain.start({"document_id": entry.document_id})
    assert entry.operation["operation_id"] != first["operation_id"]
    assert entry.operation["generation"] == 2 and entry.operation["target_ids"] == [2, 3, 4]


def test_superseded_binding_does_not_apply_an_old_batch(tmp_path):
    domain, entry, _ = translation(tmp_path)
    domain.start({"document_id": entry.document_id})
    entry.operation = {**entry.operation, "operation_id": "replacement"}
    FakeRunner.instances[-1].batch({1: "迟到译文"})
    domain.tick()
    assert entry.document.translated_count() == 0


def test_finished_checkpoint_failure_can_be_retried_without_overwriting_a_new_binding(tmp_path):
    domain, entry, clock = translation(tmp_path)
    first = domain.start({"document_id": entry.document_id})["task"]
    failed_run = domain._run
    domain.store.fail = True
    runner = FakeRunner.instances[-1]
    runner.batch({1: "保留的译文"})
    runner.finish(stopped=True)
    clock["now"] += 5
    domain.tick()
    assert domain._run is None and domain._failed_checkpoint_run is failed_run
    domain.store.fail = False
    domain.retry_checkpoint()
    task = domain.tasks.get(first["task_id"], first["run_id"])
    assert domain.describe_task(task)["checkpoint"]["ok"] is True
    assert domain.store.load()["documents"][0]["operation"]["status"] == "stopped"
    domain.start({"document_id": entry.document_id})
    operation_id = entry.operation["operation_id"]
    domain._failed_checkpoint_run = failed_run
    domain._checkpoint(failed_run, force=True)
    assert domain.store.load()["documents"][0]["operation"]["operation_id"] == operation_id


def submission(entry):
    domain = SubmissionDomain.__new__(SubmissionDomain)
    domain._entries = {entry.entry_id: entry}
    domain._languages = lambda: ("English", "Simplified Chinese")
    domain._mark = lambda **kwargs: None
    return domain


def test_export_handoff_uses_exact_path_preserves_manual_tracks_and_roundtrips(tmp_path):
    video = tmp_path / "movie.mp4"
    exported = tmp_path / "unrelated-name.srt"
    exported.write_text(SRT, encoding="utf-8")
    entry = Entry("entry-12345", video_path=str(video))
    domain = submission(entry)
    host = ProductionApplicationService.__new__(ProductionApplicationService)
    host.submission = domain
    host._subtitle_exported(str(video), str(exported))
    assert entry.subtitles == [{"path": str(exported), "lan": "zh", "source": "translation_export"}]
    restored = SubmissionDomain._entry_from_record(SubmissionDomain._entry_record(entry))
    assert restored.subtitles == entry.subtitles
    replacement = tmp_path / "another-export.srt"
    replacement.write_text(SRT, encoding="utf-8")
    domain.subtitle_exported(str(video), str(replacement))
    assert len(entry.subtitles) == 1 and entry.subtitles[0]["path"] == str(replacement)
    entry.subtitles = [{"path": "manual.srt", "lan": "zh"}]
    domain.subtitle_exported(str(video), str(exported))
    assert entry.subtitles == [{"path": "manual.srt", "lan": "zh"}]
    assert domain.subtitle_exported(str(tmp_path / "unknown.mp4"), str(exported)) == []
    assert len(domain._entries) == 1


def test_relocation_and_exact_export_discard_old_media_scan_results(tmp_path):
    entry = Entry("entry-12345", video_path=str(tmp_path / "old.mp4"), media_scan=7)
    domain = submission(entry)
    domain._apply_media = lambda *args: pytest.fail("a stale scan was applied")
    domain.relocate_media({entry.video_path: str(tmp_path / "new.mp4")})
    domain._apply_event(("media", entry.entry_id, 7, object(), None))
    exported = tmp_path / "export.srt"
    exported.write_text(SRT, encoding="utf-8")
    previous = entry.media_scan
    domain.subtitle_exported(entry.video_path, str(exported))
    domain._apply_event(("media", entry.entry_id, previous, object(), None))


@pytest.mark.parametrize("kind", ["merge", "muxed", "audio", "webm_merge"])
def test_estimate_and_download_command_use_the_same_selected_streams_and_container(tmp_path, kind):
    service = make_service(tmp_path)
    domain = service.online
    media = make_media()
    if kind == "muxed":
        media = replace(media, formats=(MediaFormat("mux", "", "webm", height=720, vcodec="vp9", acodec="opus", filesize=30),))
        payload = {"video_format_id": "mux"}
    elif kind == "webm_merge":
        media = replace(media, formats=(MediaFormat("v", "", "webm", height=720, vcodec="vp9", acodec="none", filesize=20),
                                       MediaFormat("a", "", "webm", vcodec="none", acodec="opus", filesize=10)))
        payload = {"video_format_id": "v", "audio_format_id": "a"}
    elif kind == "audio":
        payload = {"audio_format_id": "a128", "audio_only": True}
    else:
        payload = {"video_format_id": "v720", "audio_format_id": "a128"}
    domain._results["r"] = ParseResult("r", media.source_url, state="success", media=media)
    estimate = domain.estimate({"result_id": "r", **payload})
    selection = domain._build_selection(media, payload)
    runner = YtDlpRunner.__new__(YtDlpRunner)
    runner.settings = domain._current_settings()
    runner.locate_tool = lambda _: tmp_path / "tool.exe"
    runner._common_options = lambda **kwargs: []
    command = runner.build_download_command(media.source_url, selection, str(tmp_path / "%(title)s.%(ext)s"), download_thumbnail=False)
    assert command[command.index("-f") + 1] == selection.format_spec
    if kind in {"merge", "webm_merge"}:
        assert command[command.index("--merge-output-format") + 1] == estimate["container"]
    else:
        assert "--merge-output-format" not in command
        assert estimate["container"] == ("webm" if kind == "muxed" else "m4a")
    assert estimate["size_bytes"] == (1_500_000 if kind == "merge" else 500_000 if kind == "audio" else 30)
    assert estimate["is_estimate"] is False


def online_with_thumbnail(tmp_path, monkeypatch, loader, thread=InlineThread):
    monkeypatch.setattr(online_domain, "threading", SimpleNamespace(Thread=thread, Event=threading.Event))
    domain = make_service(tmp_path).online
    domain._thumbnail_loader = loader
    media = make_media()
    domain._results["r"] = ParseResult("r", media.source_url, state="success", media=media)
    domain._result_order.append("r")
    return domain


def test_cover_loading_is_explicit_host_only_and_published_only_during_tick(tmp_path, monkeypatch):
    calls = []
    def loader(url, settings, cancel):
        calls.append((url, settings.proxy, cancel.is_set()))
        return "YWJj"
    domain = online_with_thumbnail(tmp_path, monkeypatch, loader)
    assert "thumbnail_url" not in domain.result({"result_id": "r"}) and calls == []
    domain.bootstrap()
    assert calls == []
    assert domain.thumbnail({"result_id": "r"})["state"] == "loading"
    assert domain._results["r"].thumbnail_data == ""
    events = domain.tick()
    preview = next(e["payload"] for e in events if e["event"] == "online.thumbnail_ready")
    assert preview == {"result_id": "r", "state": "ready", "data": "YWJj"}
    assert len(calls) == 1 and domain.thumbnail({"result_id": "r"})["data"] == "YWJj"


@pytest.mark.parametrize("action", ["remove", "close", "oversize"])
def test_removed_closed_or_oversized_cover_results_are_not_published(tmp_path, monkeypatch, action):
    held = []
    class HeldThread(InlineThread):
        def start(self):
            held.append(self._target)
    domain = online_with_thumbnail(tmp_path, monkeypatch, lambda *args: "x" * (180001 if action == "oversize" else 4), HeldThread)
    domain.thumbnail({"result_id": "r"})
    if action == "remove":
        domain.remove_result({"result_id": "r"})
    elif action == "close":
        domain.stop()
    held[0]()
    events = [e for e in domain.tick() if e["event"] == "online.thumbnail_ready"]
    if action == "oversize":
        assert events[0]["payload"]["data"] == "" and events[0]["payload"]["state"] == "unavailable"
    else:
        assert events == []


class Response:
    def __init__(self, data=b"", *, redirect=None, headers=None):
        self.data = data
        self.is_redirect = redirect is not None
        self.headers = headers or ({"Location": redirect} if redirect is not None else {})
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def raise_for_status(self): pass
    def iter_content(self, size): yield self.data


def fake_http(monkeypatch, responses):
    import requests
    calls = []
    class Session:
        trust_env = True
        cookies = SimpleNamespace(clear=lambda: None)
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def get(self, url, **kwargs):
            calls.append((url, kwargs, self.trust_env))
            return responses.pop(0)
    monkeypatch.setattr(requests, "Session", Session)
    return calls


@pytest.mark.parametrize("url", ["file:///secret.png", "https://name:secret@cdn.test/image", "ftp://cdn.test/image"])
def test_thumbnail_loader_rejects_credentials_and_non_http_urls(tmp_path, monkeypatch, url):
    calls = fake_http(monkeypatch, [])
    with pytest.raises(ValueError):
        thumbnail_preview.fetch_thumbnail_preview(url, SimpleNamespace(proxy=""), threading.Event())
    assert calls == []


def test_thumbnail_loader_rechecks_redirects_limits_bytes_and_observes_cancel(monkeypatch):
    calls = fake_http(monkeypatch, [Response(redirect="https://user:secret@cdn.test/image")])
    with pytest.raises(ValueError):
        thumbnail_preview.fetch_thumbnail_preview("https://cdn.test/start", SimpleNamespace(proxy="http://proxy.test:80"), threading.Event())
    assert len(calls) == 1 and calls[0][2] is False
    assert calls[0][1] == {"stream": True, "timeout": (3, 3), "proxies": {"http": "http://proxy.test:80", "https": "http://proxy.test:80"}, "allow_redirects": False}
    fake_http(monkeypatch, [Response(headers={"Content-Length": str(thumbnail_preview.MAX_DOWNLOAD_BYTES + 1)})])
    with pytest.raises(ValueError, match="too large"):
        thumbnail_preview.fetch_thumbnail_preview("https://cdn.test/image", SimpleNamespace(proxy=""), threading.Event())
    fake_http(monkeypatch, [Response(b"x" * (thumbnail_preview.MAX_DOWNLOAD_BYTES + 1))])
    with pytest.raises(ValueError, match="too large"):
        thumbnail_preview.fetch_thumbnail_preview("https://cdn.test/image", SimpleNamespace(proxy=""), threading.Event())
    calls = fake_http(monkeypatch, [])
    cancel = threading.Event()
    cancel.set()
    assert thumbnail_preview.fetch_thumbnail_preview("https://cdn.test/image", SimpleNamespace(proxy=""), cancel) == ""
    assert calls == []


def test_thumbnail_loader_decodes_scales_and_bounds_pixels_in_memory(monkeypatch):
    from PyQt5.QtCore import QBuffer, QIODevice
    from PyQt5.QtGui import QImage
    image = QImage(512, 288, QImage.Format_RGB32)
    image.fill(0xFF336699)
    output = QBuffer()
    output.open(QIODevice.WriteOnly)
    assert image.save(output, "PNG")
    raw = bytes(output.data())
    fake_http(monkeypatch, [Response(raw)])
    data = thumbnail_preview.fetch_thumbnail_preview("https://cdn.test/image", SimpleNamespace(proxy=""), threading.Event())
    preview = QImage.fromData(base64.b64decode(data))
    assert preview.width() <= 336 and preview.height() <= 192
    assert len(base64.b64decode(data)) <= thumbnail_preview.MAX_PREVIEW_BYTES
    monkeypatch.setattr(thumbnail_preview, "MAX_PREVIEW_PIXELS", 10)
    fake_http(monkeypatch, [Response(raw)])
    with pytest.raises(ValueError, match="dimensions"):
        thumbnail_preview.fetch_thumbnail_preview("https://cdn.test/image", SimpleNamespace(proxy=""), threading.Event())
