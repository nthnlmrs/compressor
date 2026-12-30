"""Document & ZIP-container lossless optimizer (DOCX, XLSX, PPTX, EPUB, PDF)."""

from __future__ import annotations

import tempfile
import zipfile
from pathlib import Path

from core.detector import Detection
from core.models import Category, CompressionSettings, EngineResult, ExecContext
from core.utils import copy_stream
from engines.base import BaseEngine
from engines.image_opt import optimize_jpeg_lossless, optimize_png_lossless

try:
    import pikepdf

    HAS_PIKEPDF = True
except ImportError:
    pikepdf = None  # type: ignore[assignment]
    HAS_PIKEPDF = False

_ZIP_DOC_FORMATS = frozenset({"docx", "xlsx", "pptx", "epub"})


def _is_optimizable_media(doc_fmt: str, filename: str) -> str | None:
    lower = filename.lower()
    is_png = lower.endswith(".png")
    is_jpeg = lower.endswith((".jpg", ".jpeg"))
    if not (is_png or is_jpeg):
        return None
    if doc_fmt == "docx" and lower.startswith("word/media/"):
        return "png" if is_png else "jpeg"
    if doc_fmt == "xlsx" and lower.startswith("xl/media/"):
        return "png" if is_png else "jpeg"
    if doc_fmt == "pptx" and lower.startswith("ppt/media/"):
        return "png" if is_png else "jpeg"
    if doc_fmt == "epub":
        return "png" if is_png else "jpeg"
    return None


def _repack_zip_container(
    src: Path,
    dst_tmp: Path,
    doc_fmt: str,
    ctx: ExecContext,
) -> EngineResult:
    label = f"{doc_fmt}-repack"
    orig_names: list[str] = []

    with zipfile.ZipFile(src, "r") as zin:
        infos = list(zin.infolist())
        orig_names = [i.filename for i in infos]

        # EPUB spec requires `mimetype` to be the very first entry and uncompressed (ZIP_STORED).
        if doc_fmt == "epub":
            mimetype_infos = [i for i in infos if i.filename == "mimetype"]
            other_infos = [i for i in infos if i.filename != "mimetype"]
            infos = mimetype_infos + other_infos

        with tempfile.TemporaryDirectory(prefix="sc_doc_") as tmpdir:
            tmp_root = Path(tmpdir)
            media_counter = 0

            with zipfile.ZipFile(
                dst_tmp,
                "w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=9,
            ) as zout:
                for info in infos:
                    ctx.check_cancel()
                    new_info = zipfile.ZipInfo(
                        filename=info.filename,
                        date_time=info.date_time,
                    )
                    new_info.external_attr = info.external_attr

                    if info.is_dir():
                        new_info.compress_type = zipfile.ZIP_STORED
                        zout.writestr(new_info, b"")
                        continue

                    if doc_fmt == "epub" and info.filename == "mimetype":
                        new_info.compress_type = zipfile.ZIP_STORED
                        with zin.open(info, "r") as fin, zout.open(new_info, "w") as fout:
                            copy_stream(fin, fout, ctx=ctx)
                        continue

                    new_info.compress_type = zipfile.ZIP_DEFLATED
                    media_kind = _is_optimizable_media(doc_fmt, info.filename)
                    if media_kind is not None:
                        media_counter += 1
                        ext = ".png" if media_kind == "png" else ".jpg"
                        raw_path = tmp_root / f"raw_{media_counter}{ext}"
                        opt_path = tmp_root / f"opt_{media_counter}{ext}"

                        with zin.open(info, "r") as fin, open(raw_path, "wb") as fraw:
                            copy_stream(fin, fraw, ctx=ctx)

                        chosen = raw_path
                        try:
                            if media_kind == "png":
                                optimize_png_lossless(raw_path, opt_path, ctx)
                            else:
                                optimize_jpeg_lossless(
                                    raw_path, opt_path, ctx, allow_jxl=False
                                )
                            if (
                                opt_path.is_file()
                                and opt_path.stat().st_size < raw_path.stat().st_size
                            ):
                                chosen = opt_path
                        except Exception:
                            chosen = raw_path

                        with open(chosen, "rb") as fsrc, zout.open(new_info, "w") as fout:
                            copy_stream(fsrc, fout, ctx=ctx)
                    else:
                        with zin.open(info, "r") as fin, zout.open(new_info, "w") as fout:
                            copy_stream(fin, fout, ctx=ctx)

    # Validate container structure and integrity
    with zipfile.ZipFile(dst_tmp, "r") as zcheck:
        bad = zcheck.testzip()
        if bad is not None:
            return EngineResult(
                success=False,
                engine=label,
                message=f"Repacked container failed CRC check on {bad}",
            )
        new_names = zcheck.namelist()
        if set(new_names) != set(orig_names):
            return EngineResult(
                success=False,
                engine=label,
                message="Repacked container member list mismatch",
            )
        if doc_fmt == "epub" and "mimetype" in orig_names:
            if new_names[0] != "mimetype":
                return EngineResult(
                    success=False,
                    engine=label,
                    message="EPUB mimetype entry is not first",
                )
            if zcheck.getinfo("mimetype").compress_type != zipfile.ZIP_STORED:
                return EngineResult(
                    success=False,
                    engine=label,
                    message="EPUB mimetype entry is not stored uncompressed",
                )

    return EngineResult(success=True, output_path=dst_tmp, engine=label)


