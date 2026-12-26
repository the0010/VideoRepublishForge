from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


IMAGE_SUFFIXES = frozenset({".bmp", ".jpeg", ".jpg", ".png", ".webp"})

#: 和 GUI 里那个视频文件对话框的过滤器同一套扩展名。只用来在打包目录里把被搬走的
#: 视频找回来，不是用来发现新视频的。
VIDEO_SUFFIXES = frozenset(
    {".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".webm", ".m4v", ".ts"}
)

#: 只认 .srt：这是本项目导出的字幕格式，也是 B 站字幕接口这条链路唯一解析的格式。
SUBTITLE_SUFFIXES = frozenset({".srt"})


def matches_source_stem(filename: str, source_stem: str) -> bool:
    """Match a stem without accidentally treating ``ep010`` as ``ep01``.

    边界只认 ASCII 字母数字时，中日韩文件名根本没有边界可言：``视频`` 出现在
    ``长视频`` 里，前后都是「非 ASCII 字母数字」，于是任意包含关系都成了合法
    匹配，投稿页会把别的视频/封面/字幕当成这一份的（N-12）。判据改成「相邻字符
    是不是**任何文字**的字母数字」——分隔符（空格、``-``、``_``、``.``、``[``）
    照旧放行，一个汉字或假名紧贴着则和 ``ep010`` 一样属于另一个词。
    """
    candidate_stem = Path(filename).stem.lower()
    source_stem = source_stem.lower()
    if not source_stem:
        return False

    start = candidate_stem.find(source_stem)
    while start >= 0:
        end = start + len(source_stem)
        before = candidate_stem[start - 1] if start else ""
        after = candidate_stem[end] if end < len(candidate_stem) else ""
        if not before.isalnum() and not after.isalnum():
            return True
        start = candidate_stem.find(source_stem, start + 1)
    return False


def looks_like_translation_of(filename: str, source_stem: str) -> bool:
    """Whether a subtitle filename is a *translation* of ``source_stem``.

    本项目的译文文件名一律是「``<译名或“译文”>_<源文件名>``」（见
    :func:`subforge_app.filename_translator.fallback_translation_stem`），所以
    「下划线前缀 + 仍然匹配源名的尾巴」是唯一可靠的译文标记。

    只靠「和视频同名的是原文」不够：下载下来的原文转写常带语言后缀
    （``<视频名>.en-US.srt``），它和视频名并不相等，却照样是原文。原文的语言不在
    交接信息里，把它当译文填进去就会发一条标错语言的字幕。
    """
    stem = Path(filename).stem
    if not source_stem or stem.casefold() == source_stem.casefold():
        return False
    for index, char in enumerate(stem):
        if char != "_":
            continue
        tail = stem[index + 1:]
        if tail and matches_source_stem(tail, source_stem):
            return True
    return False


@dataclass(frozen=True, slots=True)
class MatchedMedia:
    """The cover, subtitles and video file that belong to one source video.

    ``video`` is the best-matching video file *found under the search root*, which
    is not necessarily the path that was asked about: 打包导出 moves the video into
    the package directory along with everything else, leaving the handed-off path
    dangling.  Callers that care use it only when their own path is gone.

    ``cover`` is the best-ranked image and is what picks a cover; ``covers`` is
    every image that matched, best first, for callers that already know which file
    they want and only need to find where it went.

    ``cover``/``video`` are empty when the top two candidates rank *equally* --
    same exactness, same directory, same depth -- because the only thing left to
    separate them is the path's alphabetical order, and 「字典序最小的那个」 is not
    a fact about which file the user meant (N-12).  The candidates stay in
    ``covers``/``videos`` and the matching ``*_ambiguous`` flag is set, so the
    caller can ask instead of quietly submitting the wrong cover or video.
    """

    cover: str = ""
    subtitles: tuple[str, ...] = ()
    video: str = ""
    covers: tuple[str, ...] = ()
    videos: tuple[str, ...] = ()
    cover_ambiguous: bool = False
    video_ambiguous: bool = False


def find_matching_media(
    video_path: str | Path,
    search_root: str | Path | None = None,
) -> MatchedMedia:
    """Find the images, subtitles and video belonging to a video, without raising.

    One walk serves all three kinds: the caller runs this off the GUI thread and
    the download root can be large, so covers, subtitles and the video itself must
    not each pay for a full traversal.  Matching is :func:`matches_source_stem`, the same rule
    「打包输出」 uses to decide which files belong to a source video -- which is
    also why the search has to be recursive: packaging *moves* those files into a
    subdirectory named after the source stem, so after an export nothing is left
    beside the video itself.
    """
    video = Path(video_path)
    root = Path(search_root) if search_root else video.parent
    source_stem = video.stem
    if not source_stem or not root.is_dir():
        return MatchedMedia()

    images: list[Path] = []
    subtitles: list[Path] = []
    videos: list[Path] = []

    def ignore_walk_error(_error: OSError) -> None:
        return None

    for current_root, dirnames, filenames in os.walk(root, onerror=ignore_walk_error):
        dirnames.sort(key=str.casefold)
        for filename in sorted(filenames, key=str.casefold):
            suffix = Path(filename).suffix.lower()
            if suffix in IMAGE_SUFFIXES:
                bucket = images
            elif suffix in SUBTITLE_SUFFIXES:
                bucket = subtitles
            elif suffix in VIDEO_SUFFIXES:
                bucket = videos
            else:
                continue
            if not matches_source_stem(filename, source_stem):
                continue
            candidate = Path(current_root) / filename
            try:
                if candidate.is_file():
                    bucket.append(candidate)
            except OSError:
                continue

    if not images and not subtitles and not videos:
        return MatchedMedia()

    rank = _rank_by_proximity(video, root, source_stem)
    best_cover, ranked_images, cover_ambiguous = _pick_one(images, rank)
    best_video, ranked_videos, video_ambiguous = _pick_one(videos, rank)
    return MatchedMedia(
        cover=best_cover,
        subtitles=tuple(str(path) for path in sorted(subtitles, key=rank)),
        video=best_video,
        covers=ranked_images,
        videos=ranked_videos,
        cover_ambiguous=cover_ambiguous,
        video_ambiguous=video_ambiguous,
    )


#: `_rank_by_proximity` 的前三项是真正的证据（精确同名、同目录、目录深度）；
#: 后两项只是把剩下的并列按路径排稳，好让结果可复现。两个候选在前三项上相等
#: 就是「一样有道理」，此时选谁都只是字典序。
_RANK_EVIDENCE = 3


def _pick_one(paths: list[Path], rank) -> tuple[str, tuple[str, ...], bool]:
    """Best candidate, all candidates best-first, and whether the best is a tie."""
    ordered = sorted(paths, key=rank)
    rendered = tuple(str(path) for path in ordered)
    if not ordered:
        return "", (), False
    ambiguous = (
        len(ordered) > 1
        and rank(ordered[0])[:_RANK_EVIDENCE] == rank(ordered[1])[:_RANK_EVIDENCE]
    )
    return ("" if ambiguous else rendered[0]), rendered, ambiguous


def find_matching_cover(
    video_path: str | Path,
    search_root: str | Path | None = None,
) -> str:
    """Find the best matching image under a download root without raising."""
    return find_matching_media(video_path, search_root).cover


def find_matching_subtitles(
    video_path: str | Path,
    search_root: str | Path | None = None,
) -> tuple[str, ...]:
    """Matching ``.srt`` files, best match first, without raising."""
    return find_matching_media(video_path, search_root).subtitles


def _rank_by_proximity(video: Path, root: Path, source_stem: str):
    """Order candidates: exact stem, then video's own directory, then depth."""
    try:
        video_parent = video.parent.resolve()
    except OSError:
        video_parent = video.parent

    def rank(candidate: Path) -> tuple[bool, bool, int, str, str]:
        try:
            parent = candidate.parent.resolve()
        except OSError:
            parent = candidate.parent
        try:
            relative = candidate.relative_to(root)
        except ValueError:
            relative = candidate
        rendered = str(relative)
        return (
            candidate.stem.casefold() != source_stem.casefold(),
            os.path.normcase(str(parent)) != os.path.normcase(str(video_parent)),
            len(relative.parts),
            rendered.casefold(),
            rendered,
        )

    return rank
