"""Turning recognised speech into subtitles people can read.

Whisper returns stretches of up to thirty seconds that start whenever the last
one ended. A subtitle has to appear when the voice does, hold at most two
lines, and change where a sentence or a breath does. The steps, in order:

1. every character gets a time, from the word times the engine gave;
2. the text is cut where a sentence ends or the voice pauses;
3. what is still too long is split between phrases, preferring pauses,
   commas and clause endings, with even halves;
4. fragments too short to read join their neighbour;
5. times are padded a little, kept apart, and never overlap.

No step drops text.
"""
from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

from .linebreak import NO_START, Limits, can_break, char_width, limits_for, phrases
from .models import MasterDocument, Meta, RawSegment, Segment, Transcript


@dataclass(frozen=True)
class Layout:
    """How subtitles are cut and timed. Times are in seconds."""

    #: Widest Japanese line, in full-width characters.
    line: float = 20
    lines: int = 2
    max_duration: float = 7.0
    #: Shorter than this is hard to read, so there is a reach for more time.
    min_duration: float = 0.83
    #: Two frames at 24 fps: enough to see that the subtitle changed.
    gap: float = 0.083
    #: Appear just before the voice, stay a moment after it.
    lead: float = 0.05
    hold: float = 0.4
    #: Gaps shorter than this flicker, so the earlier subtitle stays until the next.
    chain: float = 0.5
    #: A silence this long always starts a new subtitle.
    pause: float = 0.6

    @property
    def limits(self) -> Limits:
        return limits_for("ja", line=self.line, lines=self.lines)


@dataclass(slots=True)
class _Char:
    text: str
    start: float
    end: float


@dataclass
class _Block:
    """Characters that will share one subtitle."""

    chars: list[_Char]
    confidence: float | None = None
    note: str = ""

    @property
    def text(self) -> str:
        return "".join(ch.text for ch in self.chars).strip()

    @property
    def start(self) -> float:
        return self.chars[0].start

    @property
    def end(self) -> float:
        return self.chars[-1].end

    @property
    def width(self) -> float:
        return sum(char_width(ch.text) for ch in self.chars)


_SENTENCE_END = frozenset("。！？!?")
#: Endings after which a listener expects the sentence to go on.
_UNFINISHED = ("て", "で", "が", "を", "に", "は", "と", "も", "の", "、", "から", "けど", "ので", "し", "たり", "ば")
#: Of those, the ones that close a clause and make a good place to split.
_CLAUSE_END = ("て", "で", "が", "から", "けど", "けれど", "ので", "のに", "し", "ば", "たら", "なら", "と")

_FULLWIDTH = {"?": "？", "!": "！", ",": "、", ".": "。"}


def build_document(
    transcript: Transcript, *, source: str = "", layout: Layout | None = None
) -> MasterDocument:
    """Subtitles for a whole transcript."""

    layout = layout or Layout()
    segments = [
        Segment(
            id=index,
            start=cue[0],
            end=cue[1],
            ja_raw=block.text,
            confidence=block.confidence,
            note=block.note,
        )
        for index, (block, cue) in enumerate(_timed(_blocks(transcript, layout), layout), start=1)
    ]
    meta = Meta(
        source=source,
        tool_versions={transcript.engine or "asr": transcript.model},
        settings={"device": transcript.device, "line": f"{layout.line:g}", "lines": str(layout.lines)},
    )
    return MasterDocument(meta=meta, segments=segments)


# -- cutting ---------------------------------------------------------------


def _blocks(transcript: Transcript, layout: Layout) -> list[_Block]:
    from .asr.cleanup import speech_of

    speech = speech_of(transcript)
    blocks: list[_Block] = []
    for raw in transcript.segments:
        chars = _characters(raw)
        if not chars:
            continue
        note = _note(raw, speech)
        for part in _cut_sentences(chars, layout):
            blocks.append(_Block(part, raw.confidence, note))
    blocks = _join_fragments(blocks, layout)
    out: list[_Block] = []
    for block in blocks:
        out.extend(_split_long(block, layout))
    return _join_fragments(out, layout)


def _note(raw: RawSegment, speech) -> str:
    if speech is not None and speech.coverage(raw.start, raw.end) < 0.1:
        return "No voice was detected here"
    if raw.confidence is not None and raw.confidence < 0.5:
        return "Hard to hear"
    return ""


