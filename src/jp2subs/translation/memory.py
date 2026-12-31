"""Every line that was translated so far, so that none is sent, or paid for, twice.

``master.json`` only ever holds finished translations. This keeps the rest: what
arrived before a service gave up, what another translator made of the same
lines, and lines that are cut in another place today and may be back tomorrow.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from math import inf
from pathlib import Path

from .. import io
from ..errtext import message_text
from ..models import MasterDocument, Segment
from .base import bare

#: Kept for each language, one per translator and set of names. The oldest goes first.
_MOST_TRACKS = 5
#: The track of what somebody corrected in master.json. It is better than any other.
_BY_HAND = "by hand"
#: Seconds. The same words at about the same time are the same line.
_SAME_LINE = 0.5


class Track:
    """The lines of one language as one translator made them, with the same names."""

    def __init__(self, rows: Iterable[Sequence] = ()):
        #: What is said, to every moment it is said at with its translation there.
        self._lines: dict[str, list[tuple[float, str]]] = {}
        #: Begun anew, so what the file has of it is not wanted any more.
        self.anew = False
        for start, japanese, text in rows:
            self._lines.setdefault(str(japanese), []).append((float(start), str(text)))

    def find(self, segment: Segment) -> str | None:
        """The translation of a line: empty when there was none to be had, ``None`` when nobody has asked yet."""

        said = self._lines.get(bare(segment.ja_raw), ())
        start, text = min(said, key=lambda one: abs(one[0] - segment.start), default=(inf, None))
        return text if abs(start - segment.start) <= _SAME_LINE else None

    def around(self, moment: float) -> set[str]:
        """Every translation of something said at about that moment, whatever the words."""

        return {text for said in self._lines.values() for start, text in said if abs(start - moment) <= _SAME_LINE}

    def add(self, segment: Segment, text: str) -> None:
        said = self._lines.setdefault(bare(segment.ja_raw), [])
        said[:] = [one for one in said if one[0] != segment.start] + [(segment.start, text)]

    def join(self, other: Track) -> None:
        """Take over the lines that are only in *other*."""

        for japanese, theirs in other._lines.items():
            said = self._lines.setdefault(japanese, [])
            known = {start for start, _text in said}
            said += [one for one in theirs if one[0] not in known]

    def clear(self) -> None:
        self._lines.clear()
        self.anew = True

    def rows(self) -> list[tuple[float, str, str]]:
        return sorted((start, japanese, text) for japanese, said in self._lines.items() for start, text in said)


Tracks = dict[str, dict[str, Track]]


class Memory:
    """The tracks of one video, in a file next to its subtitles. Without a *path* they are forgotten afterwards."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self._tracks: Tracks = _read(path) if path else {}
        #: What was opened here, by language and mark, the latest last.
        self._opened: dict[tuple[str, str], None] = {}
        self._current: dict[str, str] = {}
        self._complaint = ""

    def _open(self, code: str, mark: str) -> Track:
        self._opened.pop((code, mark), None)
        self._opened[code, mark] = None
        return self._tracks.setdefault(code, {}).setdefault(mark, Track())

    def track(self, code: str, mark: str, *, again: bool = False) -> Track:
        """The lines in a language that were made in the way *mark* stands for, or an empty track to start *again*."""

        self._current[code] = mark
        track = self._open(code, mark)
        if again:
            for one in (track, self._open(code, _BY_HAND)):
                one.clear()
        return track

    def known(self, code: str, segments: Iterable[Segment]) -> list[str | None]:
        """What there is for these lines: as somebody corrected them, or else in the track opened last."""

        tracks = self._tracks.get(code, {})
        made, by_hand = (tracks.get(mark) or Track() for mark in (self._current.get(code, ""), _BY_HAND))
        return [text if (text := by_hand.find(one)) is not None else made.find(one) for one in segments]

    def count(self, code: str, segments: Iterable[Segment]) -> int:
        """How many of these lines are done. None as long as no track was opened for them."""

        return sum(text is not None for text in self.known(code, segments)) if code in self._current else 0

    def learn(self, doc: MasterDocument) -> None:
        """Take over what somebody corrected in a document by hand.

        Its finished translations came from here, and it says from which track.
        So a text that is not in there was put there by a person.
        """

        for code, mark in doc.meta.translated.items():
            made = self._tracks.get(code, {}).get(mark)
            if made is None:  # the file was lost, but the document has it all
                made = self._open(code, mark)
                for segment in doc.segments:
                    if segment.translations.get(code):
                        made.add(segment, segment.translations[code])
                continue
            by_hand = self._tracks.get(code, {}).get(_BY_HAND) or Track()
            for segment in doc.segments:
                text = segment.translations.get(code, "")
                known = by_hand.find(segment)
                known = made.find(segment) if known is None else known
                # With other words than before, the text can still be that of the old ones.
                corrected = text != known if known is not None else text and text not in made.around(segment.start)
                if corrected:
                    self._open(code, _BY_HAND).add(segment, text)

    def save(self) -> None:
        """Write down what is new.

        The file is read again first: another window or a terminal may be at the
        same video, and what one of them has done is not to be paid for again.
        """

        if not self.path or not self._opened:
            return
        tracks = _read(self.path)
        before = json.dumps(_kept(tracks))
        for code, mark in self._opened:
            ours = self._tracks[code][mark]
            theirs = tracks.setdefault(code, {}).pop(mark, None)
            if theirs and not ours.anew:
                ours.join(theirs)
            tracks[code][mark] = ours
        after = _kept(tracks)
        if json.dumps(after) != before:
            io.write_json(after, self.path)
        for code, mark in self._opened:
            self._tracks[code][mark].anew = False

    def keep(self, log: Callable[[str], None]) -> bool:
        """Save, or say why that does not work. It is no reason to lose the subtitles as well."""

        try:
            self.save()
        except OSError as exc:
            complaint = f"{io.TRANSLATIONS_NAME} could not be saved: {message_text(exc)}"
            if complaint != self._complaint:  # this is tried every few seconds
                log(complaint)
            self._complaint = complaint
            return False
        self._complaint = ""
        return True


def _read(path: Path) -> Tracks:
    """What is in the file. One that is there but cannot be opened right now is an error.

    Going on without it would pay for everything again, and then replace it.
    """

    try:
        data = json.loads(path.read_bytes())
        return {code: {mark: Track(rows) for mark, rows in tracks.items()} for code, tracks in data.items()}
    except FileNotFoundError:
        return {}
    except (ValueError, TypeError, AttributeError):
        return {}  # damaged


def _kept(tracks: Tracks) -> dict[str, dict[str, list]]:
    """What goes into the file: the latest few tracks that have something in them, and what was done by hand."""

    data = {}
    for code, marks in tracks.items():
        filled = {mark: rows for mark, track in marks.items() if (rows := track.rows())}
        made = [mark for mark in filled if mark != _BY_HAND][-_MOST_TRACKS:]
        if filled:
            data[code] = {mark: filled[mark] for mark in (*made, _BY_HAND) if mark in filled}
    return data
