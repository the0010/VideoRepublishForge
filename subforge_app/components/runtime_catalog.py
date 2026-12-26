"""Frozen, dependency-free catalog of isolated speech runtime wheel profiles."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from urllib.parse import unquote, urlsplit

from subforge_app.local_data_paths import RESOURCES_DIR

from .models import ComponentKind, ComponentSpec, RequiredFile


RUNTIME_LOCK_PATH = RESOURCES_DIR / "speech" / "runtimes.lock.json"
_SHIPPED_RUNTIME_LOCK_SHA256 = (
    "84a84ddf75260a80aff62385e1ebd1206ace253f6ae002ab82351200e2a761c7"
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TORCH_HOSTS = frozenset({"download.pytorch.org", "download-r2.pytorch.org"})
_ALLOWED_HOSTS = frozenset({"files.pythonhosted.org"}) | _TORCH_HOSTS
_EXPECTED_PROFILES = {
    "qwen-transformers-4.57.6": (
        "speech-runtime:qwen-transformers-4.57.6",
        51,
        "2.9.1+cu128",
        "4.57.6",
    ),
}


class RuntimeCatalogError(ValueError):
    """The optional speech runtime lock is missing or invalid."""


@dataclass(frozen=True, slots=True)
class RuntimeWheel:
    name: str
    version: str
    filename: str
    url: str
    sha256: str
    size: int
    license: str


@dataclass(frozen=True, slots=True)
class RuntimeProfile:
    profile_id: str
    component_id: str
    version: str
    display_name: str
    files: tuple[RuntimeWheel, ...]
    python_abi: str
    platform: str
    device: str
    dtype: str
    torch: str
    transformers: str
    lock_digest: str
    raw_profile: Mapping[str, object]
    raw_profile_json: str


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _plain_wheel_filename(value: object) -> bool:
    if not isinstance(value, str):
        return False
    path = PurePosixPath(value)
    return bool(
        value.endswith(".whl")
        and path.name == value
        and not path.is_absolute()
        and value not in {".", ".."}
        and not any(character in value for character in "/\\:\x00")
        and not value.endswith((" ", "."))
    )


def _wheel_tags_compatible(filename: str, python_abi: str, platform: str) -> bool:
    stem = filename[:-4]
    parts = stem.rsplit("-", 3)
    if len(parts) != 4:
        return False
    python_tag, abi_tag, platform_tag = parts[-3:]
    if platform_tag == "any":
        return python_tag in {"py3", "py2.py3"} and abi_tag == "none"
    if platform_tag != platform:
        return False
    if python_tag == python_abi and abi_tag == python_abi:
        return True
    if python_tag == "py2.py3" and abi_tag == "none":
        return True
    stable_abi_match = re.fullmatch(r"cp3([0-9]{1,2})", python_tag)
    if abi_tag == "abi3" and stable_abi_match is not None:
        minor = int(stable_abi_match.group(1))
        return 7 <= minor <= 12
    return False


def _validate_url(url: object, filename: str) -> str:
    if not isinstance(url, str):
        raise RuntimeCatalogError("Runtime wheel URL must be text")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in _ALLOWED_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or unquote(parsed.path.rsplit("/", 1)[-1]) != filename
    ):
        raise RuntimeCatalogError("Runtime wheel URL is outside the official allowlist")
    return url


def load_runtime_catalog(
    lock_path: str | Path | None = None,
) -> tuple[RuntimeProfile, ...]:
    """Read the exact shipped lock and validate every official wheel record."""

    path = Path(lock_path) if lock_path is not None else RUNTIME_LOCK_PATH
    try:
        raw = path.read_bytes()
        if hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest() != _SHIPPED_RUNTIME_LOCK_SHA256:
            raise RuntimeCatalogError("Shipped runtime lock checksum changed")
        document = json.loads(raw.decode("utf-8"))
    except RuntimeCatalogError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeCatalogError(f"Cannot read speech runtime lock: {exc}") from exc
    if not isinstance(document, dict) or set(document) != {"schema_version", "profiles"}:
        raise RuntimeCatalogError("Runtime lock has an invalid top-level schema")
    if type(document.get("schema_version")) is not int or document["schema_version"] != 1:
        raise RuntimeCatalogError("Unsupported speech runtime lock schema")
    raw_profiles = document.get("profiles")
    if not isinstance(raw_profiles, list) or len(raw_profiles) != len(_EXPECTED_PROFILES):
        raise RuntimeCatalogError("Runtime lock must contain exactly two profiles")

    profiles: list[RuntimeProfile] = []
    seen_profiles: set[str] = set()
    for raw_profile in raw_profiles:
        if not isinstance(raw_profile, dict) or set(raw_profile) != {
            "profile_id",
            "component_id",
            "python_abi",
            "platform",
            "device",
            "dtype",
            "torch",
            "transformers",
            "files",
        }:
            raise RuntimeCatalogError("Runtime profile has an invalid schema")
        profile_id = raw_profile.get("profile_id")
        if not isinstance(profile_id, str) or profile_id not in _EXPECTED_PROFILES:
            raise RuntimeCatalogError("Runtime lock contains an unsupported profile")
        if profile_id in seen_profiles:
            raise RuntimeCatalogError("Runtime lock contains a duplicate profile")
        seen_profiles.add(profile_id)
        expected_component, expected_count, expected_torch, expected_transformers = (
            _EXPECTED_PROFILES[profile_id]
        )
        if (
            raw_profile.get("component_id") != expected_component
            or raw_profile.get("python_abi") != "cp312"
            or raw_profile.get("platform") != "win_amd64"
            or raw_profile.get("device") != "cuda"
            or raw_profile.get("dtype") != "bfloat16"
            or raw_profile.get("torch") != expected_torch
            or raw_profile.get("transformers") != expected_transformers
        ):
            raise RuntimeCatalogError(f"Runtime profile identity changed for {profile_id!r}")
        raw_files = raw_profile.get("files")
        if not isinstance(raw_files, list) or len(raw_files) != expected_count:
            raise RuntimeCatalogError(f"Runtime profile {profile_id!r} has an invalid wheel list")
        files: list[RuntimeWheel] = []
        seen_filenames: set[str] = set()
        seen_distributions: set[str] = set()
        for item in raw_files:
            if not isinstance(item, dict):
                raise RuntimeCatalogError("Runtime wheel entry has an invalid schema")
            expected_wheel_keys = {
                "name",
                "version",
                "filename",
                "url",
                "sha256",
                "size",
                "license",
                "requires_dist",
            }
            if item.get("name") == "qwen-asr":
                expected_wheel_keys.add("official_code_commit")
            if set(item) != expected_wheel_keys:
                raise RuntimeCatalogError("Runtime wheel entry has an invalid schema")
            name = item.get("name")
            version = item.get("version")
            filename = item.get("filename")
            digest = item.get("sha256")
            size = item.get("size")
            license_name = item.get("license")
            requires_dist = item.get("requires_dist")
            if (
                not isinstance(name, str)
                or not name.strip()
                or not isinstance(version, str)
                or not version.strip()
                or not _plain_wheel_filename(filename)
                or filename in seen_filenames
                or name.casefold() in seen_distributions
                or not _wheel_tags_compatible(filename, "cp312", "win_amd64")
                or not isinstance(digest, str)
                or _SHA256_RE.fullmatch(digest) is None
                or type(size) is not int
                or size <= 0
                or not isinstance(license_name, str)
                or not license_name.strip()
                or not isinstance(requires_dist, list)
                or not all(isinstance(value, str) for value in requires_dist)
                or (
                    name == "qwen-asr"
                    and item.get("official_code_commit")
                    != "7c6daf77a2421100f5fb066495372c00129d39ff"
                )
            ):
                raise RuntimeCatalogError("Runtime wheel identity or ABI is invalid")
            url = _validate_url(item.get("url"), filename)
            if filename.casefold().startswith("torch-") and urlsplit(url).hostname not in _TORCH_HOSTS:
                raise RuntimeCatalogError("Torch must come from the official PyTorch wheel host")
            if not filename.casefold().startswith("torch-") and urlsplit(url).hostname != "files.pythonhosted.org":
                raise RuntimeCatalogError("Non-Torch runtime wheels must come from PyPI file hosting")
            seen_filenames.add(filename)
            seen_distributions.add(name.casefold())
            files.append(
                RuntimeWheel(name, version, filename, url, digest, size, license_name)
            )
        canonical = _canonical_json(raw_profile)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        profiles.append(
            RuntimeProfile(
                profile_id=profile_id,
                component_id=expected_component,
                version=digest[:16],
                display_name=f"Qwen Transformers {expected_transformers}",
                files=tuple(files),
                python_abi="cp312",
                platform="win_amd64",
                device="cuda",
                dtype="bfloat16",
                torch=expected_torch,
                transformers=expected_transformers,
                lock_digest=digest,
                raw_profile=_freeze(raw_profile),
                raw_profile_json=canonical,
            )
        )
    if seen_profiles != set(_EXPECTED_PROFILES):
        raise RuntimeCatalogError("Runtime lock is missing a supported profile")
    return tuple(profiles)


try:
    _RUNTIME_PROFILE_ENTRIES = load_runtime_catalog()
    RUNTIME_CATALOG_ERROR: str | None = None
except RuntimeCatalogError as exc:
    # Runtime setup is optional. A missing or damaged lock disables only these
    # rows; normal Whisper and the rest of the app remain importable.
    _RUNTIME_PROFILE_ENTRIES = ()
    RUNTIME_CATALOG_ERROR = str(exc)

RUNTIME_PROFILES = MappingProxyType(
    {profile.profile_id: profile for profile in _RUNTIME_PROFILE_ENTRIES}
)
RUNTIME_PROFILES_BY_COMPONENT_ID = MappingProxyType(
    {profile.component_id: profile for profile in _RUNTIME_PROFILE_ENTRIES}
)
RUNTIME_COMPONENT_SPECS = MappingProxyType(
    {
        profile.component_id: ComponentSpec(
            id=profile.component_id,
            display_name=profile.display_name,
            kind=ComponentKind.BUNDLE,
            required_files=tuple(
                RequiredFile(name)
                for name in (
                    "runtime-profile.json",
                    "torch/__init__.py",
                    "transformers/__init__.py",
                    *(
                        ("qwen_asr/__init__.py",)
                        if profile.profile_id.startswith("qwen-")
                        else ()
                    ),
                )
            ),
            install_category="speech-runtime",
        )
        for profile in _RUNTIME_PROFILE_ENTRIES
    }
)


def get_runtime_profile(profile_id: str) -> RuntimeProfile:
    if RUNTIME_CATALOG_ERROR is not None:
        raise RuntimeCatalogError(f"Speech runtime catalog is unavailable: {RUNTIME_CATALOG_ERROR}")
    return RUNTIME_PROFILES[profile_id]


def runtime_profile_for_component(component_id: str) -> RuntimeProfile | None:
    return RUNTIME_PROFILES_BY_COMPONENT_ID.get(component_id)


def runtime_download_links(profile_id: str) -> tuple[tuple[str, str], ...]:
    profile = get_runtime_profile(profile_id)
    return tuple((item.filename, item.url) for item in profile.files)


__all__ = (
    "RUNTIME_CATALOG_ERROR",
    "RUNTIME_COMPONENT_SPECS",
    "RUNTIME_PROFILES",
    "RUNTIME_PROFILES_BY_COMPONENT_ID",
    "RUNTIME_LOCK_PATH",
    "RuntimeCatalogError",
    "RuntimeProfile",
    "RuntimeWheel",
    "get_runtime_profile",
    "load_runtime_catalog",
    "runtime_download_links",
    "runtime_profile_for_component",
)
