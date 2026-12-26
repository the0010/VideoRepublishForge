from __future__ import annotations

from types import MethodType, SimpleNamespace

import pytest

from core.llm.types import APIConfig
from core.subtitles import PostProcessSettings, SubtitleDocument
from core.subtitles.model import TranslationInput
from gui.worker import SelectedTranslateWorker
from subforge_app.progress_manager import ProgressManager
from subforge_app.srt_parser import Subtitle, generate_translated_srt
from subforge_app.progress_events import TranslationProgress
from subforge_app.translator import BATCH_MODE_FIXED, BatchConfig, TranslateConfig, Translator


def _subtitles(count: int) -> list[Subtitle]:
    return [
        Subtitle(
            id=index,
            start="00:00:00,000",
            end="00:00:01,000",
            text=f"source {index}",
        )
        for index in range(1, count + 1)
    ]


def _translator_without_client() -> Translator:
    translator = Translator.__new__(Translator)
    translator._stop_flag = False
    translator._log = lambda _message: None
    # 相似度检测的处理前基线：``__new__`` 绕过了 ``__init__``，这里补上契约字段。
    translator.detect_texts = {}
    # 结构化进度的契约字段，同样因为绕过 ``__init__`` 而需要手动补齐。
    translator.progress_callback = None
    translator._progress_target_ids = set()
    translator._progress_succeeded_ids = set()
    translator._progress_failed_ids = set()
    translator._progress_total_batches = 0
    translator._last_progress = TranslationProgress()
    return translator


def _batch(translations: dict) -> dict:
    """`_translate_sub_batch` / `_translate_batch_with_split_fallback` 的返回契约。"""
    return {"translations": translations}


def test_failed_batches_keep_splitting_until_single_items_succeed():
    translator = _translator_without_client()
    subtitles = _subtitles(8)
    attempted_sizes = []

    def fake_translate_sub_batch(
        self, all_subtitles, batch, current_translations, batch_idx, total_batches
    ):
        attempted_sizes.append(len(batch))
        if len(batch) > 1:
            return None
        return _batch({batch[0].id: f"translated {batch[0].id}"})

    translator._translate_sub_batch = MethodType(fake_translate_sub_batch, translator)

    result = translator._translate_batch_with_split_fallback(
        subtitles, subtitles, {}, 0, 1
    )

    assert result == _batch({index: f"translated {index}" for index in range(1, 9)})
    assert attempted_sizes == [8, 4, 2, 1, 1, 2, 1, 1, 4, 2, 1, 1, 2, 1, 1]


def test_a_split_after_transport_failures_waits_before_re_firing(monkeypatch):
    """限流下拆分 = 请求翻倍且间隔清零，正是最不该做的事。

    压力档位不为零时，每一次拆分前都必须先把退避的债还上。
    """
    waited: list[float] = []
    monkeypatch.setattr(
        "subforge_app.translator._wait_interruptible",
        lambda seconds, stop_checker=None: waited.append(seconds),
    )
    translator = _translator_without_client()
    translator.config = TranslateConfig(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=4)
    )
    translator._transport_pressure = 2
    subtitles = _subtitles(4)

    def fake_translate_sub_batch(
        self, all_subtitles, batch, current_translations, batch_idx, total_batches
    ):
        if len(batch) > 1:
            return None
        return _batch({batch[0].id: f"translated {batch[0].id}"})

    translator._translate_sub_batch = MethodType(fake_translate_sub_batch, translator)

    result = translator._translate_batch_with_split_fallback(
        subtitles, subtitles, {}, 0, 1
    )

    assert result == _batch({index: f"translated {index}" for index in range(1, 5)})
    # 4 → 2+2，两个 2 各自再拆一次：三次拆分，三次等待。
    assert len(waited) == 3
    assert all(0.5 <= seconds <= 2.0 for seconds in waited)


def test_a_split_without_transport_pressure_does_not_wait(monkeypatch):
    """正向对照：模型输出质量问题拆分照旧立刻重发，不平白拖慢整轮任务。"""
    waited: list[float] = []
    monkeypatch.setattr(
        "subforge_app.translator._wait_interruptible",
        lambda seconds, stop_checker=None: waited.append(seconds),
    )
    translator = _translator_without_client()
    translator.config = TranslateConfig(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=4)
    )
    translator._transport_pressure = 0
    subtitles = _subtitles(4)

    def fake_translate_sub_batch(
        self, all_subtitles, batch, current_translations, batch_idx, total_batches
    ):
        if len(batch) > 1:
            return None
        return _batch({batch[0].id: f"translated {batch[0].id}"})

    translator._translate_sub_batch = MethodType(fake_translate_sub_batch, translator)

    translator._translate_batch_with_split_fallback(subtitles, subtitles, {}, 0, 1)

    assert waited == []