def _optimize_pdf(src: Path, dst_tmp: Path, ctx: ExecContext) -> EngineResult:
    if not HAS_PIKEPDF or pikepdf is None:
        return EngineResult(
            success=False,
            engine="pikepdf",
            message="pikepdf is not installed",
        )
    ctx.check_cancel()
    pikepdf.settings.set_flate_compression_level(9)
    with pikepdf.open(src) as pdf:
        ctx.check_cancel()
        pdf.remove_unreferenced_resources()
        for key in ("/Metadata", "/PieceInfo"):
            if key in pdf.Root:
                del pdf.Root[key]
        if pdf.docinfo:
            for key in list(pdf.docinfo.keys()):
                if str(key) != "/Title":
                    del pdf.docinfo[key]
        ctx.check_cancel()
        pdf.save(
            dst_tmp,
            compress_streams=True,
            recompress_flate=True,
            stream_decode_level=pikepdf.StreamDecodeLevel.generalized,
            object_stream_mode=pikepdf.ObjectStreamMode.generate,
        )
    return EngineResult(success=True, output_path=dst_tmp, engine="pikepdf")


class DocRepackEngine(BaseEngine):
    """Lossless document & container optimizer for DOCX, XLSX, PPTX, EPUB, and PDF."""

    name = "document"
    categories = (Category.DOCUMENT,)

    def is_available(self) -> bool:
        return True

    def supports(self, det: Detection, settings: CompressionSettings) -> bool:
        if det.category != Category.DOCUMENT:
            return False
        if det.fmt in _ZIP_DOC_FORMATS:
            return True
        if det.fmt == "pdf":
            return HAS_PIKEPDF
        return False

    def output_suffix(
        self,
        src: Path,
        det: Detection,
        settings: CompressionSettings,
    ) -> str:
        return src.suffix or f".{det.fmt}"

    def compress(
        self,
        src: Path,
        dst_tmp: Path,
        det: Detection,
        settings: CompressionSettings,
        ctx: ExecContext,
    ) -> EngineResult:
        ctx.check_cancel()
        if det.fmt in _ZIP_DOC_FORMATS:
            return _repack_zip_container(src, dst_tmp, det.fmt, ctx)
        if det.fmt == "pdf":
            return _optimize_pdf(src, dst_tmp, ctx)
        return EngineResult(
            success=False,
            engine="document",
            message=f"Unsupported document format: {det.fmt}",
        )
