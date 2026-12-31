"""Speech recognition with faster-whisper: NVIDIA cards, and the CPU."""
from __future__ import annotations

import os
import sys
import tempfile
import types
import wave
from pathlib import Path
from typing import Any

from ..models import RawSegment, Transcript, Word
from .base import SAMPLE_RATE, AsrError, AsrHooks, AsrOptions, SpeechModel
from .speech import FAINT, SURE, Loudness, SpeechMap, TimeMap, condense, tidy_starts

#: Kernels the CPU does not have; asking for them there would only fail.
_GPU_ONLY = {"float16", "int8_float16", "bfloat16", "int8_bfloat16"}

#: Measured on long Japanese recordings: feeding text back makes Whisper loop,
#: and blocking repeated five-grams ends the loops that remain on acted speech.
_JAPANESE_DEFAULTS: dict[str, Any] = {
    "condition_on_previous_text": False,
    "no_repeat_ngram_size": 5,
}


def library():
    """The faster_whisper module, without the PyAV it opens files with.

    This app reads the audio itself and hands over samples, so an empty module
    will do in its place. PyAV would load 78 MB of codecs, two of them under
    the GPL, and is left out of the installer for that reason.
    """

    sys.modules.setdefault("av", types.ModuleType("av"))
    import faster_whisper

    return faster_whisper


class FasterWhisper:
    """Runs a CTranslate2 Whisper model inside this process."""

    def transcribe(self, audio: Path, model: SpeechModel, options: AsrOptions, hooks: AsrHooks) -> Transcript:
        try:
            WhisperModel = library().WhisperModel
        except Exception as exc:  # pragma: no cover - optional dependency
            raise AsrError(
                "faster-whisper is required for this model. Install it with "
                "'pip install \"jp2subs[asr]\"', or use the packaged Windows build which bundles it."
            ) from exc

        samples = read_samples(audio)
        duration = len(samples) / SAMPLE_RATE
        speech = _detect_speech(samples, duration, hooks)
        times = TimeMap([(0.0, 0.0, duration)])
        if options.vad and speech is not None and not speech:
            hooks.log("No speech was detected in this file.")
            return Transcript([], duration, "faster-whisper", model.name, speech=[], faint_speech=[])
        if options.vad and speech is not None and not model.clip_only:
            chunks = speech.chunks(Loudness(audio))
            heard = sum(b - a for a, b in chunks)
            if duration - heard > 2.0:
                with tempfile.TemporaryDirectory(prefix="jp2subs-") as folder:
                    shorter = Path(folder) / "speech.wav"
                    times = condense(audio, shorter, chunks, speech)
                    samples = read_samples(shorter)
                hooks.log(f"Skipping {duration - heard:.0f} s without speech.")

        devices = _devices(options.device)
        for number, device in enumerate(devices):
            hooks.check()
            try:
                engine = _load(WhisperModel, model.path, device, options)
                if model.clip_only and speech:
                    segments = _by_clip(engine, samples, options, hooks, speech)
                else:
                    segments = _whole(engine, samples, options, hooks, times, speech)
            except (RuntimeError, ValueError) as exc:
                # The CUDA libraries load lazily, so a missing or mismatched one
                # only shows up here, on the first window.
                last = number == len(devices) - 1
                if last or not _is_gpu_problem(exc):
                    raise AsrError(f"Failed to run ASR with device='{device}': {exc}") from exc
                hooks.log(f"The NVIDIA GPU could not be used ({exc}). Continuing on the CPU.")
                continue
            return Transcript(
                segments=segments,
                duration=duration,
                engine="faster-whisper",
                model=model.name,
                device="NVIDIA GPU" if device == "cuda" else "CPU",
                speech=speech.sure if speech is not None else None,
                faint_speech=speech.faint if speech is not None else None,
            )
        raise AsrError("No device was available for recognition.")  # pragma: no cover - loop always returns


def read_samples(path: Path):
    """A 16 kHz mono WAV as float32 samples."""

    import numpy as np

    with wave.open(str(path), "rb") as handle:
        if (handle.getframerate(), handle.getnchannels(), handle.getsampwidth()) != (SAMPLE_RATE, 1, 2):
            raise AsrError(f"{path.name} is not 16 kHz mono PCM audio.")
        frames = handle.readframes(handle.getnframes())
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0


def cuda_available() -> bool:
    try:
        import ctranslate2

        return ctranslate2.get_cuda_device_count() > 0
    except Exception:  # noqa: BLE001 - depends on the machine
        return False


