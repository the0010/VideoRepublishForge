from __future__ import annotations

import codecs
from pathlib import Path

import pytest
from PyQt5.QtCore import Qt

from gui.components.speech_backend_settings import SpeechBackendSettings
from subforge_app.speech.contracts import SourceCue, SpeechJobRequest
from subforge_app.speech.protocol import SpeechEventReader, encode_event
from subforge_app.speech.settings import default_speech_settings
from gui.pages.whisper_transcribe_page import WhisperTranscribePage


def test_selector_restores_engine_alignment_and_format_preferences(qtbot) -> None:
    widget = SpeechBackendSettings()
    qtbot.addWidget(widget)
    widget.apply_settings(default_speech_settings())

    assert widget.aligner_combo.currentData() == "none"
    widget.engine_combo.setCurrentIndex(widget.engine_combo.findData("qwen3_asr"))
    assert widget.aligner_combo.currentData() == "qwen3_forced_aligner"
    assert widget.effective_output_format() == "srt"

    widget.aligner_combo.setCurrentIndex(widget.aligner_combo.findData("none"))
    assert widget.effective_output_format() == "txt"
    widget.format_combo.setCurrentIndex(widget.format_combo.findData("json"))
    saved = widget.serialize_settings()
    assert saved["alignment_by_engine"]["qwen3_asr"] == "none"
    assert saved["qwen3_asr"]["output_format_by_mode"]["text"] == "json"

    widget.engine_combo.setCurrentIndex(widget.engine_combo.findData("whisper_cpp"))
    assert widget.aligner_combo.currentData() == "none"
    widget.engine_combo.setCurrentIndex(widget.engine_combo.findData("qwen3_asr"))
    assert widget.aligner_combo.currentData() == "none"
    assert widget.effective_output_format() == "json"


def test_aligner_directory_edits_are_captured_on_immediate_save(qtbot) -> None:
    widget = SpeechBackendSettings()
    qtbot.addWidget(widget)
    widget.apply_settings(default_speech_settings())
    widget.engine_combo.setCurrentIndex(widget.engine_combo.findData("qwen3_asr"))

    qwen_path = "C:/models/qwen-aligner"
    widget.aligner_combo.setCurrentIndex(
        widget.aligner_combo.findData("qwen3_forced_aligner")
    )
    widget.aligner_override_edit.setText(qwen_path)
    saved_qwen = widget.serialize_settings()
    assert saved_qwen["qwen3_forced_aligner"]["model_directory_override"] == qwen_path


def test_inactive_qwen_preferences_save_without_changing_whisper_output(qtbot) -> None:
    widget = SpeechBackendSettings()
    qtbot.addWidget(widget)
    widget.apply_settings(default_speech_settings())
    widget.format_combo.setCurrentIndex(widget.format_combo.findData("vtt"))
    widget.language_combo.setCurrentIndex(widget.language_combo.findData("English"))
    widget.max_tokens_spin.setValue(1024)
    saved = widget.serialize_settings()
    assert saved["selected_engine"] == "whisper_cpp"
    assert widget.effective_output_format() == "srt"
    assert saved["qwen3_asr"]["output_format"] == "vtt"
    assert saved["qwen3_asr"]["output_format_by_mode"]["timed"] == "vtt"
    assert saved["qwen3_asr"]["language"] == "English"

    restored = SpeechBackendSettings()
    qtbot.addWidget(restored)
    restored.apply_settings(saved)
    assert restored.serialize_settings() == saved
    restored.engine_combo.setCurrentIndex(restored.engine_combo.findData("qwen3_asr"))
    assert restored.effective_output_format() == "vtt"
    assert restored.max_tokens_spin.value() == 1024
    restored.aligner_combo.setCurrentIndex(restored.aligner_combo.findData("none"))
    restored.format_combo.setCurrentIndex(restored.format_combo.findData("json"))
    restored.engine_combo.setCurrentIndex(restored.engine_combo.findData("whisper_cpp"))
    saved = restored.serialize_settings()
    assert saved["qwen3_asr"]["output_format_by_mode"] == {"text": "json", "timed": "vtt"}
    assert restored.effective_output_format() == "srt"


