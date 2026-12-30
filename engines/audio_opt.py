"""Audio compression engine via FFmpeg (FLAC Level 8 lossless, Opus voice, remux strip)."""

from __future__ import annotations

from pathlib import Path

from core.detector import Detection
from core.models import (
    Category,
    CompressionSettings,
    EngineResult,
    ExecContext,
    QualityProfile,
)
from core.utils import find_binary, run_subprocess
from engines.base import BaseEngine, probe_capabilities

_SUPPORTED_FORMATS = frozenset({"wav", "aiff", "flac", "mp3", "m4a", "ogg"})
_LOSSLESS_SOURCE_FORMATS = frozenset({"wav", "aiff", "flac"})
_REMUX_FORMAT_MAP: dict[str, str] = {
    "mp3": "mp3",
    "m4a": "ipod",
    "ogg": "ogg",
}


class AudioEngine(BaseEngine):
    """FFmpeg-backed audio compressor supporting lossless FLAC-8 and Opus voice presets."""

    name = "audio"
    categories = (Category.AUDIO,)

    def is_available(self) -> bool:
        return find_binary("ffmpeg") is not None

    def supports(self, det: Detection, settings: CompressionSettings) -> bool:
        return (
            self.is_available()
            and det.category == Category.AUDIO
            and det.fmt in _SUPPORTED_FORMATS
        )

    def _use_voice_opus(self, settings: CompressionSettings) -> bool:
        return (
            settings.audio_voice_opus
            and settings.profile == QualityProfile.SMALLEST
        )

    def output_suffix(
        self,
        src: Path,
        det: Detection,
        settings: CompressionSettings,
    ) -> str:
        if self._use_voice_opus(settings):
            caps = probe_capabilities()
            return ".opus" if "libopus" in caps.ffmpeg_encoders else ".m4a"
        if det.fmt in _LOSSLESS_SOURCE_FORMATS:
            return ".flac"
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
        ffmpeg_bin = find_binary("ffmpeg")
        if not ffmpeg_bin:
            return EngineResult(
                success=False,
                engine="audio",
                message="ffmpeg is not installed",
            )

        threads = str(ctx.profile.ffmpeg_threads)

        if self._use_voice_opus(settings):
            caps = probe_capabilities()
            if "libopus" in caps.ffmpeg_encoders:
                cmd = [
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
                    "0:a",
                    "-map_metadata",
                    "-1",
                    "-c:a",
                    "libopus",
                    "-b:a",
                    "48k",
                    "-ac",
                    "1",
                    "-application",
                    "voip",
                    "-f",
                    "ogg",
                    str(dst_tmp),
                ]
                label = "opus-voice-48k"
            else:
                cmd = [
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
                    "0:a",
                    "-map_metadata",
                    "-1",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "64k",
                    "-ac",
                    "1",
                    "-f",
                    "ipod",
                    str(dst_tmp),
                ]
                label = "aac-voice-64k"
        elif det.fmt in _LOSSLESS_SOURCE_FORMATS:
            cmd = [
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
                "0:a",
                "-c:a",
                "flac",
                "-compression_level",
                "8",
                "-f",
                "flac",
                str(dst_tmp),
            ]
            label = "flac-8"
        else:
            muxer = _REMUX_FORMAT_MAP.get(det.fmt, det.fmt)
            cmd = [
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
                "0:a",
                "-c",
                "copy",
                "-map_metadata",
                "-1",
                "-f",
                muxer,
                str(dst_tmp),
            ]
            label = "remux-strip"

        res = run_subprocess(cmd, ctx.profile, ctx)
        if res.returncode != 0 or not dst_tmp.is_file():
            err = (res.stderr or res.stdout).strip()[:300]
            return EngineResult(
                success=False,
                engine=label,
                message=f"ffmpeg audio failed (rc={res.returncode}): {err}",
            )
        return EngineResult(success=True, output_path=dst_tmp, engine=label)
