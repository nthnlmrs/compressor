"""Magic-byte file format detector with container inspection and text heuristics."""

from __future__ import annotations

import struct
import zipfile
from dataclasses import dataclass
from pathlib import Path

from core.models import Category

try:
    import filetype

    HAS_FILETYPE = True
except ImportError:
    filetype = None  # type: ignore[assignment]
    HAS_FILETYPE = False

ALREADY_COMPRESSED_FORMATS: frozenset[str] = frozenset(
    {"zip", "7z", "zst", "gz", "xz", "bz2", "rar"}
)

_EXT_TO_FMT: dict[str, str] = {
    ".png": "png",
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".jpe": "jpeg",
    ".gif": "gif",
    ".bmp": "bmp",
    ".dib": "bmp",
    ".tif": "tiff",
    ".tiff": "tiff",
    ".webp": "webp",
    ".heic": "heic",
    ".heif": "heic",
    ".avif": "avif",
    ".wav": "wav",
    ".aif": "aiff",
    ".aiff": "aiff",
    ".aifc": "aiff",
    ".flac": "flac",
    ".mp3": "mp3",
    ".ogg": "ogg",
    ".oga": "ogg",
    ".opus": "ogg",
    ".m4a": "m4a",
    ".m4b": "m4a",
    ".mp4": "mp4",
    ".m4v": "mp4",
    ".mov": "mov",
    ".avi": "avi",
    ".mkv": "mkv",
    ".webm": "webm",
    ".pdf": "pdf",
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".pptx": "pptx",
    ".epub": "epub",
    ".glb": "glb",
    ".gltf": "gltf",
    ".obj": "obj",
    ".exe": "exe",
    ".dll": "dll",
    ".zip": "zip",
    ".7z": "7z",
    ".zst": "zst",
    ".gz": "gz",
    ".xz": "xz",
    ".bz2": "bz2",
    ".rar": "rar",
    ".txt": "txt",
    ".csv": "txt",
    ".tsv": "txt",
    ".json": "txt",
    ".log": "txt",
    ".xml": "txt",
    ".md": "txt",
    ".yaml": "txt",
    ".yml": "txt",
    ".ini": "txt",
    ".cfg": "txt",
    ".toml": "txt",
    ".py": "txt",
    ".js": "txt",
    ".ts": "txt",
    ".html": "txt",
    ".htm": "txt",
    ".css": "txt",
    ".sql": "txt",
}

_OBJ_PREFIXES = ("v ", "vn ", "vt ", "f ", "o ", "g ", "#", "mtllib ", "usemtl ", "s ")
_OBJ_GEOM_PREFIXES = ("v ", "vn ", "vt ", "f ", "mtllib ", "usemtl ")


@dataclass(frozen=True)
class Detection:
    category: Category
    fmt: str
    mime: str
    ext_mismatch: bool = False


def _compute_mismatch(ext: str, detected_fmt: str) -> bool:
    if not ext:
        return False
    expected = _EXT_TO_FMT.get(ext.lower())
    if expected is None:
        return False
    return expected != detected_fmt


