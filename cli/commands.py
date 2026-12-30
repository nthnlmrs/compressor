"""Headless CLI commands for SmartCompress (strictly zero PySide6 imports)."""

from __future__ import annotations

import argparse
import json
import platform
import sys
import threading
from pathlib import Path
from typing import Any

import psutil

from core.bundler import run_bundle
from core.detector import Detection
from core.governor import GovernorEvent, ResourceGovernor, build_profile, logical_cores
from core.models import (
    BatchSummary,
    CompressionSettings,
    ExecMode,
    FileTask,
    QualityProfile,
    ResourceMode,
    TaskStatus,
    VideoPreset,
)
from core.router import build_task, run_batch, select_engine
from core.utils import human_size, iter_input_files
from engines.base import probe_capabilities

_WINGET_HINTS: dict[str, str] = {
    "ffmpeg": "winget install -e --id Gyan.FFmpeg",
    "oxipng": "winget install -e --id Shssoichiro.Oxipng",
    "7z": "winget install -e --id 7zip.7zip",
    "upx": "winget install -e --id UPX.UPX",
}


def _cpu_model_name() -> str:
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "ProcessorNameString")
                if isinstance(val, str) and val.strip():
                    return val.strip()
        except OSError:
            pass
    return platform.processor() or platform.machine() or "Unknown CPU"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="smartcompress",
        description="Universal Lossless & Smart Compression Tool (Hybrid Desktop GUI + CLI)",
    )
    sub = parser.add_subparsers(dest="command")

    # gui subcommand
    p_gui = sub.add_parser("gui", help="Launch the PySide6 Desktop GUI")
    p_gui.add_argument(
        "--smoke-test",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    # compress subcommand
    p_comp = sub.add_parser(
        "compress",
        help="Compress one or more files or directories headlessly",
    )
    p_comp.add_argument(
        "paths",
        nargs="+",
        type=Path,
        help="Input file(s) or folder(s)",
    )
    p_comp.add_argument(
        "--mode",
        choices=[m.value for m in ExecMode],
        default=ExecMode.INDIVIDUAL.value,
        help="Execution mode: individual or bundle (default: individual)",
    )
    p_comp.add_argument(
        "--profile",
        choices=[p.value for p in QualityProfile],
        default=QualityProfile.LOSSLESS.value,
        help="Quality profile: lossless or smallest (default: lossless)",
    )
    p_comp.add_argument(
        "--video-preset",
        choices=[v.value for v in VideoPreset],
        default=VideoPreset.MEDIA.value,
        help="Video preset: zoom, media, or lossless (default: media)",
    )
    p_comp.add_argument(
        "--resource",
        choices=[r.value for r in ResourceMode],
        default=ResourceMode.MEDIUM.value,
        help="Resource governor tier: low, medium, or high (default: medium)",
    )
    p_comp.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Target output directory (default: beside source with suffix)",
    )
    p_comp.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite source files in-place when output format matches",
    )
    p_comp.add_argument(
        "--suffix",
        default=".min",
        help="Filename suffix when outputting beside source (default: .min)",
    )
    p_comp.add_argument(
        "--no-nvenc",
        action="store_true",
        help="Disable NVIDIA NVENC hardware encoding",
    )
    p_comp.add_argument(
        "--enable-upx",
        action="store_true",
        help="Opt-in UPX packing for EXE/DLL executables",
    )
    p_comp.add_argument(
        "--jxl",
        action="store_true",
        help="Enable lossless JPEG-to-JXL transcode when cjxl is installed",
    )
    p_comp.add_argument(
        "--smart-q85",
        action="store_true",
        help="Enable Visually Lossless Smart Q85 JPEG re-encoding (smallest profile)",
    )
    p_comp.add_argument(
        "--lossless-webp",
        action="store_true",
        help="Convert lossless PNG/BMP/TIFF images to lossless WebP",
    )
    p_comp.add_argument(
        "--voice-opus",
        action="store_true",
        help="Encode audio to 48 kbps mono Opus voice preset (smallest profile)",
    )
    p_comp.add_argument(
        "--fps-cap",
        type=int,
        choices=[15, 24],
        default=None,
        help="Optional FPS cap for the Zoom / Screen-Record video preset",
    )
    p_comp.add_argument(
        "--archive-format",
        choices=["tar.zst", "7z", "zip"],
        default="tar.zst",
        help="Bundle archive format: tar.zst, 7z, or zip (default: tar.zst)",
    )
    p_comp.add_argument(
        "--generic-format",
        choices=["zst", "7z", "zip"],
        default="zst",
        help="Catch-all format for generic files: zst, 7z, or zip (default: zst)",
    )
    p_comp.add_argument(
        "--zstd-level",
        type=int,
        default=19,
        help="Zstandard compression level 1..19 (default: 19)",
    )
    p_comp.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip post-compression verification checks",
    )
    p_comp.add_argument(
        "--no-recursive",
        action="store_true",
        help="Do not recurse into subdirectories",
    )
    p_comp.add_argument(
        "--bundle-name",
        default=None,
        help="Custom filename for the output bundle archive",
    )
    p_comp.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect inputs and display routing plan without writing files",
    )
    p_comp.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON summary",
    )
    p_comp.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress per-file progress output",
    )

    # doctor subcommand
    p_doc = sub.add_parser(
        "doctor",
        help="Probe Python environment, CPU/GPU hardware, and optional CLI binaries",
    )
    p_doc.add_argument(
        "--json",
        action="store_true",
        help="Emit doctor report as JSON",
    )

    return parser


