"""Romaji. The expected spellings were written by hand, not copied from the output."""
import pytest

from jp2subs.models import MasterDocument, Meta, Segment
from jp2subs.romanizer import kana_to_romaji, romanize, romanize_segments

CASES = {
    # Particles are written the way they sound; version 2 wrote "watashi ha gakkou he".
    "私は学校へ行きます。": "watashi wa gakkou e ikimasu.",
    "彼女を見た人は誰もいない。": "kanojo o mita hito wa dare mo inai.",
    "こんにちは、今日はいい天気ですね。": "konnichiwa, kyou wa ii tenki desu ne.",
    # Everyday words a compact dictionary reads wrongly.
    "お母さん、ちょっと待って！": "okaasan, chotto matte!",
    "二十歳の誕生日おめでとう": "hatachi no tanjoubi omedetou",
    "彼は日本人です": "kare wa Nihonjin desu",
    # Endings stay with their verb.
    "食べられちゃったじゃないか": "taberarechatta ja nai ka",
    "血を流しながら笑っていた": "chi o nagashinagara waratte ita",
    "行かなければならないんだ": "ikanakereba naranai n da",
    "美味しそうなケーキ": "oishisou na keeki",
    # 何 has two readings.
    "何が何でも勝つ": "nani ga nandemo katsu",
    "何を言ってるんですか": "nani o itteru n desu ka",
    # Numbers change the sound of what they count.
    "一本、三本、六本、十本": "ippon, sanbon, roppon, juppon",
    "午後四時二十分": "gogo yoji nijuppun",
    "三百六十五日": "sanbyakurokujuugonichi",
    "五月五日、四人で": "gogatsu itsuka, yonin de",
    "3時に来てください": "3-ji ni kite kudasai",
    "1,000円もするの？": "1,000-en mo suru no?",
    # Large ones are written with digits and units.
    "10万円、それとも3千円？": "10-man'en, soretomo 3-zen'en?",
    "およそ306万5000人です。": "oyoso 306-man 5000-nin desu.",
    "何百本も、数千人が": "nanbyappon mo, suusennin ga",
    "三時十分に、十分後に、もう十分だ": "sanji juppun ni, juppungo ni, mou juubun da",
    "四月七日は月曜日、九月は？": "shigatsu nanoka wa getsuyoubi, kugatsu wa?",
    # Little words that belong together, and the same letters where they do not.
    "でも、どうしていつも私だけ？": "demo, doushite itsumo watashi dake?",
    "それは水でも、だから飲んだ": "sore wa mizu de mo, dakara nonda",
    # The past tense is one word, the copula is not.
    "死んだ人が飲んだのは水だ": "shinda hito ga nonda no wa mizu da",
    "何言ってるの？何だと、何人いる": "nani itteru no? nan da to, nannin iru",
    "三時十分です。あと十分だよ": "sanji juppun desu. ato juppun da yo",
    "三分の一、3分の1、三分待って": "sanbun no ichi, 3-bun no 1, sanpun matte",
    "今何時？金がない。側にいて": "ima nanji? kane ga nai. soba ni ite",
    "金メダル、右側に": "kin medaru, migigawa ni",
    # Kana, sokuon and syllabic n.
    "すっごーい！マジかよ": "suggooi! maji ka yo",
    "新宿で親友と禁煙した": "Shinjuku de shin'yuu to kin'en shita",
    "マッチを買って、ちょっと飲もう": "matchi o katte, chotto nomou",
    "ヴァイオリンを弾くのが好き": "vaiorin o hiku no ga suki",
    "あっ、ごめんなさいっ": "a, gomen nasai",
    # Marks, Latin letters and names.
    "「待て」と彼は言った": '"mate" to kare wa itta',
    "田中さんと山田先輩が来たよ": "Tanaka-san to Yamada senpai ga kita yo",
    "APIを使ったOpenAIのモデル": "API o tsukatta OpenAI no moderu",
}


@pytest.mark.parametrize(("japanese", "expected"), CASES.items())
def test_dialogue(japanese, expected):
    assert romanize(japanese) == expected


def test_the_glossary_spells_names_no_dictionary_knows():
    names = (("西住みほ", "Miho Nishizumi"), ("戦車道", "戦車の道"))

    assert romanize("西住みほは強い", names) == "Miho Nishizumi wa tsuyoi"
    # Not inside other words, and with what follows read as after any name.
    short = (("レイ", "Rei"), ("リン", "Rin"))
    assert romanize("プレイヤーとリンゴ", short) == "pureiyaa to ringo"
    assert romanize("れいはきれいだね", [("れい", "Rei")]) == "Rei wa kirei da ne"
    assert romanize("りんごとあいつ", [("りん", "Rin"), ("あい", "Ai")]) == "ringo to aitsu"
    assert romanize("レイさん、レイはいい子だ、DJレイ達", short) == "Rei-san, Rei wa ii ko da, DJ Rei-tachi"
    # A translation that is not in Latin letters is no help here.
    assert "戦" not in romanize("戦車道", names)


@pytest.mark.parametrize("text", ["", "...", "♪♪", "ー", "っ", "你好", "한국어", "🙂"])
def test_odd_input_does_not_break(text):
    assert isinstance(romanize(text), str)


def test_long_vowels_are_spelled_out():
    assert kana_to_romaji("ラーメン") == "raamen"
    assert kana_to_romaji("シャッチョー") == "shatchoo"


def test_every_line_gets_romaji():
    doc = MasterDocument(Meta(source=""), [Segment(1, 0, 1, "はい"), Segment(2, 1, 2, "いいえ")])

    assert [segment.romaji for segment in romanize_segments(doc).segments] == ["hai", "iie"]
