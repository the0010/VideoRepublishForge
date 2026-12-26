from __future__ import annotations

from types import SimpleNamespace

import pytest

from subforge_app.text_postprocess import remove_terminal_period
from subforge_app.translator import TranslateConfig, Translator
from whisper_transcribe.config import DEFAULT_SRT_POSTPROCESS, load_params
from whisper_transcribe.srt_postprocess import (
    remove_punctuation_only_cues,
    remove_srt_terminal_periods,
)
from whisper_transcribe.timestamp_repair import repair_srt_timestamps
from whisper_transcribe.transcriber import _postprocess_srt_output


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Hello.", "Hello"),
        ("你好。", "你好"),
        ('"Hello."  \n', '"Hello"  \n'),
        ("第一句。\n第二句。", "第一句。\n第二句"),
        ("Hello. Again", "Hello. Again"),
        ("Really?", "Really?"),
        ("Stop!", "Stop!"),
        ("Wait...", "Wait..."),
        ("Wait. . .", "Wait. . ."),
        ("等等……", "等等……"),
        ("等等。。", "等等。。"),
        ("<i>Hello.</i>", "<i>Hello</i>"),
        ("<i>Hello. </i>", "<i>Hello </i>"),
        ('<font color="red">你好。</font>', '<font color="red">你好</font>'),
        ("<i>.</i>", "<i>.</i>"),
        ("。", "。"),
        (".  ", ".  "),
    ],
)
def test_remove_terminal_period(source: str, expected: str) -> None:
    assert remove_terminal_period(source) == expected


def test_translation_postprocess_respects_setting() -> None:
    translator = Translator.__new__(Translator)
    translator.glossary = None
    translator.config = TranslateConfig(remove_terminal_period=True)
    assert translator._post_process(1, "译文。") == "译文"

    translator.config = TranslateConfig(remove_terminal_period=False)
    assert translator._post_process(1, "译文。") == "译文。"


def test_srt_postprocess_preserves_file_format_and_only_changes_cue_end(tmp_path) -> None:
    path = tmp_path / "sample.srt"
    original = (
        b"\xef\xbb\xbf1\r\n"
        b"00:00:00,000 --> 00:00:01,000\r\n"
        b"Hello.\r\n\r\n"
        b"2\r\n"
        b"00:00:01,000 --> 00:00:02,000\r\n"
        + "第一句。\r\n第二句。\r\n\r\n".encode("utf-8")
        + b"3\r\n"
        b"00:00:02,000 --> 00:00:03,000\r\n"
        b"Wait...\r\n\r\n"
        b"4\r\n"
        b"00:00:03,000 --> 00:00:04,000\r\n"
        b"Really?\r\n\r\n"
    )
    path.write_bytes(original)

    result = remove_srt_terminal_periods(path)

    assert result.total_entries == 4
    assert result.modified_entries == 2
    assert path.read_bytes() == (
        b"\xef\xbb\xbf1\r\n"
        b"00:00:00,000 --> 00:00:01,000\r\n"
        b"Hello\r\n\r\n"
        b"2\r\n"
        b"00:00:01,000 --> 00:00:02,000\r\n"
        + "第一句。\r\n第二句\r\n\r\n".encode("utf-8")
        + b"3\r\n"
        b"00:00:02,000 --> 00:00:03,000\r\n"
        b"Wait...\r\n\r\n"
        b"4\r\n"
        b"00:00:03,000 --> 00:00:04,000\r\n"
        b"Really?\r\n\r\n"
    )


def test_srt_postprocess_rejects_non_utf8_without_modifying_file(tmp_path) -> None:
    path = tmp_path / "legacy.srt"
    original = (
        b"1\r\n00:00:00,000 --> 00:00:01,000\r\n"
        b"caf\xe9.\r\n\r\n"
    )
    path.write_bytes(original)

    with pytest.raises(UnicodeDecodeError):
        remove_srt_terminal_periods(path)

    assert path.read_bytes() == original


def test_punctuation_filter_deletes_cues_and_renumbers_survivors(tmp_path) -> None:
    path = tmp_path / "sample.srt"
    path.write_bytes(
        b"\xef\xbb\xbf1\r\n"
        b"00:00:00,000 --> 00:00:01,000\r\n"
        b"Keep 2026.\r\n\r\n"
        b"2\r\n"
        b"00:00:01,000 --> 00:00:02,000\r\n"
        + "？！……\r\n\r\n".encode("utf-8")
        + b"3\r\n"
        b"00:00:02,000 --> 00:00:03,000\r\n"
        b"...\r\n\r\n"
        b"4\r\n"
        b"00:00:03,000 --> 00:00:04,000\r\n"
        b"Episode 4\r\n"
    )

    result = remove_punctuation_only_cues(path)

    assert result.total_entries == 4
    assert result.deleted_entries == 2
    assert path.read_bytes() == (
        b"\xef\xbb\xbf1\r\n"
        b"00:00:00,000 --> 00:00:01,000\r\n"
        b"Keep 2026.\r\n\r\n"
        b"2\r\n"
        b"00:00:03,000 --> 00:00:04,000\r\n"
        b"Episode 4\r\n"
    )


