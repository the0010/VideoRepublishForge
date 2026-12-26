"""一次翻译运行的冻结语义配置。

见 ``08_TRANSLATION_CONFIG_SNAPSHOT_PLAN.md``：用户点开始的那一刻，本次运行
用到的全部语义配置就被冻结。运行途中继续改设置是允许的，但只影响下一次任务
——同一个 run 绝不混用新旧配置。

冻结的范围覆盖整条链路：投稿译名的导出取用策略、字幕翻译、每批结果的后处理排版
和自动导出策略共用同一个快照。导出取用开关与目标语言在运行期间保持固定，具体
译名在提交导出前从视频投稿记录读取。任何一环回头去读 GUI 控件或可变的
``self.api_config``，都会让同一份文档的前后批次落在不同配置上。
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field, replace as dataclass_replace
from typing import Any, Dict, Optional

from core.llm.types import APIConfig, api_semantic_payload
from core.subtitles.postprocess import PostProcessSettings
from subforge_app.translator import BatchConfig, TranslateConfig


def freeze_term_table(manager: Any) -> Any:
    """浅克隆一张术语/专名表，让运行开始后的 GUI 编辑够不到本次运行。"""
    if manager is None:
        return None
    clone = copy.copy(manager)
    try:
        # 连条目本身一起按值复制：管理器的编辑接口都是整条替换，但对话框仍可能
        # 持有某一条的引用并就地改字段。
        clone._items = [copy.copy(item) for item in manager.items]
    except Exception:  # pragma: no cover - 防御：自定义表不该拖垮一次翻译
        pass
    return clone


def freeze_api_config(config: Optional[APIConfig]) -> APIConfig:
    """按值复制 API 配置；绝不让 worker 拿着 GUI 还在改的那个对象。"""
    if config is None:
        return APIConfig()
    return dataclass_replace(config)


def freeze_translate_config(config: Optional[TranslateConfig]) -> TranslateConfig:
    """连同嵌套的 ``batch`` 一起复制——切分配置改了同样不能影响在跑的 run。"""
    if config is None:
        return TranslateConfig()
    frozen = dataclass_replace(config)
    batch = getattr(config, "batch", None)
    frozen.batch = dataclass_replace(batch) if batch is not None else BatchConfig()
    return frozen


def _term_table_payload(manager: Any) -> Any:
    """术语表的**有序**值集合：重排等于换了一套规则。"""
    if manager is None:
        return None
    try:
        return [
            [
                str(getattr(item, "source", "")),
                str(getattr(item, "target", "")),
                bool(getattr(item, "enable", True)),
            ]
            for item in (getattr(manager, "items", []) or [])
        ]
    except Exception:  # pragma: no cover - 防御
        return None


@dataclass(frozen=True)
class TranslationRunSnapshot:
    """一次运行的全部语义配置，构造后不可变。

    ``semantic_fingerprint`` 覆盖所有会改变译文的设置，且**不含密钥**：换一把
    指向同一模型的 key 不该让已有译文作废。
    """

    api_config: APIConfig = field(default_factory=APIConfig)
    translate_config: TranslateConfig = field(default_factory=TranslateConfig)
    post_process: PostProcessSettings = field(default_factory=PostProcessSettings)
    glossary: Any = None
    proper_noun_manager: Any = None
    # 并发与输出策略：同属"点开始时冻结"，运行中改只影响下一次。
    max_workers: int = 1
    auto_export: bool = False
    package_export: bool = False
    output_dir: str = ""
    translate_filename: bool = False
    # Persistence preference is frozen per run but intentionally excluded from
    # the translation semantic fingerprint.
    resume_enabled: bool = True
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_semantic_fingerprint", self._compute_fingerprint())

    # -- 构造入口 -----------------------------------------------------------
    @classmethod
    def capture(
        cls,
        *,
        api_config: Optional[APIConfig] = None,
        translate_config: Optional[TranslateConfig] = None,
        post_process: Optional[PostProcessSettings] = None,
        glossary: Any = None,
        proper_noun_manager: Any = None,
        **options: Any,
    ) -> "TranslationRunSnapshot":
        """唯一的冻结入口：所有可变输入在这里按值复制一次。"""
        return cls(
            api_config=freeze_api_config(api_config),
            translate_config=freeze_translate_config(translate_config),
            post_process=(
                dataclass_replace(post_process)
                if post_process is not None
                else PostProcessSettings()
            ),
            glossary=freeze_term_table(glossary),
            proper_noun_manager=freeze_term_table(proper_noun_manager),
            **options,
        )

    # -- 语义指纹 -----------------------------------------------------------
    @property
    def semantic_fingerprint(self) -> str:
        return getattr(self, "_semantic_fingerprint", "")

    def semantic_payload(self) -> Dict[str, Any]:
        """指纹的明文来源；同样不含密钥，可以安全写日志。"""
        config = self.translate_config
        batch = getattr(config, "batch", None)
        # 缓存友好布局现在无条件生效；版本与低成本规则档位都进入运行身份，
        # 避免续译或重译混用旧提示词和另一档规则。
        prompt_layout = {"prompt_layout": "stable_system_prefix_v3"}
        return {
            "api": api_semantic_payload(self.api_config),
            "languages": {
                "source": getattr(config, "source_lang", None),
                "target": getattr(config, "target_lang", None),
            },
            "batch": {
                "mode": getattr(batch, "mode", None),
                "max_count": getattr(batch, "max_count", None),
                "max_chars": getattr(batch, "max_chars", None),
                "max_tokens": getattr(batch, "max_tokens", None),
                "context_size": getattr(batch, "context_size", None),
            },
            "prompt": {
                "context_revision": getattr(config, "context_revision", None),
                "force_json": getattr(config, "force_json", None),
                "max_retries": getattr(config, "max_retries", None),
                "use_glossary": getattr(config, "use_glossary", None),
                "glossary_mode": getattr(config, "glossary_mode", None),
                "glossary_prompt_force_all": getattr(
                    config, "glossary_prompt_force_all", None
                ),
                "glossary_prompt_similarity": getattr(
                    config, "glossary_prompt_similarity", None
                ),
                "glossary_prompt_min_matching_chars": getattr(
                    config, "glossary_prompt_min_matching_chars", None
                ),
                "use_proper_nouns": getattr(config, "use_proper_nouns", None),
                "proper_noun_prompt_force_all": getattr(
                    config, "proper_noun_prompt_force_all", None
                ),
                "proper_noun_prompt_similarity": getattr(
                    config, "proper_noun_prompt_similarity", None
                ),
                "proper_noun_prompt_min_matching_chars": getattr(
                    config, "proper_noun_prompt_min_matching_chars", None
                ),
                "remove_terminal_period": getattr(config, "remove_terminal_period", None),
                "skip_duplicate_subtitles": getattr(
                    config, "skip_duplicate_subtitles", None
                ),
                "duplicate_subtitle_threshold": getattr(
                    config, "duplicate_subtitle_threshold", None
                ),
                "low_cost_mode": bool(getattr(config, "low_cost_mode", False)),
                **prompt_layout,
            },
            "post_process": {
                "preserve_model_linebreaks": self.post_process.preserve_model_linebreaks,
                "target_visual_chars": self.post_process.target_visual_chars,
                "hard_max_visual_chars": self.post_process.hard_max_visual_chars,
            },
            "terms": {
                "glossary": _term_table_payload(self.glossary),
                "proper_nouns": _term_table_payload(self.proper_noun_manager),
            },
        }

    def _compute_fingerprint(self) -> str:
        serialized = json.dumps(
            self.semantic_payload(), ensure_ascii=False, sort_keys=True, default=str
        )
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    # -- 比较 ---------------------------------------------------------------
    def semantically_matches(self, other: Any) -> bool:
        """两个快照是否会产出可以互相混用的译文。"""
        if other is None:
            return False
        if isinstance(other, TranslationRunSnapshot):
            return self.semantic_fingerprint == other.semantic_fingerprint
        return self.semantic_fingerprint == str(other)
