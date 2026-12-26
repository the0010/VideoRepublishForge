"""结构化翻译进度事件。

日志只用于展示，绝不再作为状态或进度数据源。进度必须来自这里定义的不可变
事件：每一条都带任务归属（``run_id`` + ``path``）和单任务递增的 ``sequence``，
GUI 才能在并发、失败、重试、切换文件和迟到信号下做出确定的取舍。

``phase`` 描述的是**任务**状态而不是某个批次的状态；批次位置由
``batch_index`` / ``total_batches`` 表达。重试与递归拆分只改 phase，不增加
``total_batches``。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

# 任务已完成切分，计数已按进度存储初始化（跳过的批次此时就已计入）。
PHASE_PLANNED = "planned"
# 任务正在跑：批次开始与批次落定都用这个 phase，区别只在计数。
PHASE_RUNNING = "running"
# 某个批次重试耗尽后进入递归拆分；总批次数不变。
PHASE_RETRYING = "retrying"
# 任务终态：正常结束（可能含失败批次）。
PHASE_SETTLED = "settled"
# 任务终态：用户取消。
PHASE_CANCELLED = "cancelled"

PHASES = (
    PHASE_PLANNED,
    PHASE_RUNNING,
    PHASE_RETRYING,
    PHASE_SETTLED,
    PHASE_CANCELLED,
)

#: 进入这些 phase 之后，该任务的一切迟到事件都必须被丢弃。
TERMINAL_PHASES = frozenset({PHASE_SETTLED, PHASE_CANCELLED})


@dataclass(frozen=True)
class TranslationProgress:
    """一次翻译任务的进度快照。

    计数单位是**字幕条数**而不是批次：批次数量会因递归拆分而失真，条数不会。

    - ``target_count``  本次任务需要落定的字幕条数。
    - ``settled_count`` 已落定条数（成功 + 失败），只增不减。
    - ``succeeded_count`` / ``failed_count`` 落定结果的拆分，二者互斥。
    """

    run_id: str = ""
    path: str = ""
    sequence: int = 0
    batch_index: int = 0
    total_batches: int = 0
    target_count: int = 0
    settled_count: int = 0
    succeeded_count: int = 0
    failed_count: int = 0
    duplicate_reused_count: int = 0
    phase: str = PHASE_RUNNING

    def stamp(self, run_id: str, path: str, sequence: int) -> "TranslationProgress":
        """补上任务归属信息。

        Translator 只知道自己的批次和计数，``run_id``/``path``/``sequence``
        由持有线程的 worker 填写。
        """
        return replace(self, run_id=run_id, path=path, sequence=sequence)

    @property
    def terminal(self) -> bool:
        return self.phase in TERMINAL_PHASES
