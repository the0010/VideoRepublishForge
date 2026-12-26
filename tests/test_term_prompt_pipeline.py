"""所有翻译入口共用同一套准入策略（计划 §7、§9.4、§10、§13）。

Gate：
* 初译、继续翻译、force-all、选中重译使用同一 policy；
* 相似度检测扫描的是**处理前**原文（``detect_texts``），不是 payload 里的
  处理后文本；
* 文件名翻译复用全局 glossary/专名策略；
* policy 版本、有序规则摘要与三个算法版本进入进度恢复契约。
"""

from __future__ import annotations

import json
from typing import Dict, List

import pytest

from subforge_app import filename_translator
from core.llm.types import APIConfig
from core.terms.matching import Rule
from core.terms.prompt_policy import (
    GLOSSARY_HEADER,
    GLOSSARY_MODE_PRE_PROMPT_POST,
    GLOSSARY_MODE_PROMPT_ONLY,
    GLOSSARY_MODE_REPLACE_ONLY,
    PROPER_NOUN_HEADER,
)
from subforge_app.glossary_manager import GlossaryManager
from subforge_app.progress_manager import build_progress_contract
from subforge_app.proper_noun_manager import ProperNounEntry, ProperNounManager
from subforge_app.srt_parser import Subtitle
from subforge_app.translator import (
    BATCH_MODE_FIXED,
    CTX_REVISION_DISABLED,
    CTX_REVISION_FORCE_ALL,
    BatchConfig,
    TranslateConfig,
    Translator,
)


def _glossary(tmp_path, *rules: Rule) -> GlossaryManager:
    manager = GlossaryManager(default_path=str(tmp_path / "pipeline_glossary.json"))
    manager.set_items(list(rules))
    return manager


def _subtitles(*texts: str) -> List[Subtitle]:
    return [
        Subtitle(id=index, start="00:00:00,000", end="00:00:01,000", text=text)
        for index, text in enumerate(texts, start=1)
    ]


def _config(**overrides) -> TranslateConfig:
    config = TranslateConfig(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=2, context_size=1),
        glossary_mode=GLOSSARY_MODE_PRE_PROMPT_POST,
        use_proper_nouns=False,
        remove_terminal_period=False,
        context_revision=CTX_REVISION_DISABLED,
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


class RecordingClient:
    def __init__(self):
        self.system_prompts: List[str] = []
        self.user_prompts: List[str] = []

    def check_connection(self):
        return None

    def chat(self, system_prompt, user_prompt, options):
        self.system_prompts.append(system_prompt)
        self.user_prompts.append(user_prompt)
        payload = json.loads(user_prompt[user_prompt.index("{"):])
        return json.dumps(
            {
                "tsl": [
                    {"id": item["id"], "txt": f"译文{item['id']}"}
                    for item in payload["subtitles_to_translate"]
                ]
            },
            ensure_ascii=False,
        )

    def cancel(self):
        return None


def _translator(glossary, config, **kwargs) -> tuple[Translator, RecordingClient]:
    client = RecordingClient()
    translator = Translator(
        api_config=APIConfig(base_url="http://x/v1", model="m"),
        translate_config=config,
        glossary=glossary,
        **kwargs,
    )
    translator._client = client
    translator._backup_client = None
    return translator, client


def _glossary_sources(system_prompt: str) -> List[str]:
    lines = system_prompt.splitlines()
    if GLOSSARY_HEADER not in lines:
        return []
    sources = []
    # 段落以空行结束；``- `` 开头但不是 ``- "`` 的行是语义说明，不是规则。
    for line in lines[lines.index(GLOSSARY_HEADER) + 1:]:
        if not line.strip():
            break
        if line.startswith('- "'):
            sources.append(line.split('"')[1])
    return sources


# ---------------------------------------------------------------------------
# 每个批次单独编译
# ---------------------------------------------------------------------------
def test_each_batch_gets_only_the_rules_it_needs(tmp_path):
    glossary = _glossary(
        tmp_path,
        Rule("abcabc", "XYZ"),
        Rule("qwrtpz", "QQQ"),
    )
    translator, client = _translator(glossary, _config())
    translator.translate(_subtitles("abcabc here", "still abcabc", "now qwrtpz", "qwrtpz again"))

    assert len(client.system_prompts) == 2
    assert client.system_prompts[0] == client.system_prompts[1]
    assert _glossary_sources(client.user_prompts[0]) == ["abcabc"]
    assert _glossary_sources(client.user_prompts[1]) == ["qwrtpz"]