def test_managed_model_revision_is_frozen_into_worker_request(monkeypatch) -> None:
    revision = "f" * 40
    monkeypatch.setattr(
        "subforge_app.components.speech_models.resolved_model_revision",
        lambda _model_id, _directory: revision,
    )
    resolved = WhisperTranscribePage._speech_model_revision(
        "qwen3-asr-0.6b", "C:/managed/model"
    )
    request = SpeechJobRequest(
        job_id="revision-job",
        media_path="C:/media.mp4",
        engine="qwen3_asr",
        model_id="qwen3-asr-0.6b",
        model_revision=resolved,
    )
    assert WhisperTranscribePage._speech_request_payload(request)["model_revision"] == revision


class _RecordingSignal:
    def __init__(self, events: list[str], name: str) -> None:
        self._events = events
        self._name = name

    def emit(self, *_args) -> None:
        self._events.append(self._name)


class _ProtocolHost:
    _consume_speech_stdout = WhisperTranscribePage._consume_speech_stdout
    _consume_speech_events = WhisperTranscribePage._consume_speech_events
    _feed_speech_stdout_bytes = WhisperTranscribePage._feed_speech_stdout_bytes
    _finish_speech_process = WhisperTranscribePage._finish_speech_process

    def __init__(self) -> None:
        self.events: list[str] = []
        self.subtitle_source_discovered = _RecordingSignal(self.events, "source")
        self.transcribe_finished = _RecordingSignal(self.events, "finished")
        self._successful_outputs: list[str] = []
        self._finished_count = 0
        self._qwen_retry_sources = {}
        self._stop_requested = False
        self.logged: list[str] = []

    def _append_log(self, message, **_kwargs) -> None:
        self.logged.append(message)

    def _inspect_duplicate_output(self, _path, _job):
        return None

    def _set_job_state(self, *_args, **_kwargs) -> None:
        pass

    def _cleanup_job_runtime_artifacts(self, _job) -> None:
        pass

    def _finish_job(self) -> None:
        pass


def _result_job(tmp_path: Path, *, stop_requested: bool = False) -> tuple[dict, bytes]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    job_id = "a" * 32
    media_path = tmp_path / "媒体.mp4"
    media_path.write_bytes(b"media")
    output = tmp_path / "媒体.qwen3-asr-0.6b.srt"
    output.write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n", encoding="utf-8")
    request = SpeechJobRequest(
        job_id=job_id,
        media_path=str(media_path),
        engine="qwen3_asr",
        model_id="qwen3-asr-0.6b",
        aligner="qwen3_forced_aligner",
        output_format="srt",
        output_directory=str(tmp_path),
    )
    reader = SpeechEventReader(job_id)
    event = {
        "schema_version": 1,
        "job_id": job_id,
        "seq": 1,
        "type": "result",
        "outputs": [str(output.resolve())],
    }
    return (
        {
            "speech_request": request,
            "speech_event_reader": reader,
            "speech_stdout_decoder": codecs.getincrementaldecoder("utf-8")("strict"),
            "speech_expected_seq": 0,
            "speech_protocol_error": "",
            "speech_terminal_type": "",
            "speech_result_paths": (),
            "speech_result_count": 0,
            "input": str(media_path),
            "output_dir": str(tmp_path),
            "output_format": "srt",
            "settings": {},
            "base_output": "",
            "stop_requested": stop_requested,
        },
        encode_event(event).encode("utf-8"),
    )


def test_speech_protocol_keeps_split_chinese_utf8_and_emits_source_before_finish(tmp_path) -> None:
    host = _ProtocolHost()
    job, encoded = _result_job(tmp_path)
    split = encoded.index("媒体".encode("utf-8")) + 1

    host._feed_speech_stdout_bytes(job, encoded[:split])
    host._feed_speech_stdout_bytes(job, encoded[split:])

    assert job["speech_protocol_error"] == ""
    assert job["speech_result_paths"]
    host._finish_speech_process(job, 0)
    assert host.events == ["source", "finished"]
    assert host._successful_outputs == [job["speech_result_paths"][0]]


