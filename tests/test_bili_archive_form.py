from __future__ import annotations

import os

from PyQt5.QtCore import QRect
from PyQt5.QtWidgets import QSizePolicy
from PyQt5.QtWidgets import QSpinBox

from gui.components import bili_archive_form as form_module
from gui.components.bili_archive_form import (
    BiliArchiveForm,
    BiliCategory,
    description_character_count,
)
from media_sink.models import (
    MAX_TAG_COUNT,
    ArchiveMeta,
    UploadSelection,
    UploadSettings,
)
from subforge_app.tag_groups import TagGroup


def _form(qtbot, settings: UploadSettings | None = None) -> BiliArchiveForm:
    form = BiliArchiveForm(settings)
    qtbot.addWidget(form)
    return form


def _valid_form(qtbot, tmp_path) -> BiliArchiveForm:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"video")
    form = _form(qtbot)
    form.set_seed(str(video), "测试标题", "测试简介", "https://example.test/source")
    form.tags_edit.setText("测试")
    return form


def test_stable_object_names_and_manual_tid_defaults(qtbot) -> None:
    form = _form(qtbot)

    assert form.objectName() == "biliArchiveForm"
    assert form.video_path_edit.objectName() == "biliVideoPathEdit"
    assert form.video_browse_button.objectName() == "biliVideoBrowseButton"
    assert form.cover_path_edit.objectName() == "biliCoverPathEdit"
    assert form.cover_browse_button.objectName() == "biliCoverBrowseButton"
    assert form.cover_clear_button.objectName() == "biliCoverClearButton"
    assert form.title_edit.objectName() == "biliTitleEdit"
    assert form.title_count_label.objectName() == "biliTitleCountLabel"
    assert form.parent_category_combo.objectName() == "biliParentCategoryCombo"
    assert form.category_combo.objectName() == "biliCategoryCombo"
    assert form.tid_spin.objectName() == "biliTidSpin"
    assert form.original_radio.objectName() == "biliCopyrightOriginalRadio"
    assert form.reprint_radio.objectName() == "biliCopyrightReprintRadio"
    assert form.source_edit.objectName() == "biliSourceEdit"
    assert form.tags_edit.objectName() == "biliTagsEdit"
    assert form.tag_status_label.objectName() == "biliTagStatusLabel"
    assert form.description_edit.objectName() == "biliDescriptionEdit"
    assert form.description_count_label.objectName() == "biliDescriptionCountLabel"
    assert form.dynamic_edit.objectName() == "biliDynamicEdit"
    assert form.open_subtitle_check.objectName() == "biliOpenSubtitleCheck"
    assert form.validation_label.objectName() == "biliValidationLabel"
    assert isinstance(form.tid_spin, QSpinBox)
    assert form.tid_spin.value() == 122
    assert form.tid_spin.isHidden()
    assert not form.parent_category_combo.isHidden()
    assert not form.category_combo.isHidden()
    assert form.parent_category_combo.currentText() == "知识"
    assert form.category_combo.currentText() == "野生技能协会"
    assert form.archive_meta().tid == 122


def test_browse_buttons_use_wrapped_file_dialog_and_clear_cover(
    qtbot, monkeypatch
) -> None:
    form = _form(qtbot)
    calls: list[tuple[str, str]] = []
    choices = iter(("C:/media/video.mkv", "C:/media/cover.png"))

    def fake_open(_parent, caption, _directory, file_filter):
        calls.append((caption, file_filter))
        return next(choices), file_filter

    monkeypatch.setattr(
        form_module.FileDialog, "getOpenFileName", staticmethod(fake_open)
    )

    form.video_browse_button.click()
    form.cover_browse_button.click()

    assert form.video_path_edit.text() == "C:/media/video.mkv"
    assert form.cover_path_edit.text() == "C:/media/cover.png"
    assert "*.mp4" in calls[0][1]
    assert "*.mkv" in calls[0][1]
    assert "*.jpg" in calls[1][1]
    assert "*.png" in calls[1][1]

    form.cover_clear_button.click()
    assert form.cover_path_edit.text() == ""


def test_title_limit_count_and_tag_normalization(qtbot) -> None:
    form = _form(qtbot)

    form.title_edit.setText("题" * 90)
    form.tags_edit.setText(" 甲,乙，甲, , 丙 ，乙 ")

    assert form.title_edit.text() == "题" * 80
    assert form.title_count_label.text() == "80/80"
    assert form.archive_meta().tags == ("甲", "乙", "丙")
    assert form.tag_status_label.text().startswith("3/12")