def test_stable_prefix_keeps_terms_in_each_batch_and_manual_retranslation(tmp_path):
    glossary = _glossary(
        tmp_path,
        Rule("abcabc", "XYZ"),
        Rule("qwrtpz", "QQQ"),
    )
    config = _config(batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=1, context_size=0))
    translator, client = _translator(glossary, config)
    subtitles = _subtitles("abcabc here", "qwrtpz here")

    translator.translate(subtitles)

    assert len(client.system_prompts) == 2
    assert len(set(client.system_prompts)) == 1
    assert '"abcabc" -> "XYZ"' in client.user_prompts[0]
    assert '"qwrtpz" -> "QQQ"' not in client.user_prompts[0]
    assert '"qwrtpz" -> "QQQ"' in client.user_prompts[1]
    assert '"abcabc" -> "XYZ"' not in client.user_prompts[1]
    assert all("超长控制" not in prompt for prompt in client.user_prompts)

    client.system_prompts.clear()
    client.user_prompts.clear()
    translator.retranslate_selected(subtitles, {}, [1])

    assert len(client.system_prompts) == 1
    assert client.system_prompts[0].endswith(
        "源语言：English；目标语言：Simplified Chinese。"
    )
    assert '"abcabc" -> "XYZ"' in client.user_prompts[0]
    assert "超长控制" not in client.user_prompts[0]


def test_translator_never_matches_a_phrase_across_cue_boundaries(tmp_path):
    glossary = _glossary(tmp_path, Rule("Bani Suwayf", "Beni Suef"))
    nouns = ProperNounManager(default_path=str(tmp_path / "p.json"))
    nouns.set_items([ProperNounEntry("Bani Suwayf", "贝尼苏韦夫")])
    translator, client = _translator(
        glossary,
        _config(use_proper_nouns=True),
        proper_noun_manager=nouns,
    )

    translator.translate(_subtitles("we visited Bani", "Suwayf was closed"))

    assert _glossary_sources(client.user_prompts[0]) == []
    assert PROPER_NOUN_HEADER not in client.user_prompts[0]


def test_force_all_scans_the_revised_context_too(tmp_path):
    """force_all 把上一批的尾巴放进 subtitles_to_translate，规则必须跟着进来。"""
    glossary = _glossary(tmp_path, Rule("abcabc", "XYZ"))
    config = _config(context_revision=CTX_REVISION_FORCE_ALL)
    translator, client = _translator(glossary, config)
    # 第 2 条含 abcabc：它属于第 1 批，同时又作为被强制重译的上文进入第 2 批。
    translator.translate(_subtitles("plain one", "abcabc here", "plain two", "plain three"))

    assert _glossary_sources(client.user_prompts[0]) == ["abcabc"]
    assert _glossary_sources(client.user_prompts[1]) == ["abcabc"], (
        "第二批的 subtitles_to_translate 含被重译的上文，规则必须一起发送"
    )


def test_selected_retranslation_uses_the_same_policy(tmp_path):
    glossary = _glossary(tmp_path, Rule("abcabc", "XYZ"))
    translator, client = _translator(glossary, _config())
    subtitles = _subtitles("abcabc here", "plain line")

    translator.retranslate_selected(subtitles, {}, [1])
    assert _glossary_sources(client.user_prompts[0]) == ["abcabc"]

    client.system_prompts.clear()
    client.user_prompts.clear()
    translator.retranslate_selected(subtitles, {}, [2])
    assert _glossary_sources(client.user_prompts[0]) == []


def test_existing_translations_do_not_change_admission(tmp_path):
    glossary = _glossary(tmp_path, Rule("abcabc", "XYZ"))
    translator, client = _translator(
        glossary, _config(), existing_translations={1: "已有译文"}
    )
    translator.translate(_subtitles("abcabc here", "plain"))
    assert _glossary_sources(client.user_prompts[0]) == ["abcabc"]


