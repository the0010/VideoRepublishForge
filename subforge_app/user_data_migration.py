"""把根目录下的用户数据文件一次性搬进 ``local_data/``。

`api_config.json`（含明文密钥）、`ui_settings.json`、`terms.json` 和 `legacy_json/`
历史上都直接躺在项目根，和 `main.py`、`core/`、`gui/` 这些源码混在一张目录列表里。
后果有三层：

1. 根目录看不出哪些能进源码归档、哪些一个字节都不能外传，`.gitignore` 与 README
   的发布禁入清单只好逐个文件名列举，新增一个就得同步三处。
2. 备份、清空、重装只能挨个文件挑，没有「删掉这一个目录就等于重置本机数据」的说法。
3. 本地运行数据早就有了根目录 `local_data/`（组件库、词典、日志都在里面，整目录被
   忽略），根上这四份是唯一的例外。

所以现行位置统一到 `local_data/config/` 与 `local_data/legacy_json/`，见
:mod:`subforge_app.local_data_paths`。本模块负责把已经存在于旧位置的文件搬过去，
让升级上来的用户不丢配置。

同样的道理适用于第三个落盘根 `state/bili_upload/`：B 站投稿的明文 Cookie
（`credential.json`、`credential.meta.json`）和未发布草稿（`bili_drafts.json`）
在那里，删掉 `local_data/` 根本清不掉它们。现行位置是 `local_data/bili_upload/`，
搬迁只认领上面这几个**已知文件名**，`state/` 里别的东西原样留下。

搬迁规则刻意保守——这是用户唯一的一份数据，不是缓存：

- 只在**新位置还不存在**时搬。两边都有说明用户或另一个版本已经写过新位置，此时
  旧文件原样保留、只记一条日志；程序读新位置，旧文件由用户自己处置。
- 优先用 :func:`os.replace` 原地改名（同卷即原子）；跨卷失败才退回复制 + 删除，
  且复制成功并 fsync 之后才删源文件。
- 任何一项失败都不影响其余项，也不抛给调用方：搬迁不是启动的前置条件，读不到新
  位置最坏是回到「首次运行」的默认值，而不是启动不了。
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from .local_data_paths import (
    BILI_UPLOAD_STATE_DIR,
    CONFIG_DIR,
    LEGACY_JSON_DIR,
    ONLINE_VIDEO_STATE_DIR,
    PROJECT_ROOT,
    ROOT_BILI_UPLOAD_STATE_DIR,
    ROOT_LEGACY_JSON_DIR,
    ROOT_ONLINE_VIDEO_STATE_DIR,
    online_video_state_dir,
)


_LOGGER = logging.getLogger(__name__)

#: 旧位置在根目录、新位置在 ``local_data/config/`` 的单文件。名字两边一致。
RELOCATED_CONFIG_FILES: tuple[str, ...] = (
    "api_config.json",
    "ui_settings.json",
    "terms.json",
)

#: 旧位置在项目根 ``state/bili_upload/``、新位置在 ``local_data/bili_upload/`` 的
#: 单文件。名字两边一致。
#:
#: **逐个列举而不是整目录搬**：``state/`` 是历史上的第三个落盘根，别的子系统
#: （Cookie 哨兵的校验文件、断点）也往那里写。整目录 move 会把这些一并拖走，而
#: 迁移只该认领自己声明的东西——同 `components/legacy_migration.py` 的口径：清单
#: 不认识的文件原样留在旧位置。
RELOCATED_BILI_UPLOAD_FILES: tuple[str, ...] = (
    "credential.json",
    "credential.meta.json",
    "bili_drafts.json",
)

#: 在线视频旧状态目录只搬迁明确声明的持久文件。临时 UAC 请求、校验 Cookie
#: 和其他未识别内容保持原样，不把整个旧目录卷入迁移。
RELOCATED_ONLINE_VIDEO_FILES: tuple[str, ...] = (
    "cookies.txt",
    "cookies.meta.json",
    "partials.json",
)

#: 草稿文件读不动时被 `BiliDraftStore._backup_unreadable` 旁置的副本，文件名形如
#: ``bili_drafts.corrupt-20260825-101500.json``。它们同样含未发布的稿件正文，
#: 必须跟草稿一起走，不能留在旧根里。
_DRAFT_BACKUP_GLOB = "bili_drafts.corrupt-*"

#: `UserSettingsStore` 在快照被判定损坏时留下的旁置备份，文件名形如
#: ``ui_settings.before_20260824T101500Z.json``。它们跟快照本身同进同出，
#: 否则根目录会留下一堆没人认领、又确实含用户设置的文件。
_BACKUP_GLOB = "ui_settings.before_*"


@dataclass(frozen=True, slots=True)
class RelocatedItem:
    """一项搬迁的结果。``action`` 见 :func:`relocate_root_user_data`。"""

    source: Path
    destination: Path
    action: str
    error: str | None = None


@dataclass(frozen=True, slots=True)
class RelocationReport:
    items: tuple[RelocatedItem, ...] = ()

    @property
    def changed(self) -> bool:
        return any(item.action == "moved" for item in self.items)

    @property
    def failures(self) -> tuple[RelocatedItem, ...]:
        return tuple(item for item in self.items if item.action == "failed")


def _move(source: Path, destination: Path) -> None:
    """把 *source* 搬到 *destination*，同卷原子改名，跨卷退回复制 + 删除。"""

    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(source, destination)
        return
    except OSError:
        # 跨卷（local_data/ 可能是符号链接或挂载点）时 replace 会失败。
        pass
    if source.is_dir():
        shutil.copytree(source, destination, dirs_exist_ok=False)
        shutil.rmtree(source)
        return
    shutil.copy2(source, destination)
    # 目标落盘之后才删源文件：中途断电最坏是两边都在，而不是两边都没有。
    with destination.open("rb") as handle:
        os.fsync(handle.fileno())
    source.unlink()


def _relocate_one(source: Path, destination: Path) -> RelocatedItem | None:
    """搬一项；旧位置没有这一项时返回 ``None``（不进报告，也不算「跳过」）。"""

    try:
        if not source.exists():
            return None
        if destination.exists():
            _LOGGER.info(
                "User data relocation: %s already exists, leaving %s in place",
                destination,
                source,
            )
            return RelocatedItem(source, destination, "skipped")
        _move(source, destination)
    except OSError as error:
        _LOGGER.warning(
            "User data relocation failed: %s -> %s (%s)", source, destination, error
        )
        return RelocatedItem(source, destination, "failed", str(error))
    _LOGGER.info("User data relocated: %s -> %s", source, destination)
    return RelocatedItem(source, destination, "moved")


def _prune_empty_legacy_dirs(old_bili_upload: Path) -> None:
    """搬空之后删掉 ``state/bili_upload/`` 与 ``state/``，非空则原样留下。

    只用 ``rmdir``：目录里还剩别的东西（别的子系统写的、或某一项搬迁失败留下的）
    时它会直接失败，正好等于「不认识的东西不动」。
    """
    for directory in (old_bili_upload, old_bili_upload.parent):
        with contextlib.suppress(OSError):
            directory.rmdir()


def relocate_root_user_data(
    *,
    app_root: str | os.PathLike[str] | None = None,
    config_dir: str | os.PathLike[str] | None = None,
    legacy_json_dir: str | os.PathLike[str] | None = None,
    bili_upload_dir: str | os.PathLike[str] | None = None,
    online_video_dir: str | os.PathLike[str] | None = None,
) -> RelocationReport:
    """把根目录下的用户数据搬进 ``local_data/``，返回实际做了什么。

    每一项的 ``action``：

    ``moved``
        旧位置的文件已经搬到新位置，旧位置不再有这一份。
    ``skipped``
        新位置已经有同名文件；旧文件原样保留，程序读新位置。
    ``failed``
        搬迁出错；**旧文件原样保留**，下次启动会再试。

    旧位置本来就没有的项不出现在报告里。异常不外抛。
    """

    root = Path(app_root) if app_root is not None else PROJECT_ROOT
    config = Path(config_dir) if config_dir is not None else CONFIG_DIR
    legacy = Path(legacy_json_dir) if legacy_json_dir is not None else LEGACY_JSON_DIR
    bili_upload = (
        Path(bili_upload_dir)
        if bili_upload_dir is not None
        else BILI_UPLOAD_STATE_DIR
    )
    online_video = (
        Path(online_video_dir)
        if online_video_dir is not None
        else online_video_state_dir(root)
    )
    old_bili_upload = root / ROOT_BILI_UPLOAD_STATE_DIR.relative_to(PROJECT_ROOT)
    old_online_video = root / ROOT_ONLINE_VIDEO_STATE_DIR.relative_to(PROJECT_ROOT)

    sources: list[tuple[Path, Path]] = [
        (root / name, config / name) for name in RELOCATED_CONFIG_FILES
    ]
    try:
        sources.extend(
            (backup, config / backup.name) for backup in sorted(root.glob(_BACKUP_GLOB))
        )
    except OSError:  # pragma: no cover - 根目录不可枚举时其余项照搬
        _LOGGER.warning("Could not enumerate %s in %s", _BACKUP_GLOB, root)
    sources.append((root / ROOT_LEGACY_JSON_DIR.name, legacy))
    sources.extend(
        (old_bili_upload / name, bili_upload / name)
        for name in RELOCATED_BILI_UPLOAD_FILES
    )
    sources.extend(
        (old_online_video / name, online_video / name)
        for name in RELOCATED_ONLINE_VIDEO_FILES
    )
    try:
        sources.extend(
            (backup, bili_upload / backup.name)
            for backup in sorted(old_bili_upload.glob(_DRAFT_BACKUP_GLOB))
        )
    except OSError:  # pragma: no cover - 旧目录不可枚举时其余项照搬
        _LOGGER.warning("Could not enumerate %s in %s", _DRAFT_BACKUP_GLOB, old_bili_upload)

    items = [
        item
        for source, destination in sources
        if (item := _relocate_one(source, destination)) is not None
    ]
    _prune_empty_legacy_dirs(old_bili_upload)
    with contextlib.suppress(OSError):
        old_online_video.rmdir()
    with contextlib.suppress(OSError):
        old_online_video.parent.rmdir()
    return RelocationReport(items=tuple(items))
