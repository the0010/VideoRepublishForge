"""Long original-text alignment uses acoustic evidence, independent of old cues."""

from dataclasses import replace

import pytest

from subforge_app.speech import AlignmentUnit, SourceCue, SpeechCancelled, SpeechError
from subforge_app.speech import worker
from subforge_app.speech.audio import WaveInfo
from subforge_app.speech.long_alignment import plan_located_windows
from tests.test_speech_worker import _request


def _words(count=120, leading=0, pause_at=None):
    result = []
    for index in range(count):
        start = leading + index * 3.5 + (310 if pause_at is not None and index >= pause_at else 0)
        result.append(AlignmentUnit(f"chapter{index:04d}", start, start + 1))
    return tuple(result)


def test_full_text_is_partitioned_at_observed_words_with_long_silence():
    observed = _words(120, leading=240, pause_at=55)
    text = " ".join(unit.text for unit in observed)
    windows = plan_located_windows(text, observed, 1200)
    assert len(windows) > 2
    assert "".join(window.cues[0].text for window in windows) == text
    assert windows[0].start_sample == 239 * 16000
    assert windows[-1].end_sample == int((observed[-1].end + 1) * 16000)
    for window in windows:
        assert 0 < window.end_sample - window.start_sample <= 180 * 16000
        first_word = window.cues[0].text.split()[0]
        acoustic = next(unit for unit in observed if unit.text == first_word)
        assert window.start_sample == int(max(0, acoustic.start - 1) * 16000)


def test_small_asr_errors_do_not_change_the_original_text():
    observed = _words()
    text = " ".join(unit.text for unit in observed)
    noisy = tuple(replace(unit, text="mistake") if index in (25, 70) else unit for index, unit in enumerate(observed))
    windows = plan_located_windows(text, noisy, 450)
    assert "".join(window.cues[0].text for window in windows) == text


def test_cjk_text_without_spaces_retains_punctuation_and_all_characters():
    observed = tuple(AlignmentUnit(chr(0x4e00 + index), index * .75, index * .75 + .5) for index in range(700))
    text = "".join(unit.text + ("。" if index % 50 == 49 else "") for index, unit in enumerate(observed))
    windows = plan_located_windows(text, observed, 550)
    assert len(windows) > 2
    assert "".join(window.cues[0].text for window in windows) == text


def test_repeated_or_unrelated_text_is_rejected_instead_of_proportional_timing():
    repeated = tuple(AlignmentUnit("same phrase", i * 4, i * 4 + 2) for i in range(100))
    for text in ("same phrase " * 100, "This is an entirely different script. " * 100):
        with pytest.raises(SpeechError) as caught:
            plan_located_windows(text, repeated, 450)
        assert caught.value.code == "text_location_unreliable"


def test_low_matching_coverage_inside_a_window_is_rejected():
    observed = _words()
    text = " ".join(unit.text for unit in observed)
    changed = tuple(replace(unit, text="unrelatedtext" + str(index)) if 20 <= index <= 45 else unit
                    for index, unit in enumerate(observed))
    with pytest.raises(SpeechError, match="差异过大"):
        plan_located_windows(text, changed, 450)


@pytest.mark.parametrize("as_srt", [True, False])
def test_long_worker_discards_srt_times_locates_all_text_and_uses_aligner_times(monkeypatch, tmp_path, as_srt):
    observed = _words()
    text = " ".join(unit.text for unit in observed)
    cues = tuple(SourceCue(str(index), " ".join(unit.text for unit in observed[index:index + 10]), 9000, 9001)
                 for index in range(0, len(observed), 10)) if as_srt else ()
    request = _request(tmp_path, task_type="align", engine="whisper_cpp", aligner="qwen3_forced_aligner",
                       language="English", text=text, source_cues=cues,
                       automation={"alignment_locator": {"model_id": "qwen3-asr-0.6b", "model_directory": "frozen", "model_revision": "r1"}})
    monkeypatch.setattr(worker, "_model_revision", lambda model, root, revision: (tmp_path, revision))
    calls = []

    def locate(frozen, *_args, **_kwargs):
        assert frozen.model_id == "qwen3-asr-0.6b"
        calls.extend(["qwen_locate_text", "qwen_align_transcriptions"])
        return [], {"synthetic": True}

    monkeypatch.setattr(worker, "_qwen_fingerprint", lambda *a: "f" * 64)
    monkeypatch.setattr(worker, "_qwen_recognize_and_align", locate)
    monkeypatch.setattr(worker, "_mapped_qwen_windows", lambda *a: [(observed, observed)])

    def stage(frozen, name, *_args, **kwargs):
        calls.append(name)
        windows = kwargs["windows"]
        records = []
        for window in windows:
            offset = window.start_sample / 16000
            names = window.cues[0].text.split()
            units = [unit for unit in observed if unit.text in names]
            records.append({"window": worker._serialize_windows((window,))[0],
                            "units": [{"text": unit.text, "start": unit.start + .125 - offset,
                                       "end": unit.end + .25 - offset} for unit in units]})
        return {"windows": records}

    monkeypatch.setattr(worker, "_run_stage", stage)
    info = WaveInfo(sample_rate=16000, sample_count=450 * 16000, channels=1, sample_width=2)
    result = worker._handle_alignment(request, tmp_path / "a.wav", info, 7.0, tmp_path,
                                      tmp_path / "stop", worker._Emitter("test"), {"alignment": tmp_path}, {}, {})
    assert calls == ["qwen_locate_text", "qwen_align_transcriptions", "qwen_align_cues"]
    assert len(result.units) == len(observed)
    assert result.units[0].start == 7.125
    assert result.units[-1].end == observed[-1].end + 7.25
    if as_srt:
        assert [(cue.cue_id, cue.text) for cue in result.cues] == [(cue.cue_id, cue.text) for cue in cues]
    else:
        assert "".join(cue.text for cue in result.cues) == text
    assert result.provenance["window_strategy"] == "asr_located_original_text"


