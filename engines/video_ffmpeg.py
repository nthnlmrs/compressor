"""FFmpeg video compression engine with NVIDIA NVENC auto-probe and safe fallback."""

from __future__ import annotations

from pathlib import Path

from core.detector import Detection
from core.models import (
    Category,
    CompressionSettings,
    EngineResult,
    ExecContext,
    NvencSessionLimitError,
    VideoPreset,
)
from core.utils import find_binary, run_subprocess, safe_unlink
from engines.base import BaseEngine, Capabilities, probe_capabilities

_SUPPORTED_FORMATS = frozenset({"mp4", "mkv", "mov", "avi", "webm"})
_NVENC_ENCODERS = frozenset({"av1_nvenc", "hevc_nvenc"})
_NVENC_ERROR_PATTERNS: tuple[str, ...] = (
    "OpenEncodeSessionEx failed",
    "incompatible client key",
    "out of memory",
    "No capable devices found",
    "Cannot load nvEncodeAPI",
    "InitializeEncoder failed",
)


def _is_nvenc_error(stderr: str) -> bool:
    low = stderr.lower()
    return any(pat.lower() in low for pat in _NVENC_ERROR_PATTERNS)


def _choose_encoder(
    settings: CompressionSettings,
    caps: Capabilities,
    force_cpu: bool = False,
) -> str:
    if settings.video_preset == VideoPreset.LOSSLESS:
        return "ffv1"

    if settings.use_nvenc and not force_cpu:
        if caps.nvenc_av1:
            return "av1_nvenc"
        if caps.nvenc_hevc:
            return "hevc_nvenc"

    for cpu_enc in ("libsvtav1", "libx265", "libx264"):
        if cpu_enc in caps.ffmpeg_encoders:
            return cpu_enc
    return "libx265"


def _container_for(
    det: Detection,
    settings: CompressionSettings,
    encoder: str,
) -> tuple[str, list[str]]:
    if settings.video_preset == VideoPreset.LOSSLESS:
        return ".mkv", ["-f", "matroska"]
    if det.fmt == "mkv":
        return ".mkv", ["-f", "matroska"]
    if det.fmt == "webm":
        if encoder in ("av1_nvenc", "libsvtav1"):
            return ".webm", ["-f", "webm"]
        return ".mkv", ["-f", "matroska"]
    return ".mp4", ["-f", "mp4", "-movflags", "+faststart"]


def _probe_audio_codec(src: Path, ctx: ExecContext) -> str | None:
    ffprobe_bin = find_binary("ffprobe")
    if not ffprobe_bin:
        return None
    res = run_subprocess(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "default=nw=1:nk=1",
            str(src),
        ],
        ctx.profile,
        ctx,
        timeout=15.0,
    )
    if res.returncode != 0:
        return None
    codec = res.stdout.strip().splitlines()
    return codec[0].strip().lower() if codec else None


def _build_ffmpeg_cmd(
    ffmpeg_bin: str,
    src: Path,
    dst_tmp: Path,
    det: Detection,
    settings: CompressionSettings,
    caps: Capabilities,
    ctx: ExecContext,
    encoder: str,
) -> list[str]:
    threads = str(ctx.profile.ffmpeg_threads)
    suffix, muxer_args = _container_for(det, settings, encoder)

    cmd: list[str] = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-threads",
        threads,
        "-i",
        str(src),
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
    ]

    if settings.video_preset == VideoPreset.LOSSLESS:
        cmd.extend(
            [
                "-c:v",
                "ffv1",
                "-level",
                "3",
                "-g",
                "1",
                "-slicecrc",
                "1",
                "-slices",
                "16",
                "-c:a",
                "flac",
                *muxer_args,
                str(dst_tmp),
            ]
        )
        return cmd

    has_opus = "libopus" in caps.ffmpeg_encoders

    if settings.video_preset == VideoPreset.ZOOM:
        vf_parts: list[str] = []
        if settings.fps_cap in (15, 24):
            vf_parts.append(f"fps=fps={settings.fps_cap}")
        vf_parts.append("mpdecimate=hi=768:lo=320:frac=0.33")
        cmd.extend(
            [
                "-vf",
                ",".join(vf_parts),
                "-fps_mode",
                "vfr",
                "-g",
                "240",
                "-pix_fmt",
                "yuv420p",
            ]
        )
        if encoder == "av1_nvenc":
            cmd.extend(
                [
                    "-c:v",
                    "av1_nvenc",
                    "-preset",
                    "p6",
                    "-rc",
                    "vbr",
                    "-cq",
                    "32",
                    "-b:v",
                    "0",
                    "-spatial-aq",
                    "1",
                ]
            )
        elif encoder == "hevc_nvenc":
            cmd.extend(
                [
                    "-c:v",
                    "hevc_nvenc",
                    "-preset",
                    "p6",
                    "-rc",
                    "vbr",
                    "-cq",
                    "30",
                    "-b:v",
                    "0",
                    "-spatial-aq",
                    "1",
                    "-tag:v",
                    "hvc1",
                ]
            )
        elif encoder == "libsvtav1":
            cmd.extend(
                [
                    "-c:v",
                    "libsvtav1",
                    "-crf",
                    "34",
                    "-preset",
                    "8",
                    "-svtav1-params",
                    f"lp={threads}",
                ]
            )
        elif encoder == "libx265":
            cmd.extend(
                [
                    "-c:v",
                    "libx265",
                    "-crf",
                    "28",
                    "-preset",
                    "medium",
                    "-x265-params",
                    f"pools={threads}",
                    "-tag:v",
                    "hvc1",
                ]
            )
        else:
            cmd.extend(["-c:v", "libx264", "-crf", "28", "-tune", "stillimage"])

        if has_opus:
            cmd.extend(["-c:a", "libopus", "-b:a", "32k", "-ac", "1"])
        else:
            cmd.extend(["-c:a", "aac", "-b:a", "48k", "-ac", "1"])

        cmd.extend([*muxer_args, str(dst_tmp)])
        return cmd

    # Preset: VideoPreset.MEDIA (Visually Lossless Standard Media / Gameplay)
    if encoder == "av1_nvenc":
        cmd.extend(
            [
                "-c:v",
                "av1_nvenc",
                "-preset",
                "p6",
                "-tune",
                "hq",
                "-rc",
                "vbr",
                "-cq",
                "22",
                "-b:v",
                "0",
            ]
        )
    elif encoder == "hevc_nvenc":
        cmd.extend(
            [
                "-c:v",
                "hevc_nvenc",
                "-preset",
                "p6",
                "-tune",
                "hq",
                "-rc",
                "vbr",
                "-cq",
                "22",
                "-b:v",
                "0",
                "-tag:v",
                "hvc1",
            ]
        )
    elif encoder == "libsvtav1":
        cmd.extend(
            [
                "-c:v",
                "libsvtav1",
                "-crf",
                "24",
                "-preset",
                "6",
                "-svtav1-params",
                f"lp={threads}",
            ]
        )
    elif encoder == "libx265":
        cmd.extend(
            [
                "-c:v",
                "libx265",
                "-crf",
                "20",
                "-preset",
                "slow",
                "-x265-params",
                f"pools={threads}",
                "-tag:v",
                "hvc1",
            ]
        )
    else:
        cmd.extend(["-c:v", "libx264", "-crf", "20", "-preset", "slow"])

    src_audio = _probe_audio_codec(src, ctx)
    accepted_copy = {"opus"} if suffix == ".webm" else {"aac", "opus", "mp3"}
    if src_audio in accepted_copy:
        cmd.extend(["-c:a", "copy"])
    elif has_opus:
        cmd.extend(["-c:a", "libopus", "-b:a", "128k"])
    else:
        cmd.extend(["-c:a", "aac", "-b:a", "128k"])

    cmd.extend([*muxer_args, str(dst_tmp)])
    return cmd


