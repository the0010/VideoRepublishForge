"""Strict reader for the repository's Subtitle Edit-derived Hunspell catalog."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath
from types import MappingProxyType
from urllib.parse import urlsplit

from subforge_app.local_data_paths import RESOURCES_DIR


logger = logging.getLogger(__name__)

HUNSPELL_CATALOG_PATH = (
    RESOURCES_DIR / "components" / "hunspell_catalog.example.json"
)
_TOP_LEVEL_FIELDS = {"schema", "upstream_repository", "archive_layouts", "entries"}
_ARCHIVE_FIELDS = {"filename", "size", "sha256", "aff_member", "dic_member"}
_ENTRY_FIELDS = {
    "dictionary_id",
    "english_name",
    "native_name",
    "description",
    "supported",
    "aff_path",
    "dic_path",
    "upstream_url",
    "reason",
}
_DICTIONARY_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class HunspellCatalogError(ValueError):
    """The static Hunspell resource does not match its controlled schema."""


@dataclass(frozen=True, slots=True)
class HunspellArchiveMetadata:
    filename: str
    size: int
    sha256: str
    aff_member: str
    dic_member: str


@dataclass(frozen=True, slots=True)
class HunspellCatalogEntry:
    dictionary_id: str
    english_name: str
    native_name: str
    description: str
    supported: bool
    aff_path: str | None
    dic_path: str | None
    upstream_url: str | None
    reason: str | None
    archive: HunspellArchiveMetadata | None

    @property
    def component_id(self) -> str:
        return f"hunspell:{self.dictionary_id}"

    @property
    def display_name(self) -> str:
        if self.native_name.casefold() == self.english_name.casefold():
            return self.english_name
        return f"{self.english_name} / {self.native_name}"

    @property
    def installable(self) -> bool:
        return self.supported or self.archive is not None


def _nonempty_text(value: object, field: str, index: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HunspellCatalogError(f"Entry {index} field {field!r} must be non-empty text")
    return value


def _relative_dictionary_path(value: object, suffix: str, index: int) -> str:
    text = _nonempty_text(value, suffix.removeprefix("."), index)
    path = PurePosixPath(text)
    if (
        path.is_absolute()
        or "\\" in text
        or ":" in text
        or "\x00" in text
        or any(part in {"", ".", ".."} for part in path.parts)
        or path.suffix.casefold() != suffix
    ):
        raise HunspellCatalogError(
            f"Entry {index} has an invalid repository-relative {suffix} path"
        )
    return text


def _parse_archive(raw: object, dictionary_id: str) -> HunspellArchiveMetadata:
    if not isinstance(raw, dict) or set(raw) != _ARCHIVE_FIELDS:
        raise HunspellCatalogError(
            f"Archive {dictionary_id!r} must contain exactly the archive fields"
        )
    filename = raw["filename"]
    pure_filename = PurePath(filename) if isinstance(filename, str) else None
    if (
        not isinstance(filename, str)
        or not filename
        or pure_filename is None
        or pure_filename.name != filename
        or filename in {".", ".."}
        or any(character in filename for character in "/\\:\x00")
        or filename.endswith((" ", "."))
        or PurePosixPath(filename).suffix.casefold() not in {".zip", ".xpi", ".oxt"}
    ):
        raise HunspellCatalogError(f"Archive {dictionary_id!r} has an invalid filename")
    size = raw["size"]
    if type(size) is not int or size <= 0:
        raise HunspellCatalogError(
            f"Archive {dictionary_id!r} size must be a positive integer"
        )
    sha256 = raw["sha256"]
    if not isinstance(sha256, str) or _SHA256_RE.fullmatch(sha256) is None:
        raise HunspellCatalogError(
            f"Archive {dictionary_id!r} sha256 must be 64 lowercase hexadecimal characters"
        )
    aff_member = _relative_dictionary_path(raw["aff_member"], ".aff", -1)
    dic_member = _relative_dictionary_path(raw["dic_member"], ".dic", -1)
    if aff_member.casefold() == dic_member.casefold():
        raise HunspellCatalogError(
            f"Archive {dictionary_id!r} members must be distinct"
        )
    return HunspellArchiveMetadata(filename, size, sha256, aff_member, dic_member)


def _parse_entry(
    raw: object,
    index: int,
    archives: dict[str, HunspellArchiveMetadata],
) -> HunspellCatalogEntry:
    if not isinstance(raw, dict) or set(raw) != _ENTRY_FIELDS:
        raise HunspellCatalogError(f"Entry {index} must contain exactly the catalog fields")
    dictionary_id = _nonempty_text(raw["dictionary_id"], "dictionary_id", index)
    if _DICTIONARY_ID_RE.fullmatch(dictionary_id) is None:
        raise HunspellCatalogError(f"Entry {index} has an invalid dictionary_id")
    supported = raw["supported"]
    if type(supported) is not bool:
        raise HunspellCatalogError(f"Entry {index} supported must be a boolean")

    aff_path: str | None = None
    dic_path: str | None = None
    upstream_url: str | None = None
    reason: str | None = None
    archive = archives.get(dictionary_id)
    if supported:
        aff_path = _relative_dictionary_path(raw["aff_path"], ".aff", index)
        dic_path = _relative_dictionary_path(raw["dic_path"], ".dic", index)
        if PurePosixPath(aff_path).stem != dictionary_id or PurePosixPath(dic_path).stem != dictionary_id:
            raise HunspellCatalogError(
                f"Entry {index} paths must use dictionary_id as their filename stem"
            )
        if raw["upstream_url"] is not None or raw["reason"] is not None:
            raise HunspellCatalogError(
                f"Supported entry {index} must not define upstream_url or reason"
            )
        if archive is not None:
            raise HunspellCatalogError(
                f"Supported entry {index} must not define an archive layout"
            )
    else:
        if raw["aff_path"] is not None or raw["dic_path"] is not None:
            raise HunspellCatalogError(f"Unsupported entry {index} must not define pair paths")
        upstream_url = _nonempty_text(raw["upstream_url"], "upstream_url", index)
        parsed_url = urlsplit(upstream_url)
        if parsed_url.scheme != "https" or not parsed_url.netloc:
            raise HunspellCatalogError(f"Entry {index} upstream_url must be absolute HTTPS")
        reason = _nonempty_text(raw["reason"], "reason", index)
        if archive is None:
            raise HunspellCatalogError(
                f"Unsupported entry {index} must define an archive layout"
            )

    return HunspellCatalogEntry(
        dictionary_id=dictionary_id,
        english_name=_nonempty_text(raw["english_name"], "english_name", index),
        native_name=_nonempty_text(raw["native_name"], "native_name", index),
        description=_nonempty_text(raw["description"], "description", index),
        supported=supported,
        aff_path=aff_path,
        dic_path=dic_path,
        upstream_url=upstream_url,
        reason=reason,
        archive=archive,
    )


def load_hunspell_catalog(path: str | Path = HUNSPELL_CATALOG_PATH) -> tuple[HunspellCatalogEntry, ...]:
    """Parse a catalog without accepting unknown, missing, or coerced fields."""

    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise HunspellCatalogError(f"Could not read Hunspell catalog: {exc}") from exc
    if not isinstance(raw, dict) or set(raw) != _TOP_LEVEL_FIELDS:
        raise HunspellCatalogError("Hunspell catalog must contain exactly the top-level fields")
    if type(raw["schema"]) is not int or raw["schema"] != 2:
        raise HunspellCatalogError("Hunspell catalog schema must equal 2")
    if raw["upstream_repository"] != "LibreOffice/dictionaries":
        raise HunspellCatalogError("Hunspell catalog upstream_repository is invalid")
    raw_archives = raw["archive_layouts"]
    if not isinstance(raw_archives, dict):
        raise HunspellCatalogError("Hunspell catalog archive_layouts must be an object")
    archives: dict[str, HunspellArchiveMetadata] = {}
    for dictionary_id, value in raw_archives.items():
        if (
            not isinstance(dictionary_id, str)
            or _DICTIONARY_ID_RE.fullmatch(dictionary_id) is None
        ):
            raise HunspellCatalogError("Archive layout has an invalid dictionary ID")
        archives[dictionary_id] = _parse_archive(value, dictionary_id)

    entries = raw["entries"]
    if not isinstance(entries, list) or not entries:
        raise HunspellCatalogError("Hunspell catalog entries must be a non-empty list")
    parsed = tuple(
        _parse_entry(value, index, archives) for index, value in enumerate(entries)
    )
    ids = [entry.dictionary_id.casefold() for entry in parsed]
    if len(ids) != len(set(ids)):
        raise HunspellCatalogError("Hunspell catalog contains duplicate dictionary IDs")
    entry_ids = {entry.dictionary_id for entry in parsed}
    if set(archives) - entry_ids:
        raise HunspellCatalogError("Archive layout references an unknown dictionary ID")
    return parsed


def load_hunspell_catalog_or_degrade(
    path: str | Path = HUNSPELL_CATALOG_PATH,
) -> tuple[HunspellCatalogEntry, ...]:
    """Return the catalog, or an empty one after logging an unreadable resource.

    模块导入期直接抛 `HunspellCatalogError` 会把 `catalog` → `resolver` →
    `media_source.yt_dlp_runner` 整条导入链拽断：一份损坏的词典清单会连
    「找 yt-dlp」这种与词典无关的功能一起挂掉，而且错误只出现在 import
    traceback 里。词典清单为空只应让「词典管理」不可用。
    """

    try:
        return load_hunspell_catalog(path)
    except HunspellCatalogError:
        logger.error(
            "Hunspell 词典清单不可用，词典管理将为空：%s", path, exc_info=True
        )
        return ()


HUNSPELL_ENTRIES = load_hunspell_catalog_or_degrade()
HUNSPELL_CATALOG = MappingProxyType(
    {entry.dictionary_id: entry for entry in HUNSPELL_ENTRIES}
)
SUPPORTED_HUNSPELL_ENTRIES = tuple(entry for entry in HUNSPELL_ENTRIES if entry.supported)
INSTALLABLE_HUNSPELL_ENTRIES = tuple(
    entry for entry in HUNSPELL_ENTRIES if entry.installable
)


def get_hunspell_entry(dictionary_id: str) -> HunspellCatalogEntry:
    return HUNSPELL_CATALOG[dictionary_id]
