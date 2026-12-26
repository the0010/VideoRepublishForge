"""Synthetic full-track coverage and recovery; no installed models or payloads."""

from contextlib import nullcontext
from dataclasses import asdict, replace
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import wave

import pytest

from subforge_app.speech import AlignmentUnit, AudioWindow, SpeechCancelled, SpeechError
from subforge_app.speech import asr_windowing, qwen_pipeline, worker
from subforge_app.speech.adapters.qwen import QwenASRAdapter, QwenGeneration, generation_evidence
from subforge_app.speech.audio import WaveInfo
from subforge_app.speech.settings import default_speech_settings, normalize_speech_settings
from subforge_app.speech.text_mapping import group_readable_cues, map_units_to_cues, normalized_match_text
from subforge_app.speech.contracts import SourceCue
from tests.test_speech_worker import _request


def _wav(path, seconds):
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        stream.writeframes(b"\x00\x00" * round(seconds * 16000))
    return path


@pytest.mark.parametrize("samples", [4800, 320000, 320001, 16000 * 67, 16000 * 7200])
def test_plan_exact_sample_cover_without_loading_whole_recording(monkeypatch, samples):
    searched = []
    def boundary(_path, lower, upper, preferred, rate):
        searched.append((lower, upper, preferred))
        return min(upper, max(lower, preferred))
    monkeypatch.setattr(asr_windowing, "quiet_boundary", boundary)
    windows = asr_windowing.plan_asr_windows("synthetic", samples)
    asr_windowing.validate_cover(windows, samples)
    assert windows[0].start_sample == 0
    assert windows[-1].end_sample == samples
    assert all(0 < window.end_sample - window.start_sample <= 30 * 16000 for window in windows)
    assert len(windows) <= samples // 16000 + 1


def test_pcm_silence_and_low_voice_are_not_removed(tmp_path):
    path = tmp_path / "quiet.wav"
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        stream.writeframesraw(b"\x00\x00" * (20 * 16000))
        stream.writeframesraw(b"\x01\x00" * 16000)  # Very quiet samples in the middle.
        stream.writeframes(b"\x00\x00" * (22 * 16000))
    with wave.open(str(path), "rb") as stream:
        assert stream.getnframes() == 43 * 16000
    windows = asr_windowing.plan_asr_windows(path, 43 * 16000)
    asr_windowing.validate_cover(windows, 43 * 16000)
    assert len(windows) == 3
    assert asr_windowing.subdivide_window(path, AudioWindow(0, 0, 4800)) is None
    children = asr_windowing.subdivide_window(path, windows[0])
    assert children[0].end_sample == children[1].start_sample
    assert children[0].start_sample == windows[0].start_sample
    assert children[1].end_sample == windows[0].end_sample


def _recognize(tmp_path, adapter, windows, *, cancelled=lambda: False, progress=lambda *a, **k: None):
    path = _wav(tmp_path / "a.wav", windows[-1].end_sample / 16000)
    return qwen_pipeline.recognize(
        adapter, path, windows, context="Names", language="English", inference={"max_new_tokens": 512},
        read_samples=lambda _path, window: window, cancelled=cancelled, progress=progress,
        checkpoint=tmp_path / "qwen-recognition.json", fingerprint="f" * 64,
    )


