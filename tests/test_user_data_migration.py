"""把根目录下的用户数据搬进 ``local_data/`` 的一次性迁移。

这些用例全部跑在 ``tmp_path`` 下的假项目根里：``relocate_root_user_data`` 的三个目录参数都显式
传入，绝不碰真实项目根。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from subforge_app.user_data_migration import (
    RELOCATED_BILI_UPLOAD_FILES,
    RELOCATED_CONFIG_FILES,
    relocate_root_user_data,
)


@pytest.fixture
def app_root(tmp_path: Path) -> Path:
    """一个空的假项目根。

    不能直接用 `tmp_path`：`tests/conftest.py` 的 `isolated_persistent_storage`
    已经在那里摆好了 `api_config.json`、`ui_settings.json`、`terms.json` 和
    `legacy_json/`（它把产品代码的真实路径重定向到那里），本模块要测的恰好是这几个
    名字，同一个目录会让「什么都没有」的用例一开局就有四份东西可搬。
    """

    root = tmp_path / "app"
    root.mkdir()
    return root


def relocate(root: Path):
    return relocate_root_user_data(
        app_root=root,
        config_dir=root / "local_data" / "config",
        legacy_json_dir=root / "local_data" / "legacy_json",
        bili_upload_dir=root / "local_data" / "bili_upload",
    )


def test_root_config_files_are_moved_into_local_data(app_root):
    for name in RELOCATED_CONFIG_FILES:
        (app_root / name).write_text(name, encoding="utf-8")

    report = relocate(app_root)

    assert report.changed is True
    assert [item.action for item in report.items] == ["moved"] * len(
        RELOCATED_CONFIG_FILES
    )
    for name in RELOCATED_CONFIG_FILES:
        assert not (app_root / name).exists()
        moved = app_root / "local_data" / "config" / name
        assert moved.read_text(encoding="utf-8") == name


def test_legacy_json_directory_is_moved_whole(app_root):
    legacy = app_root / "legacy_json"
    (legacy / "archive").mkdir(parents=True)
    (legacy / "glossary.json").write_text("{}", encoding="utf-8")
    (legacy / "archive" / "old.json").write_text("[]", encoding="utf-8")

    relocate(app_root)

    assert not legacy.exists()
    moved = app_root / "local_data" / "legacy_json"
    assert moved.joinpath("glossary.json").read_text(encoding="utf-8") == "{}"
    assert moved.joinpath("archive", "old.json").read_text(encoding="utf-8") == "[]"


def test_an_existing_destination_is_never_overwritten(app_root):
    """新位置已经有一份时旧文件原样保留——用户数据只有这一份，不赌哪份更新。"""

    (app_root / "terms.json").write_text("old", encoding="utf-8")
    destination = app_root / "local_data" / "config" / "terms.json"
    destination.parent.mkdir(parents=True)
    destination.write_text("current", encoding="utf-8")

    report = relocate(app_root)

    entry = next(item for item in report.items if item.source.name == "terms.json")
    assert entry.action == "skipped"
    assert report.changed is False
    assert destination.read_text(encoding="utf-8") == "current"
    assert (app_root / "terms.json").read_text(encoding="utf-8") == "old"


def test_settings_snapshot_backups_travel_with_the_snapshot(app_root):
    """``ui_settings.before_*`` 同样含用户设置，留在根目录就是没人认领的孤儿。"""

    backup = app_root / "ui_settings.before_20260824T101500Z.json"
    backup.write_text("backup", encoding="utf-8")

    relocate(app_root)

    assert not backup.exists()
    moved = app_root / "local_data" / "config" / backup.name
    assert moved.read_text(encoding="utf-8") == "backup"


def test_nothing_to_relocate_is_a_no_op(app_root):
    report = relocate(app_root)

    assert report.items == ()
    assert report.changed is False
    assert not (app_root / "local_data").exists()


# ---------------------------------------------------------------------------
# N-13：B 站凭据与草稿搬离项目根 state/
# ---------------------------------------------------------------------------
def _old_bili_upload(root: Path) -> Path:
    directory = root / "state" / "bili_upload"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def test_bili_credentials_and_drafts_are_moved_out_of_the_state_root(app_root):
    """N-13：明文 Cookie 和未发布草稿必须搬进 local_data/，旧副本不留。"""

    old = _old_bili_upload(app_root)
    for name in RELOCATED_BILI_UPLOAD_FILES:
        (old / name).write_text(name, encoding="utf-8")

    report = relocate(app_root)

    assert report.changed is True
    for name in RELOCATED_BILI_UPLOAD_FILES:
        assert not (old / name).exists(), "旧副本必须清掉，否则等于没搬"
        moved = app_root / "local_data" / "bili_upload" / name
        assert moved.read_text(encoding="utf-8") == name
    # 搬空之后旧的第三个落盘根整个消失。
    assert not (app_root / "state").exists()


def test_unknown_files_in_the_state_root_are_left_alone(app_root):
    """只搬清单声明的已知文件；别的子系统写在 state/ 里的东西原样留下。"""

    old = _old_bili_upload(app_root)
    (old / "credential.json").write_text("cookie", encoding="utf-8")
    stranger = old / "resume-checkpoint.dat"
    stranger.write_text("not mine", encoding="utf-8")
    other = app_root / "state" / ".cookie-validation.txt"
    other.write_text("not mine either", encoding="utf-8")

    relocate(app_root)

    assert stranger.read_text(encoding="utf-8") == "not mine"
    assert other.read_text(encoding="utf-8") == "not mine either"
    # 目录还非空，不能删。
    assert old.exists()


def test_corrupt_draft_backups_travel_with_the_drafts(app_root):
    """``bili_drafts.corrupt-*`` 同样含未发布正文，留在旧根就是泄露。"""

    old = _old_bili_upload(app_root)
    backup = old / "bili_drafts.corrupt-20260825-101500.json"
    backup.write_text("draft text", encoding="utf-8")

    relocate(app_root)

    assert not backup.exists()
    moved = app_root / "local_data" / "bili_upload" / backup.name
    assert moved.read_text(encoding="utf-8") == "draft text"


def test_an_existing_bili_upload_destination_is_never_overwritten(app_root):
    old = _old_bili_upload(app_root)
    (old / "credential.json").write_text("old", encoding="utf-8")
    destination = app_root / "local_data" / "bili_upload" / "credential.json"
    destination.parent.mkdir(parents=True)
    destination.write_text("current", encoding="utf-8")

    report = relocate(app_root)

    entry = next(
        item for item in report.items if item.source.name == "credential.json"
    )
    assert entry.action == "skipped"
    assert destination.read_text(encoding="utf-8") == "current"
    assert (old / "credential.json").read_text(encoding="utf-8") == "old"