def test_punctuation_filter_keeps_symbols_words_and_multiline_cues(tmp_path) -> None:
    path = tmp_path / "keep.srt"
    original = (
        "1\n00:00:00,000 --> 00:00:01,000\n♪\n\n"
        "2\n00:00:01,000 --> 00:00:02,000\n[Music]\n\n"
        "3\n00:00:02,000 --> 00:00:03,000\n。\n！\n\n"
        "4\n00:00:03,000 --> 00:00:04,000\nOK\n"
    ).encode("utf-8")
    path.write_bytes(original)

    result = remove_punctuation_only_cues(path)

    assert result.total_entries == 4
    assert result.deleted_entries == 0
    assert path.read_bytes() == original


def test_punctuation_filter_ignores_spaces_between_punctuation(tmp_path) -> None:
    path = tmp_path / "spaces.srt"
    path.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\n  ? !  \n\n"
        "2\n00:00:01,000 --> 00:00:02,000\nKeep\n",
        encoding="utf-8",
    )

    result = remove_punctuation_only_cues(path)

    assert result.deleted_entries == 1
    assert path.read_text(encoding="utf-8") == (
        "1\n00:00:01,000 --> 00:00:02,000\nKeep\n"
    )


def test_punctuation_filter_deletes_last_cue_without_leaving_number_gap(tmp_path) -> None:
    path = tmp_path / "last.srt"
    path.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nFirst\n\n"
        "2\n00:00:01,000 --> 00:00:02,000\nSecond\n\n"
        "3\n00:00:02,000 --> 00:00:03,000\n。\n",
        encoding="utf-8",
    )

    result = remove_punctuation_only_cues(path)

    assert result.deleted_entries == 1
    assert path.read_text(encoding="utf-8") == (
        "1\n00:00:00,000 --> 00:00:01,000\nFirst\n\n"
        "2\n00:00:01,000 --> 00:00:02,000\nSecond\n\n"
    )


def test_timestamp_repair_rejects_non_utf8_without_modifying_file(tmp_path) -> None:
    path = tmp_path / "legacy.srt"
    original = (
        b"1\r\n00:00:00,000 --> 00:00:10,000\r\n"
        b"caf\xe9.\r\n\r\n"
    )
    path.write_bytes(original)

    with pytest.raises(UnicodeDecodeError):
        repair_srt_timestamps(path)

    assert path.read_bytes() == original


def test_whisper_config_defaults_on_and_rejects_invalid_type(tmp_path) -> None:
    assert load_params()["srt_postprocess"] == dict(DEFAULT_SRT_POSTPROCESS)

    postprocess = load_params({
        "whisper_transcribe": {
            "srt_postprocess": {
                "remove_punctuation_only_cues": "false",
                "remove_trailing_period": "false",
            }
        }
    })["srt_postprocess"]
    # 非布尔取值一律拒绝并回落默认值——不论该默认值本身是 true 还是 false。
    assert postprocess["remove_punctuation_only_cues"] is DEFAULT_SRT_POSTPROCESS["remove_punctuation_only_cues"]
    assert postprocess["remove_trailing_period"] is DEFAULT_SRT_POSTPROCESS["remove_trailing_period"]


def test_whisper_srt_postprocess_runs_timestamp_repair_first(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.timestamp_repair.load_settings",
        lambda _raw: SimpleNamespace(enabled=True),
    )
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.timestamp_repair.repair_srt_timestamps",
        lambda *_args: calls.append("repair"),
    )
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.srt_postprocess.remove_punctuation_only_cues",
        lambda *_args: calls.append("filter")
        or SimpleNamespace(total_entries=1, deleted_entries=0),
    )
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.srt_postprocess.remove_srt_terminal_periods",
        lambda *_args: calls.append("remove")
        or SimpleNamespace(total_entries=1, modified_entries=1),
    )

    _postprocess_srt_output(
        "output.srt",
        "srt",
        {"enabled": True},
        {
            "remove_punctuation_only_cues": True,
            "remove_trailing_period": True,
        },
    )

    assert calls == ["repair", "filter", "remove"]


def test_whisper_punctuation_filter_can_be_disabled(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.timestamp_repair.load_settings",
        lambda _raw: SimpleNamespace(enabled=False),
    )
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.srt_postprocess.remove_punctuation_only_cues",
        lambda *_args: pytest.fail("punctuation filter should not run"),
    )
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.srt_postprocess.remove_srt_terminal_periods",
        lambda *_args: calls.append("period")
        or SimpleNamespace(total_entries=1, modified_entries=0),
    )

    _postprocess_srt_output(
        "output.srt",
        "srt",
        {"enabled": False},
        {
            "remove_punctuation_only_cues": False,
            "remove_trailing_period": True,
        },
    )
    assert calls == ["period"], "禁用标点过滤不能让整个 SRT 后处理提前返回"