def _devices(requested: str) -> list[str]:
    if requested == "cpu":
        return ["cpu"]
    _activate_gpu_libraries()
    if requested == "cuda":
        return ["cuda"]
    return ["cuda", "cpu"] if cuda_available() else ["cpu"]


def _activate_gpu_libraries() -> None:
    from ..runtime.manager import manager

    manager.activate_cuda()


def _is_gpu_problem(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(word in text for word in ("cuda", "cublas", "cudnn", "gpu", "out of memory", "library", "compute type"))


def _load(factory, path: str, device: str, options: AsrOptions):
    compute = options.compute_type
    if device == "cuda":
        compute = _cuda_type(compute)
    elif not compute or compute in _GPU_ONLY:
        # Left to itself CTranslate2 widens float16 weights to float32 on a CPU,
        # which doubles the memory and is several times slower than int8.
        compute = "int8"
    threads = options.threads or max(4, (os.cpu_count() or 8) // 2)
    return factory(path, device=device, compute_type=compute, cpu_threads=threads)


def _cuda_type(wanted: str | None) -> str:
    """The number format to calculate in. Cards before the RTX series have no fast float16."""

    try:
        import ctranslate2

        able = ctranslate2.get_supported_compute_types("cuda")
    except Exception:  # noqa: BLE001 - loading the model will say what is wrong
        able = set()
    return next((name for name in (wanted, "float16", "int8_float32", "float32") if name in able), "auto")


def _arguments(options: AsrOptions) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "language": "ja",
        "beam_size": options.beam_size,
        # Long silences are already gone; the library's own filter also drops
        # shouted and masked lines, which this app would rather keep.
        "vad_filter": False,
        "word_timestamps": options.word_timestamps,
        **_JAPANESE_DEFAULTS,
    }
    # A single temperature switches off the retry ladder that rescues a window
    # the first pass got wrong, so it is only passed when somebody chose one.
    for name in ("temperature", "best_of", "patience", "length_penalty"):
        value = getattr(options, name)
        if value is not None:
            arguments[name] = value
    arguments.update(options.extra)
    tokens = arguments.get("suppress_tokens")
    if isinstance(tokens, int):
        if tokens < 0:
            arguments.pop("suppress_tokens")
        else:
            arguments["suppress_tokens"] = [tokens]
    return arguments


def _whole(
    engine, samples, options: AsrOptions, hooks: AsrHooks, times: TimeMap, speech: SpeechMap | None
) -> list[RawSegment]:
    found, _info = engine.transcribe(samples, **_arguments(options))
    segments: list[RawSegment] = []
    for item in found:
        hooks.check()
        text = str(item.text).strip()
        if not text:
            continue
        words = [
            Word(str(w.word), *times.span(float(w.start), float(w.end)), float(getattr(w, "probability", 1.0)))
            for w in getattr(item, "words", None) or []
            if str(w.word).strip()
        ]
        if words:
            tidy_starts(words, speech)
        segments.append(
            RawSegment(
                start=words[0].start if words else times.original(float(item.start)),
                end=words[-1].end if words else times.original(float(item.end), ending=True),
                text=text,
                words=words,
                no_speech=getattr(item, "no_speech_prob", None),
            )
        )
        hooks.tick(times.original(float(item.end), ending=True), text)
    return segments


def _by_clip(engine, samples, options: AsrOptions, hooks: AsrHooks, speech: SpeechMap) -> list[RawSegment]:
    arguments = _arguments(options)
    arguments.update(vad_filter=False, word_timestamps=False, without_timestamps=True)
    segments: list[RawSegment] = []
    for start, end in speech.clips():
        hooks.check()
        clip = samples[int(start * SAMPLE_RATE) : int(end * SAMPLE_RATE)]
        found, _info = engine.transcribe(clip, **arguments)
        text = "".join(str(item.text).strip() for item in found)
        if text:
            segments.append(RawSegment(*speech.bounds(start, end), text))
        hooks.tick(end, text)
    return segments


def _detect_speech(samples, duration: float, hooks: AsrHooks) -> SpeechMap | None:
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        def voices(threshold: float) -> list[tuple[float, float]]:
            options = VadOptions(
                threshold=threshold,
                min_speech_duration_ms=150,
                min_silence_duration_ms=100,
                speech_pad_ms=30,
            )
            found = get_speech_timestamps(samples, options)
            return [(item["start"] / SAMPLE_RATE, item["end"] / SAMPLE_RATE) for item in found]

        return SpeechMap(voices(SURE), duration, voices(FAINT))
    except Exception as exc:  # noqa: BLE001 - only evidence for the clean-up, never a reason to fail
        hooks.log(f"Voice detection did not run ({exc}); continuing without it.")
        return None
