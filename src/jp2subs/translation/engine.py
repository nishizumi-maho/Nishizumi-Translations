"""Chooses a translation back-end and runs it over a master document."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from ..models import MasterDocument, Segment
from ..progress import ProgressEvent, stage_percent
from ..runtime import catalog, store
from ..runtime.manager import manager
from . import presets
from .base import CancelCheck, Cancelled, Context, Provider, TranslationError, parse_glossary
from .languages import Language, resolve_many
from .providers import DeepLProvider, LocalProvider, OfflineProvider, OpenAICompatibleProvider

LOCAL = "local"
OPENAI = "openai"
DEEPL = "deepl"
#: The NLLB model of earlier versions, listed only where it is still installed.
OFFLINE = "offline"

#: Lines without one usable answer after which a translator is not going to work.
_GIVE_UP_AFTER = 10

#: A pause this long usually means a new scene, where earlier lines stop helping.
_SCENE_GAP = 30.0


@dataclass(frozen=True)
class EngineInfo:
    key: str
    name: str
    description: str
    ready: bool
    reason: str = ""
    needs_key: bool = False


def available_engines(cfg=None) -> list[EngineInfo]:
    """Every engine, with whether it is usable right now and why not."""

    from ..config import load_config

    cfg = cfg or load_config()
    settings = cfg.translation

    problem = _local_problem()
    engines = [
        EngineInfo(
            key=LOCAL,
            name="AI translator on this computer",
            description="Uses the dialogue around each line. Free, and nothing leaves your computer.",
            ready=not problem,
            reason=problem,
        )
    ]

    preset = presets.get(settings.preset)
    address = settings.address
    reason = ""
    if not address:
        reason = "Enter the address of the service in Settings."
    elif preset.needs_key and not settings.key_for(preset.key):
        reason = f"Add your {preset.name} key in Settings."
    elif not (settings.model or preset.model):
        reason = "Choose a model in Settings."
    engines.append(
        EngineInfo(
            key=OPENAI,
            name=preset.name if preset.key != presets.CUSTOM else "Another AI service",
            description=f"{settings.model or preset.model or 'No model chosen'}. {preset.note}".strip(),
            ready=not reason,
            reason=reason,
            needs_key=preset.needs_key,
        )
    )

    has_key = bool(settings.key_for("deepl"))
    engines.append(
        EngineInfo(
            key=DEEPL,
            name="DeepL",
            description="Natural everyday phrasing. Your lines are sent to DeepL.",
            ready=has_key,
            reason="" if has_key else "Add a DeepL key in Settings.",
            needs_key=True,
        )
    )
    if manager.has_translation_model():
        engines.append(
            EngineInfo(
                key=OFFLINE,
                name="NLLB-200 (earlier version)",
                description="Translates line by line without context. For non-commercial use only.",
                ready=True,
            )
        )
    return engines


def _local_problem() -> str:
    if store.unreachable():
        return store.unreachable()
    if not catalog.can_run(catalog.GGUF):
        return "It exists for 64-bit Windows only so far. Ollama or LM Studio do the same; choose one in Settings."
    if manager.llama_server() is None:
        return "Install the graphics card engine on the Components page."
    if manager.translator_file() is None:
        return "Install an AI translator on the Components page."
    return ""


def is_translation_available(cfg=None) -> tuple[bool, str]:
    """Whether at least one engine can run, and why not when none can."""

    engines = available_engines(cfg)
    if any(engine.ready for engine in engines):
        return True, ""
    return False, "No translation engine is ready. " + engines[0].reason


def build_provider(engine: str, cfg=None, *, on_log: Callable[[str], None] | None = None) -> Provider:
    """Construct the provider named by ``engine``, or raise a helpful error."""

    from ..config import load_config

    cfg = cfg or load_config()
    settings = cfg.translation
    choice = (engine or settings.provider or LOCAL).strip().lower()

    if choice == DEEPL:
        return DeepLProvider(api_key=settings.key_for("deepl"), keep_honorifics=settings.keep_honorifics)

    if choice == OPENAI:
        preset = presets.get(settings.preset)
        model = settings.model or preset.model
        if not model:
            raise TranslationError("Choose a model for the translation service in Settings.")
        return OpenAICompatibleProvider(
            api_key=settings.key_for(preset.key),
            base_url=settings.address,
            model=model,
            extras=preset.extras,
            temperature=preset.temperature,
            # Small local models lose track of long lists.
            batch_size=12 if preset.is_local else 25,
            keep_honorifics=settings.keep_honorifics,
        )

    if choice == OFFLINE:
        model_dir = manager.translation_model_path()
        if not model_dir:
            raise TranslationError(
                "The NLLB translator is not installed. Use the AI translator instead: add it on the "
                "Components page, or run 'jp2subs components install translator'."
            )
        return OfflineProvider(model_dir=model_dir)

    if choice != LOCAL:
        raise TranslationError(f"Unknown translation engine '{engine}'. Use local, openai or deepl.")
    binary = manager.llama_server()
    found = manager.translator_file(settings.local_model)
    if binary is None or found is None:
        raise TranslationError(f"The AI translator is not installed. {_local_problem()}")
    component, path = found
    return LocalProvider(
        binary=binary,
        model=path,
        scene=component.batch,
        cpu_only=not cfg.app.prefer_gpu,
        keep_honorifics=settings.keep_honorifics,
        on_log=on_log,
    )


def translate_document(
    doc: MasterDocument,
    target_langs: Iterable[str] | Sequence[Language],
    *,
    engine: str = LOCAL,
    provider: Provider | None = None,
    block_size: int | None = None,
    cfg=None,
    glossary: str | None = None,
    synopsis: str | None = None,
    on_progress: Callable[[ProgressEvent], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    is_cancelled: CancelCheck | None = None,
) -> MasterDocument:
    """Fill ``segment.translations[code]`` for each requested language.

    A *provider* handed in stays open, so one loaded model can serve several
    calls; one made here is closed again.

    Each language is listed in ``doc.meta.unfinished`` until the caller has put
    it into a file and takes it off. One that is listed there already, from a
    run that broke off, continues where that stopped.
    """

    languages = _as_languages(target_langs)
    if not languages:
        raise ValueError("Pick at least one target language.")
    if not doc.segments:
        return doc

    log = on_log or (lambda _line: None)
    if glossary is None or synopsis is None:
        from ..config import load_config

        settings = (cfg or load_config()).translation
        glossary = settings.glossary if glossary is None else glossary
        synopsis = settings.synopsis if synopsis is None else synopsis
    terms = parse_glossary(glossary)

    worker = provider or build_provider(engine, cfg, on_log=on_log)
    size = block_size or getattr(worker, "batch_size", 16)
    mark = _mark(worker, terms, synopsis)
    work = {}
    for language in languages:
        done = _done_before(doc, language, mark)
        if done:
            log(f"{done} of {len(doc.segments)} lines are in {language.name} already, from the run before.")
        work[language.code] = [(done + start, done + end) for start, end in _blocks(doc.segments[done:], size)]
    total = max(1, sum(map(len, work.values())))
    completed = 0
    try:
        for language in languages:
            doc.ensure_translation_key(language.code)
            tried = usable = 0
            for start, end in work[language.code]:
                if is_cancelled and is_cancelled():
                    raise Cancelled
                block = doc.segments[start:end]
                context = Context(
                    before=_history(doc.segments, start, language),
                    after=tuple(item.ja_raw for item in doc.segments[end : end + 3]),
                    glossary=terms,
                    synopsis=synopsis.strip(),
                    seconds=tuple(item.duration for item in block),
                )
                translated = worker.translate(
                    [item.ja_raw for item in block], language, context=context, is_cancelled=is_cancelled
                )
                for segment, text in zip(block, translated, strict=True):
                    segment.translations[language.code] = text
                doc.meta.unfinished[language.code] = f"{mark}:{end}"
                usable += sum(map(bool, translated))
                tried += sum(any(ch.isalpha() for ch in item.ja_raw) for item in block)
                if not usable and (tried >= _GIVE_UP_AFTER or tried and end == len(doc.segments)):
                    raise TranslationError(
                        f"None of the first {tried} lines came back as {language.name}. Try another model or translator."
                    )

                completed += 1
                if on_progress:
                    on_progress(
                        ProgressEvent(
                            stage="Translate",
                            percent=stage_percent("Translate", completed / total),
                            message=f"Translating to {language.name}...",
                            detail=f"{end}/{len(doc.segments)} lines · {language.name}",
                        )
                    )
            _report_gaps(doc, language, log)
    finally:
        if provider is None:
            worker.close()

    if on_progress:
        on_progress(ProgressEvent("Translate", stage_percent("Translate", 1), "Translation complete"))
    return doc


def _mark(worker: Provider, terms: Sequence[tuple[str, str]], synopsis: str) -> str:
    """Stands for everything that makes one translation differ from another."""

    model = getattr(getattr(worker, "client", None), "model", "") or getattr(worker, "model", "")
    parts = [worker.name, str(model), getattr(worker, "keep_honorifics", True), list(terms), synopsis.strip()]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def _done_before(doc: MasterDocument, language: Language, mark: str) -> int:
    """How many lines from the start an interrupted run got through, in the same way as this one would."""

    before, _, done = doc.meta.unfinished.get(language.code, "").partition(":")
    return min(int(done), len(doc.segments)) if before == mark and done.isdigit() else 0


def try_out(engine: str, cfg=None) -> str:
    """Translate one line, to find out whether an engine's settings work."""

    from ..config import load_config

    cfg = cfg or load_config()
    language = (resolve_many(cfg.translation.target_languages) or resolve_many(["en"]))[0]
    provider = build_provider(engine, cfg)
    try:
        answer = provider.translate(["今日はいい天気ですね。"], language)[0]
    finally:
        provider.close()
    if not answer:
        raise TranslationError("The service answered, but not with a translation. Try another model.")
    return answer


