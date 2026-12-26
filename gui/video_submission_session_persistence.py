"""GUI-thread snapshot capture with one ordered background writer."""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping

from PyQt5.QtCore import QObject, QRunnable, QThreadPool, QTimer, pyqtSignal as Signal

from subforge_app.video_submission_session_store import VideoSubmissionSessionStore


# Tests may replace this module-level factory before page construction. Production
# uses the owned one-thread QThreadPool below; no global Qt executor is patched.
DEFAULT_WRITER_DISPATCHER_FACTORY = None


class _WriteSignals(QObject):
    finished = Signal(object)


class _WriteTask(QRunnable):
    def __init__(self, store: VideoSubmissionSessionStore, snapshot: Mapping[str, object], revision: int):
        super().__init__()
        self.store = store
        self.snapshot = copy.deepcopy(dict(snapshot))
        self.revision = int(revision)
        self.signals = _WriteSignals()

    def run(self) -> None:
        try:
            result = self.store.save(self.snapshot, revision=self.revision)
        except Exception as error:  # persistence boundary must report, not lose dirty state
            result = error
        self.signals.finished.emit(result)


class _LoadTask(QRunnable):
    def __init__(self, store):
        super().__init__()
        self.store = store
        self.signals = _WriteSignals()

    def run(self):
        try:
            result = self.store.load()
        except Exception as error:
            result = error
        self.signals.finished.emit(result)


class VideoSubmissionSessionPersistence(QObject):
    """Debounce session snapshots and serialize writes in revision order."""

    saved = Signal(int)
    failed = Signal(str)
    state_changed = Signal()

    def __init__(
        self,
        store: VideoSubmissionSessionStore,
        *,
        debounce_ms: int = 350,
        writer_dispatcher: Callable[[Callable[[], object], Callable[[object], None]], object | None] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.store = store
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(max(0, int(debounce_ms)))
        self._timer.timeout.connect(self._start_writer)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        if writer_dispatcher is None and callable(DEFAULT_WRITER_DISPATCHER_FACTORY):
            writer_dispatcher = DEFAULT_WRITER_DISPATCHER_FACTORY()
        self._writer_dispatcher = writer_dispatcher
        self._revision = 0
        self._saved_revision = 0
        self._latest_snapshot: dict[str, object] | None = None
        self._in_flight_revision: int | None = None
        self._restoring = False
        self._closing = False
        self._last_error = ""
        self._failed_revision: int | None = None
        self._flush_callbacks: list[tuple[int, Callable[[bool], None]]] = []

    def load_async(self, callback):
        self._load_callback = callback
        if self._writer_dispatcher is not None:
            try:
                self._writer_dispatcher(self.store.load, self._on_load_finished)
            except Exception as error:
                self._on_load_finished(error)
        else:
            self._load_task = _LoadTask(self.store)
            self._load_task.signals.finished.connect(self._on_load_finished)
            self._pool.start(self._load_task)

    def _on_load_finished(self, result):
        callback, self._load_callback = self._load_callback, None
        self._load_task = None
        callback(result)

    @property
    def dirty(self) -> bool:
        return self._latest_snapshot is not None and self._saved_revision < self._revision

    @property
    def busy(self) -> bool:
        return self._restoring or self._in_flight_revision is not None or self.dirty or self._timer.isActive()

    @property
    def error(self) -> str:
        return self._last_error

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def saved_revision(self) -> int:
        return self._saved_revision

    def set_initial_revision(self, revision: int) -> None:
        self._revision = max(self._revision, int(revision))
        self._saved_revision = max(self._saved_revision, int(revision))

    def set_restoring(self, restoring: bool) -> None:
        self._restoring = bool(restoring)
        self.state_changed.emit()

    def mark_dirty(self, snapshot: Mapping[str, object]) -> int:
        if self._restoring:
            return self._revision
        self._latest_snapshot = copy.deepcopy(dict(snapshot))
        self._revision += 1
        self._last_error = ""
        self._failed_revision = None
        if not self._closing:
            self._timer.start()
        self.state_changed.emit()
        return self._revision

    def flush_async(self, callback: Callable[[bool], None] | None = None) -> int:
        """Stop debounce and resolve callback after the latest dirty revision."""
        self._timer.stop()
        target = self._revision
        if callback is not None:
            self._flush_callbacks.append((target, callback))
        if not self.dirty and self._in_flight_revision is None:
            self._resolve_callbacks(True)
        else:
            self._failed_revision = None  # an explicit flush permits one retry
            self._start_writer()
        self.state_changed.emit()
        return target

    def begin_closing(self) -> int:
        self._closing = True
        return self.flush_async()

    def cancel_closing(self) -> None:
        self._closing = False
        if self.dirty and not self._timer.isActive():
            self._timer.start()
        self.state_changed.emit()

    def retry(self) -> None:
        if self.dirty and not self._closing:
            self._last_error = ""
            self._failed_revision = None
            self._timer.start(0)

    def _start_writer(self) -> None:
        if (
            self._in_flight_revision is not None
            or self._restoring
            or not self.dirty
            or self._failed_revision == self._revision
        ):
            return
        snapshot = self._latest_snapshot
        if snapshot is None:
            return
        revision = self._revision
        self._in_flight_revision = revision
        if self._writer_dispatcher is not None:
            frozen = copy.deepcopy(snapshot)

            def operation():
                try:
                    return self.store.save(frozen, revision=revision)
                except Exception as error:
                    return error

            try:
                self._writer_dispatcher(operation, self._on_writer_finished)
            except Exception as error:
                self._on_writer_finished(error)
            self.state_changed.emit()
            return
        task = _WriteTask(self.store, snapshot, revision)
        # The slot belongs to this QObject and Qt delivers it on its thread; no
        # executor done-callback is allowed to touch UI state directly.
        task.signals.finished.connect(self._on_writer_finished)
        self._active_task = task
        self._pool.start(task)
        self.state_changed.emit()

    def _on_writer_finished(self, result: object) -> None:
        finished_revision = self._in_flight_revision
        self._in_flight_revision = None
        self._active_task = None
        if isinstance(result, Exception):
            self._last_error = str(result) or result.__class__.__name__
            self._failed_revision = finished_revision
            self.failed.emit(self._last_error)
        elif bool(getattr(result, "ok", False)):
            revision = int(getattr(result, "revision", finished_revision or 0))
            self._saved_revision = max(self._saved_revision, revision)
            self._last_error = ""
            self._failed_revision = None
            self.saved.emit(revision)
        else:
            self._last_error = str(getattr(result, "detail", "save failed") or "save failed")
            self._failed_revision = finished_revision
            self.failed.emit(self._last_error)

        if self.dirty and self._failed_revision != self._revision:
            # A newer capture arrived while the single writer was busy. It is
            # sent immediately after the older operation completes.
            self._start_writer()
        elif self._last_error:
            self._resolve_callbacks(False)
        else:
            self._resolve_callbacks(True)
        self.state_changed.emit()

    def _resolve_callbacks(self, success: bool) -> None:
        remaining: list[tuple[int, Callable[[bool], None]]] = []
        for target, callback in self._flush_callbacks:
            if target <= self._saved_revision or not success:
                try:
                    callback(success and target <= self._saved_revision)
                except Exception:
                    pass
            else:
                remaining.append((target, callback))
        self._flush_callbacks = remaining


__all__ = ["DEFAULT_WRITER_DISPATCHER_FACTORY", "VideoSubmissionSessionPersistence"]
