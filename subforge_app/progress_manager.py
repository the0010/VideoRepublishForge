from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

_logger = logging.getLogger(__name__)

#: 契约版本。v3 不含模型/endpoint/温度等 API 语义，换模型后旧批次会被当成
#: 仍然有效并直接沿用；v4 起 API 语义进入契约；v5 加入专有名词提示词筛选参数。
PROGRESS_CONTRACT_VERSION = 5


def _subtitle_digest(subtitles: Sequence[Any]) -> str:
    """Fingerprint the exact (id, text) pairs a resume would be reused against.

    Text is hashed, never stored, so the contract carries no subtitle body.
    """
    hasher = hashlib.sha256()
    for subtitle in subtitles:
        sub_id = getattr(subtitle, "id", None)
        text = getattr(subtitle, "text", "") or ""
        hasher.update(str(sub_id).encode("utf-8"))
        hasher.update(b"\x1f")
        hasher.update(text.encode("utf-8"))
        hasher.update(b"\x1e")
    return hasher.hexdigest()


def _text_digest(value: Optional[str]) -> str:
    if not value:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def _mapping_digest(values: Optional[Mapping[int, str]]) -> str:
    """按 ID 排序后摘要；用于处理前源文本这类 ``id -> text`` 结构。"""
    if not values:
        return ""
    hasher = hashlib.sha256()
    for key in sorted(values, key=lambda item: (str(type(item)), str(item))):
        hasher.update(str(key).encode("utf-8"))
        hasher.update(b"\x1f")
        hasher.update(str(values[key] or "").encode("utf-8"))
        hasher.update(b"\x1e")
    return hasher.hexdigest()[:32]


