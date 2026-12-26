"""SRT export for the workspace with an explicit, one-use user decision.

File naming and content follow the Qt batch export (``gui.worker.BatchExportWorker``):
the translated output never takes the source file's name (``fallback_translation_stem``),
content comes from the product's ``generate_*`` functions, and name clashes can be
resolved with the same " - 副本（n）" suffix. A target is replaced only after the
user chose ``overwrite`` through :class:`DecisionRegistry`; writes go through a
temporary file so an interrupted export never leaves a half-written SRT behind.

Qt-parity additions (T10-T12, T15):

* ``package`` export puts the translation into ``<output>/<source stem>/`` and gathers the same-stem
  media and subtitle files there, using the Qt worker's own ``_package_export`` (rolled back on failure);
* the output name can come from the submission's translated title (``translate_filename``);
* :meth:`export_automatic` is the unattended post-translation export: it never overwrites (name clashes
  get the " - 副本（n）" suffix) and never exports a document with untranslated rows or parse diagnostics.
"""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from subforge_app.filename_translator import fallback_translation_stem
from subforge_app.frontend_bridge.protocol import ProtocolError
from subforge_app.srt_parser import generate_bilingual, generate_original_srt, generate_translated_srt, write_srt

from .decisions import DecisionRegistry
from .workspace import DocumentWorkspace, WorkspaceDocument, canonical_path, file_signature, path_key

EXPORT_MODES = ("translated", "bilingual", "original")


def _path_key(target: Path) -> str:
    return ntpath.normcase(os.path.abspath(str(target)))


def _unique_path(target: Path, reserved: set[str]) -> Path:
    if _path_key(target) not in reserved and not target.exists():
        return target
    for index in range(1, 10_000):
        candidate = target.with_name(f"{target.stem} - 副本（{index}）{target.suffix}")
        if _path_key(candidate) not in reserved and not candidate.exists():
            return candidate
    raise ProtocolError("export_name_exhausted", "无法生成唯一的导出文件名。")


def output_stem(source_stem: str, mode: str, translated_stem: str | None = None) -> str:
    """Stem of an export file. ``translated_stem`` replaces the fallback name of the translated outputs."""
    if mode == "original":
        return f"{source_stem}_原文"
    stem = translated_stem or fallback_translation_stem(source_stem)
    return f"{stem}_双语" if mode == "bilingual" else stem


def default_package_exporter(task: dict[str, Any]) -> tuple[Path, dict[str, str]]:
    """The Qt worker's package export (write, then gather same-stem files; rolls back on failure)."""
    from gui.worker import BatchExportWorker

    class _Shim:
        _path_key = staticmethod(BatchExportWorker._path_key)
        _unique_path = staticmethod(BatchExportWorker._unique_path)
        _output_stem = staticmethod(BatchExportWorker._output_stem)

    return BatchExportWorker._package_export(_Shim(), task)


