from __future__ import annotations

import json
import csv
import io
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from subforge_app.speech import AlignmentUnit, SourceCue, SpeechCancelled, SpeechError, SpeechJobRequest, SpeechResult
from subforge_app.speech import audio, worker
from subforge_app.speech.adapters import qwen as qwen_adapter
from subforge_app.speech.output import (
    output_path_for,
    parse_srt,
    publish_result,
    validate_output_capability,
)
from subforge_app.speech.protocol import SpeechEventReader, SpeechProtocolError


class _FakeCuda:
    @staticmethod
    def is_available() -> bool:
        return True

    @staticmethod
    def is_bf16_supported() -> bool:
        return True


class _FakeTorch:
    cuda = _FakeCuda()
    bfloat16 = object()


def _request(tmp_path: Path, **overrides) -> SpeechJobRequest:
    values = {
        "job_id": "f" * 32,
        "media_path": str(tmp_path / "clip.mkv"),
        "task_type": "transcribe",
        "engine": "qwen3_asr",
        "model_id": "qwen3-asr-0.6b",
        "aligner": "none",
        "language": None,
        "context": "",
        "model_directory": str(tmp_path / "qwen-model"),
        "aligner_directory": "",
        "runtime_directory": str(tmp_path / "qwen-runtime"),
        "alignment_runtime_directory": "",
        "text_path": "",
        "text": "",
        "output_directory": str(tmp_path / "out"),
        "output_format": "txt",
        "audio_track": 0,
        "source_cues": (),
        "runtime_lock_digest": "",
        "model_revision": "",
        "aligner_revision": "",
        "automation": {},
    }
    values.update(overrides)
    return SpeechJobRequest(**values)


def _event(job_id: str, seq: int, event_type: str, **payload) -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "job_id": job_id,
            "seq": seq,
            "type": event_type,
            **payload,
        },
        separators=(",", ":"),
    ) + "\n"


def test_event_reader_accepts_fragmented_jsonl_and_absolute_result_paths(tmp_path):
    reader = SpeechEventReader("job-1")
    path = str((tmp_path / "result.srt").resolve())
    first = _event("job-1", 1, "started")
    result = _event("job-1", 4, "result", outputs=[path])

    assert reader.feed(first[:8]) == []
    assert reader.feed(first[8:] + result) == [
        json.loads(first),
        json.loads(result),
    ]
    reader.finish()


@pytest.mark.parametrize(
    "records",
    [
        [_event("other-job", 1, "started")],
        [_event("job-1", 1, "started", schema_version=0)],
        [_event("job-1", 1, "started"), _event("job-1", 1, "cancelled")],
        [_event("job-1", 1, "result", outputs=["relative.srt"])],
        [_event("job-1", 1, "result", outputs=[])],
        [_event("job-1", 1, "result", outputs=["C:\\out.srt", "C:\\out.srt"])],
    ],
)
def test_event_reader_rejects_mixed_old_duplicate_and_invalid_result_records(records):
    reader = SpeechEventReader("job-1")
    for record in records[:-1]:
        reader.feed(record)
    with pytest.raises(SpeechProtocolError):
        reader.feed(records[-1])


def test_event_reader_rejects_truncated_final_record():
    reader = SpeechEventReader("job-1")
    reader.feed('{"schema_version":1,"job_id":"job-1"')
    with pytest.raises(SpeechProtocolError, match="truncated"):
        reader.finish()


@pytest.mark.serial
@pytest.mark.skipif(os.name != "nt", reason="Windows process liveness must not use os.kill")
def test_windows_speech_output_process_liveness_never_calls_os_kill(monkeypatch):
    from subforge_app.speech import output

    def forbidden_kill(*_args, **_kwargs):
        raise AssertionError("os.kill(pid, 0) can terminate a live process on Windows")

    monkeypatch.setattr(output.os, "kill", forbidden_kill)
    assert output._pid_is_alive(os.getpid())


def test_request_round_trip_keeps_complete_frozen_fields(tmp_path):
    request = _request(
        tmp_path,
        source_cues=(SourceCue("A", "first\nsecond", 0.0, 1.25),),
        automation={"ffmpeg_path": str(tmp_path / "tools" / "ffmpeg.exe")},
    )
    request_path = tmp_path / "request.json"
    worker.write_request(request_path, request)

    loaded = worker.read_request(request_path)

    assert loaded == request
    document = json.loads(request_path.read_text(encoding="utf-8"))
    document["unexpected"] = True
    request_path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(SpeechError, match="schema"):
        worker.read_request(request_path)