def test_description_count_ignores_whitespace_only(qtbot) -> None:
    """空白不算，其余一律算——中英文、标点、emoji 都是一个字符。"""
    form = _form(qtbot)

    form.description_edit.setPlainText("你好 world\n再见\t，")

    assert description_character_count("你好 world\n再见\t，") == 10
    assert form.description_count_label.text() == "10/2000 字符"


def test_description_count_starts_at_zero_and_follows_the_seed(qtbot) -> None:
    form = _form(qtbot)

    assert form.description_count_label.text() == "0/2000 字符"

    form.set_seed("", "标题", "简介文本", "")

    assert form.description_count_label.text() == "4/2000 字符"


def test_seed_applies_explicit_video_form_tags_and_local_tid(qtbot) -> None:
    form = _form(qtbot)
    tid = next(tid for tid, _name in form.recommendation_categories() if tid != 122)

    form.set_seed(
        "C:/video.mp4",
        "标题",
        "简介",
        "",
        submission_tags=("预览甲", "预览乙"),
        tid=tid,
    )

    assert form.archive_meta().tags == ("预览甲", "预览乙")
    assert form.archive_meta().tid == tid


def test_unified_recommendation_candidates_are_optional_until_explicitly_applied(qtbot) -> None:
    form = _form(qtbot)
    tid = next(tid for tid, _name in form.recommendation_categories() if tid != 122)
    form.set_seed(
        "C:/video.mp4", "标题", "简介", "", submission_tags=(), tid=122
    )

    form.set_recommendation_candidates(
        tags=("预览甲", "已有标签", "预览甲"), tid=tid
    )

    assert form.archive_meta().tags == ()
    assert form.archive_meta().tid == 122
    candidates = form.candidate_snapshot()
    assert candidates.tags == ("预览甲", "已有标签")
    assert candidates.category_tid == tid
    assert form.tag_recommendation_apply_button.isEnabled()
    assert form.category_recommendation_apply_button.isEnabled()
    assert not hasattr(form, "video_form_tag_preview_apply_button")
    assert not hasattr(form, "video_form_category_preview_apply_button")

    form.tags_edit.setText("已有标签")
    form.tag_recommendation_apply_button.click()
    assert form.archive_meta().tags == ("已有标签", "预览甲")
    assert form.archive_meta().tid == 122

    form.category_recommendation_apply_button.click()
    assert form.archive_meta().tid == tid
    assert not form.category_recommendation_apply_button.isEnabled()


def test_description_count_warns_past_the_threshold(qtbot) -> None:
    """超过 2000 只提醒不拦截：真正的上限由 B 站说了算。"""
    form = _form(qtbot)

    form.description_edit.setPlainText("字" * 2001)

    assert form.description_count_label.text().startswith("2001/2000")
    assert "超出" in form.description_count_label.text()
    assert form.archive_meta().desc == "字" * 2001


def test_tag_status_reports_over_limit_after_deduplication(qtbot) -> None:
    form = _form(qtbot)
    form.tags_edit.setText(",".join(f"标签{index}" for index in range(13)))

    assert "13/12" in form.tag_status_label.text()
    assert "超出" in form.tag_status_label.text()


def test_recommendation_controls_stay_busy_until_the_request_releases(qtbot) -> None:
    form = _form(qtbot)

    form.set_category_recommendation_state("expired", busy=True)
    form.set_tag_recommendation_state("expired", busy=True)

    assert not form.category_recommendation_button.isEnabled()
    assert not form.tag_recommendation_button.isEnabled()

    form.set_category_recommendation_state("expired", busy=False)
    form.set_tag_recommendation_state("expired", busy=False)

    assert form.category_recommendation_button.isEnabled()
    assert form.tag_recommendation_button.isEnabled()


