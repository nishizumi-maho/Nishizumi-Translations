"""Line layout: nothing gets lost, and no line starts or ends where it must not."""
import pytest

from jp2subs.linebreak import NO_END, NO_START, can_break, limits_for, phrases, width, wrap

JAPANESE = [
    "これは日本語のテキストでスペースがありませんが、適切に改行されます。",
    "「お兄ちゃん、まだ起きてたの？」と彼女は言った。",
    "カタカナインターナショナルエンターテインメントシステム株式会社です",
    "2026年12月22日の午後3時45分に、東京駅で待ち合わせをしましょう。",
    "……え？　うそ、でしょ……。そんなの聞いてないよーっ！！",
    "ちょっと待って、OpenAIのAPIってどうやって使うんだっけ？",
]


def _bare(text: str) -> str:
    return "".join(text.split())


@pytest.mark.parametrize("text", JAPANESE)
@pytest.mark.parametrize("line", [8, 13, 16, 20])
def test_japanese_keeps_every_character(text, line):
    lines = wrap(text, "ja", limits_for("ja", line=line))

    assert _bare("".join(lines)) == _bare(text)


@pytest.mark.parametrize("text", JAPANESE)
def test_japanese_lines_obey_kinsoku(text):
    for line in wrap(text, "ja", limits_for("ja", line=13))[1:]:
        assert line[0] not in NO_START, line
    for line in wrap(text, "ja", limits_for("ja", line=13))[:-1]:
        assert line[-1] not in NO_END, line


@pytest.mark.parametrize("space", [" ", "\u00a0", "\u202f"])
def test_french_marks_stay_with_their_word(space):
    lines = wrap(f"Vraiment, tu es sérieux{space}? Je ne te crois pas.", "fr")
    assert lines == [f"Vraiment, tu es sérieux{space}?", "Je ne te crois pas."]
    for line in wrap("Il a dit : « Je reviendrai demain matin » et il est parti.", "fr"):
        assert line[0] not in "?!:;»" and line[-1] != "«"


@pytest.mark.parametrize(
    ("text", "lang"),
    [
        ('He bowed, said "さようなら" and left the room without looking back even once.', "en"),
        ("정말 すごい 이야기라고 생각하지 않아요?", "ko"),
    ],
)
def test_a_word_left_in_kana_does_not_make_a_line_japanese(text, lang):
    lines = wrap(text, lang)

    assert " ".join(lines) == text  # cut at spaces only
    assert max(map(len, lines)) <= 42


def test_a_dash_or_dots_can_begin_a_line():
    assert wrap("– Você vem com a gente hoje? – Não, vou ficar aqui.", "pt-BR")[1].startswith("– Não")
    assert wrap("I thought you were coming… …but I guess you never did.", "en")[1].startswith("…but")


def test_one_word_that_is_too_long_does_not_scatter_the_rest():
    assert wrap("A" * 63 + "! Stop it right now, please!", "en") == ["A" * 63 + "!", "Stop it right now, please!"]
    laugh = "ハ" * 27 + "、本当にお前はバカだな"
    lines = wrap(laugh, "ja")
    assert len(lines) <= 3 and "".join(lines) == laugh


def test_text_beyond_two_lines_is_not_cut_off():
    # Version 2 kept the first 84 characters of this and dropped the rest.
    text = "あいうえお、" * 17
    assert _bare("".join(wrap(text, "ja"))) == text

    english = "This sentence is longer than two lines of forty-two characters could ever hold, so it takes more."
    assert " ".join(wrap(english, "en")) == english
    assert len(wrap(english, "en")) == 3


def test_a_short_line_stays_whole_and_a_long_one_is_balanced():
    assert wrap("お兄ちゃん、まだ起きてたの？", "ja") == ["お兄ちゃん、まだ起きてたの？"]

    first, second = wrap("明日の試合は絶対に勝つって約束したから負けられない", "ja")
    limits = limits_for("ja")
    assert abs(width(first, limits) - width(second, limits)) <= 6


def test_latin_lines_break_between_words():
    lines = wrap("Since I promised I'd definitely win tomorrow's match, I can't afford to lose.", "en")

    assert len(lines) == 2
    assert all(len(line) <= 42 for line in lines)


@pytest.mark.parametrize(
    ("before", "after", "allowed"),
    [
        ("東京", "、大阪", False),
        ("「", "はい」", False),
        ("12", "34", False),
        ("Open", "AI", False),
        ("コー", "ヒー", False),
        ("…", "…", False),
        ("行く", "から", True),
        ("hello ", "world", True),
    ],
)
def test_where_a_line_may_break(before, after, allowed):
    assert can_break(before, after) is allowed


def test_phrases_give_the_text_back():
    for text in JAPANESE:
        assert "".join(phrases(text, "ja")) == text


@pytest.mark.parametrize(
    ("lang", "text"),
    [
        ("zh-Hans", "因为我答应过明天的比赛一定会赢，所以我绝对不能输掉这场比赛。"),
        ("ko", "내일 시합은 반드시 이기겠다고 약속했으니까 절대로 질 수 없어."),
        ("th", "เพราะฉันสัญญาไว้ว่าจะชนะการแข่งขันพรุ่งนี้ให้ได้ ฉันจึงแพ้ไม่ได้เด็ดขาด"),
        ("ru", "Я пообещал, что обязательно выиграю завтрашний матч, поэтому проиграть нельзя."),
    ],
)
def test_other_scripts_lose_nothing(lang, text):
    assert _bare("".join(wrap(text, lang))) == _bare(text)


def test_nothing_to_lay_out():
    assert wrap("", "ja") == []
    assert wrap("  \n ", "en") == []
