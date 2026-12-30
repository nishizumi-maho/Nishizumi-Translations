"""Laying subtitle text out on lines without losing any of it.

Japanese has no spaces, so a naive wrapper cuts words in half or starts a line
with a comma. Breaks here fall between natural phrases (found by BudouX), obey
the *kinsoku* rules about which characters may not start or end a line, and
are balanced so that one long line never sits above a single leftover word.

The reading-speed and line-length limits follow the Netflix timed-text guides
where they cover a language. Japanese is the exception: 13 to 16 characters is
a broadcast rule, and this app mostly serves people watching on a PC, so a line
prefers 16 and may use 20.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache


@dataclass(frozen=True)
class Limits:
    """How much text fits, in the unit the language is measured in."""

    #: Widest a line may be.
    line: float
    #: A cue at or below this stays on one line.
    prefer: float
    #: Comfortable reading speed, characters per second.
    cps: float
    lines: int = 2
    #: Count full-width characters as 1 and half-width ones as a half.
    fullwidth: bool = False

    @property
    def cue(self) -> float:
        """Most text a single subtitle should hold."""

        return self.line * self.lines


_LATIN = Limits(line=42, prefer=42, cps=17)

_LIMITS: dict[str, Limits] = {
    "ja": Limits(line=20, prefer=16, cps=7, fullwidth=True),
    "zh": Limits(line=18, prefer=16, cps=9, fullwidth=True),
    "ko": Limits(line=18, prefer=16, cps=12, fullwidth=True),
    "th": Limits(line=35, prefer=35, cps=17),
    "en": Limits(line=42, prefer=42, cps=20),
    "ar": Limits(line=42, prefer=42, cps=20),
    "hi": Limits(line=42, prefer=42, cps=22),
}


def limits_for(lang: str, *, line: float | None = None, lines: int | None = None) -> Limits:
    """Limits for a language code, optionally with the user's own line length."""

    limits = _LIMITS.get(lang) or _LIMITS.get(lang.split("-", 1)[0]) or _LATIN
    if line:
        limits = replace(limits, line=float(line), prefer=min(limits.prefer, float(line)))
    if lines:
        limits = replace(limits, lines=int(lines))
    return limits


def is_cjk(text: str) -> bool:
    """True when enough of *text* is Chinese or Japanese to be laid out that way."""

    letters = [ch for ch in text if not ch.isspace()]
    if not letters:
        return False
    cjk = sum(1 for ch in letters if "\u3000" <= ch <= "\u9fff" or "\uff01" <= ch <= "\uff9d")
    return cjk / len(letters) >= 0.4


def char_width(ch: str) -> float:
    if unicodedata.combining(ch):
        return 0.0
    return 1.0 if unicodedata.east_asian_width(ch) in ("F", "W", "A") else 0.5


def width(text: str, limits: Limits) -> float:
    """Length of *text* in the unit *limits* is expressed in."""

    if limits.fullwidth:
        return sum(char_width(ch) for ch in text)
    return float(sum(1 for ch in text if not unicodedata.combining(ch)))


# -- where a line may break ------------------------------------------------

#: Characters that may not start a line (JLREQ 3.1.7), plus ones that look
#: stranded there.
NO_START = frozenset(
    "、。，．・：；？！?!,.:;)）〕］｝〉》」』】]}’”"
    "ーゝゞヽヾ々〻‐–〜～…‥%％"
    "ぁぃぅぇぉっゃゅょゎゕゖァィゥェォッャュョヮヵヶ"
)
#: Characters that may not end a line.
NO_END = frozenset("（〔［｛〈《「『【([{‘“")
#: Pairs of these belong together: …… ‥‥ ——
_INSEPARABLE = frozenset("…‥—")


def _is_katakana(ch: str) -> bool:
    return "ァ" <= ch <= "ヺ" or ch == "ー" or "ｦ" <= ch <= "ﾟ"


def can_break(before: str, after: str) -> bool:
    """Whether a line may end after *before* and start with *after*."""

    if not before or not after:
        return False
    left, right = before[-1], after[0]
    if left.isspace() or right.isspace():
        return True
    if right in NO_START or left in NO_END:
        return False
    if left == right and left in _INSEPARABLE:
        return False
    if left.isascii() and right.isascii() and left.isalnum() and right.isalnum():
        return False
    if left.isdigit() and right.isdigit():
        return False
    return not (_is_katakana(left) and _is_katakana(right))


@lru_cache(maxsize=4)
def _parser(kind: str):
    import budoux

    return {
        "ja": budoux.load_default_japanese_parser,
        "zh-Hans": budoux.load_default_simplified_chinese_parser,
        "zh-Hant": budoux.load_default_traditional_chinese_parser,
        "th": budoux.load_default_thai_parser,
    }[kind]()


def _parser_kind(text: str, lang: str) -> str | None:
    if lang in ("ja", "zh-Hans", "zh-Hant", "th"):
        return lang
    if lang == "zh":
        return "zh-Hans"
    if not is_cjk(text):  # a translation can keep a word in kana
        return None
    return "ja" if any("぀" <= ch <= "ヿ" for ch in text) else "zh-Hans"


