"""Speech recognition: picks the engine a model needs and tidies what comes back.

Two engines cover every machine. whisper.cpp runs ggml models on any graphics
card through Vulkan, or on the CPU. faster-whisper runs CTranslate2 models on
NVIDIA cards and is the quicker of the two on a CPU.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from rich.console import Console

from ..models import MasterDocument, Transcript
from ..progress import ProgressEvent, format_clock, transcribe_time_percent
from .base import AsrError, AsrHooks, AsrOptions, Cancelled, SpeechModel
from .cleanup import clean

__all__ = [
    "AsrError",
    "AsrHooks",
    "AsrOptions",
    "Cancelled",
    "SpeechModel",
    "recognise",
    "resolve_model",
    "transcribe_audio",
]

console = Console(soft_wrap=True)


def resolve_model(name: str) -> SpeechModel:
    """Find the model called *name* on disk, or explain what to do about it."""

    from ..runtime import store
    from ..runtime.manager import manager

    found = manager.speech_model(name)
    if found is None:
        raise AsrError(
            store.unreachable()
            or f"The speech model '{name}' is not installed. Add one on the Components page, "
            "or run 'jp2subs components list' to see what is available."
        )
    return found


def _engine_for(model: SpeechModel):
    if model.engine == "ggml":
        from ..runtime import store
        from ..runtime.manager import manager
        from .whispercpp import WhisperCpp

        tools = manager.whisper_tools()
        if tools is None:
            raise AsrError(
                "This model needs the graphics card engine. Install it on the Components page, "
                "or run 'jp2subs components install engine'."
            )
        return WhisperCpp(tools, store.cache_dir() / "asr")
    from .faster import FasterWhisper

    return FasterWhisper()


def recognise(
    audio_path: str | Path,
    model: str | SpeechModel,
    options: AsrOptions | None = None,
    hooks: AsrHooks | None = None,
) -> Transcript:
    """Transcribe Japanese speech from an audio file into a timed transcript."""

    options = options or AsrOptions()
    hooks = hooks or AsrHooks()
    spec = model if isinstance(model, SpeechModel) else resolve_model(model)
    engine = _engine_for(spec)

    from ..audio import prepared_wav

    with prepared_wav(Path(audio_path), is_cancelled=hooks.is_cancelled) as wav:
        hooks.check()
        transcript = engine.transcribe(wav, spec, options, hooks)
    if options.clean:
        clean(transcript, by_clip=spec.clip_only and transcript.speech is not None)
        for item in transcript.dropped:
            hooks.log(f"Removed at {format_clock(item['start'])}: {item['text'][:40]} ({item['reason']})")
    return transcript


def transcribe_audio(
    audio_path: str | Path,
    model_size: str = "",
    vad_filter: bool = True,
    temperature: float | None = None,
    beam_size: int = 5,
    device: str | None = "auto",
    best_of: int | None = None,
    patience: float | None = None,
    length_penalty: float | None = None,
    word_timestamps: bool = True,
    threads: int | None = None,
    compute_type: str | None = None,
    extra_args: dict[str, object] | None = None,
    *,
    layout=None,
    on_progress: Callable[[ProgressEvent], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> MasterDocument:
    """Transcribe a file and build its subtitles in one call.

    A convenience for the command line and for scripts; the app's pipeline
    keeps the two steps apart so a transcript can be reused.
    """

    from ..cues import build_document
    from ..runtime.manager import manager
    from .speech import wav_duration

    options = AsrOptions(
        device=(device or "auto").lower(),
        beam_size=beam_size,
        vad=vad_filter,
        word_timestamps=word_timestamps,
        temperature=temperature,
        best_of=best_of,
        patience=patience,
        length_penalty=length_penalty,
        threads=threads,
        compute_type=compute_type,
        extra=dict(extra_args or {}),
    )
    if options.device not in {"auto", "gpu", "cuda", "cpu"}:
        raise ValueError("device must be one of: auto, gpu, cuda, cpu")

    try:
        duration = wav_duration(audio_path)
    except Exception:  # noqa: BLE001 - not a WAV; the progress line just omits the total
        duration = 0.0
    hooks = AsrHooks(
        on_tick=progress_reporter(duration, on_progress),
        on_log=on_log or (lambda line: console.print(line, style="dim", markup=False)),
        is_cancelled=is_cancelled,
    )
    if on_progress:
        on_progress(ProgressEvent("Transcribe", transcribe_time_percent(0, 1), "Transcribing..."))
    transcript = recognise(audio_path, model_size or manager.default_model(), options, hooks)
    return build_document(transcript, source=str(audio_path), layout=layout)


def progress_reporter(duration: float, on_progress: Callable[[ProgressEvent], None] | None):
    """Turn "this many seconds are done" into the progress line people read."""

    import time

    started = time.monotonic()
    count = 0

    def tick(seconds: float, text: str) -> None:
        nonlocal count
        count += bool(text)
        if not on_progress:
            return
        parts = [f"{format_clock(seconds)} / {format_clock(duration)}" if duration else format_clock(seconds)]
        elapsed = time.monotonic() - started
        if duration and seconds > 0 and elapsed > 5:
            pace = seconds / elapsed
            left = (duration - seconds) / pace
            parts.append(f"{pace:.1f}x speed")
            if left > 20:
                parts.append(f"about {_spoken_time(left)} left")
        if text:
            parts.append(text.strip()[:40])
        on_progress(
            ProgressEvent(
                stage="Transcribe",
                percent=transcribe_time_percent(seconds, duration),
                message="Transcribing...",
                detail=" · ".join(parts),
            )
        )

    return tick


def _spoken_time(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d} min"
