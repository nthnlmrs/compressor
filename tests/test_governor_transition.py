"""Automated tests for ResourceGovernor profiles and atomic safe mode transitions."""

from __future__ import annotations

import threading
import time

from core.governor import (
    GovernorEvent,
    Job,
    ResourceGovernor,
    build_profile,
)
from core.models import (
    ExecContext,
    GovernorState,
    NvencSessionLimitError,
    ResourceMode,
)

WIN_HIGH_PRIORITY_CLASS = 0x00000080
WIN_REALTIME_PRIORITY_CLASS = 0x00000100


def test_profile_math_and_safe_priorities() -> None:
    low8 = build_profile(ResourceMode.LOW, cores=8)
    med8 = build_profile(ResourceMode.MEDIUM, cores=8)
    high8 = build_profile(ResourceMode.HIGH, cores=8)

    assert low8.cpu_workers == 2 and low8.nvenc_slots == 1
    assert med8.cpu_workers == 4 and med8.nvenc_slots == 1
    assert high8.cpu_workers == 7 and high8.nvenc_slots == 2

    assert low8.win_priority_name == "IDLE_PRIORITY_CLASS" and low8.posix_nice == 19
    assert med8.win_priority_name == "BELOW_NORMAL_PRIORITY_CLASS" and med8.posix_nice == 10
    assert high8.win_priority_name == "NORMAL_PRIORITY_CLASS" and high8.posix_nice == 0

    low2 = build_profile(ResourceMode.LOW, cores=2)
    med2 = build_profile(ResourceMode.MEDIUM, cores=2)
    high2 = build_profile(ResourceMode.HIGH, cores=2)
    assert low2.cpu_workers == 1 and low2.nvenc_slots == 1
    assert med2.cpu_workers == 2 and med2.nvenc_slots == 1
    assert high2.cpu_workers == 2 and high2.nvenc_slots == 2

    for prof in (low8, med8, high8, low2, med2, high2):
        assert prof.win_priority_class not in (
            WIN_HIGH_PRIORITY_CLASS,
            WIN_REALTIME_PRIORITY_CLASS,
        )


def test_idle_mode_switch_applies_immediately() -> None:
    events: list[GovernorEvent] = []
    gov = ResourceGovernor(mode=ResourceMode.MEDIUM, cores=8, on_event=events.append)

    assert gov.state == GovernorState.IDLE
    assert gov.mode == ResourceMode.MEDIUM
    assert gov.request_mode(ResourceMode.HIGH) is True
    assert gov.mode == ResourceMode.HIGH
    assert gov.state == GovernorState.IDLE
    assert any(
        ev.kind == "mode_changed" and ev.data.get("mode") == ResourceMode.HIGH
        for ev in events
    )