def _inspect_zip(path: Path) -> tuple[Category, str, str]:
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
            name_set = set(names)
            if "mimetype" in name_set:
                try:
                    raw = zf.read("mimetype")[:64].strip()
                    if raw == b"application/epub+zip":
                        return (Category.DOCUMENT, "epub", "application/epub+zip")
                except (KeyError, OSError, zipfile.BadZipFile):
                    pass
            if "[Content_Types].xml" in name_set:
                if any(n.startswith("word/") for n in names):
                    return (
                        Category.DOCUMENT,
                        "docx",
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    )
                if any(n.startswith("xl/") for n in names):
                    return (
                        Category.DOCUMENT,
                        "xlsx",
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                if any(n.startswith("ppt/") for n in names):
                    return (
                        Category.DOCUMENT,
                        "pptx",
                        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    )
    except (zipfile.BadZipFile, OSError, RuntimeError):
        pass
    return (Category.OTHER, "zip", "application/zip")


def _inspect_pe(path: Path, header: bytes) -> tuple[Category, str, str] | None:
    if len(header) < 0x40 or not header.startswith(b"MZ"):
        return None
    pe_offset = struct.unpack_from("<I", header, 0x3C)[0]
    if pe_offset < 0x40 or pe_offset > 64 * 1024 * 1024:
        return None

    pe_bytes: bytes
    if pe_offset + 24 <= len(header):
        pe_bytes = header[pe_offset : pe_offset + 24]
    else:
        try:
            with open(path, "rb") as fin:
                fin.seek(pe_offset)
                pe_bytes = fin.read(24)
        except OSError:
            return None

    if len(pe_bytes) < 24 or pe_bytes[:4] != b"PE\x00\x00":
        return None
    characteristics = struct.unpack_from("<H", pe_bytes, 22)[0]
    if characteristics & 0x2000:
        return (
            Category.BINARY,
            "dll",
            "application/vnd.microsoft.portable-executable",
        )
    return (
        Category.BINARY,
        "exe",
        "application/vnd.microsoft.portable-executable",
    )


def _looks_like_mp3_frame(header: bytes) -> bool:
    if len(header) < 4:
        return False
    b0, b1, b2 = header[0], header[1], header[2]
    if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
        return False
    if header[:2] == b"\xff\xd8":
        return False
    # Reject reserved MPEG version (01), reserved layer (00), bad bitrate (1111), reserved sample rate (11)
    if (b1 & 0x18) == 0x08:
        return False
    if (b1 & 0x06) == 0x00:
        return False
    if (b2 & 0xF0) == 0xF0:
        return False
    if (b2 & 0x0C) == 0x0C:
        return False
    return True


def _decode_text_sample(header: bytes) -> str | None:
    if not header:
        return ""
    if b"\x00" in header:
        return None
    # Trim up to 3 trailing bytes in case the 4096-byte slice cut a UTF-8 codepoint.
    sample = header
    decoded: str | None = None
    for trim in range(4):
        try:
            decoded = (sample[:-trim] if trim else sample).decode("utf-8")
            break
        except UnicodeDecodeError:
            continue
    if decoded is None:
        decoded = sample.decode("latin-1")
    if not decoded:
        return ""
    printable = sum(1 for ch in decoded if ch.isprintable() or ch in "\r\n\t\f\b")
    if (printable / len(decoded)) >= 0.85:
        return decoded
    return None


def _looks_like_obj(text: str) -> bool:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    has_geom = False
    matched = 0
    for ln in lines[:60]:
        if ln.startswith(_OBJ_PREFIXES):
            matched += 1
            if ln.startswith(_OBJ_GEOM_PREFIXES):
                has_geom = True
    return has_geom and (matched / min(len(lines), 60)) >= 0.5


def detect(path: Path) -> Detection:
    """Detect the true file format via magic bytes, container inspection, and heuristics."""
    path = Path(path)
    ext = path.suffix.lower()

    try:
        with open(path, "rb") as fin:
            header = fin.read(4096)
    except OSError:
        return Detection(Category.OTHER, "bin", "application/octet-stream", False)

    def _result(cat: Category, fmt: str, mime: str) -> Detection:
        return Detection(
            category=cat,
            fmt=fmt,
            mime=mime,
            ext_mismatch=_compute_mismatch(ext, fmt),
        )

    # 1. Image magic bytes
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return _result(Category.IMAGE, "png", "image/png")
    if header.startswith(b"\xff\xd8\xff"):
        return _result(Category.IMAGE, "jpeg", "image/jpeg")
    if header.startswith((b"GIF87a", b"GIF89a")):
        return _result(Category.IMAGE, "gif", "image/gif")
    if len(header) >= 14 and header[:2] == b"BM" and header[6:10] == b"\x00\x00\x00\x00":
        return _result(Category.IMAGE, "bmp", "image/bmp")
    if header.startswith((b"II*\x00", b"MM\x00*")):
        return _result(Category.IMAGE, "tiff", "image/tiff")

    # 2. RIFF containers (WEBP / WAV / AVI)
    if len(header) >= 12 and header[:4] == b"RIFF":
        riff_type = header[8:12]
        if riff_type == b"WEBP":
            return _result(Category.IMAGE, "webp", "image/webp")
        if riff_type == b"WAVE":
            return _result(Category.AUDIO, "wav", "audio/wav")
        if riff_type == b"AVI ":
            return _result(Category.VIDEO, "avi", "video/x-msvideo")

    # 3. Audio containers & bitstreams
    if len(header) >= 12 and header[:4] == b"FORM" and header[8:12] in (b"AIFF", b"AIFC"):
        return _result(Category.AUDIO, "aiff", "audio/aiff")
    if header.startswith(b"fLaC"):
        return _result(Category.AUDIO, "flac", "audio/flac")
    if header.startswith(b"OggS"):
        return _result(Category.AUDIO, "ogg", "audio/ogg")
    if header.startswith(b"ID3") or _looks_like_mp3_frame(header):
        return _result(Category.AUDIO, "mp3", "audio/mpeg")

    # 4. ISO Base Media File Format (MP4 / MOV / M4A / HEIC / AVIF)
    if len(header) >= 12 and header[4:8] == b"ftyp":
        brand = header[8:12]
        if brand in (b"M4A ", b"M4B "):
            return _result(Category.AUDIO, "m4a", "audio/mp4")
        if brand == b"qt  ":
            return _result(Category.VIDEO, "mov", "video/quicktime")
        if brand in (b"heic", b"heix", b"mif1", b"msf1"):
            return _result(Category.IMAGE, "heic", "image/heic")
        if brand in (b"avif", b"avis"):
            return _result(Category.IMAGE, "avif", "image/avif")
        return _result(Category.VIDEO, "mp4", "video/mp4")

    # 5. EBML (WebM / Matroska)
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        if b"webm" in header.lower():
            return _result(Category.VIDEO, "webm", "video/webm")
        return _result(Category.VIDEO, "mkv", "video/x-matroska")

    # 6. Documents (PDF and ZIP-based OOXML/EPUB)
    if header.startswith(b"%PDF-"):
        return _result(Category.DOCUMENT, "pdf", "application/pdf")
    if header.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        cat, fmt, mime = _inspect_zip(path)
        return _result(cat, fmt, mime)

    # 7. Binary 3D assets (GLB)
    if len(header) >= 12 and header[:4] == b"glTF":
        return _result(Category.ASSET_3D, "glb", "model/gltf-binary")

    # 8. Windows PE executables & DLLs
    pe_info = _inspect_pe(path, header)
    if pe_info is not None:
        return _result(*pe_info)

    # 9. Already-compressed archive signatures
    if header.startswith(b"7z\xbc\xaf\x27\x1c"):
        return _result(Category.OTHER, "7z", "application/x-7z-compressed")
    if header.startswith(b"\x28\xb5\x2f\xfd"):
        return _result(Category.OTHER, "zst", "application/zstd")
    if header.startswith(b"\x1f\x8b"):
        return _result(Category.OTHER, "gz", "application/gzip")
    if header.startswith(b"\xfd7zXZ\x00"):
        return _result(Category.OTHER, "xz", "application/x-xz")
    if len(header) >= 4 and header[:3] == b"BZh" and header[3:4] in b"123456789":
        return _result(Category.OTHER, "bz2", "application/x-bzip2")
    if header.startswith(b"Rar!"):
        return _result(Category.OTHER, "rar", "application/vnd.rar")

    # 10. Text-based 3D formats (extension hint verified by content)
    text_sample = _decode_text_sample(header)
    if text_sample is not None:
        stripped = text_sample.lstrip()
        if ext == ".gltf" and stripped.startswith("{") and '"asset"' in text_sample:
            return _result(Category.ASSET_3D, "gltf", "model/gltf+json")
        if ext == ".obj" and _looks_like_obj(text_sample):
            return _result(Category.ASSET_3D, "obj", "model/obj")

    # 11. Optional `filetype` library fallback for additional media signatures
    if HAS_FILETYPE and filetype is not None and header:
        kind = filetype.guess(header)
        if kind is not None and kind.mime:
            if kind.mime.startswith("video/"):
                return _result(Category.VIDEO, kind.extension, kind.mime)
            if kind.mime.startswith("image/"):
                return _result(Category.IMAGE, kind.extension, kind.mime)
            if kind.mime.startswith("audio/"):
                return _result(Category.AUDIO, kind.extension, kind.mime)

    # 12. Text vs generic binary fallback
    if text_sample is not None:
        return _result(Category.OTHER, "txt", "text/plain")
    return _result(Category.OTHER, "bin", "application/octet-stream")
