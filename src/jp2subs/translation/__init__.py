"""Subtitle translation: on this computer, through an AI service, or with DeepL."""

from .base import Cancelled, Context, Provider, TranslationError, parse_glossary
from .engine import (
    DEEPL,
    LOCAL,
    OFFLINE,
    OPENAI,
    EngineInfo,
    available_engines,
    build_provider,
    is_translation_available,
    translate_document,
)
from .languages import LANGUAGES, SOURCE, Language, deepl_supported, get, resolve_many
from .lines import parse_numbered
from .memory import Memory
from .providers import DeepLProvider, LocalProvider, OfflineProvider, OpenAICompatibleProvider

__all__ = [
    "Cancelled",
    "Context",
    "DEEPL",
    "DeepLProvider",
    "EngineInfo",
    "LANGUAGES",
    "LOCAL",
    "Language",
    "LocalProvider",
    "Memory",
    "OFFLINE",
    "OPENAI",
    "OfflineProvider",
    "OpenAICompatibleProvider",
    "Provider",
    "SOURCE",
    "TranslationError",
    "available_engines",
    "build_provider",
    "deepl_supported",
    "get",
    "is_translation_available",
    "parse_glossary",
    "parse_numbered",
    "resolve_many",
    "translate_document",
]
