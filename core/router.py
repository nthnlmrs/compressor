"""Category routing, staging-file size guard, and governed batch execution."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

from core.detector import ALREADY_COMPRESSED_FORMATS, Detection, detect
from core.governor import Job, ResourceGovernor
from core.models import (
    BatchSummary,
    Category,
    CompressionSettings,
    ExecContext,
    FileTask,
    NvencSessionLimitError,
    TaskCancelled,
    TaskStatus,
    VideoPreset,
)
from core.utils import (
    copy_file,
    find_binary,
    make_temp_path,
    safe_unlink,
    unique_path,
)
from engines.asset3d_opt import Asset3DEngine
from engines.audio_opt import AudioEngine
from engines.base import BaseEngine, Capabilities, probe_capabilities
from engines.binary_upx import UpxEngine
from engines.doc_repack import HAS_PIKEPDF, DocRepackEngine
from engines.generic_zstd import GenericEngine
from engines.image_opt import ImageEngine
from engines.video_ffmpeg import VideoEngine

_ENGINE_ORDER: dict[Category, list[BaseEngine]] | None = None
_GENERIC_ENGINE: GenericEngine | None = None


def _get_engine_order() -> dict[Category, list[BaseEngine]]:
    global _ENGINE_ORDER
    if _ENGINE_ORDER is None:
        _ENGINE_ORDER = {
            Category.VIDEO: [VideoEngine()],
            Category.IMAGE: [ImageEngine()],
            Category.AUDIO: [AudioEngine()],
            Category.DOCUMENT: [DocRepackEngine()],
            Category.ASSET_3D: [Asset3DEngine()],
            Category.BINARY: [UpxEngine()],
            Category.OTHER: [],
        }
    return _ENGINE_ORDER


def get_generic_engine() -> GenericEngine:
    global _GENERIC_ENGINE
    if _GENERIC_ENGINE is None:
        _GENERIC_ENGINE = GenericEngine()
    return _GENERIC_ENGINE


def select_engine(
    task: FileTask,
    det: Detection,
    settings: CompressionSettings,
) -> tuple[BaseEngine, str]:
    """Return `(selected_engine, fallback_note)` for the given file detection."""
    for eng in _get_engine_order().get(det.category, []):
        if eng.is_available() and eng.supports(det, settings):
            return eng, ""

    generic = get_generic_engine()
    note = ""
    if det.category in (Category.VIDEO, Category.AUDIO) and not find_binary("ffmpeg"):
        note = "ffmpeg missing → generic lossless"
    elif det.category == Category.BINARY:
        if not settings.enable_upx:
            note = "UPX disabled → generic lossless"
        elif not find_binary("upx"):
            note = "upx missing → generic lossless"
    elif det.category == Category.DOCUMENT and det.fmt == "pdf" and not HAS_PIKEPDF:
        note = "pikepdf missing → generic lossless"
    return generic, note


def uses_gpu(
    task: FileTask,
    settings: CompressionSettings,
    caps: Capabilities,
) -> bool:
    """Return True when a task should be scheduled against an NVIDIA NVENC slot."""
    return (
        task.category == Category.VIDEO
        and settings.use_nvenc
        and settings.video_preset != VideoPreset.LOSSLESS
        and caps.nvenc_available
    )


def build_task(path: Path, root: Path | None = None) -> FileTask:
    """Inspect a file via magic bytes and construct a pending FileTask."""
    resolved = Path(path).resolve()
    try:
        size = resolved.stat().st_size
    except OSError:
        size = 0
    det = detect(resolved)
    return FileTask(
        path=resolved,
        size=size,
        category=det.category,
        fmt=det.fmt,
        mime=det.mime,
        root=root.resolve() if root is not None else None,
    )


def relative_parent(path: Path, root: Path | None) -> Path:
    """Return the subdirectory path of `path` relative to `root`, or `.`."""
    if root is None:
        return Path(".")
    try:
        return path.parent.relative_to(root)
    except ValueError:
        return Path(".")


def plan_output_path(
    task: FileTask,
    final_suffix: str,
    settings: CompressionSettings,
    is_generic: bool = False,
) -> Path:
    """Compute a non-colliding output path while preserving relative directory layout."""
    suffix = (
        final_suffix
        if (not final_suffix or final_suffix.startswith("."))
        else f".{final_suffix}"
    )

    if settings.output_dir is not None:
        dest_dir = Path(settings.output_dir) / relative_parent(task.path, task.root)
        dest_dir.mkdir(parents=True, exist_ok=True)
        candidate = dest_dir / f"{task.path.stem}{suffix}"
        return unique_path(candidate)

    dest_dir = task.path.parent
    if is_generic:
        candidate = dest_dir / f"{task.path.stem}{suffix}"
    else:
        tag = settings.suffix or ""
        candidate = dest_dir / f"{task.path.stem}{tag}{suffix}"
    return unique_path(candidate)


def _mirror_original_if_needed(
    task: FileTask,
    settings: CompressionSettings,
    ctx: ExecContext,
) -> None:
    if settings.output_dir is None:
        return
    mirror_dir = Path(settings.output_dir) / relative_parent(task.path, task.root)
    mirror_dir.mkdir(parents=True, exist_ok=True)
    if mirror_dir.resolve() == task.path.parent.resolve():
        return
    mirror_dst = unique_path(mirror_dir / task.path.name)
    mirror_tmp = make_temp_path(mirror_dir, task.path.suffix)
    moved = False
    try:
        copy_file(task.path, mirror_tmp, ctx=ctx)
        os.replace(mirror_tmp, mirror_dst)
        moved = True
        task.output_path = mirror_dst
    finally:
        if not moved:
            safe_unlink(mirror_tmp)


def process_task(
    task: FileTask,
    settings: CompressionSettings,
    ctx: ExecContext,
) -> FileTask:
    """Run compression for a single FileTask with staging temp file and strict size guard."""
    ctx.check_cancel()

    if not task.path.is_file():
        task.status = TaskStatus.FAILED
        task.message = f"Source file not found: {task.path}"
        return task

    det = Detection(category=task.category, fmt=task.fmt, mime=task.mime)

    if det.fmt in ALREADY_COMPRESSED_FORMATS:
        _mirror_original_if_needed(task, settings, ctx)
        task.status = TaskStatus.SKIPPED_OPTIMAL
        task.compressed_size = task.size
        task.engine = "skip"
        task.message = "Already compressed archive"
        return task

    engine, fallback_note = select_engine(task, det, settings)
    is_generic = isinstance(engine, GenericEngine)
    final_suffix = engine.output_suffix(task.path, det, settings)
    final_path = plan_output_path(task, final_suffix, settings, is_generic=is_generic)

    tmp_dir = (
        task.path.parent
        if (settings.overwrite and settings.output_dir is None)
        else final_path.parent
    )
    tmp_path = make_temp_path(tmp_dir, final_suffix)
    moved = False

    try:
        res = engine.compress(task.path, tmp_path, det, settings, ctx)

        if res.skip_reason is not None:
            safe_unlink(tmp_path)
            _mirror_original_if_needed(task, settings, ctx)
            task.status = TaskStatus.SKIPPED_OPTIMAL
            task.compressed_size = task.size
            task.engine = res.engine or engine.name
            task.message = res.skip_reason
            return task

        if not res.success or res.output_path is None or not res.output_path.is_file():
            task.status = TaskStatus.FAILED
            task.engine = res.engine or engine.name
            task.message = res.message or "Compression engine failed"
            return task

        new_size = res.output_path.stat().st_size

        # Strict Size Guard: reject any output that is not strictly smaller than source.
        if new_size >= task.size:
            safe_unlink(res.output_path)
            _mirror_original_if_needed(task, settings, ctx)
            task.status = TaskStatus.SKIPPED_OPTIMAL
            task.compressed_size = task.size
            task.engine = res.engine or engine.name
            reason = f"Output ({new_size} B) >= original ({task.size} B)"
            task.message = f"{fallback_note}; {reason}" if fallback_note else reason
            return task

        extra_note = ""
        if settings.overwrite and settings.output_dir is None:
            if final_suffix.lower() == task.path.suffix.lower():
                os.replace(res.output_path, task.path)
                moved = True
                dest = task.path
            else:
                dest = unique_path(task.path.parent / f"{task.path.stem}{final_suffix}")
                os.replace(res.output_path, dest)
                moved = True
                extra_note = "Original kept (output format changed)"
        else:
            final_path.parent.mkdir(parents=True, exist_ok=True)
            dest = unique_path(final_path) if final_path.exists() else final_path
            os.replace(res.output_path, dest)
            moved = True

        task.status = TaskStatus.DONE
        task.compressed_size = new_size
        task.engine = res.engine or engine.name
        task.output_path = dest
        notes = [n for n in (fallback_note, res.message, extra_note) if n]
        task.message = "; ".join(notes)
        return task

    except NvencSessionLimitError:
        raise
    except TaskCancelled:
        task.status = TaskStatus.CANCELLED
        task.message = "Cancelled"
        raise
    except Exception as exc:
        task.status = TaskStatus.FAILED
        task.engine = task.engine or engine.name
        task.message = str(exc)
        return task
    finally:
        if not moved:
            safe_unlink(tmp_path)


def summarize_tasks(
    tasks: list[FileTask],
    archive_path: Path | None = None,
    override_output_bytes: int | None = None,
) -> BatchSummary:
    """Aggregate execution statistics across a list of FileTasks."""
    summary = BatchSummary(total=len(tasks), archive_path=archive_path)
    for t in tasks:
        summary.original_bytes += t.size
        if t.status in (TaskStatus.DONE, TaskStatus.BUNDLED):
            summary.done += 1
            summary.output_bytes += (
                t.compressed_size if t.compressed_size is not None else t.size
            )
        elif t.status in (TaskStatus.SKIPPED_OPTIMAL, TaskStatus.SKIPPED_DISABLED):
            summary.skipped += 1
            summary.output_bytes += t.size
        elif t.status == TaskStatus.FAILED:
            summary.failed += 1
            summary.output_bytes += t.size
        elif t.status == TaskStatus.CANCELLED:
            summary.cancelled += 1
            summary.output_bytes += t.size
        else:
            summary.output_bytes += t.size

    if override_output_bytes is not None:
        summary.output_bytes = override_output_bytes
    summary.saved_bytes = max(0, summary.original_bytes - summary.output_bytes)
    return summary


def run_batch(
    tasks: list[FileTask],
    settings: CompressionSettings,
    governor: ResourceGovernor,
    on_update: Callable[[FileTask], None] | None = None,
) -> BatchSummary:
    """Execute individual file optimization across all tasks via ResourceGovernor."""
    caps = probe_capabilities()
    jobs = [
        Job(
            key=t.id,
            payload=t,
            resource="gpu" if uses_gpu(t, settings, caps) else "cpu",
        )
        for t in tasks
    ]

    def _execute(job: Job, ctx: ExecContext) -> None:
        task: FileTask = job.payload
        task.status = TaskStatus.RUNNING
        if on_update is not None:
            on_update(task)
        try:
            process_task(task, settings, ctx)
        finally:
            if on_update is not None:
                on_update(task)

    def _on_cancelled(job: Job) -> None:
        task: FileTask = job.payload
        task.status = TaskStatus.CANCELLED
        task.message = "Cancelled"
        if on_update is not None:
            on_update(task)

    governor.run(jobs, _execute, on_job_cancelled=_on_cancelled)
    return summarize_tasks(tasks)