def _settings_from_args(args: argparse.Namespace) -> CompressionSettings:
    return CompressionSettings(
        profile=QualityProfile(args.profile),
        video_preset=VideoPreset(args.video_preset),
        use_nvenc=not args.no_nvenc,
        resource_mode=ResourceMode(args.resource),
        output_dir=args.output,
        overwrite=args.overwrite,
        suffix=args.suffix,
        enable_upx=args.enable_upx,
        enable_jxl=args.jxl,
        jpeg_smart_q85=args.smart_q85,
        lossless_webp=args.lossless_webp,
        audio_voice_opus=args.voice_opus,
        fps_cap=args.fps_cap,
        archive_format=args.archive_format,
        generic_format=args.generic_format,
        zstd_level=max(1, min(19, int(args.zstd_level))),
        verify=not args.no_verify,
        bundle_name=args.bundle_name,
    )


def _format_task_line(idx: int, total: int, task: FileTask) -> str:
    comp_str = (
        human_size(task.compressed_size)
        if task.compressed_size is not None
        else human_size(task.size)
    )
    pct_str = f"-{task.saved_pct:.1f}%" if task.saved_bytes > 0 else "0.0%"
    eng = f" [{task.engine}]" if task.engine else ""
    note = f" — {task.message}" if task.message and task.status in (TaskStatus.FAILED, TaskStatus.SKIPPED_OPTIMAL) else ""
    return (
        f"[{idx}/{total}] {task.status.value:<25} {task.path.name:<32} "
        f"{human_size(task.size):>10} -> {comp_str:>10} ({pct_str:>6}){eng}{note}"
    )


