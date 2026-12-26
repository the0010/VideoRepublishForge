"""Run the product's translation worker and report everything as plain events.

``gui.worker.BatchTranslateWorker`` is the same worker the Qt front end uses: it
only depends on ``QtCore.QThread``, request limiting, the term tables and the
frozen ``TranslationRunSnapshot``. This adapter starts it for a set of frozen
``TranslationInput`` objects and converts its Qt signals into tuples handed to a
``sink`` callable. The sink only enqueues; the authoritative documents are
changed later, on the host thread, by the translation domain's ``tick``.

The module imports ``gui.worker`` lazily so importing the application package
never pulls the worker's dependencies (and never any Widgets).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

Sink = Callable[[tuple], None]


@dataclass(frozen=True)
class RunSpec:
    """Everything one run needs, frozen on the host thread before the worker starts."""

    paths: Sequence[str]
    inputs: Mapping[str, Any]  # path -> TranslationInput
    snapshot: Any  # TranslationRunSnapshot


class BatchTranslationRunner:
    """Owns exactly one ``BatchTranslateWorker``."""

    def __init__(self, sink: Sink) -> None:
        self._sink = sink
        self._worker: Any = None

    def start(self, spec: RunSpec) -> None:
        from gui.worker import BatchTranslateWorker

        sink = self._sink
        worker = BatchTranslateWorker(
            list(spec.paths),
            snapshot=spec.snapshot,
            task_inputs=dict(spec.inputs),
            max_workers=spec.snapshot.max_workers,
            accept_live_inputs=True,
        )
        worker.log_signal.connect(lambda text: sink(("log", str(text))))
        worker.progress_signal.connect(lambda event: sink(("progress", event)))
        worker.batch_signal.connect(lambda payload: sink(("batch", payload)))
        worker.file_start_signal.connect(lambda path: sink(("file_start", str(path))))
        worker.file_done_signal.connect(
            lambda path, translations, error, result: sink(("file_done", str(path), translations, str(error or ""), result))
        )
        worker.finished_signal.connect(lambda results, stopped=False: sink(("finished", bool(stopped))))
        worker.error_signal.connect(lambda text: sink(("error", str(text))))
        worker.finished.connect(lambda: sink(("thread_finished",)))
        self._worker = worker
        worker.start()

    def request_stop(self) -> None:
        worker = self._worker
        if worker is not None:
            worker.request_stop()

    def add_inputs(self, inputs: Sequence[Any]) -> int:
        """Queue files that joined the running batch (T08); returns how many the worker accepted."""
        worker = self._worker
        return int(worker.add_inputs(list(inputs))) if worker is not None else 0

    def prioritize_input(self, task_input: Any) -> bool:
        """Move a waiting file to the front of the queue (T09)."""
        worker = self._worker
        return bool(worker.prioritize_input(task_input)) if worker is not None else False

    def pause_paths(self, paths: Sequence[str]) -> None:
        """Pause only the given files; the others keep running (T07)."""
        worker = self._worker
        if worker is not None:
            worker.request_pause_paths(tuple(paths))

    def is_running(self) -> bool:
        worker = self._worker
        return bool(worker is not None and worker.isRunning())

    def wait(self, timeout_ms: int) -> bool:
        worker = self._worker
        return True if worker is None else bool(worker.wait(timeout_ms))
