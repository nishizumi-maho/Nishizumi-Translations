"""Where somebody is speaking, and how to leave out where nobody is.

Whisper invents text over silence and music; its favourite in Japanese is
"ご視聴ありがとうございました". Cutting long silences out before recognition stops
most of it. whisper.cpp can do that by itself, but it also removes the short
pauses between sentences, which glued lines together and raised the error rate
in our tests. So the voice detector runs separately here, only long gaps are
cut, and the times are mapped back afterwards.

The detector is asked twice. A *sure* answer places the start of a line to
within a tenth of a second. A *faint* one, with the sensitivity turned up,
decides what may be skipped: a shout over music is barely a voice to the
detector, and losing a line is worse than listening to some music.
"""
from __future__ import annotations

import wave
from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cached_property
from itertools import pairwise
from math import inf
from pathlib import Path

from ..models import Word

Region = tuple[float, float]

#: Detector thresholds for the two passes.
SURE = 0.4
FAINT = 0.1

#: A silent gap longer than this is left out, in seconds, keeping PADDING of it.
MIN_GAP = 2.0
PADDING = 0.4
#: Gaps with music or effects in them have to be much longer to be left out.
MIN_NOISY_GAP = 10.0
NOISY_PADDING = 2.0


class SpeechMap:
    """Voice activity over a recording, answering simple questions about it."""

    def __init__(self, sure: Sequence[Region], duration: float, faint: Sequence[Region] | None = None):
        self.duration = duration
        self.sure = _clip(sure, duration)
        self.faint = _clip(faint, duration) if faint is not None else self.sure
        self._starts = [a for a, _ in self.sure]
        self._faint_starts = [a for a, _ in self.faint]

    def __bool__(self) -> bool:
        return bool(self.faint)

    def coverage(self, start: float, end: float) -> float:
        """Share of the span, 0..1, in which there may be a voice."""

        if end <= start:
            return 0.0
        spoken = sum(max(0.0, min(end, b) - max(start, a)) for a, b in self.faint)
        return min(1.0, spoken / (end - start))

    def last_silence_end(self, start: float, end: float) -> float | None:
        """Moment speech resumes for the last time inside the span, if it pauses there."""

        index = bisect_right(self._starts, end) - 1
        while index >= 0:
            resumed = self._starts[index]
            if resumed <= start:
                return None
            if resumed < end:
                return resumed
            index -= 1
        return None

    def begins_between(self, start: float, end: float) -> bool:
        """Whether any voice, however faint, begins inside the span."""

        return any(
            bisect_right(starts, start) < bisect_left(starts, end) for starts in (self._starts, self._faint_starts)
        )

    def next_voice(self, moment: float) -> float:
        """When a voice begins next, or the moment itself when none does."""

        index = bisect_left(self._faint_starts, moment)
        return self._faint_starts[index] if index < len(self._faint_starts) else moment

    def region_at(self, moment: float, slack: float = 0.0) -> Region | None:
        for a, b in self.sure:
            if a - slack <= moment <= b + slack:
                return a, b
        return None

    def bounds(self, start: float, end: float) -> Region:
        """First and last moment of voice inside a span, or the span itself."""

        inside = [(max(a, start), min(b, end)) for a, b, _sure in self._voices if b > start and a < end]
        return (inside[0][0], inside[-1][1]) if inside else (start, end)

    def chunks(self, level: Loudness | None = None) -> list[Region]:
        """What the model should hear: everything but long stretches without a voice."""

        if not self.faint:
            return []
        out: list[Region] = []
        start = 0.0
        # The recording's own beginning and end count as gaps too.
        edges = [(0.0, self.faint[0][0])]
        edges += [(b, a) for (_, b), (a, _) in zip(self.faint, self.faint[1:], strict=False)]
        edges.append((self.faint[-1][1], self.duration))
        for gap_start, gap_end in edges:
            noisy = level is not None and level.audible(gap_start, gap_end)
            shortest = MIN_NOISY_GAP if noisy else MIN_GAP
            padding = NOISY_PADDING if noisy else PADDING
            if gap_end - gap_start < max(shortest, 2 * padding):
                continue
            opening, closing = gap_start <= 0.0, gap_end >= self.duration
            if not opening:
                out.append((start, gap_start + padding))
            start = gap_end if closing else gap_end - padding
        if start < self.duration:
            out.append((start, self.duration))
        return out

    @cached_property
    def _voices(self) -> list[tuple[float, float, bool]]:
        """Start, end and whether it is a sure one. Faint ones count when no sure one is near, such as a whisper."""

        extra = [
            (a, b, False) for a, b in self.faint
            if b - a >= 0.3 and not any(start < b and end > a for start, end in self.sure)
        ]  # fmt: skip
        return sorted([*((a, b, True) for a, b in self.sure), *extra])

    def clips(self, longest: float = 15.0) -> list[Region]:
        """Phrase-sized pieces for models that only behave on short audio.

        A piece never holds both kinds of voice. Its text would seem to begin
        with the faint sound in front of it, a second or more too early.
        """

        phrases: list[tuple[float, float, bool]] = []
        for start, end, sure in self._voices:
            if phrases and phrases[-1][2] == sure and start - phrases[-1][1] < 0.35:
                start = phrases.pop()[0]
            phrases.append((start, end, sure))
        out: list[Region] = []
        for index, (start, end, _sure) in enumerate(phrases):
            before = phrases[index - 1][1] if index else -inf
            after = phrases[index + 1][0] if index + 1 < len(phrases) else inf
            # Some air around it, but never more than half the way to its neighbour.
            first = max(0.0, start - 0.15, (before + start) / 2)
            last = min(self.duration, end + 0.15, (end + after) / 2)
            out += self._in_pieces(first, last, longest)
        return out

    def _in_pieces(self, start: float, end: float, longest: float) -> list[Region]:
        """Cut at the pause nearest the middle, or in the middle, until every piece is short enough."""

        if end - start <= longest:
            return [(start, end)]
        middle = (start + end) / 2
        pauses = [(one[1] + other[0]) / 2 for one, other in pairwise(self._voices)]
        cut = min((p for p in pauses if start + 1 < p < end - 1), key=lambda p: abs(p - middle), default=middle)
        return [*self._in_pieces(start, cut, longest), *self._in_pieces(cut, end, longest)]


