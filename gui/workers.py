"""Background Qt workers and thread-safe BatchController bridging ResourceGovernor to UI."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal, Slot

from core.bundler import run_bundle
from core.governor import GovernorEvent, ResourceGovernor
from core.models import (
    BatchSummary,
    CompressionSettings,
    ExecMode,
    FileTask,
    ResourceMode,
    TaskStatus,
)
from core.router import build_task, run_batch
from core.utils import iter_input_files
from engines.base import probe_capabilities

_SCAN_BATCH_SIZE = 200


class CapabilityWorker(QObject):
    """GUI-thread QObject that probes binaries/NVENC on a background worker thread."""

    ready = Signal(object)

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self.run,
            name="sc-cap-probe",
            daemon=True,
        )
        self._thread.start()

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wait(self, timeout: float = 3.0) -> None:
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    @Slot()
    def run(self) -> None:
        caps = probe_capabilities(force=True)
        self.ready.emit(caps)


class ScanWorker(QObject):
    """GUI-thread QObject that scans directories & magic bytes on a background thread."""

    tasks_found = Signal(list)
    finished = Signal(int)

    def __init__(
        self,
        paths: list[Path],
        recursive: bool = True,
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self._paths = list(paths)
        self._recursive = recursive
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self.run,
            name="sc-file-scan",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._cancel.set()

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wait(self, timeout: float = 3.0) -> None:
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    @Slot()
    def run(self) -> None:
        batch: list[FileTask] = []
        total = 0
        for file_path, root in iter_input_files(self._paths, recursive=self._recursive):
            if self._cancel.is_set():
                break
            batch.append(build_task(file_path, root))
            total += 1
            if len(batch) >= _SCAN_BATCH_SIZE:
                self.tasks_found.emit(batch)
                batch = []
        if batch:
            self.tasks_found.emit(batch)
        self.finished.emit(total)


class BatchController(QObject):
    """Persistent GUI-thread QObject bridging ResourceGovernor events to Qt signals."""

    task_updated = Signal(int)
    state_changed = Signal(str)
    transition_started = Signal(str)
    mode_changed = Signal(str)
    progress = Signal(int, int)
    batch_finished = Signal(object)
    log = Signal(str)

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self._governor = ResourceGovernor(
            mode=ResourceMode.MEDIUM,
            on_event=self._on_governor_event,
        )
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._running = False
        self._done_ids: set[int] = set()
        self._total = 0

    @property
    def governor(self) -> ResourceGovernor:
        return self._governor

    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def request_mode(self, mode: ResourceMode) -> bool:
        return self._governor.request_mode(mode)

    def pause(self) -> None:
        self._governor.pause()

    def resume(self) -> None:
        self._governor.resume()

    def cancel(self) -> None:
        self._governor.cancel()

    def _on_governor_event(self, ev: GovernorEvent) -> None:
        if ev.kind == "state_changed":
            self.state_changed.emit(self._governor.status_text())
        elif ev.kind == "transition_started":
            target: ResourceMode = ev.data["target"]
            self.transition_started.emit(target.label)
            self.state_changed.emit(self._governor.status_text())
        elif ev.kind == "mode_changed":
            mode: ResourceMode = ev.data["mode"]
            self.mode_changed.emit(mode.value)
            self.state_changed.emit(self._governor.status_text())
        elif ev.kind == "nvenc_fallback":
            slots = ev.data.get("slots", 1)
            self.log.emit(
                f"NVIDIA NVENC session limit reached — gracefully lowered to {slots} GPU slot."
            )

    def start(
        self,
        tasks: list[FileTask],
        settings: CompressionSettings,
        exec_mode: ExecMode,
    ) -> bool:
        with self._lock:
            if self._running or not tasks:
                return False
            self._running = True
            self._done_ids = set()
            self._total = len(tasks)

        self.progress.emit(0, self._total)

        def _on_task_update(task: FileTask) -> None:
            self.task_updated.emit(task.id)
            terminal_individual = (
                TaskStatus.DONE,
                TaskStatus.SKIPPED_OPTIMAL,
                TaskStatus.SKIPPED_DISABLED,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
            )
            terminal_bundle = (
                TaskStatus.BUNDLED,
                TaskStatus.SKIPPED_OPTIMAL,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
            )
            terminals = (
                terminal_bundle if exec_mode == ExecMode.BUNDLE else terminal_individual
            )
            if task.status in terminals:
                with self._lock:
                    if task.id not in self._done_ids:
                        self._done_ids.add(task.id)
                        done_now = len(self._done_ids)
                        total_now = self._total
                    else:
                        done_now = -1
                        total_now = self._total
                if done_now >= 0:
                    self.progress.emit(done_now, total_now)

        def _worker() -> None:
            summary = BatchSummary(total=len(tasks))
            try:
                if exec_mode == ExecMode.BUNDLE:
                    summary = run_bundle(
                        tasks, settings, self._governor, on_update=_on_task_update
                    )
                else:
                    summary = run_batch(
                        tasks, settings, self._governor, on_update=_on_task_update
                    )
            except Exception as exc:
                self.log.emit(f"Batch error: {exc}")
            finally:
                with self._lock:
                    self._running = False
                    total_now = self._total
                self.progress.emit(total_now, total_now)
                self.state_changed.emit(self._governor.status_text())
                self.batch_finished.emit(summary)

        thread = threading.Thread(target=_worker, name="sc-gui-batch", daemon=True)
        self._thread = thread
        thread.start()
        return True
