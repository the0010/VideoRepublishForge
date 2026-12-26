from __future__ import annotations

import copy
import hashlib
import json
from types import SimpleNamespace

from core.llm.types import APIConfig
from core.subtitles import PostProcessSettings
from core.terms.matching import Rule
from core.terms.prompt_policy import (
    TERM_USAGE_INSTRUCTION,
    PromptKnowledge,
    render_glossary_section,
    render_proper_noun_section,
)
from subforge_app.progress_manager import build_progress_contract
from subforge_app.glossary_manager import GlossaryManager
from subforge_app.run_snapshot import TranslationRunSnapshot
from subforge_app.srt_parser import Subtitle
from subforge_app.translator import (
    BATCH_MODE_FIXED,
    BatchConfig,
    TranslateConfig,
    assemble_system_prompt,
    build_user_prompt,
    estimate_prompt_tokens_coarse,
    estimate_translation_output_tokens,
)


def _payload() -> dict:
    return {
        "previous_context": [{"text": "He is here", "txt": "他在这里"}],
        "subtitles_to_translate": [
            {"id": 21, "text": "Wembuu enters."},
            {"id": 22, "text": "Ada, wait!"},
        ],
        "next_context": [{"text": "They leave."}],
    }


def _knowledge(glossary_source: str, noun_source: str) -> PromptKnowledge:
    return PromptKnowledge(
        glossary_section=render_glossary_section([(glossary_source, "Wembu")]),
        proper_noun_section=render_proper_noun_section([(noun_source, "艾达")]),
    )


def _regression_knowledge() -> PromptKnowledge:
    return PromptKnowledge(
        glossary_section=render_glossary_section(
            [("Wembuu", "Wembu")]
        ),
        proper_noun_section=render_proper_noun_section(
            [
                ("Wembu", "温布"),
                ("Ada", "艾达"),
                ("Dream", "Dream"),
                ("No Translation Name", ""),
            ]
        ),
    )


def test_both_system_prefixes_are_stable_across_terms_and_retries():
    system_prompts = []
    for low_cost_mode in (False, True):
        config = TranslateConfig(
            source_lang="English",
            target_lang="Simplified Chinese",
            low_cost_mode=low_cost_mode,
        )
        first = assemble_system_prompt(_knowledge("Wembuu", "Ada"), config)
        later_batch = assemble_system_prompt(
            _knowledge("Wembuu variant", "Ada Lovelace"),
            config,
            has_prev_context=True,
        )

        assert first == later_batch
        assert TERM_USAGE_INSTRUCTION in first
        assert "逐条" in first
        if low_cost_mode:
            assert "上下文只读" in first
        else:
            assert "previous_context" in first and "next_context" in first
        assert "本批的专有名词候选" not in first
        assert "target" in first
        assert '"Wembuu" -> "Wembu"' not in first
        assert "源语言：English；目标语言：Simplified Chinese" in first
        system_prompts.append(first)

    assert len(system_prompts) == 2

    other_language = TranslateConfig(
        source_lang="English",
        target_lang="Japanese",
    )
    other_prompt = assemble_system_prompt(_knowledge("x", "y"), other_language)
    stable_prefix, _, _ = system_prompts[0].partition("\n\n源语言：")
    other_prefix, _, _ = other_prompt.partition("\n\n源语言：")
    assert stable_prefix == other_prefix


def test_batch_terms_use_user_message_with_default_compact_json():
    payload = _payload()
    config = TranslateConfig(batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=2))
    knowledge = _regression_knowledge()

    normal = build_user_prompt(
        payload,
        "English",
        "Simplified Chinese",
        prompt_knowledge=knowledge,
        compact_json=False,
        cache_optimized=False,
    )

    marker = "输入数据："
    review_instruction = "输出前核对人名与术语映射，纠正漏用；只返回结果。"
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    assert normal.endswith(marker + serialized)
    assert normal.index(review_instruction) < normal.index(marker)
    for entry in (
        '"Wembuu" -> "Wembu"',
        '"Wembu" -> "温布"',
        '"Ada" -> "艾达"',
        '"Dream" -> "Dream"',
        '"No Translation Name" (proper noun; translation not specified)',
    ):
        assert entry in normal
    assert "准确返回 2 条 JSON 结果" in normal
    assert "超长控制" not in normal

    pretty = json.dumps(payload, ensure_ascii=False, indent=2)
    assert len(serialized) < len(pretty)


