"""The files themselves. Each case here is something version 2 wrote wrongly."""
import re

import pytest

from jp2subs.models import MasterDocument, Meta, Segment
from jp2subs.subtitles import (
    ass_time,
    make_cues,
    render_ass,
    render_srt,
    render_vtt,
    srt_time,
    vtt_time,
    write_subtitles,
)

SEGMENTS = [
    Segment(1, 0.0, 1.5, "こんにちは", translations={"en": "Hello"}),
    Segment(2, 2.0, 3.0, "えっと…", translations={"en": "Um..."}),
]


def _doc(*segments: Segment, **settings: str) -> MasterDocument:
    return MasterDocument(Meta(source="sample", settings=settings), list(segments or SEGMENTS))


# -- times -----------------------------------------------------------------


def test_times_round_to_whole_units():
    # 1.9996 s used to print as 00:00:01,1000.
    assert srt_time(2000) == "00:00:02,000"
    assert "00:00:02,000 -->" in render_srt([Segment(1, 1.9996, 3.0, "あ")], "ja")
    assert srt_time(3_661_005) == "01:01:01,005"
    assert vtt_time(3_661_005) == "01:01:01.005"


@pytest.mark.parametrize(("millis", "text"), [(0, "0:00:00.00"), (1500, "0:00:01.50"), (3_661_005, "1:01:01.00"), (59_999, "0:01:00.00")])
def test_ass_times_have_two_decimals(millis, text):
    # With three, players read 1.500 as 6 seconds and 3.250 as 28.
    assert ass_time(millis) == text


def test_every_ass_line_has_a_valid_time():
    text = render_ass([Segment(i, i * 1.111, i * 1.111 + 0.9, "あ") for i in range(1, 60)], "ja")
    times = re.findall(r"^Dialogue: 0,([^,]+),([^,]+),", text, flags=re.MULTILINE)

    assert len(times) == 59
    assert all(re.fullmatch(r"\d+:\d\d:\d\d\.\d\d", value) for pair in times for value in pair)


def test_a_subtitle_always_lasts_a_moment():
    [cue] = make_cues([Segment(1, 5.0, 5.0, "あ")], "ja")
    assert cue.end > cue.start


# -- SRT and VTT -----------------------------------------------------------


def test_srt_layout():
    assert render_srt(SEGMENTS, "en") == (
        "1\n00:00:00,000 --> 00:00:01,500\nHello\n\n2\n00:00:02,000 --> 00:00:03,000\nUm...\n"
    )


def test_vtt_keeps_commas_and_escapes_markup():
    # Commas in the text used to turn into full stops along with the ones in the times.
    text = render_vtt([Segment(1, 0, 2, "", translations={"en": "Well, 1,000 yen & <that>"})], "en")

    assert text.startswith("WEBVTT\n\n")
    assert "Well, 1,000 yen &amp; &lt;that&gt;" in text
    assert "00:00:00.000 --> 00:00:02.000" in text


def test_an_empty_line_inside_the_text_does_not_end_the_subtitle():
    text = render_srt([Segment(1, 0, 2, "一行目\r\n\r\n二行目\x07")], "ja")
    body = text.split("\n", 2)[2].strip("\n")

    assert "\n\n" not in body
    assert "\x07" not in text


def test_lines_without_text_are_left_out_and_numbers_stay_in_order():
    segments = [Segment(1, 0, 1, "あ", translations={"en": ""}), Segment(2, 1, 2, "い", translations={"en": "B"})]

    assert render_srt(segments, "en").startswith("1\n00:00:01,000")


# -- ASS -------------------------------------------------------------------


def test_ass_sections_are_separate_and_text_is_not_a_command():
    text = render_ass([Segment(1, 0, 2, "波{\\an8}括\\N弧")], "ja")

    assert "\n\n[V4+ Styles]\n" in text
    assert "\n\n[Events]\n" in text
    dialogue = text.splitlines()[-1]
    assert "{" not in dialogue
    assert "\\" not in dialogue


def test_ass_fits_the_picture():
    wide, tall = render_ass(SEGMENTS, "ja", size=(1920, 1080)), render_ass(SEGMENTS, "ja", size=(1080, 1920))

    def points(text: str) -> int:
        return int(re.search(r"^Style: Default,[^,]+,(\d+)", text, flags=re.MULTILINE).group(1))

    assert "PlayResX: 1080\nPlayResY: 1920" in tall
    # A full line of 20 characters has to fit across the narrow picture.
    assert points(tall) * 20 < 1080 < points(wide) * 20


def test_ass_uses_a_font_that_has_the_language():
    assert "Style: Default,Yu Gothic UI," in render_ass(SEGMENTS, "ja")
    assert "Style: Default,Arial," in render_ass(SEGMENTS, "en")


# -- bilingual -------------------------------------------------------------


def test_bilingual_puts_the_translation_on_top():
    assert render_srt(SEGMENTS[:1], "ja", "en").splitlines()[2:4] == ["Hello", "こんにちは"]
    assert "Hello\\N{\\rBelow}こんにちは" in render_ass(SEGMENTS[:1], "ja", "en")


def test_bilingual_keeps_both_texts_whole():
    # Each language used to be cut to a single line.
    english = "This one is long enough that it needs a second line to be shown in full."
    japanese = "これは二行目がないと最後まで表示できないくらいには長い文章です。"
    [cue] = make_cues([Segment(1, 0, 5, japanese, translations={"en": english})], "ja", "en")

    assert " ".join(cue.blocks[0][1]) == english
    assert "".join(cue.blocks[1][1]) == japanese


# -- files -----------------------------------------------------------------


def test_files_have_the_encoding_and_line_ends_players_expect(tmp_path):
    srt, vtt, ass = (write_subtitles(_doc(), tmp_path / f"a.{fmt}", fmt, "ja").read_bytes() for fmt in ("srt", "vtt", "ass"))

    assert b"\r\n" in srt and not srt.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in vtt
    assert ass.startswith(b"\xef\xbb\xbf[Script Info]\r\n")
    assert "こんにちは" in srt.decode("utf-8")


def test_romaji_track(tmp_path):
    doc = _doc(Segment(1, 0, 1, "はい", romaji="hai"))

    assert "hai" in write_subtitles(doc, tmp_path / "r.srt", "srt", "romaji").read_text("utf-8")


def test_the_document_decides_the_line_length(tmp_path):
    text = "明日の試合は絶対に勝つって約束した"
    narrow = write_subtitles(_doc(Segment(1, 0, 3, text), line="10", lines="2"), tmp_path / "n.srt", "srt", "ja")
    wide = write_subtitles(_doc(Segment(1, 0, 3, text), line="20", lines="2"), tmp_path / "w.srt", "srt", "ja")

    assert max(map(len, narrow.read_text("utf-8").splitlines()[2:])) <= 10
    assert len(wide.read_text("utf-8").splitlines()) <= len(narrow.read_text("utf-8").splitlines())


def test_an_unknown_format_is_refused(tmp_path):
    with pytest.raises(ValueError, match="Unsupported subtitle format"):
        write_subtitles(_doc(), tmp_path / "a.sub", "sub", "ja")
