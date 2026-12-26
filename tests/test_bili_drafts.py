"""投稿草稿的本地持久化：往返、脏文件容错、原子写。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from media_sink.models import ArchiveMeta, SubtitleTrack, UploadSelection
from subforge_app.bili_drafts import (
    DRAFTS_VERSION,
    BiliDraft,
    BiliDraftStore,
    draft_from_mapping,
    draft_to_mapping,
    new_draft_id,
)


def _draft(draft_id: str = "draft-1") -> BiliDraft:
    return BiliDraft(
        draft_id=draft_id,
        meta=ArchiveMeta(
            title="示例稿件",
            tid=122,
            tags=("标签一", "标签二"),
            copyright=2,
            source="https://example.invalid/video",
            desc="第一行\n\n第三行",
            dynamic="投稿动态",
            cover_path=r"C:\media\cover.png",
            dtime=None,
            open_subtitle=True,
        ),
        selection=UploadSelection(
            video_path=r"C:\media\video.mp4",
            line="AUTO",
            threads=3,
            subtitles=(
                SubtitleTrack(path=r"C:\media\译文_video.srt", lan="zh"),
                SubtitleTrack(path=r"C:\media\video.srt", lan="en"),
            ),
        ),
        updated_at=1_700_000_000.0,
    )


def test_mapping_round_trip_keeps_every_field() -> None:
    draft = _draft()

    restored = draft_from_mapping(json.loads(json.dumps(draft_to_mapping(draft))))

    assert restored == draft
    # 简介里的空行是用户排版的一部分，不能在往返中被 strip 掉。
    assert restored.meta.desc == "第一行\n\n第三行"


def test_mapping_round_trip_survives_a_bare_draft() -> None:
    draft = BiliDraft(
        draft_id="draft-empty",
        meta=ArchiveMeta(title="", tid=0),
        selection=UploadSelection(video_path=""),
    )

    restored = draft_from_mapping(draft_to_mapping(draft))

    assert restored == draft
    assert restored.selection.line is None
    assert restored.selection.threads is None
    assert restored.meta.dtime is None


@pytest.mark.parametrize(
    "record",
    [
        None,
        "不是映射",
        {},
        {"draft_id": ""},
        {"draft_id": 42},
    ],
)
def test_records_without_a_usable_id_are_dropped(record: object) -> None:
    assert draft_from_mapping(record) is None


def test_hostile_field_types_are_coerced_not_raised() -> None:
    restored = draft_from_mapping(
        {
            "draft_id": "draft-1",
            "updated_at": "不是数字",
            "meta": {
                "title": ["列表"],
                "tid": "122",
                "tags": "不是列表",
                "copyright": None,
                "dtime": "以后",
                "open_subtitle": "真",
            },
            "selection": {"subtitles": [{"lan": "zh"}, "不是映射", {"path": "a.srt"}]},
        }
    )

    assert restored is not None
    assert restored.updated_at == 0.0
    assert restored.meta.title == ""
    assert restored.meta.tid == 122
    assert restored.meta.tags == ()
    assert restored.meta.copyright == 2
    assert restored.meta.dtime is None
    assert restored.meta.open_subtitle is True
    # 没有 path 的字幕行没法上传，直接丢掉；lan 为空的留着让用户补。
    assert restored.selection.subtitles == (SubtitleTrack(path="a.srt", lan=""),)


def test_store_round_trips_through_the_file(tmp_path: Path) -> None:
    store = BiliDraftStore(tmp_path / "state" / "bili_drafts.json")
    first, second = _draft("draft-1"), _draft("draft-2")

    store.save_all([first, second])

    assert BiliDraftStore(store.path).load() == (first, second)
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    assert payload["version"] == DRAFTS_VERSION


def test_upsert_replaces_by_id_and_remove_drops_one(tmp_path: Path) -> None:
    store = BiliDraftStore(tmp_path / "bili_drafts.json")
    store.save_all([_draft("draft-1"), _draft("draft-2")])

    renamed = BiliDraft(
        draft_id="draft-1",
        meta=ArchiveMeta(title="改过的标题", tid=122),
        selection=UploadSelection(video_path=""),
    )
    store.upsert(renamed)
    assert {draft.draft_id for draft in store.load()} == {"draft-1", "draft-2"}
    assert store.load()[-1] == renamed

    store.remove("draft-2")
    assert [draft.draft_id for draft in store.load()] == ["draft-1"]


@pytest.mark.parametrize(
    "text",
    ["", "{", "[]", '{"version": 999, "drafts": []}', '{"drafts": "不是列表"}'],
)
def test_a_broken_file_loads_as_no_drafts(tmp_path: Path, text: str) -> None:
    path = tmp_path / "bili_drafts.json"
    path.write_text(text, encoding="utf-8")

    assert BiliDraftStore(path).load() == ()


def test_a_missing_file_loads_as_no_drafts(tmp_path: Path) -> None:
    assert BiliDraftStore(tmp_path / "nope" / "bili_drafts.json").load() == ()


def test_duplicate_ids_in_the_file_keep_only_the_first(tmp_path: Path) -> None:
    path = tmp_path / "bili_drafts.json"
    record = draft_to_mapping(_draft("draft-1"))
    path.write_text(
        json.dumps({"version": DRAFTS_VERSION, "drafts": [record, record]}),
        encoding="utf-8",
    )

    assert len(BiliDraftStore(path).load()) == 1


def test_write_is_atomic_and_leaves_no_temporary_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = BiliDraftStore(tmp_path / "bili_drafts.json")
    store.save_all([_draft("draft-1")])
    replaced: list[tuple[str, str]] = []
    real_replace = os.replace

    def spy(source, destination):
        replaced.append((str(source), str(destination)))
        real_replace(source, destination)

    monkeypatch.setattr("subforge_app.bili_drafts.os.replace", spy)
    store.save_all([_draft("draft-2")])

    assert [Path(destination) for _source, destination in replaced] == [store.path]
    assert [draft.draft_id for draft in store.load()] == ["draft-2"]
    assert list(tmp_path.glob("*.tmp")) == []


def test_an_unwritable_location_is_swallowed_and_leaves_no_temporary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = BiliDraftStore(tmp_path / "bili_drafts.json")
    monkeypatch.setattr(
        "subforge_app.bili_drafts.os.replace",
        lambda *_args: (_ for _ in ()).throw(OSError("只读目录")),
    )

    # 草稿是便利功能，不是正确性依赖：写不进去也不能把投稿页带崩。
    store.save_all([_draft("draft-1")])

    assert store.load() == ()
    assert list(tmp_path.glob("*.tmp")) == []


# --------------------------------------------------------------------- B-04/B-08


@pytest.mark.parametrize(
    "text",
    [
        '{"version": 1, "drafts": [{"draft_id": "dr',  # 截断
        "{不是 JSON}",
        json.dumps({"version": 2, "drafts": []}),  # 读不懂的版本
    ],
)
def test_an_unreadable_file_is_backed_up_instead_of_being_read_as_empty(
    tmp_path: Path, text: str
) -> None:
    """B-04：读不懂 != 空。当作空会被下一次整体重写抹掉，草稿是不可再生数据。"""
    path = tmp_path / "bili_drafts.json"
    path.write_text(text, encoding="utf-8")
    store = BiliDraftStore(path)

    outcome = store.load_detailed()

    assert outcome.drafts == ()
    assert outcome.degraded is True
    backup = Path(outcome.backup_path)
    assert backup.exists() and backup.name.startswith("bili_drafts.corrupt-")
    assert backup.read_text(encoding="utf-8") == text, "原始字节必须原样保留"
    assert not path.exists(), "损坏的文件已被挪走，下一次保存不会覆盖它"


def test_upsert_after_corruption_keeps_the_backup_and_writes_a_fresh_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "bili_drafts.json"
    path.write_text("{坏掉了", encoding="utf-8")
    store = BiliDraftStore(path)

    assert store.upsert(_draft("draft-2")) is True

    assert [draft.draft_id for draft in store.load()] == ["draft-2"]
    assert len(list(tmp_path.glob("bili_drafts.corrupt-*.json"))) == 1


def test_a_file_that_cannot_be_read_is_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读取抛 OSError（Windows 上多半是文件被占用）时不能整体重写覆盖它。

    这种失败不代表文件坏了：磁盘上的字节大概率完好，只是这一次读不到。
    `_read_payload` 因此不敢重命名它（degraded 但没有 backup），于是旧实现的下
    一次保存会直接 os.replace 盖掉一份完整的草稿——B-04 要防的数据丢失换了个
    形式又发生了一次。正确行为是拒绝保存并把失败报给调用方。
    """
    path = tmp_path / "bili_drafts.json"
    store = BiliDraftStore(path)
    store.save_all([_draft("draft-1"), _draft("draft-2")])
    original = path.read_text(encoding="utf-8")

    def _busy(*_args, **_kwargs):
        raise PermissionError("另一个进程正在使用此文件")

    monkeypatch.setattr(Path, "read_text", _busy)

    assert store.save_all([_draft("draft-3")]) is False
    assert store.upsert(_draft("draft-3")) is False
    assert store.remove("draft-1") is False

    monkeypatch.undo()
    assert path.read_text(encoding="utf-8") == original, "原文件必须原封不动"
    assert [draft.draft_id for draft in store.load()] == ["draft-1", "draft-2"]
    assert list(tmp_path.glob("*.tmp")) == [], "拒绝保存不能留下临时文件"