def test_whisper_punctuation_filter_failure_allows_period_removal(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.timestamp_repair.load_settings",
        lambda _raw: SimpleNamespace(enabled=False),
    )
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.srt_postprocess.remove_punctuation_only_cues",
        lambda *_args: (_ for _ in ()).throw(OSError("locked")),
    )
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.srt_postprocess.remove_srt_terminal_periods",
        lambda *_args: calls.append("period")
        or SimpleNamespace(total_entries=1, modified_entries=1),
    )

    _postprocess_srt_output(
        "output.srt",
        "srt",
        {"enabled": False},
        {
            "remove_punctuation_only_cues": True,
            "remove_trailing_period": True,
        },
    )

    assert calls == ["period"]


def test_timestamp_settings_failure_allows_text_postprocessing(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.timestamp_repair.load_settings",
        lambda _raw: (_ for _ in ()).throw(ValueError("invalid")),
    )
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.srt_postprocess.remove_punctuation_only_cues",
        lambda *_args: calls.append("filter")
        or SimpleNamespace(total_entries=1, deleted_entries=0),
    )
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.srt_postprocess.remove_srt_terminal_periods",
        lambda *_args: calls.append("period")
        or SimpleNamespace(total_entries=1, modified_entries=0),
    )

    _postprocess_srt_output(
        "output.srt",
        "srt",
        {"enabled": True},
        {
            "remove_punctuation_only_cues": True,
            "remove_trailing_period": True,
        },
    )

    assert calls == ["filter", "period"]


def test_whisper_postprocess_ignores_non_srt(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.timestamp_repair.load_settings",
        lambda _raw: calls.append("settings") or SimpleNamespace(enabled=False),
    )

    _postprocess_srt_output(
        "control.srt",
        "srt",
        {"enabled": False},
        {"remove_trailing_period": False},
    )
    assert calls == ["settings"], "正向对照没有进入 SRT 后处理"

    _postprocess_srt_output(
        "output.vtt",
        "vtt",
        {"enabled": True},
        {"remove_trailing_period": True},
    )
    assert calls == ["settings"], "非 SRT 输出仍然进入了 SRT 后处理"


def test_whisper_period_removal_failure_does_not_fail_transcription(monkeypatch) -> None:
    """句号移除抛异常必须被吞掉，但前提是它**真的被调用过**。

    没有 `calls` 这条正向对照，`_postprocess_srt_output` 因为任何别的原因提前
    return（例如格式判据改坏、设置键改名）这条用例照样绿——那就是一条假通过。
    """
    calls: list[str] = []
    monkeypatch.setattr(
        "whisper_transcribe.transcriber.timestamp_repair.load_settings",
        lambda _raw: SimpleNamespace(enabled=False),
    )

    def _boom(*_args):
        calls.append("period")
        raise OSError("locked")

    monkeypatch.setattr(
        "whisper_transcribe.transcriber.srt_postprocess.remove_srt_terminal_periods",
        _boom,
    )

    _postprocess_srt_output(
        "output.srt",
        "srt",
        {"enabled": False},
        {"remove_trailing_period": True},
    )

    assert calls == ["period"], "句号移除根本没被调用，那这条用例什么也没证明"


def test_batch_translation_strips_one_terminal_period_not_two() -> None:
    """`remove_terminal_period` 不是幂等函数，一个批次里只能执行一次。

    `完。）。` 第一次剥掉末尾句号得到 `完。）`，收尾符前那个句号随即变成新的
    句末句号；再执行一次会把它也删掉，连删两个。设计意图是"删一个句末句号"。
    """
    from subforge_app.srt_parser import Subtitle
    from subforge_app.translator import BATCH_MODE_FIXED, BatchConfig

    translator = Translator.__new__(Translator)
    translator.glossary = None
    translator.proper_noun_manager = None
    translator.detect_texts = {}
    translator._stop_flag = False
    translator._log = lambda _message: None
    translator.config = TranslateConfig(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=4),
        remove_terminal_period=True,
    )
    translator._call_with_retry = lambda *args, **kwargs: {
        "translations": [{"id": 1, "translated_text": "完。）。"}]
    }

    subtitles = [Subtitle(id=1, start="00:00:00,000", end="00:00:01,000", text="done")]
    result = translator._translate_sub_batch(subtitles, subtitles, {}, 0, 1)

    assert result["translations"][1] == "完。）"
    # 正向对照：单次调用的语义没变。
    assert remove_terminal_period("完。）。") == "完。）"


def test_batch_translation_keeps_the_period_when_the_setting_is_off() -> None:
    """正向对照：开关关闭时批次结果一个字符都不改。"""
    from subforge_app.srt_parser import Subtitle
    from subforge_app.translator import BATCH_MODE_FIXED, BatchConfig

    translator = Translator.__new__(Translator)
    translator.glossary = None
    translator.proper_noun_manager = None
    translator.detect_texts = {}
    translator._stop_flag = False
    translator._log = lambda _message: None
    translator.config = TranslateConfig(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=4),
        remove_terminal_period=False,
    )
    translator._call_with_retry = lambda *args, **kwargs: {
        "translations": [{"id": 1, "translated_text": "完。）。"}]
    }

    subtitles = [Subtitle(id=1, start="00:00:00,000", end="00:00:01,000", text="done")]
    result = translator._translate_sub_batch(subtitles, subtitles, {}, 0, 1)
    assert result["translations"][1] == "完。）。"
