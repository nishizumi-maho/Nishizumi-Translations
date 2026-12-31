"""Translating numbered lines with a general language model.

The hard part is not the translation but getting exactly one line back for each
line sent. Models merge lines, skip them or number them afresh, and a subtitle
file where line 40 carries the text of line 41 is worse than one with a hole in
it. So every line travels with an id, answers are matched by id only, and
whatever is missing is asked for again in smaller pieces. A line that never
arrives stays empty and is reported; it is never filled with a neighbour.
"""
from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from ..linebreak import limits_for
from .base import CancelCheck, Context, blank_safe, check
from .chat import ChatClient, Refused, Truncated
from .languages import Language

SCHEMA: dict = {
    "type": "object",
    "properties": {
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "integer"}, "text": {"type": "string"}},
                "required": ["id", "text"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["lines"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """\
You translate the subtitles of a Japanese video into {language}.

The input is JSON. "lines" holds the lines to translate, in order. "before" holds earlier lines with the \
translation already in use, and "after" holds the lines that come next; use both to understand the scene. \
"glossary" fixes how names and terms are written.

Return one entry in "lines" for every entry you were given, with the same "id" and the translation in "text".

- Write what a person would say in {language} in that situation. Japanese leaves out who does what to whom: \
work it out from the lines around it.
- A sentence can run over several lines. Keep each line's share of it in that line, in an order that reads \
naturally from one subtitle to the next. Do not merge lines, and do not leave one empty.
- "limit" is about how many characters can be read while the line is on screen. Prefer the shorter wording \
when the meaning survives.
- The Japanese was written down by speech recognition. Where a word makes no sense, translate what was \
probably said.
- Keep how polite, rough or childish each speaker sounds.{honorifics}

Answer with the JSON object only: {{"lines": [{{"id": 1, "text": "..."}}]}}"""

_HONORIFICS = " Keep honorifics such as -san, -chan and -senpai."


@dataclass
class LineTranslator:
    """A :class:`~jp2subs.translation.base.Provider` on top of a chat model."""

    client: ChatClient
    name: str = "openai"
    batch_size: int = 25
    keep_honorifics: bool = True
    #: Ask for missing lines again. Off when the caller has a better way to.
    rescue: bool = True
    #: Lines given up on during the last call, as (Japanese, reason).
    failures: list[tuple[str, str]] = field(default_factory=list)

    def close(self) -> None:
        pass

    def recipe(self, names: Sequence[tuple[str, str]], synopsis: str) -> tuple:
        return self.name, self.client.model, self.keep_honorifics, names, synopsis

    def translate(
        self,
        lines: Sequence[str],
        target: Language,
        *,
        context: Context | None = None,
        is_cancelled: CancelCheck | None = None,
    ) -> list[str]:
        self.failures = []
        payload, indexes = blank_safe(lines)
        results = [""] * len(lines)
        if not payload:
            return results
        job = _Job(self, payload, indexes, target, context or Context(), is_cancelled)
        for number, text in job.solve(list(range(len(payload)))).items():
            results[indexes[number]] = text
        return results


class _Job:
    """One call to :meth:`LineTranslator.translate`, with everything it needs at hand."""

    def __init__(self, owner, payload, indexes, target, context, is_cancelled):
        self.owner: LineTranslator = owner
        self.payload: list[str] = payload
        self.indexes: list[int] = indexes
        self.target: Language = target
        self.context: Context = context
        self.is_cancelled: CancelCheck | None = is_cancelled
        self.done: dict[int, str] = {}

    def solve(self, wanted: list[int]) -> dict[int, str]:
        """Translate *wanted*, asking again in smaller pieces for whatever is missing."""

        check(self.is_cancelled)
        reason = "no translation came back"
        try:
            answers = self.ask(wanted)
        except Truncated:
            answers, reason = {}, "the answer was too long"
        except Refused as exc:
            answers, reason = {}, str(exc)
        self.done.update(answers)
        missing = [number for number in wanted if number not in answers]
        if not missing or not self.owner.rescue:
            return self.done
        if len(wanted) == 1:
            text = self.ask_plainly(wanted[0])
            if text:
                self.done[wanted[0]] = text
            else:
                self.owner.failures.append((self.payload[wanted[0]], reason))
            return self.done
        if len(missing) < len(wanted):
            return self.solve(missing)
        middle = len(wanted) // 2
        self.solve(wanted[:middle])
        return self.solve(wanted[middle:])

    # -- one request -------------------------------------------------------

    def ask(self, wanted: list[int]) -> dict[int, str]:
        body = {
            "glossary": dict(self.context.terms_for([self.payload[n] for n in wanted])),
            "before": self.before(wanted[0]),
            "lines": [self.entry(position, number) for position, number in enumerate(wanted, start=1)],
            "after": self.after(wanted[-1]),
        }
        if self.context.synopsis:
            body = {"about": self.context.synopsis, **body}
        system = SYSTEM_PROMPT.format(
            language=self.target.prompt_name, honorifics=_HONORIFICS if self.owner.keep_honorifics else ""
        )
        answer = self.owner.client.complete(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(body, ensure_ascii=False)},
            ],
            schema=SCHEMA,
            is_cancelled=self.is_cancelled,
        )
        found = parse_answer(answer)
        # Too many lines, or fewer with no gap, is what comes back from a model
        # that split or merged some and numbered the result: line 5 may be line 6.
        if set(found) != set(range(1, len(wanted) + 1)) and (
            max(found, default=0) > len(wanted) or min(found, default=1) < 1 or len(found) == max(found, default=0)
        ):
            return {}
        return {
            number: found[position]
            for position, number in enumerate(wanted, start=1)
            if acceptable(self.payload[number], found.get(position, ""), self.target)
        }

    def ask_plainly(self, number: int) -> str:
        """Last resort for a single line: no JSON, no context, just the sentence."""

        prompt = (
            f"Translate this Japanese subtitle into {self.target.prompt_name}. "
            f"Answer with the translation only.\n\n{self.payload[number]}"
        )
        try:
            text = self.owner.client.complete(
                [{"role": "user", "content": prompt}], is_cancelled=self.is_cancelled
            )
        except (Truncated, Refused):
            return ""
        text = " ".join(text.split()).strip('"“”')
        source = self.payload[number]
        return text if acceptable(source, text, self.target) and not declined(source, text) else ""

    # -- what goes into it -------------------------------------------------

    def entry(self, position: int, number: int) -> dict:
        """A line, numbered within its request: many models count from 1 whatever they are given."""

        seconds = self.context.seconds
        index = self.indexes[number]
        entry: dict = {"id": position, "ja": self.payload[number]}
        if index < len(seconds):
            limits = limits_for(self.target.code)
            entry["limit"] = max(12, min(int(limits.cue), int(seconds[index] * limits.cps)))
        return entry

    def before(self, first: int) -> list[dict]:
        pairs = [{"ja": source, "text": text} for source, text in self.context.before]
        pairs += [{"ja": self.payload[n], "text": self.done[n]} for n in range(first) if n in self.done]
        return pairs[-8:]

    def after(self, last: int) -> list[str]:
        return [*self.payload[last + 1 : last + 4], *self.context.after][:3]


