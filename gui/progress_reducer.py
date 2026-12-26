"""把结构化进度事件折叠成一个可直接渲染的视图。

刻意不依赖 Qt：进度的全部判断（丢弃旧 run、丢弃乱序、拒绝终态后的迟到事件、
跨文件聚合）都是纯函数式的状态机，可以独立于界面测试。

规则（对应计划中的不变量）：

1. 事件必须属于当前 run，否则丢弃；
2. 同一任务的 ``sequence`` 必须严格递增，否则丢弃；
3. 任务进入终态后拒绝一切后续 progress；
4. 顶部进度永远是整批的聚合，不随当前选中文件变化；
5. 取消保留真实比例，绝不补成 100%。
6. 百分比始终对应当前整批的 settled/target，新增任务时按新分母重新计算。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from subforge_app.progress_events import (
    PHASE_CANCELLED,
    PHASE_PLANNED,
    TERMINAL_PHASES,
    TranslationProgress,
)


@dataclass
class TaskProgress:
    """单个文件在本次 run 中的进度。"""

    path: str
    sequence: int = 0
    batch_index: int = 0
    total_batches: int = 0
    target_count: int = 0
    #: 已有译文中不属于 worker 本次目标的条数；与事件计数互不重叠。
    succeeded_baseline: int = 0
    settled_count: int = 0
    succeeded_count: int = 0
    failed_count: int = 0
    #: 出现过失败的批次数量（由 failed_count 的每一次抬升推断）。
    failed_batches: int = 0
    phase: str = PHASE_PLANNED
    terminal: bool = False
    cancelled: bool = False


@dataclass(frozen=True)
class ProgressView:
    """渲染需要的一切；调用方不再自己算百分比。"""

    percent: int
    label: str
    target_count: int
    settled_count: int
    succeeded_count: int
    failed_count: int
    failed_batches: int
    task_count: int
    active: bool


def _clamp_percent(value: int) -> int:
    return max(0, min(100, value))


class ProgressReducer:
    def __init__(self) -> None:
        self._run_id: Optional[str] = None
        self._tasks: Dict[str, TaskProgress] = {}
        self._order: List[str] = []
        self._recent_path: Optional[str] = None

    @property
    def run_id(self) -> Optional[str]:
        return self._run_id

    def reset(self) -> None:
        self._run_id = None
        self._tasks = {}
        self._order = []
        self._recent_path = None

    def begin_run(
        self,
        run_id: str,
        expected: Optional[Dict[str, int]] = None,
        succeeded_baselines: Optional[Dict[str, int]] = None,
        initial_succeeded_counts: Optional[Dict[str, int]] = None,
    ) -> None:
        """开始一次新的 run，并预登记每个文件的字幕条数。

        预登记开工时已知的文件，确保初始比例包含整批工作量。运行中加入文件时，
        总体比例按更新后的分母重新计算。

        ``succeeded_baselines`` 只含本次目标之外的已有译文，才能与事件相加。
        ``initial_succeeded_counts`` 可包含目标内的断点译文，仅用于初始化；
        后续事件已累计这些译文，不能再次相加。
        """
        self.reset()
        self._run_id = run_id
        for path, count in (expected or {}).items():
            task = self._task_for(path)
            task.target_count = max(0, int(count or 0))
            baseline = max(0, int((succeeded_baselines or {}).get(path, 0) or 0))
            if task.target_count:
                baseline = min(baseline, task.target_count)
            initial = max(
                baseline,
                int((initial_succeeded_counts or {}).get(path, 0) or 0),
            )
            if task.target_count:
                initial = min(initial, task.target_count)
            task.succeeded_baseline = baseline
            task.succeeded_count = initial
            task.settled_count = initial

    def _task_for(self, path: str) -> TaskProgress:
        task = self._tasks.get(path)
        if task is None:
            task = TaskProgress(path=path)
            self._tasks[path] = task
            self._order.append(path)
        return task

    def register_task(
        self,
        path: str,
        target_count: int,
        succeeded_baseline: int = 0,
        *,
        initial_succeeded_count: int = 0,
    ) -> None:
        """Register a file added to a live batch before its first event."""
        task = self._task_for(path)
        target = max(0, int(target_count or 0))
        baseline = max(0, int(succeeded_baseline or 0))
        if target:
            baseline = min(baseline, target)
        initial = max(baseline, int(initial_succeeded_count or 0))
        if target:
            initial = min(initial, target)
        task.target_count = max(task.target_count, target)
        task.succeeded_baseline = max(task.succeeded_baseline, baseline)
        task.succeeded_count = max(task.succeeded_count, initial)
        task.settled_count = max(task.settled_count, initial)

    def unregister_task(self, path: str) -> bool:
        """Roll back a live-batch registration that was never queued."""
        task = self._tasks.get(path)
        if task is None or task.sequence or task.terminal:
            return False
        self._tasks.pop(path, None)
        self._order = [registered for registered in self._order if registered != path]
        if self._recent_path == path:
            self._recent_path = None
        return True

    def apply(self, event: object) -> bool:
        """吸收一条事件；返回是否真的改变了状态（决定要不要重绘）。"""
        if not isinstance(event, TranslationProgress):
            return False
        if not event.path:
            return False
        if self._run_id is not None and event.run_id != self._run_id:
            return False
        if self._run_id is None and event.run_id:
            # 没有人显式开过 run（例如测试或旧入口）：以第一条事件为准。
            self._run_id = event.run_id

        task = self._task_for(event.path)
        if task.terminal:
            return False
        if event.sequence <= task.sequence:
            return False
        task.sequence = event.sequence

        if event.failed_count > task.failed_count:
            task.failed_batches += 1
        task.target_count = max(task.target_count, event.target_count)
        task.total_batches = max(task.total_batches, event.total_batches)
        # 批次序号同样只增：迟到事件不得让"批次 8/12"退回"批次 3/12"。
        task.batch_index = min(
            max(task.batch_index, event.batch_index),
            task.total_batches or event.batch_index,
        )
        succeeded = max(
            task.succeeded_count,
            task.succeeded_baseline + event.succeeded_count,
        )
        if task.target_count:
            succeeded = min(succeeded, task.target_count)
        task.succeeded_count = succeeded
        # 后续批次的上下文修订或重复字幕复用可以救回失败 ID。
        # 新序号事件是完整快照，失败数不能只增不减。
        task.failed_count = max(0, event.failed_count)
        settled = max(
            task.settled_count,
            task.succeeded_baseline + event.settled_count,
        )
        if task.target_count:
            settled = min(settled, task.target_count)
        task.settled_count = settled
        task.phase = event.phase
        if event.phase in TERMINAL_PHASES:
            task.terminal = True
            task.cancelled = event.phase == PHASE_CANCELLED
        self._recent_path = event.path
        return True

    def settle(
        self,
        path: str,
        *,
        target_count: Optional[int] = None,
        succeeded_count: Optional[int] = None,
        failed_count: Optional[int] = None,
        cancelled: bool = False,
    ) -> bool:
        """由 GUI 宣告某个任务已终结（file_done / finished 到达）。

        进度事件和完成信号来自不同线程，谁先到没有保证；因此完成信号是终态的
        权威来源，它落地之后该任务的一切迟到 progress 都会被丢弃。

        取消时调用方应传 ``failed_count=0``：未处理的字幕不是失败，把它们算进
        落定数会让取消瞬间变成 100%。
        """
        if not path:
            # ``apply()`` 一开头就有 `if not event.path: return False`，settle 却
            # 没有这道闸：`_task_for("")` 会新建一条 path="" 的幽灵任务并计入
            # `_order`，它的 target_count 进了总体分母，顶部进度条被静默稀释。
            return False
        task = self._task_for(path)
        if task.terminal and task.cancelled and not cancelled:
            # 不变量 3 与 5：取消是终态。``apply()`` 在 `if task.terminal` 那行已经
            # 挡住了迟到的 progress，settle 过去却完全没有这道闸——一次迟到的
            # 非取消 settle 会抹掉取消标记、并把「取消时的真实比例」补成 100%。
            return False
        if target_count is not None:
            task.target_count = max(task.target_count, int(target_count))
        if succeeded_count is not None:
            task.succeeded_count = max(task.succeeded_count, int(succeeded_count))
            if task.target_count:
                task.succeeded_count = min(task.succeeded_count, task.target_count)
        if failed_count is not None:
            task.failed_count = max(0, int(failed_count))
        settled = task.succeeded_count + (0 if cancelled else task.failed_count)
        settled = max(task.settled_count, settled)
        if task.target_count:
            settled = min(settled, task.target_count)
        task.settled_count = settled
        task.terminal = True
        task.cancelled = cancelled
        task.phase = PHASE_CANCELLED if cancelled else task.phase
        if task.total_batches:
            task.batch_index = task.total_batches
        self._recent_path = path
        return True

    def task(self, path: str) -> Optional[TaskProgress]:
        return self._tasks.get(path)

    def tasks(self) -> Iterable[TaskProgress]:
        return [self._tasks[path] for path in self._order]

    @property
    def active(self) -> bool:
        """还有任务没走到终态。"""
        return any(not task.terminal for task in self._tasks.values())

    def view(self, active_path: Optional[str] = None) -> ProgressView:
        """聚合出顶部进度条与标签。

        百分比按**整批**的字幕条数聚合，与当前选中哪个文件无关；标签额外附带
        最近活动的文件，方便定位，但它只是附注，不改变分母。
        """
        tasks = list(self.tasks())
        target = sum(task.target_count for task in tasks)
        settled = sum(min(task.settled_count, task.target_count or task.settled_count)
                      for task in tasks)
        succeeded = sum(task.succeeded_count for task in tasks)
        failed = sum(task.failed_count for task in tasks)
        failed_batches = sum(task.failed_batches for task in tasks if task.failed_count)

        percent = _clamp_percent(settled * 100 // target) if target else 0

        parts: List[str] = []
        if len(tasks) > 1:
            parts.append(f"总体 {settled}/{target} 条 ({percent}%)")
        recent = None
        if active_path is not None:
            recent = self._tasks.get(active_path)
        if recent is None and self._recent_path is not None:
            recent = self._tasks.get(self._recent_path)
        if recent is None and tasks:
            recent = tasks[0]
        if recent is not None:
            name = Path(recent.path).name if recent.path else ""
            if recent.total_batches:
                detail = f"批次 {recent.batch_index}/{recent.total_batches}"
            else:
                detail = f"{recent.settled_count}/{recent.target_count} 条"
            if len(tasks) > 1:
                parts.append(f"{name} {detail}")
            else:
                parts.append(f"{name} {detail} ({percent}%)".strip())
        if failed_batches:
            parts.append(f"失败 {failed_batches} 批")

        return ProgressView(
            percent=percent,
            label=" | ".join(part for part in parts if part),
            target_count=target,
            settled_count=settled,
            succeeded_count=succeeded,
            failed_count=failed,
            failed_batches=failed_batches,
            task_count=len(tasks),
            active=self.active,
        )
