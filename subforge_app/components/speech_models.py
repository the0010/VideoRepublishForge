"""Frozen, flat-file catalog and integrity checks for speech models."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from urllib.parse import quote

from subforge_app.local_data_paths import COMPONENT_PACKAGES_DIR, RESOURCES_DIR

from .models import ComponentKind, ComponentSpec, RequiredFile


SPEECH_MODELS_LOCK_PATH = RESOURCES_DIR / "speech" / "models.lock.json"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
_LOCK_SCHEMA_VERSION = 1
_SHIPPED_LOCK_SHA256 = (
    "971b0c3281e453ecfbe0e51df0dc2fe0a8ae795f191276409ed4cb9aaf90aa14"
)


class SpeechModelCatalogError(ValueError):
    """The shipped speech-model lock file is invalid or has been changed."""


class SpeechModelIntegrityError(ValueError):
    """A speech-model directory does not match its reviewed file identity."""


@dataclass(frozen=True, slots=True)
class SpeechModelFile:
    filename: str
    sha256: str
    size: int
    url: str


@dataclass(frozen=True, slots=True)
class SpeechModelCatalogEntry:
    model_id: str
    repository: str
    revision: str
    files: tuple[SpeechModelFile, ...]
    license_name: str
    license_url: str
    purpose: str

    @property
    def component_id(self) -> str:
        return f"speech-model:{self.model_id}"

    @property
    def model_page_url(self) -> str:
        return f"https://huggingface.co/{self.repository}"


# This table pins which repositories and flat filenames the application is
# prepared to handle. The JSON lock contributes the reviewed per-file identity.
_MODEL_BINDINGS = (
    (
        "qwen3-asr-0.6b",
        "Qwen/Qwen3-ASR-0.6B",
        "5eb144179a02acc5e5ba31e748d22b0cf3e303b0",
        "Apache-2.0",
        "https://www.apache.org/licenses/LICENSE-2.0",
        "transcription",
        (
            "README.md",
            "chat_template.json",
            "config.json",
            "generation_config.json",
            "merges.txt",
            "model.safetensors",
            "preprocessor_config.json",
            "tokenizer_config.json",
            "vocab.json",
        ),
    ),
    (
        "qwen3-asr-1.7b",
        "Qwen/Qwen3-ASR-1.7B",
        "7278e1e70fe206f11671096ffdd38061171dd6e5",
        "Apache-2.0",
        "https://www.apache.org/licenses/LICENSE-2.0",
        "transcription",
        (
            "README.md",
            "chat_template.json",
            "config.json",
            "generation_config.json",
            "merges.txt",
            "model-00001-of-00002.safetensors",
            "model-00002-of-00002.safetensors",
            "model.safetensors.index.json",
            "preprocessor_config.json",
            "tokenizer_config.json",
            "vocab.json",
        ),
    ),
    (
        "qwen3-forced-aligner-0.6b",
        "Qwen/Qwen3-ForcedAligner-0.6B",
        "c7cbfc2048c462b0d63a45797104fc9db3ad62b7",
        "Apache-2.0",
        "https://www.apache.org/licenses/LICENSE-2.0",
        "alignment",
        (
            "README.md",
            "chat_template.json",
            "config.json",
            "generation_config.json",
            "merges.txt",
            "model.safetensors",
            "preprocessor_config.json",
            "tokenizer_config.json",
            "vocab.json",
        ),
    ),
)
_BINDINGS_BY_ID = MappingProxyType(
    {
        item[0]: {
            "repository": item[1],
            "revision": item[2],
            "license_name": item[3],
            "license_url": item[4],
            "purpose": item[5],
            "filenames": frozenset(item[6]),
        }
        for item in _MODEL_BINDINGS
    }
)


def _valid_plain_filename(value: object) -> bool:
    if not isinstance(value, str):
        return False
    path = PurePosixPath(value)
    return bool(
        value
        and path.name == value
        and not path.is_absolute()
        and value not in {".", ".."}
        and not any(character in value for character in "/\\:\x00")
        and value.endswith((".md", ".json", ".txt", ".safetensors", ".py"))
        and not value.endswith((" ", "."))
    )


def _expected_url(repository: str, revision: str, filename: str) -> str:
    return (
        f"https://huggingface.co/{repository}/resolve/{revision}/"
        f"{quote(filename, safe='')}"
    )


def load_speech_model_catalog(
    lock_path: str | os.PathLike[str] | None = None,
) -> tuple[SpeechModelCatalogEntry, ...]:
    """Load and strictly validate the shipped speech-model lock."""

    path = Path(lock_path) if lock_path is not None else SPEECH_MODELS_LOCK_PATH
    try:
        raw = path.read_bytes()
        if hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest() != _SHIPPED_LOCK_SHA256:
            raise SpeechModelCatalogError("Shipped speech model lock checksum changed")
        document = json.loads(raw.decode("utf-8"))
    except SpeechModelCatalogError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SpeechModelCatalogError(f"Cannot read speech model lock: {exc}") from exc
    if not isinstance(document, dict) or set(document) != {"schema_version", "models"}:
        raise SpeechModelCatalogError("Speech model lock has an invalid top-level schema")
    if type(document.get("schema_version")) is not int or document["schema_version"] != _LOCK_SCHEMA_VERSION:
        raise SpeechModelCatalogError("Unsupported speech model lock schema version")
    models = document.get("models")
    if not isinstance(models, list) or len(models) != len(_MODEL_BINDINGS):
        raise SpeechModelCatalogError("Speech model lock must contain exactly three models")

    entries: list[SpeechModelCatalogEntry] = []
    seen_ids: set[str] = set()
    for model in models:
        if not isinstance(model, dict) or set(model) != {
            "model_id",
            "repository",
            "revision",
            "files",
        }:
            raise SpeechModelCatalogError("Speech model lock entry has an invalid schema")
        model_id = model.get("model_id")
        binding = _BINDINGS_BY_ID.get(model_id) if isinstance(model_id, str) else None
        if binding is None or model_id in seen_ids:
            raise SpeechModelCatalogError("Speech model lock contains an unknown or duplicate model")
        seen_ids.add(model_id)
        if (
            model.get("repository") != binding["repository"]
            or model.get("revision") != binding["revision"]
            or not isinstance(model.get("revision"), str)
            or _REVISION_RE.fullmatch(model["revision"]) is None
        ):
            raise SpeechModelCatalogError(f"Speech model identity changed for {model_id!r}")
        files = model.get("files")
        if not isinstance(files, list) or not files:
            raise SpeechModelCatalogError(f"Speech model {model_id!r} has no files")
        parsed_files: list[SpeechModelFile] = []
        seen_filenames: set[str] = set()
        for item in files:
            if not isinstance(item, dict) or set(item) != {
                "filename",
                "sha256",
                "size",
                "url",
            }:
                raise SpeechModelCatalogError("Speech model file entry has an invalid schema")
            filename = item.get("filename")
            digest = item.get("sha256")
            size = item.get("size")
            url = item.get("url")
            if (
                not _valid_plain_filename(filename)
                or filename not in binding["filenames"]
                or filename.casefold() in seen_filenames
                or not isinstance(digest, str)
                or _SHA256_RE.fullmatch(digest) is None
                or type(size) is not int
                or size <= 0
                or not isinstance(url, str)
                or url != _expected_url(binding["repository"], binding["revision"], filename)
            ):
                raise SpeechModelCatalogError(
                    f"Speech model {model_id!r} contains an unsafe or changed file entry"
                )
            seen_filenames.add(filename.casefold())
            parsed_files.append(SpeechModelFile(filename, digest, size, url))
        if seen_filenames != {name.casefold() for name in binding["filenames"]}:
            raise SpeechModelCatalogError(f"Speech model {model_id!r} is missing locked files")
        entries.append(
            SpeechModelCatalogEntry(
                model_id=model_id,
                repository=binding["repository"],
                revision=binding["revision"],
                files=tuple(parsed_files),
                license_name=binding["license_name"],
                license_url=binding["license_url"],
                purpose=binding["purpose"],
            )
        )
    if seen_ids != set(_BINDINGS_BY_ID):
        raise SpeechModelCatalogError("Speech model lock is missing a supported model")
    return tuple(entries)


try:
    SPEECH_MODEL_ENTRIES = load_speech_model_catalog()
    SPEECH_MODEL_CATALOG_ERROR: str | None = None
except SpeechModelCatalogError as exc:
    # A damaged optional model resource must not prevent Whisper or other
    # components from loading. Speech features stay unavailable until repaired.
    SPEECH_MODEL_ENTRIES = ()
    SPEECH_MODEL_CATALOG_ERROR = str(exc)
SPEECH_MODEL_BY_ID = MappingProxyType({entry.model_id: entry for entry in SPEECH_MODEL_ENTRIES})
SPEECH_MODEL_BY_COMPONENT_ID = MappingProxyType(
    {entry.component_id: entry for entry in SPEECH_MODEL_ENTRIES}
)
SPEECH_MODEL_COMPONENT_SPECS = MappingProxyType(
    {
        entry.component_id: ComponentSpec(
            id=entry.component_id,
            display_name=entry.repository.rsplit("/", 1)[-1],
            kind=ComponentKind.MODEL,
            required_files=tuple(RequiredFile(item.filename) for item in entry.files),
            install_category="speech-model",
        )
        for entry in SPEECH_MODEL_ENTRIES
    }
)


def get_speech_model_entry(model_id: str) -> SpeechModelCatalogEntry:
    """Return one known internal model ID or raise ``KeyError``."""

    if SPEECH_MODEL_CATALOG_ERROR is not None:
        raise SpeechModelCatalogError(
            f"Speech model catalog is unavailable: {SPEECH_MODEL_CATALOG_ERROR}"
        )
    return SPEECH_MODEL_BY_ID[model_id]


def speech_model_entry_for_component(
    component_id: str,
) -> SpeechModelCatalogEntry | None:
    return SPEECH_MODEL_BY_COMPONENT_ID.get(component_id)


def _expected_file_identities(
    entry: SpeechModelCatalogEntry,
    expected_identity: Mapping[str, object] | None,
) -> dict[str, tuple[int, str]]:
    if expected_identity is None:
        return {item.filename: (item.size, item.sha256) for item in entry.files}
    artifacts = expected_identity.get("artifacts")
    if not isinstance(artifacts, (tuple, list)):
        raise SpeechModelIntegrityError("Expected package identity has no artifact list")
    expected_names = {item.filename for item in entry.files}
    identities: dict[str, tuple[int, str]] = {}
    for item in artifacts:
        if not isinstance(item, Mapping) or set(item) != {
            "filename",
            "sha256",
            "size",
            "source_type",
        }:
            raise SpeechModelIntegrityError("Expected package identity is malformed")
        filename = item.get("filename")
        digest = item.get("sha256")
        size = item.get("size")
        if (
            not isinstance(filename, str)
            or filename not in expected_names
            or filename in identities
            or item.get("source_type") != "direct"
            or not isinstance(digest, str)
            or _SHA256_RE.fullmatch(digest) is None
            or type(size) is not int
            or size <= 0
        ):
            raise SpeechModelIntegrityError("Expected package identity contains an unsafe file")
        identities[filename] = (size, digest)
    if set(identities) != expected_names:
        raise SpeechModelIntegrityError("Expected package identity is incomplete")
    return identities


def _is_reparse_stat(value: os.stat_result) -> bool:
    attributes = getattr(value, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_flag)


def _reject_reparse_chain(root: Path) -> None:
    try:
        for current in reversed((*root.parents, root)):
            current_stat = current.lstat()
            if _is_reparse_stat(current_stat) or stat.S_ISLNK(current_stat.st_mode):
                raise SpeechModelIntegrityError(
                    "Model path traverses a reparse point"
                )
    except OSError as exc:
        raise SpeechModelIntegrityError(
            f"Model path is unavailable: {exc}"
        ) from exc


def _managed_receipt_identity(
    model_id: str, path: str | os.PathLike[str]
) -> tuple[str, Mapping[str, object]] | None:
    """Return a verified receipt identity only for the exact managed package root."""

    entry = get_speech_model_entry(model_id)
    root = Path(os.path.abspath(os.fspath(Path(path).expanduser())))
    component_root = Path(COMPONENT_PACKAGES_DIR) / quote(
        entry.component_id, safe="-_."
    )
    if os.path.normcase(os.path.abspath(os.fspath(root.parent))) != os.path.normcase(
        os.path.abspath(os.fspath(component_root))
    ):
        return None
    _reject_reparse_chain(root)
    version = root.name
    if _REVISION_RE.fullmatch(version) is None:
        raise SpeechModelIntegrityError(
            "Managed speech model path has an invalid revision directory"
        )
    # Import lazily: the catalog and external-path validator stay dependency-free.
    from .installer import _read_valid_receipt

    receipt = _read_valid_receipt(root, entry.component_id, version)
    if receipt is None:
        raise SpeechModelIntegrityError(
            "Managed speech model receipt or payload identity is invalid"
        )
    identity = receipt.get("package_identity")
    if not isinstance(identity, Mapping):
        raise SpeechModelIntegrityError(
            "Managed speech model receipt has no artifact identity"
        )
    _expected_file_identities(entry, identity)
    return receipt["version"], identity


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_model_directory(
    model_id: str,
    path: str | os.PathLike[str],
    *,
    expected_identity: Mapping[str, object] | None = None,
    verify_hashes: bool = False,
) -> Path:
    """Check model files and sizes against the frozen or receipt identity.

    The directory must be flat. No fallback discovery, repair, or downloads are
    performed. ``expected_identity`` is reserved for an official revision whose
    artifact identity was recorded in the managed package receipt.
    Payload hashes are checked only when installation requests ``verify_hashes``.
    """

    entry = get_speech_model_entry(model_id)
    expected = _expected_file_identities(entry, expected_identity)
    root = Path(os.path.abspath(os.fspath(Path(path).expanduser())))
    try:
        _reject_reparse_chain(root)
        root_stat = root.lstat()
    except OSError as exc:
        raise SpeechModelIntegrityError(f"Model directory is unavailable: {exc}") from exc
    if not stat.S_ISDIR(root_stat.st_mode):
        raise SpeechModelIntegrityError("Model path is not a directory")

    actual_names: set[str] = set()
    try:
        with os.scandir(root) as children:
            for child in children:
                child_path = root / child.name
                child_stat = child_path.lstat()
                if _is_reparse_stat(child_stat) or stat.S_ISLNK(child_stat.st_mode):
                    raise SpeechModelIntegrityError(
                        "Speech model paths may not contain reparse points"
                    )
                if stat.S_ISDIR(child_stat.st_mode):
                    if child.name not in {".cache", "._____temp"}:
                        raise SpeechModelIntegrityError(
                            f"Unexpected model subdirectory {child.name!r}"
                        )
                    # Hugging Face and ModelScope download metadata is inert for
                    # the locked Transformers loader. Do not inspect or modify it.
                    continue
                if not stat.S_ISREG(child_stat.st_mode):
                    raise SpeechModelIntegrityError(
                        "Speech model directories may contain regular files only"
                    )
                if child.name in actual_names:
                    raise SpeechModelIntegrityError("Model directory contains duplicate names")
                actual_names.add(child.name)
    except OSError as exc:
        raise SpeechModelIntegrityError(f"Cannot enumerate model directory: {exc}") from exc

    allowed_names = set(expected) | {
        "receipt.json",
        ".gitattributes",
        ".msc",
        ".mv",
        "configuration.json",
    }
    if actual_names - allowed_names or set(expected) - actual_names:
        raise SpeechModelIntegrityError("Model directory file list does not match the lock")

    json_values: dict[str, object] = {}
    for filename, (expected_size, expected_digest) in expected.items():
        file_path = root / filename
        try:
            file_stat = file_path.lstat()
            if not stat.S_ISREG(file_stat.st_mode) or _is_reparse_stat(file_stat):
                raise SpeechModelIntegrityError(f"Model file {filename!r} is not a regular file")
            if file_stat.st_size != expected_size:
                raise SpeechModelIntegrityError(f"Model file {filename!r} has an unexpected size")
            if verify_hashes and _sha256_path(file_path) != expected_digest:
                raise SpeechModelIntegrityError(f"Model file {filename!r} has an unexpected SHA-256")
            if filename.endswith(".json"):
                parsed = json.loads(file_path.read_text(encoding="utf-8"))
                if not isinstance(parsed, dict):
                    raise SpeechModelIntegrityError(f"Model JSON file {filename!r} is not an object")
                json_values[filename] = parsed
        except SpeechModelIntegrityError:
            raise
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise SpeechModelIntegrityError(f"Cannot validate model file {filename!r}: {exc}") from exc

    if "config.json" not in json_values:
        raise SpeechModelIntegrityError("Model config.json is missing")
    index = json_values.get("model.safetensors.index.json")
    if index is not None:
        weight_map = index.get("weight_map") if isinstance(index, Mapping) else None
        if not isinstance(weight_map, dict) or not weight_map:
            raise SpeechModelIntegrityError("Safetensors index has no valid weight_map")
        shard_names: set[str] = set()
        for shard in weight_map.values():
            if not _valid_plain_filename(shard) or not shard.endswith(".safetensors"):
                raise SpeechModelIntegrityError("Safetensors index contains an unsafe shard path")
            shard_names.add(shard)
        expected_shards = {name for name in expected if name.endswith(".safetensors")}
        if shard_names != expected_shards:
            raise SpeechModelIntegrityError("Safetensors index does not match locked model shards")
    return root


def resolve_speech_model(
    model_id: str,
    explicit_path: str | os.PathLike[str] = "",
    user_override: str | os.PathLike[str] = "",
    resolver=None,
) -> Path:
    """Resolve one exact model directory and check its file names and sizes."""

    entry = get_speech_model_entry(model_id)
    from .resolver import ComponentResolver

    if resolver is None:
        resolver = ComponentResolver(
            overrides={entry.component_id: user_override} if str(user_override).strip() else {},
            strict_overrides=True,
        )
    elif str(user_override).strip() and isinstance(resolver, ComponentResolver):
        overrides = dict(resolver.overrides)
        overrides[entry.component_id] = user_override
        resolver = ComponentResolver(
            app_root=resolver.app_root,
            managed_root=resolver.managed_root,
            overrides=overrides,
            catalog=resolver.catalog,
            legacy_candidates=resolver._legacy_candidates,
            which=resolver._which,
            strict_overrides=True,
        )
    elif str(user_override).strip() and not str(explicit_path).strip():
        # Lightweight injected resolvers may not expose override configuration;
        # preserve the documented precedence by treating the override as their
        # explicit candidate for this single lookup.
        explicit_path = user_override

    resolved = resolver.resolve(
        entry.component_id,
        explicit=explicit_path if str(explicit_path).strip() else None,
    )
    if not getattr(resolved, "available", False) or resolved.root is None:
        raise SpeechModelIntegrityError(
            f"Speech model {model_id!r} is unavailable or has an invalid override"
        )
    return validate_resolved_model_directory(model_id, resolved.root)


def validate_resolved_model_directory(
    model_id: str, path: str | os.PathLike[str]
) -> Path:
    """Validate a managed revision by receipt, or an external path by baseline lock."""

    managed = _managed_receipt_identity(model_id, path)
    if managed is None:
        return validate_model_directory(model_id, path)
    _version, identity = managed
    return validate_model_directory(model_id, path, expected_identity=identity)


def resolved_model_revision(
    model_id: str,
    path: str | os.PathLike[str],
    *,
    managed_version: str | None = None,
    expected_identity: Mapping[str, object] | None = None,
) -> str:
    """Return a managed receipt revision or the frozen revision for external files."""

    entry = get_speech_model_entry(model_id)
    managed = _managed_receipt_identity(model_id, path)
    if managed is not None:
        version, receipt_identity = managed
        if managed_version is not None and managed_version != version:
            raise SpeechModelIntegrityError(
                "Managed receipt revision differs from the requested revision"
            )
        validate_model_directory(
            model_id,
            path,
            expected_identity=expected_identity or receipt_identity,
        )
        return version
    if managed_version is None:
        validate_model_directory(model_id, path)
        return entry.revision
    if managed_version != entry.revision or expected_identity is not None:
        raise SpeechModelIntegrityError(
            "A dynamic speech revision requires a verified managed package receipt"
        )
    validate_model_directory(model_id, path)
    return entry.revision


__all__ = (
    "SPEECH_MODEL_BY_COMPONENT_ID",
    "SPEECH_MODEL_BY_ID",
    "SPEECH_MODEL_CATALOG_ERROR",
    "SPEECH_MODEL_COMPONENT_SPECS",
    "SPEECH_MODEL_ENTRIES",
    "SPEECH_MODELS_LOCK_PATH",
    "SpeechModelCatalogEntry",
    "SpeechModelCatalogError",
    "SpeechModelFile",
    "SpeechModelIntegrityError",
    "get_speech_model_entry",
    "load_speech_model_catalog",
    "resolve_speech_model",
    "resolved_model_revision",
    "speech_model_entry_for_component",
    "validate_model_directory",
    "validate_resolved_model_directory",
)