def test_mixed_batch_commits_success_once_and_only_subdivides_truncated_range(tmp_path, monkeypatch):
    # Isolate batch recovery from the PCM energy-bin boundary policy.
    monkeypatch.setattr(asr_windowing, "quiet_boundary",
                        lambda path, lower, upper, preferred, rate: preferred)
    attempted, progress = [], []
    class Adapter:
        model = SimpleNamespace(max_inference_batch_size=4)
        def transcribe_batch(self, audios, **kwargs):
            assert kwargs == {"context": "Names", "language": "English"}
            results = []
            for window, rate in audios:
                attempted.append((window.start_sample, window.end_sample))
                complete = window.start_sample >= 4 * rate or window.end_sample - window.start_sample <= 2 * rate
                results.append(QwenGeneration("word" if complete else None, "English", complete, 2 if complete else 512, 512))
            return results
    records = _recognize(tmp_path, Adapter(), (AudioWindow(0, 0, 64000), AudioWindow(1, 64000, 128000)),
                         progress=lambda stage, current, total, **kw: progress.append((current, total)))
    qwen_pipeline.validate_records(records, 128000)
    assert attempted.count((64000, 128000)) == 1
    assert len(records) == 3
    assert records[0]["parent_id"] == records[1]["parent_id"] == "0"
    assert [current for current, _ in progress] == sorted(current for current, _ in progress)
    assert {total for _, total in progress} == {128000}
    assert progress[-1] == (128000, 128000)
    assert json.loads((tmp_path / "qwen-recognition.json").read_text(encoding="utf-8"))["complete"] is True


def test_exhausted_token_recovery_never_publishes_truncated_text(tmp_path):
    calls = []
    class Adapter:
        model = SimpleNamespace(max_inference_batch_size=4)
        def transcribe_batch(self, audios, **_kwargs):
            calls.extend(audios)
            return [QwenGeneration(None, None, False, 2, 2) for _ in audios]
    with pytest.raises(SpeechError) as caught:
        _recognize(tmp_path, Adapter(), (AudioWindow(0, 0, 480000),))
    assert caught.value.code == "asr_output_truncated"
    assert len(calls) <= 63
    assert not (tmp_path / "recognized.txt").exists()
    assert json.loads((tmp_path / "qwen-recognition.json").read_text(encoding="utf-8"))["complete"] is False


def test_oom_halves_batch_without_changing_model_or_token_settings(tmp_path):
    sizes = []
    class Adapter:
        model = SimpleNamespace(max_inference_batch_size=8)
        def transcribe_batch(self, audios, **_kwargs):
            sizes.append(len(audios))
            if len(audios) > 1:
                raise RuntimeError("CUDA out of memory")
            return [QwenGeneration("word", "English", True, 2, 512)]
    windows = tuple(AudioWindow(index, index * 16000, (index + 1) * 16000) for index in range(4))
    assert len(_recognize(tmp_path, Adapter(), windows)) == 4
    assert sizes == [4, 2, 1, 1, 1, 1]


def test_cancel_after_generation_wins_over_late_success(tmp_path):
    state = [False]
    class Adapter:
        model = SimpleNamespace(max_inference_batch_size=1)
        def transcribe_batch(self, *_args, **_kwargs):
            state[0] = True
            return [QwenGeneration("late", "English", True, 2, 512)]
    with pytest.raises(SpeechCancelled):
        _recognize(tmp_path, Adapter(), (AudioWindow(0, 0, 16000),), cancelled=lambda: state[0])
    assert not (tmp_path / "recognized.txt").exists()


def _record(index=0, text="word", language="English"):
    return {"segment_id": str(index), "parent_id": None, "root_index": index,
            "start_sample": index * 16000, "end_sample": (index + 1) * 16000, "sample_rate": 16000,
            "text": text, "language": language, "status": "complete", "inference": {},
            "generation": {"eos": True, "tokens": 2, "budget": 512}}


def test_alignment_failure_checkpoint_reuses_successful_windows_without_asr(tmp_path):
    records = [_record(0), _record(1)]
    calls, loads = [], []
    class Aligner:
        def align(self, audio, text, language):
            window, rate = audio
            calls.append(window.index)
            if window.index == 1:
                raise ValueError("synthetic aligner error")
            return (AlignmentUnit(text, .1, .8),)
    def factory():
        loads.append(True)
        return Aligner()
    args = dict(read_samples=lambda _p, window: window, cancelled=lambda: False, progress=lambda *a, **k: None,
                checkpoint=tmp_path / "qwen-alignment.json", fingerprint="f" * 64)
    with pytest.raises(SpeechError, match="已保留"):
        qwen_pipeline.align_records(factory, "audio", records, **args)
    cached = json.loads(args["checkpoint"].read_text(encoding="utf-8"))["aligned"]
    assert list(cached) == ["0"]
    class Recovered:
        def align(self, audio, text, language):
            calls.append(audio[0].index)
            return (AlignmentUnit(text, .2, .9),)
    result = qwen_pipeline.align_records(lambda: Recovered(), "audio", records, cached=cached, **args)
    assert calls == [0, 1, 1]
    assert len(loads) == 1
    assert result[0]["units"] == cached["0"]


