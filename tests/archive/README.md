# tests/archive —— 归档用例（不参与收集）

这里放的是**目标代码已被删掉**、因而不可能再通过的历史用例。文件名一律去掉
`test_` 前缀，pytest 的默认 `python_files = test_*.py` 就不会收集它们；留着是为了
日后追查「当年那条故障到底是怎么被钉住的」。

| 文件 | 原名 | 归档原因 |
|---|---|---|
| `frameless_frame_sync_archived.py` | `tests/test_frameless_frame_sync.py`（81 条） | 测的是自研无边框层的边框失步哨兵与夹取链路（`_frame_desync` / `_resync_native_frame` / `_clamp_normal_geometry` 等约 30 个方法）。迁移计划阶段 2 已把整层删除，改用标准 Windows 标题栏，模块导入期即 `AttributeError`。窗口几何持久化那几条通用断言已抽到 `tests/test_window_state_persistence.py` 保留 |
| `frameless_leftovers_from_test_all_archived.py` | `tests/test_all.py` 里的 6 条 | 同一类遗留：`_refresh_windows_frame`（2 条）、`_schedule_frame_resync`、`_resync_native_frame`、初次 show 刷边框、以及 `_restore_window_state` 的「夹回可用区」。前四项的函数已删；夹取那条是**有意**去掉的行为（标准标题栏由系统管边框，窗口不会漂出屏幕），不是回归。摘出来只为留档，是片段不是可运行模块（没有 import，ruff 会报一串 F821，正常） |

归档文件内容保持 PySide6 时代的原样（含 `from PySide6.QtCore import ...`），**故意不换绑定**——
它们不再运行，换了只会让人误以为还能跑。
