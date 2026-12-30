"""Real end-to-end integration, multi-chunk streaming, process-tree cleanup, and headless GUI tests."""

from __future__ import annotations

import hashlib
import json
import lzma
import os
import subprocess
import sys
import textwrap
import threading
import time
import zipfile
from pathlib import Path

import psutil
import pytest
from PIL import Image

from core.bundler import run_bundle
from core.governor import GovernorEvent, Job, ResourceGovernor, build_profile
from core.models import (
    CompressionSettings,
    ExecContext,
    GovernorState,
    ResourceMode,
    TaskCancelled,
    TaskStatus,
)
from core.router import build_task, process_task, run_batch
from core.utils import (
    CHUNK_SIZE,
    find_binary,
    iter_chunks,
    run_subprocess,
    sha256_file,
)
from engines.generic_zstd import HAS_ZSTD
from engines.image_opt import pixels_equal

if HAS_ZSTD:
    import zstandard

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _build_synthetic_image(width: int, height: int, seed_offset: int = 0) -> Image.Image:
    """Create a deterministic, lossless-compressible RGB test image."""
    img = Image.new("RGB", (width, height))
    px = img.load()
    for y in range(height):
        for x in range(width):
            px[x, y] = (
                (x * 5 + seed_offset) % 256,
                (y * 3 + seed_offset) % 256,
                ((x ^ y) + seed_offset) % 256,
            )
    return img


def _decompress_stream_sha256(compressed_path: Path) -> str:
    """Decompress a .zst or .xz file in fixed 8 MB chunks and return its SHA-256."""
    digest = hashlib.sha256()
    if compressed_path.suffix == ".zst" and HAS_ZSTD:
        dctx = zstandard.ZstdDecompressor()
        with open(compressed_path, "rb") as fin:
            reader = dctx.stream_reader(fin, closefd=False)
            try:
                while True:
                    chunk = reader.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    digest.update(chunk)
            finally:
                reader.close()
    else:
        with lzma.open(compressed_path, "rb") as fin:
            for chunk in iter_chunks(fin, CHUNK_SIZE):
                digest.update(chunk)
    return digest.hexdigest()


def test_e2e_large_incompressible_binary_size_guard(tmp_path: Path) -> None:
    """Verify >8 MB incompressible binary triggers Strict Size Guard and preserves bytes."""
    # 12 MB (> 8 MB CHUNK_SIZE) exercises multi-chunk streaming + size guard rollback
    payload_size = 12 * 1024 * 1024
    src = tmp_path / "entropy_12mb.bin"
    with open(src, "wb") as fout:
        for _ in range(12):
            fout.write(os.urandom(1024 * 1024))

    orig_sha = sha256_file(src)
    out_dir = tmp_path / "out_guard"

    task = build_task(src)
    gov = ResourceGovernor(mode=ResourceMode.MEDIUM, cores=4)
    summary = run_batch([task], CompressionSettings(output_dir=out_dir), gov)

    assert summary.skipped == 1
    assert summary.done == 0
    assert summary.failed == 0
    assert task.status == TaskStatus.SKIPPED_OPTIMAL
    assert task.saved_bytes == 0

    # Source file untouched bit-for-bit
    assert src.stat().st_size == payload_size
    assert sha256_file(src) == orig_sha

    # Mirrored copy in output_dir matches original bit-for-bit
    mirrored = out_dir / src.name
    assert mirrored.is_file()
    assert mirrored.stat().st_size == payload_size
    assert sha256_file(mirrored) == orig_sha

    # Zero leftover staging files anywhere
    assert list(tmp_path.rglob("*.sctmp*")) == []


