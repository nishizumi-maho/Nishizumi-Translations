"""Speech recognition with whisper.cpp, on any graphics card or on the CPU.

This is what puts AMD and Intel cards to work: the official ``whisper-cli`` is
combined with the official Vulkan build of ggml that ships with llama.cpp. It
runs as a separate program, so video memory is free again the moment it ends
and a driver crash costs one retry instead of the app.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .. import process
from ..models import RawSegment, Transcript, Word
from .base import AsrError, AsrHooks, AsrOptions, Cancelled, SpeechModel
from .speech import FAINT, SURE, Loudness, SpeechMap, TimeMap, condense, tidy_starts, wav_duration

#: whisper.cpp reports a token's DTW time in hundredths of a second.
_DTW_UNIT = 0.01
#: How long the first token of a phrase is assumed to last, per character.
_FIRST_TOKEN = 0.16

#: whisper.cpp refuses to start with more (WHISPER_MAX_DECODERS).
_MOST_DECODERS = 8

_LIVE_LINE = re.compile(r"^\[(\d+):(\d+):(\d+)\.(\d+) --> (\d+):(\d+):(\d+)\.(\d+)\]\s*(.*)$")
_VAD_LINE = re.compile(r"start = ([\d.]+), end = ([\d.]+)")
_DEVICE_LINE = re.compile(r"ggml_vulkan: \d+ = (.+?) \(")


@dataclass(frozen=True)
class Tools:
    """The programs and the voice-detection model this engine runs."""

    whisper_cli: Path
    vad_cli: Path | None = None
    vad_model: Path | None = None
    #: Environment that points the engine at one graphics card, asked for when needed.
    pick_card: Callable[[], dict[str, str]] = dict


@dataclass(frozen=True)
class _Attempt:
    """One way of starting whisper-cli, from fastest to most conservative."""

    label: str
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    gpu: bool = True


#: AMD's Windows driver has crashed on cooperative-matrix shaders before; the
#: second attempt avoids them and the last one does not touch the card at all.
_GPU_ATTEMPTS = (
    _Attempt("GPU"),
    _Attempt("GPU without cooperative matrices", env=(("GGML_VK_DISABLE_COOPMAT", "1"),)),
    _Attempt("CPU", args=("-ng",), gpu=False),
)


class WhisperCpp:
    """Runs ``whisper-cli`` and turns its token times into words."""

    def __init__(self, tools: Tools, workspace: Path):
        self.tools = tools
        #: Jobs run in here. It lives next to the models so that both can be
        #: named with short relative paths: whisper-cli receives its arguments
        #: in the system code page and cannot open a path such as ``うに\audio.wav``.
        self.workspace = Path(workspace)

    # -- public ------------------------------------------------------------

    def transcribe(self, audio: Path, model: SpeechModel, options: AsrOptions, hooks: AsrHooks) -> Transcript:
        audio = Path(audio)
        duration = wav_duration(audio)
        if max(options.beam_size, options.best_of or 0) > _MOST_DECODERS:
            hooks.log(f"This engine follows at most {_MOST_DECODERS} candidates, so that is what it does.")
        job = self.workspace / uuid.uuid4().hex[:12]
        job.mkdir(parents=True, exist_ok=True)
        try:
            _link_or_copy(audio, job / "audio.wav")
            speech = self.detect_speech(job / "audio.wav", duration, hooks)
            if model.clip_only and speech:
                segments, device = self._by_clip(job, model, options, hooks, speech, duration)
            else:
                segments, device = self._whole(job, model, options, hooks, speech, duration)
        finally:
            shutil.rmtree(job, ignore_errors=True)
        return Transcript(
            segments=segments,
            duration=duration,
            engine="whisper.cpp",
            model=model.name,
            device=device,
            speech=speech.sure if speech is not None else None,
            faint_speech=speech.faint if speech is not None else None,
        )

    def detect_speech(self, audio: Path, duration: float, hooks: AsrHooks) -> SpeechMap | None:
        """Voice activity, or ``None`` when the detector is not installed or fails."""

        if not self.tools.vad_cli or not self.tools.vad_model:
            return None
        sure = self._voices(audio, SURE, hooks)
        faint = self._voices(audio, FAINT, hooks)
        if sure is None or faint is None:
            hooks.log("Voice detection did not run; continuing without it.")
            return None
        return SpeechMap(sure, duration, faint)

    def _voices(self, audio: Path, threshold: float, hooks: AsrHooks) -> list[tuple[float, float]] | None:
        tools = self.tools
        assert tools.vad_cli and tools.vad_model
        command = [
            tools.vad_cli,
            "-vm",
            _reachable(tools.vad_model, audio.parent),
            "-f",
            audio.name,
            "-vt",
            str(threshold),
            "-vspd",
            "150",
            "-vsd",
            "100",
            "-vp",
            "30",
            "-np",
        ]
        try:
            code, output = process.stream(
                command,
                cwd=audio.parent,
                is_cancelled=hooks.is_cancelled,
                keep_lines=200_000,
            )
        except Cancelled:
            raise Cancelled from None
        if code != 0 or "Detected" not in output:
            return None
        return [(float(a) / 100, float(b) / 100) for a, b in _VAD_LINE.findall(output)]

    # -- whole recording ---------------------------------------------------

    def _whole(
        self,
        job: Path,
        model: SpeechModel,
        options: AsrOptions,
        hooks: AsrHooks,
        speech: SpeechMap | None,
        duration: float,
    ) -> tuple[list[RawSegment], str]:
        name, times = "audio.wav", TimeMap([(0.0, 0.0, duration)])
        if options.vad and speech is not None:
            if not speech:
                hooks.log("No speech was detected in this file.")
                return [], ""
            chunks = speech.chunks(Loudness(job / "audio.wav"))
            heard = sum(b - a for a, b in chunks)
            if duration - heard > 2.0:
                name = "speech.wav"
                times = condense(job / "audio.wav", job / name, chunks, speech)
                hooks.log(f"Skipping {duration - heard:.0f} s without speech.")

        def on_time(seconds: float, text: str) -> None:
            hooks.tick(times.original(seconds, ending=True), text)

        raw, device = self._run(job, model, options, hooks, [name], on_time)
        return parse_segments(raw[0], times, speech, timed=bool(model.dtw)), device

    # -- one clip per phrase -----------------------------------------------

    def _by_clip(
        self,
        job: Path,
        model: SpeechModel,
        options: AsrOptions,
        hooks: AsrHooks,
        speech: SpeechMap,
        duration: float,
    ) -> tuple[list[RawSegment], str]:
        """Models trained on single acted lines lose most of a long recording."""

        clips = speech.clips()
        names = []
        for index, clip in enumerate(clips):
            names.append(f"clip{index:05d}.wav")
            condense(job / "audio.wav", job / names[-1], [clip])
        segments: list[RawSegment] = []
        device = ""
        # The command line has a length limit, so clips go in modest groups.
        for first in range(0, len(clips), 200):
            group = names[first : first + 200]

            def on_file(number: int, base: int = first) -> None:
                hooks.tick(clips[min(base + number, len(clips) - 1)][0], "")

            raw, device = self._run(job, model, options, hooks, group, None, on_file)
            for clip, data in zip(clips[first : first + 200], raw, strict=True):
                text = "".join(_segment_text(item) for item in data).strip()
                if text:
                    segments.append(RawSegment(*speech.bounds(*clip), text))
        return segments, device

    # -- running the program -----------------------------------------------

    def _run(
        self,
        job: Path,
        model: SpeechModel,
        options: AsrOptions,
        hooks: AsrHooks,
        names: list[str],
        on_time,
        on_file=None,
    ) -> tuple[list[list[dict]], str]:
        attempts = _GPU_ATTEMPTS if options.device != "cpu" else _GPU_ATTEMPTS[-1:]
        card = self.tools.pick_card() if options.device != "cpu" else {}
        failure = ""
        for number, attempt in enumerate(attempts):
            if number:
                hooks.log(f"Trying again: {attempt.label}.")
            command = self._command(job, model, options, names, attempt)
            device = {"name": ""}
            seen = {"files": 0}

            def on_line(line: str, device=device, seen=seen) -> None:
                found = _DEVICE_LINE.search(line)
                if found and not device["name"]:
                    device["name"] = found.group(1).strip()
                if "main: processing" in line:
                    if on_file:
                        on_file(seen["files"])
                    seen["files"] += 1
                live = _LIVE_LINE.match(line)
                if live and on_time:
                    h, m, s, ms = (int(v) for v in live.groups()[4:8])
                    on_time(h * 3600 + m * 60 + s + ms / 1000, live.group(9))

            environment = {**os.environ, **card, **dict(attempt.env)}
            try:
                code, output = process.stream(
                    command,
                    cwd=job,
                    env=environment,
                    on_line=on_line,
                    is_cancelled=hooks.is_cancelled,
                )
            except Cancelled:
                raise Cancelled from None
            except OSError as exc:
                raise AsrError(f"The speech engine could not be started: {exc}") from exc
            if code == 0:
                results = _read_results(job, names)
                if results is not None:
                    used = device["name"] if attempt.gpu and device["name"] else "CPU"
                    if number and attempt.gpu is False and options.device != "cpu":
                        hooks.log("The graphics card could not be used this time; this file ran on the CPU.")
                    return results, used
            failure = _explain(code, output)
            hooks.log(f"{attempt.label} failed: {failure}")
        raise AsrError(f"whisper.cpp could not transcribe this file. {failure}")

    def _command(
        self, job: Path, model: SpeechModel, options: AsrOptions, names: list[str], attempt: _Attempt
    ) -> list[str]:
        command = [
            str(self.tools.whisper_cli),
            "-m",
            _reachable(Path(model.path), job),
            "-l",
            "ja",
            "-bs",
            str(min(_MOST_DECODERS, options.beam_size)),
            "-bo",
            str(min(_MOST_DECODERS, options.best_of or 5)),
            "-t",
            str(options.threads or max(1, min(8, (os.cpu_count() or 4) // 2))),
            # Carrying text from one window into the next makes Whisper repeat
            # itself for minutes on long Japanese recordings.
            "-mc",
            "0",
            "-ojf",
        ]
        if options.temperature:
            command += ["-tp", str(options.temperature)]
        if model.dtw:
            # Token times come from the attention maps, which whisper.cpp can
            # only read with flash attention off.
            command += ["-dtw", model.dtw, "-nfa"]
        if model.clip_only:
            command += ["-nt"]
        command += attempt.args
        if len(names) == 1:
            command += ["-of", "result"]
        for name in names:
            command += ["-f", name]
        return command


# -- reading the result ----------------------------------------------------


def _read_results(job: Path, names: list[str]) -> list[list[dict]] | None:
    paths = [job / "result.json"] if len(names) == 1 else [job / f"{name}.json" for name in names]
    results: list[list[dict]] = []
    for path in paths:
        try:
            # A character can be cut in half at the edge of a segment.
            data = json.loads(path.read_bytes().decode("utf-8", "replace"), strict=False)
        except (OSError, ValueError):
            return None
        results.append(list(data.get("transcription") or []))
    return results


def _segment_text(item: dict) -> str:
    return str(item.get("text") or "").replace("\ufffd", "")


def parse_segments(
    items: list[dict], times: TimeMap, speech: SpeechMap | None, *, timed: bool
) -> list[RawSegment]:
    """Turn whisper-cli's full JSON into segments with timed words.

    ``t_dtw`` marks where a token *ends*, so each token starts where the one
    before it ended. That also swallows the pause in front of a phrase, which
    the voice detector then takes back out.
    """

    segments: list[RawSegment] = []
    for item in items:
        text = _segment_text(item).strip()
        if not text:
            continue
        offsets = item.get("offsets") or {}
        start = float(offsets.get("from", 0)) / 1000
        end = float(offsets.get("to", 0)) / 1000
        words = _words(item.get("tokens") or [], start, end, timed)
        mapped = [
            Word(w.text, times.original(w.start), times.original(w.end, ending=True), w.p) for w in words
        ]
        if mapped:
            tidy_starts(mapped, speech)
            segments.append(RawSegment(mapped[0].start, mapped[-1].end, text, mapped))
        else:
            real_start = times.original(start)
            segments.append(RawSegment(real_start, max(real_start, times.original(end, ending=True)), text))
    return segments


def _words(tokens: list[dict], start: float, end: float, timed: bool) -> list[Word]:
    """Tokens with their times on the audio the model heard."""

    words: list[Word] = []
    previous: float | None = None
    for token in tokens:
        text = str(token.get("text") or "").replace("\ufffd", "")
        if text.startswith("[_"):
            continue
        dtw = int(token.get("t_dtw", -1))
        if timed and dtw >= 0:
            finish = min(max(dtw * _DTW_UNIT, start), end)
            if not text.strip():
                previous = finish  # a leading space marks where the phrase begins
                continue
            begin = previous if previous is not None else finish - _FIRST_TOKEN * len(text.strip())
            begin = max(start, min(begin, finish))
            previous = finish
        else:
            offsets = token.get("offsets") or {}
            begin = min(max(float(offsets.get("from", start * 1000)) / 1000, start), end)
            finish = min(max(float(offsets.get("to", end * 1000)) / 1000, begin), end)
            if not text.strip():
                continue
        words.append(Word(text, begin, finish, float(token.get("p", 1.0))))
    return words


# -- small helpers ---------------------------------------------------------


def _link_or_copy(source: Path, target: Path) -> None:
    try:
        os.link(source, target)
    except OSError:
        shutil.copyfile(source, target)


def _reachable(path: Path, cwd: Path) -> str:
    """A spelling of *path* that survives the system code page."""

    text = str(path)
    if text.isascii():
        return text
    try:
        relative = os.path.relpath(path, cwd)
    except ValueError:  # another drive
        relative = text
    if relative.isascii():
        return relative
    short = _short_path(text)
    if short.isascii():
        return short
    raise AsrError(
        f"The speech engine cannot open {path}. Move the file to a folder whose name uses plain letters."
    )


def _short_path(path: str) -> str:
    if not process.IS_WINDOWS:
        return path
    import ctypes

    buffer = ctypes.create_unicode_buffer(1024)
    length = ctypes.windll.kernel32.GetShortPathNameW(path, buffer, len(buffer))
    return buffer.value if 0 < length < len(buffer) else path


def _explain(code: int, output: str) -> str:
    unsigned = code & 0xFFFFFFFF
    if unsigned == 0xC0000135:
        return "A Windows component is missing: install the Microsoft Visual C++ x64 runtime."
    if unsigned in (0xC0000005, 0xC0000409):
        return "The graphics driver crashed."
    for line in reversed(output.splitlines()):
        if "error" in line.lower() or "failed" in line.lower():
            return line.strip()
    return f"It stopped with code {unsigned:#x}." if code else "It produced no transcript."