@pytest.mark.serial
def test_bootstrap_isolated_protocol_stdout_is_utf8_even_with_host_encoding_env(tmp_path):
    request = _request(tmp_path, job_id="任务-编码")
    request_path = tmp_path / "request.json"
    worker.write_request(request_path, request)
    stop_path = tmp_path / "stop.flag"
    bootstrap = Path(worker.__file__).with_name("worker_bootstrap.py").resolve()
    environment = os.environ.copy()
    environment["PYTHONIOENCODING"] = "ascii"
    environment["PYTHONUTF8"] = "0"

    completed = subprocess.run(
        [sys.executable, "-I", "-S", str(bootstrap), str(request_path), str(stop_path)],
        cwd=tmp_path,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=False,
    )
    output = completed.stdout.decode("utf-8")
    reader = SpeechEventReader(request.job_id)
    events = reader.feed(output)
    reader.finish()

    assert completed.returncode == 2
    assert [event["type"] for event in events] == ["started", "error"]
    assert events[0]["job_id"] == "任务-编码"


def test_qwen_no_align_calls_official_defaults_without_timestamp_keyword():
    captured = {}

    class _Model:
        def transcribe(self, **kwargs):
            captured["transcribe"] = kwargs
            return [SimpleNamespace(text="hello", language="English", time_stamps=None)]

    class _Qwen:
        class Qwen3ASRModel:
            @staticmethod
            def from_pretrained(path, **kwargs):
                captured["load"] = (path, kwargs)
                return _Model()

    adapter = qwen_adapter.QwenASRAdapter(
        "C:/models/qwen",
        torch_module=_FakeTorch,
        qwen_module=_Qwen,
    )
    result = adapter.transcribe("C:/audio.wav", context="names", language="English")

    assert captured["load"] == (
        str(Path("C:/models/qwen")),
        {"dtype": _FakeTorch.bfloat16, "device_map": "cuda:0"},
    )
    assert captured["transcribe"] == {
        "audio": "C:/audio.wav",
        "context": "names",
        "language": "English",
    }
    assert result.text == "hello"
    assert result.units == ()


def test_qwen_integrated_alignment_passes_only_the_pinned_aligner_arguments():
    captured = {}

    class _Model:
        def transcribe(self, **kwargs):
            captured["transcribe"] = kwargs
            item = SimpleNamespace(text="hello", start_time=0.0, end_time=0.7)
            return [
                SimpleNamespace(
                    text="hello",
                    language="English",
                    time_stamps=SimpleNamespace(items=[item]),
                )
            ]

    class _Qwen:
        class Qwen3ASRModel:
            @staticmethod
            def from_pretrained(path, **kwargs):
                captured["load"] = (path, kwargs)
                return _Model()

    adapter = qwen_adapter.QwenASRAdapter(
        "C:/models/asr",
        aligner_directory="C:/models/aligner",
        torch_module=_FakeTorch,
        qwen_module=_Qwen,
    )
    result = adapter.transcribe("C:/audio.wav", context="", language=None, timed=True)

    assert captured["load"] == (
        str(Path("C:/models/asr")),
        {
            "dtype": _FakeTorch.bfloat16,
            "device_map": "cuda:0",
            "forced_aligner": str(Path("C:/models/aligner")),
            "forced_aligner_kwargs": {
                "dtype": _FakeTorch.bfloat16,
                "device_map": "cuda:0",
            },
        },
    )
    assert captured["transcribe"]["return_time_stamps"] is True
    assert set(captured["transcribe"]) == {
        "audio",
        "context",
        "language",
        "return_time_stamps",
    }
    assert result.units == (AlignmentUnit("hello", 0.0, 0.7),)


def test_qwen_returned_exception_object_is_not_treated_as_text():
    class _Model:
        def transcribe(self, **kwargs):
            return ValueError("private inference details")

    class _Qwen:
        class Qwen3ASRModel:
            @staticmethod
            def from_pretrained(path, **kwargs):
                return _Model()

    adapter = qwen_adapter.QwenASRAdapter(
        "C:/models/asr", torch_module=_FakeTorch, qwen_module=_Qwen
    )

    with pytest.raises(SpeechError, match="exception") as error:
        adapter.transcribe("C:/audio.wav")
    assert "private inference details" not in str(error.value)