class ExportService:
    def __init__(self, workspace: DocumentWorkspace, decisions: DecisionRegistry,
                 is_translating: Callable[[WorkspaceDocument], bool] = lambda entry: entry.run_id is not None,
                 *, options: Callable[[], dict] = dict,
                 title_stem: Callable[[WorkspaceDocument], str | None] = lambda entry: None,
                 package_exporter: Callable[[dict], tuple[Path, dict[str, str]]] | None = None,
                 on_exported: Callable[[WorkspaceDocument, str], None] | None = None,
                 on_relocated: Callable[[dict[str, str]], None] | None = None) -> None:
        self.workspace = workspace
        self.decisions = decisions
        self._is_translating = is_translating
        self._options = options
        self._title_stem = title_stem
        self._package_exporter = package_exporter or default_package_exporter
        self._on_exported = on_exported
        self._on_relocated = on_relocated

    # ---- helpers ------------------------------------------------------------------------------
    def _stem_for(self, entry: WorkspaceDocument, mode: str, use_title: bool) -> str:
        source = Path(entry.path).stem
        translated = None
        if use_title and mode != "original":
            try:
                translated = self._title_stem(entry)
            except Exception:
                translated = None
        return output_stem(source, mode, translated)

    @staticmethod
    def _content(entry: WorkspaceDocument, mode: str) -> str:
        document = entry.document
        if mode == "original":
            return generate_original_srt(document.subtitles)
        if mode == "bilingual":
            return generate_bilingual(document.subtitles, document.translations)
        return generate_translated_srt(document.subtitles, document.translations)

    def _package(self, entry: WorkspaceDocument, directory: Path, stem: str, protected: list[str]) -> tuple[Path, dict]:
        """Package export of one translated file; keeps the document pointing at its (possibly moved) source."""
        source_stem = Path(entry.path).stem
        task = {"path": entry.path, "document_id": entry.document_id, "subtitles": list(entry.document.subtitles),
                "translations": dict(entry.document.translations), "output_dir": str(directory), "stem": stem,
                "source_stem": source_stem, "package_export": True, "protected_paths": protected}
        output, moved = self._package_exporter(task)
        new_source = moved.get(str(Path(entry.path).resolve())) or moved.get(entry.path)
        if new_source:
            entry.document.path = canonical_path(new_source)
            entry.source_sig = file_signature(entry.document.path)
        self._relocate(moved)
        return Path(output), moved

    def _relocate(self, moved: dict[str, str]) -> None:
        """Follow files the package export moved (Qt: ``relocate_paths`` plus the submission page's ``relocate_media``).

        Other open documents and the linked-video records keep pointing at the moved files, and the
        submission entries holding the same video, cover or subtitle paths are updated through the
        ``on_relocated`` hook so a later submission does not look for files that are no longer there.
        """
        lookup = {path_key(old): str(new) for old, new in (moved or {}).items() if old and new}
        if not lookup:
            return
        for other in self.workspace.documents():
            new_path = lookup.get(path_key(other.path)) if other.path else None
            if new_path:
                other.document.path = canonical_path(new_path)
                other.source_sig = file_signature(other.document.path)
            link = other.video_link
            if isinstance(link, dict) and link.get("video_path") and path_key(str(link["video_path"])) in lookup:
                other.video_link = {**link, "video_path": lookup[path_key(str(link["video_path"]))]}
        if self._on_relocated is not None:
            try:
                self._on_relocated(dict(moved))
            except Exception:
                pass

    # ---- manual export ------------------------------------------------------------------------
    def export(self, payload: dict) -> dict:
        ids = payload.get("document_ids")
        if ids is None and "document_id" in payload:
            ids = [payload["document_id"]]
        if not isinstance(ids, list) or not 1 <= len(ids) <= 200 or len(set(map(str, ids))) != len(ids):
            raise ProtocolError("invalid_argument", "请选择要导出的字幕文件。")
        mode = payload.get("mode", "translated")
        if mode not in EXPORT_MODES:
            raise ProtocolError("invalid_argument", "未知的导出模式。")
        entries = [self.workspace.get(item) for item in ids]
        busy = [item.title for item in entries if self._is_translating(item)]
        if busy:
            raise ProtocolError("task_running", f"正在翻译的文件不能导出：{busy[0]}。请等待或停止翻译。")
        options = self._options() or {}
        use_title = payload.get("translate_filename")
        if use_title is None:
            use_title = bool(options.get("translate_filename", False))
        package = payload.get("package")
        if package is None:
            package = bool(options.get("batch_pack_export", False)) and len(entries) > 1
        if type(use_title) is not bool or type(package) is not bool:
            raise ProtocolError("invalid_argument", "导出选项必须是开关值。")
        package = package and mode == "translated"
        out_dir = payload.get("output_dir", "")
        if out_dir not in ("", None):
            if not isinstance(out_dir, str) or len(out_dir) > 1024 or "\x00" in out_dir or not Path(out_dir).is_absolute():
                raise ProtocolError("output_dir_invalid", "导出目录必须是完整路径。")
            if not Path(out_dir).is_dir():
                raise ProtocolError("output_dir_invalid", "导出目录不存在。", actions=("choose_directory",))
        targets: list[tuple[WorkspaceDocument, Path]] = []
        reserved: set[str] = set()
        for entry in entries:
            directory = Path(out_dir) if out_dir else Path(entry.path).parent
            if not directory.is_dir():
                raise ProtocolError("output_dir_required", f"{entry.title} 的原目录已不存在，请选择导出目录。", actions=("choose_directory",))
            stem = self._stem_for(entry, mode, use_title)
            base = directory / Path(entry.path).stem if package else directory
            target = base / f"{stem}.srt"
            if _path_key(target) == _path_key(Path(entry.path)):
                target = base / f"{stem}_导出.srt"
            if _path_key(target) in reserved:
                target = _unique_path(target, reserved)
            reserved.add(_path_key(target))
            targets.append((entry, target))
        # Package targets are renamed automatically inside their own folder; only plain targets can clash.
        conflicts = [] if package else [str(target) for _, target in targets if target.exists()]
        warnings: list[str] = []
        for entry, _ in targets:
            if mode != "original" and entry.document.untranslated_ids():
                warnings.append(f"{entry.title}：有 {len(entry.document.untranslated_ids())} 行未翻译，将以占位文字导出。")
            if entry.document.diagnostics:
                warnings.append(f"{entry.title}：原文件有 {len(entry.document.diagnostics)} 处结构问题，导出将缺少这些行。")
            if package:
                warnings.append(f"{entry.title}：将放入子目录并移入同名媒体与字幕文件。")
        scope = "export:" + hashlib.sha256(json.dumps(
            [[(item.document_id, _path_key(target)) for item, target in targets], mode, package,
             sorted(_path_key(Path(path)) for path in conflicts), warnings],
            ensure_ascii=False).encode("utf-8")).hexdigest()[:24]
        choice = "proceed"
        if conflicts or warnings:
            if "decision_id" not in payload:
                options_ = ("overwrite", "rename", "cancel") if conflicts else ("proceed", "cancel")
                decision = self.decisions.create(scope, options_, lifetime=120)
                return {"status": "needs_decision", "decision": decision, "conflicts": conflicts, "warnings": warnings}
            choice = self.decisions.consume(payload["decision_id"], scope)
            if choice == "cancel":
                return {"status": "cancelled", "files": [], "failed": []}
            if conflicts and choice not in {"overwrite", "rename"}:
                raise ProtocolError("invalid_decision", "目标文件已存在，需要选择覆盖或另存为副本。")
        files: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        if choice == "rename":
            reserved = set()
            renamed = []
            for entry, target in targets:
                destination = _unique_path(target, reserved)
                reserved.add(_path_key(destination))
                renamed.append((entry, destination))
            targets = renamed
        protected = [item.path for item, _ in targets]
        for entry, target in targets:
            try:
                if package:
                    stem = self._stem_for(entry, mode, use_title)
                    directory = Path(out_dir) if out_dir else Path(entry.path).parent
                    destination, _moved = self._package(entry, directory, stem, protected)
                else:
                    destination = target
                    self._write(entry, mode, destination)
            except ProtocolError as error:
                failed.append({"document_id": entry.document_id, "code": error.code, "message": error.message})
                continue
            except OSError:
                failed.append({"document_id": entry.document_id, "code": "export_failed",
                               "message": f"{entry.title} 导出失败：无法写入目标位置。"})
                continue
            except Exception as error:  # a rolled-back package export reports one failure for that file
                failed.append({"document_id": entry.document_id, "code": "export_failed",
                               "message": f"{entry.title} 导出失败：{type(error).__name__}，已回滚。"})
                continue
            entry.last_export = {"mode": mode, "path": str(destination)}
            files.append({"document_id": entry.document_id, "path": str(destination), "mode": mode})
            self._notify(entry, str(destination), mode)
        return {"status": "exported" if files else "failed", "files": files, "failed": failed, "packaged": package}

    # ---- unattended export after a translation run ----------------------------------------------
    def export_automatic(self, entry: WorkspaceDocument, *, output_dir: str, package: bool, translate_filename: bool) -> dict[str, Any]:
        """Export one finished document without asking; never overwrites. Returns ``{ok, path|message}``."""
        document = entry.document
        if not document.subtitles or document.translated_count() == 0:
            return {"ok": False, "skipped": True, "message": f"自动导出未提交（没有有效译文）：{entry.title}"}
        if document.untranslated_ids():
            return {"ok": False, "skipped": True,
                    "message": f"自动导出未提交（仍有 {len(document.untranslated_ids())} 条空文本/未译）：{entry.title}"}
        if document.diagnostics:
            return {"ok": False, "skipped": True,
                    "message": f"自动导出未提交（源 SRT 有 {len(document.diagnostics)} 处结构问题，需人工确认后手动导出）：{entry.title}"}
        directory = Path(output_dir) if output_dir else Path(entry.path).parent
        if not directory.is_dir():
            return {"ok": False, "message": f"自动导出失败：输出目录不存在（{entry.title}）。"}
        stem = self._stem_for(entry, "translated", translate_filename)
        try:
            if package:
                destination, _moved = self._package(entry, directory, stem, [entry.path])
            else:
                target = directory / f"{stem}.srt"
                if _path_key(target) == _path_key(Path(entry.path)):
                    target = directory / f"{stem}_导出.srt"
                destination = _unique_path(target, set())
                self._write(entry, "translated", destination)
        except Exception as error:
            return {"ok": False, "message": f"自动导出失败：{entry.title}（{type(error).__name__}）。"}
        entry.last_export = {"mode": "translated", "path": str(destination), "automatic": True}
        self._notify(entry, str(destination), "translated")
        return {"ok": True, "path": str(destination), "title": entry.title}

    def _notify(self, entry: WorkspaceDocument, path: str, mode: str) -> None:
        if self._on_exported is not None and mode != "original":
            try:
                self._on_exported(entry, path)
            except Exception:
                pass

    def _write(self, entry: WorkspaceDocument, mode: str, destination: Path) -> None:
        content = self._content(entry, mode)
        temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
        try:
            write_srt(str(temporary), content)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
