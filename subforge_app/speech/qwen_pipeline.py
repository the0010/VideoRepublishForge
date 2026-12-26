"""Application-managed Qwen recognition and alignment, independent of Qt."""

from __future__ import annotations

from collections import deque
from dataclasses import asdict
import json
import os
from pathlib import Path
import unicodedata

from .asr_windowing import check_cancelled, subdivide_window, validate_cover
from .contracts import AlignmentUnit, AudioWindow, SourceCue, SpeechError


def has_voice_text(text):
    from .text_mapping import normalized_match_text
    return any(unicodedata.category(character)[0] in ("L", "N") for character in normalized_match_text(text))


def write_checkpoint(path: Path, value) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def join_texts(texts) -> str:
    """Separate Latin words without inserting spaces between CJK characters."""
    result = ""
    for text in texts:
        if not text:
            continue
        if result and not result[-1].isspace() and not text[0].isspace():
            last_word = result.rstrip(".,!?;:\"'”’)]}")
            if last_word and last_word[-1].isascii() and last_word[-1].isalnum() and text[0].isascii() and text[0].isalnum():
                result += " "
        result += text
    return result


def record_window(record) -> AudioWindow:
    return AudioWindow(record["root_index"], record["start_sample"], record["end_sample"], record["sample_rate"])


def validate_records(records, total_samples: int) -> tuple[AudioWindow, ...]:
    if not isinstance(records, list) or type(total_samples) is not int or total_samples < 0:
        raise ValueError("recognition checkpoint must contain a list")
    ids = set()
    for record in records:
        if (not isinstance(record, dict) or not isinstance(record.get("segment_id"), str)
                or record["segment_id"] in ids or record.get("status") != "complete"
                or type(record.get("root_index")) is not int or record["root_index"] < 0
                or type(record.get("sample_rate")) is not int or record["sample_rate"] != 16000
                or not isinstance(record.get("text"), str)
                or (record.get("language") is not None and not isinstance(record["language"], str))):
            raise ValueError("invalid recognition checkpoint")
        from .settings import qwen_inference_options
        qwen_inference_options(record.get("inference"))
        evidence = record.get("generation")
        if (not isinstance(evidence, dict) or evidence.get("eos") is not True
                or type(evidence.get("tokens")) is not int or type(evidence.get("budget")) is not int
                or not 1 <= evidence["tokens"] <= evidence["budget"]):
            raise ValueError("recognition checkpoint lacks completion evidence")
        ids.add(record["segment_id"])
    windows = tuple(record_window(record) for record in records)
    validate_cover(windows, total_samples)
    if any(window.end_sample - window.start_sample > 30 * window.sample_rate for window in windows):
        raise ValueError("recognition checkpoint exceeds window limit")
    return windows


def _oom(error: Exception) -> bool:
    return "outofmemory" in type(error).__name__.casefold() or "cuda out of memory" in str(error).casefold()