def test_speech_protocol_rejects_duplicate_terminal_and_stop_wins(tmp_path) -> None:
    host = _ProtocolHost()
    job, encoded = _result_job(tmp_path)
    duplicate = encoded + encoded.replace(b'"seq":1', b'"seq":2')
    host._feed_speech_stdout_bytes(job, duplicate)
    assert job["speech_protocol_error"]
    host._finish_speech_process(job, 0)
    assert host.events == []
    assert host._successful_outputs == []

    stopped_host = _ProtocolHost()
    stopped_job, stopped_bytes = _result_job(tmp_path / "stopped", stop_requested=True)
    stopped_host._feed_speech_stdout_bytes(stopped_job, stopped_bytes)
    stopped_host._finish_speech_process(stopped_job, 0)
    assert stopped_host.events == []
    assert stopped_host._successful_outputs == []


def _dynamic_input_test_page(qtbot, monkeypatch, tmp_path, *, frozen_task, ui_task, active=True):
    monkeypatch.setattr(
        WhisperTranscribePage, "_start_orphan_temp_sweep_async", lambda _self: None
    )
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    media_a = tmp_path / "媒体A.mp4"
    media_b = tmp_path / "媒体B.mp4"
    media_a.write_bytes(b"RIFF")
    media_b.write_bytes(b"RIFF")

    settings = page.speech_backend_settings
    assert not hasattr(settings, "task_combo")
    page._transcription_session_active = active
    page._speech_snapshot = {"settings": {"task_type": frozen_task}} if active else None
    page._jobs = {object(): {"input": str(media_a)}} if active else {}
    page._pending_inputs.clear()
    page._external_producers.clear()
    page._stop_requested = False
    scheduled = []
    page._try_start_next = lambda: scheduled.append("start")
    return page, media_a, media_b, scheduled


@pytest.mark.parametrize("entry", ("producer", "import", "start"))
@pytest.mark.parametrize("frozen_task", ("align", "transcribe"))
def test_dynamic_inputs_follow_the_frozen_session_task(
    qtbot, monkeypatch, tmp_path, entry, frozen_task
) -> None:
    ui_task = "transcribe" if frozen_task == "align" else "align"
    page, _media_a, media_b, scheduled = _dynamic_input_test_page(
        qtbot,
        monkeypatch,
        tmp_path,
        frozen_task=frozen_task,
        ui_task=ui_task,
    )

    import_result = None
    if entry == "producer":
        page.set_external_producer_active("online-video", True)
    elif entry == "import":
        import_result = page.import_and_transcribe_media(str(media_b))
    else:
        page._start([str(media_b)])

    pending = {str(path) for path in page._pending_inputs}
    visible = {
        str(page.input_list.item(index).data(Qt.UserRole))
        for index in range(page.input_list.count())
    }
    if frozen_task == "align":
        assert page._external_producers == set()
        assert str(media_b) not in pending
        assert str(media_b) not in visible
        assert scheduled == []
        if entry == "import":
            assert import_result is False
    elif entry == "producer":
        assert page._external_producers == {"online-video"}
        assert not pending
        assert scheduled == []
    else:
        assert str(media_b) in pending
        assert scheduled == ["start"]
        if entry == "import":
            assert import_result is True
            assert str(media_b) in visible


def _isolated_stop_page(qtbot, monkeypatch):
    monkeypatch.setattr(
        WhisperTranscribePage, "_start_orphan_temp_sweep_async", lambda _self: None
    )
    page = WhisperTranscribePage()
    qtbot.addWidget(page)
    monkeypatch.setattr(page, "_sweep_orphan_temp_artifacts", lambda **_kwargs: None)
    return page


