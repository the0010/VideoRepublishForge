"""字段替换三阶段的端到端特征测试（计划 §7、§8、§14.2）。

三个阶段各有各的匹配语义，任何一个都不能拿另一个的阈值来跑：

============  ============================================
翻译前替换    精确词语/短语（不区分大小写 + NFC），无阈值
提示词检测    完整词语精确命中，或编辑距离 + 最少相同字符数
翻译后替换    最长公共子串模糊匹配，阈值固定 80%
============  ============================================

本文件把这三段在一次真实翻译里的**联合**行为钉死：出站 system prompt、
fake 模型的原始响应、post-replace 之后的最终译文。测试不读取真实
``terms.json`` 或 ``QSettings``：``GlossaryManager`` 一律使用 ``tmp_path``。
"""

from __future__ import annotations

import copy
import json
from typing import Dict, List, Optional

from core.llm.types import APIConfig
from core.terms.matching import (
    POST_REPLACE_THRESHOLD,
    Rule,
    apply_pre_replacements,
    find_exact_spans,
    find_match_spans,
    matches_prompt_rule,
    PromptMatchConfig,
)
from core.terms.prompt_policy import (
    GLOSSARY_HEADER,
    GLOSSARY_MODE_PRE_PROMPT_POST,
    GLOSSARY_MODE_PROMPT_ONLY,
)
from subforge_app.glossary_manager import GlossaryManager
from subforge_app.srt_parser import Subtitle
from subforge_app.translator import (
    BATCH_MODE_FIXED,
    BatchConfig,
    TranslateConfig,
    Translator,
)


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
def _glossary(tmp_path, rules: List[Rule]) -> GlossaryManager:
    manager = GlossaryManager(default_path=str(tmp_path / "characterization_glossary.json"))
    manager.set_items(rules)
    return manager


def _config(**overrides) -> TranslateConfig:
    config = TranslateConfig(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=50, context_size=0),
        use_proper_nouns=False,
        remove_terminal_period=False,
        glossary_mode=GLOSSARY_MODE_PRE_PROMPT_POST,
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def _subtitles(texts: List[str]) -> List[Subtitle]:
    return [
        Subtitle(id=index, start="00:00:00,000", end="00:00:01,000", text=text)
        for index, text in enumerate(texts, start=1)
    ]


class _Capture:
    """一次翻译中三个阶段的原始记录。"""

    def __init__(self):
        self.system_prompts: List[str] = []
        self.user_prompts: List[str] = []
        self.raw_responses: List[str] = []
        self.final: Dict[int, str] = {}

    @property
    def system_prompt(self) -> str:
        assert self.system_prompts, "模型从未被调用"
        return self.system_prompts[0]

    @property
    def user_prompt(self) -> str:
        assert self.user_prompts, "模型从未被调用"
        return self.user_prompts[0]

    @property
    def raw_response(self) -> str:
        assert self.raw_responses, "模型从未被调用"
        return self.raw_responses[0]

    def glossary_lines(self) -> List[str]:
        """user prompt 中字段替换段落的映射行。

        段落以空行结束；``- `` 开头但不是 ``- "`` 的行是语义说明，不是规则。
        """
        assert GLOSSARY_HEADER not in self.system_prompt
        lines = self.user_prompt.splitlines()
        if GLOSSARY_HEADER not in lines:
            return []
        collected: List[str] = []
        for line in lines[lines.index(GLOSSARY_HEADER) + 1:]:
            if not line.strip():
                break
            if line.startswith('- "'):
                collected.append(line)
        return collected

    def glossary_sources(self) -> List[str]:
        return [line.split('"')[1] for line in self.glossary_lines()]


def _run(
    glossary: Optional[GlossaryManager],
    subtitles: List[Subtitle],
    model_output: Dict[int, str],
    config: Optional[TranslateConfig] = None,
    detect_texts: Optional[Dict[int, str]] = None,
) -> _Capture:
    """跑一次完整翻译，模型按 ``model_output`` 逐 id 返回固定译文。"""
    capture = _Capture()

    class RecordingClient:
        def check_connection(self):
            return None

        def chat(self, system_prompt, user_prompt, options):
            capture.system_prompts.append(system_prompt)
            capture.user_prompts.append(user_prompt)
            payload = json.loads(user_prompt[user_prompt.index("{"):])
            response = json.dumps(
                {
                    "tsl": [
                        {"id": item["id"], "txt": model_output[item["id"]]}
                        for item in payload["subtitles_to_translate"]
                    ]
                },
                ensure_ascii=False,
            )
            capture.raw_responses.append(response)
            return response

        def cancel(self):
            return None

    translator = Translator(
        api_config=APIConfig(base_url="http://characterization/v1", model="fake"),
        translate_config=config or _config(),
        glossary=glossary,
        detect_texts=detect_texts,
    )
    translator._client = RecordingClient()
    translator._backup_client = None
    capture.final = translator.translate(subtitles)
    return capture