def test_apply_all_recommended_tags_merges_deduplicates_and_tracks_state(qtbot) -> None:
    form = _form(qtbot)
    form.tags_edit.setText("已有, 重复")
    form.set_tag_recommendations(
        (TagGroup("推荐组", ("组标签", "重复")),),
        ("新标签", "重复", "新标签"),
    )
    assert not form.tag_recommendation_apply_button.isEnabled()

    form.set_tag_recommendation_state("success")
    assert form.tag_recommendation_apply_button.isEnabled()
    form.tag_recommendation_apply_button.click()

    assert form.archive_meta().tags == ("已有", "重复", "组标签", "新标签")
    assert not form.tag_recommendation_apply_button.isEnabled()

    form.tags_edit.setText("已有, 重复")
    assert form.tag_recommendation_apply_button.isEnabled()


def test_apply_all_recommended_tags_works_for_group_only_suggestions(qtbot) -> None:
    form = _form(qtbot)
    form.set_tag_recommendations(
        (TagGroup("推荐组", ("组标签甲", "组标签乙")),), ()
    )
    form.set_tag_recommendation_state("success")

    assert form.tag_recommendation_apply_button.isEnabled()
    form.tag_recommendation_apply_button.click()

    assert form.archive_meta().tags == ("组标签甲", "组标签乙")
    assert not form.tag_recommendation_apply_button.isEnabled()


def test_apply_all_recommended_tags_deduplicates_casefolded_suggestions_and_tracks_state(
    qtbot,
) -> None:
    form = _form(qtbot)
    form.tags_edit.setText("Youtube, MineCraft, DrDonut")
    form.set_tag_recommendations(
        (TagGroup("推荐组", ("minecraft", "DonutSMP", "drdonut")),),
        ("MINECRAFT", "DRDONUT", "donutsmp", "农场"),
    )
    form.set_tag_recommendation_state("success")

    changes: list[object] = []
    form.changed.connect(lambda: changes.append(True))
    form.apply_recommended_tags()
    group_button = form.recommended_tag_group_flow.buttons()[0]

    expected_tags = ("Youtube", "MineCraft", "DrDonut", "DonutSMP", "农场")
    assert form.tags_edit.text() == "Youtube, MineCraft, DrDonut, DonutSMP, 农场"
    assert form.archive_meta().tags == expected_tags
    assert form.tag_status_label.text().startswith("5/12")
    assert group_button.text() == "推荐组（已添加）"
    assert not group_button.isEnabled()
    assert all(
        not button.isEnabled()
        for button in form.recommended_tag_flow.buttons()
    )
    assert not form.tag_recommendation_apply_button.isEnabled()

    emission_count = len(changes)
    form.apply_recommended_tags()
    assert len(changes) == emission_count

    form.tags_edit.setText("Youtube, MineCraft, DonutSMP, 农场")
    assert group_button.text() == "推荐组"
    assert group_button.isEnabled()
    assert next(
        button
        for button in form.recommended_tag_flow.buttons()
        if button.text() == "DRDONUT"
    ).isEnabled()


def test_recommended_group_button_does_not_append_casefolded_duplicate(qtbot) -> None:
    form = _form(qtbot)
    form.tags_edit.setText("MineCraft")
    form.set_tag_recommendations((TagGroup("推荐组", ("minecraft",)),), ())
    form.set_tag_recommendation_state("success")

    group_button = form.recommended_tag_group_flow.buttons()[0]
    assert not group_button.isEnabled()
    assert group_button.text() == "推荐组（已添加）"
    group_button.click()
    form.apply_recommended_tag_group(form.candidate_snapshot().tag_groups[0])

    assert form.tags_edit.text() == "MineCraft"
    assert form.archive_meta().tags == ("MineCraft",)


def test_recommended_single_tag_button_does_not_append_casefolded_duplicate(qtbot) -> None:
    form = _form(qtbot)
    form.tags_edit.setText("MineCraft")
    form.set_tag_recommendations((), ("minecraft",))
    form.set_tag_recommendation_state("success")

    tag_button = form.recommended_tag_flow.buttons()[0]
    assert not tag_button.isEnabled()
    assert tag_button.text() == "minecraft（已添加）"
    tag_button.click()
    form.apply_recommended_tag("minecraft")

    assert form.tags_edit.text() == "MineCraft"
    assert form.archive_meta().tags == ("MineCraft",)