def test_e2e_multimegabyte_json_and_csv_zstd_streaming_roundtrip(tmp_path: Path) -> None:
    """Verify multi-chunk (>8 MB) structured JSON & CSV streaming Zstd compression & SHA-256 match."""
    src_dir = tmp_path / "datasets"
    src_dir.mkdir()

    # 1. ~12 MB structured CSV (> CHUNK_SIZE = 8 MB)
    csv_path = src_dir / "metrics_12mb.csv"
    csv_line = "2026-12-29T19:50:00Z,cluster-east-01,node-07,cpu_util,0.7421,healthy\n"
    repeats = (12 * 1024 * 1024) // len(csv_line) + 100
    with open(csv_path, "w", encoding="utf-8", newline="\n") as fcsv:
        fcsv.write("ts,cluster,node,metric,value,state\n")
        for _ in range(repeats):
            fcsv.write(csv_line)

    # 2. ~12 MB structured JSON (> CHUNK_SIZE = 8 MB)
    json_path = src_dir / "events_12mb.json"
    record = json.dumps(
        {
            "event": "batch_compress",
            "region": "ap-southeast-1",
            "codec": "zstd",
            "chunk_bytes": CHUNK_SIZE,
            "tags": ["lossless", "streaming", "verified"],
        }
    )
    rec_repeats = (12 * 1024 * 1024) // (len(record) + 2) + 100
    with open(json_path, "w", encoding="utf-8", newline="\n") as fjson:
        fjson.write("[\n")
        for i in range(rec_repeats):
            suffix = ",\n" if i + 1 < rec_repeats else "\n"
            fjson.write(record + suffix)
        fjson.write("]\n")

    assert csv_path.stat().st_size > CHUNK_SIZE
    assert json_path.stat().st_size > CHUNK_SIZE

    csv_sha = sha256_file(csv_path)
    json_sha = sha256_file(json_path)

    out_dir = tmp_path / "out_stream"
    tasks = [build_task(csv_path, root=src_dir), build_task(json_path, root=src_dir)]
    gov = ResourceGovernor(mode=ResourceMode.MEDIUM, cores=4)
    summary = run_batch(
        tasks,
        CompressionSettings(output_dir=out_dir, verify=True, zstd_level=15),
        gov,
    )

    assert summary.done == 2
    assert summary.failed == 0
    assert summary.saved_bytes > 20 * 1024 * 1024
    assert list(tmp_path.rglob("*.sctmp*")) == []

    for task, expected_sha in zip(tasks, (csv_sha, json_sha), strict=True):
        assert task.status == TaskStatus.DONE
        assert task.output_path is not None and task.output_path.is_file()
        assert task.compressed_size is not None and task.compressed_size < task.size * 0.05
        assert _decompress_stream_sha256(task.output_path) == expected_sha


def test_e2e_uncompressed_png_bmp_and_docx_container_optimization(tmp_path: Path) -> None:
    """Verify lossless PNG, BMP->PNG, and DOCX embedded media repacking with positive savings."""
    src_dir = tmp_path / "media_docs"
    src_dir.mkdir()

    png_src = src_dir / "diagram_raw.png"
    _build_synthetic_image(420, 320, seed_offset=11).save(
        png_src, format="PNG", compress_level=0
    )

    bmp_src = src_dir / "screenshot_raw.bmp"
    _build_synthetic_image(400, 300, seed_offset=37).save(bmp_src, format="BMP")

    embed1 = tmp_path / "embed_1.png"
    embed2 = tmp_path / "embed_2.png"
    _build_synthetic_image(360, 260, seed_offset=71).save(
        embed1, format="PNG", compress_level=0
    )
    _build_synthetic_image(320, 240, seed_offset=109).save(
        embed2, format="PNG", compress_level=0
    )

    docx_src = src_dir / "report_with_figures.docx"
    with zipfile.ZipFile(docx_src, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            + (" " * 4096)
            + "</Types>",
        )
        zf.writestr(
            "word/document.xml",
            "<w:document><w:body><w:p><w:r><w:t>"
            + ("Lossless OOXML verification paragraph. " * 120)
            + "</w:t></w:r></w:p></w:body></w:document>",
        )
        zf.write(embed1, arcname="word/media/image1.png")
        zf.write(embed2, arcname="word/media/image2.png")

    out_dir = tmp_path / "out_media"
    png_task = build_task(png_src, root=src_dir)
    bmp_task = build_task(bmp_src, root=src_dir)
    docx_task = build_task(docx_src, root=src_dir)

    gov = ResourceGovernor(mode=ResourceMode.MEDIUM, cores=4)
    summary = run_batch(
        [png_task, bmp_task, docx_task],
        CompressionSettings(output_dir=out_dir, verify=True),
        gov,
    )

    assert summary.done == 3
    assert summary.failed == 0
    assert list(tmp_path.rglob("*.sctmp*")) == []

    for t in (png_task, bmp_task, docx_task):
        assert t.status == TaskStatus.DONE
        assert t.saved_bytes > 0
        assert t.output_path is not None and t.output_path.is_file()

    assert pixels_equal(png_src, png_task.output_path)
    assert bmp_task.output_path.suffix == ".png"
    assert pixels_equal(bmp_src, bmp_task.output_path)

    with zipfile.ZipFile(docx_src, "r") as z_orig, zipfile.ZipFile(
        docx_task.output_path, "r"
    ) as z_opt:
        assert z_opt.testzip() is None
        assert z_opt.namelist() == z_orig.namelist()
        assert z_opt.getinfo("word/media/image1.png").file_size < embed1.stat().st_size
        assert z_opt.getinfo("word/media/image2.png").file_size < embed2.stat().st_size

        ext1 = tmp_path / "check_image1.png"
        ext2 = tmp_path / "check_image2.png"
        ext1.write_bytes(z_opt.read("word/media/image1.png"))
        ext2.write_bytes(z_opt.read("word/media/image2.png"))
        assert pixels_equal(embed1, ext1)
        assert pixels_equal(embed2, ext2)


