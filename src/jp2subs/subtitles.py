"""Writing subtitle files: SRT, WebVTT and ASS.

Each format is written from the cues themselves rather than by editing another
format's text, because each has its own rules about times and special
characters. Text is laid out by :mod:`jp2subs.linebreak`, which never drops any.
"""
from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .io import replace_output
from .linebreak import Limits, limits_for, wrap
from .models import MasterDocument, Segment

FORMATS = ("srt", "vtt", "ass")

#: Reference picture size for ASS files made without a video at hand.
DEFAULT_SIZE = (1920, 1080)


@dataclass(frozen=True)
class Cue:
    """One subtitle as it appears on screen. Times are whole milliseconds."""

    start: int
    end: int
    #: Language code and laid-out lines, from top to bottom.
    blocks: tuple[tuple[str, tuple[str, ...]], ...]

    @property
    def lines(self) -> list[str]:
        return [line for _lang, lines in self.blocks for line in lines]


# -- cues ------------------------------------------------------------------


def make_cues(
    segments: Iterable[Segment],
    lang: str,
    secondary: str | None = None,
    *,
    ja_limits: Limits | None = None,
) -> list[Cue]:
    """Lay the text of every segment out, leaving out the ones with nothing to show.

    ``secondary`` goes above ``lang``: a translation reads first, with the
    Japanese underneath for whoever is learning.
    """

    order = [secondary, lang] if secondary else [lang]
    out: list[Cue] = []
    for segment in segments:
        blocks = []
        for code in order:
            limits = ja_limits if code == "ja" and ja_limits else limits_for(code)
            lines = tuple(wrap(clean_text(segment.text(code)), code, limits))
            if lines:
                blocks.append((code, lines))
        if blocks:
            start = max(0, round(segment.start * 1000))
            out.append(Cue(start, max(start + 1, round(segment.end * 1000)), tuple(blocks)))
    return sorted(out, key=lambda cue: cue.start)


def clean_text(text: str) -> str:
    """Drop control characters and empty lines, which end a cue early in SRT and VTT."""

    lines = []
    for raw in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = "".join(" " if ch == "\t" else ch for ch in raw if ch == "\t" or not _is_control(ch)).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _is_control(ch: str) -> bool:
    return ch == "\ufeff" or unicodedata.category(ch) == "Cc"


# -- times -----------------------------------------------------------------


def _split(milliseconds: int) -> tuple[int, int, int, int]:
    seconds, millis = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return hours, minutes, seconds, millis


def srt_time(milliseconds: int) -> str:
    hours, minutes, seconds, millis = _split(milliseconds)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def vtt_time(milliseconds: int) -> str:
    return srt_time(milliseconds).replace(",", ".")