def test_expired_category_suggestion_cannot_select_removed_catalog_entry(qtbot) -> None:
    form = _form(qtbot)
    tid, name = form.recommendation_categories()[0]
    form.set_category_recommendation(tid, name)
    form.set_categories(
        (BiliCategory(1, "新父分区", (BiliCategory(11, "新子分区"),)),)
    )
    form.set_category_recommendation_state("expired", busy=False)
    current_tid = form.archive_meta().tid

    assert form.category_candidate_combo.currentText() == name
    recommendation_label = form.category_recommendation_label.text()
    assert all(
        marker not in recommendation_label for marker in ("修改前", "已修改", "过期")
    )
    assert not form.category_recommendation_apply_button.isEnabled()

    form.apply_recommended_category()

    assert form.archive_meta().tid == current_tid


def test_single_tag_recommendations_are_capped_in_display_order(qtbot) -> None:
    form = _form(qtbot)
    tags = tuple(f"标签{index}" for index in range(MAX_TAG_COUNT + 8))

    form.set_tag_recommendations((), tags)

    assert form._suggested_tags == tags[:MAX_TAG_COUNT]
    assert [button.text() for button in form.recommended_tag_flow.buttons()] == list(
        tags[:MAX_TAG_COUNT]
    )


def test_tag_recommendations_deduplicate_groups_and_single_tags_case_insensitively(
    qtbot,
) -> None:
    form = _form(qtbot)

    form.set_tag_recommendations(
        (
            TagGroup("组", ("MineCraft", "minecraft", "DrDonut")),
            TagGroup("组", ("MineCraft", "minecraft", "DrDonut")),
            TagGroup("组", ("DRDONUT", "MINECRAFT")),
            TagGroup("另一组", ("minecraft", "drdonut")),
        ),
        ("Minecraft", "minecraft", "DRDONUT", "drdonut"),
    )
    form.set_tag_recommendation_state("success")

    assert form.candidate_snapshot().tag_groups == (
        TagGroup("组", ("MineCraft", "DrDonut")),
        TagGroup("另一组", ("minecraft", "drdonut")),
    )
    group_buttons = form.recommended_tag_group_flow.buttons()
    assert [button.text() for button in group_buttons] == ["组", "另一组"]
    assert all(button.isEnabled() for button in group_buttons)
    assert [button.text() for button in form.recommended_tag_flow.buttons()] == [
        "Minecraft",
        "DRDONUT",
    ]


def test_recommendation_flows_wrap_apply_full_values_and_clear_old_buttons(qtbot):
    form = _form(qtbot)
    tags = tuple(
        f"标签{index} EnglishTag{index}" for index in range(12)
    )
    group = TagGroup("推荐组 Group name", (tags[0], tags[1]))
    form.set_tag_recommendations((group,), tags)
    form.set_tag_recommendation_state("success")

    flow = form.recommended_tag_flow
    layout = flow.layout()
    assert layout.hasHeightForWidth()
    assert layout.sizeHint().width() == 0
    narrow_height = layout.heightForWidth(150)
    wide_height = layout.heightForWidth(900)
    assert narrow_height > wide_height

    first_two_width = sum(
        button.sizeHint().width() for button in flow.buttons()[:2]
    ) + 6
    before_applied_height = layout.heightForWidth(first_two_width)
    form.tags_edit.setText(", ".join(tags))
    after_applied_height = layout.heightForWidth(first_two_width)
    assert after_applied_height > before_applied_height
    assert flow.buttons()[0].text() == f"{tags[0]}（已添加）"
    assert flow.buttons()[0].toolTip() == flow.buttons()[0].text()

    for width in (900, 150, 420, 150):
        height = layout.heightForWidth(width)
        layout.setGeometry(QRect(0, 0, width, height))
        buttons = flow.buttons()
        for button in buttons:
            rect = button.geometry()
            assert rect.x() >= 0
            assert rect.x() + rect.width() <= width
        for index, left in enumerate(buttons):
            for right in buttons[index + 1 :]:
                assert not left.geometry().intersects(right.geometry())

    form.tags_edit.clear()
    tag_button = flow.buttons()[0]
    tag_button.click()
    assert form.archive_meta().tags == (tags[0],)
    assert tag_button.text() == f"{tags[0]}（已添加）"

    group_button = form.recommended_tag_group_flow.buttons()[0]
    assert group.name in group_button.toolTip()
    assert ", ".join(group.tags) in group_button.toolTip()
    group_button.click()
    assert form.archive_meta().tags == group.tags
    assert f"{group.name}（已添加）" in group_button.toolTip()
    assert ", ".join(group.tags) in group_button.toolTip()

    long_tag = "UnbrokenEnglishTag" * 36
    form.set_tag_recommendations((), (long_tag,))
    long_button = form.recommended_tag_flow.buttons()[0]
    assert long_button.text() == long_tag
    assert long_button.toolTip() == long_tag
    assert long_button.sizeHint().width() <= 240
    old_buttons = flow.buttons()
    form.set_tag_recommendations((), ())
    assert flow.buttons() == ()
    assert flow.layout().count() == 0
    assert all(button.isHidden() for button in old_buttons)

    minimum_before_long_tag = form.minimumSizeHint().width()
    form.tags_edit.setText(long_tag)
    assert long_tag in form.validation_label.text()
    assert form.validation_label.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored
    assert form.minimumSizeHint().width() == minimum_before_long_tag