def test_e2e_governor_high_to_low_stress_transition_with_4_mid_flight_tasks() -> None:
    """Stress-test High -> Low mode switch while 4 tasks are concurrently mid-execution."""
    events: list[GovernorEvent] = []
    ev_lock = threading.Lock()

    def _record_event(ev: GovernorEvent) -> None:
        with ev_lock:
            events.append(ev)

    # cores=8 => High: 7 CPU workers; Low: 2 CPU workers
    gov = ResourceGovernor(mode=ResourceMode.HIGH, cores=8, on_event=_record_event)
    assert gov.profile.cpu_workers == 7

    total_jobs = 10
    # Use only 4 simultaneous blockers first? Wait: High has 7 workers, so if we want
    # EXACTLY 4 tasks mid-execution when switching High -> Low (or >=4 tasks mid-execution):
    # Let's use cores=5 (High = max(2, 5-1) = 4 CPU workers; Low = min(2, max(1, 5//4)) = 1 CPU worker)
    # OR cores=8 with 4 slow in-flight tasks + 6 queued tasks gated!
    # With cores=5: High has 4 CPU workers and Low has 1 CPU worker — so 4 tasks enter
    # simultaneously and fill High, while 6 remain queued! Let's also test cores=8Low=2!
    # Wait: with cores=8, if jobs 0..3 block on a barrier and jobs 4..6 finish immediately? No,
    # with cores=5, High has EXACTLY 4 workers (`max(2, 5-1) == 4`) and Low has `1` worker
    # (`min(2, max(1, 5//4)) == 1`). Even better: with `cores=8` if we want Low=2 workers AND
    # 4 active tasks at switch time, let's check: in `cores=5`, High=4, Low=1; in `cores=8`,
    # High=7, Low=2. If we use `cores=5` OR `cores=8`? Let's re-read the prompt:
    # "trigger a High -> Low mode switch while 4 tasks are mid-execution, asserting that
    #  state == TRANSITIONING, no in-flight task is aborted, new dispatches pause until
    #  in_flight == 0, and the remaining queue completes under Low concurrency."
    # With `cores=5`, High concurrency is literally 4 (`max(2, 5 - 1) = 4`), so 4 tasks are
    # mid-execution while 6 tasks wait in the pending queue, and Low concurrency is 1!
    # Let's use `cores=5` AND also assert Low's exact `build_profile(LOW, 5).cpu_workers`!
    gov = ResourceGovernor(mode=ResourceMode.HIGH, cores=5, on_event=_record_event)
    high_workers = gov.profile.cpu_workers
    low_workers = build_profile(ResourceMode.LOW, cores=5).cpu_workers
    assert high_workers == 4
    assert low_workers == 1

    jobs = [Job(key=i, payload=i, resource="cpu") for i in range(total_jobs)]
    four_active_barrier = threading.Barrier(4, timeout=5.0)
    release_first_four = threading.Event()

    lock = threading.Lock()
    active_count = 0
    in_flight_history_during_transition: list[int] = []
    max_active_under_low = 0
    completed_modes: dict[int, ResourceMode] = {}
    aborted_jobs: list[int] = []

    def _worker_fn(job: Job, ctx: ExecContext) -> None:
        nonlocal active_count, max_active_under_low
        with lock:
            active_count += 1
            if ctx.profile.mode == ResourceMode.LOW:
                max_active_under_low = max(max_active_under_low, active_count)
        try:
            if job.key < 4:
                four_active_barrier.wait()
                assert release_first_four.wait(timeout=10.0)
                time.sleep(0.03)
            else:
                # Tasks running after transition under Low mode
                time.sleep(0.04)
            ctx.check_cancel()
            with lock:
                completed_modes[job.key] = ctx.profile.mode
        except BaseException:
            with lock:
                aborted_jobs.append(job.key)
            raise
        finally:
            with lock:
                active_count -= 1
                if gov.state == GovernorState.TRANSITIONING:
                    in_flight_history_during_transition.append(active_count)

    run_ok: list[bool] = []
    runner = threading.Thread(
        target=lambda: run_ok.append(gov.run(jobs, _worker_fn)),
        daemon=True,
    )
    runner.start()

    # Wait until all 4 High workers are mid-execution
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with lock:
            if active_count == 4:
                break
        time.sleep(0.01)
    assert gov.in_flight == 4

    # Trigger High -> Low switch mid-flight
    accepted = gov.request_mode(ResourceMode.LOW)
    assert accepted is True
    assert gov.state == GovernorState.TRANSITIONING
    assert gov.is_locked is True
    assert "Switching to Low" in gov.status_text()

    # Verify locked against rapid conflicting switches and zero new dispatches occur
    assert gov.request_mode(ResourceMode.MEDIUM) is False
    time.sleep(0.25)
    assert gov.in_flight == 4
    with lock:
        assert len(completed_modes) == 0

    # Let the 4 in-flight tasks finish cleanly
    release_first_four.set()
    runner.join(timeout=15.0)
    assert not runner.is_alive()

    assert run_ok == [True]
    assert aborted_jobs == []
    assert len(completed_modes) == total_jobs
    assert gov.state == GovernorState.IDLE
    assert gov.mode == ResourceMode.LOW

    # First 4 completed under High; remaining 6 completed under Low concurrency (<= 1)
    for k in range(4):
        assert completed_modes[k] == ResourceMode.HIGH
    for k in range(4, total_jobs):
        assert completed_modes[k] == ResourceMode.LOW
    assert max_active_under_low == low_workers

    # Verify in_flight drained all the way to 0 before mode_changed and before 5th dispatch
    with ev_lock:
        switch_idx = next(
            idx
            for idx, ev in enumerate(events)
            if ev.kind == "mode_changed" and ev.data.get("mode") == ResourceMode.LOW
        )
        start_indices = [
            idx for idx, ev in enumerate(events) if ev.kind == "task_started"
        ]
        finish_indices_before_switch = [
            idx
            for idx, ev in enumerate(events[:switch_idx])
            if ev.kind == "task_finished"
        ]
    assert len(finish_indices_before_switch) == 4
    assert switch_idx < start_indices[4]


