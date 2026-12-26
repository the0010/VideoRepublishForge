"""标签组的纯逻辑：解析、合并、唯一化和存储往返。"""

from __future__ import annotations

from subforge_app.tag_groups import (
    DEFAULT_GROUP_NAME,
    MAX_TAG_GROUP_COUNT,
    TagGroup,
    format_tag_text,
    load_tag_groups,
    merge_tags,
    normalize_tag_group,
    normalize_tag_groups,
    parse_tag_text,
    tag_groups_to_mapping,
    unique_group_name,
)


def test_parse_accepts_full_width_commas_and_drops_blanks_and_duplicates() -> None:
    assert parse_tag_text(" 搬运，熟肉 , ,搬运, 字幕 ") == ("搬运", "熟肉", "字幕")


def test_parse_deduplicates_tags_after_trimming_without_changing_first_spelling() -> None:
    assert parse_tag_text(
        " MineCraft，minecraft, MINECRAFT, DrDonut, drdonut, DrDonut Clips, "
        "Mine Craft, 我的世界, 我的世界 "
    ) == ("MineCraft", "DrDonut", "DrDonut Clips", "Mine Craft", "我的世界")


def test_near_spelling_variants_remain_distinct() -> None:
    assert parse_tag_text("DrDonut, DrDount") == ("DrDonut", "DrDount")


def test_merge_appends_without_dropping_existing_or_repeating() -> None:
    assert merge_tags(("手输",), ("搬运", "手输", "熟肉")) == ("手输", "搬运", "熟肉")


def test_merge_deduplicates_casefolded_tags_and_keeps_first_spelling_and_order() -> None:
    assert merge_tags(
        ("MineCraft", "DrDonut", "minecraft"),
        ("MINECRAFT", " drdonut ", "DonutSMP", "donutsmp", "DrDonut Clips"),
    ) == ("MineCraft", "DrDonut", "DonutSMP", "DrDonut Clips")


def test_merge_keeps_existing_order_when_the_group_is_a_subset() -> None:
    assert merge_tags(("a", "b", "c"), ("c", "a")) == ("a", "b", "c")


def test_group_without_a_name_falls_back_instead_of_being_lost() -> None:
    group = normalize_tag_group("   ", ["搬运"])

    assert group == TagGroup(name=DEFAULT_GROUP_NAME, tags=("搬运",))


def test_duplicate_names_are_numbered_rather_than_merged() -> None:
    groups = normalize_tag_groups(
        [TagGroup("常用", ("a",)), TagGroup("常用", ("b",)), TagGroup("常用", ("c",))]
    )

    assert [group.name for group in groups] == ["常用", "常用 2", "常用 3"]
    assert [group.tags for group in groups] == [("a",), ("b",), ("c",)]


def test_unique_group_name_skips_taken_numbers() -> None:
    assert unique_group_name("常用", ["常用", "常用 2"]) == "常用 3"


def test_storage_round_trip_preserves_order_names_and_tags() -> None:
    groups = (
        TagGroup("搬运/熟肉", ("搬运", "熟肉")),
        TagGroup("原创", ("原创",), is_default=True),
    )

    stored = tag_groups_to_mapping(groups)

    assert all(isinstance(item, str) for item in stored)
    assert load_tag_groups(stored) == groups


def test_storage_round_trip_casefolds_duplicate_tags_and_preserves_group_metadata() -> None:
    normalized = normalize_tag_groups(
        [
            TagGroup(
                "游戏",
                ("MineCraft", "minecraft", "MINECRAFT", "DrDonut", "drdonut"),
                is_default=True,
            )
        ]
    )

    assert normalized == (TagGroup("游戏", ("MineCraft", "DrDonut"), is_default=True),)
    assert load_tag_groups(tag_groups_to_mapping(normalized)) == normalized


def test_only_the_first_default_group_is_kept() -> None:
    groups = normalize_tag_groups(
        [
            TagGroup("A组", ("a",), is_default=True),
            TagGroup("B组", ("b",), is_default=True),
        ]
    )

    assert [group.is_default for group in groups] == [True, False]


def test_legacy_storage_without_default_still_loads() -> None:
    assert load_tag_groups('{"name": "常用", "tags": ["a"]}') == (
        TagGroup("常用", ("a",)),
    )


def test_a_single_group_read_back_as_a_bare_string_still_loads() -> None:
    """QSettings 的部分后端把单元素列表读回成裸字符串。"""
    stored = tag_groups_to_mapping([TagGroup("常用", ("a", "b"))])

    assert load_tag_groups(stored[0]) == (TagGroup("常用", ("a", "b")),)


def test_unreadable_entries_are_skipped_instead_of_failing_the_whole_list() -> None:
    stored = tag_groups_to_mapping([TagGroup("常用", ("a",))])

    loaded = load_tag_groups([*stored, "not json", "[1, 2]", 42, None])

    assert loaded == (TagGroup("常用", ("a",)),)


def test_load_tolerates_a_completely_wrong_shape() -> None:
    assert load_tag_groups(None) == ()
    assert load_tag_groups({"常用": ["a"]}) == ()


def test_group_count_is_capped_so_junk_cannot_flood_the_store() -> None:
    groups = normalize_tag_groups(
        [TagGroup(f"组{index}", ("a",)) for index in range(MAX_TAG_GROUP_COUNT + 10)]
    )

    assert len(groups) == MAX_TAG_GROUP_COUNT


def test_format_matches_the_upload_form_tag_field() -> None:
    assert format_tag_text(("a", "b")) == "a, b"