def _characters(raw: RawSegment) -> list[_Char]:
    """One entry per character, each with its share of the time."""

    chars: list[_Char] = []
    for word in raw.words:
        chars.extend(_spread(word.text, word.start, max(word.start, word.end)))
    spoken = "".join(ch.text for ch in chars)
    if "".join(spoken.split()) != "".join(raw.text.split()):
        # No word times, or they do not add up to the text: share the segment
        # out evenly and let the pauses at punctuation do what they can.
        chars = _spread(raw.text, raw.start, raw.end, pauses=True)
    return _trim(_normalize(chars))


def _spread(text: str, start: float, end: float, *, pauses: bool = False) -> list[_Char]:
    def weight(ch: str) -> float:
        if ch.isspace():
            return 0.0
        if pauses and ch in "、,":
            return 1.0
        if pauses and ch in "。！？!?":
            return 2.0
        return char_width(ch) if ch not in NO_START or ch in "ーぁぃぅぇぉっゃゅょァィゥェォッャュョ" else 0.0

    weights = [weight(ch) for ch in text]
    total = sum(weights) or 1.0
    out, position = [], start
    for ch, share in zip(text, weights, strict=True):
        step = (end - start) * share / total
        out.append(_Char(ch, position, position + step))
        position += step
    return out


def _is_japanese(ch: str) -> bool:
    return "\u3040" <= ch <= "\u30ff" or "\u4e00" <= ch <= "\u9fff" or ch in "々〆ヶ」』）"


def _join_dots(chars: list[_Char]) -> list[_Char]:
    """``...`` next to Japanese text is one mark, not three full stops."""

    out: list[_Char] = []
    index = 0
    while index < len(chars):
        end = index
        while end < len(chars) and chars[end].text == ".":
            end += 1
        around = [out[-1].text] if out else []
        around += [chars[end].text] if end < len(chars) else []
        if end - index > 1 and any(_is_japanese(ch) or ch in "？！?!。、" for ch in around):
            out.append(_Char("…", chars[index].start, chars[end - 1].end))
            index = end
        else:
            out += chars[index : max(end, index + 1)]
            index = max(end, index + 1)
    return out


def _normalize(chars: list[_Char]) -> list[_Char]:
    """Full-width punctuation after Japanese text, as a Japanese reader expects."""

    chars = _join_dots(chars)
    out: list[_Char] = []
    for index, ch in enumerate(chars):
        if unicodedata.category(ch.text)[0] == "C" and not ch.text.isspace():
            continue
        text = " " if ch.text.isspace() else ch.text
        if text == " " and out and out[-1].text == " ":
            continue
        if text in _FULLWIDTH and out and (_is_japanese(out[-1].text) or out[-1].text in "？！…"):
            following = chars[index + 1].text if index + 1 < len(chars) else ""
            if not (following.isascii() and following.isalnum()):
                text = _FULLWIDTH[text]
        out.append(_Char(text, ch.start, ch.end))
    return out


def _trim(chars: list[_Char]) -> list[_Char]:
    first, last = 0, len(chars)
    while first < last and chars[first].text == " ":
        first += 1
    while last > first and chars[last - 1].text == " ":
        last -= 1
    return chars[first:last]


def _cut_sentences(chars: list[_Char], layout: Layout) -> list[list[_Char]]:
    parts: list[list[_Char]] = []
    current: list[_Char] = []
    for index, ch in enumerate(chars):
        current.append(ch)
        following = chars[index + 1] if index + 1 < len(chars) else None
        if following is None:
            break
        pause = following.start - ch.end >= layout.pause and can_break(ch.text, following.text)
        ended = ch.text in _SENTENCE_END or (
            ch.text in "」』）)" and len(current) > 1 and current[-2].text in _SENTENCE_END
        )
        if pause or (ended and following.text not in NO_START and following.text not in "」』）)"):
            parts.append(current)
            current = []
    if current:
        parts.append(current)
    return [part for part in (_trim(part) for part in parts) if part]


