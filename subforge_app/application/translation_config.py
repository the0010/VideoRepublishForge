"""Translation configuration built from stored settings, without any widget.

The Qt front end derives the same objects from its controls
(``gui/main_window.py::_build_translate_config`` and
``gui/translation_workspace_controller.py::_build_run_snapshot``). These functions
read the *saved* settings keys those controls are written to, so both front ends
freeze the same configuration from the same stored values.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from core.llm.types import APIConfig
from core.subtitles.postprocess import PostProcessSettings
from core.terms.prompt_policy import GLOSSARY_MODE_PRE_PROMPT_POST, PolicyConfig, enabled_pre_replace_rules
from subforge_app.run_snapshot import TranslationRunSnapshot
from subforge_app.translator import (
    BATCH_MODE_CHARS,
    BATCH_MODE_FIXED,
    BATCH_MODE_TOKENS,
    BatchConfig,
    TranslateConfig,
)

_BATCH_MODES = {0: BATCH_MODE_TOKENS, 1: BATCH_MODE_CHARS, 2: BATCH_MODE_FIXED}


def build_batch_config(settings: Mapping[str, Any]) -> BatchConfig:
    mode = _BATCH_MODES.get(int(settings.get("batch_mode_index", 2)), BATCH_MODE_TOKENS)
    limit = int(settings.get("batch_limit", 25))
    config = BatchConfig(mode=mode, context_size=int(settings.get("context_size", 4)))
    if mode == BATCH_MODE_FIXED:
        config.max_count = limit
    elif mode == BATCH_MODE_CHARS:
        config.max_chars = limit
    else:
        config.max_tokens = limit
    return config


def build_translate_config(settings: Mapping[str, Any]) -> TranslateConfig:
    return TranslateConfig(
        source_lang=str(settings.get("source_lang", "English")),
        target_lang=str(settings.get("target_lang", "Simplified Chinese")),
        batch=build_batch_config(settings),
        max_retries=3 if settings.get("auto_retry", True) else 1,
        force_json=bool(settings.get("force_json", True)),
        use_glossary=bool(settings.get("use_glossary", True)),
        glossary_mode=settings.get("glossary_mode", GLOSSARY_MODE_PRE_PROMPT_POST),
        glossary_prompt_force_all=bool(settings.get("glossary_prompt_force_all", False)),
        glossary_prompt_similarity=float(settings.get("glossary_prompt_similarity", 0.5)),
        glossary_prompt_min_matching_chars=int(settings.get("glossary_prompt_min_matching_chars", 5)),
        use_proper_nouns=bool(settings.get("use_proper_nouns", True)),
        proper_noun_prompt_force_all=bool(settings.get("proper_noun_prompt_force_all", False)),
        proper_noun_prompt_similarity=float(settings.get("proper_noun_prompt_similarity", 0.5)),
        proper_noun_prompt_min_matching_chars=int(settings.get("proper_noun_prompt_min_matching_chars", 5)),
        target_visual_chars=int(settings.get("target_visual_chars", 18)),
        hard_max_visual_chars=int(settings.get("hard_max_visual_chars", 22)),
        preserve_model_linebreaks=bool(settings.get("preserve_model_linebreaks", False)),
        context_revision=settings.get("context_revision", "force_all"),
        skip_duplicate_subtitles=bool(settings.get("skip_duplicate_subtitles", True)),
        duplicate_subtitle_threshold=int(settings.get("duplicate_subtitle_threshold", 10)),
        remove_terminal_period=bool(settings.get("remove_terminal_period", True)),
        low_cost_mode=bool(settings.get("low_cost_mode", True)),
    )


def build_post_process(settings: Mapping[str, Any]) -> PostProcessSettings:
    return PostProcessSettings(
        preserve_model_linebreaks=bool(settings.get("preserve_model_linebreaks", False)),
        target_visual_chars=int(settings.get("target_visual_chars", 18)),
        hard_max_visual_chars=int(settings.get("hard_max_visual_chars", 22)),
    )


def build_run_snapshot(
    settings: Mapping[str, Any],
    api_config: APIConfig,
    glossary: Any,
    proper_nouns: Any,
    *,
    run_id: str | None = None,
) -> TranslationRunSnapshot:
    """The single configuration freeze point of one run (same fields as Qt)."""
    options: dict[str, Any] = {}
    if run_id:
        options["run_id"] = run_id
    return TranslationRunSnapshot.capture(
        api_config=replace(api_config, force_json=bool(settings.get("force_json", True))),
        translate_config=build_translate_config(settings),
        post_process=build_post_process(settings),
        glossary=glossary if settings.get("use_glossary", True) else None,
        proper_noun_manager=proper_nouns if settings.get("use_proper_nouns", True) else None,
        resume_enabled=bool(settings.get("translation_resume_enabled", True)),
        max_workers=int(settings.get("batch_thread_count", 2)),
        auto_export=bool(settings.get("batch_auto_export", False)),
        package_export=bool(settings.get("batch_pack_export", False)),
        output_dir=str(settings.get("batch_output_dir", "")),
        translate_filename=bool(settings.get("translate_filename", False)),
        **options,
    )


def source_rules_for(snapshot: TranslationRunSnapshot) -> list:
    """Ordered pre-translation replacement rules under the frozen policy."""
    return enabled_pre_replace_rules(
        snapshot.glossary, PolicyConfig.from_translate_config(snapshot.translate_config)
    )