def test_low_cost_mode_shortens_rules_but_keeps_output_and_context_contracts():
    knowledge = _knowledge("Wembuu", "Ada")
    standard_config = TranslateConfig(context_revision="force_all")
    low_cost_config = TranslateConfig(context_revision="force_all", low_cost_mode=True)
    standard = assemble_system_prompt(knowledge, standard_config)
    low_cost = assemble_system_prompt(knowledge, low_cost_config)

    assert len(low_cost) < len(standard)
    for prompt in (standard, low_cost):
        assert "逐条" in prompt
        assert "不得漏译" in prompt or "不得遗漏" in prompt
        assert '"tsl"' in prompt
        assert "target" in prompt

    standard_user = build_user_prompt(
        _payload(), "English", "Simplified Chinese", "force_all",
        prompt_knowledge=knowledge,
    )
    low_cost_user = build_user_prompt(
        _payload(), "English", "Simplified Chinese", "force_all",
        prompt_knowledge=knowledge,
        low_cost_mode=True,
    )
    assert len(low_cost_user) < len(standard_user)
    assert "Wembuu" in low_cost_user and "Ada" in low_cost_user
    assert "previous_context" in low_cost_user


def test_output_estimate_counts_translation_rows_but_not_context_rows():
    payload = {
        "previous_context": [{"text": "old context " * 100}],
        "subtitles_to_translate": [{"id": 1, "text": "Hello there."}],
        "next_context": [{"text": "future context " * 100}],
    }
    without_context = {
        "subtitles_to_translate": [{"id": 1, "text": "Hello there."}]
    }

    assert estimate_translation_output_tokens(payload, "Simplified Chinese") == (
        estimate_translation_output_tokens(without_context, "Simplified Chinese")
    )
    two_rows = {
        "subtitles_to_translate": [
            {"id": 1, "text": "Hello there."},
            {"id": 2, "text": "Wait here."},
        ]
    }
    assert estimate_translation_output_tokens(two_rows, "Simplified Chinese") > (
        estimate_translation_output_tokens(without_context, "Simplified Chinese")
    )


def test_prompt_v3_and_low_cost_mode_invalidate_v2_and_cross_mode_runs(monkeypatch):
    subtitle = Subtitle(
        id=1,
        start="00:00:00,000",
        end="00:00:01,000",
        text="Hello",
    )
    stable_config = TranslateConfig()
    low_cost_config = TranslateConfig(low_cost_mode=True)
    stable_snapshot = TranslationRunSnapshot.capture(
        api_config=APIConfig(model="m"), translate_config=stable_config
    )
    low_cost_snapshot = TranslationRunSnapshot.capture(
        api_config=APIConfig(model="m"), translate_config=low_cost_config
    )

    assert stable_snapshot.semantic_payload()["prompt"]["prompt_layout"] == (
        "stable_system_prefix_v3"
    )
    assert stable_snapshot.semantic_payload()["prompt"]["low_cost_mode"] is False
    assert low_cost_snapshot.semantic_payload()["prompt"]["low_cost_mode"] is True
    assert stable_snapshot.semantic_fingerprint != low_cost_snapshot.semantic_fingerprint
    v2_snapshot_payload = copy.deepcopy(stable_snapshot.semantic_payload())
    v2_snapshot_payload["prompt"]["prompt_layout"] = "stable_system_prefix_v2"
    v2_snapshot_fingerprint = hashlib.sha256(
        json.dumps(
            v2_snapshot_payload, ensure_ascii=False, sort_keys=True, default=str
        ).encode("utf-8")
    ).hexdigest()
    assert stable_snapshot.semantic_fingerprint != v2_snapshot_fingerprint

    import subforge_app.progress_manager as progress_manager_module

    real_sha256 = hashlib.sha256
    captured_payloads: list[bytes] = []

    def capture_sha256(value=b""):
        captured_payloads.append(value)
        return real_sha256(value)

    monkeypatch.setattr(
        progress_manager_module,
        "hashlib",
        SimpleNamespace(sha256=capture_sha256),
    )
    current_contract = build_progress_contract([subtitle], stable_config)
    serialized = captured_payloads[-1].decode("utf-8")
    current_payload = json.loads(serialized)
    assert current_payload["prompt"]["prompt_layout"] == (
        "stable_system_prefix_v3"
    )
    assert current_payload["prompt"]["low_cost_mode"] is False
    v2_progress_payload = copy.deepcopy(current_payload)
    v2_progress_payload["prompt"]["prompt_layout"] = "stable_system_prefix_v2"
    v2_progress_contract = real_sha256(
        json.dumps(v2_progress_payload, ensure_ascii=False, sort_keys=True).encode(
            "utf-8"
        )
    ).hexdigest()
    assert current_contract != v2_progress_contract