def build_progress_contract(
    subtitles: Sequence[Any],
    translate_config: Any,
    glossary: Any = None,
    proper_noun_manager: Any = None,
    detect_texts: Optional[Mapping[int, str]] = None,
    selected_ids: Optional[Iterable[int]] = None,
    api_config: Any = None,
) -> str:
    """Describe everything a stored batch result depends on.

    A bare ``batch_index`` is not an identity: re-batching, editing a subtitle,
    switching languages, changing a glossary rule's position or changing a
    prompt-affecting setting all make an old batch's translations wrong for the
    same index. Resume must therefore compare this contract and fail safe when
    it differs.

    ``subtitles`` carries the **processed** source text (what is actually sent
    to the model); ``detect_texts`` carries the pre-processing baseline used for
    prompt similarity detection. Both must be part of the identity — the same
    processed text can come from different originals under different rules.

    ``api_config`` contributes the model/endpoint/temperature semantics only —
    never the API key. Switching models changes the translation of an identical
    prompt, so an old batch cannot be resumed into a new model's run; swapping a
    key that points at the same model changes nothing and must not invalidate
    anything.
    """
    batch = getattr(translate_config, "batch", None)
    policy_version, policy_digest, knowledge_digest = _policy_identity(
        translate_config, glossary, proper_noun_manager
    )
    algorithms = _algorithm_versions()
    payload: Dict[str, Any] = {
        "version": PROGRESS_CONTRACT_VERSION,
        # 处理后源文本摘要：真正送给模型的内容。
        "subtitles": _subtitle_digest(subtitles),
        # 处理前源文本摘要：提示词相似度检测的基线。
        "detect_texts": _mapping_digest(detect_texts),
        "subtitle_count": len(subtitles),
        "selected_ids": sorted(selected_ids) if selected_ids is not None else None,
        "source_lang": getattr(translate_config, "source_lang", None),
        "target_lang": getattr(translate_config, "target_lang", None),
        # 模型/endpoint/温度等语义；密钥永不进入。
        "api": _api_identity(api_config),
        # 只影响 payload 格式的开关也算语义：JSON 模式和纯文本模式的模型输出不同。
        "force_json": getattr(translate_config, "force_json", None),
        "skip_duplicate_subtitles": getattr(
            translate_config, "skip_duplicate_subtitles", None
        ),
        "duplicate_subtitle_threshold": getattr(
            translate_config, "duplicate_subtitle_threshold", None
        ),
        "batch": {
            "mode": getattr(batch, "mode", None),
            "max_count": getattr(batch, "max_count", None),
            "max_chars": getattr(batch, "max_chars", None),
            "max_tokens": getattr(batch, "max_tokens", None),
            "context_size": getattr(batch, "context_size", None),
        },
        "prompt": {
            "context_revision": getattr(translate_config, "context_revision", None),
            "use_glossary": getattr(translate_config, "use_glossary", None),
            "glossary_mode": getattr(translate_config, "glossary_mode", None),
            "glossary_prompt_force_all": getattr(
                translate_config, "glossary_prompt_force_all", None
            ),
            "glossary_prompt_similarity": getattr(
                translate_config, "glossary_prompt_similarity", None
            ),
            "glossary_prompt_min_matching_chars": getattr(
                translate_config, "glossary_prompt_min_matching_chars", None
            ),
            "use_proper_nouns": getattr(translate_config, "use_proper_nouns", None),
            "proper_noun_prompt_force_all": getattr(
                translate_config, "proper_noun_prompt_force_all", None
            ),
            "proper_noun_prompt_similarity": getattr(
                translate_config, "proper_noun_prompt_similarity", None
            ),
            "proper_noun_prompt_min_matching_chars": getattr(
                translate_config, "proper_noun_prompt_min_matching_chars", None
            ),
            "remove_terminal_period": getattr(translate_config, "remove_terminal_period", None),
            "prompt_layout": "stable_system_prefix_v3",
            "low_cost_mode": bool(getattr(translate_config, "low_cost_mode", False)),
        },
        "terms": {
            # 字段替换是**有序**摘要：顺序参与级联，重排等于换了一套规则。
            "glossary": _ordered_rule_digest(glossary),
            "proper_nouns": _term_table_digest(proper_noun_manager),
        },
        # 三个阶段的算法版本：同样的规则在不同算法下得到不同译文。
        "algorithms": algorithms,
        # 知识准入策略也是恢复契约的一部分：同样的字幕和同样的词表，在不同的
        # policy 下会得到不同的提示词，旧批次的译文不能直接沿用。
        "policy": {
            "version": policy_version,
            "config": policy_digest,
            "knowledge": knowledge_digest,
        },
    }
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _api_identity(api_config: Any) -> Optional[Dict[str, Any]]:
    """恢复契约里的 API 语义摘要；缺配置时留空，绝不写入密钥。"""
    if api_config is None:
        return None
    try:
        from core.llm.types import api_semantic_payload

        return api_semantic_payload(api_config)
    except Exception:  # pragma: no cover - defensive: never break a translation
        return None


def _algorithm_versions() -> Dict[str, str]:
    try:
        from core.terms.matching import algorithm_versions

        return algorithm_versions()
    except Exception:  # pragma: no cover - defensive: never break a translation
        return {}


def _policy_identity(
    translate_config: Any,
    glossary: Any,
    proper_noun_manager: Any,
) -> tuple[str, str, str]:
    """Ask the prompt policy for its own identity; never break a translation."""
    try:
        from core.terms.prompt_policy import (
            POLICY_VERSION,
            KnowledgeSnapshot,
            PolicyConfig,
        )

        policy_config = PolicyConfig.from_translate_config(translate_config)
        knowledge = KnowledgeSnapshot.capture(glossary, proper_noun_manager)
        return POLICY_VERSION, policy_config.digest, knowledge.digest
    except Exception:  # pragma: no cover - defensive
        return "", "", ""


def _ordered_rule_digest(glossary: Any) -> str:
    """字段替换的有序摘要：``A -> B`` 与 ``B -> C`` 换个顺序结果就不同。"""
    if glossary is None:
        return ""
    try:
        from core.terms.matching import rules_identity

        return rules_identity(list(getattr(glossary, "rules", []) or []))
    except Exception:  # pragma: no cover - defensive: never break a translation
        return ""


def _term_table_digest(manager: Any) -> str:
    if manager is None:
        return ""
    try:
        items = list(getattr(manager, "items", []) or [])
        parts = []
        for item in items:
            parts.append(
                f"{getattr(item, 'source', '')}\x1f"
                f"{getattr(item, 'target', '')}\x1f"
                f"{getattr(item, 'enable', True)}"
            )
        return _text_digest("\x1e".join(parts))
    except Exception:  # pragma: no cover - defensive: never break a translation
        return ""