def _blocks(segments: Sequence[Segment], size: int) -> list[tuple[int, int]]:
    """Runs of at most *size* lines, ending at a scene change when one is near."""

    blocks = []
    start = 0
    while start < len(segments):
        end = min(start + size, len(segments))
        for index in range(end, start + size // 2, -1):
            if index < len(segments) and segments[index].start - segments[index - 1].end >= _SCENE_GAP:
                end = index
                break
        blocks.append((start, end))
        start = end
    return blocks


def _history(segments: Sequence[Segment], start: int, language: Language) -> tuple[tuple[str, str], ...]:
    """Recent lines of the same scene that are already translated."""

    out: list[tuple[str, str]] = []
    index = start
    while index > 0 and len(out) < 8:
        if index < len(segments) and segments[index].start - segments[index - 1].end >= _SCENE_GAP:
            break
        index -= 1
        text = segments[index].translations.get(language.code, "")
        if text:
            out.append((segments[index].ja_raw, text))
    return tuple(reversed(out))


def _report_gaps(doc: MasterDocument, language: Language, log: Callable[[str], None]) -> None:
    empty = [s for s in doc.segments if s.ja_raw.strip() and not s.translations.get(language.code, "").strip()]
    for segment in empty:
        segment.note = segment.note or f"Not translated into {language.name}"
    if empty:
        log(f"{len(empty)} line(s) could not be translated into {language.name}; they are marked for review.")


def _as_languages(values: Iterable[str] | Sequence[Language]) -> list[Language]:
    items = list(values or [])
    if items and isinstance(items[0], Language):
        return list(items)  # type: ignore[arg-type]
    return resolve_many([str(item) for item in items])
