"""What the pages pass around: settings and the jobs they start."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..config import AppConfig, DefaultsConfig, TranslationConfig, load_config, save_config
from ..pipeline import JobResult, PipelineJob
from ..video import BurnStyle, build_out_path, sidecar_targets

__all__ = [
    "AppConfig",
    "DefaultsConfig",
    "FinalizeJob",
    "JobResult",
    "PipelineJob",
    "TranslationConfig",
    "load_app_state",
    "persist_app_state",
]


@dataclass
class FinalizeJob:
    """A video, its subtitles, and how to bring them together."""

    video: Path | None = None
    #: The first one becomes the default track, or the one that is burned in.
    subtitles: list[Path] = field(default_factory=list)
    #: ``sidecar``, ``softcode`` or ``hardcode``.
    mode: str = "sidecar"
    out_dir: Path | None = None
    container: str = "mkv"
    codec: str = "libx264"
    quality: int = 18
    preset: str = ""
    #: Look of burned-in text. ``None`` keeps what the subtitle file says.
    style: BurnStyle | None = None

    def targets(self) -> list[Path]:
        """The files this will write."""

        if not self.video or not self.subtitles:
            raise RuntimeError("Choose a video and a subtitle first.")
        if self.mode == "sidecar":
            return sidecar_targets(self.video, self.subtitles, self.out_dir)
        return [build_out_path(self.video, self.subtitles[0], self.out_dir, True, None, self.container, self.mode)]


def load_app_state() -> AppConfig:
    return load_config()


def persist_app_state(cfg: AppConfig) -> None:
    save_config(cfg)