# ---------------------------------------------------------------------------
# 检测基线 vs payload
# ---------------------------------------------------------------------------
def test_detection_uses_the_pre_processing_baseline_not_the_payload(tmp_path):
    """字幕已被前处理改成 ``Wembu``，规则仍要凭原文 ``Wembuu`` 进入提示词。"""
    glossary = _glossary(tmp_path, Rule("Wembuu", "Wembu"))
    translator, client = _translator(
        glossary, _config(), detect_texts={1: "Wembuu arrives"}
    )
    translator.translate(_subtitles("Wembu arrives"))

    assert _glossary_sources(client.user_prompts[0]) == ["Wembuu"]


def test_payload_carries_the_processed_text(tmp_path):
    """检测看基线，但真正发给模型的仍然是处理后的文本。"""
    glossary = _glossary(tmp_path, Rule("Wembuu", "Wembu"))
    translator, client = _translator(
        glossary, _config(), detect_texts={1: "Wembuu arrives"}
    )
    captured: List[str] = []
    original_chat = client.chat

    def chat(system_prompt, user_prompt, options):
        captured.append(user_prompt)
        return original_chat(system_prompt, user_prompt, options)

    client.chat = chat
    translator.translate(_subtitles("Wembu arrives"))

    assert "Wembu arrives" in captured[0]
    assert "Wembuu arrives" not in captured[0]


def test_proper_nouns_follow_their_own_switch(tmp_path):
    nouns = ProperNounManager(default_path=str(tmp_path / "p.json"))
    nouns.set_items([ProperNounEntry("Wembuu", "温布")])
    translator, client = _translator(
        _glossary(tmp_path), _config(use_proper_nouns=True), proper_noun_manager=nouns
    )
    translator.translate(_subtitles("Wembuu arrives"))
    assert PROPER_NOUN_HEADER in client.user_prompts[0]

    translator, client = _translator(
        _glossary(tmp_path), _config(use_proper_nouns=False), proper_noun_manager=nouns
    )
    translator.translate(_subtitles("plain"))
    assert PROPER_NOUN_HEADER not in client.user_prompts[0]


def test_no_context_analysis_section_survives_anywhere(tmp_path):
    """上下文分析链路已整体删除，任何提示词都不得再出现它的痕迹。"""
    translator, client = _translator(_glossary(tmp_path), _config())
    translator.translate(_subtitles("plain"))
    assert "Context Analysis" not in client.system_prompts[0]


# ---------------------------------------------------------------------------
# 后处理
# ---------------------------------------------------------------------------
def test_post_replace_applies_rules_absent_from_the_prompt(tmp_path):
    glossary = _glossary(
        tmp_path,
        Rule("abcabc", "XYZ"),
        Rule("译文1", "已替换"),
    )
    translator, client = _translator(glossary, _config())
    result = translator.translate(_subtitles("abcabc here"))

    assert _glossary_sources(client.user_prompts[0]) == ["abcabc"]
    assert result[1] == "已替换", "后处理仍遍历全部启用规则"


def test_post_replace_is_skipped_in_prompt_only_mode(tmp_path):
    glossary = _glossary(tmp_path, Rule("译文1", "已替换"))
    translator, _ = _translator(
        glossary, _config(glossary_mode=GLOSSARY_MODE_PROMPT_ONLY)
    )
    assert translator.translate(_subtitles("plain"))[1] == "译文1"


def test_replace_only_mode_still_post_replaces(tmp_path):
    glossary = _glossary(tmp_path, Rule("译文1", "已替换"))
    translator, client = _translator(
        glossary, _config(glossary_mode=GLOSSARY_MODE_REPLACE_ONLY)
    )
    assert translator.translate(_subtitles("plain"))[1] == "已替换"
    assert GLOSSARY_HEADER not in client.user_prompts[0]


def test_post_replace_knowledge_is_compiled_once_per_run(tmp_path):
    glossary = _glossary(tmp_path, Rule("abcabc", "XYZ"))
    translator, _ = _translator(glossary, _config())
    translator.translate(_subtitles("abcabc here", "abcabc again"))

    first = translator._post_replace_knowledge()
    assert first is translator._post_replace_knowledge()


