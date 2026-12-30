"""Data models for the jp2subs pipeline.

Two documents exist. A :class:`Transcript` is what the recogniser heard, with
the finest timing it could give. A :class:`MasterDocument` is what goes on
screen: one :class:`Segment` per subtitle, carrying its romaji and translations.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# -- what was heard --------------------------------------------------------


@dataclass(slots=True)
class Word:
    """The smallest piece of text the recogniser timed: a word or a token."""

    text: str
    start: float
    end: float
    p: float = 1.0


@dataclass(slots=True)
class RawSegment:
    """One stretch of speech as the recogniser returned it."""

    start: float
    end: float
    text: str
    words: list[Word] = field(default_factory=list)
    #: Chance that nobody was speaking, when the engine reports it.
    no_speech: float | None = None

    @property
    def confidence(self) -> float | None:
        """Mean word probability, or ``None`` when words were not timed."""

        if not self.words:
            return None
        return sum(word.p for word in self.words) / len(self.words)


def _pairs(regions: list[tuple[float, float]] | None) -> list[list[float]] | None:
    return None if regions is None else [[round(a, 3), round(b, 3)] for a, b in regions]


@dataclass
class Transcript:
    """Everything one recognition run produced."""

    segments: list[RawSegment]
    duration: float = 0.0
    #: ``whisper.cpp`` or ``faster-whisper``.
    engine: str = ""
    model: str = ""
    device: str = ""
    #: Stretches where a voice was detected, as (start, end) seconds.
    speech: list[tuple[float, float]] | None = None
    #: The same with the detector at its most sensitive.
    faint_speech: list[tuple[float, float]] | None = None
    #: Text removed as invented, kept so it can be inspected.
    dropped: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "engine": self.engine,
            "model": self.model,
            "device": self.device,
            "duration": round(self.duration, 3),
            "speech": _pairs(self.speech),
            "faint_speech": _pairs(self.faint_speech),
            "segments": [
                {
                    "start": round(s.start, 3),
                    "end": round(s.end, 3),
                    "text": s.text,
                    "no_speech": s.no_speech,
                    "words": [[w.text, round(w.start, 3), round(w.end, 3), round(w.p, 3)] for w in s.words],
                }
                for s in self.segments
            ],
            "dropped": self.dropped,
        }

    @classmethod
    def from_dict(cls, data: dict) -> Transcript:
        def regions(name: str) -> list[tuple[float, float]] | None:
            found = data.get(name)
            return [(float(a), float(b)) for a, b in found] if found is not None else None

        return cls(
            segments=[
                RawSegment(
                    start=float(s["start"]),
                    end=float(s["end"]),
                    text=str(s["text"]),
                    no_speech=s.get("no_speech"),
                    words=[Word(str(w[0]), float(w[1]), float(w[2]), float(w[3])) for w in s.get("words") or []],
                )
                for s in data.get("segments") or []
            ],
            duration=float(data.get("duration") or 0.0),
            engine=str(data.get("engine") or ""),
            model=str(data.get("model") or ""),
            device=str(data.get("device") or ""),
            speech=regions("speech"),
            faint_speech=regions("faint_speech"),
            dropped=list(data.get("dropped") or []),
        )


# -- what goes on screen ---------------------------------------------------


@dataclass
class Segment:
    """One subtitle: a line of Japanese, its timing, and what was made from it."""

    id: int
    start: float
    end: float
    ja_raw: str
    romaji: str | None = None
    translations: dict[str, str] = field(default_factory=dict)
    #: Mean recognition confidence, 0..1, when the engine reported it.
    confidence: float | None = None
    #: Why somebody should look at this line, in a few words. Empty when nothing stands out.
    note: str = ""

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < 0:
            raise ValueError("start/end must be non-negative")
        if self.end < self.start:
            raise ValueError("end must be greater than or equal to start")

    @property
    def duration(self) -> float:
        return self.end - self.start

    def text(self, lang: str) -> str:
        """The line in *lang*; ``ja`` is the transcription, ``romaji`` its reading."""

        if lang in self.translations:
            return self.translations[lang]
        if lang == "ja":
            return self.ja_raw
        if lang == "romaji":
            return self.romaji or ""
        return ""

    def to_dict(self) -> dict:
        data = asdict(self)
        if self.confidence is None:
            del data["confidence"]
        else:
            data["confidence"] = round(self.confidence, 3)
        if not self.note:
            del data["note"]
        return data


@dataclass
class Meta:
    source: str
    created_at: str = field(default_factory=_now)
    tool_versions: dict[str, str] = field(default_factory=dict)
    settings: dict[str, str] = field(default_factory=dict)
    #: Checksums of the subtitle files made so far, by name. They tell a file
    #: that is still as it was written from one that somebody has corrected.
    written: dict[str, str] = field(default_factory=dict)
    #: Languages whose translation did not make it into a subtitle file yet:
    #: a mark for the translator and names it was made with, and how many lines
    #: from the start are done.
    unfinished: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class MasterDocument:
    """Root JSON document used across the pipeline."""

    meta: Meta
    segments: list[Segment]

    def ensure_translation_key(self, lang: str) -> None:
        for segment in self.segments:
            segment.translations.setdefault(lang, "")

    def add_romaji(self, romaji_list: list[str]) -> None:
        if len(romaji_list) != len(self.segments):
            raise ValueError("Romaji list length mismatch with segments")
        for segment, romaji in zip(self.segments, romaji_list, strict=True):
            segment.romaji = romaji

    def notes(self) -> list[Segment]:
        """Lines somebody should look at before trusting the file."""

        return [segment for segment in self.segments if segment.note]

    def to_dict(self) -> dict:
        return {
            "meta": self.meta.to_dict(),
            "segments": [seg.to_dict() for seg in self.segments],
        }

    @classmethod
    def from_dict(cls, data: dict) -> MasterDocument:
        meta = data.get("meta", {})
        meta_obj = Meta(
            source=meta.get("source", ""),
            created_at=meta.get("created_at") or _now(),
            tool_versions=meta.get("tool_versions", {}),
            settings=meta.get("settings", {}),
            written=dict(meta.get("written") or {}),
            unfinished=dict(meta.get("unfinished") or {}),
        )
        segments = []
        for seg in data.get("segments", []):
            confidence = seg.get("confidence")
            segments.append(
                Segment(
                    id=int(seg.get("id", len(segments) + 1)),
                    start=float(seg.get("start", 0)),
                    end=float(seg.get("end", 0)),
                    ja_raw=str(seg.get("ja_raw", "")),
                    romaji=seg.get("romaji"),
                    translations=dict(seg.get("translations") or {}),
                    confidence=float(confidence) if confidence is not None else None,
                    note=str(seg.get("note") or ""),
                )
            )
        return cls(meta=meta_obj, segments=segments)
