"""Background job runner with independent read/write lanes and progress signaling."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot

LANE_WRITE = "write"
LANE_REGISTRY = "registry"
LANE_CHECK = "check"
LANE_PROBE = "probe"


class _JobSignals(QObject):
    """Qt signals emitted by a background :class:`_Job` worker."""

    finished = Signal(object, object, object)
    progress = Signal(object, str)


class _Job(QRunnable):
    """Thread-pool runnable executing an arbitrary operation with optional progress reporting."""

    def __init__(self, operation: Callable[..., Any], *, with_progress: bool = False):
        """Wrap ``operation`` in a ``QRunnable``."""
        super().__init__()
        self.operation = operation
        self.with_progress = with_progress
        self.signals = _JobSignals()

    def _emit_progress(self, text: str) -> None:
        """Emit a progress text update back to the GUI thread."""
        self.signals.progress.emit(self, str(text or ""))

    def run(self) -> None:
        """Execute the operation on a worker thread and emit ``finished``."""
        try:
            if self.with_progress:
                result = self.operation(self._emit_progress)
            else:
                result = self.operation()
        except Exception as error:
            self.signals.finished.emit(self, None, str(error))
        else:
            self.signals.finished.emit(self, result, None)


@dataclass
class _JobRecord:
    """Metadata tracked for one active background job."""

    lane: str
    on_success: Callable[[Any], None] | None
    on_error: Callable[[str], None] | None
    silent: bool


class JobRunner(QObject):
    """Coordinate background tasks across non-blocking lanes without locking unrelated UI actions.

    Lanes:
    - ``write``: plugin install, update, batch update, local ZIP import.
    - ``registry``: fetching online ``registry.json``.
    - ``check``: single or batch update checks.
    - ``probe``: GitHub proxy latency probing.
    """

    lane_changed = Signal(str, bool)
    status_changed = Signal(str)

    def __init__(self, parent: QObject | None = None):
        """Initialize the job runner with empty lane registries."""
        super().__init__(parent)
        self._jobs: dict[_Job, _JobRecord] = {}
        self._lane_counts: dict[str, int] = {
            LANE_WRITE: 0,
            LANE_REGISTRY: 0,
            LANE_CHECK: 0,
            LANE_PROBE: 0,
        }
        self._disposed = False

    def is_lane_busy(self, lane: str) -> bool:
        """Return ``True`` if at least one job is currently running in ``lane``."""
        return self._lane_counts.get(lane, 0) > 0

    @property
    def write_busy(self) -> bool:
        """Return ``True`` when a plugin install/update write job is active."""
        return self.is_lane_busy(LANE_WRITE)

    @property
    def registry_busy(self) -> bool:
        """Return ``True`` when an online registry fetch is active."""
        return self.is_lane_busy(LANE_REGISTRY)

    @property
    def check_busy(self) -> bool:
        """Return ``True`` when an update check job is active."""
        return self.is_lane_busy(LANE_CHECK)

    @property
    def probe_busy(self) -> bool:
        """Return ``True`` when a proxy latency probe is active."""
        return self.is_lane_busy(LANE_PROBE)

    def start(
        self,
        lane: str,
        operation: Callable[..., Any],
        on_success: Callable[[Any], None] | None,
        *,
        on_error: Callable[[str], None] | None = None,
        busy_text: str = "",
        silent: bool = False,
        with_progress: bool = False,
    ) -> bool:
        """Submit ``operation`` to the global ``QThreadPool`` under ``lane``.

        Returns ``False`` if the runner is disposed.
        """
        if self._disposed:
            return False
        worker = _Job(operation, with_progress=with_progress)
        self._jobs[worker] = _JobRecord(
            lane=lane,
            on_success=on_success,
            on_error=on_error,
            silent=silent,
        )
        was_busy = self._lane_counts.get(lane, 0) > 0
        self._lane_counts[lane] = self._lane_counts.get(lane, 0) + 1
        if not was_busy:
            self.lane_changed.emit(lane, True)
        if busy_text and not silent:
            self.status_changed.emit(busy_text)

        worker.signals.progress.connect(self._on_job_progress)
        worker.signals.finished.connect(self._on_job_finished)
        QThreadPool.globalInstance().start(worker)
        return True

    @Slot(object, str)
    def _on_job_progress(self, worker: _Job, text: str) -> None:
        """Forward live progress text from an active non-silent worker."""
        if self._disposed:
            return
        record = self._jobs.get(worker)
        if record is not None and not record.silent and text:
            self.status_changed.emit(text)

    @Slot(object, object, object)
    def _on_job_finished(self, worker: _Job, result: Any, error: Any) -> None:
        """Finalize a completed worker on the GUI thread and invoke its callback."""
        record = self._jobs.pop(worker, None)
        if record is None:
            return
        lane = record.lane
        self._lane_counts[lane] = max(0, self._lane_counts.get(lane, 1) - 1)
        if self._disposed:
            return
        if self._lane_counts[lane] == 0:
            self.lane_changed.emit(lane, False)
        if not record.silent and not any(not r.silent for r in self._jobs.values()):
            self.status_changed.emit("")

        if error:
            if record.on_error is not None:
                record.on_error(str(error))
            return
        if record.on_success is not None:
            record.on_success(result)

    def dispose(self) -> None:
        """Mark the runner disposed so subsequent worker completions are ignored."""
        self._disposed = True
