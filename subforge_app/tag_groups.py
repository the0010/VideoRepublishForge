"""命名标签组：在「视频表单」页制作，在「B 站投稿」页只读使用。

标签组只是一串标签加一个名字，本身不做 B 站的硬校验——数量和长度上限沿用
``media_sink.models`` 的常量，但在制作端只作提示。真正拦投稿的仍然是投稿前的
``validate_archive_meta``。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass


#: 组名为空时的回落名。用户可以随手新建一个组再慢慢起名，不该因此丢掉这一组。
DEFAULT_GROUP_NAME = "未命名标签组"

#: 单份设置里最多存多少组。纯粹是防止脏数据或误操作把注册表撑爆的上限，
#: 正常使用远远够。
MAX_TAG_GROUP_COUNT = 50


@dataclass(frozen=True, slots=True)
class TagGroup:
    """一组可复用的标签。``name`` 已去空白且在同一份列表内唯一。"""

    name: str
    tags: tuple[str, ...] = ()
    is_default: bool = False


def tag_identity(tag: str) -> str:
    """Return a comparison key for duplicate checks while preserving spelling.

    This only ignores surrounding whitespace and letter case; it does not perform
    fuzzy matching or rewrite the user's tag spelling.
    """
    return tag.strip().casefold()


def parse_tag_text(text: str) -> tuple[str, ...]:
    """把用户输入的一行标签拆成规范化的元组。

    半角和全角逗号都算分隔符（中文输入法下全角逗号是常态），去首尾空白、
    丢空项，并按首次出现的顺序忽略大小写去重。
    """
    seen: set[str] = set()
    tags: list[str] = []
    for raw_tag in str(text).replace("，", ",").split(","):
        tag = raw_tag.strip()
        identity = tag_identity(tag)
        if not tag or identity in seen:
            continue
        seen.add(identity)
        tags.append(tag)
    return tuple(tags)


def format_tag_text(tags: Iterable[str]) -> str:
    """标签元组的显示形式，和投稿页标签框里的写法一致。"""
    return ", ".join(tags)


def merge_tags(existing: Iterable[str], incoming: Iterable[str]) -> tuple[str, ...]:
    """把 ``incoming`` 追加到 ``existing`` 后面并忽略大小写去重，保序。

    应用标签组是「追加」而不是「覆盖」：用户临时手输的标签不能因为点了一下
    应用就消失；标签保留首次出现的拼写。
    """
    merged: list[str] = []
    seen: set[str] = set()
    for tag in list(existing) + list(incoming):
        tag = str(tag).strip()
        identity = tag_identity(tag)
        if not tag or identity in seen:
            continue
        seen.add(identity)
        merged.append(tag)
    return tuple(merged)


def normalize_tag_group(
    name: object, tags: object, is_default: object = False
) -> TagGroup:
    """把任意来源的一组数据收成 ``TagGroup``，不保证组名唯一。"""
    group_name = name.strip() if isinstance(name, str) else ""
    if isinstance(tags, str):
        normalized_tags = parse_tag_text(tags)
    elif isinstance(tags, Iterable):
        normalized_tags = parse_tag_text(
            ",".join(str(tag) for tag in tags if isinstance(tag, (str, int, float)))
        )
    else:
        normalized_tags = ()
    return TagGroup(
        name=group_name or DEFAULT_GROUP_NAME,
        tags=normalized_tags,
        is_default=is_default is True,
    )


def unique_group_name(name: object, taken: Iterable[str]) -> str:
    """在 ``taken`` 之外给出一个不重名的组名（重名时追加 ` 2`、` 3`…）。"""
    used = {str(existing) for existing in taken}
    base = name.strip() if isinstance(name, str) else ""
    base = base or DEFAULT_GROUP_NAME
    if base not in used:
        return base
    index = 2
    while f"{base} {index}" in used:
        index += 1
    return f"{base} {index}"


def normalize_tag_groups(groups: Iterable[TagGroup]) -> tuple[TagGroup, ...]:
    """规范整份列表：逐项收敛、组名去重，并只保留第一个默认组。"""
    normalized: list[TagGroup] = []
    names: list[str] = []
    has_default = False
    for group in groups:
        if isinstance(group, TagGroup):
            candidate = normalize_tag_group(group.name, group.tags, group.is_default)
        elif isinstance(group, Mapping):
            candidate = normalize_tag_group(
                group.get("name"), group.get("tags"), group.get("default")
            )
        else:
            continue
        name = unique_group_name(candidate.name, names)
        names.append(name)
        is_default = candidate.is_default and not has_default
        has_default = has_default or is_default
        normalized.append(
            TagGroup(name=name, tags=candidate.tags, is_default=is_default)
        )
        if len(normalized) >= MAX_TAG_GROUP_COUNT:
            break
    return tuple(normalized)


def tag_groups_to_mapping(groups: Iterable[TagGroup]) -> list[str]:
    """存储形态：每组一条 JSON 字符串。

    不用嵌套字典，是因为 ``UserSettingsStore._write_mapping`` 会把 Mapping 展成
    QSettings 分组，组名里的 ``/`` 会被当成分组分隔符，顺序也保不住；也不用
    list[dict]，因为 QSettings 的注册表后端对复杂 QVariant 的往返不可靠。
    退化成纯字符串列表是 ``_coerce`` 已经处理好的情形。
    """
    return [
        json.dumps(
            {
                "name": group.name,
                "tags": list(group.tags),
                "default": group.is_default,
            },
            ensure_ascii=False,
        )
        for group in normalize_tag_groups(groups)
    ]


def load_tag_groups(raw: object) -> tuple[TagGroup, ...]:
    """从存储形态读回标签组，任何读不懂的条目都跳过而不是让整份配置失败。"""
    if isinstance(raw, str):
        # QSettings 的部分后端会把单元素列表读回成裸字符串。
        items: list[object] = [raw] if raw.strip() else []
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return ()

    groups: list[TagGroup] = []
    for item in items:
        if isinstance(item, Mapping):
            groups.append(
                normalize_tag_group(
                    item.get("name"), item.get("tags"), item.get("default")
                )
            )
            continue
        if not isinstance(item, str):
            continue
        try:
            decoded = json.loads(item)
        except (TypeError, ValueError):
            continue
        if not isinstance(decoded, Mapping):
            continue
        groups.append(
            normalize_tag_group(
                decoded.get("name"), decoded.get("tags"), decoded.get("default")
            )
        )
    return normalize_tag_groups(groups)
