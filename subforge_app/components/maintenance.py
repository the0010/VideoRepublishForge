"""Startup housekeeping for the component store.

启动时跑一次的维护，都必须在任何一页开始解析组件之前完成：

1. 把 ``tools/`` 下手工摆放的组件收编进托管库（见 :mod:`legacy_migration`），
   并把因此失效的手填工具路径清空——那些路径的优先级高于组件管理器，留着就会
   指向刚被删掉的文件。
2. 回收下载目录里的未完成下载。此前它只在组件页点「检查」时才跑，取消一个大文件
   之后直接关掉程序，残片就一直留在磁盘上。
3. 在组件发布锁内回收足够旧且带有本项目标记的 staging，并清除指针和 receipt
   都验证通过后的冗余托管包。未知目录、损坏指针和不完整 receipt 都保留。

整段都是尽力而为：任何一步失败都只记日志，绝不挡住程序启动。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

from subforge_app.local_data_paths import (
    COMPONENT_ACTIVE_DIR,
    COMPONENT_DOWNLOADS_DIR,
    COMPONENT_PACKAGES_DIR,
)

from .installer import maintain_component_packages
from .legacy_migration import MigrationReport, migrate_legacy_tools
from .service import prune_download_artifacts


_LOGGER = logging.getLogger(__name__)

#: 一次性提示的暂存处（B-14）。收编发生在 `MainWindow` 之前、且只在同一个进程里，
#: 所以不需要落盘：组件设置页建好之后取走一次，取走即清空，绝不重复弹。
_PENDING_MIGRATION_NOTICE: tuple[str, ...] = ()


def take_migration_notice() -> tuple[str, ...]:
    """取走本次启动收编产生的提示行，并清空。第二次调用返回空。"""

    global _PENDING_MIGRATION_NOTICE
    notice = _PENDING_MIGRATION_NOTICE
    _PENDING_MIGRATION_NOTICE = ()
    return notice


def _build_migration_notice(migration: MigrationReport) -> tuple[str, ...]:
    """把「导入并删除」与「作为冗余副本删除」写成用户能看懂的两类（B-14）。

    冗余副本是用户手工放在第二个旧路径下的那一份，它**没有**被导入托管库就被
    删掉了——这是既定行为，但用户有权知道具体删了哪些文件。
    """

    lines: list[str] = []
    for entry in migration.components:
        if entry.action not in {"imported", "cleaned"}:
            continue
        redundant = set(entry.redundant_removed)
        adopted = [path for path in entry.removed if path not in redundant]
        for path in adopted:
            lines.append(f"{entry.component_id}：已导入托管库并删除旧文件 {path}")
        for path in entry.redundant_removed:
            lines.append(f"{entry.component_id}：作为冗余副本删除（未导入） {path}")
    return tuple(lines)


@dataclass(frozen=True, slots=True)
class MaintenanceReport:
    migration: MigrationReport | None = None
    cleared_settings: tuple[str, ...] = ()
    pruned_downloads: tuple[Path, ...] = ()
    pruned_packages: tuple[Path, ...] = ()
    pruned_staging: tuple[Path, ...] = ()


def run_startup_maintenance(
    *,
    app_root: str | os.PathLike[str] | None = None,
    downloads_dir: str | os.PathLike[str] | None = None,
    packages_dir: str | os.PathLike[str] | None = None,
    active_dir: str | os.PathLike[str] | None = None,
) -> MaintenanceReport:
    """跑一遍启动维护，返回实际做了什么。异常不外抛。"""

    migration: MigrationReport | None = None
    cleared: tuple[str, ...] = ()
    try:
        migration = migrate_legacy_tools(app_root=app_root)
    except Exception:  # noqa: BLE001 - 维护失败不得挡住启动
        _LOGGER.exception("Legacy component migration failed")
    else:
        for entry in migration.components:
            if entry.action != "skipped":
                _LOGGER.info(
                    "Component %s migration: %s (removed %d legacy files, "
                    "%d of them redundant copies that were not imported)",
                    entry.component_id,
                    entry.action,
                    len(entry.removed),
                    len(entry.redundant_removed),
                )
        global _PENDING_MIGRATION_NOTICE
        _PENDING_MIGRATION_NOTICE = _build_migration_notice(migration)
        if migration.removed_paths:
            cleared = _clear_dangling_tool_paths()

    pruned: tuple[Path, ...] = ()
    try:
        pruned = tuple(
            prune_download_artifacts(
                Path(downloads_dir) if downloads_dir is not None else COMPONENT_DOWNLOADS_DIR
            )
        )
    except Exception:  # noqa: BLE001 - 同上
        _LOGGER.exception("Download cache pruning failed")
    else:
        if pruned:
            _LOGGER.info("Pruned %d unfinished download files", len(pruned))

    # Component locations are centralized in local_data_paths. Tests that need
    # isolated roots pass packages_dir and active_dir explicitly; app_root only
    # controls the legacy migration source tree.
    package_root = (
        Path(packages_dir) if packages_dir is not None else COMPONENT_PACKAGES_DIR
    )
    active_root = Path(active_dir) if active_dir is not None else COMPONENT_ACTIVE_DIR
    pruned_staging: tuple[Path, ...] = ()
    pruned_packages: tuple[Path, ...] = ()
    try:
        component_pruned = maintain_component_packages(
            packages_dir=package_root,
            active_dir=active_root,
        )
    except Exception:  # noqa: BLE001 - maintenance must not block launch
        _LOGGER.exception("Component package maintenance failed")
    else:
        pruned_staging = tuple(
            path for path in component_pruned if path.name.startswith(".i-")
        )
        pruned_packages = tuple(
            path for path in component_pruned if not path.name.startswith(".i-")
        )
        if pruned_staging:
            _LOGGER.info(
                "Reclaimed %d abandoned component staging directories",
                len(pruned_staging),
            )
        if pruned_packages:
            _LOGGER.info(
                "Pruned %d superseded component packages", len(pruned_packages)
            )
    return MaintenanceReport(
        migration=migration,
        cleared_settings=cleared,
        pruned_downloads=pruned,
        pruned_packages=pruned_packages,
        pruned_staging=pruned_staging,
    )


def _clear_dangling_tool_paths() -> tuple[str, ...]:
    # 延迟导入：组件核心不依赖在线视频那一侧，只有真的删过文件时才需要它。
    from media_source.settings import clear_dangling_tool_paths

    try:
        cleared = clear_dangling_tool_paths()
    except Exception:  # noqa: BLE001 - 设置清理失败不影响已完成的迁移
        _LOGGER.exception("Clearing dangling tool paths failed")
        return ()
    if cleared:
        _LOGGER.info("Cleared settings paths that no longer exist: %s", cleared)
    return cleared