def _split_long(block: _Block, layout: Layout) -> list[_Block]:
    """Cut one block into subtitles that fit, at the best phrase boundaries."""

    limits = layout.limits
    if block.width <= limits.cue and block.end - block.start <= layout.max_duration:
        return [block]

    text = "".join(ch.text for ch in block.chars)
    edges = [0]
    for phrase in phrases(text, "ja"):
        edges.append(edges[-1] + len(phrase))
    edges = _fine_edges(block, edges, limits.cue)
    count = len(edges)

    ideal = limits.cue * 0.75
    infinity = float("inf")
    best = [infinity] * count
    back = [0] * count
    best[0] = 0.0
    for j in range(1, count):
        for i in range(j - 1, -1, -1):
            piece = block.chars[edges[i] : edges[j]]
            size = sum(char_width(ch.text) for ch in piece)
            if size > limits.cue and j - i > 1:
                break
            duration = piece[-1].end - piece[0].start
            cost = best[i] + 1.0 + ((size - ideal) / ideal) ** 2 * 2
            if size < 6:
                cost += 2.0
            if duration > layout.max_duration:
                cost += (duration - layout.max_duration) * 4
            if j < count - 1:
                cost += _boundary_cost(block.chars, edges[j])
            if cost < best[j]:
                best[j], back[j] = cost, i
    cuts = []
    j = count - 1
    while j > 0:
        cuts.append((edges[back[j]], edges[j]))
        j = back[j]
    pieces = [_trim(block.chars[a:b]) for a, b in reversed(cuts)]
    return [_Block(piece, block.confidence, block.note) for piece in pieces if piece]


def _fine_edges(block: _Block, edges: list[int], widest: float) -> list[int]:
    """Add legal break points inside any single phrase wider than a subtitle."""

    out = [edges[0]]
    for a, b in zip(edges, edges[1:], strict=False):
        size = 0.0
        for index in range(a, b):
            size += char_width(block.chars[index].text)
            if size > widest * 0.9 and index + 1 < b:
                if can_break(block.chars[index].text, block.chars[index + 1].text) or size > widest:
                    out.append(index + 1)
                    size = 0.0
        out.append(b)
    return out


def _boundary_cost(chars: Sequence[_Char], position: int) -> float:
    before = "".join(ch.text for ch in chars[max(0, position - 3) : position]).strip()
    pause = chars[position].start - chars[position - 1].end
    cost = -min(2.0, max(0.0, pause) * 5)
    if before.endswith(("、", ",", "，")):
        cost -= 1.5
    elif before.endswith(("。", "！", "？", "」")):
        cost -= 2.0
    elif before.endswith(_CLAUSE_END):
        cost -= 0.6
    return cost


def _join_fragments(blocks: list[_Block], layout: Layout) -> list[_Block]:
    """Attach pieces nobody could read in time to the neighbour they belong to."""

    limits = layout.limits
    out: list[_Block] = []
    for block in blocks:
        if out:
            last = out[-1]
            gap = block.start - last.end
            fits = (
                last.width + block.width <= limits.cue and block.end - last.start <= layout.max_duration
            )
            flash = min(last.end - last.start, block.end - block.start) < 0.5 and gap < 0.35
            dangling = (
                last.text.endswith(_UNFINISHED)
                and gap < 0.3
                and last.width + block.width <= limits.cue * 0.75
            )
            if fits and (flash or dangling):
                joint = [_Char(" ", last.end, last.end)] if _needs_space(last.text, block.text) else []
                last.chars = [*last.chars, *joint, *block.chars]
                last.note = last.note or block.note
                if last.confidence is not None and block.confidence is not None:
                    last.confidence = min(last.confidence, block.confidence)
                continue
        out.append(_Block(list(block.chars), block.confidence, block.note))
    return out


def _needs_space(left: str, right: str) -> bool:
    return bool(left and right) and left[-1] not in "。、！？…」』）" and right[0] not in NO_START


# -- timing ----------------------------------------------------------------


def _timed(blocks: list[_Block], layout: Layout) -> list[tuple[_Block, tuple[float, float]]]:
    """Start and end of every subtitle: padded, readable, and never overlapping."""

    blocks = sorted(blocks, key=lambda block: block.start)
    starts: list[float] = []
    for block in blocks:
        start = max(0.0, block.start - layout.lead)
        if starts:
            start = max(start, starts[-1] + layout.gap + 0.1)
        starts.append(start)
    out = []
    for index, (block, start) in enumerate(zip(blocks, starts, strict=True)):
        ceiling = starts[index + 1] - layout.gap if index + 1 < len(blocks) else float("inf")
        end = max(block.end + layout.hold, start + layout.min_duration)
        if ceiling - end < layout.chain:
            end = ceiling
        end = min(end, start + max(layout.max_duration, block.end - block.start))
        end = max(end, start + 0.05)
        out.append((block, (round(start, 3), round(end, 3))))
    return out
