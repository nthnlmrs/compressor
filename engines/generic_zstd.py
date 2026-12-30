"""Universal lossless catch-all compression engine (zstandard / 7z / stdlib lzma)."""

from __future__ import annotations

import hashlib
import lzma
import tempfile
import zipfile
from pathlib import Path
from typing import BinaryIO

import psutil

from core.detector import Detection
from core.models import (
    Category,
    CompressionSettings,
    EngineResult,
    ExecContext,
    ResourceMode,
    ResourceProfile,
)
from core.utils import (
    CHUNK_SIZE,
    copy_stream,
    find_binary,
    iter_chunks,
    run_subprocess,
    sha256_file,
)
from engines.base import BaseEngine

try:
    import zstandard

    HAS_ZSTD = True
except ImportError:
    zstandard = None  # type: ignore[assignment]
    HAS_ZSTD = False

try:
    import py7zr

    HAS_PY7ZR = True
except ImportError:
    py7zr = None  # type: ignore[assignment]
    HAS_PY7ZR = False

_TWO_GIB = 2 * 1024 * 1024 * 1024
_LDM_THRESHOLD = 256 * 1024 * 1024


def effective_zstd_level(requested_level: int) -> int:
    """Clamp Zstd level to [1, 19] and adapt down to 12 when available RAM < 2 GB."""
    level = max(1, min(int(requested_level), 19))
    try:
        if psutil.virtual_memory().available < _TWO_GIB:
            level = min(level, 12)
    except OSError:
        pass
    return level


def make_zstd_compressor(
    profile: ResourceProfile,
    source_size: int,
    level: int,
) -> tuple[zstandard.ZstdCompressor, int]:
    """Create a memory-bounded, multi-threaded ZstdCompressor for streaming use."""
    if not HAS_ZSTD or zstandard is None:
        raise RuntimeError("zstandard package is not installed")

    eff_level = effective_zstd_level(level)
    max_wlog = 24 if profile.mode == ResourceMode.LOW else 27
    known_size = source_size >= 0
    enable_ldm = known_size and source_size > _LDM_THRESHOLD

    kwargs: dict[str, object] = {
        "threads": profile.zstd_threads,
        "enable_ldm": enable_ldm,
        "write_checksum": True,
        "write_content_size": known_size,
    }
    if known_size:
        kwargs["source_size"] = source_size

    params = zstandard.ZstdCompressionParameters.from_level(eff_level, **kwargs)
    if params.window_log > max_wlog:
        params = zstandard.ZstdCompressionParameters.from_level(
            eff_level,
            window_log=max_wlog,
            **kwargs,
        )

    return zstandard.ZstdCompressor(compression_params=params), eff_level


def zstd_compress_stream(
    src_f: BinaryIO,
    dst_f: BinaryIO,
    profile: ResourceProfile,
    source_size: int,
    level: int,
    ctx: ExecContext | None = None,
) -> int:
    """Stream-compress `src_f` into `dst_f` in 8 MB chunks using Zstandard."""
    cctx, eff_level = make_zstd_compressor(profile, source_size, level)
    writer_kwargs: dict[str, object] = {"closefd": False}
    if source_size >= 0:
        writer_kwargs["size"] = source_size
    writer = cctx.stream_writer(dst_f, **writer_kwargs)
    try:
        for chunk in iter_chunks(src_f, CHUNK_SIZE):
            if ctx is not None:
                ctx.check_cancel()
            writer.write(chunk)
    finally:
        writer.close()
    return eff_level


def _verify_zstd_sha256(src: Path, compressed: Path, ctx: ExecContext) -> bool:
    if not HAS_ZSTD or zstandard is None:
        return False
    expected = sha256_file(src, ctx=ctx)
    digest = hashlib.sha256()
    dctx = zstandard.ZstdDecompressor()
    with open(compressed, "rb") as fin:
        reader = dctx.stream_reader(fin, closefd=False)
        try:
            while True:
                ctx.check_cancel()
                chunk = reader.read(CHUNK_SIZE)
                if not chunk:
                    break
                digest.update(chunk)
        finally:
            reader.close()
    return digest.hexdigest() == expected


def _verify_xz_sha256(src: Path, compressed: Path, ctx: ExecContext) -> bool:
    expected = sha256_file(src, ctx=ctx)
    digest = hashlib.sha256()
    with lzma.open(compressed, "rb") as fin:
        while True:
            ctx.check_cancel()
            chunk = fin.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest() == expected


def _verify_7z_sha256(
    src: Path,
    compressed: Path,
    ctx: ExecContext,
    use_cli: bool,
) -> bool:
    expected = sha256_file(src, ctx=ctx)
    if use_cli:
        seven_z = find_binary("7z")
        if seven_z:
            with tempfile.TemporaryDirectory(prefix="sc_verify7z_") as tmpdir:
                res = run_subprocess(
                    [seven_z, "x", "-bd", "-y", f"-o{tmpdir}", str(compressed)],
                    ctx.profile,
                    ctx,
                )
                if res.returncode != 0:
                    return False
                extracted = Path(tmpdir) / src.name
                if not extracted.is_file():
                    return False
                return sha256_file(extracted, ctx=ctx) == expected
    if HAS_PY7ZR and py7zr is not None:
        with tempfile.TemporaryDirectory(prefix="sc_verify7z_") as tmpdir:
            with py7zr.SevenZipFile(compressed, "r") as zf:
                zf.extractall(path=tmpdir)
            extracted = Path(tmpdir) / src.name
            if not extracted.is_file():
                return False
            return sha256_file(extracted, ctx=ctx) == expected
    return False


