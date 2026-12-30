"""Lossless and smart image optimization engine (oxipng, jpegtran, cjxl, Pillow)."""

from __future__ import annotations

import struct
from pathlib import Path

from PIL import Image, ImageOps

from core.detector import Detection
from core.models import (
    Category,
    CompressionSettings,
    EngineResult,
    ExecContext,
    QualityProfile,
)
from core.utils import (
    copy_stream,
    find_binary,
    make_temp_path,
    run_subprocess,
    safe_unlink,
)
from engines.base import BaseEngine

# Note: Pillow decodes raster frames into memory; this is inherent to pixel-level encoding.
_MAX_PIXEL_VERIFY_COUNT = 50_000_000
_SUPPORTED_FORMATS = frozenset({"png", "bmp", "tiff", "jpeg", "webp"})

# JPEG marker constants for pure-Python lossless metadata stripping
_JPEG_DROP_MARKERS = frozenset({0xE1, *range(0xE3, 0xEE), 0xEF, 0xFE})
_JPEG_STANDALONE_MARKERS = frozenset({0x01, *range(0xD0, 0xD8)})


def pixels_equal(path_a: Path, path_b: Path) -> bool:
    """Verify pixel-for-pixel equality for images up to 50 megapixels."""
    with Image.open(path_a) as im_a, Image.open(path_b) as im_b:
        if im_a.size != im_b.size:
            return False
        w, h = im_a.size
        if w * h > _MAX_PIXEL_VERIFY_COUNT:
            return True
        if im_a.mode == im_b.mode:
            return im_a.tobytes() == im_b.tobytes()
        target_mode = (
            "RGBA"
            if ("A" in im_a.getbands() or "A" in im_b.getbands() or "transparency" in im_a.info or "transparency" in im_b.info)
            else "RGB"
        )
        return im_a.convert(target_mode).tobytes() == im_b.convert(target_mode).tobytes()


def _save_pillow_png(src: Path, dst: Path, verify: bool = True) -> None:
    with Image.open(src) as img:
        save_kwargs: dict[str, object] = {
            "format": "PNG",
            "optimize": True,
            "compress_level": 9,
        }
        icc = img.info.get("icc_profile")
        if icc:
            save_kwargs["icc_profile"] = icc
        if "transparency" in img.info and img.mode in ("P", "L", "RGB"):
            save_kwargs["transparency"] = img.info["transparency"]
        img.save(dst, **save_kwargs)
    if verify and not pixels_equal(src, dst):
        raise RuntimeError("PNG pixel verification mismatch")


def _save_pillow_webp_lossless(src: Path, dst: Path, verify: bool = True) -> None:
    with Image.open(src) as img:
        save_kwargs: dict[str, object] = {
            "format": "WEBP",
            "lossless": True,
            "method": 6,
            "quality": 100,
            "exact": True,
        }
        icc = img.info.get("icc_profile")
        if icc:
            save_kwargs["icc_profile"] = icc
        img.save(dst, **save_kwargs)
    if verify and not pixels_equal(src, dst):
        raise RuntimeError("Lossless WebP pixel verification mismatch")


def optimize_png_lossless(src: Path, dst: Path, ctx: ExecContext) -> str:
    """Losslessly optimize a PNG using oxipng if available, else Pillow."""
    ctx.check_cancel()
    oxipng_bin = find_binary("oxipng")
    if oxipng_bin:
        cmd = [
            oxipng_bin,
            "-o",
            "4",
            "--strip",
            "safe",
            "-t",
            str(ctx.profile.ffmpeg_threads),
            "--out",
            str(dst),
            str(src),
        ]
        res = run_subprocess(cmd, ctx.profile, ctx)
        if res.returncode == 0 and dst.is_file():
            return "oxipng"
        safe_unlink(dst)

    ctx.check_cancel()
    _save_pillow_png(src, dst, verify=True)
    return "pillow-png"