def test_e2e_subprocess_tree_cleanup_and_temp_purge_on_cancel_and_crash(
    tmp_path: Path,
) -> None:
    """Verify Windows CTRL_BREAK_EVENT + psutil tree cleanup kills grandchildren & cleans .sctmp."""
    pid_file = tmp_path / "spawned_pids.txt"
    parent_script = tmp_path / "parent_tree.py"
    parent_script.write_text(
        textwrap.dedent(
            """\
            import subprocess, sys, time
            from pathlib import Path

            pid_file = Path(sys.argv[1])
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"]
            )
            pid_file.write_text(f"{os.getpid() if 'os' in globals() else __import__('os').getpid()}\\n{child.pid}\\n")
            time.sleep(60)
            """
        ),
        encoding="utf-8",
    )

    profile = build_profile(ResourceMode.LOW, cores=4)
    cancel_ev = threading.Event()
    ctx = ExecContext(profile=profile, cancel_event=cancel_ev)

    exc_holder: list[BaseException] = []

    def _run_tree() -> None:
        try:
            run_subprocess(
                [sys.executable, str(parent_script), str(pid_file)],
                profile,
                ctx,
            )
        except BaseException as exc:
            exc_holder.append(exc)

    t = threading.Thread(target=_run_tree, daemon=True)
    t.start()

    # Wait until both parent and grandchild PIDs are recorded and alive
    deadline = time.monotonic() + 5.0
    pids: list[int] = []
    while time.monotonic() < deadline:
        if pid_file.is_file():
            lines = [ln.strip() for ln in pid_file.read_text().splitlines() if ln.strip()]
            if len(lines) == 2:
                pids = [int(lines[0]), int(lines[1])]
                break
        time.sleep(0.05)

    assert len(pids) == 2, "Subprocess tree did not start in time"
    assert all(psutil.pid_exists(pid) for pid in pids)

    # Trigger cancellation and wait for cleanup
    cancel_ev.set()
    t.join(timeout=10.0)
    assert not t.is_alive()
    assert len(exc_holder) == 1 and isinstance(exc_holder[0], TaskCancelled)

    # Give OS handle table up to 1s to reap exited process objects, then assert zero orphans
    reap_deadline = time.monotonic() + 1.5
    while time.monotonic() < reap_deadline:
        if not any(psutil.pid_exists(pid) for pid in pids):
            break
        time.sleep(0.05)
    for pid in pids:
        assert not psutil.pid_exists(pid), f"Orphan process PID {pid} survived cancel!"

    # Also verify staging .sctmp cleanup when an engine crashes mid-write
    crash_src = tmp_path / "crash_input.txt"
    crash_src.write_text("Crash cleanup payload\n" * 200, encoding="utf-8")
    crash_out = tmp_path / "crash_out"
    task = build_task(crash_src)

    import engines.generic_zstd as gz_mod

    orig_compress = gz_mod.GenericEngine.compress

    def _crashing_compress(self, src, dst_tmp, det, settings, c):  # type: ignore[no-untyped-def]
        dst_tmp.write_bytes(b"partial staging bytes before crash")
        assert dst_tmp.is_file()
        raise RuntimeError("Simulated engine crash mid-write")

    gz_mod.GenericEngine.compress = _crashing_compress  # type: ignore[method-assign]
    try:
        res_task = process_task(
            task,
            CompressionSettings(output_dir=crash_out),
            ExecContext(profile=profile, cancel_event=threading.Event()),
        )
    finally:
        gz_mod.GenericEngine.compress = orig_compress  # type: ignore[method-assign]

    assert res_task.status == TaskStatus.FAILED
    assert list(tmp_path.rglob("*.sctmp*")) == []

    # If 7z CLI is installed on this host, verify cancelling a real 7z subprocess leaves 0 orphans/temps
    if find_binary("7z"):
        big_src = tmp_path / "sevenz_cancel_16mb.bin"
        big_src.write_bytes(os.urandom(8 * 1024 * 1024) + (b"ABCD" * (2 * 1024 * 1024)))
        sz_out = tmp_path / "sz_out"
        sz_task = build_task(big_src)
        gov = ResourceGovernor(mode=ResourceMode.LOW, cores=4)

        batch_thread = threading.Thread(
            target=lambda: run_batch(
                [sz_task],
                CompressionSettings(output_dir=sz_out, generic_format="7z"),
                gov,
            ),
            daemon=True,
        )
        batch_thread.start()
        time.sleep(0.15)
        gov.cancel()
        batch_thread.join(timeout=15.0)
        assert not batch_thread.is_alive()
        assert list(tmp_path.rglob("*.sctmp*")) == []