def cmd_compress(args: argparse.Namespace) -> int:
    settings = _settings_from_args(args)
    exec_mode = ExecMode(args.mode)

    discovered = list(
        iter_input_files(args.paths, recursive=not args.no_recursive)
    )
    if not discovered:
        if args.json:
            print(json.dumps({"error": "No input files found", "total": 0}))
        else:
            print("No input files found.", file=sys.stderr)
        return 1

    tasks = [build_task(p, root) for p, root in discovered]

    if args.dry_run:
        plan_rows: list[dict[str, Any]] = []
        for task in tasks:
            det = Detection(category=task.category, fmt=task.fmt, mime=task.mime)
            eng, note = select_engine(task, det, settings)
            plan_rows.append(
                {
                    "path": str(task.path),
                    "size": task.size,
                    "category": task.category.value,
                    "format": task.fmt,
                    "engine": eng.name,
                    "note": note,
                }
            )
        if args.json:
            print(json.dumps({"dry_run": True, "files": plan_rows}, indent=2))
        else:
            print(
                f"Dry-run plan ({len(tasks)} files, mode={exec_mode.value}, "
                f"profile={settings.profile.value}, resource={settings.resource_mode.label}):"
            )
            for row in plan_rows:
                extra = f" ({row['note']})" if row["note"] else ""
                print(
                    f"  {Path(row['path']).name:<32} {row['category']:<9} "
                    f"{row['format']:<6} {human_size(row['size']):>10} -> {row['engine']}{extra}"
                )
        return 0

    print_lock = threading.Lock()
    completed_count = 0
    total = len(tasks)
    reported_ids: set[int] = set()

    def _on_gov_event(ev: GovernorEvent) -> None:
        if args.quiet or args.json:
            return
        if ev.kind == "nvenc_fallback":
            with print_lock:
                print(
                    f"[Governor] NVENC session limit reached — falling back to "
                    f"{ev.data.get('slots', 1)} GPU slot(s)."
                )
        elif ev.kind == "mode_changed":
            with print_lock:
                print(f"[Governor] Switched resource tier to {ev.data['mode'].label}.")

    def _on_task_update(task: FileTask) -> None:
        nonlocal completed_count
        if task.status in (TaskStatus.PENDING, TaskStatus.RUNNING):
            return
        if args.quiet or args.json:
            return
        with print_lock:
            if exec_mode == ExecMode.INDIVIDUAL or task.status in (
                TaskStatus.BUNDLED,
                TaskStatus.SKIPPED_OPTIMAL,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
            ):
                if task.id not in reported_ids:
                    reported_ids.add(task.id)
                    completed_count += 1
                    print(_format_task_line(completed_count, total, task))

    governor = ResourceGovernor(mode=settings.resource_mode, on_event=_on_gov_event)
    result_box: dict[str, BatchSummary | None] = {"summary": None}
    error_box: dict[str, BaseException | None] = {"exc": None}

    def _runner() -> None:
        try:
            if exec_mode == ExecMode.BUNDLE:
                result_box["summary"] = run_bundle(
                    tasks, settings, governor, on_update=_on_task_update
                )
            else:
                result_box["summary"] = run_batch(
                    tasks, settings, governor, on_update=_on_task_update
                )
        except BaseException as exc:  # pragma: no cover - defensive capture
            error_box["exc"] = exc

    worker = threading.Thread(target=_runner, name="sc-cli-runner", daemon=True)
    worker.start()
    try:
        while worker.is_alive():
            worker.join(timeout=0.2)
    except KeyboardInterrupt:
        if not args.quiet and not args.json:
            print("\nInterrupt received — cancelling safely and cleaning up temp files...")
        governor.cancel()
        worker.join(timeout=30.0)

    if error_box["exc"] is not None:
        raise error_box["exc"]

    summary = result_box["summary"] or BatchSummary(total=len(tasks))

    if args.json:
        payload = {
            "mode": exec_mode.value,
            "profile": settings.profile.value,
            "resource": settings.resource_mode.value,
            "total": summary.total,
            "done": summary.done,
            "skipped": summary.skipped,
            "failed": summary.failed,
            "cancelled": summary.cancelled,
            "original_bytes": summary.original_bytes,
            "output_bytes": summary.output_bytes,
            "saved_bytes": summary.saved_bytes,
            "archive_path": str(summary.archive_path) if summary.archive_path else None,
            "tasks": [
                {
                    "path": str(t.path),
                    "category": t.category.value,
                    "format": t.fmt,
                    "status": t.status.value,
                    "original_bytes": t.size,
                    "compressed_bytes": t.compressed_size,
                    "engine": t.engine,
                    "output_path": str(t.output_path) if t.output_path else None,
                    "message": t.message,
                }
                for t in tasks
            ],
        }
        print(json.dumps(payload, indent=2))
    elif not args.quiet:
        pct = (
            (summary.saved_bytes / summary.original_bytes) * 100.0
            if summary.original_bytes > 0
            else 0.0
        )
        print("-" * 78)
        print(
            f"Summary: {summary.done} done, {summary.skipped} skipped, "
            f"{summary.failed} failed, {summary.cancelled} cancelled"
        )
        print(
            f"Total:   {human_size(summary.original_bytes)} -> "
            f"{human_size(summary.output_bytes)} "
            f"(Saved {human_size(summary.saved_bytes)} / {pct:.1f}%)"
        )
        if summary.archive_path is not None:
            print(f"Archive: {summary.archive_path}")

    return 1 if summary.failed > 0 else 0


