"""Media ingestion helpers for jp2subs."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import wave
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from rich.console import Console

from . import process
from .config import resolve_media_tool
from .io import ensure_workdir
from .progress import ProgressEvent, stage_percent

console = Console(soft_wrap=True)

SUPPORTED_AUDIO = {"flac", "mp3", "wav", "m4a", "mka", "aac", "ogg", "oga", "opus", "wma", "ac3", "aiff"}
SUPPORTED_VIDEO = {
    "mp4", "mkv", "webm", "mov", "avi", "m4v", "ts", "m2ts", "mts", "wmv", "flv", "mpg", "mpeg", "ogv", "3gp",
}  # fmt: skip

#: What both speech engines listen to. Anything richer is thrown away by Whisper.
SAMPLE_RATE = 16000

#: Fills the start and any holes with silence. A recording can begin its sound
#: after the picture, or lose parts of it, and a WAV has no way to say so.
IN_TIME_FILTER = "aresample=async=1:first_pts=0"

#: Lifts quiet voices without touching the balance between speakers much. The
#: gain ceiling is deliberately low: amplified room tone is where Whisper
#: starts inventing text.
LEVEL_FILTER = "highpass=f=80,dynaudnorm=f=250:g=15:p=0.9:m=5"

_JAPANESE = {"ja", "jpn", "jp", "japanese"}

#: Formats whose clock may jump. FFmpeg counts from the first stream it is asked
#: for there, and so forgets that the sound began after the picture.
_JUMPY = {"mpegts", "mpeg", "ogg"}
#: Seconds. More than that is the clock of another programme in the same recording.
_LONGEST_DELAY = 60.0


@dataclass(frozen=True)
class AudioTrack:
    """One audio stream of a media file."""

    #: Position among the audio streams, as ffmpeg's ``0:a:N`` counts them.
    index: int
    codec: str = ""
    language: str = ""
    title: str = ""
    default: bool = False
    #: Seconds until it begins, where FFmpeg has to be told so.
    delay: float = 0.0

    @property
    def is_japanese(self) -> bool:
        return self.language.lower() in _JAPANESE or "japanese" in self.title.lower() or "日本語" in self.title

    @property
    def label(self) -> str:
        parts = [part for part in (self.language, self.title, self.codec) if part]
        return f"Track {self.index + 1}" + (f" ({', '.join(parts)})" if parts else "")


def is_audio(path: Path) -> bool:
    return Path(path).suffix.lower().lstrip(".") in SUPPORTED_AUDIO


def is_video(path: Path) -> bool:
    return Path(path).suffix.lower().lstrip(".") in SUPPORTED_VIDEO


def is_supported(path: Path) -> bool:
    return is_audio(path) or is_video(path)


def file_filter(label: str = "Media files", suffixes: set[str] | None = None) -> str:
    """Pattern for a Qt file dialog, built from the formats above."""

    chosen = sorted(suffixes or SUPPORTED_AUDIO | SUPPORTED_VIDEO)
    return f"{label} ({' '.join(f'*.{suffix}' for suffix in chosen)});;All files (*)"


def audio_tracks(path: str | Path) -> list[AudioTrack]:
    """The audio streams of a file, or an empty list when ffprobe cannot say."""

    command = [
        resolve_media_tool("ffprobe"),
        "-v",
        "error",
        "-select_streams",
        "a",
        "-show_entries",
        "stream=codec_name,start_time:stream_tags=language,title:stream_disposition=default:format=format_name,start_time",
        "-of",
        "json",
        str(path),
    ]
    try:
        data = json.loads(process.run(command, timeout=60).stdout or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    whole = data.get("format") or {}
    begins = _seconds(whole.get("start_time")) if whole.get("format_name") in _JUMPY else None
    tracks = []
    for index, stream in enumerate(data.get("streams") or []):
        sound = _seconds(stream.get("start_time"))
        late = sound - begins if sound is not None and begins is not None else 0.0
        tags = {str(k).lower(): str(v) for k, v in (stream.get("tags") or {}).items()}
        tracks.append(
            AudioTrack(
                index=index,
                codec=str(stream.get("codec_name") or ""),
                language=tags.get("language", "").replace("und", ""),
                title=tags.get("title", ""),
                default=bool((stream.get("disposition") or {}).get("default")),
                delay=late if 0 < late < _LONGEST_DELAY else 0.0,
            )
        )
    return tracks


def _seconds(value: object) -> float | None:
    try:
        return float(str(value))
    except ValueError:  # N/A
        return None


def pick_track(tracks: list[AudioTrack]) -> AudioTrack | None:
    """The track to transcribe: the Japanese one, then the default, then the first.

    Dual-audio releases often put the dub first, and transcribing that as
    Japanese gives pages of confident nonsense.
    """

    if not tracks:
        return None
    japanese = [track for track in tracks if track.is_japanese]
    # A commentary track is tagged Japanese too; prefer one that is not.
    dialogue = [track for track in japanese if "comment" not in track.title.lower()]
    for group in (dialogue, japanese, [track for track in tracks if track.default], tracks):
        if group:
            return group[0]
    return None  # pragma: no cover - the last group is never empty


def ingest_media(
    input_path: str | Path,
    workdir: str | Path,
    mono: bool = False,
    *,
    name: str = "audio.wav",
    track: int | None = None,
    level: bool = False,
    on_progress: Callable[[ProgressEvent], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> Path:
    """Decode the speech track of a file into the working directory.

    Returns a 16 kHz mono WAV, which is exactly what Whisper hears whatever it
    is given. ``mono`` is accepted for older scripts and has no effect.
    """

    del mono
    log = on_log or (lambda line: console.log(line))
    if on_progress:
        on_progress(ProgressEvent("Ingest", stage_percent("Ingest", 0), "Extracting audio..."))
    src = Path(input_path)
    if not src.exists():
        raise FileNotFoundError(f"Input {src} not found")
    if not is_supported(src):
        raise ValueError(f"Unsupported media type: {src.suffix or src.name}")

    ensure_workdir(workdir)
    audio_out = Path(workdir) / name

    tracks = audio_tracks(src)
    chosen = pick_track(tracks) if track is None else next((item for item in tracks if item.index == track), None)
    if track is None and chosen and len(tracks) > 1:
        log(f"This file has {len(tracks)} audio tracks. Using {chosen.label}.")
    stream = f"0:a:{chosen.index if chosen else track or 0}"
    delay = chosen.delay if chosen else 0.0
    decode(src, audio_out, stream=stream, delay=delay, level=level, is_cancelled=is_cancelled)
    if on_progress:
        on_progress(ProgressEvent("Ingest", stage_percent("Ingest", 1), "Audio ready"))
    return audio_out


def decode(
    source: Path,
    target: Path,
    *,
    stream: str = "0:a:0",
    delay: float = 0.0,
    level: bool = False,
    is_cancelled: Callable[[], bool] | None = None,
) -> Path:
    """Write one audio stream as 16 kHz mono PCM, with every sound at its time.

    In two steps, because a recording from television can go from mono to
    stereo and back. FFmpeg starts its filters anew at every such change, and
    the one that fills holes would take everything before it for a hole.
    """

    if target.exists() and target.samefile(source):
        raise ValueError(f"The extracted sound would replace {source.name} itself. Choose another folder.")
    start = ["ffmpeg", "-hide_banner", "-nostdin", "-y"]
    pcm = ["-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le"]
    # Matroska, because it can say when a piece of sound begins.
    even = target.with_name(f"{target.stem}-{os.getpid()}.part.mka")
    filters = ",".join([IN_TIME_FILTER, *([LEVEL_FILTER] if level else [])])
    try:
        for command, empty in (
            ([*start, "-i", str(source), "-map", stream, "-vn", "-sn", *pcm, str(even)], 1000),
            ([*start, "-copyts", "-itsoffset", f"{delay:.3f}", "-i", str(even), "-af", filters, *pcm, str(target)], 100),
        ):
            run_command(command, "ffmpeg audio extraction", is_cancelled=is_cancelled)
            written = Path(command[-1])
            if not written.exists() or written.stat().st_size < empty:  # nothing but the start of a file
                raise RuntimeError(f"{source.name} has no audio that can be read.")
    finally:
        with suppress(OSError):
            even.unlink(missing_ok=True)
    return target


@contextmanager
def prepared_wav(
    path: Path, *, is_cancelled: Callable[[], bool] | None = None
) -> Iterator[Path]:
    """*path* itself when it is already 16 kHz mono PCM, otherwise a decoded copy."""

    if _is_prepared(path):
        yield path
        return
    with tempfile.TemporaryDirectory(prefix="jp2subs-") as folder:
        yield decode(path, Path(folder) / "audio.wav", is_cancelled=is_cancelled)


def _is_prepared(path: Path) -> bool:
    try:
        with wave.open(str(path), "rb") as handle:
            return (handle.getframerate(), handle.getnchannels(), handle.getsampwidth()) == (SAMPLE_RATE, 1, 2)
    except (OSError, EOFError, wave.Error):
        return False


def run_command(
    cmd: list[str],
    title: str,
    *,
    on_seconds: Callable[[float], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    cwd: Path | None = None,
) -> None:
    """Run ffmpeg and raise with its own explanation when it fails.

    With ``on_seconds`` ffmpeg reports how much of the output is written, which
    is what a progress bar for a long burn-in needs.
    """

    resolved = [resolve_media_tool(cmd[0]), *cmd[1:]] if cmd else cmd
    if on_seconds and resolved:
        resolved = [resolved[0], "-progress", "pipe:1", "-nostats", *resolved[1:]]

    def on_line(line: str) -> None:
        if on_seconds and line.startswith("out_time_us="):
            value = line.partition("=")[2]
            if value.lstrip("-").isdigit():
                on_seconds(max(0.0, int(value) / 1_000_000))

    try:
        code, output = process.stream(
            resolved, on_line=on_line, is_cancelled=is_cancelled, cwd=cwd
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"{title} failed: {Path(cmd[0]).name} was not found. Install FFmpeg on the Components page."
        ) from exc
    if code != 0:
        detail = process.tail_of(
            "\n".join(line for line in output.splitlines() if "=" not in line.split(" ", 1)[0])
        )
        raise RuntimeError(f"{title} failed with exit code {code}" + (f"\n{detail}" if detail else ""))
