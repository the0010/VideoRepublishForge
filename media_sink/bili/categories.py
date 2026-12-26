"""UI-independent loading and normalization of Bilibili archive categories."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..errors import BiliUploadError, UploadFailedError, classify_bili_response
from .client import BiliBiliClient


_MALFORMED_DETAIL = "archive category response is malformed or empty"
_CATEGORY_LIST_KEYS = ("typelist", "type_list")
_TID_KEYS = ("id", "tid", "typeid")
_NAME_KEYS = ("name", "typename", "type_name")
_CHILD_KEYS = ("children", "sub", "child", "type_list")


@dataclass(frozen=True, slots=True)
class ArchiveCategory:
    """A sanitized archive category tree node."""

    tid: int
    name: str
    children: tuple[ArchiveCategory, ...] = ()


def parse_archive_categories(response: Mapping[str, Any]) -> tuple[ArchiveCategory, ...]:
    """Validate an archive/pre response and return a sanitized category tree."""
    if not isinstance(response, Mapping):
        raise UploadFailedError(detail=_MALFORMED_DETAIL)

    code = _as_integer(response.get("code"))
    if code is None:
        raise UploadFailedError(detail=_MALFORMED_DETAIL)
    if code != 0:
        message = response.get("message", response.get("msg", ""))
        raise classify_bili_response(code, message if isinstance(message, str) else "")

    nodes = _find_category_list(response)
    if nodes is None:
        raise UploadFailedError(detail=_MALFORMED_DETAIL)

    seen_tids: set[int] = set()
    categories = tuple(
        category
        for node in nodes
        if (category := _parse_node(node, seen_tids)) is not None
    )
    if not categories:
        raise UploadFailedError(detail=_MALFORMED_DETAIL)
    return categories


def fetch_archive_categories(
    client_factory: Callable[[], BiliBiliClient] = BiliBiliClient,
    cookies: Mapping[str, str] | None = None,
) -> tuple[ArchiveCategory, ...]:
    """Fetch archive categories and always release the temporary client."""
    client: BiliBiliClient | None = None
    stage = "client creation"
    try:
        client = client_factory()
        stage = "tid_archive"
        response = client.tid_archive(cookies)
        stage = "response parsing"
        return parse_archive_categories(response)
    except BiliUploadError:
        raise
    except Exception as error:
        detail = f"archive category loading failed during {stage}: {type(error).__name__}"
        raise UploadFailedError(detail=detail) from error
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def _find_category_list(response: Mapping[str, Any]) -> Sequence[Any] | None:
    data = response.get("data")
    if isinstance(data, Mapping):
        nested = _list_from_keys(data, _CATEGORY_LIST_KEYS)
        if nested is not None:
            return nested
    elif _is_node_list(data):
        return data
    return _list_from_keys(response, _CATEGORY_LIST_KEYS)


def _list_from_keys(
    container: Mapping[str, Any], keys: tuple[str, ...]
) -> Sequence[Any] | None:
    for key in keys:
        value = container.get(key)
        if _is_node_list(value):
            return value
    return None


def _is_node_list(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


def _parse_node(node: Any, seen_tids: set[int]) -> ArchiveCategory | None:
    if not isinstance(node, Mapping):
        return None

    tid = _node_tid(node)
    name = _node_name(node)
    if tid is None or name is None:
        return None

    if tid > 0:
        if tid in seen_tids:
            return None
        seen_tids.add(tid)

    child_nodes = _list_from_keys(node, _CHILD_KEYS)
    children = (
        tuple(
            child
            for child_node in child_nodes
            if (child := _parse_node(child_node, seen_tids)) is not None
        )
        if child_nodes is not None
        else ()
    )
    if tid == 0 and not children:
        return None
    return ArchiveCategory(tid=tid, name=name, children=children)


def _node_tid(node: Mapping[str, Any]) -> int | None:
    for key in _TID_KEYS:
        tid = _as_integer(node.get(key))
        if tid is not None and tid >= 0:
            return tid
    return None


def _node_name(node: Mapping[str, Any]) -> str | None:
    for key in _NAME_KEYS:
        value = node.get(key)
        if isinstance(value, str) and (name := value.strip()):
            return name
    return None


def _as_integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    digits = text[1:] if text.startswith("-") else text
    if not digits or not digits.isascii() or not digits.isdigit():
        return None
    return int(text)


__all__ = ["ArchiveCategory", "fetch_archive_categories", "parse_archive_categories"]