def test_readable_unpunctuated_cues_cut_at_real_units_keep_repetition_and_text():
    text = "word " * 40 + "你好你好。"
    parts = ["word"] * 40 + ["你", "好", "你", "好"]
    units = tuple(AlignmentUnit(part, index * .2, index * .2 + .1) for index, part in enumerate(parts))
    mapped, _ = map_units_to_cues((SourceCue("source", text, 0, 10),), units)
    cues = group_readable_cues(text, mapped)
    assert len(cues) > 2
    assert normalized_match_text("".join(cue.text for cue in cues)) == normalized_match_text(text)
    assert all(cue.start in {unit.start for unit in units} and cue.end in {unit.end for unit in units} for cue in cues)
    assert qwen_pipeline.join_texts(["hello", "world", "你好", "世界"]) == "hello world你好世界"


@pytest.mark.parametrize("tokens", [None, 0, 2, 512, 4096])
def test_settings_keep_token_semantics_and_migrate_window_defaults(tokens):
    settings = normalize_speech_settings({"qwen3_asr": {"max_new_tokens": tokens, "max_inference_batch_size": 4}})
    assert settings["qwen3_asr"]["max_new_tokens"] == (tokens or None)
    assert settings["qwen3_asr"]["max_inference_batch_size"] == 4
    assert settings["qwen3_asr"]["windowing"] == {"target_seconds": 20, "max_seconds": 30}
    assert default_speech_settings()["qwen3_asr"]["max_new_tokens"] == 512


def test_generation_evidence_excludes_prompt_and_does_not_accept_padding():
    assert generation_evidence([[100, 151645, 0, 0], [100, 200, 0, 0]], 4) == ((True, 2), (False, 4))


def test_batch_adapter_decodes_only_complete_generated_rows(monkeypatch):
    decoded_rows, loaded = [], []
    class Tensor:
        def __init__(self, rows):
            self.rows, self.shape = rows, (len(rows), len(rows[0]) if rows else 0)
        def __getitem__(self, key):
            if isinstance(key, tuple):
                row_key, columns = key
                return Tensor([row[columns] for row in self.rows[row_key]])
            return Tensor([self.rows[index] for index in key])
        def tolist(self):
            return self.rows
    class Inputs(dict):
        def to(self, _value):
            return self
    class Processor:
        def __call__(self, **kwargs):
            assert kwargs["text"] == ["Names/English"] * 2
            return Inputs(input_ids=Tensor([[42, 151645]] * 2))
        def batch_decode(self, tensor, **kwargs):
            decoded_rows.extend(tensor.tolist())
            return ["hello"]
    generator = SimpleNamespace(device="cuda", dtype="bf16", generate=lambda **kwargs: SimpleNamespace(
        sequences=Tensor([[42, 151645, 100, 151645], [42, 151645, 100, 200]])))
    model = SimpleNamespace(model=generator, processor=Processor(), max_new_tokens=2,
                            _build_text_prompt=lambda context, force_language: context + "/" + force_language)
    torch = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: True, is_bf16_supported=lambda: True),
                            bfloat16="bf16", inference_mode=nullcontext)
    def load(*a, **kwargs):
        loaded.append(kwargs)
        return model
    qwen = SimpleNamespace(Qwen3ASRModel=SimpleNamespace(from_pretrained=load))
    utility = SimpleNamespace(validate_language=lambda value: None,
                              parse_asr_output=lambda value, user_language: (user_language, value))
    monkeypatch.setitem(sys.modules, "qwen_asr.inference.utils", utility)
    adapter = QwenASRAdapter("synthetic", inference_options={"max_new_tokens": 2, "max_inference_batch_size": 4},
                             torch_module=torch, qwen_module=qwen)
    rows = adapter.transcribe_batch([([0.0] * 160, 16000)] * 2, context="Names", language="English")
    assert decoded_rows == [[100, 151645]]
    assert rows == (QwenGeneration("hello", "English", True, 2, 2), QwenGeneration(None, None, False, 2, 2))
    assert loaded == [{"dtype": "bf16", "device_map": "cuda:0", "max_new_tokens": 2, "max_inference_batch_size": 4}]


