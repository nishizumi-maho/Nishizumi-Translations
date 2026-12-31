"""Progress reporting helpers."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace

STAGE_RANGES: dict[str, tuple[int, int]] = {
    "Ingest": (0, 8),
    "Transcribe": (8, 68),
    "Romanize": (68, 74),
    "Translate": (74, 92),
    "Export": (92, 100),
}

#: How long each stage tends to take next to the others.
_WEIGHTS = {"Ingest": 4, "Transcribe": 50, "Romanize": 1, "Translate": 60, "Export": 1}


@dataclass
class ProgressEvent:
    """Represents a progress update across the pipeline."""

    stage: str
    percent: int
    message: str
    detail: str | None = None


def clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def stage_percent(stage: str, fraction: float) -> int:
    """Map a 0..1 fraction to the absolute percentage for a stage."""

    start, end = STAGE_RANGES.get(stage, (0, 100))
    return int(start + (end - start) * clamp01(fraction))


def transcribe_time_percent(last_end_time: float, audio_duration: float) -> int:
    """Progress percent for transcription based on elapsed audio time."""

    fraction = 0.0 if audio_duration <= 0 else clamp01(last_end_time / audio_duration)
    return stage_percent("Transcribe", fraction)


class Scale:
    """Fits the bar to the stages a job really has.

    Stages report on a fixed scale that has room for all five. Without this a
    job that does not translate would jump over a fifth of the bar.
    """

    def __init__(self, stages: Iterable[str]):
        chosen = [stage for stage in STAGE_RANGES if stage in set(stages)]
        total = sum(_WEIGHTS[stage] for stage in chosen) or 1
        self._ranges: dict[str, tuple[float, float]] = {}
        done = 0.0
        for stage in chosen:
            share = _WEIGHTS[stage] * 100 / total
            self._ranges[stage] = (done, done + share)
            done += share

    def fit(self, event: ProgressEvent) -> ProgressEvent:
        if event.stage not in self._ranges:
            return event
        low, high = STAGE_RANGES[event.stage]
        fraction = clamp01((event.percent - low) / (high - low))
        start, end = self._ranges[event.stage]
        return replace(event, percent=round(start + (end - start) * fraction))


def format_clock(seconds: float) -> str:
    """``MM:SS``, with hours only when there are any."""

    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"
