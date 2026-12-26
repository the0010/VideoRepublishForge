"""Exact source/export handoff and visible subtitle results; no network, threads or user files."""

from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from gui.bili_upload_queue import UploadTask, UploadTaskState
from media_sink.models import ArchiveMeta, SubtitleTrack, UploadResult, UploadSelection
from subforge_app.application.production import ProductionApplicationService
from subforge_app.application.submission_domain import SubmissionDomain
from subforge_app.application.tasks import TaskRegistry
from subforge_app.application.translation_domain import TranslationDomain
from subforge_app.application.workspace import DocumentWorkspace
from tests.frontend_bridge.test_submission_parity_host import make_domain


SRT = "1\n00:00:01,000 --> 00:00:02,000\nSource text.\n"


def subtitle(tmp_path, name):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SRT, encoding="utf-8")
    return str(path)


def handoff_domain(tmp_path):
    domain, _ = make_domain()
    domain._spawn = lambda name, work: work()
    video = tmp_path / "movie.mp4"
    video.write_bytes(b"synthetic video")
    reply = domain.add_videos({"paths": [str(video)]})
    entry = domain._entries[reply["entry_id"]]
    return domain, entry


@pytest.mark.parametrize("package", [False, True])
def test_export_hands_off_source_created_after_initial_scan_including_relocated_paths(tmp_path, package):
    domain, entry = handoff_domain(tmp_path)
    stale_token = entry.media_scan
    domain.tick()  # The video arrives before transcription has produced a subtitle.
    assert entry.subtitles == []
    source = subtitle(tmp_path, "transcript/original.en-US.srt")
    workspace = DocumentWorkspace()
    doc_id = workspace.import_files({"paths": [source]})["imported"][0]["document_id"]
    doc = workspace.get(doc_id)
    doc.document.translations[1] = "译文"
    doc.video_link = {"state": "linked", "video_path": entry.video_path}
    host = ProductionApplicationService.__new__(ProductionApplicationService)
    host.submission = domain

    def package_export(task):
        target = tmp_path / "package"
        target.mkdir()
        moved = {}
        for path in (Path(source), Path(entry.video_path)):
            destination = target / path.name
            path.replace(destination)
            moved[str(path)] = str(destination)
        output = target / "translated.srt"
        output.write_text(SRT.replace("Source text.", "译文"), encoding="utf-8")
        return output, moved

    translation = TranslationDomain(
        workspace=workspace, settings_values=domain._settings.values, api_config=lambda: None,
        tasks=TaskRegistry(), decisions=domain._decisions, accepts_tasks=lambda: True,
        on_exported=host._subtitle_exported, on_relocated=host._media_relocated,
        package_exporter=package_export,
    )
    result = translation.exporter.export_automatic(doc, output_dir=str(tmp_path), package=package, translate_filename=False)
    assert result["ok"]
    assert entry.subtitles == [
        {"path": result["path"], "lan": "zh", "source": "translation_export"},
        {"path": doc.path, "lan": "en", "source": "translation_source"},
    ]
    assert "源字幕" in entry.media_note
    assert Path(doc.path).is_file()
    if package:
        assert not Path(source).exists() and Path(entry.video_path).parent.name == "package"
    domain._apply_event(("media", entry.entry_id, stale_token, SimpleNamespace(subtitles=()), None))
    assert len(domain.entry({"entry_id": entry.entry_id})["subtitles"]) == 2
    restored = SubmissionDomain._entry_from_record(SubmissionDomain._entry_record(entry))
    assert restored.subtitles == entry.subtitles


@pytest.mark.parametrize("manual_language", ["zh", "en"])
def test_export_preserves_each_manual_choice_while_filling_the_other_language(tmp_path, manual_language):
    domain, entry = handoff_domain(tmp_path)
    manual = {"path": subtitle(tmp_path, "manual.srt"), "lan": manual_language}
    entry.subtitles = [dict(manual)]
    source, translated = subtitle(tmp_path, "source.srt"), subtitle(tmp_path, "translation.srt")
    domain.subtitle_exported(entry.video_path, translated, source_path=source)
    assert len(entry.subtitles) == 2 and entry.subtitles[0] == manual
    other = next(t for t in entry.subtitles if t["lan"] != manual_language)
    assert other["path"] == (source if manual_language == "zh" else translated)


def test_source_attachment_can_be_updated_after_session_restore(tmp_path):
    domain, entry = handoff_domain(tmp_path)
    translated = subtitle(tmp_path, "translated.srt")
    domain.subtitle_exported(entry.video_path, translated, source_path=subtitle(tmp_path, "first.srt"))
    restored = SubmissionDomain._entry_from_record(SubmissionDomain._entry_record(entry))
    domain._entries[entry.entry_id] = restored
    replacement = subtitle(tmp_path, "corrected.srt")
    domain.subtitle_exported(restored.video_path, translated, source_path=replacement)
    assert next(t["path"] for t in restored.subtitles if t["lan"] == "en") == replacement
    assert len(restored.subtitles) == 2


