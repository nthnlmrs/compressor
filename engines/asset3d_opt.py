"""3D asset optimizer (GLB, GLTF, OBJ) via gltfpack with pure-Python fallback."""

from __future__ import annotations

import base64
import json
import struct
import tempfile
from pathlib import Path
from typing import Any

from core.detector import Detection
from core.models import (
    Category,
    CompressionSettings,
    EngineResult,
    ExecContext,
    QualityProfile,
)
from core.utils import find_binary, run_subprocess
from engines.base import BaseEngine
from engines.image_opt import optimize_png_lossless

# Note: Pure-Python GLB chunk repacking loads the binary buffer into RAM; capped at 512 MB.
MAX_GLB_PYTHON_BYTES = 512 * 1024 * 1024
_GLB_MAGIC = b"glTF"
_CHUNK_JSON = 0x4E4F534A
_CHUNK_BIN = 0x004E4942
_PNG_DATA_URI_PREFIX = "data:image/png;base64,"


def _pad4(data: bytes, pad_byte: bytes) -> bytes:
    rem = len(data) % 4
    if rem == 0:
        return data
    return data + pad_byte * (4 - rem)


def _optimize_gltf_python(src: Path, dst_tmp: Path, ctx: ExecContext) -> EngineResult:
    ctx.check_cancel()
    raw_text = src.read_text(encoding="utf-8")
    doc: dict[str, Any] = json.loads(raw_text)

    images = doc.get("images")
    if isinstance(images, list) and images:
        with tempfile.TemporaryDirectory(prefix="sc_gltf_") as tmpdir:
            tmp_root = Path(tmpdir)
            for idx, img in enumerate(images):
                ctx.check_cancel()
                if not isinstance(img, dict):
                    continue
                uri = img.get("uri")
                if not isinstance(uri, str) or not uri.startswith(_PNG_DATA_URI_PREFIX):
                    continue
                b64_payload = uri[len(_PNG_DATA_URI_PREFIX) :]
                try:
                    raw_bytes = base64.b64decode(b64_payload)
                except ValueError:
                    continue
                raw_path = tmp_root / f"img_{idx}_raw.png"
                opt_path = tmp_root / f"img_{idx}_opt.png"
                raw_path.write_bytes(raw_bytes)
                try:
                    optimize_png_lossless(raw_path, opt_path, ctx)
                    if opt_path.is_file():
                        opt_bytes = opt_path.read_bytes()
                        if len(opt_bytes) < len(raw_bytes):
                            img["uri"] = _PNG_DATA_URI_PREFIX + base64.b64encode(
                                opt_bytes
                            ).decode("ascii")
                except Exception:
                    continue

    compact = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    dst_tmp.write_bytes(compact)
    return EngineResult(success=True, output_path=dst_tmp, engine="gltf-json-opt")