def test_e2e_bundle_and_generic_zip_roundtrip(tmp_path: Path) -> None:
    """Verify .zip support in both Optimize & Bundle mode and Individual Catch-All mode."""
    src_dir = tmp_path / "zip_inputs"
    src_dir.mkdir()

    csv_file = src_dir / "report.csv"
    csv_file.write_text("col1,col2\n" + ("alpha,12345\n" * 4000), encoding="utf-8")

    png_file = src_dir / "figure.png"
    _build_synthetic_image(240, 180, seed_offset=23).save(
        png_file, format="PNG", compress_level=0
    )

    # 1. Optimize & Bundle -> single .zip archive
    bundle_out = tmp_path / "bundle_zip_out"
    bundle_tasks = [build_task(csv_file, root=src_dir), build_task(png_file, root=src_dir)]
    gov = ResourceGovernor(mode=ResourceMode.MEDIUM, cores=4)
    summary = run_bundle(
        bundle_tasks,
        CompressionSettings(
            output_dir=bundle_out,
            archive_format="zip",
            bundle_name="release_pack",
            verify=True,
        ),
        gov,
    )

    assert summary.archive_path is not None and summary.archive_path.is_file()
    assert summary.archive_path.suffix == ".zip"
    assert summary.done == 2
    assert summary.saved_bytes > 0
    assert all(t.status == TaskStatus.BUNDLED for t in bundle_tasks)

    with zipfile.ZipFile(summary.archive_path, "r") as zf:
        assert zf.testzip() is None
        assert set(zf.namelist()) == {"report.csv", "figure.png"}
        assert zf.read("report.csv") == csv_file.read_bytes()
        extracted_png = tmp_path / "from_bundle.png"
        extracted_png.write_bytes(zf.read("figure.png"))
        assert pixels_equal(png_file, extracted_png)

    # 2. Individual Catch-All -> .csv.zip
    ind_out = tmp_path / "ind_zip_out"
    csv_task = build_task(csv_file)
    ind_summary = run_batch(
        [csv_task],
        CompressionSettings(output_dir=ind_out, generic_format="zip", verify=True),
        gov,
    )
    assert ind_summary.done == 1
    assert csv_task.status == TaskStatus.DONE
    assert csv_task.output_path is not None and csv_task.output_path.name == "report.csv.zip"
    with zipfile.ZipFile(csv_task.output_path, "r") as zf:
        assert zf.testzip() is None
        assert zf.read("report.csv") == csv_file.read_bytes()


