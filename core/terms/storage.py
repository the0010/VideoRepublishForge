from __future__ import annotations

import json
import logging
import tempfile
import threading
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence

from subforge_app.local_data_paths import (
    LEGACY_GLOSSARY_PATH,
    LEGACY_PROPER_NOUNS_PATH,
    TERMS_PATH,
)

logger = logging.getLogger(__name__)


TermSection = Literal["glossary", "proper_nouns"]

TERMS_FORMAT = "subforge.terms"

#: v1 -> v2：字段替换不再支持逐条匹配模式，``match_mode`` 被丢弃。
#: 各处理阶段使用固定算法（翻译前精确、提示词相似度、译后模糊）。
TERMS_SCHEMA_VERSION = 2
_SUPPORTED_SCHEMA_VERSIONS = (1, 2)

#: 记录里允许保留的字段；``match_mode`` 之外的未知键同样被丢弃，
#: 避免旧版本写入的派生状态被当成契约的一部分继续传播。
_RECORD_FIELDS = ("source", "target", "enable")

_DEFAULT_TERMS_PATH = TERMS_PATH
_LEGACY_GLOSSARY_PATH = LEGACY_GLOSSARY_PATH
_LEGACY_PROPER_NOUNS_PATH = LEGACY_PROPER_NOUNS_PATH
_TERMS_LOCK = threading.RLock()


