"""Immutable data transfer objects used by the bilibili upload core.

Ported from biliup ``biliup/plugins/bili_webup.py`` (MIT, Copyright (c) 2019 ForgQi).
Local changes: the upstream ``Data`` dataclass is mutable and normalizes itself in
``__post_init__`` (:1003); here the DTO is frozen and the normalization lives in the
module-level pure function ``normalize_archive_meta`` with an injectable clock, and
``copyright == 2`` without a ``source`` is a hard validation failure instead of the
upstream server-side fallback to a live-room URL.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Iterable

from subforge_app.tag_groups import tag_identity


#: Upstream ``Data.__post_init__`` (bili_webup.py:1004) drops a scheduled release
#: time that is not at least 4 hours (14400s) away from submission.
SCHEDULE_MIN_LEAD_SECONDS = 14400

#: bilibili archive title limit.  The upstream web UI (``app/ui/TemplateFields.tsx``)
#: does not constrain the title field, and the Python side never checks it, so this
#: is the documented member-center limit of 80 characters.
MAX_TITLE_LENGTH = 80

#: Upstream ``app/ui/TemplateFields.tsx:253`` -- ``<TagInput max={12} ...>``.
MAX_TAG_COUNT = 12

#: Upstream ``app/ui/TemplateFields.tsx:254`` -- ``maxLength={20}``, surfaced to the
#: user as "单个标签字数不能超过20".
MAX_TAG_LENGTH = 20

#: bilibili member-center description limit.  It is a local submission gate: an
#: over-limit draft remains editable and savable, but must not enter the queue.
MAX_DESCRIPTION_LENGTH = 2000


@dataclass(frozen=True, slots=True)
class ArchiveMeta:
    """Submission metadata for a single bilibili archive.

    Mirrors the fields of the upstream ``Data`` dataclass (bili_webup.py:981) that
    the Python side actually sends.  ``no_reprint`` / ``charging_pay`` /
    ``interactive`` stay out on purpose: upstream keeps them commented out
    (bili_webup.py:1002-1004), so there is no verified payload shape for them.
    """

    title: str
    tid: int
    tags: tuple[str, ...] = ()
    copyright: int = 2
    source: str = ""
    desc: str = ""
    dynamic: str = ""
    cover_path: str = ""
    dtime: int | None = None
    open_subtitle: bool = False


@dataclass(frozen=True, slots=True)
class UploadSettings:
    """Every field here is round-tripped by ``upload_settings_to_mapping``.

    Never add a field that the mapping cannot write back -- a read-only field is a
    setting the user can neither change nor keep across a save.
    """

    default_tid: int = 122
    default_copyright: int = 2
    default_tags: tuple[str, ...] = ()
    default_source: str = ""
    line: str = "AUTO"
    threads: int = 3
    credential_dir: str = ""


@dataclass(frozen=True, slots=True)
class SubtitleTrack:
    """One local subtitle file plus the language it will be published under.

    ``lan`` is a bare ISO 639-1 code (``zh`` / ``en`` / ``ja`` ...), **not** BCP-47:
    bilibili rejects ``zh-CN`` and ``en-US`` outright.  The authoritative list and
    the reasoning live in ``media_sink.bili.subtitles``; this DTO stays a plain
    pair so ``models`` keeps no dependency on the networked package.
    """

    path: str
    lan: str


@dataclass(frozen=True, slots=True)
class UploadSelection:
    """The local file and transport options chosen for one submission.

    ``line`` and ``threads`` keep the upstream field names from
    ``BiliBili.upload_file(filepath, lines='AUTO', tasks=3)`` (bili_webup.py:398)
    and the ``BiliWeb`` constructor defaults ``lines='AUTO'`` / ``threads=3``
    (bili_webup.py:55-56), but *not* those values as defaults.

    ``None`` means "not set by the caller": the service falls back to the
    corresponding :class:`UploadSettings` field.  Sharing the upstream default
    values here would make "the caller left it alone" and "the caller explicitly
    asked for AUTO / 3" indistinguishable, and a per-submission override back to
    ``"AUTO"`` would be impossible to express.
    """

    video_path: str
    line: str | None = None
    threads: int | None = None
    #: CC subtitle tracks to attach after the archive finishes transcoding.  They
    #: live here rather than on ``ArchiveMeta`` because they are *local files*,
    #: not submission metadata: ``/x/vu/web/add`` has no field that carries
    #: subtitle content, and the upload happens against a separate endpoint once
    #: a ``cid`` exists.  See ``media_sink.bili.subtitles``.
    subtitles: tuple[SubtitleTrack, ...] = ()


@dataclass(frozen=True, slots=True)
class UploadProgress:
    """Upload-side counterpart of ``media_source.models.ProgressInfo``."""

    phase: str
    percent: float | None = None
    uploaded_bytes: int | None = None
    total_bytes: int | None = None
    speed_bytes_per_second: float | None = None
    eta_seconds: float | None = None
    filename: str = ""


@dataclass(frozen=True, slots=True)
class SubtitleAttachDetail:
    """One (subtitle track x part) attempt.

    An archive can hold several parts (分P), and the same track is posted to each
    of them, so "how many subtitles were attached" and "how many posts were made"
    are different numbers.  ``UploadResult.subtitles_attached`` reports the former;
    this record keeps the latter, addressable enough (cid + 1-based part index) for
    a user to re-post exactly the pieces that failed.
    """

    lan: str
    cid: int
    #: 1-based index of the part within the archive, and the archive's part count.
    page_index: int
    page_total: int
    ok: bool
    detail: str = ""


@dataclass(frozen=True, slots=True)
class UploadResult:
    bvid: str
    aid: int | None
    success: bool
    error_summary: str = ""
    #: How many subtitle **tracks** were accepted by bilibili -- a track counts as
    #: attached once at least one part accepted it.  Never "tracks x parts": that
    #: number cannot be compared with what the user selected.
    subtitles_attached: int = 0
    #: Per-track failures.  A subtitle failure never makes ``success`` False --
    #: the archive is already published at that point, and reporting it as a
    #: failed upload would invite a retry that re-uploads the whole video.
    subtitle_warnings: tuple[str, ...] = ()
    #: Per-(track, part) outcome behind ``subtitles_attached``.
    attach_details: tuple[SubtitleAttachDetail, ...] = ()


@dataclass(frozen=True, slots=True)
class UploadResume:
    """B 站已经收下的视频分片，用于提交失败后免重传地重投。

    最常见的一类失败是「视频早就传完了，最后一步 submit 被拒」——简介过长、
    标签不合规之类，改一下元数据就能通过。分片在 B 站那边仍然有效，再传一遍
    几个 GB 纯属浪费，所以把 ``upload_file`` 的返回值连同视频文件的指纹一起
    留下来，下一次提交直接复用。

    指纹存在的唯一理由是防止张冠李戴：用户重投前换了文件或者重新压制了同一个
    路径，分片就对不上了，必须老老实实重传。

    路径 + 大小 + mtime **不足以**证明内容相同（N-02）：等长替换、恢复时间戳
    （``os.utime`` 保留 ``mtime_ns``）、或者干脆是另一台机器拷回来的同名文件，
    三个字段全都相等，而 B 站那边的分片仍然是**上一份**视频。界面会说「视频无需
    重传」，实际投出去的是旧内容，且无法撤回。因此内容摘要是判定复用的必要条件，
    大小/时间只是先做的廉价否决。
    """

    #: ``BiliBiliClient.upload_file`` 返回的分片描述，提交时原样送进
    #: ``build_submit_payload(videos=...)``。
    videos: tuple[dict, ...] = ()
    video_path: str = ""
    video_size: int = 0
    video_mtime_ns: int = 0
    #: 上传时读到的文件内容 SHA-256（十六进制）。空字符串表示这份 resume 早于
    #: 内容校验（或读取失败），此时**不允许**复用——宁可重传，也不能把旧内容
    #: 当成新内容发出去。
    video_digest: str = ""


@dataclass(frozen=True, slots=True)
class ValidationResult:
    valid: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def tags_to_payload(tags: Iterable[str]) -> str:
    """Join tags the way the submit payload expects (upstream ``Data.set_tag``)."""
    return ",".join(tags)


def normalize_archive_meta(meta: ArchiveMeta, *, now: float | None = None) -> ArchiveMeta:
    """Return a cleaned copy of ``meta``.

    Whitespace is stripped from the title and the reprint source, blank tags are
    dropped and duplicates removed while keeping the original order, and a
    scheduled release time closer than ``SCHEDULE_MIN_LEAD_SECONDS`` is cleared --
    the same rule as upstream ``Data.__post_init__`` (bili_webup.py:1004).  ``now``
    is injectable so callers (and tests) do not depend on the wall clock.
    """
    current = time.time() if now is None else now

    seen: set[str] = set()
    tags: list[str] = []
    for tag in meta.tags:
        stripped = tag.strip()
        identity = tag_identity(stripped)
        if not stripped or identity in seen:
            continue
        seen.add(identity)
        tags.append(stripped)

    dtime = meta.dtime
    if dtime is not None and dtime - int(current) <= SCHEDULE_MIN_LEAD_SECONDS:
        dtime = None

    return replace(
        meta,
        title=meta.title.strip(),
        source=meta.source.strip(),
        tags=tuple(tags),
        dtime=dtime,
    )


def validate_archive_meta(meta: ArchiveMeta) -> ValidationResult:
    """Offline shape check of submission metadata.

    Only local checks live here.  Upstream ``BiliBili.check_tag``
    (bili_webup.py:200) validates each tag against a member-center endpoint; that
    network round trip belongs to a later layer, so this function is limited to
    tag count, emptiness and length.
    """
    errors: list[str] = []
    warnings: list[str] = []

    title = meta.title.strip()
    if not title:
        errors.append("稿件标题不能为空。")
    elif len(title) > MAX_TITLE_LENGTH:
        errors.append(f"稿件标题不能超过 {MAX_TITLE_LENGTH} 个字符，当前为 {len(title)} 个。")

    if meta.tid <= 0:
        errors.append("必须选择一个有效的投稿分区。")

    if meta.copyright not in (1, 2):
        errors.append("版权类型只能是 1（自制）或 2（转载）。")
    elif meta.copyright == 2 and not meta.source.strip():
        # Upstream lets the server fall back to the live-room URL when a reprint
        # carries no source.  LinguaForge has no live room, so an empty source
        # would submit an unattributed reprint -- reject it here instead.
        errors.append("转载稿件必须填写转载来源。")

    tags = tuple(tag.strip() for tag in meta.tags if tag.strip())
    if not tags:
        errors.append("至少需要一个标签。")
    if len(tags) > MAX_TAG_COUNT:
        errors.append(f"标签数量不能超过 {MAX_TAG_COUNT} 个，当前为 {len(tags)} 个。")
    for tag in tags:
        if len(tag) > MAX_TAG_LENGTH:
            errors.append(f"单个标签不能超过 {MAX_TAG_LENGTH} 个字符：{tag}")

    if len({tag_identity(tag) for tag in tags}) != len(tags) or len(tags) != len(meta.tags):
        warnings.append("存在重复或空白标签，提交前会被自动清理。")

    # 简介限额和表单计数共用「空白不计」口径。草稿仍可完整保存，但任何实际
    # 投稿（含旧草稿直接发布和重投）都会先经过此处而被挡住。
    description_length = sum(1 for char in meta.desc if not char.isspace())
    if description_length > MAX_DESCRIPTION_LENGTH:
        errors.append(
            f"稿件简介不能超过 {MAX_DESCRIPTION_LENGTH} 个字符（不含空白），当前为 "
            f"{description_length} 个。"
        )

    if not meta.cover_path.strip():
        warnings.append("未指定封面，B 站会自动截取视频帧作为封面。")

    return ValidationResult(valid=not errors, errors=tuple(errors), warnings=tuple(warnings))