# ---------------------------------------------------------------------------
# 1. 阶段一：翻译前精确替换
# ---------------------------------------------------------------------------
def test_pre_replace_is_exact_and_case_insensitive():
    result, hits = apply_pre_replacements(
        "Wembuu arrives. wembuu again. WEMBUU too.", [Rule("Wembuu", "Wembu")]
    )
    assert result == "Wembu arrives. Wembu again. Wembu too."
    assert len(hits) == 3


def test_pre_replace_respects_word_boundaries():
    assert find_exact_spans("Wembuu", "Wembuu arrives") == [(0, 6)]
    assert find_exact_spans("Wembuu", "Wembuuxyz") == [], "词内不替换"
    assert find_exact_spans("Wembuu", "Wembuu-san") == [(0, 6)], "连字符是词边界"


def test_pre_replace_never_uses_fuzzy_matching():
    """``wemmmb`` 不是 ``Wembuu``：前处理只做精确匹配，模糊交给提示词。"""
    result, hits = apply_pre_replacements("wemmmb arrives.", [Rule("Wembuu", "Wembu")])
    assert result == "wemmmb arrives."
    assert hits == []


def test_pre_replace_supports_multi_word_phrases():
    result, _ = apply_pre_replacements(
        "Bani Suwayf is a city.", [Rule("Bani Suwayf", "Beni Suef")]
    )
    assert result == "Beni Suef is a city."


def test_pre_replace_cascades_in_table_order():
    """``A -> B``、``B -> C`` 让 ``A`` 最终得到 ``C``；顺序反过来就不会。"""
    forward, _ = apply_pre_replacements("Aaa", [Rule("Aaa", "Bbb"), Rule("Bbb", "Ccc")])
    assert forward == "Ccc"

    backward, _ = apply_pre_replacements("Aaa", [Rule("Bbb", "Ccc"), Rule("Aaa", "Bbb")])
    assert backward == "Bbb"


def test_pre_replace_normalizes_unicode_before_matching():
    import unicodedata

    decomposed = unicodedata.normalize("NFD", "José arrives")
    result, hits = apply_pre_replacements(decomposed, [Rule("José", "Jose")])
    assert result == "Jose arrives"
    assert len(hits) == 1


def test_disabled_rules_never_pre_replace():
    result, hits = apply_pre_replacements(
        "Wembuu arrives", [Rule("Wembuu", "Wembu", enable=False)]
    )
    assert result == "Wembuu arrives"
    assert hits == []


# ---------------------------------------------------------------------------
# 2. 阶段二：提示词相似度
# ---------------------------------------------------------------------------
def test_source_hit_admits_rule_regardless_of_target_value(tmp_path):
    glossary = _glossary(tmp_path, [Rule(source="abcabc", target="XYZ")])
    capture = _run(glossary, _subtitles(["He said abcabc loudly."]), {1: "他大声说了 XYZ。"})

    assert capture.glossary_lines() == ['- "abcabc" -> "XYZ"']
    assert "abcabc" in capture.user_prompt
    assert capture.final[1] == "他大声说了 XYZ。"


def test_identity_mapping_enters_prompt_but_never_rewrites_text(tmp_path):
    glossary = _glossary(tmp_path, [Rule(source="abcabc", target="abcabc")])
    model_text = "他大声说了 abcabc。"
    capture = _run(glossary, _subtitles(["He said abcabc loudly."]), {1: model_text})

    assert capture.glossary_lines() == ['- "abcabc" -> "abcabc"']
    assert json.loads(capture.raw_response)["tsl"][0]["txt"] == model_text
    # `_is_already_target_text` 让 identity 规则在后处理阶段成为 no-op。
    assert capture.final[1] == model_text


