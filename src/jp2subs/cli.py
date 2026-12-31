"""Command line for jp2subs.

``jp2subs run video.mkv --to en`` does what the app does. The other commands
expose the single steps, the downloads and the settings.
"""
from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.progress import BarColumn, Progress, TaskProgressColumn, TextColumn
from rich.prompt import Prompt
from rich.table import Table

from . import __version__, asr, audio, config, diagnostics, io, keystore, romanizer, subtitles, video
from .models import MasterDocument
from .paths import (
    coerce_workdir,
    default_workdir_for_input,
    normalize_input_path,
    plan_workdirs,
    strip_quotes,
    workdir_for,
)
from .pipeline import JobResult, PipelineCallbacks, PipelineJob, PipelineRunner
from .process import Cancelled
from .runtime import catalog as runtime_catalog
from .runtime import store as runtime_store
from .runtime import updater
from .runtime.manager import manager as component_manager

app = typer.Typer(
    add_completion=False,
    help="Japanese audio and video, turned into subtitles.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)
components_app = typer.Typer(add_completion=False, no_args_is_help=True, help="Download and manage models and tools.")
keys_app = typer.Typer(add_completion=False, no_args_is_help=True, help="Keep API keys for translation services.")
deps_app = typer.Typer(add_completion=False, hidden=True)

app.add_typer(components_app, name="components")
app.add_typer(keys_app, name="keys")
app.add_typer(deps_app, name="deps")
#: A path that is broken over two lines cannot be copied or read by a script.
console = Console(soft_wrap=True)

# -- options shared by several commands ------------------------------------

ModelOption = Annotated[
    str, typer.Option("--model", "--model-size", help="Speech model from 'components list', or the path of your own.")
]
DeviceOption = Annotated[str, typer.Option("--device", help="auto, gpu or cpu.")]
FormatOption = Annotated[str, typer.Option("--fmt", "--format", help="Subtitle format: srt, vtt or ass.")]
ToOption = Annotated[str, typer.Option("--to", help="Translate into these languages, e.g. en,pt-BR.")]
EngineOption = Annotated[str, typer.Option("--engine", help="Translation engine: local, openai or deepl.")]
RomajiOption = Annotated[bool, typer.Option("--romaji/--no-romaji", help="Also write a romaji track.")]
BilingualOption = Annotated[bool, typer.Option("--bilingual", help="Also write each translation with Japanese below it.")]
VadOption = Annotated[bool | None, typer.Option("--vad/--no-vad", help="Leave long stretches without speech out.")]
LevelOption = Annotated[bool, typer.Option("--level", help="Lift quiet voices before listening.")]
BeamOption = Annotated[int | None, typer.Option("--beam-size", min=1, max=20, help="Search width of the recogniser.")]
AgainOption = Annotated[bool, typer.Option("--again", "--force", help="Listen and translate again, even when that is saved.")]
BesideOption = Annotated[bool, typer.Option("--next-to-video", help="Also put the subtitles next to the video.")]
VerboseOption = Annotated[bool, typer.Option("--verbose", "-v", help="Show every step.")]
MonoOption = Annotated[bool, typer.Option("--mono", hidden=True, help="Has no effect; audio is always mixed to mono.")]


# -- output ----------------------------------------------------------------


def _shown(path: str | Path) -> str:
    """A path or other foreign text, safe from Rich reading ``[v2]`` as a style."""

    return f"[bold]{escape(str(path))}[/bold]"


def _mention(line: str) -> None:
    """Something about the result that should not go unnoticed."""

    console.print(f"[yellow]{escape(line)}[/yellow]")


def _fail(message: str) -> typer.Exit:
    console.print(f"[red]{escape(message)}[/red]")
    return typer.Exit(code=1)


@contextmanager
def _progress(label: str):
    """A bar plus the callback that moves it. Takes download and pipeline events alike."""

    bar = Progress(
        TextColumn("[bold blue]{task.description}", markup=True),
        BarColumn(),
        TaskProgressColumn(),
        TextColumn("{task.fields[detail]}", markup=False),
        console=console,
    )
    task = bar.add_task(escape(label), total=100, detail="")

    def update(event) -> None:
        detail = getattr(event, "detail", "") or ""
        if event.percent < 0:
            bar.update(task, total=None, detail=detail)
        else:
            bar.update(task, total=100, completed=event.percent, detail=detail)

    with bar:
        yield update


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"jp2subs {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    version: Annotated[
        bool, typer.Option("--version", "-V", callback=_version_callback, is_eager=True, help="Show the version and exit.")
    ] = False,
) -> None:
    config.load_config()
    for notice in config.take_notices():
        console.print(f"[yellow]{escape(notice)}[/yellow]")


# -- the whole job ---------------------------------------------------------


def _codes(raw: str) -> list[str]:
    """Language codes from ``en,pt-BR``, refusing the ones nobody knows."""

    from .translation import get

    codes = []
    for item in raw.replace(";", ",").split(","):
        if not item.strip():
            continue
        language = get(item)
        if language is None:
            raise typer.BadParameter(
                f"'{item.strip()}' is not a language this app knows. Run 'jp2subs languages' to see the codes."
            )
        if language.code not in codes and language.code != "ja":
            codes.append(language.code)
    return codes


def _format(fmt: str) -> str:
    chosen = (fmt or config.load_config().defaults.subtitle_format).lower().lstrip(".")
    if chosen not in subtitles.FORMATS:
        raise typer.BadParameter(f"'{fmt}' is not a subtitle format. Use srt, vtt or ass.")
    return chosen


def _device(device: str) -> str:
    chosen = (device or ("auto" if config.load_config().app.prefer_gpu else "cpu")).lower()
    if chosen not in ("auto", "gpu", "cuda", "cpu"):
        raise typer.BadParameter("The device must be auto, gpu or cpu.")
    return chosen


def _speech_model(name: str) -> str:
    """The model asked for, or the one from the settings when that can run here."""

    return name or component_manager.model_or_default(config.load_config().defaults.model_size)


