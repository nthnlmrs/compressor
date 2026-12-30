"""Streaming I/O, binary discovery, temp-file staging, and governed subprocess utilities."""

from __future__ import annotations

import functools
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import BinaryIO

import psutil

from core.governor import apply_child_priority, priority_creationflags
from core.models import ExecContext, ResourceProfile, TaskCancelled

# Fixed 8 MB chunk size for all streaming I/O, hashing, and archiving.
CHUNK_SIZE = 8 * 1024 * 1024

_MULTI_SUFFIXES = (".tar.zst", ".tar.xz", ".tar.gz", ".tar.bz2")


def human_size(n: int | float) -> str:
    """Format a byte count into a human-readable string."""
    value = float(n)
    negative = value < 0
    value = abs(value)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if value < 1024.0 or unit == "PB":
            prefix = "-" if negative else ""
            if unit == "B":
                return f"{prefix}{int(value)} B"
            return f"{prefix}{value:.2f} {unit}"
        value /= 1024.0
    return f"{int(n)} B"


def iter_chunks(f: BinaryIO, chunk_size: int = CHUNK_SIZE) -> Iterator[bytes]:
    """Yield fixed-size binary chunks from an open file-like stream."""
    while True:
        chunk = f.read(chunk_size)
        if not chunk:
            break
        yield chunk


def copy_stream(
    src_f: BinaryIO,
    dst_f: BinaryIO,
    ctx: ExecContext | None = None,
    chunk_size: int = CHUNK_SIZE,
) -> int:
    """Copy bytes between streams in fixed chunks with cooperative cancellation."""
    total = 0
    for chunk in iter_chunks(src_f, chunk_size):
        if ctx is not None:
            ctx.check_cancel()
        dst_f.write(chunk)
        total += len(chunk)
    return total


def copy_file(src: Path, dst: Path, ctx: ExecContext | None = None) -> int:
    """Stream-copy a file in fixed 8 MB chunks, creating parent directories."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        return copy_stream(fin, fout, ctx=ctx)


def sha256_file(path: Path, ctx: ExecContext | None = None) -> str:
    """Compute the SHA-256 hex digest of a file in fixed 8 MB streaming chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as fin:
        for chunk in iter_chunks(fin):
            if ctx is not None:
                ctx.check_cancel()
            digest.update(chunk)
    return digest.hexdigest()


@functools.lru_cache(maxsize=None)
def find_binary(name: str) -> str | None:
    """Locate an external binary via PATH and common Windows installation paths."""
    found = shutil.which(name)
    if found:
        return found

    if sys.platform == "win32":
        exe_name = name if name.lower().endswith(".exe") else f"{name}.exe"
        candidates: list[Path] = []
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(
                Path(local_app_data) / "Microsoft" / "WinGet" / "Links" / exe_name
            )
        if name.lower() in ("7z", "7z.exe"):
            candidates.extend(
                [
                    Path(r"C:\Program Files\7-Zip\7z.exe"),
                    Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
                ]
            )
        for cand in candidates:
            if cand.is_file():
                return str(cand)

    return None


def clear_binary_cache() -> None:
    """Clear the cached binary lookup table (useful after installs or in tests)."""
    cache_clear = getattr(find_binary, "cache_clear", None)
    if callable(cache_clear):
        cache_clear()


def make_temp_path(directory: Path, final_suffix: str) -> Path:
    """Allocate a unique temporary staging path in `directory` without creating it."""
    directory.mkdir(parents=True, exist_ok=True)
    suffix = final_suffix if (not final_suffix or final_suffix.startswith(".")) else f".{final_suffix}"
    return directory / f".{uuid.uuid4().hex}.sctmp{suffix}"


def safe_unlink(path: Path | None) -> None:
    """Delete a file if it exists, suppressing OS errors."""
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def safe_rmtree(path: Path | None) -> None:
    """Recursively remove a directory if it exists, suppressing OS errors."""
    if path is None:
        return
    try:
        shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


def split_name_and_suffix(name: str) -> tuple[str, str]:
    """Split a filename into (stem, suffix), preserving compound archive suffixes."""
    lower = name.lower()
    for multi in _MULTI_SUFFIXES:
        if lower.endswith(multi):
            return name[: -len(multi)], name[-len(multi) :]
    p = Path(name)
    return p.stem, p.suffix


def unique_path(path: Path) -> Path:
    """Return `path` if unused, otherwise append ` (1)`, ` (2)`, ... before the suffix."""
    if not path.exists():
        return path
    stem, suffix = split_name_and_suffix(path.name)
    idx = 1
    while True:
        candidate = path.with_name(f"{stem} ({idx}){suffix}")
        if not candidate.exists():
            return candidate
        idx += 1