def test_stop_finishes_pending_alignment_without_publishing_or_deleting_base_srt(
    qtbot, monkeypatch, tmp_path
) -> None:
    page = _isolated_stop_page(qtbot, monkeypatch)
    media = tmp_path / "mediaA.mp4"
    media.write_bytes(b"RIFF")
    base_output = tmp_path / "mediaA.srt"
    base_output.write_bytes(b"original Whisper subtitles")
    queued_job = {"job_token": "a" * 32, "input": str(media)}
    cleaned = []
    monkeypatch.setattr(
        page, "_cleanup_job_runtime_artifacts", lambda job: cleaned.append(job)
    )
    page._speech_snapshot = {
        "settings": {"task_type": "transcribe", "selected_engine": "whisper_cpp"}
    }
    page._transcription_session_active = True
    page._jobs.clear()
    page._pending_speech_alignments.append(
        {"input": str(media), "base_output": str(base_output), "job": queued_job}
    )
    transcribe_finished = []
    batch_finished = []
    producer_closed = []
    page.transcribe_finished.connect(transcribe_finished.append)
    page.batch_finished.connect(batch_finished.append)
    page.producer_closed.connect(lambda: producer_closed.append(True))

    page._stop()

    assert not page._pending_speech_alignments
    assert page._stop_requested is False
    assert page.status_label.text().startswith("已停止")
    assert base_output.read_bytes() == b"original Whisper subtitles"
    assert cleaned == [queued_job]
    assert transcribe_finished == []
    assert batch_finished == []
    assert producer_closed == [True]


def test_stop_finishes_empty_qwen_speech_session_with_pending_input(
    qtbot, monkeypatch, tmp_path
) -> None:
    page = _isolated_stop_page(qtbot, monkeypatch)
    media = tmp_path / "mediaB.mp4"
    media.write_bytes(b"RIFF")
    page._speech_snapshot = {
        "settings": {"task_type": "transcribe", "selected_engine": "qwen3_asr"}
    }
    page._transcription_session_active = True
    page._jobs.clear()
    page._pending_inputs.append(str(media))
    producer_closed = []
    page.producer_closed.connect(lambda: producer_closed.append(True))

    page._stop()

    assert not page._pending_inputs
    assert page._stop_requested is False
    assert page.status_label.text().startswith("已停止")
    assert producer_closed == [True]


@pytest.mark.parametrize("states,summary", [
    (("done", "done"), "已完成 · 成功 2"),
    (("failed", "failed"), "转录失败 · 失败 2"),
    (("done", "failed"), "已结束 · 成功 1，失败 1"),
])
def test_batch_result_counts_only_current_attempts_and_delivers_successes(qtbot, monkeypatch, tmp_path, states, summary):
    page = _isolated_stop_page(qtbot, monkeypatch)
    page._set_job_state(str(tmp_path / "old.mp4"), "done")
    paths = [str(tmp_path / f"clip{index}.mp4") for index in range(2)]
    page._enqueue_pending_inputs(paths)
    page._pending_inputs.clear()
    page._transcription_session_active = True
    for path, state in zip(paths, states):
        page._set_job_state(path, state)
        if state == "done":
            page._successful_outputs.append(path + ".srt")
    page._finished_count = 2
    delivered = []
    page.batch_finished.connect(delivered.append)
    page._finish_job()
    assert page.status_label.text() == summary
    assert delivered == ([page._successful_outputs] if "done" in states else [])
    page._finish_job()
    assert len(delivered) == (1 if "done" in states else 0)
    page._enqueue_pending_inputs([str(tmp_path / "next.mp4")])
    assert page._total_count == 1 and page._finished_count == 0
    assert not page._attempt_outcomes
    page._pending_inputs.clear()


def test_sample_progress_uses_fixed_audio_denominator_and_cancel_ignores_late_progress(tmp_path):
    host = _ProtocolHost()
    job, _ = _result_job(tmp_path)
    states = []
    host._set_job_state = lambda *args, **kwargs: states.append(kwargs)
    def event(seq, **extra):
        return {"schema_version": 1, "job_id": job["speech_request"].job_id, "seq": seq,
                "type": "progress", "stage": "recognizing", "current": 80000, "total": 160000,
                "sample_rate": 16000, "start_sample": 80000, "end_sample": 96000, **extra}
    host._consume_speech_events(job, [event(1)])
    assert states[-1]["progress"] == 35
    assert "00:05 / 00:10" in states[-1]["detail"]
    assert "00:05–00:06" in states[-1]["detail"]
    job["stop_requested"] = True
    host._consume_speech_events(job, [event(2, current=160000)])
    assert len(states) == 1
