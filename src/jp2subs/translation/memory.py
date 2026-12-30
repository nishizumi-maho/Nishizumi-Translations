"""Every line that was translated so far, so that none is sent, or paid for, twice.

``master.json`` only ever holds finished translations. This keeps the rest: what
arrived before a service gave up, what another translator made of the same
lines, and lines that are cut in another place today and may be back tomorrow.
"""
from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from math import inf
from pathlib import Path

from .. import io
from ..models import Segment

#: Kept for each language, one per translator and set of names. The oldest goes first.
_MOST_TRACKS = 5
#: Seconds. The same words at about the same time are the same line.
_SAME_LINE = 0.5


class Track:
    """The lines of one language as one translator made them, with the same names."""

    def __init__(self, rows: Iterable[Sequence] = ()):
        #: What is said, to every moment it is said at with its translation there.
        self._lines: dict[str, list[tuple[float, str]]] = {}
        self.changed = False
        for start, japanese, text in rows:
            self._lines.setdefault(str(japanese), []).append((float(start), str(text)))

    def find(self, segment: Segment) -> str | None:
        """The translation of a line: empty when there was none to be had, ``None`` when nobody has asked yet."""

        said = self._lines.get(_words(segment), ())
        start, text = min(said, key=lambda one: abs(one[0] - segment.start), default=(inf, None))
        return text if abs(start - segment.start) <= _SAME_LINE else None

    def add(self, segment: Segment, text: str) -> None:
        said = self._lines.setdefault(_words(segment), [])
        said[:] = [one for one in said if one[0] != segment.start] + [(segment.start, text)]
        self.changed = True

    def clear(self) -> None:
        self._lines.clear()
        self.changed = True

    def rows(self) -> list[tuple[float, str, str]]:
        return sorted((start, japanese, text) for japanese, said in self._lines.items() for start, text in said)


def _words(segment: Segment) -> str:
    return "".join(segment.ja_raw.split())


class Memory:
    """The tracks of one video, in a file next to its subtitles. Without a *path* they are forgotten afterwards."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self._tracks: dict[str, dict[str, Track]] = {}
        self._current: dict[str, Track] = {}
        if path:
            self._load(path)

    def _load(self, path: Path) -> None:
        # A file that is there but cannot be opened right now is an error: going
        # on without it would pay for everything again, and then replace it.
        try:
            data = json.loads(path.read_bytes())
            self._tracks = {
                code: {mark: Track(rows) for mark, rows in tracks.items()} for code, tracks in data.items()
            }
        except FileNotFoundError:
            pass
        except (ValueError, TypeError, AttributeError):
            self._tracks = {}  # damaged

    def track(self, code: str, mark: str) -> Track:
        """The lines in a language that were made in the way *mark* stands for."""

        tracks = self._tracks.setdefault(code, {})
        tracks[mark] = self._current[code] = tracks.pop(mark, None) or Track()  # last, as the latest one
        return tracks[mark]

    def count(self, code: str, segments: Iterable[Segment]) -> int:
        """How many of these lines the track used last has."""

        track = self._current.get(code) or Track()
        return sum(track.find(segment) is not None for segment in segments)

    def save(self) -> None:
        if not self.path or not any(track.changed for tracks in self._tracks.values() for track in tracks.values()):
            return
        data = {}
        for code, tracks in self._tracks.items():
            # A translator that never answered has nothing to keep, and takes no place away.
            filled = [(mark, rows) for mark, track in tracks.items() if (rows := track.rows())]
            data[code] = dict(filled[-_MOST_TRACKS:])
        io.write_json(data, self.path)
        for tracks in self._tracks.values():
            for track in tracks.values():
                track.changed = False