class _TokenRows:
    """Minimal tensor boundary so generation checks need no installed runtime."""

    def __init__(self, rows):
        self.rows = rows
        self.shape = (len(rows), len(rows[0]))

    def __getitem__(self, indices):
        rows, columns = indices
        return _TokenRows([row[columns] for row in self.rows[rows]])

    def tolist(self):
        return self.rows


@pytest.mark.parametrize("timed", [False, True])
@pytest.mark.parametrize(
    "rows,truncated",
    [
        ([[42, 151645, 100, 200]], True),  # Header-only max_new_tokens=2.
        ([[42, 151645, 100, 151645]], False),  # EOS at the budget boundary.
        ([[42, 151645, 151643]], False),  # Early EOS / silence.
        ([[42, 151645, 100, 151643], [42, 151645, 100, 200]], True),
        ([[42, 151645, 151645, 151643], [42, 151645, 100, 151645]], False),
    ],
)
def test_qwen_token_budget_is_checked_before_decode_alignment_and_merge(rows, truncated, timed):
    completed = []

    class Generator:
        def generate(self, **kwargs):
            assert kwargs["max_new_tokens"] == 2
            return SimpleNamespace(sequences=_TokenRows(rows))

    generator = Generator()

    class Model:
        model = generator
        max_new_tokens = 2

        def transcribe(self, **kwargs):
            self.model.generate(input_ids=_TokenRows([[42, 151645]]), max_new_tokens=2)
            completed.append("decode-and-align")
            return [SimpleNamespace(text="hello", language="English", time_stamps=None)]

    qwen = SimpleNamespace(Qwen3ASRModel=SimpleNamespace(from_pretrained=lambda *a, **k: Model()))
    adapter = qwen_adapter.QwenASRAdapter(
        "model", aligner_directory="aligner" if timed else None,
        inference_options={"max_new_tokens": 2}, torch_module=_FakeTorch, qwen_module=qwen,
    )
    if truncated:
        with pytest.raises(SpeechError, match="4096") as caught:
            adapter.transcribe("audio.wav", timed=timed)
        assert caught.value.code == "asr_output_truncated"
        assert completed == []
        from subforge_app.speech.inference_stage import _classify_stage_error
        assert _classify_stage_error(caught.value, "qwen_transcribe") == (
            "asr_output_truncated", caught.value.message, False,
        )
    else:
        assert adapter.transcribe("audio.wav", timed=timed).text == "hello"
        assert completed == ["decode-and-align"]
    assert "generate" not in vars(generator)


def test_qwen_generation_guard_restores_existing_override_on_model_failure():
    def failing_generate(**kwargs):
        raise RuntimeError("model failure")

    generator = SimpleNamespace(generate=failing_generate)

    class Model:
        model = generator

        def transcribe(self, **kwargs):
            return self.model.generate()

    qwen = SimpleNamespace(Qwen3ASRModel=SimpleNamespace(from_pretrained=lambda *a, **k: Model()))
    adapter = qwen_adapter.QwenASRAdapter("model", torch_module=_FakeTorch, qwen_module=qwen)
    with pytest.raises(RuntimeError, match="model failure"):
        adapter.transcribe("audio.wav")
    assert generator.generate is failing_generate


def test_qwen_standalone_aligner_requires_language_and_uses_default_call_shape():
    captured = {}

    class _Aligner:
        def align(self, **kwargs):
            captured["align"] = kwargs
            item = SimpleNamespace(text="hello", start_time=0.1, end_time=0.8)
            return [SimpleNamespace(items=[item])]

    class _Qwen:
        class Qwen3ForcedAligner:
            @staticmethod
            def from_pretrained(path, **kwargs):
                captured["load"] = (path, kwargs)
                return _Aligner()

    adapter = qwen_adapter.QwenForcedAlignerAdapter(
        "C:/models/aligner", torch_module=_FakeTorch, qwen_module=_Qwen
    )
    with pytest.raises(SpeechError, match="supported language"):
        adapter.align([0.0], "hello", "")
    units = adapter.align([0.0], "hello", "English")

    assert captured["load"] == (
        str(Path("C:/models/aligner")),
        {"dtype": _FakeTorch.bfloat16, "device_map": "cuda:0"},
    )
    assert captured["align"] == {
        "audio": [0.0],
        "text": "hello",
        "language": "English",
    }
    assert units == (AlignmentUnit("hello", 0.1, 0.8),)


