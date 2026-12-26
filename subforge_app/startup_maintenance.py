"""GUI-free production start-up maintenance shared by every front end.

Both the Qt entry (``main.py``) and the WinUI host call this one function, so
the order can never drift between them. It must run **after** single-instance
ownership has been acquired and **before** anything reads the user's settings
or components.
"""

from __future__ import annotations

import logging

from subforge_app import performance_trace


def run_startup_maintenance_steps() -> None:
    """搬迁根目录用户数据、收编旧组件、回收未完成的下载；失败只记日志，不挡启动。

    两步的先后不能反过来。用户数据搬迁必须排在组件维护之前：组件收编删掉旧文件
    之后会调用 `media_source.settings.clear_dangling_tool_paths` 清理失效的手填
    路径，那一步会读写用户设置——若此时快照还在旧位置没搬走，写回的就是新位置的
    一份空设置，用户的配置在同一次启动里被自己覆盖掉。
    """

    from subforge_app.components.maintenance import run_startup_maintenance
    from subforge_app.user_data_migration import relocate_root_user_data

    logger = logging.getLogger(__name__)
    try:
        with performance_trace.span("startup.user_data_migration"):
            relocate_root_user_data()
    except Exception:  # noqa: BLE001 - 搬迁不是启动的前置条件
        logger.exception("用户数据搬迁失败，跳过后继续启动")
    try:
        with performance_trace.span("startup.component_maintenance"):
            run_startup_maintenance()
    except Exception:  # noqa: BLE001 - 维护永远不是启动的前置条件
        logger.exception("启动维护失败，跳过后继续启动")