def test_a_missing_file_is_not_reported_as_degraded(tmp_path: Path) -> None:
    outcome = BiliDraftStore(tmp_path / "nope" / "bili_drafts.json").load_detailed()

    assert (outcome.drafts, outcome.degraded, outcome.backup_path) == ((), False, "")


def test_a_readable_file_is_not_reported_as_degraded(tmp_path: Path) -> None:
    store = BiliDraftStore(tmp_path / "bili_drafts.json")
    store.save_all([_draft("draft-1")])

    outcome = store.load_detailed()

    assert outcome.degraded is False and outcome.backup_path == ""
    assert [draft.draft_id for draft in outcome.drafts] == ["draft-1"]


def test_write_failure_is_reported_to_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B-08：写不进去不能崩，但也不能一声不吭。"""
    store = BiliDraftStore(tmp_path / "bili_drafts.json")
    monkeypatch.setattr(
        "subforge_app.bili_drafts.os.replace",
        lambda *_args: (_ for _ in ()).throw(OSError("只读目标")),
    )

    assert store.save_all([_draft("draft-1")]) is False
    assert store.upsert(_draft("draft-1")) is False
    assert store.remove("draft-1") is False


def test_a_successful_write_reports_success_and_fsyncs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = BiliDraftStore(tmp_path / "bili_drafts.json")
    synced: list[int] = []
    real_fsync = os.fsync
    monkeypatch.setattr(
        "subforge_app.bili_drafts.os.fsync",
        lambda fd: (synced.append(fd), real_fsync(fd))[1],
    )

    assert store.save_all([_draft("draft-1")]) is True
    assert synced, "断电留下的截断文件等于一次全量删除，写完要 fsync"


def test_a_read_only_target_file_is_still_replaced(tmp_path: Path) -> None:
    """与 user_settings 对齐：Windows 上 os.replace 到只读目标会抛 PermissionError。"""
    import stat

    store = BiliDraftStore(tmp_path / "bili_drafts.json")
    store.save_all([_draft("draft-1")])
    mode = store.path.stat().st_mode
    os.chmod(store.path, mode & ~stat.S_IWRITE)
    try:
        assert store.save_all([_draft("draft-2")]) is True
        assert [draft.draft_id for draft in store.load()] == ["draft-2"]
    finally:
        os.chmod(store.path, mode)


def test_new_draft_ids_are_unique() -> None:
    assert len({new_draft_id() for _ in range(64)}) == 64