def test_ffmpeg_command_selects_track_and_does_not_apply_gain_or_padding():
    command = audio.build_ffmpeg_decode_args(
        "D:/tools/ffmpeg.exe",
        "D:/media/clip.mkv",
        2,
        "D:/scratch/audio.wav",
    )

    assert command[command.index("-map") + 1] == "0:a:2"
    assert command[command.index("-ac") + 1] == "1"
    assert command[command.index("-ar") + 1] == "16000"
    assert command[command.index("-c:a") + 1] == "pcm_s16le"
    assert not any("volume" in item or "pad" in item for item in command)
    assert "-af" not in command


def test_ffprobe_records_audio_offset_from_video_origin(monkeypatch):
    payload = {
        "streams": [
            {"index": 0, "codec_type": "video", "start_time": "1.250000"},
            {"index": 1, "codec_type": "audio", "start_time": "1.500000"},
            {"index": 2, "codec_type": "audio", "start_time": "0.750000"},
        ],
        "format": {"start_time": "0.750000"},
    }
    monkeypatch.setattr(
        audio.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps(payload)
        ),
    )

    timing = audio.probe_media_timing("ffprobe.exe", "clip.mkv", 1)

    assert timing.audio_stream_count == 2
    assert timing.selected_stream_index == 2
    assert timing.audio_stream_start == 0.75
    assert timing.media_origin == 1.25
    assert timing.audio_offset == -0.5
    assert timing.origin_kind == "declared_stream_timestamps"


def test_ffprobe_uses_explicit_sample_zero_for_single_timestamp_free_audio(monkeypatch):
    payload = {
        "streams": [{"index": 0, "codec_type": "audio"}],
        "format": {},
    }
    monkeypatch.setattr(
        audio.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps(payload)
        ),
    )

    timing = audio.probe_media_timing("ffprobe.exe", "voice.wav", 0)

    assert timing.audio_stream_start == 0.0
    assert timing.media_origin == 0.0
    assert timing.audio_offset == 0.0
    assert timing.origin_kind == "audio_samples_zero"


def test_ffprobe_blocks_when_timing_origin_cannot_be_established(monkeypatch):
    payload = {
        "streams": [
            {"index": 0, "codec_type": "video"},
            {"index": 1, "codec_type": "audio"},
        ],
        "format": {},
    }
    monkeypatch.setattr(
        audio.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps(payload)
        ),
    )

    with pytest.raises(SpeechError, match="offset"):
        audio.probe_media_timing("ffprobe.exe", "clip.mkv", 0)


def test_srt_parser_preserves_ids_text_and_line_breaks():
    parsed = parse_srt(
        "alpha\n00:00:01,125 --> 00:00:02,250\nfirst line\nsecond line\n\n"
        "speaker-B\n00:00:03,000 --> 00:00:04,000\nlast cue\n"
    )

    assert parsed == (
        SourceCue("alpha", "first line\nsecond line", 1.125, 2.25),
        SourceCue("speaker-B", "last cue", 3.0, 4.0),
    )


@pytest.mark.parametrize(
    "content",
    [
        "1\n00:00:01.000 --> 00:00:02.000\ncaption",
        "1\n00:00:03,000 --> 00:00:02,000\ncaption",
        "1\n00:00:01,00 --> 00:00:02,000\ncaption",
    ],
)
def test_srt_parser_rejects_malformed_timestamps(content):
    with pytest.raises(ValueError):
        parse_srt(content)


def test_token_overflow_in_whole_cue_is_diagnosed_without_splitting():
    from subforge_app.speech.windowing import plan_cue_windows

    cue = SourceCue("original-id", "one sentence that must stay together", 0.0, 5.0)

    with pytest.raises(ValueError, match="token limit"):
        plan_cue_windows(
            (cue,),
            duration=10.0,
            max_seconds=30,
            token_counter=lambda text: 449,
            max_tokens=448,
        )