def _make_job(source: Path, workdir: Path, **choices) -> PipelineJob:
    """A job from the settings, with what was given on the command line on top."""

    cfg = config.load_config()
    defaults = cfg.defaults
    job = PipelineJob(
        source=source,
        workdir=workdir,
        fmt=_format(choices.pop("fmt", "")),
        model_size=_speech_model(choices.pop("model", "")),
        device=_device(choices.pop("device", "")),
        beam_size=choices.pop("beam_size", None) or defaults.beam_size,
        vad=defaults.vad if (vad := choices.pop("vad", None)) is None else vad,
        level_audio=choices.pop("level", False) or defaults.level_audio,
        line_length=defaults.line_length,
        max_lines=defaults.max_lines,
        best_of=defaults.best_of,
        patience=defaults.patience,
        length_penalty=defaults.length_penalty,
        threads=defaults.threads,
        compute_type=defaults.compute_type,
        extra_asr_args=defaults.extra_asr_args,
        translate_engine=choices.pop("engine", "") or cfg.translation.provider,
        copy_next_to_video=choices.pop("next_to_video", False) or cfg.app.copy_next_to_video,
    )
    job.target_languages = choices.pop("to", [])
    job.translate = bool(job.target_languages)
    for name, value in choices.items():
        setattr(job, name, value)
    return job


def _run_jobs(jobs: Sequence[PipelineJob], *, verbose: bool = False) -> list[JobResult]:
    """Process a queue with a progress bar, then say what came of it."""

    results: list[JobResult] = []
    for number, job in enumerate(jobs, start=1):
        name = Path(job.source or "").name
        label = f"{number}/{len(jobs)} {name}" if len(jobs) > 1 else name
        with _progress(label) as update:

            def log(line: str) -> None:
                if verbose:
                    console.print(line, style="dim", markup=False, highlight=False)

            runner = PipelineRunner(PipelineCallbacks(on_stage_progress=update, on_log=log))
            results += runner.run_all([job])
        _report(results[-1])
        if job.translate_again and results[-1].renewed and results[-1].problems:
            _mention(_WITHOUT_AGAIN)
    return results


_WITHOUT_AGAIN = "Leave --again out next time, or it starts from the beginning."


def _report(result: JobResult) -> None:
    for path in result.outputs:
        console.print(f"[green]Wrote[/green] {_shown(path)}")
    for problem in result.problems:
        console.print(f"[red]{escape(problem)}[/red]")
    for remark in result.remarks:
        console.print(f"[yellow]{escape(remark)}[/yellow]")
    if result.notes:
        console.print(f"{len(result.notes)} line(s) worth checking; they are marked in {io.DEFAULT_MASTER_NAME}.")


def _finish(results: Sequence[JobResult]) -> None:
    """Exit with an error when anything that was asked for is missing."""

    if len(results) > 1:
        good = sum(1 for item in results if not item.problems)
        console.print(f"{good} of {len(results)} files finished without problems.")
    if any(item.problems for item in results):
        raise typer.Exit(code=1)


@app.command()
def run(
    files: Annotated[list[Path], typer.Argument(help="Audio or video files.")],
    to: ToOption = "",
    engine: EngineOption = "",
    bilingual: BilingualOption = False,
    romaji: RomajiOption = False,
    fmt: FormatOption = "",
    model: ModelOption = "",
    device: DeviceOption = "",
    vad: VadOption = None,
    level: LevelOption = False,
    beam_size: BeamOption = None,
    track: Annotated[int, typer.Option(help="Audio track to listen to, from 1. 0 finds the Japanese one.")] = 0,
    workdir: Annotated[Path | None, typer.Option(help="Folder for the results. Default: _jobs next to each file.")] = None,
    next_to_video: BesideOption = False,
    again: AgainOption = False,
    verbose: VerboseOption = False,
):
    """Turn audio or video into subtitles: listen, translate and export."""

    sources = [normalize_input_path(str(item)) for item in files]
    missing = [item for item in sources if not item.is_file()]
    if missing:
        raise _fail(f"File not found: {missing[0]}")
    folders = [workdir_for(sources[0], workdir)] if workdir and len(sources) == 1 else plan_workdirs(sources, workdir)
    jobs = [
        _make_job(
            source,
            folder,
            to=_codes(to),
            engine=engine,
            bilingual=bilingual,
            generate_romaji=romaji,
            fmt=fmt,
            model=model,
            device=device,
            vad=vad,
            level=level,
            beam_size=beam_size,
            audio_track=track - 1 if track > 0 else None,
            next_to_video=next_to_video,
            transcribe_again=again,
            translate_again=again,
        )
        for source, folder in zip(sources, folders, strict=True)
    ]
    _finish(_run_jobs(jobs, verbose=verbose))


@app.command()
def batch(
    input_dir: Annotated[Path, typer.Argument(help="Folder to look through, including the folders in it.")],
    ext: Annotated[str, typer.Option(help="Only these extensions, e.g. mp4,mkv. Default: everything readable.")] = "",
    to: ToOption = "",
    engine: EngineOption = "",
    bilingual: BilingualOption = False,
    romaji: RomajiOption = False,
    fmt: FormatOption = "",
    model: ModelOption = "",
    device: DeviceOption = "",
    vad: VadOption = None,
    level: LevelOption = False,
    beam_size: BeamOption = None,
    workdir: Annotated[Path | None, typer.Option(help="Folder for the results. Default: _jobs next to each file.")] = None,
    next_to_video: BesideOption = False,
    again: AgainOption = False,
    verbose: VerboseOption = False,
    mono: MonoOption = False,
):
    """Process every media file in a folder. One that fails does not stop the rest."""

    del mono
    wanted = {item.strip().lower().lstrip(".") for item in ext.split(",") if item.strip()}
    sources = sorted(
        path
        for path in Path(input_dir).rglob("*")
        if path.is_file()
        and "_jobs" not in path.parts
        and (path.suffix.lower().lstrip(".") in wanted if wanted else audio.is_supported(path))
    )
    if not sources:
        raise _fail("No media files found.")
    jobs = [
        _make_job(
            source,
            folder,
            to=_codes(to),
            engine=engine,
            bilingual=bilingual,
            generate_romaji=romaji,
            fmt=fmt,
            model=model,
            device=device,
            vad=vad,
            level=level,
            beam_size=beam_size,
            next_to_video=next_to_video,
            transcribe_again=again,
            translate_again=again,
        )
        for source, folder in zip(sources, plan_workdirs(sources, workdir), strict=True)
    ]
    _finish(_run_jobs(jobs, verbose=verbose))