def test_nested_split_keeps_successes_when_one_leaf_fails():
    translator = _translator_without_client()
    subtitles = _subtitles(4)
    attempted_ids = []

    def fake_translate_sub_batch(
        self, all_subtitles, batch, current_translations, batch_idx, total_batches
    ):
        attempted_ids.append([subtitle.id for subtitle in batch])
        if len(batch) > 1 or batch[0].id == 3:
            return None
        return _batch({batch[0].id: f"translated {batch[0].id}"})

    translator._translate_sub_batch = MethodType(fake_translate_sub_batch, translator)

    result = translator._translate_batch_with_split_fallback(
        subtitles, subtitles, {}, 0, 1
    )

    assert result == _batch({
        1: "translated 1",
        2: "translated 2",
        4: "translated 4",
    })
    assert all(attempted_ids)
    assert attempted_ids.count([3]) == 1


def test_translate_returns_partial_split_successes_to_the_batch_callback():
    translator = _translator_without_client()
    subtitles = _subtitles(4)
    emitted_batches = []

    def fake_translate_sub_batch(
        self, all_subtitles, batch, current_translations, batch_idx, total_batches
    ):
        if len(batch) > 1 or batch[0].id == 3:
            return None
        return _batch({batch[0].id: f"translated {batch[0].id}"})

    translator._translate_sub_batch = MethodType(fake_translate_sub_batch, translator)
    translator._client = SimpleNamespace(check_connection=lambda: None)
    translator.config = SimpleNamespace(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=4)
    )
    translator.existing_translations = {}
    translator.progress = None
    translator.batch_callback = emitted_batches.append

    result = translator.translate(subtitles)

    expected = {
        1: "translated 1",
        2: "translated 2",
        4: "translated 4",
    }
    assert result == expected
    assert emitted_batches == [_batch(expected)]


def test_context_revisions_complete_and_resume_a_batch():
    translator = _translator_without_client()
    subtitles = _subtitles(8)
    progress = ProgressManager()
    emitted_batches = []
    attempted_batches = []

    def fake_translate_sub_batch(
        self, all_subtitles, batch, current_translations, batch_idx, total_batches
    ):
        attempted_batches.append([subtitle.id for subtitle in batch])
        if [subtitle.id for subtitle in batch] == [5, 6, 7, 8]:
            return None
        result = {subtitle.id: f"translated {subtitle.id}" for subtitle in batch}
        if batch[0].id > 1:
            # Simulate force_all returning the two preceding context revisions.
            result.update({
                subtitle_id: f"revised {subtitle_id}"
                for subtitle_id in range(max(1, batch[0].id - 2), batch[0].id)
            })
        return _batch(result)

    translator._translate_sub_batch = MethodType(fake_translate_sub_batch, translator)
    translator._client = SimpleNamespace(check_connection=lambda: None)
    translator.config = SimpleNamespace(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=4)
    )
    translator.existing_translations = {}
    translator.progress = progress
    translator.batch_callback = emitted_batches.append

    result = translator.translate(subtitles)

    assert progress.completed_batches == [0, 1]
    assert result[3] == "revised 3"
    assert result[4] == "revised 4"
    assert len(emitted_batches) == 2
    assert set(emitted_batches[1]["translations"]) == {3, 4, 5, 6, 7, 8}
    assert attempted_batches == [[1, 2, 3, 4], [5, 6, 7, 8], [5, 6], [7, 8]]

    resumed = _translator_without_client()
    resumed._client = SimpleNamespace(check_connection=lambda: None)
    resumed.config = translator.config
    resumed.existing_translations = {}
    resumed.progress = progress
    resumed.batch_callback = None
    resumed._translate_sub_batch = MethodType(
        lambda *_args, **_kwargs: pytest.fail("completed batch was translated again"),
        resumed,
    )

    resumed_result = resumed.translate(subtitles)

    assert resumed_result[3] == "revised 3"
    assert resumed_result[4] == "revised 4"
    assert set(resumed_result) == set(range(1, 9))


def test_resume_emits_existing_translations_for_skipped_batch():
    subtitle = _subtitles(1)
    progress = ProgressManager()
    progress.save_batch(0, {1: "existing translation"})
    emitted_batches = []
    translator = _translator_without_client()
    translator._client = SimpleNamespace(check_connection=lambda: None)
    translator.config = TranslateConfig(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=1)
    )
    translator.existing_translations = {}
    translator.progress = progress
    translator.batch_callback = emitted_batches.append
    translator._translate_sub_batch = MethodType(
        lambda *_args, **_kwargs: pytest.fail("completed batch was translated again"),
        translator,
    )

    result = translator.translate(subtitle)

    assert result == {1: "existing translation"}
    assert emitted_batches == [_batch({1: "existing translation"})]