class ProgressManager:
    """纯内存进度容器：记录每个批次（batch_index）已完成的字幕翻译。

    每份进度都绑定一个 contract（处理前/处理后源文本摘要 + 语言 + 分批配置 +
    有序规则摘要 + 三个算法版本 + 影响 prompt 的设置）。contract 不匹配时进度
    整体作废，而不是按裸 batch index 跳过。
    """

    def __init__(self, contract: Optional[str] = None) -> None:
        self._batches: Dict[str, Dict[str, Any]] = {}
        self._contract: Optional[str] = contract
        self._sequence = 0
        self._id_sequence: Dict[str, int] = {}
        _logger.info("[ProgressManager] __init__ | contract=%s", bool(contract))

    # -- contract -----------------------------------------------------------
    @property
    def contract(self) -> Optional[str]:
        return self._contract

    def ensure_contract(self, contract: Optional[str]) -> bool:
        """Bind this store to ``contract``; drop everything when it changed.

        Returns ``True`` when the existing progress stays valid.
        """
        if self._contract is None:
            self._contract = contract
            return True
        if self._contract == contract:
            return True
        _logger.info(
            "[ProgressManager] contract 不匹配，进度作废 | 旧=%s… 新=%s…",
            (self._contract or "")[:12],
            (contract or "")[:12],
        )
        self._batches.clear()
        self._sequence = 0
        self._id_sequence.clear()
        self._contract = contract
        return False

    def clear(self) -> None:
        self._batches.clear()
        self._sequence = 0
        self._id_sequence.clear()

    # -- batch bookkeeping ---------------------------------------------------
    @property
    def completed_batches(self) -> List[int]:
        out = []
        for key in self._ordered_keys():
            if not self._batch_is_completed(self._batches[key]):
                continue
            try:
                out.append(int(key))
            except (TypeError, ValueError):
                continue
        return out

    @property
    def translations(self) -> Dict[str, str]:
        return {str(key): value for key, value in self.get_all_translations().items()}

    def is_batch_completed(
        self,
        batch_index: int,
        batch_ids: Optional[Iterable[int]] = None,
    ) -> bool:
        record = self._batches.get(str(batch_index))
        if record is None:
            _logger.info(
                "[ProgressManager] is_batch_completed | index=%s | result=False (未记录)",
                batch_index,
            )
            return False
        if not record.get("completed", True):
            return False
        if batch_ids is None:
            batch_ids = record.get("target_ids")
            if batch_ids is None:
                return True
        stored = record["translations"]
        missing = [
            sub_id for sub_id in batch_ids
            if not _is_real_translation(stored.get(str(int(sub_id))))
        ]
        result = not missing
        _logger.info(
            "[ProgressManager] is_batch_completed | index=%s | result=%s | 缺失 %s 条",
            batch_index, result, len(missing),
        )
        return result

    def save_batch(
        self,
        batch_index: int,
        batch_translations: Mapping[int, str],
        *args,
        **kwargs,
    ) -> None:
        self.record_partial(
            batch_index,
            batch_translations,
            target_ids=kwargs.get("target_ids"),
            completed=kwargs.get("completed", True),
        )

    def record_partial(
        self,
        batch_index: int,
        translations: Mapping[int, str],
        *,
        target_ids: Optional[Iterable[int]] = None,
        completed: bool = False,
    ) -> int:
        """Merge one successful delta and stamp each ID with a commit sequence."""
        if not isinstance(translations, Mapping):
            return self._sequence
        normalized: Dict[str, str] = {}
        for key, value in translations.items():
            if value is None:
                continue
            normalized[str(int(key))] = str(value)
        explicit_targets = (
            [int(value) for value in target_ids]
            if target_ids is not None
            else None
        )
        key = str(batch_index)
        old = self._batches.get(key, {})
        merged = dict(old.get("translations", {}))
        merged.update(normalized)
        self._sequence += 1
        sequence = self._sequence
        per_id = dict(old.get("per_id_sequence", {}))
        for sub_id in normalized:
            self._id_sequence[sub_id] = sequence
            per_id[sub_id] = sequence
        targets = explicit_targets
        if targets is None:
            targets = list(old.get("target_ids", [])) or [int(item) for item in merged]
        all_targets_real = all(
            _is_real_translation(merged.get(str(sub_id))) for sub_id in targets
        )
        self._batches[key] = {
            "translations": merged,
            "sequence": sequence,
            "target_ids": targets,
            "completed": bool(
                (completed or old.get("completed", False)) and all_targets_real
            ),
            "per_id_sequence": per_id,
        }
        _logger.info(
            "[ProgressManager] record_partial | index=%s | delta=%s | completed=%s",
            batch_index, len(normalized), self._batches[key]["completed"],
        )
        return sequence

    def get_batch_translations(self, batch_index: int) -> Dict[int, str]:
        """The full stored output of one batch, including context revisions."""
        record = self._batches.get(str(batch_index))
        if record is None:
            return {}
        return self._to_int_keys(record["translations"])

    def get_batch_missing_ids(
        self, batch_index: int, target_ids: Iterable[int]
    ) -> List[int]:
        record = self._batches.get(str(batch_index), {})
        stored = record.get("translations", {})
        return [
            int(sub_id)
            for sub_id in target_ids
            if not _is_real_translation(stored.get(str(int(sub_id))))
        ]

    def get_all_translations(self) -> Dict[int, str]:
        """Merge every stored batch, later batch indexes winning.

        Under ``force_all`` a later batch re-translates the tail of the previous
        one; those revisions are the newer text and must not be shadowed by the
        earlier batch's stored values.
        """
        latest: Dict[str, tuple[int, str]] = {}
        for key in self._ordered_keys():
            record = self._batches[key]
            translations = record.get("translations", {})
            sequences = record.get("per_id_sequence", {})
            fallback_sequence = int(record.get("sequence", 0))
            for sub_id, text in translations.items():
                sequence = int(sequences.get(sub_id, fallback_sequence))
                if sub_id not in latest or sequence >= latest[sub_id][0]:
                    latest[sub_id] = (sequence, text)
        return self._to_int_keys({key: value for key, (_, value) in latest.items()})

    def to_state(self) -> Dict[str, Any]:
        """Return the JSON-safe progress codec state, never translator objects."""
        return {
            "version": 1,
            "contract": self._contract,
            "sequence": self._sequence,
            "per_id_sequence": dict(self._id_sequence),
            "batches": {
                key: {
                    "translations": dict(record.get("translations", {})),
                    "sequence": int(record.get("sequence", 0)),
                    "target_ids": list(record.get("target_ids", [])),
                    "completed": bool(record.get("completed", False)),
                    "per_id_sequence": dict(record.get("per_id_sequence", {})),
                }
                for key, record in self._batches.items()
            },
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> "ProgressManager":
        if not isinstance(state, Mapping):
            raise ValueError("progress state must be an object")
        if set(state) - {"version", "contract", "sequence", "per_id_sequence", "batches"}:
            raise ValueError("unknown progress state field")
        if type(state.get("version")) is not int or state.get("version") != 1:
            raise ValueError("unsupported progress state version")
        contract = state.get("contract")
        if contract is not None and not isinstance(contract, str):
            raise ValueError("progress contract must be a string or null")
        sequence = state.get("sequence", 0)
        if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 0:
            raise ValueError("progress sequence must be a non-negative integer")
        manager = cls(contract)
        batches = state.get("batches", {})
        if not isinstance(batches, Mapping):
            raise ValueError("progress batches must be an object")
        canonical_batch_keys = set()
        for batch_key, record in batches.items():
            if (
                not isinstance(batch_key, str)
                or not batch_key.isdigit()
                or str(int(batch_key)) != batch_key
            ):
                raise ValueError("progress batch keys must be canonical non-negative integer strings")
            if batch_key in canonical_batch_keys:
                raise ValueError("duplicate canonical progress batch key")
            canonical_batch_keys.add(batch_key)
            if not isinstance(record, Mapping) or set(record) - {
                "translations", "sequence", "target_ids", "completed", "per_id_sequence"
            }:
                raise ValueError("invalid progress batch record")
            translations = record.get("translations", {})
            if not isinstance(translations, Mapping):
                raise ValueError("batch translations must be an object")
            clean_translations = {}
            for key, text in translations.items():
                try:
                    sub_id = int(key)
                except (TypeError, ValueError) as exc:
                    raise ValueError("translation IDs must be integers") from exc
                if sub_id <= 0 or str(sub_id) != str(key) or not isinstance(text, str):
                    raise ValueError("invalid translation entry")
                if str(sub_id) in clean_translations:
                    raise ValueError("duplicate canonical translation ID")
                clean_translations[str(sub_id)] = text
            batch_sequence = record.get("sequence", 0)
            if (
                not isinstance(batch_sequence, int)
                or isinstance(batch_sequence, bool)
                or batch_sequence < 0
                or batch_sequence > sequence
            ):
                raise ValueError("batch sequence must be non-negative")
            targets = record.get("target_ids", [])
            if not isinstance(targets, list) or any(
                not isinstance(item, int) or isinstance(item, bool) or item <= 0
                for item in targets
            ):
                raise ValueError("invalid batch target IDs")
            if len(targets) != len(set(targets)):
                raise ValueError("duplicate batch target IDs")
            completed = record.get("completed", False)
            if not isinstance(completed, bool):
                raise ValueError("batch completed must be a boolean")
            per_id = record.get("per_id_sequence", {})
            if not isinstance(per_id, Mapping):
                raise ValueError("per-ID sequence must be an object")
            clean_per_id = {}
            for key, value in per_id.items():
                if (
                    key not in clean_translations
                    or not isinstance(key, str)
                    or not key.isdigit()
                    or str(int(key)) != key
                    or not isinstance(value, int)
                    or isinstance(value, bool)
                    or value < 0
                    or value > batch_sequence
                    or value > sequence
                ):
                    raise ValueError("invalid per-ID sequence entry")
                clean_per_id[str(key)] = value
            manager._batches[str(int(batch_key))] = {
                "translations": clean_translations,
                "sequence": batch_sequence,
                "target_ids": list(dict.fromkeys(targets)),
                "completed": completed and all(
                    _is_real_translation(clean_translations.get(str(item)))
                    for item in targets
                ),
                "per_id_sequence": clean_per_id,
            }
        raw_id_sequence = state.get("per_id_sequence", {})
        if not isinstance(raw_id_sequence, Mapping):
            raise ValueError("per_id_sequence must be an object")
        for key, value in raw_id_sequence.items():
            if (
                not isinstance(key, str)
                or not key.isdigit()
                or str(int(key)) != key
                or int(key) <= 0
                or not isinstance(value, int)
                or isinstance(value, bool)
                or value < 0
                or value > sequence
            ):
                raise ValueError("invalid per_id_sequence entry")
            manager._id_sequence[str(int(key))] = value
        manager._sequence = max(
            [sequence]
            + [int(record["sequence"]) for record in manager._batches.values()]
        )
        for record in manager._batches.values():
            for key, value in record["per_id_sequence"].items():
                manager._id_sequence[key] = max(manager._id_sequence.get(key, 0), value)
        return manager

    # -- helpers -------------------------------------------------------------
    def _ordered_keys(self) -> List[str]:
        def sort_key(key: str):
            try:
                return (0, int(key))
            except (TypeError, ValueError):
                return (1, 0)

        return sorted(self._batches.keys(), key=sort_key)

    @staticmethod
    def _batch_is_completed(record: Mapping[str, Any]) -> bool:
        if not record.get("completed", True):
            return False
        targets = record.get("target_ids")
        if targets is None:
            return True
        stored = record.get("translations", {})
        return all(_is_real_translation(stored.get(str(int(item)))) for item in targets)

    @staticmethod
    def _to_int_keys(translations: Mapping[str, str]) -> Dict[int, str]:
        out: Dict[int, str] = {}
        for k, v in translations.items():
            try:
                out[int(k)] = v
            except (TypeError, ValueError):
                continue
        return out


def _is_real_translation(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        from subforge_app.line_splitter import EMPTY_PLACEHOLDER

        return value != EMPTY_PLACEHOLDER
    except Exception:  # pragma: no cover - import fallback for isolated utilities
        return True