# -- single steps ----------------------------------------------------------


@app.command()
def ingest(input_path: Path, workdir: Annotated[Path, typer.Option()] = Path("workdir"), mono: MonoOption = False):
    """Extract the Japanese speech track of a file."""

    del mono
    console.print(f"Audio ready at {_shown(audio.ingest_media(input_path, workdir))}")


@app.command()
def transcribe(
    input_path: Path,
    workdir: Annotated[Path, typer.Option()] = Path("workdir"),
    model: ModelOption = "",
    device: DeviceOption = "",
    vad: VadOption = None,
    temperature: Annotated[float | None, typer.Option(help="Fixed sampling temperature, for experiments.")] = None,
    beam_size: BeamOption = None,
):
    """Recognise speech and write master.json."""

    defaults = config.load_config().defaults
    sound = None
    if audio.is_video(input_path):
        sound = audio.ingest_media(input_path, workdir, name=f"jp2subs-{os.getpid()}.wav")
    try:
        with _progress(input_path.name) as update:
            doc = asr.transcribe_audio(
                sound or input_path,
                model_size=_speech_model(model),
                vad_filter=defaults.vad if vad is None else vad,
                temperature=temperature,
                beam_size=beam_size or defaults.beam_size,
                device=_device(device),
                on_progress=update,
            )
    finally:
        if sound:
            sound.unlink(missing_ok=True)
    doc.meta.source = str(input_path.absolute())
    master_path = io.master_path_from_workdir(workdir)
    io.save_master(doc, master_path)
    console.print(f"{len(doc.segments)} subtitle(s) saved to {_shown(master_path)}")


@app.command()
def romanize(
    master: Path,
    workdir: Annotated[Path | None, typer.Option(help="Default: the folder of the master file.")] = None,
    fmt: FormatOption = "",
):
    """Write a romaji track from a master.json."""

    from .translation import parse_glossary

    doc = io.load_master(master)
    romanizer.romanize_segments(doc, names=parse_glossary(config.load_config().translation.glossary))
    kind = _format(fmt)
    _write_track(doc, (workdir or master.parent) / f"subs_romaji.{kind}", kind, "romaji")
    io.save_master(doc, master)


def _write_track(doc: MasterDocument, path: Path, kind: str, lang: str, above: str | None = None) -> None:
    kept = subtitles.update_subtitles(doc, path, kind, lang, above)
    console.print(f"[green]Wrote[/green] {_shown(path)}")
    if kept:
        console.print(f"[yellow]{escape(path.name)} had been changed; that version is kept as {escape(kept.name)}[/yellow]")


@app.command()
def languages():
    """List the languages subtitles can be translated into."""

    from .translation import LANGUAGES

    table = Table()
    table.add_column("Code")
    table.add_column("Language")
    table.add_column("DeepL")
    for language in LANGUAGES:
        if language.code != "ja":
            table.add_row(language.code, language.name, "yes" if language.deepl else "")
    console.print(table)


@app.command()
def translate(
    master: Annotated[Path | None, typer.Argument(help="A master.json from an earlier run.")] = None,
    to: ToOption = "",
    engine: EngineOption = "",
    fmt: FormatOption = "",
    workdir: Annotated[Path | None, typer.Option(help="Default: the folder of the master file.")] = None,
    bilingual: BilingualOption = False,
    glossary: Annotated[Path | None, typer.Option(help="File with 'Japanese = translation' lines.")] = None,
    synopsis: Annotated[str | None, typer.Option(help="What the video is about, to help the translator.")] = None,
    again: Annotated[bool, typer.Option("--again", help="Translate again, even when that is saved.")] = False,
    list_languages: Annotated[bool, typer.Option("--list-languages", hidden=True)] = False,
):
    """Translate a master.json and write the subtitles."""

    from .translation import Memory, resolve_many, translate_document

    if list_languages:
        languages()
        return
    targets = resolve_many(_codes(to))
    if master is None or not targets:
        raise typer.BadParameter("Give a master.json and at least one language, e.g. --to en,pt-BR.")

    doc = io.load_master(master)
    chosen = engine or config.load_config().translation.provider
    names = ", ".join(language.name for language in targets)
    console.print(f"Translating {len(doc.segments)} line(s) into {names} with [bold]{escape(chosen)}[/bold]")
    memory = Memory(master.parent / io.TRANSLATIONS_NAME)
    if again:  # noted first, so that no old text is taken for a correction of a new one
        memory.learn(doc)
        for language in targets:
            doc.meta.translated.pop(language.code, None)
        io.save_master(doc, master)
    keep = io.now_and_then(lambda: memory.keep(_mention))
    try:
        with _progress("Translating") as update:

            def report(event) -> None:
                update(event)
                keep()

            translate_document(
                doc,
                targets,
                engine=chosen,
                glossary=glossary.read_text(encoding="utf-8-sig") if glossary else None,
                synopsis=synopsis,
                memory=memory,
                again=again,
                on_progress=report,
                on_log=lambda line: console.print(line, style="dim", markup=False, highlight=False),
            )
    except Exception:
        lines = {language.name: memory.count(language.code, doc.segments) for language in targets}
        if any(lines.values()) and memory.keep(_mention):
            for name, count in lines.items():
                if 0 < count < len(doc.segments):
                    _mention(f"{name}: {count} of {len(doc.segments)} lines are done. Run it again and it continues from there.")
            if again:
                _mention(_WITHOUT_AGAIN)
        raise
    finally:
        # Keeps the lines and languages that did arrive before a failure.
        memory.keep(_mention)
        io.save_master(doc, master)

    kind = _format(fmt)
    folder = workdir or master.parent
    for language in targets:
        _write_track(doc, folder / f"subs_{language.code}.{kind}", kind, language.code)
        if bilingual:
            _write_track(doc, folder / f"subs_{language.code}_bilingual.{kind}", kind, "ja", language.code)
    io.save_master(doc, master)


