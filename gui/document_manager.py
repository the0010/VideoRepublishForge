from __future__ import annotations

import logging
from collections import OrderedDict
from pathlib import Path
from typing import Dict, List, Optional, Set

from core.subtitles.model import SubtitleDocument
from subforge_app.performance_trace import traced
from subforge_app.srt_parser import SrtParseError

logger = logging.getLogger(__name__)


class DocumentManager:
    """统一管理所有已导入字幕文档的状态。

    把原先 main_window 中分散的批量文件路径列表、_batch_results 快照、
    当前活动文件、手工同步逻辑统一到一个模型里。
    """

    def __init__(self):
        self._documents: "OrderedDict[str, SubtitleDocument]" = OrderedDict()
        self._errors: Dict[str, str] = {}
        self._active_path: Optional[str] = None
        # Monotonic import generations distinguish delete + re-import of the
        # same path. Translation tasks freeze this value and reject old events.
        self._revisions: Dict[str, int] = {}
        self._revision_sequence = 0
        self._document_ids_by_path: Dict[str, str] = {}
        self._paths_by_document_id: Dict[str, str] = {}

    def canonical_path(self, path: str) -> Optional[str]:
        """把任意写法的路径映射回本管理器的 key。

        ``import_paths`` 用 ``Path.resolve()`` 做 key，但 ``QFileDialog`` 在
        Windows 上返回正斜杠路径；直接拿对话框给的字符串来 ``get()`` 会查不到，
        文档看上去就像"没导入"。这里按解析后的路径 + 大小写不敏感回退。
        """
        if not path:
            return None
        if path in self._documents:
            return path
        try:
            resolved = str(Path(path).resolve())
        except OSError:
            resolved = str(Path(path))
        if resolved in self._documents:
            return resolved
        lowered = resolved.lower()
        for key in self._documents:
            if key.lower() == lowered:
                return key
        return None

    @traced("documents.import")
    def import_paths(self, paths: List[str]) -> List[str]:
        """导入文件或文件夹，返回实际新增的文件路径列表。"""
        added: List[str] = []
        existing_lower = {p.lower() for p in self._documents.keys()}

        candidates: List[str] = []
        for path in paths:
            p = Path(path)
            if not p.exists():
                continue
            if p.is_file() and p.suffix.lower() == ".srt":
                candidates.append(str(p.resolve()))
            elif p.is_dir():
                for srt in sorted(p.glob("*.srt")):
                    candidates.append(str(srt.resolve()))

        for candidate in candidates:
            key = candidate.lower()
            if key in existing_lower:
                continue
            existing_lower.add(key)
            try:
                doc = SubtitleDocument.load(candidate)
            except SrtParseError as e:
                # 宽松兜底：让用户仍能看到可读的行，但记下 diagnostics 与错误，
                # 未经确认不得导出（否则丢掉的 cue 会永久消失）。
                logger.warning("SRT 结构异常: %s - %s", candidate, e)
                doc = SubtitleDocument.load(candidate, strict=False)
                self._errors[candidate] = str(e)
            except Exception as e:
                logger.warning("解析失败: %s - %s", candidate, e)
                doc = SubtitleDocument(path=candidate)
                self._errors[candidate] = str(e)
            self._documents[candidate] = doc
            self._revision_sequence += 1
            self._revisions[candidate] = self._revision_sequence
            added.append(candidate)

        if added:
            logger.info("已导入 %s 个 SRT 文件", len(added))
        return added

    def paths(self) -> List[str]:
        return list(self._documents.keys())

    def get(self, path: str) -> Optional[SubtitleDocument]:
        key = self.canonical_path(path)
        return self._documents.get(key) if key else None

    def get_active(self) -> Optional[SubtitleDocument]:
        if not self._active_path:
            return None
        return self._documents.get(self._active_path)

    def set_active(self, path: str) -> Optional[SubtitleDocument]:
        key = self.canonical_path(path)
        if key is None:
            return None
        self._active_path = key
        return self._documents[key]

    def replace(self, path: str, doc: SubtitleDocument) -> None:
        """用新的 SubtitleDocument 替换已有项（用于批量翻译完成后回写结果）。

        写侧必须和读侧（``get`` / ``revision`` / ``touch``）用同一套 key 归一化：
        否则同一个路径字符串在读侧经 ``canonical_path`` 回退命中、在写侧却是纯
        字典操作而静默 no-op，翻译结果看上去写回了、实际没进管理器。
        """
        key = self.canonical_path(path)
        if key is not None:
            self._documents[key] = doc

    def relocate_paths(self, moved_paths: Dict[str, str]) -> Dict[str, str]:
        """Apply filesystem moves while preserving queue order and active selection."""
        applicable = {
            old_path: new_path
            for old_path, new_path in moved_paths.items()
            if old_path in self._documents and old_path != new_path
        }
        if not applicable:
            return {}

        documents: "OrderedDict[str, SubtitleDocument]" = OrderedDict()
        errors: Dict[str, str] = {}
        for path, document in self._documents.items():
            new_path = applicable.get(path, path)
            document.path = new_path
            documents[new_path] = document
            if path in self._errors:
                errors[new_path] = self._errors[path]

        self._documents = documents
        self._errors = errors
        self._revisions = {
            applicable.get(path, path): revision
            for path, revision in self._revisions.items()
            if path in documents or path in applicable
        }
        self._document_ids_by_path = {
            applicable.get(path, path): document_id
            for path, document_id in self._document_ids_by_path.items()
            if path in documents or path in applicable
        }
        self._paths_by_document_id = {
            document_id: path
            for path, document_id in self._document_ids_by_path.items()
        }
        if self._active_path in applicable:
            self._active_path = applicable[self._active_path]
        return applicable

    @property
    def active_path(self) -> Optional[str]:
        return self._active_path

    def remove_paths(self, paths: Set[str]) -> None:
        for path in paths:
            key = self.canonical_path(path) or path
            self._documents.pop(key, None)
            self._errors.pop(key, None)
            self._revisions.pop(key, None)
            document_id = self._document_ids_by_path.pop(key, None)
            if document_id is not None:
                self._paths_by_document_id.pop(document_id, None)
            if self._active_path == key:
                self._active_path = None

    def clear(self) -> None:
        self._documents.clear()
        self._errors.clear()
        self._revisions.clear()
        self._document_ids_by_path.clear()
        self._paths_by_document_id.clear()
        self._active_path = None

    def revision(self, path: str) -> Optional[int]:
        key = self.canonical_path(path)
        return self._revisions.get(key) if key else None

    def touch(self, path: str) -> Optional[int]:
        """Invalidate task snapshots after a structural document mutation."""
        key = self.canonical_path(path)
        if key is None:
            return None
        self._revision_sequence += 1
        self._revisions[key] = self._revision_sequence
        return self._revision_sequence

    def restore_document(
        self,
        document: SubtitleDocument,
        *,
        document_id: Optional[str] = None,
    ) -> int:
        """Insert a restored working document with a fresh process revision."""
        if not document.path:
            raise ValueError("restored document must have a source path")
        try:
            key = str(Path(document.path).resolve())
        except OSError:
            key = str(Path(document.path))
        old_document_id = self._document_ids_by_path.get(key)
        if old_document_id and old_document_id != document_id:
            self._paths_by_document_id.pop(old_document_id, None)
        document.path = key
        self._documents[key] = document
        self._errors.pop(key, None)
        self._revision_sequence += 1
        self._revisions[key] = self._revision_sequence
        if document_id:
            self.bind_document_id(key, document_id)
        return self._revision_sequence

    def bind_document_id(self, path: str, document_id: str) -> None:
        """Associate the stable session identity with an imported path."""
        key = self.canonical_path(path)
        if key is None:
            try:
                key = str(Path(path).resolve())
            except OSError:
                key = str(Path(path))
        previous = self._document_ids_by_path.get(key)
        if previous and previous != document_id:
            self._paths_by_document_id.pop(previous, None)
        self._document_ids_by_path[key] = str(document_id)
        self._paths_by_document_id[str(document_id)] = key

    def document_id_for_path(self, path: str) -> Optional[str]:
        key = self.canonical_path(path)
        return self._document_ids_by_path.get(key) if key else None

    def path_for_document_id(self, document_id: str) -> Optional[str]:
        return self._paths_by_document_id.get(str(document_id))

    def revision_for_document_id(self, document_id: str) -> Optional[int]:
        path = self.path_for_document_id(document_id)
        return self._revisions.get(path) if path else None

    # 三个错误槽位共用同一套归一化：只要有一处用裸字符串，set 与 get 就可能落在
    # 两个 key 上，错误信息写进去却读不出来。未导入的路径退回原样，行为不变。
    def set_error(self, path: str, error: str) -> None:
        self._errors[self.canonical_path(path) or path] = error

    def clear_error(self, path: str) -> None:
        self._errors.pop(self.canonical_path(path) or path, None)

    def get_error(self, path: str) -> str:
        return self._errors.get(self.canonical_path(path) or path, "")

    def __len__(self) -> int:
        return len(self._documents)
