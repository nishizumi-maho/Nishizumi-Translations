"""What every speech engine takes in and gives back."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ..models import Transcript
from ..process import Cancelled

CancelCheck = Callable[[], bool]
Log = Callable[[str], None]
#: Seconds of audio finished, and the text heard last.
Tick = Callable[[float, str], None]

SAMPLE_RATE = 16000


class AsrError(RuntimeError):
    """Recognition could not run; the message is meant for the user."""


@dataclass(frozen=True)
class SpeechModel:
    """A model on disk, together with the engine that reads its format."""

    #: Name the user picked, such as ``ggml:large-v3-turbo``.
    name: str
    #: ``ggml`` for whisper.cpp, ``ct2`` for faster-whisper.
    engine: str
    #: A ``.bin`` file for ggml, a folder for CTranslate2.
    path: str
    #: Preset whisper.cpp uses to time tokens from the attention maps.
    dtw: str = ""
    #: The model only behaves on short clips and must not see a whole recording.
    clip_only: bool = False


@dataclass
class AsrOptions:
    """Decoding choices. ``None`` leaves the engine's own default in place."""

    device: str = "auto"
    beam_size: int = 5
    #: Leave long stretches without a voice out of what the model hears.
    vad: bool = True
    #: Remove text that was invented over silence, and collapse repetition loops.
    clean: bool = True
    word_timestamps: bool = True
    temperature: float | None = None
    best_of: int | None = None
    patience: float | None = None
    length_penalty: float | None = None
    threads: int | None = None
    compute_type: str | None = None
    #: Raw faster-whisper arguments from the advanced settings.
    extra: dict[str, object] = field(default_factory=dict)


@dataclass
class AsrHooks:
    """How a running engine talks to the rest of the app."""

    on_tick: Tick | None = None
    on_log: Log | None = None
    is_cancelled: CancelCheck | None = None

    def log(self, line: str) -> None:
        if self.on_log:
            self.on_log(line)

    def tick(self, seconds: float, text: str = "") -> None:
        if self.on_tick:
            self.on_tick(seconds, text)

    def check(self) -> None:
        if self.is_cancelled and self.is_cancelled():
            raise Cancelled


class Engine(Protocol):
    """Turns a 16 kHz mono WAV into a transcript."""

    def transcribe(self, audio: Path, model: SpeechModel, options: AsrOptions, hooks: AsrHooks) -> Transcript: ...