def test_tag_status_counts_casefolded_duplicates_only_once_at_the_limit(qtbot) -> None:
    form = _form(qtbot)
    distinct_tags = ("MineCraft", *(f"Tag{index}" for index in range(1, 12)))
    form.tags_edit.setText(",".join((*distinct_tags, "minecraft", "MINECRAFT")))

    assert form.archive_meta().tags == distinct_tags
    assert len(form.archive_meta().tags) == MAX_TAG_COUNT
    assert form.tag_status_label.text().startswith("12/12")
    assert "超出" not in form.tag_status_label.text()


def test_copyright_defaults_and_source_visibility_follow_settings(qtbot) -> None:
    reprint = _form(
        qtbot,
        UploadSettings(default_copyright=2, default_source="已有来源"),
    )

    assert reprint.copyright() == 2
    assert reprint.source_edit.text() == "已有来源"
    assert reprint.source_edit.isEnabled()
    assert not reprint.source_edit.isHidden()
    assert not reprint.source_label.isHidden()

    original = _form(qtbot, UploadSettings(default_copyright=1))

    assert original.copyright() == 1
    assert not original.source_edit.isEnabled()
    assert original.source_edit.isHidden()
    assert original.source_label.isHidden()

    original.set_copyright(2)
    assert original.source_edit.isEnabled()
    assert not original.source_edit.isHidden()
    assert not original.source_label.isHidden()


def test_self_made_archive_drops_hidden_reprint_source(qtbot) -> None:
    form = _form(
        qtbot,
        UploadSettings(default_copyright=2, default_source="https://example.test/source"),
    )

    form.set_copyright(1)

    assert form.source_edit.text() == "https://example.test/source"
    assert form.source_edit.isHidden()
    assert form.archive_meta().source == ""


def test_archive_meta_and_selection_create_normalized_dtos(qtbot, tmp_path) -> None:
    form = _valid_form(qtbot, tmp_path)
    cover = tmp_path / "cover.png"
    cover.write_bytes(b"cover")
    form.title_edit.setText("  测试标题  ")
    form.tags_edit.setText("甲，乙,甲")
    form.cover_path_edit.setText(f"  {cover}  ")
    form.dynamic_edit.setPlainText("投稿动态")
    form.open_subtitle_check.setChecked(True)

    assert form.archive_meta() == ArchiveMeta(
        title="测试标题",
        tid=122,
        tags=("甲", "乙"),
        copyright=2,
        source="https://example.test/source",
        desc="测试简介",
        dynamic="投稿动态",
        cover_path=str(cover),
        open_subtitle=True,
    )
    assert form.selection() == UploadSelection(
        video_path=str(tmp_path / "video.mp4")
    )


def test_validation_accepts_readable_nonempty_video_and_optional_cover(
    qtbot, tmp_path
) -> None:
    form = _valid_form(qtbot, tmp_path)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"cover")
    form.cover_path_edit.setText(str(cover))

    result = form.validation()

    assert result.valid
    assert result.errors == ()
    assert result.warnings == ()
    assert "可以提交" in form.validation_label.text()


def test_validation_combines_metadata_and_detailed_local_file_errors(
    qtbot, tmp_path
) -> None:
    form = _form(qtbot)
    missing_video = tmp_path / "missing.mp4"
    empty_cover = tmp_path / "empty.png"
    empty_cover.touch()
    form.video_path_edit.setText(str(missing_video))
    form.cover_path_edit.setText(str(empty_cover))

    result = form.validation()

    assert not result.valid
    assert any("视频文件不存在" in error for error in result.errors)
    assert any("封面文件为空" in error for error in result.errors)
    assert "稿件标题不能为空。" in result.errors
    assert "转载稿件必须填写转载来源。" in result.errors
    assert "至少需要一个标签。" in result.errors
    assert str(missing_video) in form.validation_label.text()