@app.command()
def export(
    master: Path,
    fmt: FormatOption = "",
    lang: Annotated[str, typer.Option(help="Language to write: ja, romaji or a translated one.")] = "ja",
    above: Annotated[str, typer.Option(help="Show this language above the main one.")] = "",
    out: Annotated[Path | None, typer.Option(help="Output file. Default: subs_<language> next to the master file.")] = None,
    workdir: Annotated[Path | None, typer.Option(help="Default: the folder of the master file.")] = None,
):
    """Write a subtitle file from a master.json."""

    doc = io.load_master(master)
    for code in filter(None, (lang, above)):
        if code != "ja" and doc.segments and not any(segment.text(code) for segment in doc.segments):
            raise _fail(f"{master.name} has no '{code}' text. Run 'jp2subs translate' or 'jp2subs romanize' first.")
    kind = _format(out.suffix if out and out.suffix and not fmt else fmt)
    if out:
        console.print(f"[green]Wrote[/green] {_shown(subtitles.write_subtitles(doc, out, kind, lang, above or None))}")
        return
    # subs_en_bilingual is what the app calls English above Japanese.
    both = f"{above}_bilingual" if lang == "ja" else f"{above}_{lang}_bilingual"
    name = f"subs_{both if above else lang}"
    _write_track(doc, (workdir or master.parent) / f"{name}.{kind}", kind, lang, above or None)
    io.save_master(doc, master)


# -- videos ----------------------------------------------------------------


def _codec(name: str) -> str:
    """``gpu`` picks the graphics card's H.264 encoder when there is one that works."""

    if name.lower() not in ("gpu", "auto"):
        return name
    found = next((item for item in video.available_encoders() if item.hardware), None)
    if found is None:
        console.print("[yellow]No hardware encoder works here; encoding on the processor.[/yellow]")
    return found.codec if found else "libx264"


def _on_fraction(update) -> Callable[[float], None]:
    from .progress import ProgressEvent

    return lambda share: update(ProgressEvent("Encode", round(share * 100), ""))


@app.command()
def softcode(
    video_path: Path,
    subtitle: Annotated[list[Path], typer.Argument(help="One or more subtitle files. The first is shown by default.")],
    out_dir: Annotated[Path | None, typer.Option(help="Output folder")] = None,
    container: Annotated[str, typer.Option(case_sensitive=False, help="mkv or mp4")] = "mkv",
    same_name: Annotated[bool, typer.Option(help="Name the output after the video")] = False,
    suffix: Annotated[str | None, typer.Option(help="Text before the extension")] = None,
    lang: Annotated[str | None, typer.Option(help="Language code. Default: from the file name")] = None,
    out: Annotated[Path | None, typer.Option(help="Exact output path")] = None,
    verbose: VerboseOption = False,
):
    """Embed subtitles as selectable tracks, without touching picture or sound."""

    container = container.lower()
    target = video.build_out_path(video_path, subtitle[0], out_dir, same_name, suffix, container, "softcode", out)
    tracks = [video.SubtitleTrack.from_file(path, lang if len(subtitle) == 1 else None) for path in subtitle]
    with _progress(video_path.name) as update:
        target = video.mux(
            video_path, tracks, target, container, on_progress=_on_fraction(update), on_log=_mention
        )
    console.print(f"[green]Wrote[/green] {_shown(target)}")


@app.command()
def hardcode(
    video_path: Path,
    subtitle: Path,
    out_dir: Annotated[Path | None, typer.Option(help="Output folder")] = None,
    same_name: Annotated[bool, typer.Option(help="Name the output after the video")] = False,
    suffix: Annotated[str | None, typer.Option(help="Text before the extension")] = ".hard",
    container: Annotated[str, typer.Option(case_sensitive=False, help="mp4 or mkv")] = "mp4",
    codec: Annotated[str, typer.Option(help="Video encoder, or 'gpu' to use the graphics card")] = "libx264",
    crf: Annotated[int | None, typer.Option(help="Quality; lower is better. Default: what suits the encoder")] = None,
    preset: Annotated[str, typer.Option(help="Encoder preset")] = "",
    font: Annotated[str | None, typer.Option(help="Font name")] = None,
    style: Annotated[list[str] | None, typer.Option(help="ASS style override as KEY=VALUE; repeatable")] = None,
    fonts_dir: Annotated[Path | None, typer.Option(help="Folder with extra fonts")] = None,
    out: Annotated[Path | None, typer.Option(help="Exact output path")] = None,
    verbose: VerboseOption = False,
):
    """Draw subtitles into the picture. Encodes the video again."""

    target = video.build_out_path(video_path, subtitle, out_dir, same_name, suffix, container, "hardcode", out)
    with _progress(video_path.name) as update:
        target = video.run_ffmpeg_burn(
            video_path,
            subtitle,
            target,
            _codec(codec),
            crf,
            preset,
            font=font,
            styles=_style_overrides(style),
            fonts_dir=fonts_dir,
            on_progress=_on_fraction(update),
            on_log=_mention,
        )
    console.print(f"[green]Wrote[/green] {_shown(target)}")


def _style_overrides(style: list[str] | None) -> dict[str, str] | None:
    if not style:
        return None
    pairs = [item.partition("=") for item in style]
    if any(not found for _key, found, _value in pairs):
        raise typer.BadParameter("Style overrides must look like KEY=VALUE.")
    return {key.strip(): value.strip() for key, _found, value in pairs}


@app.command()
def sidecar(
    video_path: Path,
    subtitle: Path,
    out_dir: Annotated[Path | None, typer.Option(help="Output folder")] = None,
    same_name: Annotated[bool, typer.Option(help="Name the copy after the video, as players expect")] = False,
    out: Annotated[Path | None, typer.Option(help="Exact output path")] = None,
):
    """Copy a subtitle to where a player looks for it."""

    target = video.build_out_path(video_path, subtitle, out_dir, same_name, None, None, "sidecar", out)
    console.print(f"[green]Wrote[/green] {_shown(video.copy_sidecar(video_path, subtitle, target))}")