def phrases(text: str, lang: str) -> list[str]:
    """Pieces of *text* that should not be split. Joined, they give *text* back."""

    if not text:
        return []
    kind = _parser_kind(text, lang)
    if kind is None:
        return _words(text)
    merged: list[str] = []
    for piece in _parser(kind).parse(text):
        if merged and not can_break(merged[-1], piece):
            merged[-1] += piece
        else:
            merged.append(piece)
    return merged


#: Marks that French, among others, sets apart with a space.
_CLOSING = frozenset("?!:;»%…,.")
#: Spaces that hold two words together, as in "10 000" or before a French "?".
_HARD_SPACES = "\u00a0\u202f\u2007"


def _words(text: str) -> list[str]:
    """Words with their trailing space, so joining restores the text.

    French puts a space before "?" and inside «quotes», where a line must not
    break all the same.
    """

    out: list[str] = []
    for word in re.findall(rf"(?:\S|[{_HARD_SPACES}])+[^\S{_HARD_SPACES}]*|\s+", text):
        closing = all(ch in _CLOSING for ch in word.strip())
        if out and (closing or out[-1].rstrip()[-1:] == "«"):
            out[-1] += word
        else:
            out.append(word)
    return out


def _force_split(piece: str, limits: Limits) -> list[str]:
    """Cut a phrase that is wider than a line at the last legal character."""

    if width(piece, limits) <= limits.line or not limits.fullwidth:
        return [piece]
    out: list[str] = []
    rest = piece
    while width(rest, limits) > limits.line:
        cut = 0
        used = 0.0
        for index, ch in enumerate(rest):
            used += char_width(ch)
            if used > limits.line:
                break
            if can_break(rest[: index + 1], rest[index + 1 :]):
                cut = index + 1
        if not cut:  # a run with no legal break at all, such as a long number
            cut = max(1, int(limits.line))
        out.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        out.append(rest)
    return out


# -- layout ----------------------------------------------------------------


def _arrange(
    parts: Sequence[str], count: int, limit: float, measure: Callable[[str], float]
) -> list[str] | None:
    """Best split of *parts* over exactly *count* lines, or ``None`` if they overflow."""

    total = measure("".join(parts).strip())
    target = total / count
    infinity = float("inf")
    n = len(parts)
    # best[k][j]: cheapest way to put the first j parts on k lines.
    best = [[infinity] * (n + 1) for _ in range(count + 1)]
    back = [[0] * (n + 1) for _ in range(count + 1)]
    best[0][0] = 0.0
    for k in range(1, count + 1):
        for j in range(k, n + 1):
            for i in range(k - 1, j):
                if best[k - 1][i] == infinity:
                    continue
                line = "".join(parts[i:j]).strip()
                size = measure(line)
                if size > limit and j - i > 1:
                    continue
                cost = best[k - 1][i] + (size - target) ** 2
                if size > limit:
                    cost += 10_000
                if j < n:
                    # A line that ends a clause reads better than an even split.
                    if line and line[-1] in "、。，,.;:!?！？…」』）)":
                        cost -= (0.12 * target) ** 2
                    if k == 1 and size > target * 1.15:
                        cost += (0.1 * target) ** 2  # prefer the longer line below
                if cost < best[k][j]:
                    best[k][j] = cost
                    back[k][j] = i
    if best[count][n] >= 10_000:
        return None
    lines: list[str] = []
    j = n
    for k in range(count, 0, -1):
        i = back[k][j]
        lines.append("".join(parts[i:j]).strip())
        j = i
    return [line for line in reversed(lines) if line]


def wrap(text: str, lang: str, limits: Limits | None = None) -> list[str]:
    """Lay *text* out on as few balanced lines as it needs. Nothing is ever dropped.

    The line count in *limits* is a preference. Text that cannot fit gets
    slightly wider lines first, and one more line after that.
    """

    limits = limits or limits_for(lang)
    if limits.fullwidth or is_cjk(text):
        clean = "".join(line.strip() if is_cjk(line) else line.strip() + " " for line in text.splitlines()).strip()
        limits = limits if limits.fullwidth else limits_for("ja")
    else:
        clean = re.sub(rf"[^\S{_HARD_SPACES}]+", " ", text).strip()
    if not clean:
        return []

    def measure(value: str) -> float:
        return width(value, limits)

    if measure(clean) <= limits.prefer:
        return [clean]

    parts = [piece for phrase in phrases(clean, lang) for piece in _force_split(phrase, limits)]
    for count in range(1 if limits.prefer >= limits.line else 2, limits.lines + 1):
        if count <= len(parts):
            lines = _arrange(parts, count, limits.line, measure)
            if lines:
                return lines
    if limits.lines <= len(parts):
        lines = _arrange(parts, limits.lines, limits.line * 1.2, measure)
        if lines:
            return lines
    for count in range(limits.lines + 1, len(parts) + 1):
        lines = _arrange(parts, count, limits.line, measure)
        if lines:
            return lines
    # A word wider than a line, such as a long scream: only that one gets a
    # line it does not fit on.
    lines = [""]
    for part in parts:
        if lines[-1] and measure((lines[-1] + part).strip()) > limits.line:
            lines.append("")
        lines[-1] += part
    return [line.strip() for line in lines if line.strip()]