# ---------------------------------------------------------------------------
# 文件名翻译
# ---------------------------------------------------------------------------
def _filename_client(monkeypatch, captured: Dict[str, str]):
    class FakeClient:
        def __init__(self, config):
            self.config = config

        def chat(self, system_prompt, user_prompt, options):
            captured["system"] = system_prompt
            captured["user"] = user_prompt
            return "翻译后的 abcabc"

    monkeypatch.setattr(filename_translator, "LLMClient", FakeClient)


def test_filename_translation_reuses_the_global_policy(tmp_path, monkeypatch):
    captured: Dict[str, str] = {}
    _filename_client(monkeypatch, captured)
    glossary = _glossary(tmp_path, Rule("abcabc", "XYZ"), Rule("qwrtpz", "Q"))
    nouns = ProperNounManager(default_path=str(tmp_path / "p.json"))
    nouns.set_items([ProperNounEntry("Wembuu", "温布")])

    result = filename_translator.translate_filename(
        "abcabc Wembuu S01E01",
        "English",
        "Simplified Chinese",
        APIConfig(base_url="http://x/v1", model="m"),
        glossary=glossary,
        proper_noun_manager=nouns,
        glossary_mode=GLOSSARY_MODE_PRE_PROMPT_POST,
    )

    assert _glossary_sources(captured["system"]) == ["abcabc"], "相似度检测只看 stem"
    assert PROPER_NOUN_HEADER in captured["system"]
    assert result == "翻译后的 XYZ", "文件名同样走 post-replace"


def test_filename_translation_excludes_unrelated_proper_nouns_by_default(tmp_path, monkeypatch):
    captured: Dict[str, str] = {}
    _filename_client(monkeypatch, captured)
    nouns = ProperNounManager(default_path=str(tmp_path / "p.json"))
    nouns.set_items([ProperNounEntry("Wembuu", "温布")])

    filename_translator.translate_filename(
        "abcabc S01E01",
        "English",
        "Simplified Chinese",
        APIConfig(base_url="http://x/v1", model="m"),
        glossary=_glossary(tmp_path, Rule("abcabc", "XYZ")),
        proper_noun_manager=nouns,
    )

    assert PROPER_NOUN_HEADER not in captured["system"]


def test_filename_translation_never_reads_a_context_sidecar(tmp_path, monkeypatch):
    captured: Dict[str, str] = {}
    _filename_client(monkeypatch, captured)
    filename_translator.translate_filename(
        "abcabc",
        "English",
        "Simplified Chinese",
        APIConfig(base_url="http://x/v1", model="m"),
        glossary=_glossary(tmp_path, Rule("abcabc", "XYZ")),
    )
    assert "Context Analysis" not in captured["system"]


def test_filename_legacy_mode_migrates_to_replace_only(tmp_path, monkeypatch):
    captured: Dict[str, str] = {}
    _filename_client(monkeypatch, captured)
    result = filename_translator.translate_filename(
        "abcabc",
        "English",
        "Simplified Chinese",
        APIConfig(base_url="http://x/v1", model="m"),
        glossary=_glossary(tmp_path, Rule("abcabc", "XYZ")),
        glossary_mode="post_replace_only",
    )
    assert GLOSSARY_HEADER not in captured["system"]
    assert result == "翻译后的 XYZ"


def test_filename_force_all_sends_every_rule(tmp_path, monkeypatch):
    captured: Dict[str, str] = {}
    _filename_client(monkeypatch, captured)
    filename_translator.translate_filename(
        "unrelated stem",
        "English",
        "Simplified Chinese",
        APIConfig(base_url="http://x/v1", model="m"),
        glossary=_glossary(tmp_path, Rule("abcabc", "XYZ"), Rule("qwrtpz", "Q")),
        prompt_force_all=True,
    )
    assert _glossary_sources(captured["system"]) == ["abcabc", "qwrtpz"]