@app.command(name="mux-soft", hidden=True)
def mux_soft_cmd(video_path: Path, subs_path: Path, out: Annotated[Path, typer.Option()] = Path("out.mkv")):
    """Older name of 'softcode'."""

    console.print(f"[green]Wrote[/green] {_shown(video.mux_soft(video_path, subs_path, out))}")


@app.command(hidden=True)
def burn(
    video_path: Path,
    subs_path: Path,
    out: Annotated[Path, typer.Option()] = Path("out_hard.mp4"),
    codec: Annotated[str, typer.Option()] = "libx264",
    crf: Annotated[int | None, typer.Option()] = None,
    font: Annotated[str | None, typer.Option()] = None,
    style: Annotated[list[str] | None, typer.Option()] = None,
    fonts_dir: Annotated[Path | None, typer.Option()] = None,
):
    """Older name of 'hardcode'."""

    result = video.burn_subs(video_path, subs_path, out, _codec(codec), crf, font, _style_overrides(style), fonts_dir)
    console.print(f"[green]Wrote[/green] {_shown(result)}")


# -- components ------------------------------------------------------------


def _resolve_component_key(name: str) -> str:
    """Accept 'ffmpeg', 'engine', 'large-v3' or a full 'ggml:large-v3' key."""

    raw = (name or "").strip().lower()
    if not raw:
        raise typer.BadParameter("Component name is required.")
    if runtime_catalog.component(raw):
        return raw

    engine = runtime_catalog.engine_component()
    aliases = {
        "ffmpeg": "tool:ffmpeg",
        "engine": engine.key if engine else "",
        "gpu": engine.key if engine else "",
        "cuda": "accel:cuda",
        "translator": runtime_catalog.recommended_translation_key(),
        "translation": runtime_catalog.recommended_translation_key(),
        "translator-light": runtime_catalog.translation_models()[-1].key,
        "translator-large": runtime_catalog.translation_models()[0].key,
    }
    if raw in aliases and runtime_catalog.component(aliases[raw]):
        return aliases[raw]

    # The same model comes in two formats; offer the one this machine runs best.
    formats = [f"ggml:{raw}", raw]
    if runtime_catalog.preferred_engine() != runtime_catalog.GGML:
        formats.reverse()
    for alias in formats:
        model = runtime_catalog.model_for_alias(alias)
        if model:
            return model.key

    known = ", ".join(item.key for item in runtime_catalog.all_components())
    raise typer.BadParameter(f"Unknown component '{name}'. Available: {known}")


def _install_with_progress(key: str) -> None:
    """Install a component and whatever it cannot run without."""

    for item in component_manager.needed_for(key):
        with _progress(item.name) as update:
            component_manager.install(item.key, on_progress=update)
        console.print(f"[green]Installed[/green] {escape(item.name)}")


@components_app.command("search")
def components_search(
    query: Annotated[str, typer.Argument(help="Words to search for, or an owner/model id")] = "whisper japanese",
    limit: Annotated[int, typer.Option(help="How many results to show")] = 15,
):
    """Search Hugging Face for Whisper models this app can run."""

    from .runtime import search as model_search

    console.print(f"Searching Hugging Face for {_shown(query)}...")
    results = model_search.search_models(query, limit=limit)
    if not results:
        raise _fail("Nothing this app can run matched. Try 'faster-whisper', 'ct2' or 'ggml' in the query.")

    table = Table(title=f"{len(results)} usable model(s)")
    table.add_column("Repository")
    table.add_column("Runs on")
    table.add_column("Size", justify="right")
    table.add_column("Downloads", justify="right")
    table.add_column("Installed")
    for item in results:
        found = runtime_catalog.custom_model(item.repo_id, engine=item.engine)
        installed = component_manager.is_installed(found.key)
        table.add_row(
            escape(item.repo_id),
            found.engine_label,
            runtime_store.human_size(item.size),
            f"{item.downloads:,}",
            "[green]yes[/green]" if installed else "",
        )
    console.print(table)
    console.print("Install one with: [bold]jp2subs components install <repository>[/bold]")


@components_app.command("list")
def components_list():
    """Show everything that can be installed, and what is."""

    shown = [*runtime_catalog.all_components(), *component_manager.custom_components()]
    shown += [item for item in component_manager.installed_models() if item.retired]
    table = Table(title=f"Components in {escape(str(runtime_store.data_dir()))}")
    # Never shortened: the key is what the other commands want typed.
    table.add_column("Key", no_wrap=True, min_width=max(len(item.key) for item in shown))
    for column in ("Name", "Status", "Size", "Notes"):
        table.add_column(column)
    for status in component_manager.statuses(shown):
        item = status.component
        size = f"~{runtime_store.human_size(item.size)}"
        if status.installed:
            state, size = "[green]installed[/green]", runtime_store.human_size(status.size)
        elif status.damaged:
            state = "[red]damaged, install again[/red]"
        elif status.partial:
            state = f"[yellow]{runtime_store.human_size(status.partial)} downloaded, install to continue[/yellow]"
        else:
            state = "[dim]not installed[/dim]"
        notes = [text for text, on in (("required", item.required), ("recommended", item.recommended)) if on]
        notes += ["no longer offered"] if item.retired else []
        table.add_row(escape(item.key), escape(item.name), state, size, ", ".join(notes) or item.engine_label)
    console.print(table)
    total = component_manager.total_size()
    console.print(f"Using {runtime_store.human_size(total)} on disk." if total else "Nothing downloaded yet.")


@components_app.command("install")
def components_install(
    name: Annotated[
        str,
        typer.Argument(help="ffmpeg, engine, translator, cuda, a model name, or a Hugging Face owner/model id"),
    ],
):
    """Download and install a component. An interrupted download continues where it stopped."""

    if "/" not in name:
        _install_with_progress(_resolve_component_key(name))
        return
    found = component_manager.describe_repository(name.strip("/"))
    console.print(f"Installing {_shown(found.repo_id)} ({runtime_store.human_size(found.size)})")
    for item in component_manager.needed_for(found.key, component=found):
        with _progress(item.name) as update:
            component_manager.install(item.key, component=item, on_progress=update)
        console.print(f"[green]Installed[/green] {escape(item.name)}")


