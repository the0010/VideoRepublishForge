from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Generic, List, Optional, TypeVar

from core.terms.storage import TermSection, TermsStore

logger = logging.getLogger(__name__)

T = TypeVar("T")


class TermTableManager(ABC, Generic[T]):
    """字段替换表 / 专有名词表等「源→目标」映射表的公共基类。"""

    def __init__(
        self,
        default_path: Optional[str] = None,
        *,
        terms_store: Optional[TermsStore] = None,
    ):
        if default_path is not None and terms_store is not None:
            raise ValueError("default_path and terms_store cannot be used together")
        self._items: List[T] = []
        self._uses_terms_store = default_path is None
        self._terms_store = terms_store or TermsStore()
        self._default_path = str(self._terms_store.path) if default_path is None else default_path
        self._auto_load_failed = False
        self._auto_load()

    @property
    @abstractmethod
    def _default_filename(self) -> str:
        ...

    @property
    @abstractmethod
    def _section_name(self) -> TermSection:
        ...

    @property
    def items(self) -> List[T]:
        """返回当前条目列表（默认返回副本）。"""
        return list(self._items)

    @abstractmethod
    def _item_to_dict(self, item: T) -> dict:
        ...

    @abstractmethod
    def _item_from_dict(self, d: dict) -> T:
        ...

    @abstractmethod
    def _item_values(self, item: T) -> List[str]:
        """用于通用对话框显示的列值。"""
        ...

    @abstractmethod
    def _new_item(self, values: List[str]) -> T:
        """从通用对话框的列值构造新条目。"""
        ...

    @abstractmethod
    def get_prompt_text(self) -> str:
        """生成进入 LLM 提示词的文本。"""
        ...

    @property
    def default_path(self) -> str:
        return self._default_path

    def _auto_load(self):
        try:
            if self._uses_terms_store:
                records = self._terms_store.load_section(self._section_name)
                self._items = self._items_from_records(records)
            else:
                p = Path(self._default_path)
                if p.exists():
                    self.load(str(p))
        except Exception as exc:
            logger.warning("自动加载词表失败 | 路径: %s | %s", self._default_path, exc)
            self._items = []
            self._auto_load_failed = True

    def _items_from_records(self, records: List[dict]) -> List[T]:
        """Convert records one by one, keeping the valid ones.

        A single malformed entry used to blank the whole section; combined with
        the dialog's "OK" it then overwrote the user's file with the empty list.
        Now the valid entries stay visible and ``_auto_load_failed`` latches so
        nothing can write the truncated view back.
        """
        items: List[T] = []
        invalid = 0
        for record in records:
            try:
                items.append(self._item_from_dict(record))
            except Exception as exc:
                invalid += 1
                logger.warning(
                    "词表存在无法解析的条目 | 段: %s | 序号: %s | %s",
                    self._section_name, len(items) + invalid - 1, exc,
                )
        if invalid:
            # Latched: the in-memory view no longer represents the file, so
            # saving would destroy the entries we could not parse.
            self._auto_load_failed = True
            logger.warning(
                "词表 %s 有 %s 条无法解析的记录，已进入只读模式以避免覆盖原数据",
                self._section_name, invalid,
            )
        return items

    @property
    def load_failed(self) -> bool:
        """True when the in-memory view is incomplete and must not be saved."""
        return self._auto_load_failed

    def auto_save(self):
        logger.info("自动保存 | 条目数: %s", len(self._items))
        if self._auto_load_failed:
            logger.warning("跳过自动保存，避免覆盖加载失败的词表: %s", self._default_path)
            return
        if self._uses_terms_store:
            self._terms_store.save_section(
                self._section_name,
                [self._item_to_dict(item) for item in self._items],
            )
            return
        if self._items:
            self.save(self._default_path)
        else:
            p = Path(self._default_path)
            if p.exists():
                logger.info("删除空词表文件: %s", self._default_path)
                p.unlink()

    def load(self, path: str) -> List[T]:
        logger.info("加载词表 | 路径: %s", path)
        records = self._terms_store.import_section(path, self._section_name)
        # An explicit import must surface bad records instead of dropping them.
        items = [self._item_from_dict(record) for record in records]
        self._items = items
        self._auto_load_failed = False
        logger.info("加载完成 | %s 条", len(self._items))
        return self._items

    def save(self, path: str):
        self.export_items(self._items, path)

    def read_items(self, path: str) -> List[T]:
        """Parse a file into items **without** touching this manager's state.

        Dialogs import into their own draft; only "OK" may reach the live
        manager. ``load()`` replaces ``_items`` immediately, so a later
        "Cancel" could not undo it.
        """
        logger.info("读取词表（不改变当前状态）| 路径: %s", path)
        records = self._terms_store.import_section(path, self._section_name)
        return [self._item_from_dict(record) for record in records]

    def export_items(self, items: List[T], path: str):
        """Serialize the given items — the caller's draft, not necessarily ours."""
        logger.info("保存词表 | 路径: %s | %s 条", path, len(items))
        data = [self._item_to_dict(item) for item in items]
        Path(path).write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    # NOTE: editing operations deliberately do NOT clear ``_auto_load_failed``.
    # The in-memory list is missing whatever failed to parse, so writing it back
    # would delete those records. Only a successful full ``load()`` — where the
    # user explicitly picked a replacement file — restores write access.
    def add_item(self, item: T):
        self._items.append(item)

    def remove_item(self, index: int):
        if 0 <= index < len(self._items):
            self._items.pop(index)

    def update_item(self, index: int, item: T):
        if 0 <= index < len(self._items):
            self._items[index] = item

    def clear(self):
        self._items.clear()

    def set_items(self, items: List[T]):
        self._items = list(items)

    def item_values(self, item: T) -> List[str]:
        return self._item_values(item)

    def new_item(self, values: List[str]) -> T:
        return self._new_item(values)