def ass_time(milliseconds: int) -> str:
    """``H:MM:SS.cc``. ASS has hundredths, and a third digit is read as part of the seconds."""

    hours, minutes, seconds, millis = _split(round(milliseconds / 10) * 10)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{millis // 10:02d}"


# -- SRT and VTT -----------------------------------------------------------


def render_srt(
    segments: Iterable[Segment], lang: str, secondary: str | None = None, *, ja_limits: Limits | None = None
) -> str:
    parts = [
        f"{number}\n{srt_time(cue.start)} --> {srt_time(cue.end)}\n" + "\n".join(cue.lines) + "\n"
        for number, cue in enumerate(make_cues(segments, lang, secondary, ja_limits=ja_limits), start=1)
    ]
    return "\n".join(parts)


def render_vtt(
    segments: Iterable[Segment], lang: str, secondary: str | None = None, *, ja_limits: Limits | None = None
) -> str:
    parts = ["WEBVTT\n"]
    for number, cue in enumerate(make_cues(segments, lang, secondary, ja_limits=ja_limits), start=1):
        text = "\n".join(_escape_vtt(line) for line in cue.lines)
        parts.append(f"{number}\n{vtt_time(cue.start)} --> {vtt_time(cue.end)}\n{text}\n")
    return "\n".join(parts)


def _escape_vtt(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# -- ASS -------------------------------------------------------------------

#: Fonts every current Windows has, by language. Players on other systems pick
#: their own substitute.
_FONTS = {
    "ja": "Yu Gothic UI",
    "zh": "Microsoft YaHei",
    "zh-Hans": "Microsoft YaHei",
    "zh-Hant": "Microsoft JhengHei",
    "ko": "Malgun Gothic",
    "th": "Leelawadee UI",
    "hi": "Nirmala UI",
}
_DEFAULT_FONT = "Arial"

#: Windows charset numbers; the two right-to-left ones also set the direction.
_ENCODINGS = {"ar": 178, "he": 177}

_ASS_HEADER = """\
[Script Info]
; Made with Nishizumi Translations
ScriptType: v4.00+
WrapStyle: 0
ScaledBorderAndShadow: yes
PlayResX: {width}
PlayResY: {height}
LayoutResX: {width}
LayoutResY: {height}
YCbCr Matrix: {matrix}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, \
Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, \
MarginV, Encoding
{styles}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
{events}
"""


def font_for(lang: str) -> str:
    """A font that has the characters *lang* needs."""

    return _FONTS.get(lang) or _FONTS.get(lang.split("-", 1)[0]) or _DEFAULT_FONT


def _ass_style(name: str, lang: str, size: tuple[int, int], scale: float) -> str:
    width, height = size
    # Tied to the height, but never so large that a full line leaves a narrow picture.
    points = max(12, round(min(height / 18, width / 23) * scale))
    outline = max(1.0, round(points / 20, 1))
    margin_x, margin_y = round(width * 0.04), round(height * 0.05)
    return (
        f"Style: {name},{font_for(lang)},{points},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,"
        f"100,100,0,0,1,{outline:g},{outline / 3:.1f},2,{margin_x},{margin_x},{margin_y},{_ENCODINGS.get(lang, 1)}"
    )


def render_ass(
    segments: Iterable[Segment],
    lang: str,
    secondary: str | None = None,
    *,
    ja_limits: Limits | None = None,
    size: tuple[int, int] | None = None,
) -> str:
    """``size`` is the picture the subtitles are for, so they keep their proportions on it."""

    width, height = size or DEFAULT_SIZE
    main = secondary or lang
    styles = [_ass_style("Default", main, (width, height), 1.0)]
    if secondary:
        styles.append(_ass_style("Below", lang, (width, height), 0.75))

    events = []
    for cue in make_cues(segments, lang, secondary, ja_limits=ja_limits):
        text = ""
        for code, lines in cue.blocks:
            joined = "\\N".join(_escape_ass(line) for line in lines)
            if code != main:
                joined = "{\\rBelow}" + joined
            text = f"{text}\\N{joined}" if text else joined
        events.append(f"Dialogue: 0,{ass_time(cue.start)},{ass_time(max(cue.end, cue.start + 10))},Default,,0,0,0,,{text}")
    return _ASS_HEADER.format(
        width=width,
        height=height,
        matrix="TV.709" if height >= 720 else "TV.601",
        styles="\n".join(styles),
        events="\n".join(events),
    )


def _escape_ass(text: str) -> str:
    """Swap the three characters ASS treats as commands for ones that only look like them."""

    return text.replace("\\", "＼").replace("{", "｛").replace("}", "｝")


# -- files -----------------------------------------------------------------


def encode(
    doc: MasterDocument,
    fmt: str,
    lang: str,
    secondary: str | None = None,
    *,
    size: tuple[int, int] | None = None,
) -> bytes:
    """One track as the contents of a file. ``size`` is the video's picture size, used by ASS only."""

    fmt = fmt.lower().lstrip(".")
    ja_limits = _japanese_limits(doc)
    if fmt == "srt":
        content = render_srt(doc.segments, lang, secondary, ja_limits=ja_limits)
    elif fmt == "vtt":
        content = render_vtt(doc.segments, lang, secondary, ja_limits=ja_limits)
    elif fmt == "ass":
        content = render_ass(doc.segments, lang, secondary, ja_limits=ja_limits, size=size)
    else:
        raise ValueError(f"Unsupported subtitle format: {fmt}")
    # SRT and ASS come from Windows, and some players still insist on its line
    # ends. The byte order mark is how older ASS renderers recognise UTF-8.
    if fmt != "vtt":
        content = content.replace("\n", "\r\n")
    return content.encode("utf-8-sig" if fmt == "ass" else "utf-8")


def write_subtitles(
    doc: MasterDocument,
    path: str | Path,
    fmt: str,
    lang: str,
    secondary: str | None = None,
    *,
    size: tuple[int, int] | None = None,
) -> Path:
    """Write one track, over whatever has that name."""

    path = Path(path)
    data = encode(doc, fmt, lang, secondary, size=size)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def update_subtitles(
    doc: MasterDocument,
    path: str | Path,
    fmt: str,
    lang: str,
    secondary: str | None = None,
    *,
    size: tuple[int, int] | None = None,
) -> Path | None:
    """Write one track over the one of an earlier run.

    Returns where that one is kept when somebody had changed it.
    """

    return replace_output(path, encode(doc, fmt, lang, secondary, size=size), doc.meta.written)


def _japanese_limits(doc: MasterDocument) -> Limits | None:
    """The line length the subtitles were cut for, so the export matches it."""

    settings = doc.meta.settings
    try:
        return limits_for("ja", line=float(settings["line"]), lines=int(settings["lines"]))
    except (KeyError, TypeError, ValueError):
        return None