def test_long_worker_requires_installed_locator_and_honors_cancel(monkeypatch, tmp_path):
    info = WaveInfo(sample_rate=16000, sample_count=450 * 16000, channels=1, sample_width=2)
    request = _request(tmp_path, task_type="align", aligner="qwen3_forced_aligner", language="English", text="full script")
    args = (tmp_path / "a.wav", info, 0.0, tmp_path, tmp_path / "stop", worker._Emitter("test"), {"alignment": tmp_path}, {}, {})
    with pytest.raises(SpeechError) as caught:
        worker._handle_alignment(request, *args)
    assert caught.value.code == "alignment_locator_required"
    request = replace(request, automation={"alignment_locator": {"model_id": "qwen3-asr-0.6b"}})
    monkeypatch.setattr(worker, "_model_revision", lambda *args: (tmp_path, "r1"))

    def cancel(*_args, **_kwargs):
        (tmp_path / "stop").touch()
        return {"units": []}

    monkeypatch.setattr(worker, "_qwen_fingerprint", lambda *a: "f" * 64)
    monkeypatch.setattr(worker, "_qwen_recognize_and_align", lambda *a, **k: ([], cancel()))
    with pytest.raises(SpeechCancelled):
        worker._handle_alignment(request, *args)


def test_locator_stage_reads_every_audio_window_and_passes_frozen_parameters(monkeypatch, tmp_path):
    from subforge_app.speech import audio, inference_stage
    from subforge_app.speech.adapters import qwen
    from subforge_app.speech.windowing import fixed_windows

    request = _request(tmp_path, task_type="align", aligner="qwen3_forced_aligner", language="English",
                       aligner_directory="aligner", context="Names", automation={"qwen_inference": {"max_new_tokens": 1024}})
    windows = fixed_windows(41 * 16000, 20)
    reads, calls = [], []

    def read(_path, window):
        reads.append((window.start_sample, window.end_sample))
        return [window.index]

    class Adapter:
        model = type("Model", (), {"max_inference_batch_size": 1})()

        def __init__(self, root, **kwargs):
            assert root == request.model_directory
            assert kwargs["inference_options"] == {"max_new_tokens": 1024}
            assert "aligner_directory" not in kwargs

        def transcribe_batch(self, audio, **kwargs):
            calls.append(kwargs)
            return (qwen.QwenGeneration("word", "English", True, 2, 1024),)

    monkeypatch.setattr(inference_stage, "_prepare_runtime", lambda _config: tmp_path)
    monkeypatch.setattr(audio, "read_window_samples", read)
    monkeypatch.setattr(qwen, "QwenASRAdapter", Adapter)
    config = {"request": worker.request_to_payload(request), "stage": "qwen_locate_text",
              "audio_path": str(tmp_path / "a.wav"), "windows": worker._serialize_windows(windows),
              "output_path": str(tmp_path / "result.json"), "fingerprint": "f" * 64}
    result = inference_stage._run_stage(config)
    assert reads == [(0, 320000), (320000, 640000), (640000, 656000)]
    assert [record["start_sample"] for record in result["transcriptions"]] == [0, 320000, 640000]
    assert calls == [{"context": "Names", "language": "English"}] * 3


def test_locator_stage_cancellation_stops_before_the_next_audio_window(monkeypatch, tmp_path):
    from subforge_app.speech import audio, inference_stage
    from subforge_app.speech.adapters import qwen
    from subforge_app.speech.windowing import fixed_windows

    stop = tmp_path / "stop"
    request = _request(tmp_path, aligner="qwen3_forced_aligner", language="English")
    reads = []

    class Adapter:
        model = type("Model", (), {"max_inference_batch_size": 1})()

        def __init__(self, *_args, **_kwargs):
            pass

        def transcribe_batch(self, *_args, **_kwargs):
            stop.touch()
            return (qwen.QwenGeneration("word", "English", True, 2, 512),)

    monkeypatch.setattr(inference_stage, "_prepare_runtime", lambda _config: tmp_path)
    monkeypatch.setattr(audio, "read_window_samples", lambda _path, window: reads.append(window.index))
    monkeypatch.setattr(qwen, "QwenASRAdapter", Adapter)
    config = {"request": worker.request_to_payload(request), "stage": "qwen_locate_text",
              "audio_path": "a.wav", "stop_file": str(stop),
              "windows": worker._serialize_windows(fixed_windows(41 * 16000, 20)),
              "output_path": str(tmp_path / "result.json"), "fingerprint": "f" * 64}
    with pytest.raises(SpeechCancelled):
        inference_stage._run_stage(config)
    assert reads == [0]
