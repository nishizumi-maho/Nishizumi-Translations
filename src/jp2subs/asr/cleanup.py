"""Taking out what Whisper made up, and nothing else.

Two failures are common enough on Japanese to deserve code: the sign-off lines
it learned from video captions and writes over silence, and the loops in which
it repeats one phrase until the window ends. Both leave evidence besides the
text itself, and that evidence is required before anything is removed. Whatever
goes is recorded on the transcript with the reason, so it can be looked up.
"""
from __future__ import annotations

import re
import unicodedata

from ..models import RawSegment, Transcript, Word
from .speech import SpeechMap

#: Caption boilerplate, without spaces or punctuation. Real people do say these,
#: so a match only counts where no voice was detected.
_BOILERPLATE = frozenset(
    {
        "ご視聴ありがとうございました",
        "ご視聴ありがとうございます",
        "ご清聴ありがとうございました",
        "ご視聴いただきありがとうございました",
        "ご視聴いただきありがとうございます",
        "最後までご視聴ありがとうございました",
        "最後までご視聴いただきありがとうございました",
        "最後までご視聴いただきありがとうございます",
        "字幕視聴ありがとうございました",
        "チャンネル登録お願いします",
        "チャンネル登録をお願いします",
        "チャンネル登録よろしくお願いします",
        "チャンネル登録をお願いいたします",
        "高評価とチャンネル登録お願いします",
        "高評価チャンネル登録よろしくお願いします",
        "次の動画でお会いしましょう",
        "また次の動画でお会いしましょう",
        "それではまた次の動画でお会いしましょう",
        "おやすみなさい",
        "ありがとうございました",
        "ではまた",
        "バイバイ",
    }
)
#: Below this share of detected voice, a stretch counts as having no speech.
_SILENT = 0.2
#: An engine's own estimate that nobody was speaking, used when there is no detector.
_NO_SPEECH = 0.6

#: Identical lines in a row before it is a loop: long ones, short ones such as
#: はい, and either kind when a voice was detected in each after a pause. Three
#: pupils do say good morning one after the other.
_LONG_LINES, _SHORT_LINES, _VOICED_LINES = 3, 6, 10
#: Repeats of one phrase inside a line before it is a loop.
_PHRASE_RUN = 5
#: Laughter, cries and stutters repeat for real: only longer units collapse.
_SHORTEST_UNIT = 3
_LONGEST_UNIT = 24


def normalize(text: str) -> str:
    """Letters and digits only, for comparing. Never for output."""

    folded = unicodedata.normalize("NFKC", text).lower()
    return "".join(ch for ch in folded if unicodedata.category(ch)[0] in "LN" or ch in "ー々")


def clean(transcript: Transcript, *, by_clip: bool = False) -> Transcript:
    """Remove invented lines and collapse loops, in place.

    With *by_clip* every phrase was recognised on its own, so that no line can
    be an echo of the one before it.
    """

    speech = speech_of(transcript)
    kept: list[RawSegment] = []
    for segment in transcript.segments:
        if _is_invented(segment, speech):
            _record(transcript, segment, "invented over silence")
            continue
        text, words, removed = _collapse(segment.text, segment.words)
        if removed:
            _record(transcript, segment, "repeated phrase, kept once")
            segment.text, segment.words = text, words
            if words:
                segment.end = max(segment.start, words[-1].end)
        kept.append(segment)
    transcript.segments = kept if by_clip else _drop_repeated_lines(transcript, kept, speech)
    return transcript


def speech_of(transcript: Transcript) -> SpeechMap | None:
    if transcript.speech is None:
        return None
    return SpeechMap(transcript.speech, transcript.duration, transcript.faint_speech)


def _is_invented(segment: RawSegment, speech: SpeechMap | None) -> bool:
    if normalize(segment.text) not in _BOILERPLATE:
        return False
    if speech is not None:
        return speech.coverage(segment.start, segment.end) < _SILENT
    return segment.no_speech is not None and segment.no_speech > _NO_SPEECH


def _drop_repeated_lines(
    transcript: Transcript, segments: list[RawSegment], speech: SpeechMap | None
) -> list[RawSegment]:
    keys = [normalize(segment.text) for segment in segments]
    out: list[RawSegment] = []
    index = 0
    while index < len(segments):
        end = index
        while end + 1 < len(segments) and keys[end + 1] == keys[index]:
            end += 1
        run = end - index + 1 if keys[index] else 1
        limit = _LONG_LINES if len(keys[index]) >= 8 else _SHORT_LINES
        out.append(segments[index])
        for previous, extra in zip(segments[index:end], segments[index + 1 : end + 1], strict=True):
            # Said again: there is a voice, and it paused before it began. A
            # short line can end a moment before the detector hears it.
            again = (
                speech is not None
                and speech.coverage(extra.start, extra.end) >= _SILENT
                and speech.begins_between(previous.start, extra.end + 0.25)
            )
            if run >= (_VOICED_LINES if again else limit):
                _record(transcript, extra, "same line repeated")
            else:
                out.append(extra)
        index = end + 1
    return out


def _collapse(text: str, words: list[Word]) -> tuple[str, list[Word], bool]:
    """Reduce ``AAAAA`` to ``A`` for any phrase ``A`` long enough to be a loop."""

    pattern = re.compile(
        rf"(.{{{_SHORTEST_UNIT},{_LONGEST_UNIT}}}?)\1{{{_PHRASE_RUN - 1},}}", flags=re.DOTALL
    )
    match = next((m for m in pattern.finditer(text) if len(set(normalize(m.group(1)))) >= 3), None)
    if match is None:
        return text, words, False
    first, last = match.start() + len(match.group(1)), match.end()
    shorter = text[:first] + text[last:]
    # Words are matched to the text by position, so the ones inside the removed
    # stretch go with it and the timing of the rest stays right.
    kept: list[Word] = []
    position = 0
    for word in words:
        body = word.text.strip()
        at = text.find(body, position)
        if at < 0:
            at = position
        position = at + len(body)
        if first <= at < last:
            continue
        kept.append(word)
    return shorter, kept, True


def _record(transcript: Transcript, segment: RawSegment, reason: str) -> None:
    transcript.dropped.append(
        {"start": round(segment.start, 2), "end": round(segment.end, 2), "text": segment.text, "reason": reason}
    )
