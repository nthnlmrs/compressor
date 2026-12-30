"""Abstract engine interface and cached system/binary capability probing."""

from __future__ import annotations

import importlib.metadata
import re
import subprocess
import sys
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from core.detector import Detection
from core.models import Category, CompressionSettings, EngineResult, ExecContext
from core.utils import clear_binary_cache, find_binary

_PROBED_BINARIES: tuple[str, ...] = (
    "ffmpeg",
    "ffprobe",
    "oxipng",
    "jpegtran",
    "cjxl",
    "7z",
    "upx",
    "gltfpack",
    "nvidia-smi",
)

_PROBED_PACKAGES: tuple[str, ...] = (
    "PySide6",
    "psutil",
    "zstandard",
    "py7zr",
    "Pillow",
    "pikepdf",
    "filetype",
    "pytest",
)

_ENCODER_LINE_RE = re.compile(r"^\s*[VAS\.][F\.][S\.][X\.][B\.][D\.]\s+(\S+)")

_caps_lock = threading.Lock()
_cached_caps: Capabilities | None = None


class BaseEngine(ABC):
    """Base contract for every SmartCompress compression engine."""

    name: str = "base"
    categories: tuple[Category, ...] = ()

    def is_available(self) -> bool:
        return True

    def supports(self, det: Detection, settings: CompressionSettings) -> bool:
        return det.category in self.categories

    def output_suffix(
        self,
        src: Path,
        det: Detection,
        settings: CompressionSettings,
    ) -> str:
        return src.suffix

    @abstractmethod
    def compress(
        self,
        src: Path,
        dst_tmp: Path,
        det: Detection,
        settings: CompressionSettings,
        ctx: ExecContext,
    ) -> EngineResult:
        """Compress `src` into staging path `dst_tmp` and return an EngineResult."""


@dataclass
class Capabilities:
    binaries: dict[str, str | None] = field(default_factory=dict)
    ffmpeg_encoders: set[str] = field(default_factory=set)
    nvenc_av1: bool = False
    nvenc_hevc: bool = False
    packages: dict[str, str | None] = field(default_factory=dict)
    gpu_name: str | None = None
    ffmpeg_version: str | None = None

    @property
    def nvenc_available(self) -> bool:
        return self.nvenc_av1 or self.nvenc_hevc


def _run_probe(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str] | None:
    creationflags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        if sys.platform == "win32"
        else 0
    )
    try:
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=timeout,
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _verify_nvenc_encoder(ffmpeg_bin: str, encoder: str) -> bool:
    """Confirm that an NVENC encoder actually runs on the installed GPU/driver."""
    res = _run_probe(
        [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=320x240:r=30:d=0.2",
            "-c:v",
            encoder,
            "-f",
            "null",
            "-",
        ],
        timeout=20.0,
    )
    return res is not None and res.returncode == 0


def probe_capabilities(force: bool = False) -> Capabilities:
    """Probe installed Python packages, external CLI binaries, and NVIDIA NVENC support."""
    global _cached_caps
    with _caps_lock:
        if _cached_caps is not None and not force:
            return _cached_caps
        if force:
            clear_binary_cache()

        binaries: dict[str, str | None] = {
            name: find_binary(name) for name in _PROBED_BINARIES
        }

        packages: dict[str, str | None] = {}
        for pkg in _PROBED_PACKAGES:
            try:
                packages[pkg] = importlib.metadata.version(pkg)
            except importlib.metadata.PackageNotFoundError:
                packages[pkg] = None

        ffmpeg_encoders: set[str] = set()
        ffmpeg_version: str | None = None
        nvenc_av1 = False
        nvenc_hevc = False

        ffmpeg_bin = binaries.get("ffmpeg")
        if ffmpeg_bin:
            ver_res = _run_probe([ffmpeg_bin, "-version"], timeout=10.0)
            if ver_res is not None and ver_res.returncode == 0:
                lines = [ln.strip() for ln in ver_res.stdout.splitlines() if ln.strip()]
                if lines:
                    ffmpeg_version = lines[0]

            enc_res = _run_probe(
                [ffmpeg_bin, "-hide_banner", "-encoders"],
                timeout=15.0,
            )
            if enc_res is not None and enc_res.returncode == 0:
                for line in enc_res.stdout.splitlines():
                    m = _ENCODER_LINE_RE.match(line)
                    if m:
                        ffmpeg_encoders.add(m.group(1))

            if "av1_nvenc" in ffmpeg_encoders:
                nvenc_av1 = _verify_nvenc_encoder(ffmpeg_bin, "av1_nvenc")
            if "hevc_nvenc" in ffmpeg_encoders:
                nvenc_hevc = _verify_nvenc_encoder(ffmpeg_bin, "hevc_nvenc")

        gpu_name: str | None = None
        smi_bin = binaries.get("nvidia-smi")
        if smi_bin:
            smi_res = _run_probe(
                [
                    smi_bin,
                    "--query-gpu=name,driver_version",
                    "--format=csv,noheader",
                ],
                timeout=10.0,
            )
            if smi_res is not None and smi_res.returncode == 0:
                lines = [ln.strip() for ln in smi_res.stdout.splitlines() if ln.strip()]
                if lines:
                    gpu_name = lines[0]

        caps = Capabilities(
            binaries=binaries,
            ffmpeg_encoders=ffmpeg_encoders,
            nvenc_av1=nvenc_av1,
            nvenc_hevc=nvenc_hevc,
            packages=packages,
            gpu_name=gpu_name,
            ffmpeg_version=ffmpeg_version,
        )
        _cached_caps = caps
        return caps