# -- reading answers -------------------------------------------------------


def parse_answer(text: str) -> dict[int, str]:
    """Lines by id, from JSON when there is some, else from a numbered list."""

    for candidate in _json_candidates(text):
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        entries = data.get("lines") if isinstance(data, dict) else data
        if not isinstance(entries, list):
            continue
        found: dict[int, str] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            try:
                number = int(entry.get("id"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            value = entry.get("text", entry.get("translation", ""))
            # Two answers for one id means the numbering slipped: trust neither.
            found[number] = "" if number in found else " ".join(str(value or "").split())
        if found:
            return found
    return {
        index + 1: line for index, line in enumerate(parse_numbered(text, _highest_number(text))) if line
    }


def _json_candidates(text: str) -> list[str]:
    body = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", body, flags=re.DOTALL)
    candidates = [fenced.group(1)] if fenced else []
    candidates.append(body)
    for opening, closing in (("{", "}"), ("[", "]")):
        first, last = body.find(opening), body.rfind(closing)
        if 0 <= first < last:
            candidates.append(body[first : last + 1])
    return candidates


_NUMBERED = re.compile(r"^(\d+)\s*[.)\]:-]\s*(.*)$")


def _highest_number(text: str) -> int:
    numbers = [int(m.group(1)) for line in text.splitlines() if (m := _NUMBERED.match(line.strip()))]
    return min(max(numbers, default=0), 1000)


def parse_numbered(content: str, expected: int) -> list[str]:
    """Pull ``1. text`` lines out of a reply. Lines without a number are ignored.

    Guessing by position when the numbers are missing is what shifts a whole
    subtitle file by one, so it is not attempted.
    """

    results = [""] * expected
    for raw in (content or "").splitlines():
        match = _NUMBERED.match(raw.strip())
        if match and 0 < int(match.group(1)) <= expected:
            results[int(match.group(1)) - 1] = match.group(2).strip()
    return results


#: How models put it when they do not want to translate a line.
_DECLINE = re.compile(
    r"\b(?:can(?:no|['’])t|can not|unable to|not able to|won['’]t)(?!\s+you\b)\s+(?:\w+\s+){0,2}?"
    r"(?:assist (?:you )?(?:with|in)\b|help (?:you )?with (?:(?:that|this)\b|translat)|translate\b|comply with\b"
    r"|(?:provide|continue|offer|fulfill?|complete)\b.*\b(?:translation|request|content)\b)",
    re.IGNORECASE,
)
_ABOUT_THE_TASK = re.compile(r"\btranslat|\b(?:this|that) (?:request|content|text)\b", re.IGNORECASE)
#: Somebody who does not help or accept, in the Japanese itself.
_CANNOT_HELP = re.compile(
    r"断[らりるれろっわ]|(?:手伝|助け|助力|協力|力にな|役に立|手を貸|受け|応[じえ]|従)[^。！？!?、…]*"
    r"(?:な[いくかけ]|ね[えぇー]|ん(?:[。！？!?…]|$)|ませ[んぬ]|ぬ|ず|かね|無理)"
)


def declined(source: str, text: str) -> bool:
    """Whether *text* is a refusal to translate *source* and not its translation.

    Characters cannot help each other either, but then the Japanese says so.
    """

    return bool(_DECLINE.search(text)) and bool(_ABOUT_THE_TASK.search(text) or not _CANNOT_HELP.search(source))


def _kana(text: str) -> int:
    return sum(1 for ch in text if "\u3041" <= ch <= "\u30fa")


def acceptable(source: str, text: str, target: Language) -> bool:
    """Whether *text* can be a translation of *source* at all."""

    if not text.strip():
        return False
    if target.code != "ja" and _kana(text) > max(1, len(text) * 0.15):
        return False
    return len(text) <= 60 + len(source) * 12