def test_translate_supports_legacy_progress_save_batch_signature():
    class LegacyProgress:
        def __init__(self):
            self.saved = []

        def ensure_contract(self, _contract):
            return True

        def get_all_translations(self):
            return {}

        def is_batch_completed(self, _batch_index, _batch_ids=None):
            return False

        def save_batch(self, batch_index, translations):
            self.saved.append((batch_index, translations))

    translator = _translator_without_client()
    translator._client = SimpleNamespace(check_connection=lambda: None)
    translator.config = TranslateConfig(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=1)
    )
    translator.existing_translations = {}
    translator.progress = LegacyProgress()
    translator.batch_callback = None
    translator._translate_sub_batch = MethodType(
        lambda *_args, **_kwargs: _batch({1: "translated"}), translator
    )

    result = translator.translate(_subtitles(1))

    assert result == {1: "translated"}
    assert translator.progress.saved == [(0, {1: "translated"})]


def test_translate_selected_keeps_document_context_and_excludes_gaps():
    translator = _translator_without_client()
    subtitles = _subtitles(8)
    attempted_batches = []

    def fake_translate_sub_batch(
        self, all_subtitles, batch, current_translations, batch_idx, total_batches
    ):
        assert all_subtitles == subtitles
        attempted_batches.append([subtitle.id for subtitle in batch])
        return _batch({subtitle.id: f"translated {subtitle.id}" for subtitle in batch})

    translator._translate_sub_batch = MethodType(fake_translate_sub_batch, translator)
    translator._client = SimpleNamespace(check_connection=lambda: None)
    translator.config = SimpleNamespace(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=4)
    )
    translator.existing_translations = {1: "existing 1"}
    translator.progress = None
    translator.batch_callback = None

    result = translator.translate(subtitles, selected_ids=[3, 4, 7])

    assert attempted_batches == [[3, 4], [7]]
    assert result == {
        1: "existing 1",
        3: "translated 3",
        4: "translated 4",
        7: "translated 7",
    }


def test_retranslate_selected_splits_failed_batches_and_keeps_sparse_selection():
    translator = _translator_without_client()
    subtitles = _subtitles(8)
    attempted_ids = []
    full_translations = {
        subtitle_id: "译文" * 50 + f"尾部{subtitle_id}必须保留"
        for subtitle_id in (3, 4, 7)
    }
    translator.config = SimpleNamespace(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=4),
    )

    def fake_retranslate_ids(
        self, all_subtitles, current_translations, selected_ids
    ):
        attempted_ids.append(selected_ids)
        if len(selected_ids) > 1:
            return None
        subtitle_id = selected_ids[0]
        return {subtitle_id: full_translations[subtitle_id]}

    translator._retranslate_ids = MethodType(fake_retranslate_ids, translator)

    result = translator.retranslate_selected(
        subtitles,
        {1: "existing 1"},
        [3, 4, 7],
    )

    assert attempted_ids == [[3, 4], [3], [4], [7]]
    assert result == full_translations


def test_long_translation_is_returned_in_full_without_automatic_retranslation():
    translator = _translator_without_client()
    subtitle = Subtitle(1, "00:00:00,000", "00:00:01,000", "Short.")
    translator.config = TranslateConfig(remove_terminal_period=False)
    translator.glossary = None
    translator.proper_noun_manager = None
    translator._detect_glossary_rules = MethodType(
        lambda self, *_args, **_kwargs: None, translator
    )
    calls = []

    full_translation = "中" * 300 + "尾部必须保留"

    def fake_call(self, *_args, **_kwargs):
        calls.append(1)
        return {
            "translations": [{"id": 1, "translated_text": full_translation}]
        }

    translator._call_with_retry = MethodType(fake_call, translator)
    translator._post_process = MethodType(lambda self, _id, text: text, translator)
    translator._retranslate_ids = MethodType(
        lambda self, *_args, **_kwargs: pytest.fail("long output was retranslated"),
        translator,
    )

    result = translator._translate_sub_batch([subtitle], [subtitle], {}, 0, 1)

    assert calls == [1]
    assert result == {"translations": {1: full_translation}}
    document = SubtitleDocument(subtitles=[subtitle])
    document.set_translation(1, result["translations"][1], PostProcessSettings())
    assert "尾部必须保留" in generate_translated_srt(
        document.subtitles, document.translations
    )


