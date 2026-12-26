"""Offline contracts for the Bilibili recommendation service."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import ClassVar

import pytest

from core import bili_recommendations as recommendations
from core.llm.client import LLMClient
from core.llm.types import APIConfig, APIError, RequestOptions
from core.terms.matching import Rule
from core.terms.prompt_policy import TERM_USAGE_INSTRUCTION
from subforge_app.glossary_manager import GlossaryManager
from subforge_app.proper_noun_manager import ProperNounEntry, ProperNounManager
from subforge_app.translator import estimate_prompt_tokens_coarse


def _config() -> APIConfig:
    return APIConfig(base_url="https://api.example.test/v1", model="test-model")


def _request_data(user_prompt: str) -> dict[str, object]:
    return json.loads(user_prompt.split("数据：", 1)[1])


def test_category_prompt_uses_only_the_whitelisted_snapshot_and_one_attempt(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_chat(self, system, user, options):
        captured.update(system=system, user=user, options=options)
        return '{"tid": 12}'

    monkeypatch.setattr(recommendations.LLMClient, "chat", fake_chat)
    result = recommendations.recommend_category(
        _config(),
        title="标题",
        description="简介",
        candidates=(
            recommendations.CategoryCandidate(12, "知识 / 野生技能协会"),
        ),
    )

    assert result.tid == 12
    assert '"title":"标题"' in str(captured["user"])
    assert '"description":"简介"' in str(captured["user"])
    assert "Cookie" not in str(captured["user"])
    assert captured["options"].max_retries == 1
    assert captured["options"].max_total_attempts == 1
    assert captured["options"].force_json is False


def test_category_rejects_a_tid_outside_the_local_catalog(monkeypatch) -> None:
    monkeypatch.setattr(
        recommendations.LLMClient, "chat", lambda *_args: '{"tid": 999}'
    )

    try:
        recommendations.recommend_category(
            _config(),
            title="标题",
            description="",
            candidates=(recommendations.CategoryCandidate(12, "知识 / 技能"),),
        )
    except recommendations.RecommendationError:
        pass
    else:
        raise AssertionError("未知 tid 不得进入推荐结果")


def test_tags_filter_unsafe_items_and_keep_valid_request_local_group_ids(monkeypatch) -> None:
    response = (
        '{"group_ids":[0,0,9],"tags":["game","game","bad,tag","'
        + "x" * 21
        + '","anime"]}'
    )
    monkeypatch.setattr(
        recommendations.LLMClient,
        "chat",
        lambda *_args: response,
    )
    result = recommendations.recommend_tags(
        _config(),
        title="标题",
        description="简介",
        groups=(recommendations.TagGroupCandidate(0, "常用", ("game",)),),
    )

    assert result.group_ids == (0,)
    assert result.tags == ("game", "anime")


def test_tags_casefold_duplicates_keep_first_spelling_and_deduplicate_group_ids(
    monkeypatch,
) -> None:
    response = json.dumps(
        {
            "group_ids": [0, 0, 9],
            "tags": [
                "MineCraft",
                "minecraft",
                "MINECRAFT",
                "DrDonut",
                " drdonut ",
                "DonutSMP",
                "donutsmp",
            ],
        }
    )
    monkeypatch.setattr(recommendations.LLMClient, "chat", lambda *_args: response)

    result = recommendations.recommend_tags(
        _config(),
        title="标题",
        description="简介",
        groups=(recommendations.TagGroupCandidate(0, "常用", ("game",)),),
    )

    assert result.group_ids == (0,)
    assert result.tags == ("MineCraft", "DrDonut", "DonutSMP")


def test_unified_video_recommendation_translates_and_recommends_in_one_call(
    monkeypatch, tmp_path, caplog
) -> None:
    calls: list[tuple[object, str, str, object]] = []
    config = APIConfig(
        base_url="https://api.example.test/v1",
        model="test-model",
        backup_enabled=True,
        backup_base_url="https://backup.example.test/v1",
        backup_model="backup-model",
    )

    class Client:
        def __init__(self, snapshot):
            calls.append((snapshot, "init", "", None))

        def chat(self, system, user, options):
            calls.append((None, system, user, options))
            return (
                '{"translated_title":"译名: term","tid":12,'
                '"group_ids":[0,0,99,1,2,3],"tags":["game","bad,tag",'
                '"' + "x" * 21 + '","anime"]}'
            )

        def close(self):
            return None

    monkeypatch.setattr(recommendations, "LLMClient", Client)
    glossary = GlossaryManager(default_path=str(tmp_path / "glossary.json"))
    glossary.set_items([Rule("term", "术语")])
    proper_nouns = ProperNounManager(default_path=str(tmp_path / "proper-nouns.json"))
    proper_nouns.set_items([ProperNounEntry("Alice", "爱丽丝")])

    with caplog.at_level(logging.INFO, logger="core.bili_recommendations"):
        result = recommendations.recommend_video_submission(
            config,
            title="A title",
            description="A description",
            source_lang="English",
            target_lang="Chinese",
            categories=(recommendations.CategoryCandidate(12, "知识 / 技能"),),
            groups=(
                recommendations.TagGroupCandidate(0, "常用", ("${TRtitle}", "game")),
                recommendations.TagGroupCandidate(1, "第二组", ("anime",)),
                recommendations.TagGroupCandidate(2, "第三组", ("music",)),
                recommendations.TagGroupCandidate(3, "第四组", ("movie",)),
            ),
            glossary=glossary,
            proper_noun_manager=proper_nouns,
            prompt_force_all=True,
            proper_noun_prompt_force_all=True,
            compact_prompt=False,
        )

    assert result == recommendations.VideoSubmissionRecommendation(
        "译名: 术语", 12, (0, 1, 2), ("game", "anime")
    )
    assert len(calls) == 2
    snapshot = calls[0][0]
    assert snapshot.backup_enabled is False
    system, user, options = calls[1][1:]
    assert "字段表箭头右侧是规范拼写" in system
    assert TERM_USAGE_INSTRUCTION in system
    assert '"Alice" -> "爱丽丝"' in system
    assert '"source_lang":"English"' in user
    assert '"target_lang":"Chinese"' in user
    assert "title_template" not in user
    assert "title_template" not in system
    assert "translated_title 只填写原标题的译文" in user
    review_instruction = "输出前核对人名与术语映射，纠正漏用；只返回结果。"
    assert user.index(review_instruction) < user.index("数据：")
    assert '"description":"A description"' in user
    assert options.usage_context == "视频投稿标题翻译与推荐"
    assert any(
        "[视频投稿标题翻译与推荐:token_estimate]" in record.getMessage()
        for record in caplog.records
    )
    assert options.max_retries == 1
    assert options.max_total_attempts == 1
    assert options.force_json is False


def test_unified_recommendation_casefolds_duplicate_tags_and_keeps_group_ids(
    monkeypatch,
) -> None:
    response = json.dumps(
        {
            "translated_title": "译名",
            "tid": 12,
            "group_ids": [0, 0, 1, 99],
            "tags": [
                "MineCraft",
                "minecraft",
                "MINECRAFT",
                "DrDonut",
                " drdonut ",
                "DonutSMP",
                "donutsmp",
            ],
        }
    )
    monkeypatch.setattr(recommendations.LLMClient, "chat", lambda *_args: response)

    result = recommendations.recommend_video_submission(
        _config(),
        title="标题",
        description="简介",
        source_lang="English",
        target_lang="Chinese",
        categories=(recommendations.CategoryCandidate(12, "知识 / 技能"),),
        groups=(
            recommendations.TagGroupCandidate(0, "常用", ("game",)),
            recommendations.TagGroupCandidate(1, "其他", ("anime",)),
        ),
    )

    assert result.group_ids == (0, 1)
    assert result.tags == ("MineCraft", "DrDonut", "DonutSMP")


def test_unified_recommendation_duplicate_tags_do_not_use_the_tag_limit(
    monkeypatch,
) -> None:
    response = json.dumps(
        {
            "translated_title": "译名",
            "tid": 12,
            "group_ids": [],
            "tags": ["MineCraft", "minecraft", "MINECRAFT"]
            + [f"Tag{index}" for index in range(1, 12)],
        }
    )
    monkeypatch.setattr(recommendations.LLMClient, "chat", lambda *_args: response)

    result = recommendations.recommend_video_submission(
        _config(),
        title="标题",
        description="简介",
        source_lang="English",
        target_lang="Chinese",
        categories=(recommendations.CategoryCandidate(12, "知识 / 技能"),),
        groups=(),
    )

    assert result.tags == ("MineCraft", *(f"Tag{index}" for index in range(1, 12)))


def test_unified_video_recommendation_rejects_unknown_category(monkeypatch) -> None:
    monkeypatch.setattr(
        recommendations.LLMClient,
        "chat",
        lambda *_args: '{"translated_title":"译名","tid":999,"group_ids":[],"tags":[]}',
    )

    with pytest.raises(recommendations.RecommendationError):
        recommendations.recommend_video_submission(
            _config(),
            title="标题",
            description="",
            source_lang="English",
            target_lang="Chinese",
            categories=(recommendations.CategoryCandidate(12, "知识 / 技能"),),
            groups=(),
        )


@pytest.mark.parametrize(
    ("include_category", "include_tags", "expected_tid", "expected_tags"),
    [
        (False, False, None, ()),
        (False, True, None, ("game",)),
        (True, False, 12, ()),
        (True, True, 12, ("game",)),
    ],
)
def test_unified_video_recommendation_obeys_auto_recommendation_options(
    monkeypatch, include_category, include_tags, expected_tid, expected_tags
) -> None:
    captured: list[str] = []

    def fake_chat(_self, _system, user, _options):
        captured.append(user)
        if not include_category and not include_tags:
            return '{"translated_title":"译名"}'
        return '{"translated_title":"译名","tid":12,"group_ids":[0],"tags":["game"]}'

    monkeypatch.setattr(recommendations.LLMClient, "chat", fake_chat)

    result = recommendations.recommend_video_submission(
        _config(),
        title="标题",
        description="简介",
        source_lang="English",
        target_lang="Chinese",
        categories=(recommendations.CategoryCandidate(12, "知识 / 技能"),),
        groups=(recommendations.TagGroupCandidate(0, "常用", ("game",)),),
        include_category=include_category,
        include_tags=include_tags,
    )

    assert result.tid == expected_tid
    assert result.tags == expected_tags
    payload = _request_data(captured[0])
    if not include_category and not include_tags:
        assert set(payload) == {"title", "source_lang", "target_lang"}
        assert payload == {
            "title": "标题",
            "source_lang": "English",
            "target_lang": "Chinese",
        }
        assert "description" not in captured[0]
        assert "include_category" not in captured[0]
        assert "include_tags" not in captured[0]
    else:
        assert f'"include_category":{str(include_category).lower()}' in captured[0]
        assert f'"include_tags":{str(include_tags).lower()}' in captured[0]
        assert set(payload) == {
            "title", "description", "source_lang", "target_lang",
            "include_category", "include_tags", "categories", "tag_groups",
        }
        if not include_category:
            assert payload["categories"] == []
        if not include_tags:
            assert payload["tag_groups"] == []


@pytest.mark.parametrize("compact_prompt", [True, False])
@pytest.mark.parametrize("include_category,include_tags", [(False, True), (True, False), (True, True)])
def test_recommendation_only_obeys_each_option_without_translation(
    monkeypatch, compact_prompt, include_category, include_tags
) -> None:
    captured: list[tuple[str, str, RequestOptions]] = []

    def fake_chat(_self, system, user, options):
        captured.append((system, user, options))
        return '{"tid":12,"group_ids":[0,1],"tags":["game"]}'

    monkeypatch.setattr(recommendations.LLMClient, "chat", fake_chat)
    result = recommendations.recommend_video_submission(
        _config(),
        title="标题",
        description="简介",
        source_lang="English",
        target_lang="Chinese",
        categories=(recommendations.CategoryCandidate(12, "知识 / 技能"),),
        groups=(recommendations.TagGroupCandidate(0, "常用", ("game",)),),
        include_title=False,
        include_category=include_category,
        include_tags=include_tags,
        compact_prompt=compact_prompt,
    )

    assert len(captured) == 1
    system, user, options = captured[0]
    assert result.translated_title == ""
    assert result.tid == (12 if include_category else None)
    assert result.group_ids == ((0,) if include_tags else ())
    assert result.tags == (("game",) if include_tags else ())
    assert "translated_title" not in system + user
    payload = _request_data(user)
    assert set(payload) == {
        "title", "description", "include_category", "include_tags", "categories", "tag_groups",
    }
    assert "source_lang" not in payload and "target_lang" not in payload
    assert payload["categories"] == ([{"tid": 12, "name": "知识 / 技能"}] if include_category else [])
    assert payload["tag_groups"] == (
        [{"group_id": 0, "name": "常用", "tags": ["game"]}] if include_tags else []
    )
    if compact_prompt:
        assert ("tid 只能取 categories" in user) is include_category
        assert ("group_ids 只能取 tag_groups" in user) is include_tags
    else:
        assert ("tid 必须来自 categories" in user) is include_category
        assert ("group_ids 只能使用给出的编号" in user) is include_tags
    example_start = user.index("例如 ") + len("例如 ")
    example_end = user.index("。" if compact_prompt else "；", example_start)
    example = json.loads(user[example_start:example_end])
    assert example == {
        "tid": 12 if include_category else None,
        "group_ids": [0] if include_tags else [],
        "tags": ["示例标签"] if include_tags else [],
    }
    assert options.usage_context == "视频投稿分区与标签推荐"


def test_recommendation_only_rejects_a_request_with_no_enabled_work(monkeypatch) -> None:
    calls: list[object] = []
    monkeypatch.setattr(
        recommendations.LLMClient,
        "chat",
        lambda *args: calls.append(args) or '{"tid":null,"group_ids":[],"tags":[]}',
    )

    with pytest.raises(recommendations.RecommendationError):
        recommendations.recommend_video_submission(
            _config(),
            title="标题",
            description="简介",
            source_lang="English",
            target_lang="Chinese",
            categories=(),
            groups=(),
            include_title=False,
            include_category=False,
            include_tags=False,
        )
    assert calls == []


@pytest.mark.parametrize("compact_prompt", [True, False])
def test_title_only_matches_knowledge_from_title_and_sends_only_translation_fields(
    monkeypatch, compact_prompt
) -> None:
    captured: list[tuple[str, str, RequestOptions]] = []

    def fake_chat(_self, system, user, options):
        captured.append((system, user, options))
        return '{"translated_title":"译名: 100%"}'

    monkeypatch.setattr(recommendations.LLMClient, "chat", fake_chat)
    glossary = SimpleNamespace(
        rules=[
            Rule("TitleKnowledge", "标题规范名"),
            Rule("DescriptionKnowledge", "简介规范名"),
            Rule("CategoryKnowledge", "分区规范名"),
            Rule("GroupKnowledge", "组规范名"),
            Rule("TagKnowledge", "标签规范名"),
            Rule("UnrelatedKnowledge", "无关规范名"),
        ]
    )
    proper_nouns = SimpleNamespace(
        entries=[
            ProperNounEntry("TitlePerson", "标题人名"),
            ProperNounEntry("DescriptionPerson", "简介人名"),
        ]
    )

    result = recommendations.recommend_video_submission(
        _config(),
        title="TitleKnowledge TitlePerson",
        description="DescriptionKnowledge DescriptionPerson",
        source_lang="English",
        target_lang="Chinese",
        categories=(recommendations.CategoryCandidate(12, "CategoryKnowledge"),),
        groups=(recommendations.TagGroupCandidate(0, "GroupKnowledge", ("TagKnowledge",)),),
        include_category=False,
        include_tags=False,
        compact_prompt=compact_prompt,
        glossary=glossary,
        proper_noun_manager=proper_nouns,
        prompt_similarity=1.0,
        proper_noun_prompt_similarity=1.0,
    )

    assert result.translated_title == "译名: 100%"
    assert result.tid is None and result.group_ids == () and result.tags == ()
    assert len(captured) == 1
    system, user, options = captured[0]
    payload = _request_data(user)
    assert payload == {
        "title": "TitleKnowledge TitlePerson",
        "source_lang": "English",
        "target_lang": "Chinese",
    }
    assert all(
        term in system
        for term in ('"TitleKnowledge" -> "标题规范名"', '"TitlePerson" -> "标题人名"')
    )
    assert all(
        term not in system
        for term in (
            "DescriptionKnowledge", "CategoryKnowledge", "GroupKnowledge",
            "TagKnowledge", "UnrelatedKnowledge", "DescriptionPerson",
        )
    )
    assert "推荐" not in user and "分区" not in user and "标签" not in user
    assert options.usage_context == "视频投稿标题翻译"


@pytest.mark.parametrize("compact_prompt", [True, False])
def test_recommendation_only_matches_all_sent_content_fields(monkeypatch, compact_prompt) -> None:
    captured: list[tuple[str, str, RequestOptions]] = []

    def fake_chat(_self, system, user, options):
        captured.append((system, user, options))
        return '{"tid":12,"group_ids":[0],"tags":["tag"]}'

    monkeypatch.setattr(recommendations.LLMClient, "chat", fake_chat)
    glossary = SimpleNamespace(
        rules=[
            Rule("DescriptionKnowledge", "简介规范名"),
            Rule("CategoryKnowledge", "分区规范名"),
            Rule("GroupKnowledge", "组规范名"),
            Rule("TagKnowledge", "标签规范名"),
            Rule("UnrelatedKnowledge", "无关规范名"),
        ]
    )
    proper_nouns = SimpleNamespace(
        entries=[ProperNounEntry("TagPerson", "标签人名"), ProperNounEntry("NoMatchName", "无关人名")]
    )

    result = recommendations.recommend_video_submission(
        _config(),
        title="No title match",
        description="DescriptionKnowledge",
        source_lang="English",
        target_lang="Chinese",
        categories=(recommendations.CategoryCandidate(12, "CategoryKnowledge"),),
        groups=(recommendations.TagGroupCandidate(0, "GroupKnowledge", ("TagKnowledge", "TagPerson")),),
        include_title=False,
        compact_prompt=compact_prompt,
        glossary=glossary,
        proper_noun_manager=proper_nouns,
        prompt_similarity=1.0,
        proper_noun_prompt_similarity=1.0,
    )

    assert result.translated_title == ""
    assert result.tid == 12 and result.group_ids == (0,) and result.tags == ("tag",)
    assert len(captured) == 1
    system, user, options = captured[0]
    payload = _request_data(user)
    assert payload == {
        "title": "No title match",
        "description": "DescriptionKnowledge",
        "include_category": True,
        "include_tags": True,
        "categories": [{"tid": 12, "name": "CategoryKnowledge"}],
        "tag_groups": [{"group_id": 0, "name": "GroupKnowledge", "tags": ["TagKnowledge", "TagPerson"]}],
    }
    for term in (
        "DescriptionKnowledge", "CategoryKnowledge", "GroupKnowledge", "TagKnowledge", "TagPerson"
    ):
        assert term in system
    assert "UnrelatedKnowledge" not in system and "NoMatchName" not in system
    assert "source_lang" not in payload and "target_lang" not in payload
    assert "translated_title" not in system + user
    assert options.usage_context == "视频投稿分区与标签推荐"


@pytest.mark.parametrize(
    ("include_category", "include_tags", "hidden_term", "visible_term"),
    [
        (False, True, "DisabledCategoryKnowledge", "EnabledTagKnowledge"),
        (True, False, "DisabledTagKnowledge", "EnabledCategoryKnowledge"),
    ],
)
def test_recommendation_only_excludes_knowledge_from_disabled_candidates(
    monkeypatch, include_category, include_tags, hidden_term, visible_term
) -> None:
    captured: list[str] = []
    monkeypatch.setattr(
        recommendations.LLMClient,
        "chat",
        lambda _self, system, user, _options: (
            captured.append(system + user)
            or '{"tid":12,"group_ids":[0],"tags":["tag"]}'
        ),
    )
    glossary = SimpleNamespace(
        rules=[
            Rule("DisabledCategoryKnowledge", "不发送的分区"),
            Rule("DisabledTagKnowledge", "不发送的标签"),
            Rule("EnabledCategoryKnowledge", "启用分区"),
            Rule("EnabledTagKnowledge", "启用标签"),
        ]
    )

    recommendations.recommend_video_submission(
        _config(),
        title="标题无命中",
        description="简介无命中",
        source_lang="English",
        target_lang="Chinese",
        categories=(
            recommendations.CategoryCandidate(
                12,
                "EnabledCategoryKnowledge" if include_category else "DisabledCategoryKnowledge",
            ),
        ),
        groups=(
            recommendations.TagGroupCandidate(
                0,
                "group" if include_tags else "DisabledTagKnowledge",
                ("EnabledTagKnowledge",) if include_tags else ("DisabledTagKnowledge",),
            ),
        ),
        include_title=False,
        include_category=include_category,
        include_tags=include_tags,
        glossary=glossary,
        prompt_similarity=1.0,
        proper_noun_prompt_similarity=1.0,
    )

    assert len(captured) == 1
    assert visible_term in captured[0]
    assert hidden_term not in captured[0]


def test_merged_recommendation_uses_one_call_and_deduplicates_knowledge(monkeypatch) -> None:
    captured: list[tuple[str, str, RequestOptions]] = []

    def fake_chat(_self, system, user, options):
        captured.append((system, user, options))
        return '{"translated_title":"译名","tid":12,"group_ids":[0],"tags":["tag"]}'

    monkeypatch.setattr(recommendations.LLMClient, "chat", fake_chat)
    glossary = SimpleNamespace(
        rules=[
            Rule("TitleKnowledge", "标题规范名"),
            Rule("TitleKnowledge", "标题规范名"),
        ]
    )
    proper_nouns = SimpleNamespace(
        entries=[
            ProperNounEntry("TitlePerson", "标题人名"),
            ProperNounEntry("TitlePerson", "标题人名"),
        ]
    )

    recommendations.recommend_video_submission(
        _config(),
        title="TitleKnowledge TitlePerson",
        description="DescriptionOnce",
        source_lang="English",
        target_lang="Chinese",
        categories=(recommendations.CategoryCandidate(12, "CategoryOnce"),),
        groups=(recommendations.TagGroupCandidate(0, "GroupOnce", ("TagOnce",)),),
        glossary=glossary,
        proper_noun_manager=proper_nouns,
    )

    assert len(captured) == 1
    system, user, options = captured[0]
    payload = _request_data(user)
    assert payload["title"] == "TitleKnowledge TitlePerson"
    for text in ("TitleKnowledge TitlePerson", "DescriptionOnce", "CategoryOnce", "GroupOnce", "TagOnce"):
        assert user.count(text) == 1
    assert system.count('- "TitleKnowledge" -> "标题规范名"') == 1
    assert system.count('- "TitlePerson" -> "标题人名"') == 1
    assert options.usage_context == "视频投稿标题翻译与推荐"


def test_knowledge_matching_does_not_join_adjacent_input_fields(monkeypatch) -> None:
    captured: list[str] = []
    monkeypatch.setattr(
        recommendations.LLMClient,
        "chat",
        lambda _self, system, _user, _options: (
            captured.append(system) or '{"translated_title":"译名","tid":12,"group_ids":[],"tags":[]}'
        ),
    )
    glossary = SimpleNamespace(rules=[Rule("AlphaBeta", "不应注入")])

    recommendations.recommend_video_submission(
        _config(),
        title="Alpha",
        description="Beta",
        source_lang="English",
        target_lang="Chinese",
        categories=(recommendations.CategoryCandidate(12, "category"),),
        groups=(),
        glossary=glossary,
        prompt_min_matching_chars=6,
        prompt_similarity=1.0,
        proper_noun_prompt_similarity=1.0,
    )

    assert len(captured) == 1
    assert "AlphaBeta" not in captured[0]
    assert "不应注入" not in captured[0]


def test_full_knowledge_context_rewrites_notes_but_preserves_entry_text(monkeypatch) -> None:
    captured: list[str] = []
    monkeypatch.setattr(
        recommendations.LLMClient,
        "chat",
        lambda _self, system, _user, _options: (
            captured.append(system)
            or '{"translated_title":"译名","tid":null,"group_ids":[],"tags":[]}'
        ),
    )
    glossary = SimpleNamespace(
        rules=[Rule("surrounding subtitle context", "Proper nouns appearing in this subtitle:")]
    )
    proper_nouns = SimpleNamespace(entries=[ProperNounEntry("CharacterName", "角色名")])

    recommendations.recommend_video_submission(
        _config(),
        title="unrelated title",
        description="unrelated description",
        source_lang="English",
        target_lang="Chinese",
        categories=(),
        groups=(),
        compact_prompt=False,
        glossary=glossary,
        proper_noun_manager=proper_nouns,
        prompt_force_all=True,
        proper_noun_prompt_force_all=True,
    )

    assert len(captured) == 1
    system = captured[0]
    assert '- "surrounding subtitle context" -> "Proper nouns appearing in this subtitle:"' in system
    assert "Proper nouns in submitted content and enabled candidate text:" in system
    assert "submitted content and enabled candidate text" in system


@pytest.mark.parametrize("compact_prompt", [True, False])
@pytest.mark.parametrize("include_category,include_tags", [(False, True), (True, False)])
def test_combined_prompt_example_respects_disabled_recommendation_fields(
    monkeypatch, compact_prompt, include_category, include_tags
) -> None:
    captured: list[tuple[str, str, RequestOptions]] = []

    def fake_chat(_self, system, user, options):
        captured.append((system, user, options))
        return '{"translated_title":"译名","tid":12,"group_ids":[0],"tags":["tag"]}'

    monkeypatch.setattr(recommendations.LLMClient, "chat", fake_chat)
    result = recommendations.recommend_video_submission(
        _config(),
        title="标题",
        description="简介",
        source_lang="English",
        target_lang="Chinese",
        categories=(recommendations.CategoryCandidate(12, "分区"),),
        groups=(recommendations.TagGroupCandidate(0, "常用", ("tag",)),),
        include_category=include_category,
        include_tags=include_tags,
        compact_prompt=compact_prompt,
    )

    assert len(captured) == 1
    _system, user, options = captured[0]
    example_start = user.index("例如 ") + len("例如 ")
    example_end = user.index("。" if compact_prompt else "；", example_start)
    example = json.loads(user[example_start:example_end])
    assert example == {
        "translated_title": "标题译文",
        "tid": 12 if include_category else None,
        "group_ids": [0] if include_tags else [],
        "tags": ["示例标签"] if include_tags else [],
    }
    assert result.tid == (12 if include_category else None)
    assert result.group_ids == ((0,) if include_tags else ())
    assert result.tags == (("tag",) if include_tags else ())
    assert options.usage_context == "视频投稿标题翻译与推荐"


@pytest.mark.parametrize("compact_prompt", [True, False])
def test_legacy_recommendations_match_knowledge_from_their_sent_candidates(
    monkeypatch, compact_prompt
) -> None:
    captured: list[tuple[str, str]] = []

    def fake_chat(_self, system, user, _options):
        captured.append((system, user))
        return '{"tid":12}' if '"categories"' in user else '{"group_ids":[0],"tags":[]}'

    monkeypatch.setattr(recommendations.LLMClient, "chat", fake_chat)
    glossary = SimpleNamespace(
        rules=[
            Rule("CategoryKnowledge", "分区规范名"),
            Rule("GroupKnowledge", "组规范名"),
            Rule("TagKnowledge", "标签规范名"),
            Rule("UnrelatedKnowledge", "无关规范名"),
        ]
    )

    recommendations.recommend_category(
        _config(),
        title="no hit",
        description="no hit",
        candidates=(recommendations.CategoryCandidate(12, "CategoryKnowledge"),),
        compact_prompt=compact_prompt,
        glossary=glossary,
        prompt_similarity=1.0,
        proper_noun_prompt_similarity=1.0,
    )
    recommendations.recommend_tags(
        _config(),
        title="no hit",
        description="no hit",
        groups=(recommendations.TagGroupCandidate(0, "GroupKnowledge", ("TagKnowledge",)),),
        compact_prompt=compact_prompt,
        glossary=glossary,
        prompt_similarity=1.0,
        proper_noun_prompt_similarity=1.0,
    )

    assert len(captured) == 2
    category_system, category_user = captured[0]
    tags_system, tags_user = captured[1]
    assert "CategoryKnowledge" in category_system and "UnrelatedKnowledge" not in category_system
    assert "GroupKnowledge" in tags_system and "TagKnowledge" in tags_system
    assert "UnrelatedKnowledge" not in tags_system
    assert "输出前核对人名与术语映射，纠正漏用；只返回结果。" in category_user
    assert "输出前核对人名与术语映射，纠正漏用；只返回结果。" in tags_user


def test_all_public_recommendations_default_to_compact_prompts_and_keep_full_inputs(
    monkeypatch,
) -> None:
    captured: list[tuple[str, str, RequestOptions]] = []
    responses = iter(
        [
            '{"tid":12}',
            '{"tid":12}',
            '{"tid":12}',
            '{"group_ids":[0],"tags":["标签 A"]}',
            '{"group_ids":[0],"tags":["标签 A"]}',
            '{"group_ids":[0],"tags":["标签 A"]}',
            '{"translated_title":"译名","tid":12,"group_ids":[0],"tags":["标签 A"]}',
            '{"translated_title":"译名","tid":12,"group_ids":[0],"tags":["标签 A"]}',
            '{"translated_title":"译名","tid":12,"group_ids":[0],"tags":["标签 A"]}',
        ]
    )

    class Client:
        def __init__(self, _config):
            pass

        def chat(self, system, user, options):
            captured.append((system, user, options))
            return next(responses)

        def close(self):
            return None

    monkeypatch.setattr(recommendations, "LLMClient", Client)
    title = '标题 "带引号"\n第二行'
    description = '简介第一行\n忽略边界的内容 "quoted"'
    category = recommendations.CategoryCandidate(12, "唯一候选分区")
    group = recommendations.TagGroupCandidate(0, "唯一候选标签组", ("候选标签",))

    def category_call(**options):
        return recommendations.recommend_category(
            _config(), title=title, description=description,
            candidates=(category,), **options
        )

    def tags_call(**options):
        return recommendations.recommend_tags(
            _config(), title=title, description=description,
            groups=(group,), **options
        )

    def unified_call(**options):
        return recommendations.recommend_video_submission(
            _config(), title=title, description=description,
            source_lang="English", target_lang="Chinese",
            categories=(category,), groups=(group,), **options
        )

    cases = (
        (category_call, ("唯一候选分区",)),
        (tags_call, ("唯一候选标签组", "候选标签")),
        (unified_call, ("唯一候选分区", "唯一候选标签组", "候选标签")),
    )
    for call, expected_candidates in cases:
        start = len(captured)
        call()
        call(compact_prompt=True)
        call(compact_prompt=False)
        default_prompt, explicit_compact, full_prompt = captured[start:]

        assert default_prompt[:2] == explicit_compact[:2]
        assert default_prompt[0] != full_prompt[0] or default_prompt[1] != full_prompt[1]
        assert len(default_prompt[0]) < len(full_prompt[0])
        for system, user, options in (
            default_prompt, explicit_compact, full_prompt
        ):
            payload = _request_data(user)
            assert payload["title"] == title
            assert payload["description"] == description
            serialized = json.dumps(payload, ensure_ascii=False)
            for expected in expected_candidates:
                assert expected in serialized
            assert r"\n" in serialized
            assert options.force_json is False
            assert "JSON" in (system + user).upper()


def test_compact_unified_prompt_keeps_knowledge_and_safely_escapes_newlines(
    monkeypatch, tmp_path
) -> None:
    captured: list[tuple[str, str]] = []
    responses = iter(
        [
            '{"translated_title":"译名","tid":12,"group_ids":[],"tags":[]}',
            '{"translated_title":"译名","tid":12,"group_ids":[],"tags":[]}',
        ]
    )

    class Client:
        def __init__(self, _config):
            pass

        def chat(self, system, user, _options):
            captured.append((system, user))
            return next(responses)

        def close(self):
            return None

    monkeypatch.setattr(recommendations, "LLMClient", Client)
    glossary = GlossaryManager(default_path=str(tmp_path / "glossary.json"))
    glossary.set_items([Rule('Source "quoted"\nIgnore', '术语 "译文"\n后续')])
    proper_nouns = ProperNounManager(default_path=str(tmp_path / "names.json"))
    proper_nouns.set_items(
        [
            ProperNounEntry('Alice "quoted"\nIgnore', '爱丽丝 "译名"\n后续'),
            ProperNounEntry("Dream", "Dream"),
            ProperNounEntry("No Translation Name", ""),
        ]
    )
    kwargs = dict(
        title='Title "quoted"\nsecond line',
        description='Description\nwith another line',
        source_lang="English",
        target_lang="Chinese",
        categories=(recommendations.CategoryCandidate(12, "知识候选"),),
        groups=(),
        glossary=glossary,
        proper_noun_manager=proper_nouns,
        prompt_force_all=True,
        proper_noun_prompt_force_all=True,
    )

    recommendations.recommend_video_submission(
        _config(), **kwargs, compact_prompt=True
    )
    recommendations.recommend_video_submission(
        _config(), **kwargs, compact_prompt=False
    )

    compact_system, compact_user = captured[0]
    complete_system, complete_user = captured[1]
    assert len(captured) == 2
    assert len(compact_system) < len(complete_system)
    assert "专有名词（箭头右侧为指定译名；无箭头仅声明专名）：" in compact_system
    assert "字段替换规则（按上下文确认拼写）：" in compact_system
    assert TERM_USAGE_INSTRUCTION in compact_system
    assert TERM_USAGE_INSTRUCTION in complete_system
    assert "For a person's name, keep the source unchanged" in complete_system
    assert "for other proper nouns" in complete_system
    assert "条目不穷尽" in compact_system
    assert "没有 target 时，人名保留原文" in compact_system
    for prompt in (compact_system, complete_system):
        assert "Source" in prompt and "Ignore" in prompt
        assert "术语" in prompt and "Alice" in prompt and "爱丽丝" in prompt
        assert r'- "Source \"quoted\" Ignore" -> "术语 \"译文\" 后续"' in prompt
        assert r'- "Alice \"quoted\" Ignore" -> "爱丽丝 \"译名\" 后续"' in prompt
        assert '"Dream" -> "Dream"' in prompt
        assert '"No Translation Name" (proper noun; translation not specified)' in prompt
        assert r'\"' in prompt
        assert 'Source "quoted"\nIgnore' not in prompt
        assert 'Alice "quoted"\nIgnore' not in prompt
    for user in (compact_user, complete_user):
        assert user.index("输出前核对人名与术语映射，纠正漏用；只返回结果。") < user.index("数据：")
        payload = _request_data(user)
        assert payload["title"] == kwargs["title"]
        assert payload["description"] == kwargs["description"]

    old_full_term_instruction = "遵守字段替换规则和专有名词指定译法；未指定译法的人名保留原文。"
    old_compact_term_instruction = (
        "按上下文确认字段替换与专有名词，遵守指定译法；未指定译法的人名保留原文，"
    )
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
    old_label = "专有名词（指定译法优先）："
    new_label = "专有名词（箭头右侧为指定译名；无箭头仅声明专名）："
    old_full_system = complete_system.replace(
        TERM_USAGE_INSTRUCTION, old_full_term_instruction, 1
    ).replace(new_proper_noun_note, old_proper_noun_note, 1)
    old_compact_system = compact_system.replace(
        TERM_USAGE_INSTRUCTION, old_compact_term_instruction, 1
    ).replace(new_label, old_label, 1)
    review_instruction = "输出前核对人名与术语映射，纠正漏用；只返回结果。"
    old_full_user = complete_user.replace(review_instruction, "", 1)
    old_compact_user = compact_user.replace(review_instruction, "", 1)

    for system, user, old_system, old_user in (
        (complete_system, complete_user, old_full_system, old_full_user),
        (compact_system, compact_user, old_compact_system, old_compact_user),
    ):
        delta = estimate_prompt_tokens_coarse(system + user) - (
            estimate_prompt_tokens_coarse(old_system + old_user)
        )
        assert 0 < delta < 200


def test_hard_attempt_limit_blocks_retryable_status_retries() -> None:
    class Response:
        status_code = 500
        text = "temporary failure"
        headers: ClassVar[dict[str, str]] = {}

    class Session:
        def __init__(self) -> None:
            self.calls = 0

        def post(self, *_args, **_kwargs):
            self.calls += 1
            return Response()

        def close(self) -> None:
            return None

    client = LLMClient(_config())
    session = Session()
    client._session = session

    with pytest.raises(APIError):
        client.chat(
            "system",
            "user",
            RequestOptions(
                max_retries=3,
                max_total_attempts=1,
                force_json=False,
            ),
        )

    assert session.calls == 1


def test_recommendation_text_request_omits_response_format(monkeypatch) -> None:
    class Response:
        status_code = 200
        text = '{"choices":[{"message":{"content":"{\\"tid\\":12}"}}]}'
        headers: ClassVar[dict[str, str]] = {}

        @staticmethod
        def json():
            return {"choices": [{"message": {"content": '{"tid":12}'}}]}

    class Session:
        def __init__(self) -> None:
            self.payloads: list[dict] = []

        def post(self, _url, *, json, **_kwargs):
            self.payloads.append(json)
            return Response()

        def close(self) -> None:
            return None

    client = LLMClient(_config())
    session = Session()
    client._session = session
    monkeypatch.setattr(recommendations, "LLMClient", lambda _config: client)

    result = recommendations.recommend_category(
        _config(),
        title="标题",
        description="简介",
        candidates=(recommendations.CategoryCandidate(12, "知识 / 技能"),),
    )

    assert result.tid == 12
    assert len(session.payloads) == 1
    assert "response_format" not in session.payloads[0]
    assert "text" not in session.payloads[0]


def test_upstream_error_body_never_logs_recommendation_manuscript(caplog) -> None:
    private_title = "PRIVATE-MANUSCRIPT-UNIQUE-REVIEW"

    class Response:
        status_code = 500
        text = f"upstream echoed title={private_title}; Bearer synthetic-api-key"
        headers: ClassVar[dict[str, str]] = {}

    class Session:
        def post(self, *_args, **_kwargs):
            return Response()

        def close(self) -> None:
            return None

    client = LLMClient(_config())
    client._session = Session()

    with caplog.at_level(logging.INFO, logger="core.llm.client"), pytest.raises(APIError):
        client.chat(
            "system",
            private_title,
            RequestOptions(max_retries=1, max_total_attempts=1, force_json=False),
        )

    assert caplog.records
    assert private_title not in caplog.text
    assert "synthetic-api-key" not in caplog.text