def test_safe_atomic_transition_drains_in_flight_before_reconfiguring() -> None:
    events: list[GovernorEvent] = []
    events_lock = threading.Lock()

    def _on_event(ev: GovernorEvent) -> None:
        with events_lock:
            events.append(ev)

    gov = ResourceGovernor(mode=ResourceMode.MEDIUM, cores=4, on_event=_on_event)
    assert gov.profile.cpu_workers == 2

    job_count = 5
    jobs = [Job(key=i, payload=i, resource="cpu") for i in range(job_count)]
    started_events = {i: threading.Event() for i in range(job_count)}
    release_events = {i: threading.Event() for i in range(job_count)}

    state_lock = threading.Lock()
    started_order: list[int] = []
    seen_modes: dict[int, ResourceMode] = {}
    active_now = 0
    max_conc_before_switch = 0
    switched_flag = threading.Event()

    def _execute(job: Job, ctx: ExecContext) -> None:
        nonlocal active_now, max_conc_before_switch
        with state_lock:
            active_now += 1
            if not switched_flag.is_set():
                max_conc_before_switch = max(max_conc_before_switch, active_now)
            started_order.append(job.key)
            seen_modes[job.key] = ctx.profile.mode
        started_events[job.key].set()
        assert release_events[job.key].wait(timeout=10.0)
        with state_lock:
            active_now -= 1

    runner_result: list[bool] = []
    runner = threading.Thread(
        target=lambda: runner_result.append(gov.run(jobs, _execute)),
        daemon=True,
    )
    runner.start()

    # Wait until first 2 jobs are actively running under MEDIUM
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with state_lock:
            if len(started_order) >= 2:
                break
        time.sleep(0.02)
    with state_lock:
        assert len(started_order) == 2
        first_two = list(started_order)

    # Request transition to HIGH while 2 jobs are in flight
    assert gov.request_mode(ResourceMode.HIGH) is True
    assert gov.state == GovernorState.TRANSITIONING
    assert gov.is_locked is True
    assert "Switching to High" in gov.status_text()

    # Rapid second click while locked must be rejected
    assert gov.request_mode(ResourceMode.LOW) is False

    # No new jobs may be dispatched while draining in-flight tasks
    time.sleep(0.3)
    with state_lock:
        assert len(started_order) == 2

    # Release the 2 in-flight jobs so the atomic swap completes
    for key in first_two:
        release_events[key].set()

    # Wait for mode switch and remaining jobs to start, then release all
    switched_flag.set()
    for i in range(job_count):
        if i not in first_two:
            assert started_events[i].wait(timeout=5.0)
            release_events[i].set()

    runner.join(timeout=10.0)
    assert not runner.is_alive()
    assert runner_result == [True]
    assert gov.state == GovernorState.IDLE
    assert gov.mode == ResourceMode.HIGH
    assert max_conc_before_switch <= 2

    for key in first_two:
        assert seen_modes[key] == ResourceMode.MEDIUM
    for i in range(job_count):
        if i not in first_two:
            assert seen_modes[i] == ResourceMode.HIGH

    with events_lock:
        mode_changed_idx = next(
            idx
            for idx, ev in enumerate(events)
            if ev.kind == "mode_changed" and ev.data.get("mode") == ResourceMode.HIGH
        )
        started_indices = [
            idx for idx, ev in enumerate(events) if ev.kind == "task_started"
        ]
    assert len(started_indices) == 5
    assert mode_changed_idx < started_indices[2]


def test_pause_and_resume() -> None:
    gov = ResourceGovernor(mode=ResourceMode.LOW, cores=2)
    assert gov.profile.cpu_workers == 1

    jobs = [Job(key=i, payload=i, resource="cpu") for i in range(3)]
    started_events = {i: threading.Event() for i in range(3)}
    release_events = {i: threading.Event() for i in range(3)}
    started: list[int] = []
    lock = threading.Lock()

    def _execute(job: Job, ctx: ExecContext) -> None:
        with lock:
            started.append(job.key)
        started_events[job.key].set()
        assert release_events[job.key].wait(timeout=10.0)

    runner = threading.Thread(target=lambda: gov.run(jobs, _execute), daemon=True)
    runner.start()

    assert started_events[0].wait(timeout=5.0)
    gov.pause()
    assert gov.paused is True
    assert "PAUSED" in gov.status_text()

    release_events[0].set()
    time.sleep(0.3)
    with lock:
        assert started == [0]

    gov.resume()
    assert gov.paused is False
    for k in (1, 2):
        assert started_events[k].wait(timeout=5.0)
        release_events[k].set()

    runner.join(timeout=10.0)
    assert not runner.is_alive()
    assert started == [0, 1, 2]
    assert gov.state == GovernorState.IDLE


