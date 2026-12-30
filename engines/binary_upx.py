"""Opt-in executable compressor (EXE/DLL) powered by UPX."""

from __future__ import annotations

from pathlib import Path

from core.detector import Detection
from core.models import Category, CompressionSettings, EngineResult, ExecContext
from core.utils import find_binary, run_subprocess
from engines.base import BaseEngine

_SUPPORTED_FORMATS = frozenset({"exe", "dll"})


class UpxEngine(BaseEngine):
    """Optional UPX executable packer (disabled by default)."""

    name = "upx"
    categories = (Category.BINARY,)

    def is_available(self) -> bool:
        return find_binary("upx") is not None

    def supports(self, det: Detection, settings: CompressionSettings) -> bool:
        return (
            settings.enable_upx
            and self.is_available()
            and det.category == Category.BINARY
            and det.fmt in _SUPPORTED_FORMATS
        )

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
        upx_bin = find_binary("upx")
        if not upx_bin:
            return EngineResult(
                success=False,
                engine="upx",
                message="upx binary is not installed",
            )

        res = run_subprocess(
            [upx_bin, "--best", "-q", "-o", str(dst_tmp), str(src)],
            ctx.profile,
            ctx,
        )
        combined = f"{res.stdout}\n{res.stderr}"
        if (
            "AlreadyPackedException" in combined
            or "NotCompressibleException" in combined
        ):
            return EngineResult(
                success=False,
                engine="upx",
                skip_reason="Binary already packed or not compressible",
            )

        if res.returncode != 0 or not dst_tmp.is_file():
            return EngineResult(
                success=False,
                engine="upx",
                message=f"upx failed (rc={res.returncode}): {combined.strip()[:300]}",
            )

        verify_res = run_subprocess([upx_bin, "-t", str(dst_tmp)], ctx.profile, ctx)
        if verify_res.returncode != 0:
            err = (verify_res.stderr or verify_res.stdout).strip()[:300]
            return EngineResult(
                success=False,
                engine="upx",
                message=f"upx integrity test failed: {err}",
            )

        return EngineResult(success=True, output_path=dst_tmp, engine="upx")