def test_continue_worker_passes_full_document_and_only_untranslated_ids():
    subtitles = _subtitles(5)
    selected_subtitles = [subtitles[2], subtitles[4]]
    # 冻结的内存快照：整篇字幕一起带上，只有 selected_ids 收窄要翻译的行。
    worker = SelectedTranslateWorker(
        task_input=TranslationInput.from_subtitles(
            "example.srt",
            subtitles,
            selected_ids=[sub.id for sub in selected_subtitles],
            existing_translations={1: "existing 1", 2: "existing 2"},
        ),
        api_config=APIConfig(),
        translate_config=TranslateConfig(),
    )
    captured = {}

    def fake_translate_one_file(task_input, *args, **kwargs):
        captured["task_input"] = task_input
        return {
            "subtitles": list(task_input.subtitles),
            "translations": {},
            "error": None,
            "stopped": False,
        }

    worker._translate_one_file = fake_translate_one_file
    worker.run()

    task_input = captured["task_input"]
    assert list(task_input.subtitles) == subtitles
    assert list(task_input.selected_ids) == [3, 5]
    assert [sub.id for sub in task_input.selected_subtitles] == [3, 5]
    assert task_input.existing_translations == {1: "existing 1", 2: "existing 2"}


def test_selected_ids_missing_from_the_document_do_not_stall_the_progress_bar():
    """文档里不存在的选中 ID 曾被静默丢弃，却照样算进进度分母。

    重新加载文件后沿用旧选择、行被删除、批量队列换了文档都会造成这种不同步：
    那些 ID 不进任何批次，永远不会被落定，进度就停在小于 100% 的位置且没有失败提示。
    """
    translator = _translator_without_client()
    subtitles = _subtitles(5)
    events: list[TranslationProgress] = []

    def fake_translate_sub_batch(
        self, all_subtitles, batch, current_translations, batch_idx, total_batches
    ):
        return _batch({subtitle.id: f"translated {subtitle.id}" for subtitle in batch})

    translator._translate_sub_batch = MethodType(fake_translate_sub_batch, translator)
    translator._client = SimpleNamespace(check_connection=lambda: None)
    translator.config = SimpleNamespace(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=2)
    )
    translator.existing_translations = {}
    translator.progress = None
    translator.batch_callback = None
    translator.progress_callback = events.append

    result = translator.translate(subtitles, selected_ids=[2, 3, 99])

    assert set(result) == {2, 3}
    assert translator._progress_target_ids == {2, 3}
    final = events[-1]
    assert final.target_count == 2
    assert final.settled_count == final.target_count, "进度必须能走到 100%"


def test_a_fully_valid_selection_is_unchanged():
    """正向对照：选择与文档一致时，批次划分与进度分母都和从前一样。"""
    translator = _translator_without_client()
    subtitles = _subtitles(5)
    attempted_batches: list[list[int]] = []

    def fake_translate_sub_batch(
        self, all_subtitles, batch, current_translations, batch_idx, total_batches
    ):
        attempted_batches.append([subtitle.id for subtitle in batch])
        return _batch({subtitle.id: f"translated {subtitle.id}" for subtitle in batch})

    translator._translate_sub_batch = MethodType(fake_translate_sub_batch, translator)
    translator._client = SimpleNamespace(check_connection=lambda: None)
    translator.config = SimpleNamespace(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=2)
    )
    translator.existing_translations = {}
    translator.progress = None
    translator.batch_callback = None

    result = translator.translate(subtitles, selected_ids=[2, 3, 5])

    assert attempted_batches == [[2, 3], [5]]
    assert set(result) == {2, 3, 5}
    assert translator._progress_target_ids == {2, 3, 5}


# ---------------------------------------------------------------------------
# 批次 8a：S2 P3 —— 退化的批次配置不得挂死
# ---------------------------------------------------------------------------
@pytest.mark.serial
def test_a_non_positive_fixed_batch_size_terminates():
    """``max_count <= 0`` 时空批次立刻 break，``i`` 不前进 → 翻译线程无声死循环。

    在守护线程里跑并设墙钟上限：回归时这条会超时而不是把整个 lane 挂死。
    """
    import threading

    from subforge_app.translator import split_batches

    subtitles = _subtitles(3)
    outcome: dict = {}

    def _run() -> None:
        outcome["batches"] = split_batches(
            subtitles, BatchConfig(mode=BATCH_MODE_FIXED, max_count=0)
        )

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(5)

    assert not worker.is_alive(), "split_batches 未收敛"
    assert [len(batch) for batch in outcome["batches"]] == [1, 1, 1]


def test_a_normal_fixed_batch_size_is_unchanged():
    """正向对照：正常配置的分批结果不受影响。"""
    from subforge_app.translator import split_batches

    batches = split_batches(
        _subtitles(5), BatchConfig(mode=BATCH_MODE_FIXED, max_count=2)
    )

    assert [len(batch) for batch in batches] == [2, 2, 1]