def test_cancel_drains_pending_and_lets_in_flight_finish() -> None:
    gov = ResourceGovernor(mode=ResourceMode.MEDIUM, cores=4)
    assert gov.profile.cpu_workers == 2

    jobs = [Job(key=i, payload=i, resource="cpu") for i in range(6)]
    started_events = {i: threading.Event() for i in range(6)}
    release_events = {i: threading.Event() for i in range(6)}
    cancelled_keys: list[int] = []
    finished_keys: list[int] = []
    lock = threading.Lock()

    def _execute(job: Job, ctx: ExecContext) -> None:
        started_events[job.key].set()
        assert release_events[job.key].wait(timeout=10.0)
        with lock:
            finished_keys.append(job.key)

    def _on_cancel(job: Job) -> None:
        with lock:
            cancelled_keys.append(job.key)

    outcome: list[bool] = []
    runner = threading.Thread(
        target=lambda: outcome.append(
            gov.run(jobs, _execute, on_job_cancelled=_on_cancel)
        ),
        daemon=True,
    )
    runner.start()

    assert started_events[0].wait(timeout=5.0)
    assert started_events[1].wait(timeout=5.0)

    gov.cancel()
    release_events[0].set()
    release_events[1].set()

    runner.join(timeout=10.0)
    assert not runner.is_alive()
    assert outcome == [False]
    assert sorted(finished_keys) == [0, 1]
    assert sorted(cancelled_keys) == [2, 3, 4, 5]
    assert gov.state == GovernorState.IDLE


def test_nvenc_session_limit_graceful_fallback() -> None:
    events: list[GovernorEvent] = []
    events_lock = threading.Lock()

    def _on_event(ev: GovernorEvent) -> None:
        with events_lock:
            events.append(ev)

    gov = ResourceGovernor(mode=ResourceMode.HIGH, cores=8, on_event=_on_event)
    assert gov.profile.nvenc_slots == 2

    jobs = [Job(key=i, payload=i, resource="gpu") for i in range(3)]
    lock = threading.Lock()
    gpu_active = 0
    two_concurrent_seen = threading.Event()
    completed: list[int] = []
    observed_slots_after_fallback: list[int] = []

    def _execute(job: Job, ctx: ExecContext) -> None:
        nonlocal gpu_active
        with lock:
            gpu_active += 1
            concurrent_now = gpu_active
            if concurrent_now >= 2:
                two_concurrent_seen.set()
        try:
            if ctx.attempt == 0 and job.key == 0:
                # Briefly wait so job 1 enters concurrently on slot 2
                two_concurrent_seen.wait(timeout=3.0)
            if ctx.attempt == 0 and concurrent_now > 1:
                raise NvencSessionLimitError("OpenEncodeSessionEx failed")
            if ctx.attempt > 0 or job.key == 2:
                observed_slots_after_fallback.append(gov.effective_nvenc_slots)
            time.sleep(0.05)
            with lock:
                completed.append(job.key)
        finally:
            with lock:
                gpu_active -= 1

    ok = gov.run(jobs, _execute)
    assert ok is True
    assert sorted(completed) == [0, 1, 2]
    assert 1 in observed_slots_after_fallback
    with events_lock:
        assert any(
            ev.kind == "nvenc_fallback" and ev.data.get("slots") == 1 for ev in events
        )


def test_cancel_during_transition_applies_pending_mode_and_unlocks() -> None:
    events: list[GovernorEvent] = []
    gov = ResourceGovernor(mode=ResourceMode.MEDIUM, cores=4, on_event=events.append)

    jobs = [Job(key=i, payload=i, resource="cpu") for i in range(5)]
    started_events = {i: threading.Event() for i in range(5)}
    release_events = {i: threading.Event() for i in range(5)}

    def _execute(job: Job, ctx: ExecContext) -> None:
        started_events[job.key].set()
        assert release_events[job.key].wait(timeout=10.0)

    runner = threading.Thread(target=lambda: gov.run(jobs, _execute), daemon=True)
    runner.start()

    assert started_events[0].wait(timeout=5.0)
    assert started_events[1].wait(timeout=5.0)

    assert gov.request_mode(ResourceMode.HIGH) is True
    assert gov.state == GovernorState.TRANSITIONING

    gov.cancel()
    release_events[0].set()
    release_events[1].set()

    runner.join(timeout=10.0)
    assert not runner.is_alive()
    assert gov.state == GovernorState.IDLE
    assert gov.is_locked is False
    assert gov.mode == ResourceMode.HIGH
    assert any(
        ev.kind == "mode_changed" and ev.data.get("mode") == ResourceMode.HIGH
        for ev in events
    )
