from __future__ import annotations

import logging
from pathlib import Path
from typing import List, Optional, Tuple

from core.terms import TermTableManager
from core.terms.matching import (
    Rule,
    RuleHit,
    apply_post_replacements,
    apply_pre_replacements,
    rule_key,
    rules_identity,
)
from core.terms.prompt_policy import render_glossary_section
from core.terms.storage import TermSection, TermsStore

logger = logging.getLogger(__name__)


class GlossaryManager(TermTableManager[Rule]):
    """字段替换表：英文人名/专名的拼写归一化规则。

    规则按表中的持久化顺序执行并允许级联（``A -> B``、``B -> C`` 让 ``A``
    最终得到 ``C``），因此本类的任何路径都不得隐式按 source 排序。
    """

    def __init__(
        self,
        default_path: Optional[str] = None,
        *,
        terms_store: Optional[TermsStore] = None,
    ):
        super().__init__(default_path, terms_store=terms_store)
        self._save_decision = None
        self._saved_digest = self._content_digest()

    def _content_digest(self):
        from core.terms.common_word_risk import rules_digest
        return rules_digest(self.rules)

    @property
    def has_pending_changes(self) -> bool:
        return not self.load_failed and self._content_digest() != self._saved_digest

    def auto_save(self):
        if self.load_failed:
            return
        if self._uses_terms_store:
            self._terms_store.save_section(
                "glossary", [r.to_dict() for r in self.rules],
                risk_decision=self._save_decision,
            )
        else:
            from core.terms.glossary_save import validate_save
            validate_save(self.rules, "save", self.default_path, self._save_decision)
            if self.rules:
                self._terms_store.write_export([r.to_dict() for r in self.rules], self.default_path)
            else:
                Path(self.default_path).unlink(missing_ok=True)
        self._saved_digest = self._content_digest()

    def export_items(self, items, path: str, *, decision=None, operation="export"):
        from core.terms.glossary_save import prepare_rules, validate_save
        prepared = prepare_rules(items, decision)
        validate_save(prepared, operation, str(path), decision)
        self._terms_store.write_export([r.to_dict() for r in prepared], path)

    def candidate_upsert(self, source: str, target: str, enable: bool = True):
        items = self.rules
        index = self.find_index_by_source(source)
        rule = Rule(source, target, enable)
        if index < 0:
            items.append(rule)
        else:
            items[index] = rule
        return items

    @property
    def _default_filename(self) -> str:
        return "glossary.json"

    @property
    def _section_name(self) -> TermSection:
        return "glossary"

    @property
    def rules(self) -> List[Rule]:
        return list(self._items)

    def _item_to_dict(self, item: Rule) -> dict:
        return item.to_dict()

    def _item_from_dict(self, d: dict) -> Rule:
        return Rule.from_dict(d)

    def _item_values(self, item: Rule) -> List[str]:
        return ["true" if item.enable else "false", item.source, item.target]

    def _new_item(self, values: List[str]) -> Rule:
        enable_raw = (values[0] if len(values) > 0 else "true").strip().lower()
        enable = enable_raw not in ("false", "0", "no", "off", "")
        source = (values[1] if len(values) > 1 else "").strip()
        target = (values[2] if len(values) > 2 else "").strip()
        return Rule(source=source, target=target, enable=enable)

    def _enabled_items(self) -> List[Rule]:
        return [rule for rule in self._items if rule.enable]

    # -- 查找与更新（归一化判重） ------------------------------------------
    def find_index_by_source(self, source: str) -> int:
        """按 ``trim + NFC + casefold(source)`` 查找；找不到返回 ``-1``。

        判重只在字段替换表内进行，不与专有名词表跨表冲突。
        """
        key = rule_key(source)
        if not key:
            return -1
        for index, rule in enumerate(self._items):
            if rule_key(rule.source) == key:
                return index
        return -1

    def upsert(self, source: str, target: str, enable: bool = True) -> Tuple[int, bool]:
        """新增或就地更新一条规则，返回 ``(index, created)``。

        命中已有项时**保持其原位置**——顺序参与级联，把更新过的规则挪到末尾会
        改变翻译结果。
        """
        index = self.find_index_by_source(source)
        if index >= 0:
            self._items[index] = Rule(source=source, target=target, enable=enable)
            return index, False
        self._items.append(Rule(source=source, target=target, enable=enable))
        return len(self._items) - 1, True

    @property
    def identity(self) -> str:
        """有序规则摘要；进入进度契约。"""
        return rules_identity(self._items)

    # -- 提示词与替换 ------------------------------------------------------
    def get_prompt_text(self) -> str:
        rules = self._enabled_items()
        result = render_glossary_section([(item.source, item.target) for item in rules])
        logger.info("生成提示词 | %s 条规则 | 文本长度: %s", len(rules), len(result))
        return result

    def get_prompt_text_for_rules(self, rules: List[Rule]) -> str:
        enabled = [rule for rule in rules if rule.enable]
        result = render_glossary_section([(r.source, r.target) for r in enabled])
        logger.info("生成提示词 | %s 条规则 | 文本长度: %s", len(enabled), len(result))
        return result

    def pre_replace(self, text: str) -> Tuple[str, List[RuleHit]]:
        """翻译前的精确词语/短语替换。"""
        rules = self._enabled_items()
        if not rules or not text:
            return text, []
        return apply_pre_replacements(text, rules)

    def pre_replace_simple(self, text: str) -> str:
        return self.pre_replace(text)[0]

    def post_replace(self, text: str) -> Tuple[str, List[RuleHit]]:
        """翻译后的模糊兜底替换（固定 80% 阈值）。"""
        rules = self._enabled_items()
        if not rules or not text:
            return text, []
        logger.info("执行译后替换 | 输入文本长度: %s | 规则数: %s", len(text), len(rules))
        result, hits = apply_post_replacements(text, rules)
        logger.info("替换完成 | 命中: %s 条 | 文本变化: %s -> %s", len(hits), len(text), len(result))
        return result, hits

    def post_replace_simple(self, text: str) -> str:
        return self.post_replace(text)[0]
