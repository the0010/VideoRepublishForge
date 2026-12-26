"""Capture every LLM feature's outgoing request without contacting a model."""

from __future__ import annotations

import json

import pytest

from core import bili_recommendations as recommendations
from core.llm.client import LLMClient
from core.llm.types import APIConfig
from core.terms import matching
from core.terms.matching import Rule
from core.terms.prompt_policy import GLOSSARY_MODE_PROMPT_ONLY
from subforge_app.filename_translator import translate_filename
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


_SOURCE = "TP with the $10,000,000 God Mace"


@pytest.fixture
def term_tables(tmp_path):
    glossary = GlossaryManager(default_path=str(tmp_path / "glossary.json"))
    glossary.set_items([Rule("tp", "TP"), Rule("God", "DISABLED_FIELD", enable=False)])
    nouns = ProperNounManager(default_path=str(tmp_path / "nouns.json"))
    nouns.set_items([
        ProperNounEntry("mace", "重锤"),
        ProperNounEntry("God", "DISABLED_NOUN", enable=False),
        ProperNounEntry("unrelated", "Mace"),
    ])
    return glossary, nouns


def _api():
    return APIConfig(base_url="https://example.test/v1", model="test-model")


def _assert_short_terms_sent(captured):
    assert captured
    for system, user in captured:
        text = system + "\n" + user
        assert '"tp" -> "TP"' in text
        assert '"mace" -> "重锤"' in text
        assert "DISABLED_FIELD" not in text
        assert "DISABLED_NOUN" not in text
        assert '"unrelated" -> "Mace"' not in text


def _subtitle(index, text):
    return Subtitle(id=index, start="00:00:00,000", end="00:00:01,000", text=text)


@pytest.mark.parametrize("operation", ["initial", "resume", "selected", "context_revision"])
@pytest.mark.parametrize("low_cost_mode", [False, True])
def test_subtitle_requests_send_short_exact_terms(
    monkeypatch, term_tables, operation, low_cost_mode,
):
    captured = []

    def fake_chat(_self, system, user, _options):
        captured.append((system, user))
        payload = json.loads(user.split("输入数据：", 1)[1])
        return json.dumps({"tsl": [
            {"id": item["id"], "txt": f"译文{item['id']}"}
            for item in payload["subtitles_to_translate"]
        ]}, ensure_ascii=False)

    monkeypatch.setattr(LLMClient, "chat", fake_chat)
    glossary, nouns = term_tables
    revise = operation == "context_revision"
    config = TranslateConfig(
        batch=BatchConfig(mode=BATCH_MODE_FIXED, max_count=1 if revise else 2, context_size=1 if revise else 0),
        glossary_mode=GLOSSARY_MODE_PROMPT_ONLY,
        glossary_prompt_min_matching_chars=7,
        proper_noun_prompt_min_matching_chars=5,
        use_glossary=True,
        use_proper_nouns=True,
        low_cost_mode=low_cost_mode,
        context_revision=CTX_REVISION_FORCE_ALL if revise else CTX_REVISION_DISABLED,
    )
    subtitles = (
        [_subtitle(1, "Old line"), _subtitle(2, _SOURCE)]
        if operation in {"resume", "selected"}
        else [_subtitle(1, _SOURCE), _subtitle(2, "Next line")]
    )
    translator = Translator(
        api_config=_api(), translate_config=config,
        glossary=glossary, proper_noun_manager=nouns,
        existing_translations={1: "已有译文"} if operation == "resume" else None,
    )
    try:
        if operation == "selected":
            result = translator.retranslate_selected(subtitles, {}, [2])
        else:
            result = translator.translate(subtitles)
        assert result
        assert len(captured) == (2 if revise else 1)
        _assert_short_terms_sent(captured)
    finally:
        translator._client.close()


@pytest.mark.parametrize("title_mode", [False, True])
def test_filename_and_legacy_title_requests_send_short_exact_terms(
    monkeypatch, term_tables, title_mode,
):
    captured = []

    def fake_chat(_self, system, user, _options):
        captured.append((system, user))
        return "重锤"

    monkeypatch.setattr(LLMClient, "chat", fake_chat)
    glossary, nouns = term_tables
    assert translate_filename(
        _SOURCE, "English", "Simplified Chinese", _api(),
        glossary=glossary, proper_noun_manager=nouns,
        glossary_mode=GLOSSARY_MODE_PROMPT_ONLY,
        prompt_min_matching_chars=7,
        proper_noun_prompt_min_matching_chars=5,
        title_mode=title_mode,
    ) == "重锤"
    assert len(captured) == 1
    _assert_short_terms_sent(captured)


@pytest.mark.parametrize("operation", ["title", "combined", "recommendations", "category", "tags"])
@pytest.mark.parametrize("compact_prompt", [False, True])
def test_submission_requests_send_short_exact_terms(
    monkeypatch, term_tables, operation, compact_prompt,
):
    captured = []

    def fake_chat(_self, system, user, _options):
        captured.append((system, user))
        response = {"tid": None, "group_ids": [], "tags": []}
        if operation in {"title", "combined"}:
            response["translated_title"] = "重锤"
        if operation == "title":
            response = {"translated_title": "重锤"}
        elif operation == "category":
            response = {"tid": None}
        elif operation == "tags":
            response = {"group_ids": [], "tags": []}
        return json.dumps(response, ensure_ascii=False)

    monkeypatch.setattr(LLMClient, "chat", fake_chat)
    glossary, nouns = term_tables
    kwargs = dict(
        title=_SOURCE, description="A game video",
        glossary=glossary, proper_noun_manager=nouns,
        glossary_mode=GLOSSARY_MODE_PROMPT_ONLY,
        prompt_min_matching_chars=7,
        proper_noun_prompt_min_matching_chars=5,
        compact_prompt=compact_prompt,
    )
    if operation == "category":
        recommendations.recommend_category(_api(), candidates=(), **kwargs)
    elif operation == "tags":
        recommendations.recommend_tags(_api(), groups=(), **kwargs)
    else:
        recommendations.recommend_video_submission(
            _api(), source_lang="English", target_lang="Simplified Chinese",
            categories=(), groups=(),
            include_title=operation != "recommendations",
            include_category=operation != "title",
            include_tags=operation != "title",
            **kwargs,
        )
    assert len(captured) == 1
    _assert_short_terms_sent(captured)


def test_match_algorithm_update_invalidates_previous_translation_contract(monkeypatch):
    subtitles = [_subtitle(1, _SOURCE)]
    config = TranslateConfig()
    current = build_progress_contract(subtitles, config)
    monkeypatch.setattr(matching, "PROMPT_MATCH_ALGORITHM_VERSION", "prompt-dl-1")
    assert current != build_progress_contract(subtitles, config)