def recognize(adapter, audio_path: Path, windows, *, context, language, inference,
              read_samples, cancelled, progress, checkpoint: Path, fingerprint: str):
    """Each successful leaf is committed once; only incomplete rows subdivide."""
    total = sum(window.end_sample - window.start_sample for window in windows)
    validate_cover(windows, total)
    pending = deque((str(window.index), None, window, 0) for window in windows)
    attempts = {window.index: 0 for window in windows}
    records = []
    completed = 0
    batch_size = min(32, max(1, getattr(adapter.model, "max_inference_batch_size", 32) or 32))

    def save(complete=False):
        records.sort(key=lambda record: record["start_sample"])
        text = join_texts(record["text"] for record in records)
        if text.strip():
            destination = checkpoint.parent / "recognized.txt"
            temporary = destination.with_suffix(".txt.tmp")
            with temporary.open("w", encoding="utf-8", newline="") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
        write_checkpoint(checkpoint, {"schema_version": 1, "fingerprint": fingerprint,
                                     "complete": complete, "total_samples": total, "records": records})

    while pending:
        check_cancelled(cancelled)
        batch = [pending.popleft() for _ in range(min(batch_size, len(pending)))]
        for _, _, window, _ in batch:
            if attempts[window.index] >= 63:
                raise SpeechError("asr_output_truncated", f"Qwen 在 {window.start_sample / 16000:.2f}–{window.end_sample / 16000:.2f} 秒的细分尝试已达 63 次；请适当提高最大生成 token 后重试。")
            attempts[window.index] += 1
        first = batch[0][2]
        progress("recognizing", completed, total, sample_rate=16000,
                 start_sample=first.start_sample, end_sample=first.end_sample,
                 segments_done=len(records), segments_total=len(records) + len(pending) + len(batch))
        audios = [(read_samples(audio_path, entry[2]), entry[2].sample_rate) for entry in batch]
        check_cancelled(cancelled)
        try:
            outcomes = adapter.transcribe_batch(audios, context=context, language=language)
        except Exception as error:
            if not _oom(error) or len(batch) == 1:
                if _oom(error):
                    raise SpeechError("gpu_out_of_memory", f"Qwen 单段推理显存不足（{first.start_sample / 16000:.2f}–{first.end_sample / 16000:.2f} 秒）；请释放显存后重试。") from None
                raise
            batch_size = max(1, len(batch) // 2)
            # Resource retries are separately bounded by halving the batch.
            for _, _, window, _ in batch:
                attempts[window.index] -= 1
            pending.extendleft(reversed(batch))
            continue
        finally:
            del audios
        check_cancelled(cancelled)
        if len(outcomes) != len(batch):
            raise ValueError("Qwen batch result count changed")
        failed = []
        for (segment_id, parent_id, window, depth), outcome in zip(batch, outcomes):
            if outcome.complete:
                if not isinstance(outcome.text, str):
                    raise ValueError("complete generation has no text")
                records.append({"segment_id": segment_id, "parent_id": parent_id,
                                "root_index": window.index, "start_sample": window.start_sample,
                                "end_sample": window.end_sample, "sample_rate": window.sample_rate,
                                "text": outcome.text, "language": outcome.language, "status": "complete",
                                "generation": {"eos": True, "tokens": outcome.generated_tokens, "budget": outcome.budget},
                                "inference": dict(inference)})
                completed += window.end_sample - window.start_sample
            else:
                failed.append((segment_id, window, depth, outcome.budget))
        save()
        progress("recognizing", completed, total, sample_rate=16000,
                 segments_done=len(records), segments_total=len(records) + len(pending) + len(failed))
        for segment_id, window, depth, budget in reversed(failed):
            check_cancelled(cancelled)
            children = subdivide_window(audio_path, window) if depth < 6 and attempts[window.index] < 63 else None
            if children is None:
                raise SpeechError("asr_output_truncated", f"Qwen 在 {window.start_sample / 16000:.2f}–{window.end_sample / 16000:.2f} 秒达到 token 上限（{budget}），已尝试有界细分，仍无法完整识别；请适当提高最大生成 token 后重试。")
            for child_index, child in reversed(tuple(enumerate(children))):
                pending.appendleft((f"{segment_id}.{child_index}", segment_id, child, depth + 1))
    validate_records(records, total)
    check_cancelled(cancelled)
    save(complete=True)
    return records


def validate_aligned(record, payload):
    from .text_mapping import map_units_to_cues
    from .worker import _validate_raw_units

    if not isinstance(payload, list):
        raise ValueError("aligned checkpoint units must be a list")
    units = tuple(AlignmentUnit(**item) for item in payload)
    window = record_window(record)
    limit = (window.end_sample - window.start_sample) / window.sample_rate
    _validate_raw_units(units, limit)
    if any(left.start > right.start or left.end > right.end for left, right in zip(units, units[1:])):
        raise ValueError("alignment timestamps move backwards inside the window")
    if has_voice_text(record["text"]):
        map_units_to_cues((SourceCue(record["segment_id"], record["text"], 0, limit),), units)
    elif units:
        raise ValueError("empty transcript has alignment units")
    return units


def align_records(adapter_factory, audio_path, records, *, read_samples, cancelled, progress,
                  checkpoint: Path, fingerprint: str, cached=None):
    """One model per stage. Validated completed windows survive a later failure."""
    from .adapters.qwen import QWEN_ALIGN_LANGUAGES

    total = sum(record["end_sample"] - record["start_sample"] for record in records)
    validate_records(records, total)
    aligned = {}
    for record in records:
        if cached and record["segment_id"] in cached:
            payload = cached[record["segment_id"]]
            validate_aligned(record, payload)
            aligned[record["segment_id"]] = payload
    completed = sum(record["end_sample"] - record["start_sample"] for record in records if record["segment_id"] in aligned)
    adapter = None
    for record in records:
        check_cancelled(cancelled)
        window = record_window(record)
        key = record["segment_id"]
        progress("aligning", completed, total, sample_rate=16000, start_sample=window.start_sample,
                 end_sample=window.end_sample, segments_done=len(aligned), segments_total=len(records))
        if key in aligned:
            continue
        if not has_voice_text(record["text"]):
            payload = []
        else:
            language = record["language"]
            if language not in QWEN_ALIGN_LANGUAGES:
                raise SpeechError("unsupported_language", f"Qwen 对齐不支持识别语言 {language!r}（{window.start_sample / 16000:.2f}–{window.end_sample / 16000:.2f} 秒）；识别文本已保留，可改用 TXT / JSON。")
            if adapter is None:
                adapter = adapter_factory()
                check_cancelled(cancelled)
            try:
                samples = read_samples(audio_path, window)
                units = adapter.align((samples, window.sample_rate), record["text"], language)
                payload = [asdict(unit) for unit in units]
                validate_aligned(record, payload)
            except Exception as error:
                from .contracts import SpeechCancelled
                if isinstance(error, SpeechCancelled):
                    raise
                code = error.code if isinstance(error, SpeechError) else "gpu_out_of_memory" if _oom(error) else "alignment_failed"
                raise SpeechError(code, f"字幕时间生成失败（{window.start_sample / 16000:.2f}–{window.end_sample / 16000:.2f} 秒）；识别文本及已对齐片段已保留。") from error
            finally:
                samples = None
        check_cancelled(cancelled)
        aligned[key] = payload
        completed += window.end_sample - window.start_sample
        write_checkpoint(checkpoint, {"schema_version": 1, "fingerprint": fingerprint, "aligned": aligned})
    progress("aligning", completed, total, sample_rate=16000,
             segments_done=len(aligned), segments_total=len(records))
    return [{"record": record, "units": aligned[record["segment_id"]]} for record in records]
