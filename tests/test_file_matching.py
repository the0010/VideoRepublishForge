from __future__ import annotations

import pytest

from subforge_app.file_matching import (
    find_matching_cover,
    find_matching_media,
    find_matching_subtitles,
    looks_like_translation_of,
    matches_source_stem,
)


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("ep01.jpg", True),
        ("EP01-cover.PNG", True),
        ("poster ep01 final.webp", True),
        ("ep010.jpg", False),
        ("xep01.jpg", False),
        ("ep01x.jpg", False),
    ],
)
def test_source_stem_matching_keeps_package_export_boundaries(
    filename: str,
    expected: bool,
) -> None:
    assert matches_source_stem(filename, "ep01") is expected


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("视频.mp4", True),
        ("视频.en-US.srt", True),
        ("译文_视频.srt", True),
        ("视频 精校.srt", True),
        # 包含关系不是边界：这是另一个视频，不是这一份的附属文件。
        ("长视频.mp4", False),
        ("视频集.mp4", False),
        ("我的长视频合集.png", False),
    ],
)
def test_a_cjk_stem_only_matches_on_a_real_boundary(
    filename: str,
    expected: bool,
) -> None:
    """中文名没有 ASCII 边界，只认 ASCII 字母数字等于把包含关系全部放行。"""
    assert matches_source_stem(filename, "视频") is expected


def test_two_equally_ranked_covers_are_reported_instead_of_silently_picked(
    tmp_path,
) -> None:
    """同目录、同深度、都不精确同名——选谁都只是字典序，那不是用户的意思。"""
    video = tmp_path / "ep01.mp4"
    video.write_bytes(b"video")
    first = tmp_path / "ep01-a.jpg"
    first.write_bytes(b"cover")
    second = tmp_path / "ep01-b.png"
    second.write_bytes(b"cover")

    media = find_matching_media(video, tmp_path)

    assert media.cover_ambiguous is True
    assert media.cover == ""
    assert media.covers == (str(first), str(second))
    assert find_matching_cover(video, tmp_path) == ""


def test_an_exact_stem_still_wins_over_a_fuzzy_neighbour(tmp_path) -> None:
    """歧义只在证据相同的时候成立；精确同名照旧是明确答案。"""
    video = tmp_path / "ep01.mp4"
    video.write_bytes(b"video")
    exact = tmp_path / "ep01.png"
    exact.write_bytes(b"cover")
    (tmp_path / "ep01-alt.jpg").write_bytes(b"cover")

    media = find_matching_media(video, tmp_path)

    assert media.cover_ambiguous is False
    assert media.cover == str(exact)


def test_two_equally_ranked_videos_are_reported_instead_of_silently_picked(
    tmp_path,
) -> None:
    """搬走的视频要找回来，但「找回来两个」不能靠字典序当成找回来一个。"""
    video = tmp_path / "ep01.mp4"
    package = tmp_path / "ep01"
    package.mkdir()
    first = package / "ep01-a.mp4"
    first.write_bytes(b"video")
    second = package / "ep01-b.mkv"
    second.write_bytes(b"video")

    media = find_matching_media(video, tmp_path)

    assert media.video_ambiguous is True
    assert media.video == ""
    assert media.videos == (str(first), str(second))


def test_cover_search_is_recursive_and_ignores_non_images(tmp_path) -> None:
    video = tmp_path / "ep01.mp4"
    video.write_bytes(b"video")
    nested = tmp_path / "season" / "covers"
    nested.mkdir(parents=True)
    cover = nested / "ep01-cover.JPG"
    cover.write_bytes(b"cover")
    (nested / "ep01.txt").write_text("not an image", encoding="utf-8")
    (nested / "ep010.jpg").write_bytes(b"wrong")

    assert find_matching_cover(video, tmp_path) == str(cover)


def test_cover_search_prefers_exact_stem_then_same_directory_then_depth(tmp_path) -> None:
    video_dir = tmp_path / "videos"
    video_dir.mkdir()
    video = video_dir / "episode.mp4"
    video.write_bytes(b"video")
    same_dir_fuzzy = video_dir / "episode-cover.jpg"
    same_dir_fuzzy.write_bytes(b"same-dir")
    shallow_fuzzy = tmp_path / "episode-poster.png"
    shallow_fuzzy.write_bytes(b"shallow")
    exact_dir = tmp_path / "nested" / "deep"
    exact_dir.mkdir(parents=True)
    exact = exact_dir / "episode.webp"
    exact.write_bytes(b"exact")

    assert find_matching_cover(video, tmp_path) == str(exact)

    exact.unlink()
    assert find_matching_cover(video, tmp_path) == str(same_dir_fuzzy)

    same_dir_fuzzy.unlink()
    assert find_matching_cover(video, tmp_path) == str(shallow_fuzzy)


def test_cover_search_falls_back_to_the_video_directory(tmp_path) -> None:
    video = tmp_path / "manual-video.mkv"
    video.write_bytes(b"video")
    cover = tmp_path / "manual-video.png"
    cover.write_bytes(b"cover")

    assert find_matching_cover(video) == str(cover)


def test_subtitle_search_finds_the_packaged_translation(tmp_path) -> None:
    video = tmp_path / "ep01.mp4"
    video.write_bytes(b"video")
    package = tmp_path / "ep01"
    package.mkdir()
    translated = package / "译文_ep01.srt"
    translated.write_text("cue", encoding="utf-8")
    original = package / "ep01.srt"
    original.write_text("cue", encoding="utf-8")
    (package / "ep010.srt").write_text("wrong", encoding="utf-8")
    (package / "ep01.txt").write_text("not a subtitle", encoding="utf-8")

    # 精确同名优先，与封面排序一致；译文靠调用方按 stem 区分。
    assert find_matching_subtitles(video, tmp_path) == (
        str(original),
        str(translated),
    )


def test_matching_media_walks_once_for_both_kinds(tmp_path) -> None:
    video = tmp_path / "ep01.mp4"
    video.write_bytes(b"video")
    cover = tmp_path / "ep01.png"
    cover.write_bytes(b"cover")
    subtitle = tmp_path / "nested" / "译文_ep01.srt"
    subtitle.parent.mkdir()
    subtitle.write_text("cue", encoding="utf-8")

    media = find_matching_media(video, tmp_path)

    assert media.cover == str(cover)
    assert media.subtitles == (str(subtitle),)
    assert find_matching_media(video, tmp_path / "missing-root").subtitles == ()


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        # 语言后缀的原文转写：和视频名不相等，但仍然是原文。
        ("ellipses with 3 foci.en-US.srt", False),
        ("译文_ellipses with 3 foci.en-US.srt", True),
        ("ellipses with 3 foci.srt", False),
        ("译文_ellipses with 3 foci.srt", True),
        # AI 译名前缀，同样是「<前缀>_<源文件名>」。
        ("三焦点椭圆_ellipses with 3 foci.en-US.srt", True),
        # 下划线在源名里，不算前缀。
        ("ellipses with 3 foci.en_US.srt", False),
    ],
)
def test_translation_names_are_told_apart_from_source_transcripts(
    filename: str,
    expected: bool,
) -> None:
    assert looks_like_translation_of(filename, "ellipses with 3 foci") is expected


def test_translation_detection_tolerates_underscores_in_the_video_name() -> None:
    assert looks_like_translation_of("my_video.en-US.srt", "my_video") is False
    assert looks_like_translation_of("译文_my_video.en-US.srt", "my_video") is True
