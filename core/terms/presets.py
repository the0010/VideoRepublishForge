from __future__ import annotations

import json
import logging
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from core.terms.storage import TermsStore
from subforge_app.glossary_manager import GlossaryManager
from subforge_app.local_data_paths import (
    TERM_PRESETS_DIR,
    TERM_PRESETS_INDEX_PATH,
    TERMS_PATH,
)
from subforge_app.proper_noun_manager import ProperNounManager

logger = logging.getLogger(__name__)

DEFAULT_PRESET_ID = "default"
DEFAULT_PRESET_NAME = "默认预设"
_DEFAULT_TERMS_PATH = TERMS_PATH
_DEFAULT_PRESETS_DIR = TERM_PRESETS_DIR
_DEFAULT_INDEX_PATH = TERM_PRESETS_INDEX_PATH


@dataclass(frozen=True)
class TermPreset:
    id: str
    name: str
    path: Path


@dataclass(frozen=True)
class TermTables:
    glossary: GlossaryManager
    proper_nouns: ProperNounManager


class TermPresetCatalog:
    """Own preset identity, paths and complete two-table loading."""

    def __init__(
        self,
        *,
        default_path: str | Path | None = None,
        presets_dir: str | Path | None = None,
        index_path: str | Path | None = None,
    ) -> None:
        self._default_path = Path(default_path or _DEFAULT_TERMS_PATH)
        self._presets_dir = Path(presets_dir or _DEFAULT_PRESETS_DIR)
        self._index_path = Path(index_path or _DEFAULT_INDEX_PATH)

    def list(self) -> tuple[TermPreset, ...]:
        presets = [
            TermPreset(DEFAULT_PRESET_ID, DEFAULT_PRESET_NAME, self._default_path)
        ]
        for record in self._read_index():
            presets.append(
                TermPreset(
                    id=record["id"],
                    name=record["name"],
                    path=self._path_for(record["id"]),
                )
            )
        return tuple(presets)

    def open(self, preset_id: str) -> TermTables:
        preset = self._find(preset_id)
        if preset.id != DEFAULT_PRESET_ID and not preset.path.is_file():
            raise ValueError(f"术语预设文件不存在: {preset.name}")
        store = TermsStore(
            preset.path,
            migrate_legacy=preset.id == DEFAULT_PRESET_ID,
        )
        glossary = GlossaryManager(terms_store=store)
        proper_nouns = ProperNounManager(terms_store=store)
        if glossary.load_failed or proper_nouns.load_failed:
            raise ValueError(f"无法加载术语预设: {preset.name}")
        return TermTables(glossary=glossary, proper_nouns=proper_nouns)

    def create(
        self,
        name: str,
        source: TermTables | None = None,
        *,
        risk_decision=None,
    ) -> TermPreset:
        normalized_name, records = self.validate_creation(name, source)

        preset_id = uuid.uuid4().hex
        path = self._path_for(preset_id)
        store = TermsStore(path, migrate_legacy=False)
        try:
            glossary_records = (
                [item.to_dict() for item in source.glossary.rules] if source else []
            )
            proper_noun_records = (
                [item.to_dict() for item in source.proper_nouns.entries] if source else []
            )
            store.save_section("glossary", glossary_records,
                               risk_decision=risk_decision, risk_operation="copy",
                               risk_target=self.copy_target(normalized_name))
            store.save_section("proper_nouns", proper_noun_records)
            records.append({"id": preset_id, "name": normalized_name})
            self._write_index(records)
        except Exception:
            path.unlink(missing_ok=True)
            raise
        return TermPreset(preset_id, normalized_name, path)

    def validate_creation(self, name: str, source: TermTables | None = None):
        """Run existing name/read-only/index checks before asking a risk decision."""
        normalized_name = self._validate_name(name)
        if source is not None and (
            source.glossary.load_failed or source.proper_nouns.load_failed
        ):
            raise ValueError("当前预设加载不完整，不能复制")
        records = self._read_index(strict=True)
        if normalized_name.casefold() == DEFAULT_PRESET_NAME.casefold() or any(
            record["name"].casefold() == normalized_name.casefold() for record in records
        ):
            raise ValueError("预设名称已存在")

        return normalized_name, records

    def copy_target(self, name: str) -> str:
        return f"{self._index_path}:{self._validate_name(name)}"

    def rename(self, preset_id: str, name: str) -> None:
        if preset_id == DEFAULT_PRESET_ID:
            raise ValueError("默认预设不能重命名")
        normalized_name = self._validate_name(name)
        records = self._read_index(strict=True)
        found = False
        for record in records:
            if record["id"] == preset_id:
                record["name"] = normalized_name
                found = True
            elif record["name"].casefold() == normalized_name.casefold():
                raise ValueError("预设名称已存在")
        if normalized_name.casefold() == DEFAULT_PRESET_NAME.casefold():
            raise ValueError("预设名称已存在")
        if not found:
            raise KeyError(f"未知术语预设: {preset_id}")
        self._write_index(records)

    def delete(self, preset_id: str) -> None:
        if preset_id == DEFAULT_PRESET_ID:
            raise ValueError("默认预设不能删除")
        records = self._read_index(strict=True)
        remaining = [record for record in records if record["id"] != preset_id]
        if len(remaining) == len(records):
            raise KeyError(f"未知术语预设: {preset_id}")
        path = self._path_for(preset_id)
        # 先提交索引，再清理正文。崩溃或 unlink 失败时最多留下一个不可见但可恢复的
        # 孤立 JSON；反过来先删正文会让索引指向永久消失的数据。
        self._write_index(remaining)
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("术语预设已删除，但孤立正文文件清理失败: %s", exc)

    def _find(self, preset_id: str) -> TermPreset:
        for preset in self.list():
            if preset.id == preset_id:
                return preset
        raise KeyError(f"未知术语预设: {preset_id}")

    def _path_for(self, preset_id: str) -> Path:
        return self._presets_dir / f"{preset_id}.json"

    def _read_index(self, *, strict: bool = False) -> list[dict[str, str]]:
        if not self._index_path.exists():
            return []
        try:
            data = json.loads(self._index_path.read_text(encoding="utf-8-sig"))
            raw_presets = data.get("presets") if isinstance(data, Mapping) else None
            if not isinstance(raw_presets, list):
                raise ValueError("presets must be an array")
            records: list[dict[str, str]] = []
            seen: set[str] = set()
            for item in raw_presets:
                if not isinstance(item, Mapping):
                    raise ValueError("preset entry must be an object")
                preset_id = item.get("id")
                name = item.get("name")
                if (
                    not isinstance(preset_id, str)
                    or len(preset_id) != 32
                    or any(char not in "0123456789abcdef" for char in preset_id)
                    or preset_id in seen
                    or not isinstance(name, str)
                    or not name.strip()
                ):
                    raise ValueError("invalid preset entry")
                seen.add(preset_id)
                records.append({"id": preset_id, "name": name.strip()})
            return records
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            if strict:
                raise ValueError(f"无法读取术语预设索引: {exc}") from exc
            logger.warning("术语预设索引加载失败，暂时只提供默认预设: %s", exc)
            return []

    def _write_index(self, records: list[dict[str, str]]) -> None:
        document: dict[str, Any] = {"presets": records}
        serialized = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        self._index_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=self._index_path.parent,
                prefix=f".{self._index_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary.write(serialized)
                temporary_path = Path(temporary.name)
            temporary_path.replace(self._index_path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    @staticmethod
    def _validate_name(name: str) -> str:
        normalized = str(name).strip()
        if not normalized:
            raise ValueError("预设名称不能为空")
        if len(normalized) > 80:
            raise ValueError("预设名称不能超过 80 个字符")
        return normalized