# ---------------------------------------------------------------------------
# 进度契约
# ---------------------------------------------------------------------------
def test_contract_changes_when_the_policy_changes(tmp_path):
    subtitles = _subtitles("abcabc here")
    glossary = _glossary(tmp_path, Rule("abcabc", "XYZ"))
    base = build_progress_contract(subtitles, _config(), glossary=glossary)

    assert base == build_progress_contract(subtitles, _config(), glossary=glossary)
    assert base != build_progress_contract(
        subtitles, _config(glossary_mode=GLOSSARY_MODE_PROMPT_ONLY), glossary=glossary
    )
    assert base != build_progress_contract(
        subtitles, _config(glossary_prompt_force_all=True), glossary=glossary
    )
    assert base != build_progress_contract(
        subtitles, _config(glossary_prompt_similarity=0.75), glossary=glossary
    )
    assert base != build_progress_contract(
        subtitles, _config(glossary_prompt_min_matching_chars=3), glossary=glossary
    )
    assert base != build_progress_contract(
        subtitles, _config(proper_noun_prompt_force_all=True), glossary=glossary
    )
    assert base != build_progress_contract(
        subtitles, _config(proper_noun_prompt_similarity=0.75), glossary=glossary
    )
    assert base != build_progress_contract(
        subtitles, _config(proper_noun_prompt_min_matching_chars=3), glossary=glossary
    )


def test_contract_changes_when_the_knowledge_changes(tmp_path):
    subtitles = _subtitles("abcabc here")
    glossary = _glossary(tmp_path, Rule("abcabc", "XYZ"))
    base = build_progress_contract(subtitles, _config(), glossary=glossary)

    glossary.set_items([Rule("abcabc", "OTHER")])
    assert base != build_progress_contract(subtitles, _config(), glossary=glossary)


def test_contract_changes_when_rule_order_changes(tmp_path):
    """顺序参与级联替换，重排等于换了一套规则。"""
    subtitles = _subtitles("plain")
    first = _glossary(tmp_path, Rule("Aaa", "Bbb"), Rule("Bbb", "Ccc"))
    base = build_progress_contract(subtitles, _config(), glossary=first)

    first.set_items([Rule("Bbb", "Ccc"), Rule("Aaa", "Bbb")])
    assert base != build_progress_contract(subtitles, _config(), glossary=first)


def test_contract_covers_the_detection_baseline(tmp_path):
    """同样的处理后文本可以来自不同的原文，契约必须区分。"""
    subtitles = _subtitles("Wembu arrives")
    glossary = _glossary(tmp_path, Rule("Wembuu", "Wembu"))
    base = build_progress_contract(
        subtitles, _config(), glossary=glossary, detect_texts={1: "Wembuu arrives"}
    )
    other = build_progress_contract(
        subtitles, _config(), glossary=glossary, detect_texts={1: "Wembu arrives"}
    )
    assert base != other


def test_contract_carries_the_three_algorithm_versions(tmp_path):
    from core.terms.matching import algorithm_versions

    assert set(algorithm_versions()) == {"pre_replace", "prompt_match", "post_replace"}
    assert all(algorithm_versions().values())


def test_contract_survives_a_broken_manager(tmp_path):
    class Exploding:
        @property
        def rules(self):
            raise RuntimeError("boom")

        items = []

    contract = build_progress_contract(_subtitles("x"), _config(), glossary=Exploding())
    assert isinstance(contract, str) and contract


# ---------------------------------------------------------------------------
# 批次 8a：S2 P3 —— 文件名清理的 Windows 防护
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("CON", "_CON"),
        ("con.part1", "_con.part1"),
        ("COM1", "_COM1"),
        ("LPT9", "_LPT9"),
        ("片名.", "片名"),
        ("片名. ", "片名"),
        ("片\x00名", "片名"),
    ],
)
def test_translated_filenames_survive_windows(raw, expected):
    """模型返回的是任意文本：保留设备名、结尾点号与控制字符都能通过旧的清理。

    ``CON.srt`` 打开时会落到设备上而不是文件，导出报错且原因难懂。
    """
    assert filename_translator._sanitize_filename(raw) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("普通片名", "普通片名"),
        ("CONCERT", "CONCERT"),
        ("a.b.c", "a.b.c"),
        ("Season 1 / 2", "Season 1  2"),
        ("两行\n片名", "两行 片名"),
    ],
)
def test_normal_filenames_are_left_alone(raw, expected):
    """正向对照：新增防护不得改写正常文件名（``CONCERT`` 不是保留名）。"""
    assert filename_translator._sanitize_filename(raw) == expected
