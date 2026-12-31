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
from .base import CancelCheck, Cancelled, Context, Provider, TranslationError, bare, parse_glossary
from .languages import Language, resolve_many
from .memory import Memory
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
    memory: Memory | None = None,
    again: bool = False,
    on_progress: Callable[[ProgressEvent], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    is_cancelled: CancelCheck | None = None,
) -> MasterDocument:
    """Fill ``segment.translations[code]`` for each requested language.

    A *provider* handed in stays open, so one loaded model can serve several
    calls; one made here is closed again.

    A language gets into the document when it is finished. Until then its lines
    are in *memory*, and lines that are in there already, made in the same way,
    are not translated a second time unless they are wanted *again*. What
    somebody corrected in the document by hand stays as it is, too.
    """

    languages = _as_languages(target_langs)
    if not languages:
        raise ValueError("Pick at least one target language.")
    if not doc.segments:
        return doc

    log = on_log or (lambda _line: None)
    memory = memory if memory is not None else Memory()
    memory.learn(doc)
    if glossary is None or synopsis is None:
        from ..config import load_config

        settings = (cfg or load_config()).translation
        glossary = settings.glossary if glossary is None else glossary
        synopsis = settings.synopsis if synopsis is None else synopsis
    terms, synopsis = parse_glossary(glossary), synopsis.strip()

    worker = provider or build_provider(engine, cfg, on_log=on_log)
    size = block_size or getattr(worker, "batch_size", 16)
    mark = _mark(worker, doc, terms, synopsis)
    jobs = []
    for language in languages:
        track = memory.track(language.code, mark, again=again)
        if again:  # what the document has is not to be taken for corrections from now on
            doc.meta.translated.pop(language.code, None)
        texts = memory.known(language.code, doc.segments)
        known = sum(text is not None for text in texts)
        if known:
            log(f"{known} of {len(texts)} lines are in {language.name} already, from an earlier run.")
        jobs.append((language, track, texts, _blocks(doc.segments, texts, size)))
    total = max(1, sum(len(blocks) for *_, blocks in jobs))
    completed = 0
    try:
        for language, track, texts, blocks in jobs:
            some_known = any(texts)
            tried = usable = 0
            # Answers wait here until one of them is of use. Blanks alone are
            # not progress, and must not be noted as if they were.
            waiting: list[tuple[Segment, str]] = []
            for start, end in blocks:
                if is_cancelled and is_cancelled():
                    raise Cancelled
                block = doc.segments[start:end]
                context = Context(
                    before=_history(doc.segments, texts, start),
                    after=tuple(item.ja_raw for item in doc.segments[end : end + 3]),
                    glossary=terms,
                    synopsis=synopsis,
                    seconds=tuple(item.duration for item in block),
                )
                translated = worker.translate(
                    [item.ja_raw for item in block], language, context=context, is_cancelled=is_cancelled
                )
                waiting += zip(block, translated, strict=True)
                texts[start:end] = translated
                usable += sum(map(bool, translated))
                tried += sum(any(ch.isalpha() for ch in item.ja_raw) for item in block)
                last = (start, end) == blocks[-1]
                if not usable and (tried >= _GIVE_UP_AFTER or tried and last and not some_known):
                    raise TranslationError(
                        f"None of the first {tried} lines came back as {language.name}. Try another model or translator."
                    )
                if usable or last:
                    for segment, text in waiting:
                        track.add(segment, text)
                    waiting.clear()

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
            for segment, text in zip(doc.segments, texts, strict=True):
                segment.translations[language.code] = text or ""
            doc.meta.translated[language.code] = mark
            _report_gaps(doc, language, log)
    finally:
        if provider is None:
            worker.close()

    if on_progress:
        on_progress(ProgressEvent("Translate", stage_percent("Translate", 1), "Translation complete"))
    return doc


def _mark(worker: Provider, doc: MasterDocument, terms: Sequence[tuple[str, str]], synopsis: str) -> str:
    """Stands for everything that makes one translation of this file differ from another."""

    text = "".join(bare(segment.ja_raw) for segment in doc.segments)
    names = [pair for pair in terms if bare(pair[0]) in text]
    recipe = worker.recipe(names, synopsis) if hasattr(worker, "recipe") else (worker.name, names, synopsis)
    # The number changes when the prompts do and old translations should not be kept.
    return hashlib.sha256(json.dumps([1, *recipe], ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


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


def _blocks(segments: Sequence[Segment], texts: Sequence[str | None], size: int) -> list[tuple[int, int]]:
    """The lines without a text, in runs of at most *size* that end at a scene change when one is near."""

    blocks = []
    start = 0
    while start < len(segments):
        if texts[start] is not None:
            start += 1
            continue
        end = start + 1
        while end < min(start + size, len(segments)) and texts[end] is None:
            end += 1
        for index in range(end, start + size // 2, -1):
            if index < len(segments) and segments[index].start - segments[index - 1].end >= _SCENE_GAP:
                end = index
                break
        blocks.append((start, end))
        start = end
    return blocks


def _history(segments: Sequence[Segment], texts: Sequence[str | None], start: int) -> tuple[tuple[str, str], ...]:
    """Recent lines of the same scene that are already translated."""

    out: list[tuple[str, str]] = []
    index = start
    while index > 0 and len(out) < 8:
        if index < len(segments) and segments[index].start - segments[index - 1].end >= _SCENE_GAP:
            break
        index -= 1
        text = texts[index]
        if text:
            out.append((segments[index].ja_raw, text))
    return tuple(reversed(out))


def _report_gaps(doc: MasterDocument, language: Language, log: Callable[[str], None]) -> None:
    remark = f"Not translated into {language.name}"
    empty = 0
    for segment in doc.segments:
        if segment.ja_raw.strip() and not segment.translations[language.code].strip():
            segment.note = segment.note or remark
            empty += 1
        elif segment.note == remark:
            segment.note = ""
    if empty:
        log(f"{empty} line(s) could not be translated into {language.name}; they are marked for review.")


def _as_languages(values: Iterable[str] | Sequence[Language]) -> list[Language]:
    items = list(values or [])
    if items and isinstance(items[0], Language):
        return list(items)  # type: ignore[arg-type]
    return resolve_many([str(item) for item in items])