class VideoEngine(BaseEngine):
    """Hardware-accelerated FFmpeg video compressor with Zoom, Media, and Lossless presets."""

    name = "video"
    categories = (Category.VIDEO,)

    def is_available(self) -> bool:
        return find_binary("ffmpeg") is not None

    def supports(self, det: Detection, settings: CompressionSettings) -> bool:
        return (
            self.is_available()
            and det.category == Category.VIDEO
            and det.fmt in _SUPPORTED_FORMATS
        )

    def output_suffix(
        self,
        src: Path,
        det: Detection,
        settings: CompressionSettings,
    ) -> str:
        caps = probe_capabilities()
        encoder = _choose_encoder(settings, caps, force_cpu=False)
        suffix, _ = _container_for(det, settings, encoder)
        return suffix

    def compress(
        self,
        src: Path,
        dst_tmp: Path,
        det: Detection,
        settings: CompressionSettings,
        ctx: ExecContext,
    ) -> EngineResult:
        ctx.check_cancel()
        ffmpeg_bin = find_binary("ffmpeg")
        if not ffmpeg_bin:
            return EngineResult(
                success=False,
                engine="video",
                message="ffmpeg is not installed",
            )

        caps = probe_capabilities()
        encoder = _choose_encoder(settings, caps, force_cpu=ctx.force_cpu)
        cmd = _build_ffmpeg_cmd(
            ffmpeg_bin, src, dst_tmp, det, settings, caps, ctx, encoder
        )
        res = run_subprocess(cmd, ctx.profile, ctx)

        if res.returncode == 0 and dst_tmp.is_file():
            return EngineResult(success=True, output_path=dst_tmp, engine=encoder)

        stderr = (res.stderr or res.stdout).strip()
        if encoder in _NVENC_ENCODERS and _is_nvenc_error(stderr):
            safe_unlink(dst_tmp)
            if ctx.attempt == 0 and ctx.profile.nvenc_slots > 1:
                raise NvencSessionLimitError(stderr[:300])

            # Graceful CPU fallback after session limit retry or single-slot NVENC failure
            cpu_encoder = _choose_encoder(settings, caps, force_cpu=True)
            cpu_cmd = _build_ffmpeg_cmd(
                ffmpeg_bin, src, dst_tmp, det, settings, caps, ctx, cpu_encoder
            )
            cpu_res = run_subprocess(cpu_cmd, ctx.profile, ctx)
            if cpu_res.returncode == 0 and dst_tmp.is_file():
                return EngineResult(
                    success=True,
                    output_path=dst_tmp,
                    engine=f"{cpu_encoder} (cpu fallback)",
                    message="NVENC failed; fell back to CPU encoder",
                )
            cpu_err = (cpu_res.stderr or cpu_res.stdout).strip()[:300]
            return EngineResult(
                success=False,
                engine=f"{cpu_encoder} (cpu fallback)",
                message=f"ffmpeg CPU fallback failed (rc={cpu_res.returncode}): {cpu_err}",
            )

        return EngineResult(
            success=False,
            engine=encoder,
            message=f"ffmpeg failed (rc={res.returncode}): {stderr[:300]}",
        )