def _optimize_glb_python(src: Path, dst_tmp: Path, ctx: ExecContext) -> EngineResult:
    ctx.check_cancel()
    file_size = src.stat().st_size
    if file_size > MAX_GLB_PYTHON_BYTES:
        return EngineResult(
            success=False,
            engine="glb-opt",
            skip_reason="GLB exceeds 512 MB pure-Python optimization limit",
        )

    raw = src.read_bytes()
    if len(raw) < 12 or raw[:4] != _GLB_MAGIC:
        return EngineResult(
            success=False,
            engine="glb-opt",
            message="Invalid GLB header",
        )

    version, _declared_len = struct.unpack_from("<II", raw, 4)
    offset = 12
    json_chunk: bytes | None = None
    bin_chunk: bytes | None = None
    extra_chunks: list[tuple[int, bytes]] = []

    while offset + 8 <= len(raw):
        chunk_len, chunk_type = struct.unpack_from("<II", raw, offset)
        offset += 8
        chunk_data = raw[offset : offset + chunk_len]
        offset += chunk_len
        if chunk_type == _CHUNK_JSON and json_chunk is None:
            json_chunk = chunk_data
        elif chunk_type == _CHUNK_BIN and bin_chunk is None:
            bin_chunk = chunk_data
        else:
            extra_chunks.append((chunk_type, chunk_data))

    if json_chunk is None:
        return EngineResult(
            success=False,
            engine="glb-opt",
            message="GLB missing JSON chunk",
        )

    doc: dict[str, Any] = json.loads(json_chunk.decode("utf-8").rstrip(" \x00"))

    if bin_chunk is not None:
        buffer_views = doc.get("bufferViews")
        images = doc.get("images")
        buffers = doc.get("buffers")
        if (
            isinstance(buffer_views, list)
            and isinstance(images, list)
            and isinstance(buffers, list)
            and buffers
        ):
            # Identify PNG bufferViews located in buffer 0
            png_bv_indices: set[int] = set()
            for img in images:
                if not isinstance(img, dict):
                    continue
                bv_idx = img.get("bufferView")
                if not isinstance(bv_idx, int) or not (0 <= bv_idx < len(buffer_views)):
                    continue
                bv = buffer_views[bv_idx]
                if bv.get("buffer", 0) != 0:
                    continue
                bv_off = int(bv.get("byteOffset", 0))
                bv_len = int(bv.get("byteLength", 0))
                slice_bytes = bin_chunk[bv_off : bv_off + bv_len]
                if img.get("mimeType") == "image/png" or slice_bytes.startswith(
                    b"\x89PNG\r\n\x1a\n"
                ):
                    png_bv_indices.add(bv_idx)

            # Check for overlapping bufferViews in buffer 0 before repacking BIN
            b0_views: list[tuple[int, int, int]] = []
            for idx, bv in enumerate(buffer_views):
                if bv.get("buffer", 0) == 0:
                    b0_views.append(
                        (idx, int(bv.get("byteOffset", 0)), int(bv.get("byteLength", 0)))
                    )
            b0_views.sort(key=lambda t: (t[1], t[2]))
            has_overlap = False
            prev_end = 0
            for _, v_off, v_len in b0_views:
                if v_off < prev_end:
                    has_overlap = True
                    break
                prev_end = v_off + v_len

            if png_bv_indices and not has_overlap:
                replacements: dict[int, bytes] = {}
                with tempfile.TemporaryDirectory(prefix="sc_glb_") as tmpdir:
                    tmp_root = Path(tmpdir)
                    for bv_idx in png_bv_indices:
                        ctx.check_cancel()
                        bv = buffer_views[bv_idx]
                        bv_off = int(bv.get("byteOffset", 0))
                        bv_len = int(bv.get("byteLength", 0))
                        orig_png = bin_chunk[bv_off : bv_off + bv_len]
                        raw_p = tmp_root / f"bv_{bv_idx}_raw.png"
                        opt_p = tmp_root / f"bv_{bv_idx}_opt.png"
                        raw_p.write_bytes(orig_png)
                        try:
                            optimize_png_lossless(raw_p, opt_p, ctx)
                            if opt_p.is_file():
                                opt_bytes = opt_p.read_bytes()
                                if len(opt_bytes) < len(orig_png):
                                    replacements[bv_idx] = opt_bytes
                        except Exception:
                            continue

                if replacements:
                    new_bin = bytearray()
                    for bv_idx, v_off, v_len in b0_views:
                        # Pad each bufferView start to an 8-byte boundary for accessor alignment
                        rem8 = len(new_bin) % 8
                        if rem8:
                            new_bin.extend(b"\x00" * (8 - rem8))
                        chunk_bytes = replacements.get(
                            bv_idx, bin_chunk[v_off : v_off + v_len]
                        )
                        buffer_views[bv_idx]["byteOffset"] = len(new_bin)
                        buffer_views[bv_idx]["byteLength"] = len(chunk_bytes)
                        new_bin.extend(chunk_bytes)
                    buffers[0]["byteLength"] = len(new_bin)
                    bin_chunk = bytes(new_bin)

    new_json = _pad4(
        json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
        b" ",
    )
    chunks_out: list[tuple[int, bytes]] = [(_CHUNK_JSON, new_json)]
    if bin_chunk is not None:
        chunks_out.append((_CHUNK_BIN, _pad4(bin_chunk, b"\x00")))
    for ctype, cdata in extra_chunks:
        chunks_out.append((ctype, _pad4(cdata, b"\x00")))

    total_length = 12 + sum(8 + len(data) for _, data in chunks_out)
    with open(dst_tmp, "wb") as fout:
        fout.write(struct.pack("<4sII", _GLB_MAGIC, version, total_length))
        for ctype, cdata in chunks_out:
            fout.write(struct.pack("<II", len(cdata), ctype))
            fout.write(cdata)

    return EngineResult(success=True, output_path=dst_tmp, engine="glb-opt")


def _clean_obj_stream(src: Path, dst_tmp: Path, ctx: ExecContext) -> EngineResult:
    """Stream-clean a Wavefront OBJ file by stripping comments and normalizing whitespace."""
    with open(src, "r", encoding="utf-8", errors="replace") as fin, open(
        dst_tmp, "w", encoding="utf-8", newline="\n"
    ) as fout:
        for idx, line in enumerate(fin):
            if (idx & 0x3FFF) == 0:
                ctx.check_cancel()
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            fout.write(" ".join(stripped.split()) + "\n")
    return EngineResult(success=True, output_path=dst_tmp, engine="obj-clean")


class Asset3DEngine(BaseEngine):
    """3D model optimizer using gltfpack when installed, with pure-Python fallbacks."""

    name = "asset3d"
    categories = (Category.ASSET_3D,)

    def is_available(self) -> bool:
        return True

    def supports(self, det: Detection, settings: CompressionSettings) -> bool:
        if det.category != Category.ASSET_3D:
            return False
        if det.fmt in ("glb", "gltf"):
            return True
        if det.fmt == "obj":
            return settings.profile == QualityProfile.SMALLEST
        return False

    def output_suffix(
        self,
        src: Path,
        det: Detection,
        settings: CompressionSettings,
    ) -> str:
        if (
            det.fmt == "obj"
            and settings.profile == QualityProfile.SMALLEST
            and find_binary("gltfpack")
        ):
            return ".glb"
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
        gltfpack_bin = find_binary("gltfpack")
        if gltfpack_bin:
            if settings.profile == QualityProfile.SMALLEST:
                cmd = [gltfpack_bin, "-i", str(src), "-o", str(dst_tmp), "-cc"]
                label = "gltfpack-cc"
            else:
                cmd = [gltfpack_bin, "-i", str(src), "-o", str(dst_tmp), "-noq"]
                label = "gltfpack-noq"
            res = run_subprocess(cmd, ctx.profile, ctx)
            if res.returncode == 0 and dst_tmp.is_file():
                return EngineResult(success=True, output_path=dst_tmp, engine=label)
            err = (res.stderr or res.stdout).strip()[:300]
            return EngineResult(
                success=False,
                engine=label,
                message=f"gltfpack failed (rc={res.returncode}): {err}",
            )

        if det.fmt == "gltf":
            return _optimize_gltf_python(src, dst_tmp, ctx)
        if det.fmt == "glb":
            return _optimize_glb_python(src, dst_tmp, ctx)
        if det.fmt == "obj":
            return _clean_obj_stream(src, dst_tmp, ctx)

        return EngineResult(
            success=False,
            engine="asset3d",
            message=f"Unsupported 3D asset format: {det.fmt}",
        )