def test_validation_rejects_directories_and_unreadable_files(
    qtbot, tmp_path, monkeypatch
) -> None:
    form = _valid_form(qtbot, tmp_path)
    cover = tmp_path / "cover.png"
    cover.write_bytes(b"cover")
    form.video_path_edit.setText(str(tmp_path))
    form.cover_path_edit.setText(str(cover))
    real_access = os.access

    def fake_access(path, mode):
        if os.fspath(path) == str(cover):
            return False
        return real_access(path, mode)

    monkeypatch.setattr(form_module.os, "access", fake_access)

    result = form.validation()

    assert any("视频路径不是常规文件" in error for error in result.errors)
    assert any("封面文件不可读" in error for error in result.errors)


def test_categories_select_default_and_cascade_without_network(qtbot) -> None:
    settings = UploadSettings(default_tid=31)
    form = _form(qtbot, settings)
    categories = (
        BiliCategory(
            1,
            "父分区甲",
            (BiliCategory(11, "子分区甲一"), BiliCategory(12, "子分区甲二")),
        ),
        BiliCategory(3, "父分区乙", (BiliCategory(31, "子分区乙一"),)),
    )

    form.set_categories(categories)

    assert form.tid_spin.isHidden()
    assert not form.parent_category_combo.isHidden()
    assert not form.category_combo.isHidden()
    assert form.parent_category_combo.currentText() == "父分区乙"
    assert form.category_combo.currentText() == "子分区乙一"
    assert form.archive_meta().tid == 31

    form.parent_category_combo.setCurrentIndex(0)
    form.category_combo.setCurrentIndex(1)
    assert form.archive_meta().tid == 12
    assert form.tid_spin.value() == 12


def test_tuple_categories_name_unlisted_tids_and_fall_back_to_the_builtin_tree(
    qtbot,
) -> None:
    form = _form(qtbot, UploadSettings(default_tid=77))
    form.set_categories(
        (
            ("父分区", ((10, "子分区甲"), (20, "子分区乙"))),
        )
    )

    assert form.archive_meta().tid == 10
    assert form.tid_spin.value() == 77
    form.set_tid(20)
    assert form.category_combo.currentData() == 20
    assert form.archive_meta().tid == 20

    form.set_tid(77)
    assert form.archive_meta().tid == 77
    assert form.parent_category_combo.currentText() == "其他分区"
    assert form.category_combo.currentText() == "未收录分区（TID 77）"

    form.set_tid(20)
    form.set_categories(())
    assert form.tid_spin.isHidden()
    assert not form.parent_category_combo.isHidden()
    assert not form.category_combo.isHidden()
    assert form.archive_meta().tid == 20


def test_set_seed_populates_handoff_and_emits_once(qtbot) -> None:
    form = _form(qtbot)
    emissions: list[None] = []
    form.changed.connect(lambda: emissions.append(None))

    form.set_seed(
        video_path="C:/media/video.mp4",
        title="交接标题",
        desc="交接简介",
        source="https://example.test/watch",
    )

    assert form.video_path_edit.text() == "C:/media/video.mp4"
    assert form.title_edit.text() == "交接标题"
    assert form.description_edit.toPlainText() == "交接简介"
    assert form.source_edit.text() == "https://example.test/watch"
    assert emissions == [None]


def test_seed_always_overwrites_the_saved_source(qtbot) -> None:
    form = _form(qtbot, UploadSettings(default_source="saved"))
    form.set_seed(source="https://example.test/new")
    assert form.source_edit.text() == "https://example.test/new"


def test_seed_replaces_previous_tags_with_the_default_group(qtbot) -> None:
    form = _form(qtbot)
    form.tags_edit.setText("上一份稿件")
    form.set_tag_groups(
        [
            TagGroup("专用", ("专用标签",)),
            TagGroup("通用", ("通用标签", "熟肉"), is_default=True),
        ]
    )

    form.set_seed(title="新稿件")

    assert form.archive_meta().tags == ("通用标签", "熟肉")