def test_empty_source_never_matches(tmp_path):
    glossary = _glossary(tmp_path, [Rule(source="", target="XYZ")])
    capture = _run(glossary, _subtitles(["He said abcabc loudly."]), {1: "他说了什么"})

    assert capture.glossary_lines() == []
    assert GLOSSARY_HEADER not in capture.system_prompt + capture.user_prompt
    assert capture.final[1] == "他说了什么"


def test_disabled_rule_leaves_prompt_and_text_untouched(tmp_path):
    glossary = _glossary(
        tmp_path,
        [Rule(source="abcabc", target="XYZ", enable=False)],
    )
    capture = _run(glossary, _subtitles(["He said abcabc loudly."]), {1: "他说了 abcabc"})

    assert capture.glossary_lines() == []
    assert capture.final[1] == "他说了 abcabc", "禁用规则不参与后处理"


def test_prompt_detection_tolerates_a_misspelling_the_pre_replace_missed(tmp_path):
    """这正是提示词阶段存在的理由：拼错到前处理抓不住，但仍然相似。"""
    config = PromptMatchConfig(similarity=0.5, min_matching_chars=4)
    assert matches_prompt_rule("Wemubu arrives", Rule("Wembuu", "Wembu"), config)

    glossary = _glossary(tmp_path, [Rule("Wembuu", "Wembu")])
    capture = _run(
        glossary,
        _subtitles(["Wemubu arrives."]),
        {1: "Wembu 到了。"},
        config=_config(
            glossary_prompt_similarity=0.5, glossary_prompt_min_matching_chars=4
        ),
    )
    assert capture.glossary_sources() == ["Wembuu"]


def test_prompt_detection_runs_on_the_baseline_not_the_processed_text(tmp_path):
    """前处理已经把 ``Wembuu`` 改成 ``Wembu``，规则仍要凭原文进入提示词。"""
    glossary = _glossary(tmp_path, [Rule("Wembuu", "Wembu")])
    capture = _run(
        glossary,
        _subtitles(["Wembu arrives."]),
        {1: "Wembu 到了。"},
        detect_texts={1: "Wembuu arrives."},
    )
    assert capture.glossary_sources() == ["Wembuu"]


def test_prompt_states_the_hint_is_not_a_replacement_command(tmp_path):
    glossary = _glossary(tmp_path, [Rule("abcabc", "XYZ")])
    capture = _run(glossary, _subtitles(["abcabc"]), {1: "XYZ"})

    assert "NOT unconditional replacement commands" in capture.user_prompt
    assert "NOT exhaustive" in capture.user_prompt


# ---------------------------------------------------------------------------
# 3. 阶段三：翻译后模糊替换，阈值固定 80%
# ---------------------------------------------------------------------------
def test_post_replace_threshold_is_frozen_at_eighty_percent():
    assert POST_REPLACE_THRESHOLD == 0.8
    # 6 字符 source 在 0.8 阈值下只需 5 个连续相同字符即可命中。
    assert find_match_spans("Wembuu", "Wembu is here", 0.8) == [(0, 5)]


def test_short_and_multi_word_rules_are_forced_exact(tmp_path):
    """``Dream`` 长度 5、``Bani Suwayf`` 含空格：模糊匹配在这两种形状上误伤率最高。"""
    glossary = _glossary(tmp_path, [Rule("Dream", "梦")])
    capture = _run(glossary, _subtitles(["I was Dreaming."]), {1: "我在 Dreaming。"})
    assert capture.final[1] == "我在 Dreaming。", "Dreaming 不是 Dream，不得被改写"

    exact = _glossary(tmp_path, [Rule("Dream", "梦")])
    hit = _run(exact, _subtitles(["a Dream"]), {1: "一个 Dream"})
    assert hit.final[1] == "一个 梦"

    phrase = _glossary(tmp_path, [Rule("Bani Suwayf", "Beni Suef")])
    near = _run(phrase, _subtitles(["x"]), {1: "Bani Suway 在这里"})
    assert near.final[1] == "Bani Suway 在这里", "多词规则不接受 80% 模糊命中"
    whole = _run(phrase, _subtitles(["x"]), {1: "Bani Suwayf 在这里"})
    assert whole.final[1] == "Beni Suef 在这里"