class TermsStore:
    """Own the complete versioned terms document, legacy migration and backup."""

    def __init__(
        self,
        path: str | Path | None = None,
        legacy_glossary_path: str | Path | None = None,
        legacy_proper_nouns_path: str | Path | None = None,
        *,
        migrate_legacy: bool = True,
    ) -> None:
        self._migrate_legacy = migrate_legacy
        self.path = Path(path) if path is not None else _DEFAULT_TERMS_PATH
        self._legacy_paths = {
            "glossary": (
                Path(legacy_glossary_path)
                if legacy_glossary_path is not None
                else _LEGACY_GLOSSARY_PATH
            ),
            "proper_nouns": (
                Path(legacy_proper_nouns_path)
                if legacy_proper_nouns_path is not None
                else _LEGACY_PROPER_NOUNS_PATH
            ),
        }

    @property
    def backup_path(self) -> Path:
        """升级到新 schema 前保留的原始字节副本。``.bak`` 已在 .gitignore 中。"""
        return self.path.with_name(self.path.name + ".bak")

    def load_section(self, section: TermSection) -> list[dict[str, Any]]:
        with _TERMS_LOCK:
            self._migrate_legacy_files()
            if not self.path.exists():
                return []
            return self._read_document(self.path)[section]

    def import_section(
        self,
        path: str | Path,
        section: TermSection,
    ) -> list[dict[str, Any]]:
        data = self._read_json(Path(path))
        if isinstance(data, list):
            return self._validate_records(data, section)
        if not isinstance(data, Mapping):
            raise ValueError("Invalid terms format: expected a JSON array or object")

        if "format" in data or "schema_version" in data:
            return self._parse_document(data)[section]

        legacy_key = "rules" if section == "glossary" else "entries"
        opposite_key = "entries" if section == "glossary" else "rules"
        if legacy_key in data:
            return self._validate_records(data[legacy_key], section)
        if opposite_key in data:
            raise ValueError(f"Invalid {section} format: found legacy '{opposite_key}' section")
        raise ValueError(
            f"Invalid {section} format: expected an array, '{legacy_key}', or a {TERMS_FORMAT} document"
        )

    def save_section(
        self,
        section: TermSection,
        records: Sequence[Mapping[str, Any]],
        *,
        risk_decision=None,
        risk_operation: str = "save",
        risk_target: str | None = None,
    ) -> None:
        with _TERMS_LOCK:
            validated = self._validate_records(records, section)
            if section == "glossary":
                from core.terms.glossary_save import prepare_rules, validate_save
                from core.terms.matching import Rule
                prepared = prepare_rules(
                    [Rule.from_dict(record) for record in validated], risk_decision
                )
                validate_save(prepared, risk_operation,
                              risk_target or str(self.path), risk_decision)
                validated = [rule.to_dict() for rule in prepared]
            self._migrate_legacy_files()
            stored_version: int | None = None
            if self.path.exists():
                document, stored_version = self._read_document_with_version(self.path)
            else:
                document = self._empty_document()
            document[section] = validated
            # 首次以新 schema 覆盖旧文件之前，先留一份原始字节。
            if stored_version is not None and stored_version != TERMS_SCHEMA_VERSION:
                self._backup_original()
            self._write_document(document)

    def _migrate_legacy_files(self) -> None:
        if not self._migrate_legacy:
            return
        if self.path.exists():
            return
        if not any(path.exists() for path in self._legacy_paths.values()):
            return

        document = self._empty_document()
        for section, path in self._legacy_paths.items():
            if path.exists():
                document[section] = self.import_section(path, section)  # type: ignore[arg-type]
        self._write_document(document)

    def _backup_original(self) -> None:
        """把当前文件的原始字节原样复制到 ``terms.json.bak``。

        用字节而不是重新序列化：备份的意义就是保住我们可能解析错的内容。
        备份失败不阻断保存——用户的编辑比历史副本更重要——但必须留下日志。
        """
        try:
            self.backup_path.write_bytes(self.path.read_bytes())
            logger.info("[terms:backup] 旧 schema 已备份 | %s", self.backup_path.name)
        except OSError as exc:  # pragma: no cover - 备份失败不应阻断保存
            logger.warning("[terms:backup] 备份失败，继续保存 | %s", exc)

    def _read_document(self, path: Path) -> dict[str, Any]:
        return self._read_document_with_version(path)[0]

    def _read_document_with_version(self, path: Path) -> tuple[dict[str, Any], int]:
        data = self._read_json(path)
        if not isinstance(data, Mapping):
            raise ValueError("Invalid terms document: expected a JSON object")
        return self._parse_document(data), int(data.get("schema_version", 0))

    def _parse_document(self, data: Mapping[str, Any]) -> dict[str, Any]:
        if data.get("format") != TERMS_FORMAT:
            raise ValueError(f"Invalid terms format: expected {TERMS_FORMAT!r}")
        version = data.get("schema_version")
        if type(version) is not int or version not in _SUPPORTED_SCHEMA_VERSIONS:
            raise ValueError(f"Unsupported terms schema_version: {version!r}")
        if "glossary" not in data or "proper_nouns" not in data:
            raise ValueError("Invalid terms document: glossary and proper_nouns are required")
        return {
            "format": TERMS_FORMAT,
            "schema_version": TERMS_SCHEMA_VERSION,
            "glossary": self._validate_records(data["glossary"], "glossary"),
            "proper_nouns": self._validate_records(data["proper_nouns"], "proper_nouns"),
        }

    @staticmethod
    def _validate_records(value: Any, section: TermSection) -> list[dict[str, Any]]:
        """校验并投影到新 schema，**保持原有顺序**。

        顺序是契约的一部分：规则按表中的持久化顺序依次执行并允许级联
        （``A -> B``、``B -> C`` 使 ``A`` 最终得到 ``C``），任何隐式排序都会
        改变翻译结果。

        字段类型也在这里定死：``Rule.from_dict`` 对任何值都会 ``str()``，
        ``target: null`` 会变成字面量 ``"None"`` 并被真的替换进字幕，而且这条
        路径不触发管理器的只读保护，坏值还会被自动保存原样写回。类型不合法
        必须在读入阶段就抛 ``ValueError``。
        """
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"Invalid {section} section: expected an array")
        records: list[dict[str, Any]] = []
        for index, record in enumerate(value):
            if not isinstance(record, Mapping):
                raise ValueError(f"Invalid {section} entry at index {index}: expected an object")
            projected = {key: record[key] for key in _RECORD_FIELDS if key in record}
            for key in ("source", "target"):
                if key in projected and not isinstance(projected[key], str):
                    raise ValueError(
                        f"Invalid {section} entry at index {index}: "
                        f"'{key}' must be a string, got {type(projected[key]).__name__}"
                    )
            if "enable" in projected and not isinstance(projected["enable"], bool):
                raise ValueError(
                    f"Invalid {section} entry at index {index}: "
                    f"'enable' must be a boolean, got {type(projected['enable']).__name__}"
                )
            records.append(projected)
        return records

    @staticmethod
    def _read_json(path: Path) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Unable to read terms JSON: {path}: {exc}") from exc

    @staticmethod
    def _empty_document() -> dict[str, Any]:
        return {
            "format": TERMS_FORMAT,
            "schema_version": TERMS_SCHEMA_VERSION,
            "glossary": [],
            "proper_nouns": [],
        }

    def _write_document(self, document: Mapping[str, Any]) -> None:
        self.write_export(document, self.path)

    @staticmethod
    def write_export(document: Any, path: str | Path) -> None:
        """Atomic JSON write shared by canonical documents and rule exports."""
        path = Path(path)
        serialized = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary.write(serialized)
                temporary_path = Path(temporary.name)
            temporary_path.replace(path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
