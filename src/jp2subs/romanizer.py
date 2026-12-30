"""Japanese to romaji: *watashi wa gakkou e ikimasu*.

SudachiPy splits the sentence into words and knows most readings. On top of it
come the things a subtitle needs: particles written the way they sound, verb
endings attached to their verb, counters with their sound changes, and the
everyday words the compact dictionary gets wrong.

Long vowels are spelled out (*gakkou*, *raamen*) rather than marked, so the text
survives any font and any player.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache

from .models import MasterDocument
from .progress import ProgressEvent, stage_percent

# -- kana to Latin letters -------------------------------------------------

_KANA = {
    "ア": "a", "イ": "i", "ウ": "u", "エ": "e", "オ": "o",
    "カ": "ka", "キ": "ki", "ク": "ku", "ケ": "ke", "コ": "ko",
    "サ": "sa", "シ": "shi", "ス": "su", "セ": "se", "ソ": "so",
    "タ": "ta", "チ": "chi", "ツ": "tsu", "テ": "te", "ト": "to",
    "ナ": "na", "ニ": "ni", "ヌ": "nu", "ネ": "ne", "ノ": "no",
    "ハ": "ha", "ヒ": "hi", "フ": "fu", "ヘ": "he", "ホ": "ho",
    "マ": "ma", "ミ": "mi", "ム": "mu", "メ": "me", "モ": "mo",
    "ヤ": "ya", "ユ": "yu", "ヨ": "yo",
    "ラ": "ra", "リ": "ri", "ル": "ru", "レ": "re", "ロ": "ro",
    "ワ": "wa", "ヰ": "i", "ヱ": "e", "ヲ": "o", "ン": "n",
    "ガ": "ga", "ギ": "gi", "グ": "gu", "ゲ": "ge", "ゴ": "go",
    "ザ": "za", "ジ": "ji", "ズ": "zu", "ゼ": "ze", "ゾ": "zo",
    "ダ": "da", "ヂ": "ji", "ヅ": "zu", "デ": "de", "ド": "do",
    "バ": "ba", "ビ": "bi", "ブ": "bu", "ベ": "be", "ボ": "bo",
    "パ": "pa", "ピ": "pi", "プ": "pu", "ペ": "pe", "ポ": "po",
    "ヴ": "vu", "ァ": "a", "ィ": "i", "ゥ": "u", "ェ": "e", "ォ": "o",
    "ャ": "ya", "ュ": "yu", "ョ": "yo", "ヮ": "wa", "ヵ": "ka", "ヶ": "ke",
    "ティ": "ti", "トゥ": "tu", "テュ": "tyu", "ディ": "di", "ドゥ": "du", "デュ": "dyu",
    "ファ": "fa", "フィ": "fi", "フェ": "fe", "フォ": "fo", "フュ": "fyu",
    "ウィ": "wi", "ウェ": "we", "ウォ": "wo", "イェ": "ye",
    "ヴァ": "va", "ヴィ": "vi", "ヴェ": "ve", "ヴォ": "vo", "ヴュ": "vyu",
    "シェ": "she", "ジェ": "je", "チェ": "che", "ツァ": "tsa", "ツィ": "tsi", "ツェ": "tse", "ツォ": "tso",
    "クァ": "kwa", "クィ": "kwi", "クェ": "kwe", "クォ": "kwo", "グァ": "gwa",
}  # fmt: skip
for _row, _stem in {"キ": "ky", "ニ": "ny", "ヒ": "hy", "ミ": "my", "リ": "ry", "ギ": "gy", "ビ": "by", "ピ": "py"}.items():
    _KANA.update({f"{_row}ャ": f"{_stem}a", f"{_row}ュ": f"{_stem}u", f"{_row}ョ": f"{_stem}o"})
for _row, _stem in {"シ": "sh", "チ": "ch", "ジ": "j", "ヂ": "j"}.items():
    _KANA.update({f"{_row}ャ": f"{_stem}a", f"{_row}ュ": f"{_stem}u", f"{_row}ョ": f"{_stem}o"})


def to_katakana(text: str) -> str:
    return "".join(chr(ord(ch) + 0x60) if "ぁ" <= ch <= "ゖ" else ch for ch in text)


def _is_kana(text: str) -> bool:
    return bool(text) and all("ぁ" <= ch <= "ゖ" or "ァ" <= ch <= "ヺ" or ch == "ー" for ch in text)


def kana_to_romaji(kana: str) -> str:
    """Spell katakana out in modified Hepburn. Anything else is passed through."""

    out = ""
    double = False
    index = 0
    while index < len(kana):
        ch = kana[index]
        if ch == "ッ":
            double = True
            index += 1
            continue
        if ch == "ー":
            out += out[-1] if out and out[-1] in "aiueo" else ""
            index += 1
            continue
        pair = kana[index : index + 2]
        syllable = _KANA.get(pair) if len(pair) == 2 else None
        index += 2 if syllable else 1
        syllable = syllable or _KANA.get(ch, ch)
        if double:
            if syllable.startswith("ch"):
                syllable = "t" + syllable
            elif syllable[0].isalpha() and syllable[0] not in "aiueon":
                syllable = syllable[0] + syllable
            double = False
        if out.endswith("n") and index >= 2 and _follows_syllabic_n(kana, index, syllable):
            out += "'"  # shin'ya is not shinya
        out += syllable
    return out


def _follows_syllabic_n(kana: str, index: int, syllable: str) -> bool:
    length = 2 if len(kana[:index]) >= 2 and kana[index - 2 : index] in _KANA and kana[index - 1] in "ャュョァィゥェォ" else 1
    before = index - length - 1
    return before >= 0 and kana[before] == "ン" and syllable[0] in "aiueoy"


# -- words the dictionary gets wrong ---------------------------------------

#: Whole expressions. The text must start and end where Sudachi puts a boundary.
_READINGS = {
    "こんにちは": "コンニチワ", "こんばんは": "コンバンワ", "ようこそ": "ヨウコソ",
    "私": "ワタシ", "私達": "ワタシタチ", "明日": "アシタ", "明後日": "アサッテ", "一昨日": "オトトイ",
    "お母さん": "オカアサン", "お父さん": "オトウサン", "お兄さん": "オニイサン", "お姉さん": "オネエサン",
    "お母ちゃん": "オカアチャン", "お父ちゃん": "オトウチャン", "お兄ちゃん": "オニイチャン", "お姉ちゃん": "オネエチャン",
    "お母様": "オカアサマ", "お父様": "オトウサマ", "お兄様": "オニイサマ", "お姉様": "オネエサマ",
    "母さん": "カアサン", "父さん": "トウサン", "兄さん": "ニイサン", "姉さん": "ネエサン",
    "兄ちゃん": "ニイチャン", "姉ちゃん": "ネエチャン", "爺ちゃん": "ジイチャン", "婆ちゃん": "バアチャン",
    "お爺さん": "オジイサン", "お婆さん": "オバアサン", "お爺ちゃん": "オジイチャン", "お婆ちゃん": "オバアチャン",
    "月曜日": "ゲツヨウビ", "火曜日": "カヨウビ", "水曜日": "スイヨウビ", "木曜日": "モクヨウビ", "金曜日": "キンヨウビ",
    "土曜日": "ドヨウビ", "日曜日": "ニチヨウビ", "何曜日": "ナンヨウビ",
    "誕生日": "タンジョウビ", "記念日": "キネンビ", "何日": "ナンニチ", "毎日": "マイニチ",
    "日本": "ニホン", "日本人": "ニホンジン", "日本語": "ニホンゴ", "外国人": "ガイコクジン", "宇宙人": "ウチュウジン",
    "一人": "ヒトリ", "二人": "フタリ", "二十歳": "ハタチ", "一日中": "イチニチジュウ", "一晩中": "ヒトバンジュウ",
    "世界中": "セカイジュウ", "日本中": "ニホンジュウ", "今日中": "キョウジュウ", "体中": "カラダジュウ",
    "一つ": "ヒトツ", "二つ": "フタツ", "三つ": "ミッツ", "四つ": "ヨッツ", "五つ": "イツツ",
    "六つ": "ムッツ", "七つ": "ナナツ", "八つ": "ヤッツ", "九つ": "ココノツ",
    "一番": "イチバン", "一度": "イチド", "一瞬": "イッシュン", "一生": "イッショウ", "一緒": "イッショ",
    "一体": "イッタイ", "一切": "イッサイ", "一応": "イチオウ", "十分": "ジュウブン", "人気者": "ニンキモノ",
    "雨": "アメ", "方": "ホウ", "この方": "コノカタ", "あの方": "アノカタ", "何分": "ナンプン", "方々": "カタガタ",
    "上手": "ジョウズ", "下手": "ヘタ", "大人気": "ダイニンキ", "お腹": "オナカ", "何故": "ナゼ", "他": "ホカ",
    # One word in romaji, although the dictionary sees two or three.
    "それとも": "ソレトモ", "それでも": "ソレデモ", "それなら": "ソレナラ", "それから": "ソレカラ", "それじゃ": "ソレジャ",
    "だけど": "ダケド", "だから": "ダカラ", "だって": "ダッテ", "なのに": "ナノニ", "おかげで": "オカゲデ",
    "どうして": "ドウシテ", "どうしても": "ドウシテモ", "もしかして": "モシカシテ", "もしかしたら": "モシカシタラ",
    "なんで": "ナンデ", "なんでも": "ナンデモ", "何でも": "ナンデモ", "いつも": "イツモ", "いつでも": "イツデモ",
    "どこでも": "ドコデモ", "だれでも": "ダレデモ", "誰でも": "ダレデモ", "どうでも": "ドウデモ",
    "何人": "ナンニン", "何時": "ナンジ", "何様": "ナニサマ", "何気": "ナニゲ", "女学園": "ジョガクエン", "女学院": "ジョガクイン",
}  # fmt: skip
#: The same, but only where a sentence or a clause begins.
_OPENINGS = {"でも": "デモ", "ところで": "トコロデ", "ところが": "トコロガ", "すると": "スルト"}
_LONGEST_READING = max(map(len, _READINGS))

#: Days of the month and spans of days, which have names of their own.
_DAYS = {
    1: "イチニチ", 2: "フツカ", 3: "ミッカ", 4: "ヨッカ", 5: "イツカ", 6: "ムイカ", 7: "ナノカ",
    8: "ヨウカ", 9: "ココノカ", 10: "トオカ", 14: "ジュウヨッカ", 20: "ハツカ", 24: "ニジュウヨッカ",
}  # fmt: skip

_DIGITS = {"〇": 0, "零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_UNITS = {"十": 10, "百": 100, "千": 1000}
_LARGE = {"万": 10**4, "億": 10**8, "兆": 10**12}
_NUMERALS = frozenset([*_DIGITS, *_UNITS, *_LARGE])
_DIGIT_NAMES = ["ゼロ", "イチ", "ニ", "サン", "ヨン", "ゴ", "ロク", "ナナ", "ハチ", "キュウ"]

#: Endings kept apart from the word before them, unlike the rest of their class.
_FREE_AUXILIARIES = {"だ", "です", "でし", "でしょ", "でしょう", "だっ", "だろ", "だろう", "で", "な", "なら", "じゃ", "らしい", "みたい",
                     "や", "やろ", "やろう", "やっ"}  # fmt: skip
#: Particles that belong to the verb before them.
_BOUND_PARTICLES = {"て", "で", "ば", "ちゃ", "じゃ", "ながら", "つつ", "たり", "だり"}
_HONORIFICS = {"サン", "チャン", "クン", "サマ", "ドノ", "シ", "タン"}


@dataclass
class _Token:
    surface: str
    kana: str
    pos: tuple[str, ...]
    #: Already Latin letters or digits: copied as it is.
    literal: bool = False

    def is_a(self, *kinds: str) -> bool:
        return self.pos[0] in kinds


@dataclass
class _Word:
    kana: str = ""
    text: str = ""
    proper: bool = False
    #: A mark rather than a word: ``,`` hugs what precedes it, ``(`` what follows.
    mark: str = ""

    def spelled(self) -> str:
        text = self.text + kana_to_romaji(self.kana)
        return text[:1].upper() + text[1:] if self.proper else text


# -- reading a sentence ----------------------------------------------------


@lru_cache(maxsize=1)
def _dictionary():
    from sudachipy import Dictionary

    return Dictionary(dict="small")


#: Takes the place of a glossary name while the dictionary splits a line, so
#: that the words around it are read as they are around any name.
_STAND_IN = "X"


def _with_stand_ins(text: str, names: dict[str, str]) -> tuple[str, dict[int, str]]:
    """The text with every known name replaced, and which name begins where."""

    if not names:
        return text, {}
    patterns = []
    for name in sorted(names, key=len, reverse=True):
        # Rei is not in pureiyaa: a name in katakana has to stand on its own.
        whole = all(_is_katakana(ch) for ch in name)
        patterns.append(rf"(?<![ァ-ヺー]){re.escape(name)}(?![ァ-ヺー])" if whole else re.escape(name))
    out, places, position = "", {}, 0
    words = [(item.begin(), item.end()) for item in _dictionary().tokenizer().tokenize(text) if not item.is_oov()]
    for match in re.finditer("|".join(patterns), text):
        start, end = match.span()
        if any(a <= start and end <= b and b - a > end - start for a, b in words):
            continue  # part of a longer word: りん is not in りんご
        out += text[position : match.start()]
        if out[-1:].isascii() and out[-1:].isalnum():  # letters next to each other become one word
            out += " "
        places[len(out)] = names[match.group()]
        out += _STAND_IN
        position = match.end()
        if text[position : position + 1].isascii() and text[position : position + 1].isalnum():
            out += " "
    return out + text[position:], places


def _is_katakana(ch: str) -> bool:
    return "ァ" <= ch <= "ヺ" or ch == "ー"


def _tokenize(text: str, names: dict[int, str]) -> list[_Token]:
    from sudachipy import SplitMode

    # A tokenizer holds state and must not be shared between threads; making
    # one from the loaded dictionary costs nothing.
    tokenizer = _dictionary().tokenizer(mode=SplitMode.C)
    tokens = []
    for item in tokenizer.tokenize(text):
        surface = item.surface()
        if not surface:
            continue  # the second and third dot of an ellipsis
        pos = tuple(item.part_of_speech())
        if item.begin() in names:
            tokens.append(_Token(surface, names[item.begin()], ("名詞", "固有名詞"), True))
            continue
        literal = surface.isascii()
        # What was heard is spelled in kana already; the dictionary may tidy it.
        kana = to_katakana(surface) if _is_kana(surface) else item.reading_form()
        tokens.append(_Token(surface, surface if literal else kana, pos, literal))
    return tokens


def romanize(text: str, names: Sequence[tuple[str, str]] = ()) -> str:
    """Spell one line of Japanese in Latin letters.

    *names* are glossary pairs; those written in Latin letters give the spelling
    of names no dictionary knows.
    """

    text = unicodedata.normalize("NFKC", text).strip()
    # A small tsu that ends an exclamation is a catch in the voice, not a sound.
    text = re.sub(r"[っッ]+(?=$|[\s、。,.!?…」』）)ー〜~])", "", text)
    known = {unicodedata.normalize("NFKC", source): spelled for source, spelled in names if source and _is_latin(spelled)}
    return _joined(_words(_corrected(_tokenize(*_with_stand_ins(text, known)))))


def _is_latin(text: str) -> bool:
    letters = [ch for ch in text if ch.isalpha()]
    return bool(letters) and all("LATIN" in unicodedata.name(ch, "") for ch in letters)


def _corrected(tokens: list[_Token]) -> list[_Token]:
    """Replace readings: fixed expressions, numbers with counters, and 何."""

    out: list[_Token] = []
    index = 0
    while index < len(tokens):
        for end in range(min(len(tokens), index + _LONGEST_READING), index, -1):
            surface = "".join(token.surface for token in tokens[index:end])
            if surface == "方" and tokens[index].is_a("接尾辞"):  # tabekata
                continue
            ten_minutes = surface == "十分" and _is_ten_minutes(tokens, index, end)
            opening = index == 0 or tokens[index - 1].is_a("補助記号", "空白")
            reading = _READINGS.get(surface) or (_OPENINGS.get(surface) if opening else None)
            if ten_minutes:
                reading = "ジュップン"
            if reading:
                kind = tokens[index].pos
                if end - index > 1 or kind[0] == "接尾辞":
                    kind = ("名詞", "普通名詞")
                if surface.startswith("日本"):
                    kind = ("名詞", "固有名詞")
                out.append(_Token(surface, reading, kind))
                index = end
                break
        else:
            used = _number(tokens, index, out)
            if not used:
                out.append(_what(tokens, index))
                used = 1
            index += used
    return out


def _is_ten_minutes(tokens: list[_Token], start: int, end: int) -> bool:
    """十分 is *juppun* next to other words about time, and *juubun* (plenty) otherwise."""

    before = tokens[start - 1].surface if start else ""
    after = tokens[end].surface if end < len(tokens) else ""
    return before in ("時", "あと", "約") or after in ("前", "後", "間", "以内", "おき", "ごと", "くらい", "ぐらい", "ほど")


def _what(tokens: list[_Token], index: int) -> _Token:
    """何 is *nan* before particles such as だ, で, と and の, and *nani* everywhere else."""

    token = tokens[index]
    following = tokens[index + 1] if index + 1 < len(tokens) else None
    if token.surface == "何":
        short = following is not None and following.is_a("助詞", "助動詞", "接尾辞")
        if short and following.surface.startswith(("だ", "で", "と", "の", "な", "っ", "て", "じ", "や")):
            return _Token("何", "ナン", token.pos)
        return _Token("何", "ナニ", token.pos)
    if token.surface == "達":
        return _Token("達", "タチ", ("接尾辞", "名詞的"))
    if token.surface == "金" and following and following.surface in ("が", "を", "は", "も", "の", "と", "に", "ない", "なら"):
        # Money. The metal, kin, is in compounds; the dictionary thinks of a Mr Kim.
        return _Token("金", "カネ", ("名詞", "普通名詞"))
    if token.surface == "側" and not token.is_a("接尾辞") and following and following.surface == "に":
        return _Token("側", "ソバ", token.pos)
    if token.surface == "人" and index and tokens[index - 1].pos[1:3] == ("固有名詞", "地名"):
        return _Token("人", "ジン", token.pos)
    if token.is_a("助詞"):
        spoken = {"は": "ワ", "へ": "エ", "を": "オ"}.get(token.surface)
        if spoken:
            return _Token(token.surface, spoken, token.pos)
    return token


# -- numbers ---------------------------------------------------------------


def _number(tokens: list[_Token], index: int, out: list[_Token]) -> int:
    """Read a number and its counter. Returns how many tokens that took."""

    end = index
    while end < len(tokens) and tokens[end].surface and all(ch in _NUMERALS for ch in tokens[end].surface):
        end += 1
    digits = tokens[index].surface
    question = digits[:1]
    unit = digits[1:] or (tokens[index + 1].surface if index + 1 < len(tokens) else "")
    if end > index:
        numerals = "".join(token.surface for token in tokens[index:end])
        value = _value(numerals)
        spelled = {"万": "マン", "零": "レイ"}.get(numerals) or _read_number(value)
        literal = False
    elif _MIXED.fullmatch(digits):
        return _mixed_number(tokens, index, out)
    elif question in _HOW_MANY and unit in _HOW_MANY[question]:
        # nanjuunin, suuhyaku
        end, value, literal = index + (1 if digits[1:] else 2), (_UNITS | _LARGE)[unit], False
        spelled = {"何": "ナン", "数": "スウ"}[question] + _HOW_MANY[question][unit]
    elif digits == "何" and index + 1 < len(tokens) and _is_counter(tokens[index + 1]):
        # It ends in the same sound as three, so counters change the same way.
        end, value, spelled, literal = index + 1, 3, "ナン", False
    elif digits.isascii() and digits.replace(",", "").isdigit():
        end = index + 1
        while end + 1 < len(tokens) and tokens[end].surface == "," and tokens[end + 1].surface.isdigit():
            digits += "," + tokens[end + 1].surface
            end += 2
        value, spelled, literal = int(digits.replace(",", "")), digits, True
    else:
        return 0

    counter = tokens[end] if end < len(tokens) else None
    if counter is None or not _is_counter(counter):
        out.append(_Token(digits, spelled, ("名詞", "数詞"), literal))
        return end - index
    if counter.surface == "分" and _is_fraction(tokens, end):
        out.append(_Token(digits, spelled, ("名詞", "数詞"), literal))
        out.append(_Token("分", "ブン", ("接尾辞", "助数詞")))
        return end - index + 1
    if counter.surface == "日":
        name = _DAYS.get(value, _read_number(value) + "ニチ") if digits != "何" else "ナンニチ"
        spelled, unit = (digits, "ニチ" if name.endswith("ニチ") else "カ") if literal else (name, "")
    else:
        reading = _COUNTER_READINGS.get(counter.surface, counter.kana)
        spelled, unit = _with_counter(value, spelled, reading, literal)
    if literal:
        out.append(_Token(digits, digits, ("名詞", "数詞"), True))
        out.append(_Token(counter.surface, unit, ("接尾辞", "助数詞")))
    else:
        out.append(_Token(counter.surface, spelled + unit, ("名詞", "普通名詞")))
    return end - index + 1


def _is_fraction(tokens: list[_Token], index: int) -> bool:
    """三分の一: a third. Without the number at the end it is about minutes."""

    rest = [token.surface for token in tokens[index + 1 : index + 3]]
    return len(rest) == 2 and rest[0] == "の" and (rest[1][0].isdigit() or rest[1][0] in _NUMERALS)


#: Digits and units in one, the usual way to write a large number: 306万5000.
_MIXED = re.compile(r"(?:[\d,.]*\d[十百千万億兆]+)+(?:[\d,]+)?")
_HOW_MANY = {
    "何": {"十": "ジュウ", "百": "ビャク", "千": "ゼン", "万": "マン", "億": "オク"},
    "数": {"十": "ジュウ", "百": "ヒャク", "千": "セン", "万": "マン", "億": "オク"},
}


def _mixed_number(tokens: list[_Token], index: int, out: list[_Token]) -> int:
    """306万5000人 as *306-man 5000-nin*: digits stay digits, the rest is spelled."""

    total = 0.0
    for digits, units in re.findall(r"([\d,.]*\d)([十百千万億兆]*)", tokens[index].surface):
        amount = float(digits.replace(",", ""))
        spelled = ""
        for unit in units:
            amount *= (_UNITS | _LARGE)[unit]
            spelled += {"十": "ジュウ", "百": "ヒャク", "千": "セン", "万": "マン", "億": "オク", "兆": "チョウ"}[unit]
        if digits.endswith("3") and spelled.startswith("セン"):
            spelled = "ゼン" + spelled[2:]
        out.append(_Token(digits, digits, ("名詞", "数詞"), True))
        if spelled:
            out.append(_Token(units, spelled, ("接尾辞", "助数詞")))
        total += amount
    counter = tokens[index + 1] if index + 1 < len(tokens) else None
    if counter is None or not _is_counter(counter):
        return 1
    reading = _COUNTER_READINGS.get(counter.surface, "ニチ" if counter.surface == "日" else counter.kana)
    out.append(_Token(counter.surface, _with_counter(round(total), "", reading, True)[1], ("接尾辞", "助数詞")))
    return 2


_COUNTERS = frozenset(
    "人日月年時分秒回度本匹杯枚個歳才階番号冊台頭羽件点体発票曲週泊歩円倍割件問話巻章組隊機部級位名社校点丁通着足軒"
) | {"時間", "ヶ月", "か月", "カ月", "年間", "週間", "日間", "分間", "番目", "回目", "人目", "つ目", "メートル", "キロ", "センチ", "パーセント"}


#: Before their sound changes; the dictionary sometimes hands over a changed one.
_COUNTER_READINGS = {
    "人": "ニン", "本": "ホン", "匹": "ヒキ", "杯": "ハイ", "分": "フン", "発": "ハツ", "泊": "ハク", "歩": "ホ", "票": "ヒョウ",
}  # fmt: skip


def _is_counter(token: _Token) -> bool:
    return token.surface in _COUNTERS or token.is_a("接尾辞")


def _value(numerals: str) -> int:
    if all(ch in _DIGITS for ch in numerals):
        return int("".join(str(_DIGITS[ch]) for ch in numerals))
    total = section = digit = 0
    for ch in numerals:
        if ch in _DIGITS:
            digit = _DIGITS[ch]
        elif ch in _UNITS:
            section += (digit or 1) * _UNITS[ch]
            digit = 0
        else:
            total += (section + digit or 1) * _LARGE[ch]
            section = digit = 0
    return total + section + digit


def _read_number(value: int) -> str:
    if value < 10:
        return _DIGIT_NAMES[value]
    out = ""
    for name, size in (("チョウ", 10**12), ("オク", 10**8), ("マン", 10**4)):
        if value >= size:
            out += _read_number(value // size) + name
            value %= size
    for name, size in (("セン", 1000), ("ヒャク", 100), ("ジュウ", 10)):
        count, value = divmod(value, size)
        if count == 1:
            out += name
        elif count:
            head, tail = _with_counter(count, _DIGIT_NAMES[count], name, False) if size > 10 else (_DIGIT_NAMES[count], name)
            out += head + ("ゼン" if tail == "セン" and count == 3 else tail)
    return out + (_DIGIT_NAMES[value] if value else "")


_VOICED = str.maketrans("ハヒフヘホ", "バビブベボ")
_HALF_VOICED = str.maketrans("ハヒフヘホ", "パピプペポ")


def _with_counter(value: int, spelled: str, unit: str, literal: bool) -> tuple[str, str]:
    """Sound changes between a number and its counter: *ippon, sanbon, roppon*."""

    if not unit:
        return spelled, unit
    first = unit[0]
    # What the number ends in: a digit, *juu*, *hyaku*, or *sen* and *man*, which sound like three.
    last = value % 10 or (10 if value % 100 else 100 if value % 1000 else 3)
    small = {
        1: ("イチ", "イッ"), 6: ("ロク", "ロッ"), 8: ("ハチ", "ハッ"), 10: ("ジュウ", "ジュッ"), 100: ("ャク", "ャッ"),
    }  # fmt: skip
    clipped = {
        "カキクケコ": (1, 6, 8, 10, 100),
        "サシスセソ": (1, 8, 10),
        "タチツテト": (1, 8, 10),
        "ハヒフヘホ": (1, 6, 8, 10, 100),
    }
    for row, numbers in clipped.items():
        if first in row and unit not in ("ツメ", "シ"):
            if last in numbers:
                plain, short = small[last]
                if not literal and spelled.endswith(plain):
                    spelled = spelled[: -len(plain)] + short
                if row[0] == "ハ":
                    unit = first.translate(_HALF_VOICED) + unit[1:]
            elif row[0] == "ハ" and last == 3:
                table = _HALF_VOICED if unit.startswith(("フン", "ハク", "ハツ")) or unit == "ホ" else _VOICED
                unit = first.translate(table) + unit[1:]
            elif row[0] == "ハ" and last == 4 and unit.startswith("フン"):
                unit = first.translate(_HALF_VOICED) + unit[1:]
    # yoji, shichiji, kuji; shigatsu, shichigatsu, kugatsu
    stems = {4: "ヨ" if unit.startswith("ジ") else "シ", 7: "シチ", 9: "ク"}
    if not literal and unit.startswith(("ジ", "ガツ")) and last in stems and value < 100:
        spelled = spelled[: -len(_DIGIT_NAMES[last])] + stems[last]
    if not literal and unit.startswith(("ネン", "ニン")) and last == 4:
        spelled = spelled[: -len("ヨン")] + "ヨ"
    return spelled, unit


# -- words and spacing -----------------------------------------------------

_MARKS = {
    "、": ",", "。": ".", "・": " ", "「": '"(', "『": '"(', "」": '")', "』": '")', "〜": "~", "―": "-", "—": "-",
    "【": "[", "】": "]", "《": '"(', "》": '")', "〈": '"(', "〉": '")',
}  # fmt: skip


def _words(tokens: list[_Token]) -> list[_Word]:
    """Attach endings and suffixes to the words they belong to."""

    words: list[_Word] = []
    previous: _Token | None = None
    glue = False
    for token in tokens:
        if token.is_a("空白") or token.surface.isspace():
            previous = None
            continue
        if token.surface == "ー" or set(token.surface) <= {"ー"}:
            if words and not words[-1].mark:
                words[-1].kana += token.surface
                glue = True
            continue
        if token.is_a("補助記号", "記号") and not token.surface.isalnum():
            for ch in token.surface:
                mark = _MARKS.get(ch, ch)
                if mark.strip():
                    words.append(_Word(mark=mark))
            previous, glue = None, False
            continue

        last = words[-1] if words and not words[-1].mark else None
        attach = last is not None and previous is not None and (glue or _belongs(previous, token, last))
        if token.is_a("接尾辞") and last is not None and token.kana in _HONORIFICS and previous is not None:
            last.text, last.kana = last.text + kana_to_romaji(last.kana) + "-", ""
            attach = True
        if attach and last is not None:
            if token.literal or last.text and not last.kana and last.text[-1].isalnum():
                last.text, last.kana = last.text + kana_to_romaji(last.kana), ""
                last.text += token.kana if token.literal else "-"
                last.kana += "" if token.literal else token.kana
            else:
                last.kana += token.kana
        else:
            word = _Word(text=token.kana) if token.literal else _Word(kana=token.kana)
            word.proper = len(token.pos) > 1 and token.pos[1] == "固有名詞" and not token.literal
            words.append(word)
        glue = token.kana.endswith("ッ") or token.is_a("接頭辞")
        previous = token
    return words


def _belongs(previous: _Token, token: _Token, last: _Word) -> bool:
    """Whether *token* continues the word before it."""

    inflected = previous.is_a("動詞", "形容詞", "助動詞")
    if token.is_a("助動詞"):
        past = len(token.pos) > 4 and token.pos[4] == "助動詞-タ"  # the だ of shinda, not the one of hon da
        if token.surface in _FREE_AUXILIARIES and not past:
            return False
        return inflected or previous.surface in ("て", "で")
    if token.is_a("助詞"):
        return token.surface in _BOUND_PARTICLES and inflected and token.pos[1] in ("接続助詞", "副助詞")
    if token.is_a("接尾辞"):
        return True
    if token.pos[:2] == ("形状詞", "助動詞語幹") and token.surface == "そう":
        return inflected and len(previous.pos) > 5 and previous.pos[5].startswith(("連用形", "語幹"))
    return False


def _joined(words: list[_Word]) -> str:
    out = ""
    tight = True
    for word in words:
        text = word.mark or word.spelled()
        if word.mark:
            opening = text.endswith("(") or text in ("[", "(")
            text = text[0] if len(text) > 1 else text
            if opening:
                out += ("" if tight else " ") + text
                tight = True
                continue
            out += text
            tight = False
            continue
        if text:
            out += ("" if tight else " ") + text
            tight = False
    return re.sub(r"\s+", " ", out).strip()


# -- documents -------------------------------------------------------------


def romanize_segments(
    doc: MasterDocument,
    *,
    names: Sequence[tuple[str, str]] = (),
    on_progress: Callable[[ProgressEvent], None] | None = None,
) -> MasterDocument:
    """Fill ``segment.romaji`` for every line."""

    doc.add_romaji([romanize(segment.ja_raw, names) for segment in doc.segments])
    if on_progress:
        on_progress(
            ProgressEvent(stage="Romanize", percent=stage_percent("Romanize", 1), message="Romanization complete")
        )
    return doc