def test_post_replace_rejects_an_ascii_boundary_conflict(tmp_path):
    glossary = _glossary(tmp_path, [Rule("Wembuu", "温布")])
    capture = _run(glossary, _subtitles(["x"]), {1: "aWembuub"})
    assert capture.final[1] == "aWembuub", "两侧都是 ASCII 字母，多半只咬中了更长单词的一截"


def test_post_replace_applies_rules_absent_from_the_prompt(tmp_path):
    """只有 `abcabc` 出现在原文，但译文里的 `qwrtpz` 仍被后处理替换。"""
    glossary = _glossary(
        tmp_path,
        [
            Rule(source="abcabc", target="XYZ"),
            Rule(source="qwrtpz", target="QQQ"),
        ],
    )
    capture = _run(glossary, _subtitles(["He said abcabc loudly."]), {1: "他说了 qwrtpz。"})

    assert capture.glossary_sources() == ["abcabc"], "prompt 只包含本批相似命中的规则"
    assert "qwrtpz" in json.loads(capture.raw_response)["tsl"][0]["txt"]
    assert capture.final[1] == "他说了 QQQ。", "post-replace 仍然遍历全部启用规则"


def test_prompt_only_mode_sends_every_enabled_rule_and_skips_post_replace(tmp_path):
    glossary = _glossary(
        tmp_path,
        [
            Rule(source="abcabc", target="XYZ"),
            Rule(source="qwrtpz", target="QQQ"),
        ],
    )
    capture = _run(
        glossary,
        _subtitles(["He said abcabc loudly."]),
        {1: "他说了 qwrtpz。"},
        config=_config(
            glossary_mode=GLOSSARY_MODE_PROMPT_ONLY, glossary_prompt_force_all=True
        ),
    )

    assert capture.glossary_sources() == ["abcabc", "qwrtpz"]
    assert capture.final[1] == "他说了 qwrtpz。", "prompt_only 模式不做后处理"


def test_use_glossary_switch_removes_the_whole_section(tmp_path):
    glossary = _glossary(tmp_path, [Rule(source="abcabc", target="XYZ")])
    capture = _run(
        glossary,
        _subtitles(["He said abcabc loudly."]),
        {1: "他说了 abcabc。"},
        config=_config(use_glossary=False),
    )

    assert GLOSSARY_HEADER not in capture.system_prompt + capture.user_prompt
    assert capture.final[1] == "他说了 abcabc。", "总开关关闭时后处理也不执行"


# ---------------------------------------------------------------------------
# 4. 任务开始后的编辑不进入当前任务
# ---------------------------------------------------------------------------
def test_worker_snapshot_freezes_glossary_for_the_running_task(tmp_path):
    """运行快照冻结词表；之后的 GUI 编辑不影响本次任务。"""
    from subforge_app.run_snapshot import freeze_term_table

    live = _glossary(tmp_path, [Rule(source="abcabc", target="XYZ")])
    frozen = freeze_term_table(live)

    live.add_item(Rule(source="qwrtpz", target="QQQ"))

    assert [r.source for r in frozen.rules] == ["abcabc"]
    assert [r.source for r in live.rules] == ["abcabc", "qwrtpz"]

    capture = _run(frozen, _subtitles(["He said abcabc and qwrtpz."]), {1: "他说了 qwrtpz。"})
    assert capture.glossary_sources() == ["abcabc"]
    assert capture.final[1] == "他说了 qwrtpz。", "任务开始后新增的规则不参与后处理"


# ---------------------------------------------------------------------------
# 5. 持久化结构
# ---------------------------------------------------------------------------
def test_disabled_dream_rule_cannot_reach_any_stage(tmp_path):
    glossary = _glossary(
        tmp_path,
        [
            Rule(source="Dream", target="Dream", enable=False),
            Rule(source="abcabc", target="XYZ"),
        ],
    )
    capture = _run(glossary, _subtitles(["abcabc"]), {1: "XYZ"})

    assert "Dream" not in capture.system_prompt
    assert "Dream" not in capture.user_prompt
    assert "Dream" not in capture.raw_response
    assert "Dream" not in capture.final[1]


def test_rule_snapshot_round_trips_without_derived_fields():
    """``Rule.to_dict()`` 只有三个字段——``match_mode`` 已经删除。"""
    rule = Rule(source="Dream", target="梦", enable=False)
    assert set(rule.to_dict()) == {"source", "target", "enable"}
    assert Rule.from_dict(copy.deepcopy(rule.to_dict())).to_dict() == rule.to_dict()
