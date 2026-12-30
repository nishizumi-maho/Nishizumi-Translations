"""Services and local programs the app knows how to talk to.

Model names and prices go stale, so everything that can change is in this one
table. It was checked against each provider's documentation on 2026-12-22.
Every field stays editable in Settings.
"""
from __future__ import annotations

import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from ..runtime import download


@dataclass(frozen=True)
class Preset:
    key: str
    name: str
    base_url: str
    #: Suggested model. Empty for local programs, which list their own.
    model: str = ""
    #: A stronger, more expensive choice from the same service.
    better_model: str = ""
    needs_key: bool = True
    note: str = ""
    extras: dict[str, Any] = field(default_factory=dict)
    temperature: float | None = None

    @property
    def is_local(self) -> bool:
        return download.is_local(self.base_url)


OPENAI = "openai"
GEMINI = "gemini"
OPENROUTER = "openrouter"
OLLAMA = "ollama"
LM_STUDIO = "lmstudio"
CUSTOM = "custom"

PRESETS: tuple[Preset, ...] = (
    Preset(
        OPENAI,
        "OpenAI",
        "https://api.openai.com/v1",
        model="gpt-6-luna",
        better_model="gpt-6.1-terra",
        # Translating a line needs no deliberation, and reasoning is billed.
        extras={"reasoning_effort": "none", "store": False},
        note="A 25-minute episode costs well under a cent with the suggested model.",
    ),
    Preset(
        GEMINI,
        "Google Gemini",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        model="gemini-3.5-flash-lite",
        better_model="gemini-helium",
        note="Has a free tier. Google uses what you send on the free tier to improve its products.",
    ),
    Preset(
        OPENROUTER,
        "OpenRouter",
        "https://openrouter.ai/api/v1",
        model="openai/gpt-6-luna",
        extras={"reasoning_effort": "none", "provider": {"require_parameters": True}},
        note="One key for models from many companies.",
    ),
    Preset(
        OLLAMA,
        "Ollama (on this computer)",
        "http://localhost:11434/v1",
        needs_key=False,
        temperature=0.2,
        note="Nothing leaves your computer. Start Ollama and pull a model first.",
    ),
    Preset(
        LM_STUDIO,
        "LM Studio (on this computer)",
        "http://localhost:1234/v1",
        needs_key=False,
        temperature=0.2,
        note="Nothing leaves your computer. Load a model and start its local server first.",
    ),
    Preset(
        CUSTOM,
        "Another service",
        "",
        needs_key=False,
        temperature=0.2,
        note="Any server that speaks the OpenAI chat API.",
    ),
)

_BY_KEY = {item.key: item for item in PRESETS}

#: OpenAI models that stop answering on 14 January 2027, and what OpenAI names
#: as their replacement.
RETIRED_OPENAI_MODELS = {
    "gpt-4o-mini": "gpt-6-luna",
    "gpt-4o": "gpt-6-luna",
    "gpt-4.1": "gpt-6-luna",
    "gpt-4.1-mini": "gpt-6-luna",
}


def get(key: str) -> Preset:
    return _BY_KEY.get(key, _BY_KEY[CUSTOM])


def for_url(base_url: str) -> Preset:
    """The preset an address belongs to, or the custom one."""

    host = urllib.parse.urlsplit(base_url or "").netloc.lower().replace("127.0.0.1", "localhost")
    for item in PRESETS:
        if item.base_url and urllib.parse.urlsplit(item.base_url).netloc.lower() == host:
            return item
    return _BY_KEY[CUSTOM]


# -- finding local programs ------------------------------------------------


@dataclass(frozen=True)
class LocalServer:
    """A translation-capable program found running on this computer."""

    name: str
    base_url: str
    models: tuple[str, ...] = ()
    needs_key: bool = False


#: Name, port. All of them list their models at ``/v1/models``.
_LOCAL_PORTS = (
    ("Ollama", 11434),
    ("LM Studio", 1234),
    ("KoboldCpp", 5001),
    ("Lemonade", 13305),
    ("llama.cpp", 9931),
    ("llama.cpp", 8080),
)


def find_local_servers(*, timeout: float = 0.6) -> list[LocalServer]:
    """Programs answering on their usual ports. Nothing is started or changed."""

    import urllib.error

    from .chat import list_models

    def probe(entry: tuple[str, int]) -> LocalServer | None:
        name, port = entry
        base_url = f"http://127.0.0.1:{port}/v1"
        try:
            return LocalServer(name, base_url, tuple(list_models(base_url, timeout=timeout)))
        except urllib.error.HTTPError as exc:
            return LocalServer(name, base_url, needs_key=True) if exc.code == 401 else None
        except Exception:  # noqa: BLE001 - nothing there, or something that is not an AI server
            return None

    with ThreadPoolExecutor(max_workers=len(_LOCAL_PORTS)) as pool:
        return [found for found in pool.map(probe, _LOCAL_PORTS) if found]
