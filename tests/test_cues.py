"""From recognised words to subtitles: timing, length, and no lost text."""
from itertools import pairwise

import pytest

from jp2subs.cues import Layout, build_document
from jp2subs.linebreak import limits_for, width
from jp2subs.models import RawSegment, Transcript, Word


def _spoken(text: str, start: float, pace: float = 0.15, p: float = 0.9) -> RawSegment:
    """A segment whose every character took *pace* seconds."""

    words = [Word(ch, start + i * pace, start + (i + 1) * pace, p) for i, ch in enumerate(text)]
    return RawSegment(start, words[-1].end, text, words)


def _transcript(*segments: RawSegment, **fields) -> Transcript:
    return Transcript(list(segments), duration=segments[-1].end + 5 if segments else 0.0, **fields)


def test_a_subtitle_appears_with_the_voice():
    # Whisper's own segment starts at 0, long before anybody speaks.
    segment = _spoken("お茶が入りましたよ。", 4.0)
    segment.start = 0.0

    [cue] = build_document(_transcript(segment)).segments

    assert 3.9 <= cue.start <= 4.0
    assert cue.end >= segment.end


def test_long_speech_is_split_and_nothing_is_lost():
    text = "昨日の夜は眠れなくて、ずっと明日の試合のことを考えていたんだけど、結局答えは出ないまま朝になってしまって、今はとても眠いです。"
    doc = build_document(_transcript(_spoken(text, 1.0)))

    assert "".join(cue.ja_raw for cue in doc.segments) == text
    assert len(doc.segments) >= 2
    limits = limits_for("ja")
    for cue in doc.segments:
        assert width(cue.ja_raw, limits) <= limits.cue
        assert cue.duration <= Layout().max_duration + 0.5


def test_subtitles_never_overlap_and_can_be_read():
    segments = [_spoken(text, start) for text, start in (("はい。", 1.0), ("そうです。", 1.6), ("行こう。", 2.6), ("うん。", 9.0))]
    doc = build_document(_transcript(*segments))

    for left, right in pairwise(doc.segments):
        assert left.end < right.start
    assert doc.segments[-1].duration >= Layout().min_duration
    assert "".join(cue.ja_raw for cue in doc.segments).replace(" ", "") == "はい。そうです。行こう。うん。"


def test_a_pause_starts_a_new_subtitle():
    first, second = _spoken("待って", 1.0), _spoken("行かないで", 4.0)
    joined = RawSegment(1.0, second.end, "待って行かないで", [*first.words, *second.words])

    doc = build_document(_transcript(joined))

    assert [cue.ja_raw for cue in doc.segments] == ["待って", "行かないで"]
    assert doc.segments[1].start > 3.9


def test_text_without_word_times_is_shared_out():
    doc = build_document(_transcript(RawSegment(10.0, 14.0, "今日はいい天気ですね。散歩に行きましょう。")))

    assert [cue.ja_raw for cue in doc.segments] == ["今日はいい天気ですね。", "散歩に行きましょう。"]
    assert 11.0 < doc.segments[1].start < 13.0


def test_half_width_punctuation_becomes_japanese():
    [cue] = build_document(_transcript(_spoken("本当に?", 1.0))).segments

    assert cue.ja_raw == "本当に？"


@pytest.mark.parametrize(
    ("heard", "shown"), [("え?...", "え？…"), ("待て!...行くぞ", "待て！…行くぞ"), ("えっ!?...", "えっ！？…"), ("3...2...1...", "3...2...1...")]
)
def test_dots_after_a_mark_are_one_sign(heard, shown):
    [segment] = build_document(_transcript(_spoken(heard, 1.0))).segments

    assert "".join(segment.ja_raw.split()) == shown


def test_doubtful_lines_are_marked():
    heard, mumbled = _spoken("はっきり聞こえる声です。", 1.0), _spoken("よく聞こえない声です。", 8.0, p=0.3)
    nobody = _spoken("ここには誰もいません。", 20.0)
    doc = build_document(_transcript(heard, mumbled, nobody, speech=[(0.9, 3.0), (7.9, 10.0)]))

    notes = {cue.ja_raw: cue.note for cue in doc.segments}
    assert notes["はっきり聞こえる声です。"] == ""
    assert notes["よく聞こえない声です。"] == "Hard to hear"
    assert notes["ここには誰もいません。"] == "No voice was detected here"
    assert len(doc.notes()) == 2


def test_the_layout_travels_with_the_document():
    doc = build_document(_transcript(_spoken("短い。", 0.5)), source="a.mkv", layout=Layout(line=13, lines=1))

    assert (doc.meta.settings["line"], doc.meta.settings["lines"]) == ("13", "1")
    assert doc.meta.source == "a.mkv"


def test_silence_gives_an_empty_document():
    assert build_document(Transcript([], duration=60.0)).segments == []