def _installed_key(name: str, *, partial: bool = True) -> str:
    """The key of something on disk, including models found through search and unfinished downloads."""

    wanted = name.strip().lower()
    for item in component_manager.custom_components():
        if wanted in (item.repo_id.lower(), item.key.lower(), item.model_alias.lower()):
            return item.key
    if "/" in name:
        raise typer.BadParameter(f"'{name}' is not installed.")
    # A model has two formats. What counts here is which one is on disk, not
    # which one suits this computer.
    twins = [runtime_catalog.model_for_alias(alias) for alias in (f"ggml:{wanted}", wanted)]
    candidates = [item.key for item in twins if item] or [_resolve_component_key(name)]
    here = [
        key for key in dict.fromkeys(candidates)
        if (status := component_manager.status(key))
        and (status.installed or status.damaged or (partial and status.partial))
    ]  # fmt: skip
    if len(here) > 1:
        raise typer.BadParameter(f"'{name}' is installed twice. Say which one: {' or '.join(here)}.")
    if not here:
        raise typer.BadParameter(f"'{name}' is not installed.")
    return here[0]


@components_app.command("remove")
def components_remove(name: Annotated[str, typer.Argument(help="A name or key from 'components list'")]):
    """Delete an installed component."""

    key = _installed_key(name)
    component_manager.uninstall(key)
    console.print(f"[green]Removed[/green] {escape(key)}")


@components_app.command("verify")
def components_verify(
    name: Annotated[str, typer.Argument(help="A name or key. Default: everything that is installed")] = "",
):
    """Read the downloaded files again and compare them with their published hashes."""

    installed = [status for status in component_manager.statuses() if status.installed or status.damaged]
    keys = [_installed_key(name, partial=False)] if name else [status.key for status in installed]
    damaged = False
    for key in keys:
        wrong = component_manager.verify(key)
        damaged = damaged or bool(wrong)
        if wrong is None:
            verdict = "[dim]not checked: installed by an earlier version, which kept nothing to compare with[/dim]"
        else:
            verdict = f"[red]damaged: {escape(', '.join(wrong))}[/red]" if wrong else "[green]intact[/green]"
        console.print(f"{escape(key)}: {verdict}")
    if damaged:
        console.print("Install the damaged ones again to repair them.")
        raise typer.Exit(code=1)


@components_app.command("path")
def components_path():
    """Print the folder where downloaded components live."""

    typer.echo(str(runtime_store.data_dir()))


@components_app.command("location")
def components_location(
    folder: Annotated[str, typer.Argument(help="Folder to install models and tools into.")] = "",
    move: Annotated[
        bool, typer.Option("--move/--no-move", help="Carry what is already installed to the new folder.")
    ] = True,
    default: Annotated[bool, typer.Option("--default", help="Go back to the standard per-user folder.")] = False,
):
    """Show or change where models and tools are installed."""

    if not folder and not default:
        _print_location()
        return

    location = _move_components(None if default else strip_quotes(folder), move=move)
    console.print(f"[green]Components now live in[/green] {_shown(location)}")


def _move_components(target: str | None, *, move: bool) -> Path:
    from .runtime.download import Progress as DownloadProgress

    with _progress("Moving components") as update:

        def on_progress(moved: int, total: int, detail: str) -> None:
            update(DownloadProgress(label="", percent=int(moved * 100 / total) if total else 0, detail=detail))

        try:
            done = component_manager.relocate(target, move=move, on_progress=on_progress)
        except ValueError as exc:
            raise _fail(str(exc)) from exc
    for remark in done.remarks():
        _mention(remark)
    return done.location


def _print_location() -> None:
    """Where components live today, and how much room that drive has left."""

    console.print(f"Install location: {_shown(runtime_store.data_dir())}")
    if runtime_store.env_override():
        console.print(f"Set by {runtime_store.ENV_DATA_DIR}.")
    elif runtime_store.is_custom_location():
        console.print(f"Chosen by you, recorded in {_shown(runtime_store.location_file())}.")
    else:
        console.print("Standard per-user folder.")
    used = component_manager.total_size()
    free = runtime_store.human_size(runtime_store.free_space())
    console.print(f"{runtime_store.human_size(used)} used, {free} free" if used else f"Nothing downloaded yet, {free} free")
    console.print("Change it with: [bold]jp2subs components location D:\\jp2subs[/bold]")


# -- keys ------------------------------------------------------------------

_SERVICES = ("deepl", "openai", "gemini", "openrouter", "custom")


def _service(name: str) -> str:
    chosen = name.strip().lower()
    if chosen not in _SERVICES:
        raise typer.BadParameter(f"Unknown service '{name}'. Use one of: {', '.join(_SERVICES)}.")
    return chosen


@keys_app.command("set")
def keys_set(service: Annotated[str, typer.Argument(help=", ".join(_SERVICES))]):
    """Store a key. It is asked for, so it does not end up in the shell history."""

    chosen = _service(service)
    keystore.put(chosen, typer.prompt(f"{chosen} key", hide_input=True))
    console.print(f"[green]Stored[/green] the {chosen} key in {_shown(keystore.path())}")


@keys_app.command("list")
def keys_list():
    """Show which services have a key. The keys themselves are never shown."""

    for service in _SERVICES:
        where = "from the environment" if keystore.is_from_environment(service) else "stored"
        console.print(f"{service:12} {where if keystore.get(service) else '-'}")


@keys_app.command("remove")
def keys_remove(service: Annotated[str, typer.Argument(help=", ".join(_SERVICES))]):
    """Forget a stored key."""

    chosen = _service(service)
    keystore.put(chosen, None)
    console.print(f"[green]Removed[/green] the {chosen} key")


# -- setup, updates and health ---------------------------------------------