def test_windowed_text_mapping_adds_sample_and_character_offsets_once():
    cue_a = SourceCue("A", "hi", 0.0, 1.0)
    cue_b = SourceCue("B", "hi", 1.0, 2.0)
    stage_result = {
        "windows": [
            {
                "window": {
                    "index": 0,
                    "start_sample": 0,
                    "end_sample": 16_000,
                    "sample_rate": 16_000,
                    "cues": [
                        {"cue_id": "A", "text": "hi", "start": 0.0, "end": 1.0}
                    ],
                },
                "units": [{"text": "hi", "start": 0.1, "end": 0.5}],
            },
            {
                "window": {
                    "index": 1,
                    "start_sample": 16_000,
                    "end_sample": 32_000,
                    "sample_rate": 16_000,
                    "cues": [
                        {"cue_id": "B", "text": "hi", "start": 1.0, "end": 2.0}
                    ],
                },
                "units": [{"text": "hi", "start": 0.1, "end": 0.5}],
            },
        ]
    }

    units, cues, _raw = worker._timed_result_from_windows(stage_result, (cue_a, cue_b))

    assert [(unit.start, unit.end) for unit in units] == [(0.1, 0.5), (1.1, 1.5)]
    assert [(unit.char_start, unit.char_end) for unit in units] == [(0, 2), (2, 4)]
    assert [unit.cue_id for unit in units] == ["A", "B"]
    assert [cue.cue_id for cue in cues] == ["A", "B"]


def test_punctuationless_windows_keep_separate_global_cues():
    cues = worker._group_window_punctuation(
        ["first window", "second window"],
        [
            (AlignmentUnit("first", 0.1, 0.3), AlignmentUnit("window", 0.4, 0.8)),
            (AlignmentUnit("second", 0.1, 0.3), AlignmentUnit("window", 0.4, 0.8)),
        ],
    )

    assert [cue.cue_id for cue in cues] == ["1", "2"]
    assert [cue.text for cue in cues] == ["first window", "second window"]


def test_qwen_no_alignment_rejects_timed_output_format(tmp_path):
    request = _request(tmp_path, output_format="srt")

    with pytest.raises(SpeechError, match="TXT or JSON"):
        validate_output_capability(request, SpeechResult("hello", "English"))


def test_csv_prefers_raw_alignment_units_without_rounding_or_dropping_zero_duration():
    from subforge_app.speech.exporters import render_result

    result = SpeechResult(
        "hello",
        "English",
        units=(
            AlignmentUnit(
                "hello",
                0.123456789,
                0.123456789,
                char_start=2,
                char_end=7,
                cue_id="original-ID",
                window_index=4,
            ),
        ),
        cues=(SourceCue("original-ID", "hello", 0.1, 0.8),),
    )

    rows = list(csv.DictReader(io.StringIO(render_result(result, "csv"))))

    assert len(rows) == 1
    assert rows[0]["cue_id"] == "original-ID"
    assert rows[0]["start"] == repr(0.123456789)
    assert rows[0]["end"] == repr(0.123456789)
    assert rows[0]["char_start"] == "2"
    assert rows[0]["char_end"] == "7"
    assert rows[0]["window_index"] == "4"


def test_existing_output_is_avoided_and_dotted_suffix_is_preserved(tmp_path):
    request = _request(tmp_path)
    target = output_path_for(request)
    target.parent.mkdir(parents=True)
    target.write_text("existing", encoding="utf-8")

    published = publish_result(request, SpeechResult("fresh", "English"))

    assert published.name == "clip.qwen3-asr-0.6b_2.txt"
    assert target.read_text(encoding="utf-8") == "existing"
    assert published.read_text(encoding="utf-8") == "fresh"


def test_alignment_cannot_overwrite_selected_source_text(tmp_path):
    request = _request(
        tmp_path,
        task_type="align",
        engine="whisper_cpp",
        aligner="qwen3_forced_aligner",
        output_format="srt",
    )
    source = output_path_for(request)
    source.parent.mkdir(parents=True)
    source.write_text("source", encoding="utf-8")
    request = SpeechJobRequest(
        **{
            **worker.request_to_payload(request),
            "text_path": str(source),
        }
    )
    result = SpeechResult(
        "hello",
        None,
        (AlignmentUnit("hello", 0.0, 0.5),),
        (SourceCue("1", "hello", 0.0, 0.5),),
    )

    with pytest.raises(SpeechError, match="source text"):
        publish_result(request, result)
    assert source.read_text(encoding="utf-8") == "source"


