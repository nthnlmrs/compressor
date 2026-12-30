"""Shared data models, enums, and domain exceptions for SmartCompress."""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

_task_id_counter = itertools.count(1)


class Category(StrEnum):
    VIDEO = "Video"
    IMAGE = "Image"
    AUDIO = "Audio"
    DOCUMENT = "Document"
    ASSET_3D = "3D"
    BINARY = "Binary"
    OTHER = "Other"


class QualityProfile(StrEnum):
    LOSSLESS = "lossless"
    SMALLEST = "smallest"


class VideoPreset(StrEnum):
    ZOOM = "zoom"
    MEDIA = "media"
    LOSSLESS = "lossless"


class ResourceMode(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"

    @property
    def label(self) -> str:
        return self.value.capitalize()


class ExecMode(StrEnum):
    INDIVIDUAL = "individual"
    BUNDLE = "bundle"


class GovernorState(StrEnum):
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    TRANSITIONING = "TRANSITIONING"


class TaskStatus(StrEnum):
    PENDING = "Pending"
    RUNNING = "Running"
    DONE = "Done"
    SKIPPED_OPTIMAL = "Skipped (Already Optimal)"
    SKIPPED_DISABLED = "Skipped (Disabled)"
    BUNDLED = "Bundled"
    FAILED = "Failed"
    CANCELLED = "Cancelled"


class TaskCancelled(Exception):
    """Raised when a task observes a cooperative cancellation signal."""


class NvencSessionLimitError(RuntimeError):
    """Raised when NVIDIA NVENC rejects an encode due to concurrent session limits."""


class EngineUnavailable(RuntimeError):
    """Raised when a required external binary or library is unavailable."""


@dataclass(frozen=True)
class ResourceProfile:
    mode: ResourceMode
    cpu_workers: int
    nvenc_slots: int
    win_priority_class: int
    win_priority_name: str
    posix_nice: int
    ffmpeg_threads: int
    zstd_threads: int


@dataclass
class CompressionSettings:
    profile: QualityProfile = QualityProfile.LOSSLESS
    video_preset: VideoPreset = VideoPreset.MEDIA
    use_nvenc: bool = True
    resource_mode: ResourceMode = ResourceMode.MEDIUM
    output_dir: Path | None = None
    overwrite: bool = False
    suffix: str = ".min"
    enable_upx: bool = False
    enable_jxl: bool = False
    jpeg_smart_q85: bool = False
    lossless_webp: bool = False
    audio_voice_opus: bool = False
    fps_cap: int | None = None
    archive_format: str = "tar.zst"
    generic_format: str = "zst"
    zstd_level: int = 19
    verify: bool = True
    bundle_name: str | None = None


@dataclass
class FileTask:
    path: Path
    size: int
    category: Category
    fmt: str
    mime: str
    root: Path | None = None
    id: int = field(default_factory=lambda: next(_task_id_counter))
    checked: bool = True
    status: TaskStatus = TaskStatus.PENDING
    compressed_size: int | None = None
    engine: str = ""
    output_path: Path | None = None
    message: str = ""

    @property
    def saved_bytes(self) -> int:
        if self.compressed_size is None:
            return 0
        if self.status not in (TaskStatus.DONE, TaskStatus.BUNDLED):
            return 0
        return max(0, self.size - self.compressed_size)

    @property
    def saved_pct(self) -> float:
        if self.size <= 0 or self.saved_bytes <= 0:
            return 0.0
        return (self.saved_bytes / self.size) * 100.0


@dataclass
class EngineResult:
    success: bool
    output_path: Path | None = None
    engine: str = ""
    message: str = ""
    skip_reason: str | None = None


@dataclass
class ExecContext:
    profile: ResourceProfile
    cancel_event: threading.Event
    attempt: int = 0
    force_cpu: bool = False
    job_key: Any = None

    def check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise TaskCancelled("Operation cancelled by user")


@dataclass
class BatchSummary:
    total: int = 0
    done: int = 0
    skipped: int = 0
    failed: int = 0
    cancelled: int = 0
    original_bytes: int = 0
    output_bytes: int = 0
    saved_bytes: int = 0
    archive_path: Path | None = None