def test_seed_clears_previous_tags_when_no_group_is_default(qtbot) -> None:
    form = _form(qtbot)
    form.tags_edit.setText("上一份稿件")
    form.set_tag_groups([TagGroup("可选组", ("不应自动填入",))])

    form.set_seed(title="新稿件")

    assert form.archive_meta().tags == ()


def test_live_edits_do_not_probe_files_until_final_validation(
    qtbot, monkeypatch
) -> None:
    form = _form(qtbot)
    calls: list[str] = []
    monkeypatch.setattr(
        BiliArchiveForm,
        "_file_error",
        staticmethod(lambda path, kind: calls.append(f"{kind}:{path}") or None),
    )

    form.video_path_edit.setText("//offline-server/share/video.mp4")
    form.title_edit.setText("测试")

    assert calls == []
    form.validation()
    assert calls == ["视频://offline-server/share/video.mp4"]


def test_submission_relevant_edits_emit_changed(qtbot) -> None:
    form = _form(qtbot)
    emissions: list[None] = []
    form.changed.connect(lambda: emissions.append(None))

    form.title_edit.setText("新标题")
    form.tags_edit.setText("新标签")
    form.open_subtitle_check.setChecked(True)

    assert len(emissions) == 3


# ---------------------------------------------------------------- 标签组


def test_tag_group_row_is_disabled_until_the_video_form_makes_one(qtbot) -> None:
    form = _form(qtbot)

    assert form.tag_group_combo.objectName() == "biliTagGroupCombo"
    assert form.tag_group_apply_button.objectName() == "biliTagGroupApplyButton"
    assert not form.tag_group_combo.isEnabled()
    assert not form.tag_group_apply_button.isEnabled()
    assert "模板与标签组" in form.tag_group_apply_button.toolTip()

    form.set_tag_groups([TagGroup("常用", ("搬运",))])

    assert form.tag_group_combo.isEnabled()
    assert form.tag_group_apply_button.isEnabled()
    assert form.tag_group_combo.currentText() == "常用"


def test_applying_a_group_appends_to_typed_tags_without_duplicates(qtbot) -> None:
    form = _form(qtbot)
    form.tags_edit.setText("手输, 搬运")
    form.set_tag_groups([TagGroup("常用", ("搬运", "熟肉"))])

    form.apply_selected_tag_group()

    assert form.tags_edit.text() == "手输, 搬运, 熟肉"
    assert form.archive_meta().tags == ("手输", "搬运", "熟肉")


def test_applying_a_group_never_replaces_the_existing_tags(qtbot) -> None:
    form = _form(qtbot)
    form.tags_edit.setText("只有我手输的")
    form.set_tag_groups([TagGroup("常用", ("a",))])

    form.apply_selected_tag_group()

    assert form.tags_edit.text().startswith("只有我手输的")


def test_applying_the_second_group_uses_the_selected_one(qtbot) -> None:
    form = _form(qtbot)
    form.tags_edit.clear()
    form.set_tag_groups([TagGroup("A组", ("a",)), TagGroup("B组", ("b",))])
    form.tag_group_combo.setCurrentIndex(1)

    form.apply_selected_tag_group()

    assert form.archive_meta().tags == ("b",)


def test_default_tag_group_is_selected_when_groups_are_refreshed(qtbot) -> None:
    form = _form(qtbot)

    form.set_tag_groups(
        [
            TagGroup("专用", ("a",)),
            TagGroup("通用", ("b",), is_default=True),
        ]
    )

    assert form.tag_group_combo.currentText() == "通用"


def test_applying_a_group_refreshes_tag_status_and_reports_changed(qtbot) -> None:
    form = _form(qtbot)
    form.tags_edit.clear()
    form.set_tag_groups(
        [TagGroup("超量", tuple(str(index) for index in range(13)))]
    )

    changes: list[object] = []
    form.changed.connect(lambda: changes.append(True))

    form.apply_selected_tag_group()

    assert changes
    assert "13/12" in form.tag_status_label.text()
    assert "超出" in form.tag_status_label.text()


def test_applying_a_fully_redundant_group_is_a_no_op(qtbot) -> None:
    form = _form(qtbot)
    form.tags_edit.setText("a, b")
    form.set_tag_groups([TagGroup("常用", ("a", "b"))])

    form.apply_selected_tag_group()

    assert form.tags_edit.text() == "a, b"