def _verify_zip_sha256(src: Path, compressed: Path, ctx: ExecContext) -> bool:
    expected = sha256_file(src, ctx=ctx)
    digest = hashlib.sha256()
    with zipfile.ZipFile(compressed, "r") as zf:
        if zf.testzip() is not None:
            return False
        with zf.open(src.name, "r") as fin:
            while True:
                ctx.check_cancel()
                chunk = fin.read(CHUNK_SIZE)
                if not chunk:
                    break
                digest.update(chunk)
    return digest.hexdigest() == expected


class GenericEngine(BaseEngine):
    """Bit-for-bit lossless universal compressor (Zstandard, ZIP, 7z LZMA2, or LZMA/XZ)."""

    name = "generic"
    categories = (Category.OTHER,)

    def is_available(self) -> bool:
        return True

    def supports(self, det: Detection, settings: CompressionSettings) -> bool:
        return True

    def _backend(self, settings: CompressionSettings) -> str:
        if settings.generic_format == "zip":
            return "zip"
        if settings.generic_format == "7z":
            if find_binary("7z"):
                return "7z-cli"
            if HAS_PY7ZR:
                return "py7zr"
            return "xz"
        if HAS_ZSTD:
            return "zst"
        return "xz"

    def output_suffix(
        self,
        src: Path,
        det: Detection,
        settings: CompressionSettings,
    ) -> str:
        backend = self._backend(settings)
        ext_map = {
            "zst": ".zst",
            "zip": ".zip",
            "7z-cli": ".7z",
            "py7zr": ".7z",
            "xz": ".xz",
        }
        return f"{src.suffix}{ext_map[backend]}"

    def compress(
        self,
        src: Path,
        dst_tmp: Path,
        det: Detection,
        settings: CompressionSettings,
        ctx: ExecContext,
    ) -> EngineResult:
        ctx.check_cancel()
        backend = self._backend(settings)
        size = src.stat().st_size

        if backend == "zst":
            with open(src, "rb") as fin, open(dst_tmp, "wb") as fout:
                eff_level = zstd_compress_stream(
                    fin,
                    fout,
                    ctx.profile,
                    source_size=size,
                    level=settings.zstd_level,
                    ctx=ctx,
                )
            label = f"zstd-{eff_level}"
            if settings.verify and not _verify_zstd_sha256(src, dst_tmp, ctx):
                return EngineResult(
                    success=False,
                    engine=label,
                    message="SHA-256 verification failed after Zstd compression",
                )
            return EngineResult(success=True, output_path=dst_tmp, engine=label)

        if backend == "zip":
            with zipfile.ZipFile(
                dst_tmp,
                "w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=9,
                allowZip64=True,
                strict_timestamps=False,
            ) as zout:
                zinfo = zipfile.ZipInfo.from_file(
                    src,
                    arcname=src.name,
                    strict_timestamps=False,
                )
                zinfo.compress_type = zipfile.ZIP_DEFLATED
                with open(src, "rb") as fin, zout.open(
                    zinfo, "w", force_zip64=(size >= 0x7FFFFFFF)
                ) as fout:
                    copy_stream(fin, fout, ctx=ctx, chunk_size=CHUNK_SIZE)
            if settings.verify and not _verify_zip_sha256(src, dst_tmp, ctx):
                return EngineResult(
                    success=False,
                    engine="zip-deflate9",
                    message="SHA-256 verification failed after ZIP compression",
                )
            return EngineResult(
                success=True,
                output_path=dst_tmp,
                engine="zip-deflate9",
            )

        if backend == "7z-cli":
            seven_z = find_binary("7z")
            if not seven_z:
                return EngineResult(
                    success=False,
                    engine="7z-lzma2",
                    message="7z binary disappeared before execution",
                )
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
                str(dst_tmp),
                str(src),
            ]
            res = run_subprocess(cmd, ctx.profile, ctx)
            if res.returncode != 0 or not dst_tmp.is_file():
                err = (res.stderr or res.stdout).strip()[:300]
                return EngineResult(
                    success=False,
                    engine="7z-lzma2",
                    message=f"7z failed (rc={res.returncode}): {err}",
                )
            if settings.verify and not _verify_7z_sha256(src, dst_tmp, ctx, use_cli=True):
                return EngineResult(
                    success=False,
                    engine="7z-lzma2",
                    message="SHA-256 verification failed after 7z compression",
                )
            return EngineResult(success=True, output_path=dst_tmp, engine="7z-lzma2")

        if backend == "py7zr" and py7zr is not None:
            ctx.check_cancel()
            filters = [{"id": py7zr.FILTER_LZMA2, "preset": 9}]
            with py7zr.SevenZipFile(dst_tmp, "w", filters=filters) as zf:
                zf.write(src, arcname=src.name)
            ctx.check_cancel()
            if settings.verify and not _verify_7z_sha256(src, dst_tmp, ctx, use_cli=False):
                return EngineResult(
                    success=False,
                    engine="py7zr-lzma2",
                    message="SHA-256 verification failed after py7zr compression",
                )
            return EngineResult(success=True, output_path=dst_tmp, engine="py7zr-lzma2")

        # Pure stdlib LZMA (.xz) fallback
        with open(src, "rb") as fin, lzma.open(
            dst_tmp, "wb", preset=9 | lzma.PRESET_EXTREME
        ) as fout:
            for chunk in iter_chunks(fin, CHUNK_SIZE):
                ctx.check_cancel()
                fout.write(chunk)
        if settings.verify and not _verify_xz_sha256(src, dst_tmp, ctx):
            return EngineResult(
                success=False,
                engine="lzma-xz",
                message="SHA-256 verification failed after LZMA compression",
            )
        return EngineResult(success=True, output_path=dst_tmp, engine="lzma-xz")