def test_resume_validates_identity_and_reuses_only_owned_inactive_checkpoints(monkeypatch, tmp_path):
    from subforge_app import local_data_paths
    from whisper_transcribe import temp_cleanup
    root = tmp_path / "speech"
    source = root / ("a" * 32)
    target = root / ("b" * 32)
    source.mkdir(parents=True)
    target.mkdir()
    monkeypatch.setattr(local_data_paths, "SPEECH_TEMP_DIR", root)
    monkeypatch.setattr(temp_cleanup, "pid_is_alive", lambda pid: False)
    records = [_record()]
    fingerprint = "f" * 64
    qwen_pipeline.write_checkpoint(source / "speech-worker-owner.json", {"job_id": source.name, "pid": 123})
    qwen_pipeline.write_checkpoint(source / "qwen-recognition.json", {"schema_version": 1, "fingerprint": fingerprint,
                                  "complete": True, "total_samples": 16000, "records": records})
    request = _request(tmp_path, job_id=target.name, automation={"qwen_resume_job_id": source.name})
    restored, aligned = worker._load_qwen_resume(request, target, fingerprint, 16000)
    assert restored == records and aligned == {}
    with pytest.raises(SpeechError, match="失效"):
        worker._load_qwen_resume(request, target, "e" * 64, 16000)
    monkeypatch.setattr(temp_cleanup, "pid_is_alive", lambda pid: True)
    with pytest.raises(SpeechError):
        worker._load_qwen_resume(request, target, fingerprint, 16000)


def test_empty_transcription_does_not_start_aligner_or_publish(monkeypatch, tmp_path):
    records = [_record(text="")]
    media = tmp_path / "clip.mkv"
    media.write_bytes(b"synthetic")
    monkeypatch.setattr(worker, "_load_qwen_resume", lambda *a: (records, {}))
    monkeypatch.setattr(worker, "_run_stage", lambda *a, **k: pytest.fail("empty audio must not be aligned"))
    with pytest.raises(SpeechError, match="未检测到"):
        worker._qwen_recognize_and_align(_request(tmp_path), tmp_path / "a.wav", WaveInfo(16000, 16000, 1, 2),
                                         tmp_path, tmp_path / "stop", worker._Emitter("test"), tmp_path, "f" * 64)


def test_qwen_result_offsets_each_window_and_media_once(monkeypatch, tmp_path):
    media = tmp_path / "clip.mkv"
    media.write_bytes(b"synthetic")
    request = _request(tmp_path, aligner="qwen3_forced_aligner")
    records = [_record(0, "hello"), _record(1, "world")]
    aligned = {"windows": [{"record": record, "units": [asdict(AlignmentUnit(record["text"], .1, .8))]} for record in records]}
    monkeypatch.setattr(worker, "_qwen_recognize_and_align", lambda *a, **k: (records, aligned))
    info = WaveInfo(16000, 32000, 1, 2)
    result = worker._handle_qwen_transcription(request, tmp_path / "a.wav", info, 7.0, tmp_path,
                                              tmp_path / "stop", worker._Emitter("test"), {"qwen": tmp_path}, {}, {})
    assert result.text == "hello world"
    assert [(unit.start, unit.end) for unit in result.units] == [(7.1, 7.8), (8.1, 8.8)]
    assert [cue.cue_id for cue in result.cues] == ["1", "2"]
    assert [(unit.char_start, unit.char_end) for unit in result.units] == [(0, 5), (6, 11)]
