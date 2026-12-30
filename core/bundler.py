"""Two-phase Optimize & Bundle pipeline packing into solid .tar.zst or .7z archives."""

from __future__ import annotations

import dataclasses
import os
import tarfile
import tempfile
import zipfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from core.detector import ALREADY_COMPRESSED_FORMATS, Detection
from core.governor import Job, ResourceGovernor
from core.models import (
    BatchSummary,
    Category,
    CompressionSettings,
    ExecContext,
    FileTask,
    TaskCancelled,
    TaskStatus,
)
from core.router import relative_parent, run_batch, select_engine, summarize_tasks
from core.utils import (
    CHUNK_SIZE,
    copy_file,
    copy_stream,
    find_binary,
    make_temp_path,
    run_subprocess,
    safe_rmtree,
    safe_unlink,
    split_name_and_suffix,
    unique_path,
)
from engines.generic_zstd import (
    HAS_PY7ZR,
    HAS_ZSTD,
    GenericEngine,
    make_zstd_compressor,
)

if HAS_PY7ZR:
    import py7zr
else:
    py7zr = None  # type: ignore[assignment]

_OPTIMIZE_BEFORE_BUNDLE_CATEGORIES = frozenset(
    {
        Category.VIDEO,
        Category.IMAGE,
        Category.AUDIO,
        Category.DOCUMENT,
        Category.ASSET_3D,
    }
)


class _CancelCheckedFile:
    """Streaming file wrapper that polls cooperative cancellation during tarfile reads."""

    def __init__(self, fh: BinaryIO, ctx: ExecContext) -> None:
        self._fh = fh
        self._ctx = ctx

    def read(self, size: int = -1) -> bytes:
        self._ctx.check_cancel()
        return self._fh.read(size if size > 0 else CHUNK_SIZE)


def _dedupe_arcname(candidate: str, used: set[str]) -> str:
    norm = candidate.replace("\\", "/").lstrip("/")
    if norm not in used:
        used.add(norm)
        return norm
    parent, _, filename = norm.rpartition("/")
    stem, suffix = split_name_and_suffix(filename)
    idx = 1
    while True:
        alt = f"{stem} ({idx}){suffix}"
        full = f"{parent}/{alt}" if parent else alt
        if full not in used:
            used.add(full)
            return full
        idx += 1


def _resolve_archive_backend(settings: CompressionSettings) -> tuple[str, str]:
    if settings.archive_format == "zip":
        return "zip", ".zip"
    if settings.archive_format == "7z":
        if HAS_PY7ZR:
            return "py7zr", ".7z"
        if find_binary("7z"):
            return "7z-cli", ".7z"
        if HAS_ZSTD:
            return "tar.zst", ".tar.zst"
        return "tar.xz", ".tar.xz"
    if HAS_ZSTD:
        return "tar.zst", ".tar.zst"
    return "tar.xz", ".tar.xz"


def _add_file_to_tar(
    tar: tarfile.TarFile,
    member_path: Path,
    arcname: str,
    ctx: ExecContext,
) -> None:
    ctx.check_cancel()
    tarinfo = tar.gettarinfo(str(member_path), arcname=arcname)
    with open(member_path, "rb") as fin:
        tar.addfile(tarinfo, fileobj=_CancelCheckedFile(fin, ctx))  # type: ignore[arg-type]


def _pack_tar_zst(
    members: list[tuple[FileTask, Path, str]],
    archive_tmp: Path,
    settings: CompressionSettings,
    ctx: ExecContext,
) -> str:
    cctx, eff_level = make_zstd_compressor(
        ctx.profile,
        source_size=-1,
        level=settings.zstd_level,
    )
    with open(archive_tmp, "wb") as fout:
        writer = cctx.stream_writer(fout, closefd=False)
        try:
            with tarfile.open(fileobj=writer, mode="w|") as tar:
                for _, member_path, arcname in members:
                    _add_file_to_tar(tar, member_path, arcname, ctx)
        finally:
            writer.close()
    return f"tar.zst-{eff_level}"


def _pack_tar_xz(
    members: list[tuple[FileTask, Path, str]],
    archive_tmp: Path,
    ctx: ExecContext,
) -> str:
    with tarfile.open(archive_tmp, mode="w|xz") as tar:
        for _, member_path, arcname in members:
            _add_file_to_tar(tar, member_path, arcname, ctx)
    return "tar.xz"