def _clip(regions: Sequence[Region], duration: float) -> list[Region]:
    return sorted((max(0.0, a), min(b, duration)) for a, b in regions if min(b, duration) > max(0.0, a))


class Loudness:
    """Coarse level of a recording, enough to tell silence from sound."""

    STEP = 0.1
    #: Mean level of a 16-bit block that counts as sound: about -50 dBFS.
    THRESHOLD = 100

    def __init__(self, path: Path):
        self.blocks: list[float] = []
        with wave.open(str(path), "rb") as handle:
            size = int(handle.getframerate() * self.STEP) * handle.getnchannels()
            while data := handle.readframes(size * 600 // handle.getnchannels()):
                samples = array("h")
                samples.frombytes(data[: len(data) // 2 * 2])
                for first in range(0, len(samples), size):
                    # Every 25th sample is plenty for an average.
                    block = samples[first : first + size : 25]
                    self.blocks.append(sum(map(abs, block)) / max(1, len(block)))

    def audible(self, start: float, end: float) -> bool:
        """Whether there is sound during a fair part of the span."""

        blocks = self.blocks[int(start / self.STEP) : max(int(start / self.STEP) + 1, int(end / self.STEP))]
        if not blocks:
            return False
        return sum(level > self.THRESHOLD for level in blocks) > len(blocks) * 0.2


@dataclass
class TimeMap:
    """Turns a time in the shortened audio into the time in the original."""

    #: Start in the shortened audio, start in the original, length.
    pieces: list[tuple[float, float, float]]
    #: The silence each piece still begins with. PADDING where nobody says.
    leads: Sequence[float] = ()

    def __post_init__(self) -> None:
        self._starts = [piece[0] for piece in self.pieces]

    def original(self, moment: float, *, ending: bool = False) -> float:
        """Map one time. ``ending`` keeps a word's end on its own side of a cut."""

        if not self.pieces:
            return moment
        index = max(0, bisect_right(self._starts, moment) - 1)
        if ending and index > 0 and moment <= self._starts[index] + 1e-6:
            index -= 1
        return self._within(index, moment)

    def span(self, start: float, end: float) -> Region:
        """Map a word whose two ends are both only roughly right.

        Both go to one side of a cut. Mapped one by one, a word next to a cut
        would last as long as what was cut. A word begins where the one before
        it ended, however long the pause, so its end is what tells: one that
        gets well into the silence before the next voice belongs to that voice.
        """

        if not self.pieces:
            return start, end
        first, last = (max(0, bisect_right(self._starts, moment) - 1) for moment in (start, end))
        lead = self.leads[last] if self.leads else PADDING
        if last > first and end - self._starts[last] <= lead / 2:
            last -= 1
        return self._within(last, start), self._within(last, end)

    def _within(self, index: int, moment: float) -> float:
        short, real, length = self.pieces[index]
        return real + min(max(moment - short, 0.0), length)


#: No character is held longer than this without a detected pause explaining it.
_LONGEST_CHAR = 0.45


def tidy_starts(words: list[Word], speech: SpeechMap | None) -> None:
    """Move word starts out of silence, in place.

    Whisper lets a word begin where the one before it ended, so the first word
    after a pause swallows the pause, and one next to a stretch that was left
    out swallows all of that.
    """

    for word in words:
        if speech:
            resumed = speech.last_silence_end(word.start, word.end)
            if resumed is not None:
                word.start = resumed
        longest = _LONGEST_CHAR * max(1, len(word.text.strip()))
        if word.end - word.start > longest:
            word.start = word.end - longest
    first = words[0]
    if speech:
        # The attention peak trails the voice a little; the detector does not.
        region = speech.region_at(first.end, slack=0.05)
        if region and 0 < first.start - region[0] <= 0.35:
            first.start = region[0]


def wav_duration(path: str | Path) -> float:
    with wave.open(str(path), "rb") as handle:
        return handle.getnframes() / handle.getframerate()


def condense(source: Path, target: Path, chunks: Sequence[Region], speech: SpeechMap | None = None) -> TimeMap:
    """Write only *chunks* of a WAV to *target* and return how to map times back."""

    pieces: list[tuple[float, float, float]] = []
    leads: list[float] = []
    with wave.open(str(source), "rb") as reader, wave.open(str(target), "wb") as writer:
        writer.setparams(reader.getparams())
        rate = reader.getframerate()
        frame = reader.getsampwidth() * reader.getnchannels()
        position = 0
        for start, end in chunks:
            first = int(start * rate)
            count = min(int(end * rate), reader.getnframes()) - first
            if count <= 0:
                continue
            reader.setpos(first)
            pieces.append((position / rate, first / rate, count / rate))
            leads.append(speech.next_voice(start) - start if speech else PADDING)
            remaining = count
            while remaining > 0:
                block = reader.readframes(min(remaining, rate * 60))
                if not block:
                    break
                writer.writeframes(block)
                remaining -= len(block) // frame
            position += count
    return TimeMap(pieces, leads)