def test_e2e_headless_gui_thread_affinity_filters_and_live_batch(tmp_path: Path) -> None:
    """Run offscreen PySide6 MainWindow verifying thread affinity, search/filters, and clean exit."""
    gui_script = tmp_path / "run_offscreen_gui_audit.py"
    gui_script.write_text(
        textwrap.dedent(
            """\
            import os
            import sys
            import threading
            from pathlib import Path

            from PySide6.QtCore import QTimer, QThread, Slot
            from PySide6.QtWidgets import QApplication

            from core.models import Category, FileTask, ResourceMode, TaskStatus
            from core.router import build_task
            from gui.main_window import MainWindow
            from gui.theme import apply_dark_theme

            work_dir = Path(sys.argv[1])
            out_dir = work_dir / "gui_out"
            out_dir.mkdir(parents=True, exist_ok=True)

            # Create 2 real compressible files in a subfolder for a live ScanWorker + BatchController run
            scan_dir = work_dir / "scan_inputs"
            scan_dir.mkdir(parents=True, exist_ok=True)
            real_a = scan_dir / "kuliah_notes_1.txt"
            real_b = scan_dir / "kuliah_notes_2.txt"
            real_a.write_text("GUI live compression test A\\n" * 2000, encoding="utf-8")
            real_b.write_text("GUI live compression test B\\n" * 2000, encoding="utf-8")

            app = QApplication([])
            apply_dark_theme(app)
            gui_thread = app.thread()
            thread_violations: list[str] = []

            def _check_thread(where: str) -> None:
                if QThread.currentThread() != gui_thread or threading.current_thread() is not threading.main_thread():
                    thread_violations.append(
                        f"{where} on py={threading.current_thread().name} qt_eq={QThread.currentThread() == gui_thread}"
                    )

            class AuditedMainWindow(MainWindow):
                @Slot(object)
                def _on_capabilities_ready(self, caps) -> None:
                    _check_thread("_on_capabilities_ready")
                    super()._on_capabilities_ready(caps)

                @Slot(int)
                def _on_scan_finished(self, count: int) -> None:
                    _check_thread("_on_scan_finished")
                    super()._on_scan_finished(count)
                    # Once background scan finishes on MainThread, run filter assertions & start batch
                    assert self.model.rowCount() == 5
                    assert self.proxy.rowCount() == 5

                    # 1. Glob search filter (*.mp4)
                    self.search_input.setText("*.mp4")
                    assert self.proxy.rowCount() == 1

                    # 2. Substring search filter ("kuliah")
                    self.search_input.setText("kuliah")
                    assert self.proxy.rowCount() == 3

                    # 3. Category filter ("Image")
                    self.search_input.clear()
                    self.category_combo.setCurrentText("Image")
                    assert self.proxy.rowCount() == 1
                    self.category_combo.setCurrentText("All")
                    assert self.proxy.rowCount() == 5

                    # 4. Minimum size filter (> 100 MB => 2; > 500 MB => 1)
                    self.min_size_combo.setCurrentIndex(2)
                    assert self.proxy.rowCount() == 2
                    self.min_size_combo.setCurrentIndex(3)
                    assert self.proxy.rowCount() == 1
                    self.min_size_combo.setCurrentIndex(0)
                    assert self.proxy.rowCount() == 5

                    # 5. Toggle True Lossless video warning & verify .zip option in combos
                    self.video_preset_combo.setCurrentIndex(2)
                    assert not self.lbl_lossless_video_warn.isHidden()
                    self.video_preset_combo.setCurrentIndex(1)
                    assert self.lbl_lossless_video_warn.isHidden()
                    arc_formats = [
                        self.archive_format_combo.itemData(i)
                        for i in range(self.archive_format_combo.count())
                    ]
                    gen_formats = [
                        self.generic_format_combo.itemData(i)
                        for i in range(self.generic_format_combo.count())
                    ]
                    assert "zip" in arc_formats
                    assert "zip" in gen_formats

                    # 6. Run live compression batch on the 2 scanned real tasks
                    self.output_dir_edit.setText(str(out_dir))
                    self._on_resource_clicked(ResourceMode.LOW)
                    assert self.controller.governor.mode == ResourceMode.LOW
                    QTimer.singleShot(20, self._on_start)

                @Slot(str)
                def _on_governor_state_changed(self, status_text: str) -> None:
                    _check_thread("_on_governor_state_changed")
                    super()._on_governor_state_changed(status_text)

                @Slot(str)
                def _on_transition_started(self, target_label: str) -> None:
                    _check_thread("_on_transition_started")
                    super()._on_transition_started(target_label)

                @Slot(str)
                def _on_mode_changed(self, mode_value: str) -> None:
                    _check_thread("_on_mode_changed")
                    super()._on_mode_changed(mode_value)

                @Slot(int, int)
                def _on_progress(self, done: int, total: int) -> None:
                    _check_thread("_on_progress")
                    super()._on_progress(done, total)

                @Slot(object)
                def _on_batch_finished(self, summary) -> None:
                    _check_thread("_on_batch_finished")
                    super()._on_batch_finished(summary)
                    assert summary.done == 2
                    assert summary.failed == 0
                    QTimer.singleShot(50, self.close)

            win = AuditedMainWindow()

            # Verify model rowsInserted & dataChanged signals from ScanWorker/BatchController run on gui_thread
            win.model.rowsInserted.connect(lambda *_a: _check_thread("model.rowsInserted"))
            win.model.dataChanged.connect(lambda *_a: _check_thread("model.dataChanged"))
            win.show()

            # Pre-seed 3 synthetic unchecked rows, then run real background ScanWorker on scan_dir
            dummy_video = FileTask(
                path=work_dir / "kuliah_recording.mp4",
                size=150 * 1024 * 1024,
                category=Category.VIDEO,
                fmt="mp4",
                mime="video/mp4",
                checked=False,
            )
            dummy_huge = FileTask(
                path=work_dir / "dataset_archive.bin",
                size=600 * 1024 * 1024,
                category=Category.OTHER,
                fmt="bin",
                mime="application/octet-stream",
                checked=False,
            )
            dummy_img = FileTask(
                path=work_dir / "diagram.png",
                size=5 * 1024 * 1024,
                category=Category.IMAGE,
                fmt="png",
                mime="image/png",
                checked=False,
            )
            win.model.add_tasks([dummy_video, dummy_huge, dummy_img])
            win._start_scan([scan_dir], recursive=True)
            QTimer.singleShot(15000, lambda: sys.exit(2))  # hard watchdog

            rc = app.exec()
            assert rc == 0
            assert not thread_violations, f"Thread violations: {thread_violations}"
            """
        ),
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONPATH"] = str(PROJECT_ROOT)

    proc = subprocess.run(
        [sys.executable, str(gui_script), str(tmp_path)],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