def _strip_jpeg_markers_lossless(src: Path, dst: Path, ctx: ExecContext) -> None:
    """Strip non-essential APP/COM metadata segments from a JPEG without re-encoding."""
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        soi = fin.read(2)
        if soi != b"\xff\xd8":
            raise ValueError("Input file is not a valid JPEG (missing SOI)")
        fout.write(soi)

        while True:
            ctx.check_cancel()
            b = fin.read(1)
            if not b:
                break
            if b != b"\xff":
                # Unexpected trailing byte; copy verbatim with remainder.
                fout.write(b)
                copy_stream(fin, fout, ctx=ctx)
                break

            # Consume fill 0xFF bytes before marker code.
            marker_byte = fin.read(1)
            while marker_byte == b"\xff":
                marker_byte = fin.read(1)
            if not marker_byte:
                break

            m = marker_byte[0]
            if m == 0xD9:  # EOI
                fout.write(b"\xff\xd9")
                break
            if m == 0xDA:  # SOS — entropy-coded scan follows verbatim
                fout.write(b"\xff\xda")
                copy_stream(fin, fout, ctx=ctx)
                break
            if m in _JPEG_STANDALONE_MARKERS:
                fout.write(b"\xff" + marker_byte)
                continue

            len_bytes = fin.read(2)
            if len(len_bytes) < 2:
                raise ValueError("Truncated JPEG segment length")
            seg_len = struct.unpack(">H", len_bytes)[0]
            if seg_len < 2:
                raise ValueError(f"Invalid JPEG segment length: {seg_len}")
            payload = fin.read(seg_len - 2)
            if len(payload) < seg_len - 2:
                raise ValueError("Truncated JPEG segment payload")

            if m in _JPEG_DROP_MARKERS:
                continue
            fout.write(b"\xff" + marker_byte + len_bytes + payload)


def optimize_jpeg_lossless(
    src: Path,
    dst: Path,
    ctx: ExecContext,
    allow_jxl: bool = False,
) -> str:
    """Losslessly optimize a JPEG via cjxl, jpegtran, or pure-Python marker stripping."""
    ctx.check_cancel()
    if allow_jxl:
        cjxl_bin = find_binary("cjxl")
        if cjxl_bin:
            cmd = [
                cjxl_bin,
                str(src),
                str(dst),
                "--lossless_jpeg=1",
                "-e",
                "7",
                f"--num_threads={ctx.profile.ffmpeg_threads}",
            ]
            res = run_subprocess(cmd, ctx.profile, ctx)
            if res.returncode == 0 and dst.is_file():
                return "cjxl-lossless"
            safe_unlink(dst)

    jpegtran_bin = find_binary("jpegtran")
    if jpegtran_bin:
        cmd = [
            jpegtran_bin,
            "-copy",
            "none",
            "-optimize",
            "-progressive",
            "-outfile",
            str(dst),
            str(src),
        ]
        res = run_subprocess(cmd, ctx.profile, ctx)
        if res.returncode == 0 and dst.is_file():
            return "jpegtran"
        safe_unlink(dst)

    _strip_jpeg_markers_lossless(src, dst, ctx)
    return "jpeg-strip"


def _is_multiframe_tiff(path: Path) -> bool:
    try:
        with Image.open(path) as img:
            return getattr(img, "n_frames", 1) > 1
    except OSError:
        return False


def _inspect_webp_kind(path: Path) -> str:
    """Return 'lossless', 'lossy', or 'other' for a WebP file."""
    try:
        with open(path, "rb") as fin:
            header = fin.read(64)
    except OSError:
        return "other"
    if len(header) < 16 or header[:4] != b"RIFF" or header[8:12] != b"WEBP":
        return "other"
    chunk = header[12:16]
    if chunk == b"VP8L":
        return "lossless"
    if chunk == b"VP8 ":
        return "lossy"
    if chunk == b"VP8X":
        # Extended WebP: scan chunk headers to distinguish VP8L vs VP8 / ANIM
        try:
            with open(path, "rb") as fin:
                fin.seek(12)
                saw_vp8l = False
                while True:
                    hdr = fin.read(8)
                    if len(hdr) < 8:
                        break
                    fourcc = hdr[:4]
                    size = struct.unpack("<I", hdr[4:8])[0]
                    if fourcc in (b"VP8 ", b"ANIM", b"ANMF"):
                        return "lossy"
                    if fourcc == b"VP8L":
                        saw_vp8l = True
                    fin.seek(size + (size & 1), 1)
                return "lossless" if saw_vp8l else "other"
        except OSError:
            return "other"
    return "other"


