from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional


@dataclass
class ValidationResult:
    success: bool
    error: str
    data: Optional[Dict[str, Any]]


def extract_json(text: str) -> str:
    text = text.strip()
    md_match = re.search(r"```(?:json)?\s*\n?(.*?)\n?\s*```", text, re.DOTALL)
    if md_match:
        return md_match.group(1).strip()
    brace_match = re.search(r"\{.*\}", text, re.DOTALL)
    if brace_match:
        return brace_match.group(0)
    return text


def _try_parse_json(text: str) -> Optional[dict]:
    cleaned = extract_json(text)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    if "tsl" not in data or not isinstance(data["tsl"], list):
        return None

    items = []
    for entry in data["tsl"]:
        if not isinstance(entry, dict):
            continue
        if "id" not in entry:
            continue
        if not isinstance(entry["id"], int) or isinstance(entry["id"], bool):
            continue

        # ``txt`` is the canonical field required by our prompt and schema.
        # A few OpenAI-compatible providers nevertheless return ``text`` (the
        # conventional Chat Completions name) after falling back to
        # ``json_object``.  Accept that unambiguous legacy spelling and
        # normalize it here so the rest of the translation pipeline has one
        # stable representation.  Never silently choose a value when both
        # fields disagree.
        has_txt = "txt" in entry
        has_text = "text" in entry
        if has_txt and has_text and entry["txt"] != entry["text"]:
            return None
        txt = entry.get("txt") if has_txt else entry.get("text")
        if not isinstance(txt, str) or not txt.strip():
            continue
        items.append({"id": entry["id"], "translated_text": txt})

    if not items:
        return None
    return {"translations": items}


def validate(
    response_text: str,
    expected_ids: List[int],
) -> ValidationResult:
    data = _try_parse_json(response_text)
    if data is None:
        logger.info(f"[validator:validate] 无法解析为合法 JSON/tsl 格式 | 返回失败")
        return ValidationResult(
            success=False,
            # Do not surface raw model output in the UI.  Some compatible
            # gateways include reasoning in a response body, which must not
            # leak through an otherwise ordinary validation error.
            error="无法解析模型输出为 {'tsl': [...]} JSON（原始响应已省略）",
            data=None,
        )

    translations = data.get("translations", [])
    if not isinstance(translations, list):
        logger.info(f"[validator:validate] 'translations' 不是数组 | 返回失败")
        return ValidationResult(
            success=False, error="'translations' 不是数组", data=None
        )

    if len(translations) != len(expected_ids):
        logger.info(f"[validator:validate] 数量不匹配: 期望 {len(expected_ids)} 条，实际 {len(translations)} 条 | 返回失败")
        return ValidationResult(
            success=False,
            error=f"数量不匹配: 期望 {len(expected_ids)} 条，实际 {len(translations)} 条",
            data=None,
        )

    returned_ids = []
    for item in translations:
        if not isinstance(item, dict):
            logger.info(f"[validator:validate] 条目不是对象: {item} | 返回失败")
            return ValidationResult(
                success=False, error=f"翻译条目不是对象: {item}", data=None
            )
        if "id" not in item or "translated_text" not in item:
            logger.info(f"[validator:validate] 条目缺少字段: {item} | 返回失败")
            return ValidationResult(
                success=False,
                error=f"条目缺少 'id' 或 'translated_text': {item}",
                data=None,
            )
        returned_ids.append(item["id"])

    expected_set = set(expected_ids)
    returned_set = set(returned_ids)

    if len(returned_ids) != len(returned_set):
        duplicates = [x for x in returned_ids if returned_ids.count(x) > 1]
        logger.info(f"[validator:validate] 重复 id: {set(duplicates)} | 返回失败")
        return ValidationResult(
            success=False, error=f"重复 id: {set(duplicates)}", data=None
        )

    missing = expected_set - returned_set
    if missing:
        logger.info(f"[validator:validate] 缺失 id: {missing} | 返回失败")
        return ValidationResult(
            success=False, error=f"缺失 id: {missing}", data=None
        )

    extra = returned_set - expected_set
    if extra:
        logger.info(f"[validator:validate] 多余 id: {extra} | 返回失败")
        return ValidationResult(
            success=False, error=f"多余 id: {extra}", data=None
        )

    logger.info(f"[validator:validate] 验证通过 | translations: {len(translations)} 条")
    return ValidationResult(success=True, error="", data=data)