def test_retired_overlong_attributes_do_not_change_run_identity(tmp_path):
    subtitle = Subtitle(
        id=1,
        start="00:00:00,000",
        end="00:00:01,000",
        text="Hello",
    )
    current = TranslateConfig()
    legacy = TranslateConfig()
    current.overlong_enabled = False
    current.overlong_chars = 10
    current.overlong_prompt_limit = 5
    legacy.overlong_enabled = True
    legacy.overlong_chars = 500
    legacy.overlong_prompt_limit = 300

    current_snapshot = TranslationRunSnapshot.capture(translate_config=current)
    legacy_snapshot = TranslationRunSnapshot.capture(translate_config=legacy)

    assert current_snapshot.semantic_fingerprint == legacy_snapshot.semantic_fingerprint
    assert build_progress_contract([subtitle], current) == build_progress_contract(
        [subtitle], legacy
    )

    rewrapped = TranslationRunSnapshot.capture(
        translate_config=current,
        post_process=PostProcessSettings(
            target_visual_chars=15,
            hard_max_visual_chars=18,
        ),
    )
    other_language = TranslationRunSnapshot.capture(
        translate_config=TranslateConfig(target_lang="Japanese")
    )
    glossary = GlossaryManager(default_path=str(tmp_path / "terms.json"))
    glossary.set_items([Rule("hello", "你好")])
    with_terms = TranslationRunSnapshot.capture(
        translate_config=current,
        glossary=glossary,
    )
    assert rewrapped.semantic_fingerprint != current_snapshot.semantic_fingerprint
    assert other_language.semantic_fingerprint != current_snapshot.semantic_fingerprint
    assert with_terms.semantic_fingerprint != current_snapshot.semantic_fingerprint
    assert build_progress_contract(
        [subtitle], TranslateConfig(target_lang="Japanese")
    ) != build_progress_contract([subtitle], current)


def test_untranslated_person_names_are_explicitly_preserved_in_proper_noun_note():
    section = render_proper_noun_section([("No Translation Name", "")])

    assert "For a person's name, keep the source unchanged" in section
    assert "for other proper nouns" in section
    assert '- "No Translation Name" (proper noun; translation not specified)' in section


def test_shared_term_and_review_instructions_add_bounded_prompt_tokens():
    knowledge = _regression_knowledge()
    payload = _payload()
    review_instruction = "输出前核对人名与术语映射，纠正漏用；只返回结果。"
    old_proper_noun_note = (
        "- These are possible proper-noun matches. Decide from the surrounding context whether each applies.\n"
        "- An entry with a target gives the translation you must use after confirming that proper noun.\n"
        "- An entry without a target only declares that the source text IS a proper noun;\n"
        "  decide from context whether to translate, transliterate, or keep it as-is."
    )
    new_proper_noun_note = (
        "- These are possible proper-noun matches. Decide from the surrounding context whether each applies.\n"
        "- An entry with a target gives the translation you must use after confirming that proper noun.\n"
        "- An entry without a target only declares that the source text IS a proper noun.\n"
        "  For a person's name, keep the source unchanged; for other proper nouns, decide from context whether to translate, transliterate, or keep it as-is."
    )
    old_system_prompts = (
        "你是专业字幕译者。把源字幕自然、准确地译为目标语言，尽量保留原意、语气和断句。\n\n"
        "仅翻译 `subtitles_to_translate`，逐条保留原 ID，不得漏译、合并或拆分。`previous_context` 与 `next_context` 只作只读参考，不得输出其内容。\n"
        "结合上下文使用本批术语；字段拼写提示不是无条件替换。专有名词条目有 target 时使用该映射；未列出的人名保留原文。\n"
        "保留原文换行和未完句的语气。只返回 JSON：{\"tsl\":[{\"id\":1,\"txt\":\"译文\"}]}，每条只含对应 ID 与译文，不附解释或 Markdown。",
        "把待译字幕译为目标语言，表达自然且忠实原意。\n"
        "只译 `subtitles_to_translate`，逐条原样返回 ID，不得遗漏、合并或拆分；上下文只读，不得输出。按语境使用术语；有 target 的专名用指定译名，未列出的人名保留原文。保持断句和换行。仅返回合法 JSON：{\"tsl\":[{\"id\":1,\"txt\":\"译文\"}]}，不加说明。",
    )

    for low_cost_mode, old_system in zip((False, True), old_system_prompts):
        config = TranslateConfig(
            source_lang="English",
            target_lang="Simplified Chinese",
            low_cost_mode=low_cost_mode,
        )
        system = assemble_system_prompt(knowledge, config)
        user = build_user_prompt(
            payload,
            "English",
            "Simplified Chinese",
            prompt_knowledge=knowledge,
            low_cost_mode=low_cost_mode,
        )
        old_user = user.replace(review_instruction + "\n", "", 1).replace(
            new_proper_noun_note, old_proper_noun_note, 1
        )
        old_system_with_languages = (
            old_system + "\n\n源语言：English；目标语言：Simplified Chinese。"
        )
        delta = estimate_prompt_tokens_coarse(system + user) - (
            estimate_prompt_tokens_coarse(old_system_with_languages + old_user)
        )

        assert TERM_USAGE_INSTRUCTION in system
        assert 0 < delta < 200