def test_cancel_before_atomic_commit_cleans_lock_and_temporary_file(tmp_path):
    request = _request(tmp_path)
    target = output_path_for(request)
    callback_count = 0

    def cancelled_after_temp_write():
        nonlocal callback_count
        callback_count += 1
        return callback_count == 4

    with pytest.raises(SpeechCancelled):
        publish_result(
            request,
            SpeechResult("fresh", "English"),
            cancelled=cancelled_after_temp_write,
        )

    assert not target.exists()
    assert not target.with_name(target.name + ".whisper.lock").exists()
    assert not list(target.parent.glob("subforge-whisper-*.tmp_whisper"))


def test_worker_uses_canonical_qwen_aligner_kind_for_default_composition(monkeypatch, tmp_path):
    request = _request(
        tmp_path,
        aligner="qwen3_forced_aligner",
        aligner_directory=str(tmp_path / "aligner"),
        alignment_runtime_directory=str(tmp_path / "qwen-runtime"),
        runtime_lock_digest="primary-lock",
        model_revision="asr-revision",
        aligner_revision="aligner-revision",
    )
    calls = []

    def model_revision(model_id, directory, expected):
        calls.append((model_id, directory, expected))
        return Path(directory), expected

    profiles = []
    monkeypatch.setattr(worker, "_model_revision", model_revision)

    def runtime_snapshot(value):
        profiles.extend(worker._runtime_profiles(value))
        return {"qwen": Path(value.runtime_directory)}, {"qwen-transformers-4.57.6": "primary-lock"}

    monkeypatch.setattr(worker, "_validate_runtime_snapshot", runtime_snapshot)
    revisions, _paths, _digests, model_paths = worker._preflight_request(request)

    assert [item[0] for item in calls] == [
        "qwen3-asr-0.6b",
        "qwen3-forced-aligner-0.6b",
    ]
    assert profiles == [
        ("qwen", worker.QWEN_RUNTIME_PROFILE, request.runtime_directory)
    ]
    assert revisions == {"model": "asr-revision", "aligner": "aligner-revision"}
    assert set(model_paths) == {"model_directory", "aligner_directory"}


def test_managed_model_revision_comes_from_receipt_helper_not_directory_name(monkeypatch, tmp_path):
    from subforge_app.components import speech_models

    received = []
    resolved_root = tmp_path / "opaque-package-folder"
    resolved_root.mkdir()

    def validate(model_id, path):
        received.append(("validate", model_id, str(path)))
        return resolved_root

    def revision(model_id, path):
        received.append(("revision", model_id, str(path)))
        return "managed-revision-2"

    monkeypatch.setattr(speech_models, "validate_resolved_model_directory", validate)
    monkeypatch.setattr(speech_models, "resolved_model_revision", revision)
    model_path, actual = worker._model_revision(
        "qwen3-asr-0.6b", str(tmp_path / "not-the-revision-name"), "managed-revision-2"
    )

    assert actual == "managed-revision-2"
    assert model_path == resolved_root.resolve()
    assert received[0][1] == received[1][1] == "qwen3-asr-0.6b"


def test_short_srt_ignores_old_times_and_outputs_qwen_times(monkeypatch, tmp_path):
    cue = SourceCue("A", "hello", 900.0, 901.0)
    request = _request(tmp_path, task_type="align", aligner="qwen3_forced_aligner", language="English", source_cues=(cue,))

    def stage(*_args, **kwargs):
        cues = kwargs["cues"]
        assert [(item.start, item.end) for item in cues] == [(0.0, 10.0)]
        return {"windows": [{"window": {"index": 0, "start_sample": 0, "end_sample": 160_000, "sample_rate": 16_000,
                            "cues": [{"cue_id": "A", "text": "hello", "start": 0.0, "end": 10.0}]},
                            "units": [{"text": "hello", "start": 1.25, "end": 2.75}]}]}

    monkeypatch.setattr(worker, "_run_stage", stage)
    info = audio.WaveInfo(sample_rate=16000, channels=1, sample_width=2, sample_count=160_000)
    result = worker._handle_alignment(request, tmp_path / "audio.wav", info, 0.0, tmp_path, tmp_path / "stop", worker._Emitter("test"), {"alignment": tmp_path}, {}, {})
    assert result.cues == (SourceCue("A", "hello", 1.25, 2.75),)
    assert cue.start == 900.0