@app.command()
def setup(
    model: Annotated[str, typer.Option(help="Speech model to install. Default: the recommended one. 'none' skips it.")] = "",
    translator: Annotated[bool, typer.Option("--translator", help="Also install the AI translator (large download).")] = False,
    cuda: Annotated[bool, typer.Option("--cuda", "--gpu", help="Also install NVIDIA's libraries for faster-whisper.")] = False,
    data_dir: Annotated[str, typer.Option(help="Install models and tools here instead of the default folder.")] = "",
):
    """Install everything a first run needs: FFmpeg, the engine and a speech model."""

    if data_dir:
        console.print(f"Installing into {_shown(_move_components(strip_quotes(data_dir), move=True))}")

    if config.detect_ffmpeg(config.load_config().ffmpeg_path):
        console.print("[green]FFmpeg is already available.[/green]")
    else:
        _install_with_progress("tool:ffmpeg")

    ready = component_manager.ready_models()
    if model.strip().lower() == "none":
        console.print("Skipping the speech model.")
    elif ready and not model:
        console.print(f"[green]Speech model already there:[/green] {escape(', '.join(label for _name, label in ready))}")
    else:
        _install_missing(_resolve_component_key(model) if model else runtime_catalog.recommended_model_key())

    if translator:
        _install_missing(runtime_catalog.recommended_translation_key())
    if cuda:
        pack = runtime_catalog.cuda_component()
        if pack:
            _install_missing(pack.key)
        else:
            console.print("[yellow]The NVIDIA libraries are only offered on 64-bit Windows.[/yellow]")
    console.print("\n[bold green]Setup complete.[/bold green] Run [bold]jp2subs ui[/bold] to open the app.")


def _install_missing(key: str) -> None:
    if all(component_manager.is_installed(item.key) for item in component_manager.needed_for(key)):
        console.print(f"[green]{escape(key)} is already installed.[/green]")
    else:
        _install_with_progress(key)


@app.command()
def update(
    install: Annotated[bool, typer.Option("--install", help="Download the new release and start the installer.")] = False,
    prerelease: Annotated[bool, typer.Option("--prerelease", help="Consider pre-releases too.")] = False,
):
    """Check whether a newer release is available."""

    release = updater.check_for_updates(include_prerelease=prerelease)
    if not release:
        console.print(f"[green]jp2subs {__version__} is the latest version.[/green]")
        return

    console.print(f"[bold]Version {escape(release.version)} is available[/bold] (you have {__version__}).")
    console.print(escape(release.html_url))
    if release.notes:
        console.print(f"\n{release.notes.strip()[:1500]}\n", markup=False)
    if not install:
        console.print("Run [bold]jp2subs update --install[/bold] to download and install it.")
        return
    if not release.has_installer:
        raise _fail("This release has no installer for your platform. Download it from the page above.")

    with _progress(release.asset_name) as show:
        path = updater.download_update(release, on_progress=show)
    console.print(f"Downloaded and verified {_shown(path)}")
    updater.launch_installer(path)
    console.print("The installer has been started. Close jp2subs so it can finish.")


@app.command()
def doctor(
    report: Annotated[bool, typer.Option("--report", help="Print a text report to paste into a bug report.")] = False,
):
    """Check that everything a run needs is there and works."""

    if report:
        typer.echo(diagnostics.report())
        return
    found = diagnostics.checks()
    for item in found:
        mark = {True: "[green]ok[/green]     ", False: "[red]problem[/red]", None: "[dim]not set up[/dim]"}[item.ok]
        console.print(f"{mark}  [bold]{escape(item.name)}[/bold]  {escape(item.detail)}")
        if item.fix and item.ok is not True:
            console.print(f"          {escape(item.fix)}", style="dim")
    if any(item.ok is False for item in found):
        raise typer.Exit(code=1)
    console.print("[green]Everything needed is in place.[/green]")


@deps_app.command("doctor")
def deps_doctor():
    """Older name of 'jp2subs doctor'."""

    doctor()


# -- guided runs -----------------------------------------------------------


def _choose(label: str, options: Sequence[tuple[str, str]], default: int = 1) -> str:
    """Ask for one of several numbered options. Returns the value behind it."""

    for number, (_value, text) in enumerate(options, start=1):
        console.print(f"  [bold]{number}[/bold] {escape(text)}")
    while True:
        answer = strip_quotes(Prompt.ask(label, default=str(default), console=console))
        if answer.isdigit() and 0 < int(answer) <= len(options):
            return options[int(answer) - 1][0]
        console.print("[red]Type one of the numbers above.[/red]")


def _ask_path(label: str) -> Path:
    value = Prompt.ask(label, default="", show_default=False, console=console).strip()
    return normalize_input_path(value or _open_file_picker())


def _open_file_picker() -> str:
    try:
        import tkinter as tk
        import tkinter.filedialog as dialog

        root = tk.Tk()
        root.withdraw()
        try:
            return dialog.askopenfilename(title="Choose a file")
        finally:
            root.destroy()
    except Exception:  # noqa: BLE001 - no display, or Tk is not part of this Python
        return ""


@app.command()
def wizard(
    open_workdir: Annotated[bool, typer.Option("--open-workdir", help="Open the output folder when done")] = False,
):
    """Answer a few questions to process one file."""

    console.print("[bold]One file, step by step[/bold]\n")
    source = _ask_path("Audio or video file (Enter opens a file picker)")
    if not source.is_file():
        raise _fail(f"File not found: {source}")
    ready = component_manager.ready_models()
    if not ready:
        raise _fail("No speech model is installed. Run 'jp2subs setup' first.")

    folder = strip_quotes(Prompt.ask("Output folder", default=str(default_workdir_for_input(source)), console=console))
    workdir = workdir_for(source, coerce_workdir(folder))
    model = ready[0][0]
    if len(ready) > 1:
        preferred = _speech_model("")
        start = next((n for n, (name, _label) in enumerate(ready, start=1) if name == preferred), 1)
        model = _choose("Speech model", ready, start)
    romaji = _choose("Romaji track", [("n", "no"), ("y", "yes")]) == "y"
    targets, engine = _ask_translation()
    fmt = _choose("Subtitle format", [(item, item.upper()) for item in subtitles.FORMATS])
    finish = "subtitles"
    if audio.is_video(source):
        finish = _choose(
            "Result",
            [
                ("subtitles", "subtitle files"),
                ("mux", "also a copy of the video with the subtitles embedded"),
                ("burn", "also a copy of the video with the subtitles in the picture"),
            ],
        )

    job = _make_job(source, workdir, to=targets, engine=engine, generate_romaji=romaji, fmt=fmt, model=model)
    results = _run_jobs([job])
    if results[0].outputs and finish != "subtitles":
        _finish_video(source, results[0], finish)
    if open_workdir:
        _open_in_file_manager(workdir)
    _finish(results)