def cmd_doctor(args: argparse.Namespace) -> int:
    caps = probe_capabilities(force=True)
    cores_logical = logical_cores()
    cores_physical = psutil.cpu_count(logical=False) or cores_logical
    vm = psutil.virtual_memory()
    cpu_name = _cpu_model_name()

    profiles = {
        mode.value: build_profile(mode, cores_logical) for mode in ResourceMode
    }

    missing_winget = {
        bin_name: hint
        for bin_name, hint in _WINGET_HINTS.items()
        if not caps.binaries.get(bin_name)
    }

    report: dict[str, Any] = {
        "python": {
            "version": platform.python_version(),
            "executable": sys.executable,
        },
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "cpu": {
            "name": cpu_name,
            "physical_cores": cores_physical,
            "logical_cores": cores_logical,
        },
        "memory": {
            "total_bytes": vm.total,
            "available_bytes": vm.available,
        },
        "gpu": {
            "name": caps.gpu_name,
            "nvenc_av1": caps.nvenc_av1,
            "nvenc_hevc": caps.nvenc_hevc,
            "nvenc_available": caps.nvenc_available,
        },
        "ffmpeg_version": caps.ffmpeg_version,
        "packages": caps.packages,
        "binaries": caps.binaries,
        "profiles": {
            k: {
                "cpu_workers": p.cpu_workers,
                "nvenc_slots": p.nvenc_slots,
                "win_priority": p.win_priority_name,
                "posix_nice": p.posix_nice,
                "ffmpeg_threads": p.ffmpeg_threads,
                "zstd_threads": p.zstd_threads,
            }
            for k, p in profiles.items()
        },
        "install_hints": missing_winget,
    }

    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print("=== SmartCompress Doctor ===")
    print(f"Python:   {report['python']['version']} ({report['python']['executable']})")
    print(f"OS:       {report['os']}")
    print(
        f"CPU:      {cpu_name} ({cores_physical} physical / {cores_logical} logical threads)"
    )
    print(
        f"Memory:   {human_size(vm.available)} available / {human_size(vm.total)} total"
    )
    print(f"GPU:      {caps.gpu_name or 'Not detected'}")
    print(
        f"NVENC:    av1_nvenc={'YES' if caps.nvenc_av1 else 'no'} | "
        f"hevc_nvenc={'YES' if caps.nvenc_hevc else 'no'}"
    )
    if caps.ffmpeg_version:
        print(f"FFmpeg:   {caps.ffmpeg_version}")

    print("\nPython Packages:")
    for pkg, ver in caps.packages.items():
        status = f"v{ver}" if ver else "MISSING"
        print(f"  {pkg:<12} {status}")

    print("\nExternal Power Tools (Optional):")
    for name, path in caps.binaries.items():
        status = path if path else "not found"
        print(f"  {name:<12} {status}")

    print("\nResource Governor Profiles (auto-tuned for this CPU):")
    print(
        f"  {'Tier':<8} {'CPU':>4} {'NVENC':>6} {'FFmpegT':>8} "
        f"{'ZstdT':>6} {'Win Priority':<28} {'Nice':>4}"
    )
    for mode in ResourceMode:
        p = profiles[mode.value]
        print(
            f"  {mode.label:<8} {p.cpu_workers:>4} {p.nvenc_slots:>6} "
            f"{p.ffmpeg_threads:>8} {p.zstd_threads:>6} "
            f"{p.win_priority_name:<28} {p.posix_nice:>4}"
        )

    if missing_winget:
        print("\nOptional Windows install hints (winget):")
        for tool, cmd in missing_winget.items():
            print(f"  # {tool}\n  {cmd}")

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "compress":
        return cmd_compress(args)
    if args.command == "doctor":
        return cmd_doctor(args)

    parser.print_help()
    return 0