def _pack_zip(
    members: list[tuple[FileTask, Path, str]],
    archive_tmp: Path,
    settings: CompressionSettings,
    ctx: ExecContext,
) -> str:
    with zipfile.ZipFile(
        archive_tmp,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9,
        allowZip64=True,
        strict_timestamps=False,
    ) as zout:
        for _, member_path, arcname in members:
            ctx.check_cancel()
            zinfo = zipfile.ZipInfo.from_file(
                member_path,
                arcname=arcname,
                strict_timestamps=False,
            )
            zinfo.compress_type = zipfile.ZIP_DEFLATED
            use_zip64 = zinfo.file_size >= 0x7FFFFFFF
            with open(member_path, "rb") as fin, zout.open(
                zinfo, "w", force_zip64=use_zip64
            ) as fout:
                copy_stream(fin, fout, ctx=ctx, chunk_size=CHUNK_SIZE)

    if settings.verify:
        ctx.check_cancel()
        with zipfile.ZipFile(archive_tmp, "r") as zcheck:
            bad = zcheck.testzip()
            if bad is not None:
                raise RuntimeError(f"ZIP CRC verification failed on entry: {bad}")
    return "zip-deflate9"


def _pack_py7zr(
    members: list[tuple[FileTask, Path, str]],
    archive_tmp: Path,
    ctx: ExecContext,
) -> str:
    if not HAS_PY7ZR or py7zr is None:
        raise RuntimeError("py7zr is not installed")
    filters = [{"id": py7zr.FILTER_LZMA2, "preset": 9}]
    with py7zr.SevenZipFile(archive_tmp, "w", filters=filters) as zf:
        for _, member_path, arcname in members:
            ctx.check_cancel()
            zf.write(member_path, arcname=arcname)
    return "py7zr-lzma2"


def _pack_7z_cli(
    members: list[tuple[FileTask, Path, str]],
    archive_tmp: Path,
    staging: Path,
    ctx: ExecContext,
) -> str:
    seven_z = find_binary("7z")
    if not seven_z:
        raise RuntimeError("7z binary is not installed")
    tree_dir = staging / "_7z_tree"
    tree_dir.mkdir(parents=True, exist_ok=True)
    for _, member_path, arcname in members:
        ctx.check_cancel()
        target = tree_dir / Path(arcname)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(member_path, target)
        except OSError:
            copy_file(member_path, target, ctx=ctx)

    cmd = [
        seven_z,
        "a",
        "-t7z",
        "-m0=lzma2",
        "-mx=9",
        "-ms=on",
        f"-mmt={ctx.profile.zstd_threads}",
        "-bd",
        "-y",
        str(archive_tmp),
        ".",
    ]
    res = run_subprocess(cmd, ctx.profile, ctx, cwd=tree_dir)
    if res.returncode != 0 or not archive_tmp.is_file():
        err = (res.stderr or res.stdout).strip()[:300]
        raise RuntimeError(f"7z bundle failed (rc={res.returncode}): {err}")
    return "7z-lzma2"