def test_session_drops_unknown_source_metadata_without_losing_the_entry():
    record = {"entry_id": "entry-12345", "subtitles": [{"path": "subtitle.srt", "lan": "en", "source": []}]}
    restored = SubmissionDomain._entry_from_record(record)
    assert restored is not None and restored.subtitles == [{"path": "subtitle.srt", "lan": "en"}]


@pytest.mark.parametrize("invalid", ["missing.srt", "empty.srt", "wrong.txt"])
def test_export_never_attaches_unusable_source_files(tmp_path, invalid):
    domain, entry = handoff_domain(tmp_path)
    source = tmp_path / invalid
    if invalid != "missing.srt":
        source.write_text("" if invalid == "empty.srt" else SRT, encoding="utf-8")
    domain.subtitle_exported(entry.video_path, subtitle(tmp_path, "translated.srt"), source_path=str(source))
    assert [track["lan"] for track in entry.subtitles] == ["zh"]


def test_same_language_or_same_file_is_never_attached_twice(tmp_path):
    domain, entry = handoff_domain(tmp_path)
    source = subtitle(tmp_path, "source.srt")
    domain.subtitle_exported(entry.video_path, source, source_path=source)
    assert len(entry.subtitles) == 1
    entry.subtitles.clear()
    domain._languages = lambda: ("English", "English")
    domain.subtitle_exported(entry.video_path, subtitle(tmp_path, "translated.srt"), source_path=source)
    assert len(entry.subtitles) == 1 and entry.subtitles[0]["source"] == "translation_export"


def test_unsupported_source_language_is_not_guessed_and_known_source_survives_unknown_target(tmp_path):
    domain, entry = handoff_domain(tmp_path)
    source, translated = subtitle(tmp_path, "source.srt"), subtitle(tmp_path, "translated.srt")
    domain._languages = lambda: ("French", "Simplified Chinese")
    domain.subtitle_exported(entry.video_path, translated, source_path=source)
    assert [t["lan"] for t in entry.subtitles] == ["zh"]
    entry.subtitles.clear()
    domain._languages = lambda: ("English", "French")
    domain.subtitle_exported(entry.video_path, translated, source_path=source)
    assert [t["lan"] for t in entry.subtitles] == ["en"]


@pytest.mark.parametrize("selected,attached,warnings", [(0, 0, ()), (2, 2, ()), (2, 1, ("en 失败",)),
                                                       (2, 0, ("转码超时",)), (2, 2, ("第二个分P失败",)),
                                                       (2, 1, ("失败",) * 12)])
def test_completed_task_reports_selected_count_and_full_warning_count(tmp_path, selected, attached, warnings):
    domain, _ = make_domain()
    tracks = tuple(SubtitleTrack(path=str(tmp_path / f"{lan}.srt"), lan=lan) for lan in ("zh", "en")[:selected])
    task = UploadTask("task-subtitles", ArchiveMeta(title="标题", tid=24),
                      UploadSelection(video_path=str(tmp_path / "video.mp4"), subtitles=tracks), None,
                      final_state=UploadTaskState.COMPLETED,
                      result=UploadResult("BV1test", 1, True, subtitles_attached=attached, subtitle_warnings=warnings))
    domain.queue.items.append(task)
    view = domain.state()["tasks"][0]
    assert view["state_label"] == "已投稿" and view["archive_url"]
    assert view["subtitles_selected"] == selected and view["subtitles_attached"] == attached
    assert view["subtitle_warning_count"] == len(warnings)
    assert len(view["warnings"]) == min(10, len(warnings))
    assert not view["can_resubmit"]  # A subtitle failure never invites uploading the published video again.


def test_subtitle_status_is_bound_directly_in_the_visible_task_row():
    root = Path(__file__).resolve().parents[2] / "frontend/winui/VideoRepublishForge.Frontend"
    xaml = ET.parse(root / "Pages/SubmissionPage.xaml").getroot()
    ns = {"xaml": "http://schemas.microsoft.com/winfx/2006/xaml/presentation"}
    key = "{http://schemas.microsoft.com/winfx/2006/xaml}Key"
    template = next(t for t in xaml.findall(".//xaml:DataTemplate", ns) if t.get(key) == "TaskTemplate")
    badge = next(t for t in template.iter() if "SubtitleStatus.Text" in t.get("Text", ""))
    assert badge.tag.endswith("StatusBadge")
    assert badge.get("Visibility") == "{x:Bind ShowSubtitleStatus, Mode=OneWay}"
    assert badge.get("Kind") == "{x:Bind SubtitleStatus.Kind, Mode=OneWay}"
