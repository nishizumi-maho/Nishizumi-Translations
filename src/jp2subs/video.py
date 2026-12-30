"""Putting subtitles into videos with FFmpeg: next to it, inside it, or in the picture.

Embedding copies picture and sound untouched. Burning in has to encode the
picture again, on the graphics card when it has an encoder for it. Results are
written under a temporary name first, so stopping halfway never leaves a file
that looks finished.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from itertools import count
from pathlib import Path

from . import process
from .audio import run_command
from .config import resolve_media_tool
from .runtime.download import replace_atomically
from .subtitles import font_for

#: Share of the work that is done, 0..1.
Fraction = Callable[[float], None]
Log = Callable[[str], None]

#: Sound MP4 players can be expected to handle. Anything else becomes AAC.
_MP4_AUDIO = {"aac", "ac3", "eac3", "mp3", "alac", "flac", "opus"}
_TEXT_SUBTITLES = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"}
_SUBTITLE_SUFFIXES = {"srt", "vtt", "ass", "ssa"}


# -- looking at a file -----------------------------------------------------


@dataclass(frozen=True)
class Stream:
    index: int
    #: ``video``, ``audio``, ``subtitle``, ``attachment`` or ``data``.
    kind: str
    codec: str = ""
    language: str = ""
    title: str = ""
    default: bool = False
    #: Cover art, which ffprobe lists as a video stream.
    picture: bool = False
    channels: int = 0
    width: int = 0
    height: int = 0
    pixel_format: str = ""
    transfer: str = ""


@dataclass(frozen=True)
class MediaInfo:
    duration: float = 0.0
    streams: tuple[Stream, ...] = ()

    def of(self, kind: str) -> list[Stream]:
        return [item for item in self.streams if item.kind == kind]

    @property
    def video(self) -> Stream | None:
        return next((item for item in self.of("video") if not item.picture), None)

    @property
    def size(self) -> tuple[int, int] | None:
        """The picture as it is shown, after rotation and pixel shape."""

        found = self.video
        return (found.width, found.height) if found and found.width and found.height else None

    @property
    def is_10bit(self) -> bool:
        return bool(self.video and re.search(r"1[02](le|be)$", self.video.pixel_format))

    @property
    def is_hdr(self) -> bool:
        return bool(self.video and self.video.transfer in ("smpte2084", "arib-std-b67"))


def probe(path: str | Path) -> MediaInfo:
    """What ffprobe says about a file. Empty when it cannot be read."""

    command = [resolve_media_tool("ffprobe"), "-v", "error", "-show_streams", "-show_format", "-of", "json", path]
    try:
        data = json.loads(process.run(command, timeout=60).stdout or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return MediaInfo()
    streams = tuple(_stream(item) for item in data.get("streams") or [])
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    return MediaInfo(duration, streams)


def _stream(item: dict) -> Stream:
    tags = {str(k).lower(): str(v) for k, v in (item.get("tags") or {}).items()}
    flags = item.get("disposition") or {}
    width, height = int(item.get("width") or 0), int(item.get("height") or 0)
    shape = str(item.get("sample_aspect_ratio") or "1:1").split(":")
    if len(shape) == 2 and all(part.isdigit() and int(part) for part in shape):
        width = round(width * int(shape[0]) / int(shape[1]))
    for side in item.get("side_data_list") or []:
        if abs(int(side.get("rotation") or 0)) % 180 == 90:
            width, height = height, width
    return Stream(
        index=int(item.get("index") or 0),
        kind=str(item.get("codec_type") or "data"),
        codec=str(item.get("codec_name") or ""),
        language=tags.get("language", ""),
        title=tags.get("title", ""),
        default=bool(flags.get("default")),
        picture=bool(flags.get("attached_pic")),
        channels=int(item.get("channels") or 0),
        width=width,
        height=height,
        pixel_format=str(item.get("pix_fmt") or ""),
        transfer=str(item.get("color_transfer") or ""),
    )


# -- subtitles going in ----------------------------------------------------


@dataclass(frozen=True)
class SubtitleTrack:
    """A subtitle file and how a player should list it."""

    path: Path
    #: ISO 639-2 code, such as ``por``.
    language: str = ""
    title: str = ""

    @classmethod
    def from_file(cls, path: str | Path, language: str | None = None) -> SubtitleTrack:
        """Work the language and title out from the file name, or failing that its text."""

        from .translation import languages

        path = Path(path)
        named = languages.get(language) if language else languages.from_file_name(path.name)
        if path.stem.endswith("_romaji") or path.stem.endswith(".romaji"):
            return cls(path, "jpn", "Romaji")
        if named:
            both = path.stem.endswith("_bilingual")
            return cls(path, named.iso3, f"{named.name} + Japanese" if both else named.name)
        if language:
            return cls(path, language, "")
        japanese = any("\u3041" <= ch <= "\u30fa" for ch in _read_text(path)[:4000])
        return cls(path, "jpn" if japanese else "und", "Japanese" if japanese else "")


def _read_text(path: Path) -> str:
    """Decode a subtitle file, including ones older Japanese tools saved in Shift-JIS."""

    raw = path.read_bytes()
    for mark, encoding in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if raw.startswith(mark):
            return raw.decode(encoding, errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        text = raw.decode("cp932")
        if any("\u3041" <= ch <= "\u30fa" for ch in text):
            return text
    except UnicodeDecodeError:
        pass
    return raw.decode("cp1252", errors="replace")


@contextmanager
def _prepared(paths: Sequence[Path]) -> Iterator[tuple[Path, list[str]]]:
    """UTF-8 copies under plain names in a temporary folder.

    FFmpeg's filter syntax gives a meaning to colons, quotes, brackets and
    commas, all of which turn up in real file names. A copy called ``0.srt``
    in the folder ffmpeg runs in sidesteps the lot.
    """

    with tempfile.TemporaryDirectory(prefix="jp2subs-", ignore_cleanup_errors=True) as folder:
        names = []
        for number, path in enumerate(paths):
            name = f"{number}{path.suffix.lower()}"
            text = _read_text(path).replace("\r\n", "\n").replace("\r", "\n")
            (Path(folder) / name).write_text(text, encoding="utf-8", newline="\n")
            names.append(name)
        yield Path(folder), names


# -- where the result goes -------------------------------------------------


def _normalize_suffix(suffix: str | None) -> str:
    if not suffix:
        return ""
    return suffix if suffix.startswith(".") else f".{suffix}"


def build_out_path(
    video: str | Path,
    subtitle: str | Path,
    out_dir: str | Path | None,
    same_name: bool,
    suffix: str | None,
    container: str | None,
    mode: str,
    out: str | Path | None = None,
) -> Path:
    """Name for the result. Never the input video itself unless ``out`` says so."""

    if out:
        return Path(out)

    video_path = Path(video)
    subtitle_path = Path(subtitle)
    base_dir = Path(out_dir) if out_dir else video_path.parent
    base_name = video_path.stem if same_name else subtitle_path.stem

    if mode == "softcode":
        result = base_dir / f"{base_name}{_normalize_suffix(suffix)}.{(container or 'mkv').lower()}"
        return result if not _same_file(result, video_path) else result.with_name(f"{result.stem}.subs{result.suffix}")
    if mode == "hardcode":
        suffix_value = _normalize_suffix(suffix if suffix is not None else ".hard")
        result = base_dir / f"{base_name}{suffix_value}.{(container or 'mp4').lower()}"
        return result if not _same_file(result, video_path) else result.with_name(f"{result.stem}.hard{result.suffix}")
    if mode == "sidecar":
        tag = _file_tag(subtitle_path) if same_name else ""
        return base_dir / f"{base_name}{tag}{subtitle_path.suffix}"
    raise ValueError(f"Unknown mode for output build: {mode}")


def _file_tag(subtitle: Path) -> str:
    """``.pt-BR`` for ``subs_pt-BR.srt``: the form media players match to a video."""

    from .translation import languages

    if subtitle.stem.endswith(("_romaji", ".romaji")):
        return ".romaji"
    found = languages.from_file_name(subtitle.name)
    both = ".bilingual" if subtitle.stem.endswith(("_bilingual", ".bilingual")) else ""
    return (f".{found.code}" if found else "") + both


def sidecar_targets(video: Path, subtitles: Sequence[Path], out_dir: Path | None) -> list[Path]:
    """Where subtitles go to lie next to a video. Never the same place for two of them."""

    targets: list[Path] = []
    for subtitle in subtitles:
        target = build_out_path(video, subtitle, out_dir, True, None, None, "sidecar")
        if target in targets:
            target = target.with_name(f"{video.stem}.{subtitle.name}")
        targets.append(target)
    return targets


def _same_file(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:  # pragma: no cover - a drive that went away
        return False


class _Output:
    """A file being made: where it is written, and where it ended up."""

    def __init__(self, path: Path):
        self.path = path
        self.partial = path.with_name(f"{path.stem}.partial{path.suffix}")


@contextmanager
def _finished_file(out_path: Path, inputs: Sequence[Path], log: Log) -> Iterator[_Output]:
    """A temporary name to write to, moved into place only when all went well.

    When the old file cannot be replaced, a player has it open for instance,
    the new one gets a free name: it may have taken an hour to make.
    """

    if any(_same_file(out_path, item) for item in inputs):
        raise ValueError("The output would replace one of the input files. Choose a different name or folder.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    output = _Output(out_path)
    try:
        yield output
    except BaseException:
        output.partial.unlink(missing_ok=True)
        raise
    try:
        replace_atomically(output.partial, out_path)
    except OSError:
        names = (out_path.with_name(f"{out_path.stem} ({number}){out_path.suffix}") for number in count(2))
        output.path = next(name for name in names if not name.exists())
        output.partial.replace(output.path)
        log(f"{out_path.name} is open in another program and could not be replaced. The new file is {output.path.name}.")


# -- a file next to the video ----------------------------------------------


def copy_sidecar(video: str | Path, subtitle: str | Path, out_path: str | Path) -> Path:
    """Copy the subtitle to where a player looks for it."""

    out_path = Path(out_path)
    if _same_file(out_path, Path(video)):
        raise ValueError("The output would replace the video. Choose a different name or folder.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if not _same_file(out_path, Path(subtitle)):
        shutil.copyfile(subtitle, out_path)
    return out_path


# -- inside the video ------------------------------------------------------


def validate_subtitle_format(container: str, subtitle: str | Path) -> str:
    """The codec a subtitle file is stored as in *container*, or an explanation why not."""

    container = container.lower().lstrip(".")
    ext = Path(subtitle).suffix.lower().lstrip(".")
    if ext not in _SUBTITLE_SUFFIXES:
        raise ValueError(f"'{Path(subtitle).name}' is not a subtitle file this app can embed (SRT, VTT or ASS).")
    styled = ext in ("ass", "ssa")
    if container == "mp4":
        if styled:
            raise ValueError("MP4 does not support ASS; use MKV or convert the subtitles")
        return "mov_text"
    if container == "mkv":
        # Players read WebVTT inside MKV unreliably, and it loses nothing as SRT.
        return "ass" if styled else "srt"
    raise ValueError(f"Unsupported output container: .{container}")


def mux(
    video: str | Path,
    tracks: Sequence[SubtitleTrack],
    out_path: str | Path,
    container: str | None = None,
    *,
    on_progress: Fraction | None = None,
    on_log: Log | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> Path:
    """Embed one or more subtitle files as selectable tracks. The first becomes the default."""

    video, out_path = Path(video).absolute(), Path(out_path).absolute()
    container = (container or out_path.suffix).lower().lstrip(".")
    if not tracks:
        raise ValueError("Choose at least one subtitle file.")
    codecs = [validate_subtitle_format(container, track.path) for track in tracks]
    info = probe(video)
    log = on_log or (lambda _line: None)

    with (
        _finished_file(out_path, [video, *(track.path for track in tracks)], log) as output,
        _prepared([track.path for track in tracks]) as (folder, names),
    ):
        command = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", str(video)]
        for name in names:
            command += ["-i", name]
        existing, arguments = _keep_streams(info, container, log)
        command += [*arguments, "-map_metadata", "0", "-map_chapters", "0"]
        for number, (track, codec) in enumerate(zip(tracks, codecs, strict=True)):
            position = existing + number
            command += ["-map", f"{number + 1}:0", f"-c:s:{position}", codec]
            command += [f"-metadata:s:s:{position}", f"language={track.language or 'und'}"]
            if track.title:
                command += [f"-metadata:s:s:{position}", f"title={track.title}"]
                if container == "mp4":  # where MP4 players look for a track's name
                    command += [f"-metadata:s:s:{position}", f"handler_name={track.title}"]
            command += [f"-disposition:s:{position}", "0" if number else "default"]
        if container == "mp4":
            command += ["-movflags", "+faststart"]
        run_command(
            [*command, str(output.partial)],
            "ffmpeg mux",
            on_seconds=_fractions(on_progress, info.duration),
            is_cancelled=is_cancelled,
            cwd=folder,
        )
    return output.path


def _keep_streams(info: MediaInfo, container: str, log: Log) -> tuple[int, list[str]]:
    """Options that carry everything the container can hold over from the original.

    Returns how many subtitle tracks that keeps, since new ones are numbered
    after them.
    """

    if not info.streams:  # ffprobe is missing or failed: leave the choice to ffmpeg
        return 0, ["-map", "0:v?", "-map", "0:a?", "-c", "copy"]

    options: list[str] = ["-c", "copy"]
    counts = {"audio": 0, "video": 0, "subtitle": 0}
    for item in info.streams:
        if item.kind == "audio":
            options += ["-map", f"0:{item.index}"]
            if container == "mp4" and item.codec not in _MP4_AUDIO:
                options += _aac(counts["audio"], item, log)
            counts["audio"] += 1
        elif item.kind == "video":
            options += ["-map", f"0:{item.index}"]
            if container == "mp4" and item.codec == "hevc":
                # The only spelling Apple and Windows players accept. A cover
                # picture is a video stream too, and cannot carry it.
                options += [f"-tag:v:{counts['video']}", "hvc1"]
            counts["video"] += 1
        elif item.kind == "subtitle":
            text = item.codec in _TEXT_SUBTITLES
            if container == "mp4" and not text:
                log(f"MP4 cannot hold the existing {item.codec} subtitles, so that track is left out.")
                continue
            position = counts["subtitle"]
            options += ["-map", f"0:{item.index}"]
            if container == "mp4" and item.codec != "mov_text":
                options += [f"-c:s:{position}", "mov_text"]
            elif container == "mkv" and item.codec == "mov_text":
                options += [f"-c:s:{position}", "srt"]
            if item.default:
                options += [f"-disposition:s:{position}", "-default"]
            counts["subtitle"] += 1
        elif item.kind == "attachment" and container == "mkv":
            options += ["-map", f"0:{item.index}"]
    return counts["subtitle"], options


def _aac(position: int, item: Stream, log: Log) -> list[str]:
    log(f"The {item.codec or 'audio'} sound is converted to AAC, which MP4 players can read.")
    rate = 96 * max(2, item.channels or 2)
    return [f"-c:a:{position}", "aac", f"-b:a:{position}", f"{rate}k"]


def _fractions(on_progress: Fraction | None, duration: float) -> Callable[[float], None] | None:
    if on_progress is None or duration <= 0:
        return None
    return lambda seconds: on_progress(min(1.0, seconds / duration))


def run_ffmpeg_mux_soft(
    video: str | Path,
    subtitle: str | Path,
    out_path: str | Path,
    container: str,
    lang: str | None = None,
    verbose: bool = False,
) -> Path:
    """Embed a single subtitle file. ``lang`` overrides what its name suggests."""

    track = SubtitleTrack.from_file(subtitle, lang)
    return mux(
        video,
        [track],
        out_path,
        container,
        on_log=print if verbose else None,
    )


def mux_soft(video: str | Path, subs: str | Path, out_path: str | Path) -> Path:
    return run_ffmpeg_mux_soft(video, subs, out_path, container=Path(out_path).suffix.lower().lstrip("."))


# -- in the picture --------------------------------------------------------

SOFTWARE_PRESETS = ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow")


@dataclass(frozen=True)
class Encoder:
    """A video encoder and the settings that suit it."""

    codec: str
    name: str
    #: Sensible quality on its own scale. Lower is better and larger.
    quality: int
    presets: tuple[str, ...] = ()
    preset: str = ""
    #: Name in a graphics card's model that says this encoder may exist.
    hardware: str = ""
    keeps_10bit: bool = False


ENCODERS: tuple[Encoder, ...] = (
    Encoder("libx264", "H.264 on the processor: plays everywhere", 18, SOFTWARE_PRESETS, "slow"),
    Encoder("h264_nvenc", "H.264 on the NVIDIA card: much faster", 19, hardware="nvidia"),
    Encoder("h264_amf", "H.264 on the AMD card: much faster", 18, hardware="amd"),
    Encoder("h264_qsv", "H.264 on Intel graphics: much faster", 19, hardware="intel"),
    Encoder("libx265", "HEVC on the processor: smaller, slower", 20, SOFTWARE_PRESETS, "medium", keeps_10bit=True),
    Encoder("hevc_nvenc", "HEVC on the NVIDIA card: smaller", 21, hardware="nvidia", keeps_10bit=True),
    Encoder("hevc_amf", "HEVC on the AMD card: smaller", 20, hardware="amd", keeps_10bit=True),
    Encoder("hevc_qsv", "HEVC on Intel graphics: smaller", 21, hardware="intel", keeps_10bit=True),
    Encoder(
        "libsvtav1", "AV1 on the processor: smallest", 26, tuple(str(n) for n in range(2, 13)), "6", keeps_10bit=True
    ),
    Encoder("av1_nvenc", "AV1 on the NVIDIA card: smallest", 27, hardware="nvidia", keeps_10bit=True),
    Encoder("av1_amf", "AV1 on the AMD card: smallest", 26, hardware="amd", keeps_10bit=True),
    Encoder("av1_qsv", "AV1 on Intel graphics: smallest", 27, hardware="intel", keeps_10bit=True),
)
_BY_CODEC = {item.codec: item for item in ENCODERS}


def encoder(codec: str) -> Encoder:
    """What is known about *codec*; any other ffmpeg encoder gets plain CRF settings."""

    return _BY_CODEC.get(codec) or Encoder(codec, codec, 18, SOFTWARE_PRESETS, "slow")


def available_encoders() -> list[Encoder]:
    """Encoders that work here. Hardware ones are tried, since a driver can promise and not deliver."""

    return list(_working_encoders(resolve_media_tool("ffmpeg")))


@lru_cache(maxsize=4)
def _working_encoders(ffmpeg: str) -> tuple[Encoder, ...]:
    try:
        listed = process.run([ffmpeg, "-hide_banner", "-encoders"], timeout=30).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return (ENCODERS[0],)
    present = [item for item in ENCODERS if item.codec in listed]

    def works(item: Encoder) -> bool:
        if not item.hardware:
            return True
        command = [ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-f", "lavfi", "-i"]
        command += ["color=black:size=640x360:rate=30", "-frames:v", "2", *encoder_arguments(item.codec, item.quality)]
        try:
            return process.run([*command, "-f", "null", "-"], timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        return tuple(item for item, good in zip(present, pool.map(works, present), strict=True) if good)


def encoder_arguments(codec: str, quality: int, preset: str = "", *, ten_bit: bool = False) -> list[str]:
    """ffmpeg options for constant quality with this encoder."""

    known = encoder(codec)
    ten_bit = ten_bit and known.keeps_10bit
    arguments = ["-c:v", codec]
    if codec.endswith("_nvenc"):
        arguments += ["-preset", "p6", "-tune", "hq", "-rc", "vbr", "-cq", str(quality), "-b:v", "0"]
    elif codec == "av1_amf":  # counts to 255 where the others stop at 63
        arguments += ["-usage", "transcoding", "-quality", "quality", "-rc", "cqp"]
        arguments += ["-qp_i", str(min(255, quality * 4)), "-qp_p", str(min(255, quality * 4))]
    elif codec.endswith("_amf"):
        arguments += ["-usage", "transcoding", "-quality", "quality", "-rc", "cqp"]
        arguments += ["-qp_i", str(quality), "-qp_p", str(quality)]
    elif codec.endswith("_qsv"):
        arguments += ["-preset", "slow", "-global_quality", str(quality)]
    else:
        arguments += ["-crf", str(quality)]
        if preset or known.preset:
            arguments += ["-preset", preset if preset in known.presets else known.preset]
    if known.hardware:
        arguments += ["-pix_fmt", "p010le" if ten_bit else "nv12"]
    else:
        arguments += ["-pix_fmt", "yuv420p10le" if ten_bit else "yuv420p"]
    if codec == "libx265" or codec.startswith("hevc_"):
        arguments += ["-tag:v", "hvc1"]
    return arguments


#: Overrides go to libass in the numbering of the older SSA format, where 8 is
#: not "top centre" but the left edge at half height.
_SSA_ALIGNMENT = {1: 1, 2: 2, 3: 3, 4: 9, 5: 10, 6: 11, 7: 5, 8: 6, 9: 7}


@dataclass(frozen=True)
class BurnStyle:
    """How burned-in text looks. Sizes are for a picture 1080 lines high and scale from there."""

    font: str = ""
    size: int = 60
    bold: bool = True
    italic: bool = False
    outline: float = 3
    shadow: float = 1
    margin: int = 54
    #: Numeric keypad position: 2 is bottom centre, 8 is top centre.
    alignment: int = 2
    #: ``&HAABBGGRR``, where AA counts transparency.
    color: str = "&H00FFFFFF"
    #: Colour of a box behind the text. Empty for none.
    box: str = ""

    def entries(self, script_height: float, font: str = "") -> dict[str, str]:
        """The same look in the units of a script with *script_height* lines."""

        scale = script_height / 1080
        entries = {
            "Fontsize": f"{max(1.0, self.size * scale):.1f}",
            "Bold": "-1" if self.bold else "0",
            "Italic": "-1" if self.italic else "0",
            "Outline": f"{self.outline * scale:.2f}",
            "Shadow": f"{self.shadow * scale:.2f}",
            "MarginV": str(round(self.margin * scale)),
            "Alignment": str(_SSA_ALIGNMENT.get(self.alignment, 2)),
            "PrimaryColour": self.color,
            "BorderStyle": "1",
        }
        if self.box:
            # Style 4 draws one box behind all lines; style 3 draws one per line,
            # and where those overlap a translucent box shows a darker stripe.
            entries.update(BorderStyle="4", BackColour=self.box, Shadow=f"{max(self.shadow, 8) * scale:.2f}")
        if self.font or font:
            entries["Fontname"] = self.font or font
        return entries


#: Height ffmpeg gives the script it makes out of an SRT or VTT file.
_CONVERTED_HEIGHT = 288.0


def _script_height(text: str) -> float:
    found = re.search(r"^PlayResY:\s*(\d+)", text, flags=re.MULTILINE | re.IGNORECASE)
    return float(found.group(1)) if found and int(found.group(1)) else _CONVERTED_HEIGHT


def _escape_filter_value(value: str) -> str:
    """Escape text for an option inside a filter: once for the option, once for the graph."""

    option = re.sub(r"([\\':])", r"\\\1", value)
    return re.sub(r"([\\'\[\],;])", r"\\\1", option)


def _subtitles_filter(name: str, style: dict[str, str], fonts_dir: Path | None) -> str:
    parts = [f"subtitles=filename={name}"]
    if fonts_dir:
        parts.append(f"fontsdir={_escape_filter_value(fonts_dir.absolute().as_posix())}")
    if style:
        # libass has no way to quote a comma, and no font has one in its name.
        joined = ",".join(f"{key}={str(value).replace(',', ' ')}" for key, value in style.items())
        parts.append(f"force_style={_escape_filter_value(joined)}")
    return ":".join(parts)


def _style_for(subtitle: Path, text: str, style: BurnStyle | None, raw: dict[str, str] | None) -> dict[str, str]:
    """Style overrides for one file. A styled ASS file is left alone unless a look was asked for."""

    styled = subtitle.suffix.lower() in (".ass", ".ssa")
    entries: dict[str, str] = {}
    if style or not styled:
        language = "ja" if any("\u3041" <= ch <= "\u30fa" for ch in text[:4000]) else "en"
        height = _script_height(text) if styled else _CONVERTED_HEIGHT
        entries = (style or BurnStyle()).entries(height, font="" if styled else font_for(language))
    return {**entries, **(raw or {})}


def run_ffmpeg_burn(
    video: str | Path,
    subtitle: str | Path,
    out_path: str | Path,
    codec: str = "libx264",
    crf: int | None = None,
    preset: str = "",
    font: str | None = None,
    styles: dict[str, str] | None = None,
    fonts_dir: Path | None = None,
    *,
    style: BurnStyle | None = None,
    on_progress: Fraction | None = None,
    on_log: Log | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> Path:
    """Draw the subtitles into the picture.

    ``style`` is a complete look; ``styles`` are raw ASS style fields that win
    over it. Without either, an ASS file keeps its own look and anything else
    gets a readable one.
    """

    video, subtitle, out_path = Path(video).absolute(), Path(subtitle).absolute(), Path(out_path).absolute()
    log = on_log or (lambda _line: None)
    info = probe(video)
    if info.streams and not info.video:
        raise ValueError(f"{video.name} has no picture to draw subtitles on.")
    known = encoder(codec)
    if info.is_hdr and not known.keeps_10bit:
        log("This video is HDR, which H.264 cannot keep. Choose HEVC or AV1 to keep its colours right.")
    raw = {**({"Fontname": font} if font else {}), **(styles or {})}
    container = out_path.suffix.lower().lstrip(".")

    with _finished_file(out_path, [video, subtitle], log) as output, _prepared([subtitle]) as (folder, names):
        look = _style_for(subtitle, _read_text(subtitle), style, raw)
        command = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", str(video)]
        command += ["-map", f"0:{info.video.index}" if info.video else "0:v:0"]
        audio = info.of("audio")
        if audio:
            command += ["-c:a", "copy"]
            for position, item in enumerate(audio):
                command += ["-map", f"0:{item.index}"]
                if container == "mp4" and item.codec not in _MP4_AUDIO:
                    command += _aac(position, item, log)
        elif not info.streams:
            command += ["-map", "0:a?", "-c:a", "copy"]
        command += ["-vf", _subtitles_filter(names[0], look, fonts_dir)]
        command += encoder_arguments(codec, known.quality if crf is None else crf, preset, ten_bit=info.is_10bit)
        if container == "mp4":
            command += ["-movflags", "+faststart"]
        run_command(
            [*command, str(output.partial)],
            "ffmpeg burn",
            on_seconds=_fractions(on_progress, info.duration),
            is_cancelled=is_cancelled,
            cwd=folder,
        )
    return output.path


def burn_subs(
    video: str | Path,
    subs: str | Path,
    out_path: str | Path,
    codec: str = "libx264",
    crf: int | None = None,
    font: str | None = None,
    styles: dict[str, str] | None = None,
    fonts_dir: Path | None = None,
) -> Path:
    return run_ffmpeg_burn(video, subs, out_path, codec, crf, font=font, styles=styles, fonts_dir=fonts_dir)


def preview(
    video: str | Path, subtitle: str | Path, out_path: str | Path, *, style: BurnStyle | None = None
) -> Path:
    """Draw one subtitle onto the frame it belongs to, to judge the look before a long encode."""

    video, subtitle, out_path = Path(video).absolute(), Path(subtitle).absolute(), Path(out_path).absolute()
    text = _read_text(subtitle)
    with _prepared([subtitle]) as (folder, names):
        look = _style_for(subtitle, text, style, None)
        run_command(
            [
                *("ffmpeg", "-hide_banner", "-nostdin", "-y", "-ss", f"{_busiest_moment(text):.3f}", "-copyts"),
                *("-i", str(video), "-an", "-sn", "-vf", _subtitles_filter(names[0], look, None)),
                *("-frames:v", "1", "-update", "1", str(out_path)),
            ],
            "ffmpeg preview",
            cwd=folder,
        )
    if not out_path.is_file():
        raise RuntimeError("The video has no picture at the time of that subtitle. Do the two belong together?")
    return out_path


_CUE_TIMES = re.compile(r"(\d+):(\d\d):(\d\d)[.,](\d+)\D+?(\d+):(\d\d):(\d\d)[.,](\d+)")


def _busiest_moment(text: str) -> float:
    """Middle of the subtitle with the most text among the first ones, the hardest to fit."""

    best, moment = -1, 0.0
    matches = list(_CUE_TIMES.finditer(text))[:60]
    for position, found in enumerate(matches):
        end = matches[position + 1].start() if position + 1 < len(matches) else len(text)
        size = len(text[found.end() : end])
        if size > best:
            parts = found.groups()
            begin, finish = (
                int(h) * 3600 + int(m) * 60 + int(s) + float(f"0.{f}") for h, m, s, f in (parts[:4], parts[4:])
            )
            best, moment = size, (begin + finish) / 2
    return moment


def ffmpeg_version() -> str:
    """Return the ffmpeg version string or raise a helpful error."""

    try:
        result = process.run([resolve_media_tool("ffmpeg"), "-version"], timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("ffmpeg was not found") from exc
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg -version failed with exit code {result.returncode}")
    return result.stdout.splitlines()[0] if result.stdout else "ffmpeg version (unknown)"