def run_bundle(
    tasks: list[FileTask],
    settings: CompressionSettings,
    governor: ResourceGovernor,
    on_update: Callable[[FileTask], None] | None = None,
) -> BatchSummary:
    """Optimize compressible assets first, then pack all items into one solid archive."""
    if not tasks:
        return BatchSummary()

    out_dir = (
        Path(settings.output_dir)
        if settings.output_dir is not None
        else tasks[0].path.parent
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="sc_bundle_", dir=out_dir))

    archive_tmp: Path | None = None
    try:
        # Phase 1: Select tasks with a dedicated category optimizer (avoid double-zstd).
        phase1_tasks: list[FileTask] = []
        raw_tasks: list[FileTask] = []
        for task in tasks:
            eligible_cat = task.category in _OPTIMIZE_BEFORE_BUNDLE_CATEGORIES or (
                task.category == Category.BINARY and settings.enable_upx
            )
            if eligible_cat and task.fmt not in ALREADY_COMPRESSED_FORMATS:
                det = Detection(category=task.category, fmt=task.fmt, mime=task.mime)
                eng, _ = select_engine(task, det, settings)
                if not isinstance(eng, GenericEngine):
                    phase1_tasks.append(task)
                    continue
            raw_tasks.append(task)

        if phase1_tasks:
            phase1_settings = dataclasses.replace(
                settings,
                output_dir=staging,
                overwrite=False,
                suffix="",
            )
            run_batch(phase1_tasks, phase1_settings, governor, on_update=on_update)
            if governor.cancel_event.is_set():
                for rt in raw_tasks:
                    rt.status = TaskStatus.CANCELLED
                    rt.message = "Cancelled"
                    if on_update is not None:
                        on_update(rt)
                return summarize_tasks(tasks)

        # Build member list preserving relative paths and deduplicating arcnames.
        used_names: set[str] = set()
        members: list[tuple[FileTask, Path, str]] = []
        for task in tasks:
            if task.status == TaskStatus.CANCELLED:
                continue
            if (
                task.status == TaskStatus.DONE
                and task.output_path is not None
                and task.output_path.is_file()
            ):
                member_path = task.output_path
                rel = relative_parent(task.path, task.root)
                base_name = f"{task.path.stem}{task.output_path.suffix}"
                rel_arc = (rel / base_name).as_posix() if rel != Path(".") else base_name
            else:
                member_path = task.path
                rel = relative_parent(task.path, task.root)
                rel_arc = (
                    (rel / task.path.name).as_posix()
                    if rel != Path(".")
                    else task.path.name
                )
            arcname = _dedupe_arcname(rel_arc, used_names)
            members.append((task, member_path, arcname))

        if not members:
            return summarize_tasks(tasks)

        # Phase 2: Pack all members into a single solid archive under governor control.
        backend, ext = _resolve_archive_backend(settings)
        if settings.bundle_name:
            name = settings.bundle_name
            if not name.lower().endswith(ext):
                name = f"{name}{ext}"
        else:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            name = f"bundle_{stamp}{ext}"

        archive_final = unique_path(out_dir / name)
        archive_tmp = make_temp_path(out_dir, ext)
        bundle_state: dict[str, object] = {"label": backend, "error": None}

        def _pack_execute(job: Job, ctx: ExecContext) -> None:
            for rt in raw_tasks:
                rt.status = TaskStatus.RUNNING
                if on_update is not None:
                    on_update(rt)
            try:
                if backend == "tar.zst":
                    bundle_state["label"] = _pack_tar_zst(
                        members, archive_tmp, settings, ctx
                    )
                elif backend == "tar.xz":
                    bundle_state["label"] = _pack_tar_xz(members, archive_tmp, ctx)
                elif backend == "zip":
                    bundle_state["label"] = _pack_zip(
                        members, archive_tmp, settings, ctx
                    )
                elif backend == "py7zr":
                    bundle_state["label"] = _pack_py7zr(members, archive_tmp, ctx)
                else:
                    bundle_state["label"] = _pack_7z_cli(
                        members, archive_tmp, staging, ctx
                    )
            except TaskCancelled:
                raise
            except Exception as exc:
                bundle_state["error"] = str(exc)

        def _pack_cancelled(job: Job) -> None:
            for t in tasks:
                t.status = TaskStatus.CANCELLED
                t.message = "Cancelled"
                if on_update is not None:
                    on_update(t)

        completed = governor.run(
            [Job(key="bundle-pack", payload=None, resource="cpu")],
            _pack_execute,
            on_job_cancelled=_pack_cancelled,
        )

        if not completed or governor.cancel_event.is_set():
            safe_unlink(archive_tmp)
            for t in tasks:
                t.status = TaskStatus.CANCELLED
                t.message = "Cancelled"
                if on_update is not None:
                    on_update(t)
            return summarize_tasks(tasks)

        if bundle_state["error"] is not None or not archive_tmp.is_file():
            safe_unlink(archive_tmp)
            err_msg = str(bundle_state["error"] or "Archive creation failed")
            for t in tasks:
                t.status = TaskStatus.FAILED
                t.message = err_msg
                if on_update is not None:
                    on_update(t)
            return summarize_tasks(tasks)

        total_orig = sum(t.size for t in tasks)
        archive_size = archive_tmp.stat().st_size

        # Strict Size Guard on bundle archive
        if total_orig > 0 and archive_size >= total_orig:
            safe_unlink(archive_tmp)
            for t in tasks:
                t.status = TaskStatus.SKIPPED_OPTIMAL
                t.compressed_size = t.size
                t.output_path = None
                t.message = f"Bundle ({archive_size} B) >= original total ({total_orig} B)"
                if on_update is not None:
                    on_update(t)
            return summarize_tasks(tasks, archive_path=None)

        os.replace(archive_tmp, archive_final)
        archive_tmp = None

        bundle_label = str(bundle_state["label"])
        for task, member_path, _ in members:
            task.status = TaskStatus.BUNDLED
            task.compressed_size = member_path.stat().st_size
            task.output_path = archive_final
            if task.engine and task.engine != "skip":
                task.engine = f"{task.engine} + {bundle_label}"
            else:
                task.engine = bundle_label
            task.message = f"Bundled into {archive_final.name}"
            if on_update is not None:
                on_update(task)

        return summarize_tasks(
            tasks,
            archive_path=archive_final,
            override_output_bytes=archive_size,
        )
    finally:
        safe_unlink(archive_tmp)
        safe_rmtree(staging)
