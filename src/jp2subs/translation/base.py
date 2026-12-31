"""What every translation engine takes in and gives back."""
from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from ..process import Cancelled
from .languages import Language

CancelCheck = Callable[[], bool]


class TranslationError(RuntimeError):
    """An engine could not translate; the message is meant for the user."""


@dataclass(frozen=True)
class Context:
    """What surrounds the lines being translated.

    Japanese leaves out who does what to whom, so a line on its own often cannot
    be translated correctly. The lines before it usually say.
    """

    #: Earlier lines with their translations, oldest first.
    before: tuple[tuple[str, str], ...] = ()
    #: Lines that come next, in Japanese.
    after: tuple[str, ...] = ()
    #: Names and terms the user fixed: Japanese to translation.
    glossary: tuple[tuple[str, str], ...] = ()
    #: One or two sentences about the work, from the user.
    synopsis: str = ""
    #: Seconds each line stays on screen, for engines that can keep it short.
    seconds: tuple[float, ...] = field(default=())

    def terms_for(self, lines: Sequence[str]) -> list[tuple[str, str]]:
        """Glossary entries that occur in *lines*; the rest would only distract."""

        text = "\n".join(map(bare, lines))
        return [(source, target) for source, target in self.glossary if source and bare(source) in text]


class Provider(Protocol):
    """Anything that can turn Japanese lines into another language.

    The result has one entry per input line, in order. An entry is empty when
    the input was blank or when that line could not be translated.
    """

    name: str
    #: How many lines to hand over at a time.
    batch_size: int

    def translate(
        self,
        lines: Sequence[str],
        target: Language,
        *,
        context: Context | None = None,
        is_cancelled: CancelCheck | None = None,
    ) -> list[str]: ...

    def recipe(self, names: Sequence[tuple[str, str]], synopsis: str) -> tuple:
        """What of all this shapes a translation. With another recipe, lines are translated anew."""

    def close(self) -> None:
        """Free whatever the engine holds: memory, a process, a connection."""


def check(is_cancelled: CancelCheck | None) -> None:
    if is_cancelled and is_cancelled():
        raise Cancelled


def pause(seconds: float, is_cancelled: CancelCheck | None) -> None:
    """Sleep in short steps, so Cancel does not have to wait for a rate limit."""

    until = time.monotonic() + seconds
    while (left := until - time.monotonic()) > 0:
        check(is_cancelled)
        time.sleep(min(0.25, left))


def bare(japanese: str) -> str:
    """The words without spaces and line breaks, which mean nothing in Japanese."""

    return "".join(japanese.split())


def blank_safe(lines: Sequence[str]) -> tuple[list[str], list[int]]:
    """Split out non-empty lines so engines never see empty input."""

    payload: list[str] = []
    indexes: list[int] = []
    for index, line in enumerate(lines):
        if line and line.strip():
            payload.append(line.strip())
            indexes.append(index)
    return payload, indexes


def parse_glossary(text: str) -> tuple[tuple[str, str], ...]:
    """Read ``Japanese = translation`` pairs, one per line."""

    pairs = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        for separator in ("=>", "→", "=", "\t", ":", "："):
            source, found, target = line.partition(separator)
            if found and source.strip() and target.strip():
                pairs.append((source.strip(), target.strip()))
                break
    return tuple(pairs)
