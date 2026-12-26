from __future__ import annotations

import logging
from typing import List, Optional, Tuple

from core.terms import TermTableManager
from core.terms.matching import rule_key
from core.terms.prompt_policy import render_proper_noun_section
from core.terms.storage import TermSection, TermsStore

logger = logging.getLogger(__name__)


class ProperNounEntry:
    """一条专有名词。

    ``target`` 允许为空——空目标表示"这是专有名词，但未指定译名"，
    模型仍会被告知它是专名，由上下文决定翻译、音译还是保留。
    """

    def __init__(self, source: str, target: str = "", enable: bool = True):
        self.source = source
        self.target = target
        self.enable = bool(enable)

    def to_dict(self) -> dict:
        return {"source": self.source, "target": self.target, "enable": self.enable}

    @classmethod
    def from_dict(cls, d: dict) -> "ProperNounEntry":
        source = str(d.get("source", ""))
        target = str(d.get("target", ""))
        if not source:
            raise ValueError("ProperNounEntry missing required field: source")
        return cls(source=source, target=target, enable=bool(d.get("enable", True)))


class ProperNounManager(TermTableManager[ProperNounEntry]):
    """完整专名表；启用状态只控制提示词准入，不做文本匹配筛选。"""

    def __init__(
        self,
        default_path: Optional[str] = None,
        *,
        terms_store: Optional[TermsStore] = None,
    ):
        super().__init__(default_path, terms_store=terms_store)

    # -- 查找与更新（归一化判重） ------------------------------------------
    def find_index_by_source(self, source: str) -> int:
        """按 ``trim + NFC + casefold(source)`` 查找；找不到返回 ``-1``。

        判重只在专有名词表内进行，不与字段替换表跨表冲突。
        """
        key = rule_key(source)
        if not key:
            return -1
        for index, entry in enumerate(self._items):
            if rule_key(entry.source) == key:
                return index
        return -1

    def upsert(
        self, source: str, target: str = "", enable: bool = True
    ) -> Tuple[int, bool]:
        """新增或就地更新一条专名，返回 ``(index, created)``；保持原位置。"""
        index = self.find_index_by_source(source)
        if index >= 0:
            self._items[index] = ProperNounEntry(
                source=source, target=target, enable=enable
            )
            return index, False
        self._items.append(
            ProperNounEntry(source=source, target=target, enable=enable)
        )
        return len(self._items) - 1, True

    @property
    def _default_filename(self) -> str:
        return "proper_nouns.json"

    @property
    def _section_name(self) -> TermSection:
        return "proper_nouns"

    @property
    def entries(self) -> List[ProperNounEntry]:
        return list(self._items)

    def _item_to_dict(self, item: ProperNounEntry) -> dict:
        return item.to_dict()

    def _item_from_dict(self, d: dict) -> ProperNounEntry:
        return ProperNounEntry.from_dict(d)

    def _item_values(self, item: ProperNounEntry) -> List[str]:
        return ["true" if item.enable else "false", item.source, item.target]

    def _new_item(self, values: List[str]) -> ProperNounEntry:
        enable_raw = (values[0] if len(values) > 0 else "true").strip().lower()
        enable = enable_raw not in ("false", "0", "no", "off", "")
        source = (values[1] if len(values) > 1 else "").strip()
        target = (values[2] if len(values) > 2 else "").strip()
        return ProperNounEntry(source=source, target=target, enable=enable)

    def get_prompt_text(self) -> str:
        result = render_proper_noun_section(
            [(item.source, item.target) for item in self._items if item.enable]
        )
        enabled_count = sum(1 for item in self._items if item.enable)
        logger.info("生成提示词 | %s 条 | 文本长度: %s", enabled_count, len(result))
        return result