def _ask_translation() -> tuple[list[str], str]:
    from .translation import available_engines

    ready = [engine for engine in available_engines() if engine.ready]
    if not ready:
        console.print("[dim]No translator is set up, so the subtitles stay in Japanese.[/dim]")
        return [], ""
    while True:
        try:
            targets = _codes(Prompt.ask("Translate into, e.g. en,pt-BR (Enter: no)", default="", show_default=False, console=console))
            break
        except typer.BadParameter as exc:
            console.print(f"[red]{escape(exc.message)}[/red]")
    if not targets or len(ready) == 1:
        return targets, ready[0].key
    return targets, _choose("Translator", [(engine.key, engine.name) for engine in ready])


def _finish_video(source: Path, result: JobResult, finish: str) -> None:
    """Put the finished tracks into a copy of the video, translations first."""

    tracks = [path for path in result.outputs if path.parent == result.workdir]
    tracks.sort(key=lambda path: (path.stem in ("subs_ja", "subs_romaji"), "_bilingual" in path.stem))
    with _progress(source.name) as update:
        if finish == "mux":
            target = result.workdir / f"{source.stem}.subs.mkv"
            chosen = [video.SubtitleTrack.from_file(path) for path in tracks]
            target = video.mux(source, chosen, target, "mkv", on_progress=_on_fraction(update), on_log=_mention)
        else:
            target = result.workdir / f"{source.stem}.hard.mp4"
            target = video.run_ffmpeg_burn(
                source, tracks[0], target, _codec("gpu"), on_progress=_on_fraction(update), on_log=_mention
            )
    console.print(f"[green]Wrote[/green] {_shown(target)}")


@app.command(name="menu", hidden=True)
def menu(open_workdir: Annotated[bool, typer.Option("--open-workdir")] = False):
    """Older name of 'wizard'."""

    wizard(open_workdir=open_workdir)


@app.command(name="w", hidden=True)
def wizard_shortcut(open_workdir: Annotated[bool, typer.Option("--open-workdir")] = False):
    """Shortcut for 'wizard'."""

    wizard(open_workdir=open_workdir)


@app.command()
def finalize():
    """Answer a few questions to put a finished subtitle into a video."""

    console.print("[bold]Subtitle and video, step by step[/bold]\n")
    video_path = _ask_path("Video file (Enter opens a file picker)")
    if not video_path.is_file():
        raise _fail(f"File not found: {video_path}")
    subtitle = _ask_path("Subtitle file: SRT, VTT or ASS (Enter opens a file picker)")
    if not subtitle.is_file():
        raise _fail(f"File not found: {subtitle}")
    mode = _choose(
        "What should happen",
        [
            ("sidecar", "copy the subtitle next to the video, named so players find it"),
            ("softcode", "embed it as a track that can be switched on and off"),
            ("hardcode", "draw it into the picture"),
        ],
    )
    folder = strip_quotes(Prompt.ask("Output folder", default=str(video_path.parent), console=console))
    container = {"softcode": "mkv", "hardcode": "mp4"}.get(mode)
    target = video.build_out_path(video_path, subtitle, folder, True, None, container, mode)
    if target.exists() and not typer.confirm(f"{target.name} is already there. Replace it?"):
        raise typer.Exit(code=1)
    if mode == "sidecar":
        video.copy_sidecar(video_path, subtitle, target)
    else:
        codec = "libx264"
        if mode == "hardcode":
            codec = _choose("Encoder", [(item.codec, item.name) for item in video.available_encoders()])
        with _progress(video_path.name) as update_bar:
            if mode == "softcode":
                track = video.SubtitleTrack.from_file(subtitle)
                target = video.mux(
                    video_path, [track], target, container, on_progress=_on_fraction(update_bar), on_log=_mention
                )
            else:
                target = video.run_ffmpeg_burn(
                    video_path, subtitle, target, codec, on_progress=_on_fraction(update_bar), on_log=_mention
                )
    console.print(f"[green]Wrote[/green] {_shown(target)}")


@app.command(name="f", hidden=True)
def finalize_shortcut():
    """Shortcut for 'finalize'."""

    finalize()


def _open_in_file_manager(path: Path) -> None:
    target = Path(path).resolve()
    if not target.exists():
        return
    try:
        if sys.platform.startswith("win"):
            os.startfile(target)  # type: ignore[attr-defined]
        else:
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.run([opener, str(target)], check=False)
    except OSError as exc:
        console.print(f"[red]Could not open the folder:[/red] {escape(str(exc))}")


@app.command()
def ui():
    """Open the desktop app."""

    try:
        from .gui.main import launch
    except ImportError as exc:
        raise _fail(f"The desktop app needs PySide6: pip install \"jp2subs[gui]\" ({exc})") from exc
    launch()


# -- entry point -----------------------------------------------------------


def main() -> None:
    """Run the command line, showing problems as one line instead of a traceback."""

    for stream in (sys.stdout, sys.stderr):
        # Output sent to a file or another program is in the ANSI code page on
        # Windows, which cannot hold Japanese.
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace", **({} if stream.isatty() else {"encoding": "utf-8"}))
    try:
        app()
    except Cancelled:
        console.print("Cancelled.")
        sys.exit(1)
    except (RuntimeError, ValueError, OSError) as exc:
        if os.environ.get("JP2SUBS_DEBUG"):
            raise
        console.print(f"[red]Error:[/red] {escape(str(exc) or type(exc).__name__)}")
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover
    main()
