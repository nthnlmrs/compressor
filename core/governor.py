"""3-tier Resource Governor with atomic non-disruptive mode transitions."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from collections import deque
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Literal

import psutil

from core.models import (
    ExecContext,
    GovernorState,
    NvencSessionLimitError,
    ResourceMode,
    ResourceProfile,
    TaskCancelled,
)

# Windows process priority class flags (never HIGH or REALTIME to protect OS responsiveness)
WIN_IDLE_PRIORITY_CLASS = 0x00000040
WIN_BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
WIN_NORMAL_PRIORITY_CLASS = 0x00000020


def logical_cores() -> int:
    """Return the system's logical CPU thread count, defaulting safely to 2."""
    return psutil.cpu_count(logical=True) or os.cpu_count() or 2


def build_profile(mode: ResourceMode, cores: int | None = None) -> ResourceProfile:
    """Build an immutable ResourceProfile for the requested tier and core count."""
    c = max(1, cores if cores is not None else logical_cores())

    if mode == ResourceMode.LOW:
        cpu_workers = min(2, max(1, c // 4))
        return ResourceProfile(
            mode=ResourceMode.LOW,
            cpu_workers=cpu_workers,
            nvenc_slots=1,
            win_priority_class=WIN_IDLE_PRIORITY_CLASS,
            win_priority_name="IDLE_PRIORITY_CLASS",
            posix_nice=19,
            ffmpeg_threads=2,
            zstd_threads=min(2, cpu_workers),
        )

    if mode == ResourceMode.HIGH:
        cpu_workers = max(2, c - 1)
        return ResourceProfile(
            mode=ResourceMode.HIGH,
            cpu_workers=cpu_workers,
            nvenc_slots=2,
            win_priority_class=WIN_NORMAL_PRIORITY_CLASS,
            win_priority_name="NORMAL_PRIORITY_CLASS",
            posix_nice=0,
            ffmpeg_threads=max(2, c // 2),
            zstd_threads=max(2, c // 4),
        )

    # Default: ResourceMode.MEDIUM
    cpu_workers = max(2, c // 2)
    return ResourceProfile(
        mode=ResourceMode.MEDIUM,
        cpu_workers=cpu_workers,
        nvenc_slots=1,
        win_priority_class=WIN_BELOW_NORMAL_PRIORITY_CLASS,
        win_priority_name="BELOW_NORMAL_PRIORITY_CLASS",
        posix_nice=10,
        ffmpeg_threads=max(2, c // 4),
        zstd_threads=2,
    )


def priority_creationflags(profile: ResourceProfile) -> int:
    """Return Windows subprocess creationflags (no window, isolated group, priority)."""
    if sys.platform != "win32":
        return 0
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    create_new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    return create_no_window | create_new_group | profile.win_priority_class


def apply_child_priority(pid: int, profile: ResourceProfile) -> None:
    """Apply OS scheduling priority to a spawned child process via psutil."""
    try:
        proc = psutil.Process(pid)
        if sys.platform == "win32":
            if profile.mode == ResourceMode.LOW:
                prio = getattr(psutil, "IDLE_PRIORITY_CLASS", WIN_IDLE_PRIORITY_CLASS)
            elif profile.mode == ResourceMode.MEDIUM:
                prio = getattr(
                    psutil, "BELOW_NORMAL_PRIORITY_CLASS", WIN_BELOW_NORMAL_PRIORITY_CLASS
                )
            else:
                prio = getattr(psutil, "NORMAL_PRIORITY_CLASS", WIN_NORMAL_PRIORITY_CLASS)
            proc.nice(prio)
        else:
            proc.nice(profile.posix_nice)
    except (psutil.Error, OSError, PermissionError):
        pass


@dataclass
class Job:
    key: Any
    payload: Any
    resource: Literal["cpu", "gpu"] = "cpu"
    attempt: int = 0


@dataclass
class GovernorEvent:
    kind: str
    data: dict[str, Any] = field(default_factory=dict)


class ResourceGovernor:
    """State-machine controlled scheduler enforcing safe resource mode transitions.

    States:
        IDLE -> RUNNING -> TRANSITIONING -> RUNNING -> IDLE

    In-flight tasks always keep their immutable ResourceProfile snapshot and finish
    cleanly before the ThreadPoolExecutor and concurrency limits are rebuilt.
    """

    def __init__(
        self,
        mode: ResourceMode = ResourceMode.MEDIUM,
        cores: int | None = None,
        on_event: Callable[[GovernorEvent], None] | None = None,
    ) -> None:
        self._cond = threading.Condition()
        self._cores = cores
        self._on_event = on_event

        self._state: GovernorState = GovernorState.IDLE
        self._profile: ResourceProfile = build_profile(mode, cores)
        self._pending_mode: ResourceMode | None = None
        self._in_flight: int = 0
        self._cpu_active: int = 0
        self._gpu_active: int = 0
        self._paused: bool = False
        self._cancel_event = threading.Event()
        self._nvenc_override: int | None = None
        self._pending: deque[Job] = deque()
        self._executor: ThreadPoolExecutor | None = None
        self._executor_dirty: bool = False

    def _effective_nvenc_slots_locked(self) -> int:
        if self._nvenc_override is None:
            return self._profile.nvenc_slots
        return min(self._profile.nvenc_slots, self._nvenc_override)

    @property
    def state(self) -> GovernorState:
        with self._cond:
            return self._state

    @property
    def mode(self) -> ResourceMode:
        with self._cond:
            return self._profile.mode

    @property
    def profile(self) -> ResourceProfile:
        with self._cond:
            return self._profile

    @property
    def pending_mode(self) -> ResourceMode | None:
        with self._cond:
            return self._pending_mode

    @property
    def in_flight(self) -> int:
        with self._cond:
            return self._in_flight

    @property
    def paused(self) -> bool:
        with self._cond:
            return self._paused

    @property
    def is_locked(self) -> bool:
        with self._cond:
            return self._state == GovernorState.TRANSITIONING

    @property
    def effective_nvenc_slots(self) -> int:
        with self._cond:
            return self._effective_nvenc_slots_locked()

    @property
    def cancel_event(self) -> threading.Event:
        return self._cancel_event

    def status_text(self) -> str:
        with self._cond:
            if self._state == GovernorState.TRANSITIONING and self._pending_mode is not None:
                return (
                    f"Switching to {self._pending_mode.label} — "
                    "waiting for active tasks to finish..."
                )
            if self._state == GovernorState.IDLE:
                return f"IDLE ({self._profile.mode.label})"
            if self._paused:
                return f"PAUSED ({self._profile.mode.label})"
            return f"RUNNING ({self._profile.mode.label})"

    def _emit_all(self, events: list[GovernorEvent]) -> None:
        callback = self._on_event
        if callback is None or not events:
            return
        for ev in events:
            try:
                callback(ev)
            except Exception:
                pass

    def request_mode(self, mode: ResourceMode) -> bool:
        """Request a resource tier switch.

        Returns False if a transition is already in progress (selector locked).
        Applies immediately when IDLE or when RUNNING with zero in-flight tasks;
        otherwise enters TRANSITIONING and drains in-flight tasks safely.
        """
        events: list[GovernorEvent] = []
        with self._cond:
            if self._state == GovernorState.TRANSITIONING:
                return False
            if mode == self._profile.mode and self._pending_mode is None:
                return True

            if self._state == GovernorState.IDLE:
                self._profile = build_profile(mode, self._cores)
                self._nvenc_override = None
                events.append(GovernorEvent("mode_changed", {"mode": mode}))
                events.append(
                    GovernorEvent(
                        "state_changed",
                        {"state": self._state, "mode": mode, "paused": self._paused},
                    )
                )
            elif self._in_flight == 0:
                events.append(GovernorEvent("transition_started", {"target": mode}))
                self._profile = build_profile(mode, self._cores)
                self._nvenc_override = None
                self._executor_dirty = True
                events.append(GovernorEvent("mode_changed", {"mode": mode}))
                events.append(
                    GovernorEvent(
                        "state_changed",
                        {"state": self._state, "mode": mode, "paused": self._paused},
                    )
                )
                self._cond.notify_all()
            else:
                self._state = GovernorState.TRANSITIONING
                self._pending_mode = mode
                events.append(
                    GovernorEvent(
                        "state_changed",
                        {
                            "state": self._state,
                            "mode": self._profile.mode,
                            "paused": self._paused,
                        },
                    )
                )
                events.append(GovernorEvent("transition_started", {"target": mode}))
                self._cond.notify_all()

        self._emit_all(events)
        return True

    def pause(self) -> None:
        events: list[GovernorEvent] = []
        with self._cond:
            if self._state != GovernorState.IDLE and not self._paused:
                self._paused = True
                events.append(GovernorEvent("paused", {}))
                events.append(
                    GovernorEvent(
                        "state_changed",
                        {
                            "state": self._state,
                            "mode": self._profile.mode,
                            "paused": True,
                        },
                    )
                )
                self._cond.notify_all()
        self._emit_all(events)

    def resume(self) -> None:
        events: list[GovernorEvent] = []
        with self._cond:
            if self._paused:
                self._paused = False
                events.append(GovernorEvent("resumed", {}))
                events.append(
                    GovernorEvent(
                        "state_changed",
                        {
                            "state": self._state,
                            "mode": self._profile.mode,
                            "paused": False,
                        },
                    )
                )
                self._cond.notify_all()
        self._emit_all(events)

    def cancel(self) -> None:
        events: list[GovernorEvent] = []
        with self._cond:
            if not self._cancel_event.is_set():
                self._cancel_event.set()
                events.append(GovernorEvent("cancel_requested", {}))
                self._cond.notify_all()
        self._emit_all(events)

    def _pick_next_job_locked(self) -> Job | None:
        cpu_free = self._cpu_active < self._profile.cpu_workers
        gpu_free = self._gpu_active < self._effective_nvenc_slots_locked()
        for idx, job in enumerate(self._pending):
            if job.resource == "gpu":
                if gpu_free:
                    del self._pending[idx]
                    return job
            else:
                if cpu_free:
                    del self._pending[idx]
                    return job
        return None

    def run(
        self,
        jobs: Iterable[Job],
        execute: Callable[[Job, ExecContext], None],
        on_job_cancelled: Callable[[Job], None] | None = None,
    ) -> bool:
        """Execute a batch of jobs synchronously on the calling thread.

        Returns True if the batch ran to completion, False if cancelled.
        """
        start_events: list[GovernorEvent] = []
        with self._cond:
            if self._state != GovernorState.IDLE:
                raise RuntimeError("ResourceGovernor is already running a batch")
            self._cancel_event.clear()
            self._paused = False
            self._nvenc_override = None
            self._in_flight = 0
            self._cpu_active = 0
            self._gpu_active = 0
            self._pending = deque(jobs)
            self._executor_dirty = False
            self._state = GovernorState.RUNNING
            max_workers = self._profile.cpu_workers + self._profile.nvenc_slots
            self._executor = ThreadPoolExecutor(
                max_workers=max_workers,
                thread_name_prefix="sc-worker",
            )
            start_events.append(
                GovernorEvent(
                    "state_changed",
                    {
                        "state": self._state,
                        "mode": self._profile.mode,
                        "paused": False,
                    },
                )
            )
        self._emit_all(start_events)

        def _worker(job: Job, ctx: ExecContext) -> None:
            worker_events: list[GovernorEvent] = []
            requeued = False
            err: Exception | None = None
            cancelled_exc = False
            try:
                execute(job, ctx)
            except NvencSessionLimitError as exc:
                if job.attempt == 0 and not self._cancel_event.is_set():
                    with self._cond:
                        self._nvenc_override = 1
                        job.attempt += 1
                        self._pending.appendleft(job)
                        worker_events.append(
                            GovernorEvent(
                                "nvenc_fallback",
                                {"slots": self._effective_nvenc_slots_locked()},
                            )
                        )
                    requeued = True
                else:
                    err = exc
            except TaskCancelled:
                cancelled_exc = True
            except Exception as exc:
                err = exc
            finally:
                with self._cond:
                    self._in_flight -= 1
                    if job.resource == "gpu":
                        self._gpu_active -= 1
                    else:
                        self._cpu_active -= 1
                    if not requeued:
                        if cancelled_exc:
                            worker_events.append(
                                GovernorEvent("task_cancelled", {"job": job})
                            )
                        else:
                            worker_events.append(
                                GovernorEvent(
                                    "task_finished",
                                    {"job": job, "error": err},
                                )
                            )
                    self._cond.notify_all()
            self._emit_all(worker_events)

        try:
            while True:
                cancelled_jobs: list[Job] = []
                rebuild_info: tuple[ThreadPoolExecutor | None, ResourceProfile, bool] | None = None
                dispatch_info: tuple[ThreadPoolExecutor, Job, ExecContext] | None = None
                should_break = False

                with self._cond:
                    # 1. Cancellation path: drain pending queue, wait for in-flight tasks.
                    if self._cancel_event.is_set():
                        if self._pending:
                            cancelled_jobs = list(self._pending)
                            self._pending.clear()
                        elif self._in_flight == 0:
                            should_break = True
                        else:
                            self._cond.wait(timeout=0.25)

                    # 2. Completion check.
                    elif not self._pending and self._in_flight == 0:
                        should_break = True

                    # 3. Safe atomic transition or idle executor rebuild.
                    elif (
                        self._state == GovernorState.TRANSITIONING
                        or self._executor_dirty
                    ) and self._in_flight == 0:
                        was_transitioning = self._state == GovernorState.TRANSITIONING
                        target_mode = (
                            self._pending_mode
                            if was_transitioning and self._pending_mode is not None
                            else self._profile.mode
                        )
                        new_profile = build_profile(target_mode, self._cores)
                        old_exec = self._executor
                        self._executor = None
                        rebuild_info = (old_exec, new_profile, was_transitioning)

                    # 4. Dispatch next eligible job when RUNNING and not paused.
                    elif self._state == GovernorState.RUNNING and not self._paused:
                        job = self._pick_next_job_locked()
                        if job is not None and self._executor is not None:
                            self._in_flight += 1
                            if job.resource == "gpu":
                                self._gpu_active += 1
                            else:
                                self._cpu_active += 1
                            ctx = ExecContext(
                                profile=self._profile,
                                cancel_event=self._cancel_event,
                                attempt=job.attempt,
                                job_key=job.key,
                            )
                            dispatch_info = (self._executor, job, ctx)
                        else:
                            self._cond.wait(timeout=0.25)

                    # 5. Waiting (paused, transitioning with active tasks, or saturated).
                    else:
                        self._cond.wait(timeout=0.25)

                if cancelled_jobs:
                    cancel_events: list[GovernorEvent] = []
                    for cj in cancelled_jobs:
                        if on_job_cancelled is not None:
                            try:
                                on_job_cancelled(cj)
                            except Exception:
                                pass
                        cancel_events.append(
                            GovernorEvent("task_cancelled", {"job": cj})
                        )
                    self._emit_all(cancel_events)
                    continue

                if rebuild_info is not None:
                    old_exec, new_profile, was_transitioning = rebuild_info
                    if old_exec is not None:
                        old_exec.shutdown(wait=True)
                    new_exec = ThreadPoolExecutor(
                        max_workers=new_profile.cpu_workers + new_profile.nvenc_slots,
                        thread_name_prefix="sc-worker",
                    )
                    transition_events: list[GovernorEvent] = []
                    with self._cond:
                        self._executor = new_exec
                        self._executor_dirty = False
                        if was_transitioning:
                            self._profile = new_profile
                            self._pending_mode = None
                            self._nvenc_override = None
                            self._state = GovernorState.RUNNING
                            transition_events.append(
                                GovernorEvent("mode_changed", {"mode": new_profile.mode})
                            )
                            transition_events.append(
                                GovernorEvent(
                                    "state_changed",
                                    {
                                        "state": GovernorState.RUNNING,
                                        "mode": new_profile.mode,
                                        "paused": self._paused,
                                    },
                                )
                            )
                        self._cond.notify_all()
                    self._emit_all(transition_events)
                    continue

                if dispatch_info is not None:
                    executor, job, ctx = dispatch_info
                    self._emit_all([GovernorEvent("task_started", {"job": job})])
                    executor.submit(_worker, job, ctx)
                    continue

                if should_break:
                    break
        finally:
            with self._cond:
                exec_to_close = self._executor
                self._executor = None
            if exec_to_close is not None:
                exec_to_close.shutdown(wait=True)

            end_events: list[GovernorEvent] = []
            with self._cond:
                if self._pending_mode is not None:
                    target = self._pending_mode
                    self._profile = build_profile(target, self._cores)
                    self._pending_mode = None
                    self._nvenc_override = None
                    end_events.append(GovernorEvent("mode_changed", {"mode": target}))
                self._state = GovernorState.IDLE
                self._paused = False
                self._executor_dirty = False
                was_cancelled = self._cancel_event.is_set()
                end_events.append(
                    GovernorEvent(
                        "state_changed",
                        {
                            "state": GovernorState.IDLE,
                            "mode": self._profile.mode,
                            "paused": False,
                        },
                    )
                )
                end_events.append(
                    GovernorEvent("batch_finished", {"cancelled": was_cancelled})
                )
                self._cond.notify_all()
            self._emit_all(end_events)

        return not was_cancelled