class ImageEngine(BaseEngine):
    """Image compression engine supporting PNG, BMP, TIFF, JPEG, and WebP."""

    name = "image"
    categories = (Category.IMAGE,)

    def is_available(self) -> bool:
        return True

    def supports(self, det: Detection, settings: CompressionSettings) -> bool:
        return det.category == Category.IMAGE and det.fmt in _SUPPORTED_FORMATS

    def output_suffix(
        self,
        src: Path,
        det: Detection,
        settings: CompressionSettings,
    ) -> str:
        if det.fmt == "png":
            return ".webp" if settings.lossless_webp else ".png"
        if det.fmt == "bmp":
            return ".webp" if settings.lossless_webp else ".png"
        if det.fmt == "tiff":
            if _is_multiframe_tiff(src):
                return src.suffix or ".tiff"
            return ".webp" if settings.lossless_webp else ".png"
        if det.fmt == "jpeg":
            if settings.jpeg_smart_q85 and settings.profile == QualityProfile.SMALLEST:
                return src.suffix or ".jpg"
            if settings.enable_jxl and find_binary("cjxl"):
                return ".jxl"
            return src.suffix or ".jpg"
        if det.fmt == "webp":
            return ".webp"
        return src.suffix

    def compress(
        self,
        src: Path,
        dst_tmp: Path,
        det: Detection,
        settings: CompressionSettings,
        ctx: ExecContext,
    ) -> EngineResult:
        ctx.check_cancel()

        if det.fmt == "png":
            if settings.lossless_webp:
                _save_pillow_webp_lossless(src, dst_tmp, verify=settings.verify)
                return EngineResult(
                    success=True,
                    output_path=dst_tmp,
                    engine="pillow-webp-lossless",
                )
            label = optimize_png_lossless(src, dst_tmp, ctx)
            return EngineResult(success=True, output_path=dst_tmp, engine=label)

        if det.fmt == "bmp":
            if settings.lossless_webp:
                _save_pillow_webp_lossless(src, dst_tmp, verify=settings.verify)
                return EngineResult(
                    success=True,
                    output_path=dst_tmp,
                    engine="pillow-webp-lossless",
                )
            if find_binary("oxipng"):
                intermediate = make_temp_path(dst_tmp.parent, ".png")
                try:
                    _save_pillow_png(src, intermediate, verify=settings.verify)
                    label = optimize_png_lossless(intermediate, dst_tmp, ctx)
                finally:
                    safe_unlink(intermediate)
                return EngineResult(success=True, output_path=dst_tmp, engine=label)
            _save_pillow_png(src, dst_tmp, verify=settings.verify)
            return EngineResult(success=True, output_path=dst_tmp, engine="pillow-png")

        if det.fmt == "tiff":
            if _is_multiframe_tiff(src):
                with Image.open(src) as img:
                    img.save(
                        dst_tmp,
                        format="TIFF",
                        save_all=True,
                        compression="tiff_adobe_deflate",
                    )
                return EngineResult(
                    success=True,
                    output_path=dst_tmp,
                    engine="pillow-tiff-deflate",
                )
            if settings.lossless_webp:
                _save_pillow_webp_lossless(src, dst_tmp, verify=settings.verify)
                return EngineResult(
                    success=True,
                    output_path=dst_tmp,
                    engine="pillow-webp-lossless",
                )
            if find_binary("oxipng"):
                intermediate = make_temp_path(dst_tmp.parent, ".png")
                try:
                    _save_pillow_png(src, intermediate, verify=settings.verify)
                    label = optimize_png_lossless(intermediate, dst_tmp, ctx)
                finally:
                    safe_unlink(intermediate)
                return EngineResult(success=True, output_path=dst_tmp, engine=label)
            _save_pillow_png(src, dst_tmp, verify=settings.verify)
            return EngineResult(success=True, output_path=dst_tmp, engine="pillow-png")

        if det.fmt == "jpeg":
            if settings.jpeg_smart_q85 and settings.profile == QualityProfile.SMALLEST:
                with Image.open(src) as raw_img:
                    img = ImageOps.exif_transpose(raw_img)
                    if img.mode not in ("RGB", "L"):
                        img = img.convert("RGB")
                    save_kwargs: dict[str, object] = {
                        "format": "JPEG",
                        "quality": 85,
                        "optimize": True,
                        "progressive": True,
                    }
                    icc = raw_img.info.get("icc_profile")
                    if icc:
                        save_kwargs["icc_profile"] = icc
                    img.save(dst_tmp, **save_kwargs)
                return EngineResult(
                    success=True,
                    output_path=dst_tmp,
                    engine="pillow-q85",
                )
            label = optimize_jpeg_lossless(
                src,
                dst_tmp,
                ctx,
                allow_jxl=settings.enable_jxl,
            )
            return EngineResult(success=True, output_path=dst_tmp, engine=label)

        if det.fmt == "webp":
            kind = _inspect_webp_kind(src)
            if kind == "lossless":
                _save_pillow_webp_lossless(src, dst_tmp, verify=settings.verify)
                return EngineResult(
                    success=True,
                    output_path=dst_tmp,
                    engine="pillow-webp-lossless",
                )
            return EngineResult(
                success=False,
                engine="image",
                skip_reason="Lossy WebP — no lossless gain possible",
            )

        return EngineResult(
            success=False,
            engine="image",
            message=f"Unsupported image format: {det.fmt}",
        )
