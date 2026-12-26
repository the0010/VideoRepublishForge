"""In-host hand-offs between domains (speech/online -> translation, online -> speech).

The domains never call each other's page code: they talk through these small objects, which
the production service wires up. Every hand-off happens inside the host, so it works whether
or not the destination page was ever created in the front end.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any

from subforge_app.frontend_bridge.protocol import ProtocolError

logger = logging.getLogger(__name__)

#: Severities a front end may be told about (the global notice stack colours and times them accordingly).
NOTICE_SEVERITIES = ("info", "success", "warning", "error")


def notice_fields(*, event: str, key: str, imported: bool, page: str, cost: bool = False,
                  severity: str | None = None) -> dict[str, Any]:
    """The fields every hand-off notice carries besides its message (C-H06).

    ``severity`` defaults to ``success`` when the hand-off worked and ``warning`` when it did not; ``page`` names where
    the user should look (``translation``, ``speech``, ``online``); ``id`` is the de-duplication key, one per event kind
    and object, so a repeated hand-off of the same object updates the notice instead of stacking another; ``cost`` is
    true when the hand-off started an automatic translation, which uses the translation API. Front ends fall back to the
    old behaviour when any of them is missing, so older clients keep working.
    """
    chosen = severity if severity in NOTICE_SEVERITIES else ("success" if imported else "warning")
    return {"severity": chosen, "page": page, "id": f"{event}:{key}", "cost": bool(cost)}


_TIME = re.compile(r"(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})")


def _seconds(value: str) -> float:
    match = _TIME.fullmatch(str(value).strip())
    if match is None:
        raise ValueError(f"字幕时间格式无效：{value!r}")
    hours, minutes, seconds, millis = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + int(millis.ljust(3, "0")) / 1000


class TranslationHandoff:
    """Opens a subtitle in the translation workspace and optionally starts translating it."""

    def __init__(self, translation_getter: Callable[[], Any]) -> None:
        self._translation = translation_getter

    def preview_source(self) -> dict[str, Any]:
        """The active document's original text and cues for a speech alignment (S10).

        Same shape as the Qt page's preview snapshot: ``{text, source_cues, text_path}``. Raises
        ``ValueError`` with a user-facing reason when there is nothing to take.
        """
        from subforge_app.speech.contracts import SourceCue

        translation = self._translation()
        workspace = getattr(translation, "workspace", None)
        document_id = getattr(workspace, "active_document_id", None)
        if workspace is None or not document_id:
            raise ValueError("当前没有打开字幕预览")
        try:
            entry = workspace.get(document_id)
        except ProtocolError:
            raise ValueError("当前没有打开字幕预览") from None
        cues = tuple(SourceCue(str(item.id), str(item.text), _seconds(item.start), _seconds(item.end))
                     for item in entry.document.subtitles)
        if not cues:
            raise ValueError("当前预览没有字幕原文")
        return {"text": "\n".join(cue.text for cue in cues), "source_cues": cues, "text_path": str(entry.path or "")}

    def import_subtitle(self, path: str, *, start: bool = False) -> dict[str, Any]:
        """Return ``{imported, document_id, started, message}``; never raises."""
        translation = self._translation()
        if translation is None:
            return {"imported": False, "started": False, "document_id": None,
                    "message": "翻译工作台不可用。"}
        try:
            result = translation.import_files({"paths": [path]})
        except ProtocolError as error:
            return {"imported": False, "started": False, "document_id": None, "message": error.message}
        except Exception:
            logger.exception("字幕交接失败")
            return {"imported": False, "started": False, "document_id": None, "message": "导入翻译工作台失败。"}
        document_id = result.get("active_document_id")
        skipped = [item for item in result.get("skipped", []) if item.get("code") != "already_open"]
        if not result.get("imported") and skipped:
            return {"imported": False, "started": False, "document_id": None,
                    "message": f"未导入翻译工作台：{skipped[0].get('message', '')}"}
        outcome = {"imported": True, "started": False, "document_id": document_id,
                   "message": "字幕已导入翻译工作台。"}
        if start and document_id:
            try:
                translation.start({"scope": "current", "mode": "continue", "document_id": document_id})
                outcome["started"] = True
                outcome["message"] = "字幕已导入翻译工作台并开始翻译。"
            except ProtocolError as error:
                outcome["message"] = f"字幕已导入翻译工作台，但未自动开始翻译：{error.message}"
                if error.code == "task_running" and hasattr(translation, "append_to_running"):
                    # A run is already active: join it as a live input (Qt's continuous producer hand-off, T08).
                    try:
                        added = translation.append_to_running(document_id)
                        if added.get("added"):
                            outcome["started"] = True
                            outcome["message"] = "字幕已导入翻译工作台，并追加到正在运行的翻译任务。"
                        else:
                            reason = (added.get("skipped") or [{}])[0].get("reason", "")
                            outcome["message"] = ("字幕已导入翻译工作台；该文件已在当前翻译任务中。"
                                                  if reason == "already_in_run" else outcome["message"])
                    except ProtocolError as append_error:
                        outcome["message"] = (f"字幕已导入翻译工作台，但无法追加到正在运行的翻译任务："
                                              f"{append_error.message}")
            except Exception:
                logger.exception("自动开始翻译失败")
                outcome["message"] = "字幕已导入翻译工作台，但自动开始翻译失败。"
        return outcome


class SpeechHandoff:
    """Adds downloaded media to the speech queue (optionally starting the run)."""

    def __init__(self, speech_getter: Callable[[], Any]) -> None:
        self._speech = speech_getter

    def queue_media(self, path: str, *, start: bool = False) -> dict[str, Any]:
        speech = self._speech()
        if speech is None:
            return {"queued": False, "started": False, "message": "语音转字幕不可用。"}
        return speech.enqueue_external(path, start=start)

    def align_online_subtitle(self, media_path: str, subtitle_path: str) -> dict[str, Any]:
        """O07: let Qwen regenerate the timing of a downloaded online subtitle (the original is the fallback)."""
        speech = self._speech()
        if speech is None:
            return {"started": False, "message": "语音转字幕不可用。"}
        return speech.align_online_subtitle(media_path, subtitle_path)


class SubmissionHandoff:
    """Records a downloaded video (and its source metadata) as a submission candidate."""

    def __init__(self, submission_getter: Callable[[], Any]) -> None:
        self._submission = submission_getter

    def register_media(self, path: str, *, url: str = "", title: str = "", uploader: str = "",
                       description: str = "") -> dict[str, Any]:
        submission = self._submission()
        if submission is None:
            return {"registered": False, "message": "视频投稿不可用。"}
        return submission.register_media({"path": path, "url": url, "title": title,
                                          "uploader": uploader, "description": description})