def iter_input_files(
    paths: Iterable[Path],
    recursive: bool = True,
) -> Iterator[tuple[Path, Path | None]]:
    """Yield `(resolved_file_path, root_dir_or_None)` skipping symlinks and temp files."""
    seen: set[Path] = set()
    for raw in paths:
        p = Path(raw)
        if not p.exists():
            continue
        if p.is_file():
            if ".sctmp" in p.name:
                continue
            resolved = p.resolve()
            if resolved not in seen:
                seen.add(resolved)
                yield resolved, None
        elif p.is_dir():
            root = p.resolve()
            if recursive:
                for dirpath, dirs, files in os.walk(root, followlinks=False):
                    dp = Path(dirpath)
                    dirs[:] = sorted(d for d in dirs if not (dp / d).is_symlink())
                    for fname in sorted(files):
                        if ".sctmp" in fname:
                            continue
                        fpath = dp / fname
                        if fpath.is_symlink():
                            continue
                        resolved = fpath.resolve()
                        if resolved not in seen:
                            seen.add(resolved)
                            yield resolved, root
            else:
                for child in sorted(root.iterdir()):
                    if child.is_symlink() or not child.is_file():
                        continue
                    if ".sctmp" in child.name:
                        continue
                    resolved = child.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        yield resolved, root


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Gracefully stop a subprocess and its entire descendant tree, leaving zero orphans."""
    tracked: dict[int, psutil.Process] = {}
    parent_ps: psutil.Process | None = None
    try:
        parent_ps = psutil.Process(proc.pid)
        tracked[parent_ps.pid] = parent_ps
        for child in parent_ps.children(recursive=True):
            tracked[child.pid] = child
    except (psutil.Error, OSError):
        parent_ps = None

    # 1. On Windows, send CTRL_BREAK_EVENT to the isolated process group first so CLI tools
    #    like ffmpeg and 7z can flush/close cleanly before hard termination.
    if sys.platform == "win32" and proc.poll() is None:
        ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
        if ctrl_break is not None:
            try:
                proc.send_signal(ctrl_break)
            except OSError:
                pass
            try:
                proc.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                pass

    # Refresh child snapshot in case descendants spawned right before the break signal.
    if parent_ps is not None:
        try:
            for child in parent_ps.children(recursive=True):
                tracked[child.pid] = child
        except (psutil.Error, OSError):
            pass

    # 2. Terminate descendants first, then the root child process.
    for pid, ps_proc in list(tracked.items()):
        if pid == proc.pid:
            continue
        try:
            ps_proc.terminate()
        except (psutil.Error, OSError):
            pass

    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass

    # 3. Wait for the full process tree; escalate to force-kill for any survivors.
    if tracked:
        _, alive = psutil.wait_procs(list(tracked.values()), timeout=3.0)
        if alive:
            for survivor in alive:
                try:
                    survivor.kill()
                except (psutil.Error, OSError):
                    pass
            psutil.wait_procs(alive, timeout=2.0)

    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def run_subprocess(
    cmd: list[str],
    profile: ResourceProfile,
    ctx: ExecContext | None,
    cwd: Path | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run an external command with governed OS priority and crash-safe tree cleanup."""
    if ctx is not None:
        ctx.check_cancel()

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        cwd=str(cwd) if cwd is not None else None,
        creationflags=priority_creationflags(profile),
    )
    try:
        apply_child_priority(proc.pid, profile)

        deadline = (time.monotonic() + timeout) if timeout is not None else None
        while True:
            if ctx is not None and ctx.cancel_event.is_set():
                _terminate_process_tree(proc)
                try:
                    proc.communicate(timeout=1.0)
                except Exception:
                    pass
                raise TaskCancelled("Subprocess cancelled by user")

            wait_slice = 0.5
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _terminate_process_tree(proc)
                    try:
                        stdout, stderr = proc.communicate(timeout=1.0)
                    except Exception:
                        stdout, stderr = "", ""
                    raise subprocess.TimeoutExpired(
                        cmd=cmd,
                        timeout=timeout or 0.0,
                        output=stdout,
                        stderr=stderr,
                    )
                wait_slice = min(wait_slice, remaining)

            try:
                stdout, stderr = proc.communicate(timeout=wait_slice)
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=proc.returncode,
                    stdout=stdout,
                    stderr=stderr,
                )
            except subprocess.TimeoutExpired:
                continue
    finally:
        if proc.poll() is None:
            _terminate_process_tree(proc)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
