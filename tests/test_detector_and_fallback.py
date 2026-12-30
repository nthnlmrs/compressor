"""Tests for magic-byte detection, strict size guard, engine fallbacks, bundling, and CLI isolation."""

from __future__ import annotations

import lzma
import os
import struct
import subprocess
import sys
import tarfile
import threading
import wave
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from cli import commands as cli_commands
from core import utils as core_utils
from core.bundler import run_bundle
from core.detector import detect
from core.governor import ResourceGovernor, build_profile
from core.models import (
    Category,
    CompressionSettings,
    ExecContext,
    ResourceMode,
    TaskStatus,
)
from core.router import build_task, process_task
from core.utils import clear_binary_cache, sha256_file
from engines import image_opt
from engines.generic_zstd import HAS_ZSTD
from engines.image_opt import pixels_equal

if HAS_ZSTD:
    import zstandard

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _make_ctx(mode: ResourceMode = ResourceMode.MEDIUM) -> ExecContext:
    return ExecContext(
        profile=build_profile(mode, cores=4),
        cancel_event=threading.Event(),
    )


def _make_pattern_image(w: int = 160, h: int = 160) -> Image.Image:
    img = Image.new("RGB", (w, h))
    px = img.load()
    for y in range(h):
        for x in range(w):
            px[x, y] = ((x * 2) % 256, (y * 2) % 256, ((x + y) // 2) % 256)
    return img


def _make_pe_bytes(is_dll: bool) -> bytes:
    buf = bytearray(0x100)
    buf[0:2] = b"MZ"
    pe_offset = 0x80
    struct.pack_into("<I", buf, 0x3C, pe_offset)
    buf[pe_offset : pe_offset + 4] = b"PE\x00\x00"
    characteristics = 0x2102 if is_dll else 0x0102
    struct.pack_into("<H", buf, pe_offset + 22, characteristics)
    return bytes(buf)


def test_magic_byte_detection_ignores_wrong_extensions(tmp_path: Path) -> None:
    img = _make_pattern_image(32, 32)

    png_as_txt = tmp_path / "hidden_png.txt"
    img.save(png_as_txt, format="PNG")
    det = detect(png_as_txt)
    assert (det.category, det.fmt) == (Category.IMAGE, "png")
    assert det.ext_mismatch is True

    jpg_as_bin = tmp_path / "hidden_jpg.bin"
    img.save(jpg_as_bin, format="JPEG")
    det = detect(jpg_as_bin)
    assert (det.category, det.fmt) == (Category.IMAGE, "jpeg")

    bmp_as_dat = tmp_path / "hidden_bmp.dat"
    img.save(bmp_as_dat, format="BMP")
    det = detect(bmp_as_dat)
    assert (det.category, det.fmt) == (Category.IMAGE, "bmp")

    wav_as_mp3 = tmp_path / "hidden_wav.mp3"
    with wave.open(str(wav_as_mp3), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(b"\x00\x00" * 400)
    det = detect(wav_as_mp3)
    assert (det.category, det.fmt) == (Category.AUDIO, "wav")
    assert det.ext_mismatch is True

    mp4_as_txt = tmp_path / "hidden_mp4.txt"
    mp4_as_txt.write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2")
    det = detect(mp4_as_txt)
    assert (det.category, det.fmt) == (Category.VIDEO, "mp4")

    m4a_as_mp4 = tmp_path / "hidden_m4a.mp4"
    m4a_as_mp4.write_bytes(b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00M4A mp42")
    det = detect(m4a_as_mp4)
    assert (det.category, det.fmt) == (Category.AUDIO, "m4a")

    webm_as_avi = tmp_path / "hidden_webm.avi"
    webm_as_avi.write_bytes(b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82\x84webm")
    det = detect(webm_as_avi)
    assert (det.category, det.fmt) == (Category.VIDEO, "webm")

    docx_as_bin = tmp_path / "hidden_docx.bin"
    with zipfile.ZipFile(docx_as_bin, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", "<w:document/>")
    det = detect(docx_as_bin)
    assert (det.category, det.fmt) == (Category.DOCUMENT, "docx")

    epub_as_zip = tmp_path / "hidden_epub.zip"
    with zipfile.ZipFile(epub_as_zip, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", "<container/>")
    det = detect(epub_as_zip)
    assert (det.category, det.fmt) == (Category.DOCUMENT, "epub")

    pdf_as_txt = tmp_path / "hidden_pdf.txt"
    pdf_as_txt.write_bytes(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    det = detect(pdf_as_txt)
    assert (det.category, det.fmt) == (Category.DOCUMENT, "pdf")

    exe_as_txt = tmp_path / "hidden_exe.txt"
    exe_as_txt.write_bytes(_make_pe_bytes(is_dll=False))
    det = detect(exe_as_txt)
    assert (det.category, det.fmt) == (Category.BINARY, "exe")

    dll_as_exe = tmp_path / "hidden_dll.exe"
    dll_as_exe.write_bytes(_make_pe_bytes(is_dll=True))
    det = detect(dll_as_exe)
    assert (det.category, det.fmt) == (Category.BINARY, "dll")

    rand_as_txt = tmp_path / "random_data.txt"
    rand_as_txt.write_bytes(b"\x00\x01\x02\x03" + os.urandom(256))
    det = detect(rand_as_txt)
    assert (det.category, det.fmt) == (Category.OTHER, "bin")

    txt_as_bin = tmp_path / "notes.bin"
    txt_as_bin.write_text("Hello SmartCompress plain text file.\n", encoding="utf-8")
    det = detect(txt_as_bin)
    assert (det.category, det.fmt) == (Category.OTHER, "txt")


def test_size_guard_skips_incompressible_random_data(tmp_path: Path) -> None:
    src = tmp_path / "incompressible.bin"
    src.write_bytes(os.urandom(2 * 1024 * 1024))
    orig_sha = sha256_file(src)

    out_dir = tmp_path / "out"
    task = build_task(src)
    settings = CompressionSettings(output_dir=out_dir)

    result = process_task(task, settings, _make_ctx())

    assert result.status == TaskStatus.SKIPPED_OPTIMAL
    assert sha256_file(src) == orig_sha
    assert list(tmp_path.rglob("*.sctmp*")) == []
    mirrored = out_dir / src.name
    assert mirrored.is_file()
    assert sha256_file(mirrored) == orig_sha


def test_text_file_zstd_roundtrip_and_preserves_source(tmp_path: Path) -> None:
    src = tmp_path / "report.txt"
    src.write_text(("SmartCompress lossless benchmark line.\n" * 4000), encoding="utf-8")
    orig_sha = sha256_file(src)

    task = build_task(src)
    settings = CompressionSettings(overwrite=False, verify=True)

    result = process_task(task, settings, _make_ctx())

    assert result.status == TaskStatus.DONE
    assert result.output_path is not None and result.output_path.is_file()
    assert result.output_path != src
    assert result.compressed_size is not None and result.compressed_size < task.size
    assert src.is_file() and sha256_file(src) == orig_sha

    if result.output_path.suffix == ".zst" and HAS_ZSTD:
        dctx = zstandard.ZstdDecompressor()
        with open(result.output_path, "rb") as fin:
            restored = dctx.stream_reader(fin).read()
    else:
        with lzma.open(result.output_path, "rb") as fin:
            restored = fin.read()

    assert restored == src.read_bytes()


def test_png_pillow_fallback_lossless_pixels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "unoptimized.png"
    _make_pattern_image(200, 200).save(src, format="PNG", compress_level=0)

    monkeypatch.setattr(core_utils, "find_binary", lambda _name: None)
    monkeypatch.setattr(image_opt, "find_binary", lambda _name: None)
    clear_binary_cache()

    out_dir = tmp_path / "out"
    task = build_task(src)
    result = process_task(task, CompressionSettings(output_dir=out_dir), _make_ctx())

    assert result.status == TaskStatus.DONE
    assert result.engine.startswith("pillow")
    assert result.output_path is not None and result.output_path.is_file()
    assert result.compressed_size is not None and result.compressed_size < task.size
    assert pixels_equal(src, result.output_path)


def test_jpeg_pure_python_marker_strip_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_jpg = tmp_path / "base.jpg"
    _make_pattern_image(128, 128).save(base_jpg, format="JPEG", quality=90)
    raw = base_jpg.read_bytes()

    # Inject a bulky APP1 EXIF/XMP segment + COM comment right after SOI (\xff\xd8)
    exif_payload = b"Exif\x00\x00" + (b"A" * 4096)
    app1 = b"\xff\xe1" + struct.pack(">H", len(exif_payload) + 2) + exif_payload
    com_payload = b"SmartCompress test comment " * 40
    com = b"\xff\xfe" + struct.pack(">H", len(com_payload) + 2) + com_payload

    src = tmp_path / "photo_with_exif.jpg"
    src.write_bytes(raw[:2] + app1 + com + raw[2:])

    monkeypatch.setattr(core_utils, "find_binary", lambda _name: None)
    monkeypatch.setattr(image_opt, "find_binary", lambda _name: None)
    clear_binary_cache()

    out_dir = tmp_path / "out"
    task = build_task(src)
    result = process_task(task, CompressionSettings(output_dir=out_dir), _make_ctx())

    assert result.status == TaskStatus.DONE
    assert result.engine == "jpeg-strip"
    assert result.output_path is not None and result.output_path.is_file()
    assert result.compressed_size is not None and result.compressed_size < task.size
    assert pixels_equal(src, result.output_path)


def test_docx_repack_optimizes_embedded_png(tmp_path: Path) -> None:
    png_path = tmp_path / "embed.png"
    _make_pattern_image(180, 180).save(png_path, format="PNG", compress_level=0)

    docx_path = tmp_path / "slides.docx"
    with zipfile.ZipFile(docx_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("[Content_Types].xml", "<Types>" + (" " * 1000) + "</Types>")
        zf.writestr("word/document.xml", "<w:document><w:body>Hello</w:body></w:document>")
        zf.write(png_path, arcname="word/media/image1.png")

    out_dir = tmp_path / "out"
    task = build_task(docx_path)
    result = process_task(task, CompressionSettings(output_dir=out_dir), _make_ctx())

    assert result.status == TaskStatus.DONE
    assert result.output_path is not None and result.output_path.is_file()
    assert result.compressed_size is not None and result.compressed_size < task.size

    with zipfile.ZipFile(docx_path, "r") as z_orig, zipfile.ZipFile(
        result.output_path, "r"
    ) as z_new:
        assert z_new.testzip() is None
        assert z_new.namelist() == z_orig.namelist()
        extracted_png = tmp_path / "extracted.png"
        extracted_png.write_bytes(z_new.read("word/media/image1.png"))
        assert pixels_equal(png_path, extracted_png)


def test_bundle_tar_zst_roundtrip(tmp_path: Path) -> None:
    src_dir = tmp_path / "inputs"
    src_dir.mkdir()
    txt_file = src_dir / "notes.txt"
    txt_file.write_text("Bundle round-trip content.\n" * 500, encoding="utf-8")

    csv_file = src_dir / "data.csv"
    csv_file.write_text("id,name,score\n" + ("1,alpha,99.5\n" * 500), encoding="utf-8")

    png_file = src_dir / "chart.png"
    _make_pattern_image(128, 128).save(png_file, format="PNG", compress_level=0)

    tasks = [build_task(p, root=src_dir) for p in (txt_file, csv_file, png_file)]
    out_dir = tmp_path / "bundle_out"
    gov = ResourceGovernor(mode=ResourceMode.MEDIUM, cores=4)
    settings = CompressionSettings(
        output_dir=out_dir,
        archive_format="tar.zst",
        bundle_name="test_bundle",
    )

    summary = run_bundle(tasks, settings, gov)

    assert summary.archive_path is not None and summary.archive_path.is_file()
    assert summary.done == 3
    assert all(t.status == TaskStatus.BUNDLED for t in tasks)

    extract_dir = tmp_path / "extracted"
    extract_dir.mkdir()
    if summary.archive_path.name.endswith(".tar.zst") and HAS_ZSTD:
        dctx = zstandard.ZstdDecompressor()
        with open(summary.archive_path, "rb") as fin:
            with dctx.stream_reader(fin) as reader:
                with tarfile.open(fileobj=reader, mode="r|") as tar:
                    tar.extractall(path=extract_dir, filter="data")
    else:
        with tarfile.open(summary.archive_path, mode="r:xz") as tar:
            tar.extractall(path=extract_dir, filter="data")

    assert (extract_dir / "notes.txt").read_bytes() == txt_file.read_bytes()
    assert (extract_dir / "data.csv").read_bytes() == csv_file.read_bytes()
    assert pixels_equal(png_file, extract_dir / "chart.png")


def test_cli_isolation_does_not_import_pyside6() -> None:
    code = (
        "import sys, main; "
        "rc = main.main(['doctor']); "
        "assert rc == 0, f'unexpected rc={rc}'; "
        "assert 'PySide6' not in sys.modules, 'PySide6 leaked into CLI'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def test_cli_compress_dry_run(tmp_path: Path) -> None:
    f1 = tmp_path / "sample.txt"
    f1.write_text("dry run test payload\n" * 100, encoding="utf-8")
    out_dir = tmp_path / "out_should_not_exist"

    rc = cli_commands.main(["compress", str(tmp_path), "-o", str(out_dir), "--dry-run"])
    assert rc == 0
    assert not out_dir.exists()
