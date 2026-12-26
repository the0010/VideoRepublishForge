"""Atomic JSON persistence for subtitle translation sessions."""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Mapping, Optional

from . import local_data_paths
from .translation_session import (
    SessionCodecError,
    UnsupportedSessionVersion,
    decode_catalog,
    decode_document,
    encode_catalog,
    encode_document,
    validate_document_id,
)


class SessionStoreError(OSError):
    """A session could not be read or safely written."""


class SessionWriteBlocked(SessionStoreError):
    """A damaged or future-version file could not be safely sidelined."""


class TranslationSessionStore:
    """Versioned session index and document files with durable atomic publish."""

    def __init__(
        self,
        session_path: str | Path | None = None,
        documents_dir: str | Path | None = None,
        *,
        app_root: str | Path | None = None,
    ) -> None:
        if app_root is not None:
            state_dir = local_data_paths.translation_state_dir(app_root)
            session_path = session_path or state_dir / "session.json"
            documents_dir = documents_dir or state_dir / "documents"
        self.session_path = Path(session_path or local_data_paths.TRANSLATION_SESSION_PATH)
        self.documents_dir = Path(
            documents_dir or (self.session_path.parent / "documents")
        )
        self.state_dir = self.session_path.parent
        expected_documents_dir = self.state_dir / "documents"
        if Path(os.path.abspath(os.fspath(self.documents_dir))) != Path(
            os.path.abspath(os.fspath(expected_documents_dir))
        ):
            raise ValueError("documents_dir must be the documents child of the session directory")
        self._write_blocked: dict[str, str] = {}
        self._last_errors: dict[str, str] = {}
        self._validated_signatures: dict[str, tuple[int, int, int]] = {}

    @property
    def write_blocked(self) -> bool:
        return bool(self._write_blocked)

    @property
    def last_errors(self) -> dict[str, str]:
        return dict(self._last_errors)

    def is_write_blocked(self, key: str = "catalog") -> bool:
        return key in self._write_blocked

    def read_catalog(self) -> dict[str, Any]:
        if self._has_link_ancestor(Path(os.path.abspath(os.fspath(self.session_path.parent)))):
            self._write_blocked["catalog"] = "catalog path contains a link or reparse point"
            raise SessionWriteBlocked(self._write_blocked["catalog"])
        if self.session_path.exists() and (
            self._is_link(self.session_path)
            or not self._safe_directory(self.session_path.parent, create=False)
        ):
            self._write_blocked["catalog"] = "catalog path contains a link or reparse point"
            raise SessionWriteBlocked(self._write_blocked["catalog"])
        if not self.session_path.exists():
            return encode_catalog({})
        try:
            with self.session_path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
            catalog = decode_catalog(payload)
        except UnsupportedSessionVersion as exc:
            self._write_blocked["catalog"] = str(exc)
            self._last_errors["catalog"] = str(exc)
            raise SessionWriteBlocked(str(exc)) from exc
        except (OSError, UnicodeError, json.JSONDecodeError, SessionCodecError) as exc:
            self._last_errors["catalog"] = str(exc)
            if not self._quarantine(self.session_path, "catalog"):
                self._write_blocked["catalog"] = (
                    f"Could not preserve damaged catalog: {exc}"
                )
                raise SessionWriteBlocked(self._write_blocked["catalog"]) from exc
            return encode_catalog({})
        self._remember_valid(self.session_path, "catalog")
        return catalog

    def write_catalog(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self._require_writable("catalog")
        self._validate_existing(self.session_path, "catalog", decode_catalog)
        clean = encode_catalog(payload)
        self._atomic_write(self.session_path, clean, "catalog")
        self._remember_valid(self.session_path, "catalog")
        return clean

    def inspect_document(self, document_id: str) -> dict[str, Any]:
        """Validate an unattached cache without moving or rewriting its bytes."""
        return self.read_document(document_id, quarantine_damaged=False)

    def read_document(self, document_id: str, *, quarantine_damaged: bool = True) -> dict[str, Any]:
        document_id = validate_document_id(document_id)
        path = self.document_path(document_id)
        key = f"document:{document_id}"
        if self._has_link_ancestor(Path(os.path.abspath(os.fspath(path.parent)))):
            self._write_blocked[key] = "document path contains a link or reparse point"
            raise SessionWriteBlocked(self._write_blocked[key])
        if not path.exists():
            raise FileNotFoundError(path)
        key = f"document:{document_id}"
        if self._is_link(path) or not self._safe_directory(path.parent, create=False):
            self._write_blocked[key] = "document path contains a link or reparse point"
            raise SessionWriteBlocked(self._write_blocked[key])
        try:
            with path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
            document = decode_document(payload)
        except UnsupportedSessionVersion as exc:
            if quarantine_damaged:
                self._write_blocked[key] = str(exc)
            self._last_errors[key] = str(exc)
            raise SessionWriteBlocked(str(exc)) from exc
        except (OSError, UnicodeError, json.JSONDecodeError, SessionCodecError) as exc:
            self._last_errors[key] = str(exc)
            if not quarantine_damaged:
                raise SessionStoreError(f"Invalid unattached document: {exc}") from exc
            if not self._quarantine(path, key):
                self._write_blocked[key] = f"Could not preserve damaged document: {exc}"
                raise SessionWriteBlocked(self._write_blocked[key]) from exc
            raise SessionStoreError(f"Damaged document was preserved: {exc}") from exc
        if document["document_id"] != document_id:
            self._last_errors[key] = "document ID does not match filename"
            if not quarantine_damaged:
                raise SessionStoreError("document ID does not match filename")
            if not self._quarantine(path, key):
                self._write_blocked[key] = "Could not preserve mismatched document ID"
                raise SessionWriteBlocked(self._write_blocked[key])
            raise SessionStoreError("document ID does not match filename")
        self._remember_valid(path, key)
        return document

    def write_document(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        clean = encode_document(payload)
        key = f"document:{clean['document_id']}"
        self._require_writable(key)
        path = self.document_path(clean["document_id"])
        self._validate_existing(path, key, decode_document, expected_document_id=clean["document_id"])
        self._atomic_write(path, clean, key)
        self._remember_valid(path, key)
        self._last_errors.pop(key, None)
        return clean

    def document_path(self, document_id: str) -> Path:
        document_id = validate_document_id(document_id)
        return self.documents_dir / f"{document_id}.json"

    def list_document_ids(self) -> tuple[str, ...]:
        if not self._safe_directory(self.documents_dir, create=False):
            return ()
        ids = []
        for path in self.documents_dir.glob("*.json"):
            if self._is_link(path):
                continue
            candidate = path.stem
            try:
                ids.append(validate_document_id(candidate))
            except SessionCodecError:
                continue
        return tuple(sorted(set(ids)))

    def delete_document_files(self, document_id: str) -> tuple[Path, ...]:
        """Delete only files owned by a UUID inside the dedicated cache folder."""
        document_id = validate_document_id(document_id)
        if not self._safe_directory(self.documents_dir, create=False):
            return ()
        root = self.documents_dir.resolve(strict=True)
        candidates = [self.document_path(document_id)]
        candidates.extend(self.documents_dir.glob(f"{document_id}.recovery-*.json"))
        candidates.extend(self.documents_dir.glob(f".{document_id}.*.tmp"))
        removed = []
        for path in candidates:
            if self._is_link(path):
                raise SessionStoreError(f"refusing to remove linked cache path: {path}")
            try:
                resolved = path.resolve(strict=False)
                resolved.relative_to(root)
            except (OSError, ValueError) as exc:
                raise SessionStoreError(f"cache path escaped document directory: {path}") from exc
            if path.exists():
                path.unlink()
                removed.append(path)
        self._write_blocked.pop(f"document:{document_id}", None)
        self._last_errors.pop(f"document:{document_id}", None)
        return tuple(removed)

    def clear_recovery_block(self, document_id: str) -> None:
        self._write_blocked.pop(f"document:{validate_document_id(document_id)}", None)

    def clear_catalog_block(self) -> None:
        self._write_blocked.pop("catalog", None)

    def _validate_existing(
        self,
        path: Path,
        key: str,
        decoder,
        *,
        expected_document_id: Optional[str] = None,
    ) -> None:
        if self._has_link_ancestor(Path(os.path.abspath(os.fspath(path.parent)))):
            self._write_blocked[key] = "unsafe session directory"
            raise SessionWriteBlocked(self._write_blocked[key])
        if not self._safe_directory(path.parent, create=False):
            # A missing directory is harmless; an existing unsafe ancestor is not.
            if path.parent.exists():
                self._write_blocked[key] = "unsafe session directory"
                raise SessionWriteBlocked(self._write_blocked[key])
        if not path.exists():
            return
        if self._is_link(path):
            self._write_blocked[key] = "refusing to replace a linked session file"
            raise SessionWriteBlocked(self._write_blocked[key])
        signature = self._signature(path)
        if self._validated_signatures.get(key) == signature:
            return
        try:
            with path.open("r", encoding="utf-8") as handle:
                existing = decoder(json.load(handle))
            if expected_document_id is not None and existing.get("document_id") != expected_document_id:
                raise SessionCodecError("existing document ID does not match its filename")
        except UnsupportedSessionVersion as exc:
            self._write_blocked[key] = str(exc)
            self._last_errors[key] = str(exc)
            raise SessionWriteBlocked(str(exc)) from exc
        except (OSError, UnicodeError, json.JSONDecodeError, SessionCodecError) as exc:
            self._last_errors[key] = str(exc)
            if not self._quarantine(path, key):
                self._write_blocked[key] = f"Could not preserve existing session file: {exc}"
                raise SessionWriteBlocked(self._write_blocked[key]) from exc
            self._validated_signatures.pop(key, None)
            return
        self._remember_valid(path, key)

    def _remember_valid(self, path: Path, key: str) -> None:
        try:
            self._validated_signatures[key] = self._signature(path)
        except OSError:
            self._validated_signatures.pop(key, None)

    @staticmethod
    def _signature(path: Path) -> tuple[int, int, int]:
        stat = path.stat()
        return stat.st_size, stat.st_mtime_ns, getattr(stat, "st_ino", 0)

    def _atomic_write(self, path: Path, payload: Mapping[str, Any], key: str) -> None:
        self._require_writable(key)
        if not self._safe_directory(path.parent, create=True):
            raise SessionStoreError(f"unsafe session directory: {path.parent}")
        temporary = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp")
        data = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        try:
            with temporary.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(data)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            from core.atomic_replace import writable_replace_target

            with writable_replace_target(path):
                os.replace(temporary, path)
            self._fsync_directory(path.parent)
            self._remember_valid(path, key)
        except Exception as exc:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            self._last_errors[key] = str(exc)
            raise SessionStoreError(f"atomic write failed for {path.name}: {exc}") from exc

    def _quarantine(self, path: Path, key: str) -> bool:
        if not self._safe_directory(path.parent, create=False) or self._is_link(path) or not path.exists():
            return False
        timestamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        if path.parent == self.documents_dir:
            base = path.stem.split(".recovery-", 1)[0]
            recovery = path.with_name(f"{base}.recovery-{timestamp}-{uuid.uuid4().hex[:8]}.json")
        else:
            recovery = path.with_name(f"{path.stem}.recovery-{timestamp}-{uuid.uuid4().hex[:8]}{path.suffix}")
        try:
            shutil.copy2(path, recovery)
        except OSError as exc:
            self._last_errors[key] = str(exc)
            return False
        return True

    def _require_writable(self, key: str) -> None:
        if key in self._write_blocked:
            raise SessionWriteBlocked(self._write_blocked[key])

    @staticmethod
    def _is_link(path: Path) -> bool:
        try:
            if path.is_symlink():
                return True
            junction = getattr(path, "is_junction", None)
            return bool(junction and junction())
        except OSError:
            return True

    @classmethod
    def _safe_directory(cls, path: Path, *, create: bool) -> bool:
        try:
            absolute = Path(os.path.abspath(os.fspath(path)))
            if cls._has_link_ancestor(absolute):
                return False
            if not path.exists():
                if not create:
                    return False
                path.mkdir(parents=True, exist_ok=True)
            if cls._has_link_ancestor(absolute):
                return False
            resolved = path.resolve(strict=True)
            return os.path.normcase(os.path.abspath(os.fspath(resolved))) == os.path.normcase(os.fspath(absolute)) and path.is_dir()
        except OSError:
            return False

    @classmethod
    def _has_link_ancestor(cls, path: Path) -> bool:
        # Inspect from the filesystem root towards the leaf. Checking a leaf
        # before its junction ancestor would already inspect the external tree.
        for current in reversed((path, *path.parents)):
            if cls._is_link(current):
                return True
        return False

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        if os.name == "nt":
            return
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
