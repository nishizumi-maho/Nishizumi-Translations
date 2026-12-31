"""From a media file to finished subtitles. Used by the app and the command line.

The order of the steps protects the slow part: the transcript is saved as soon
as it exists and the Japanese subtitles are written before anything else is
tried, so a translation service that is down costs a retry and not an hour of
listening. Running the same file again picks the saved transcript up.
"""
from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from . import asr, audio, cues, romanizer, subtitles
from . import io as io_mod
from .errtext import message_text, sentence
from .models import MasterDocument, Segment, Transcript
from .paths import default_workdir_for_input, made_from
from .process import Cancelled
from .progress import ProgressEvent, Scale, format_clock, stage_percent, transcribe_time_percent

StageCallback = Callable[[str], None]
ProgressCallback = Callable[[ProgressEvent], None]

__all__ = ["Cancelled", "JobResult", "PipelineCallbacks", "PipelineJob", "PipelineRunner"]


@dataclass
class PipelineJob:
    """One file and what should be made of it."""

    source: Path | None = None
    workdir: Path | None = None
    fmt: str = "srt"
    generate_romaji: bool = False

    model_size: str = ""
    device: str = "auto"
    beam_size: int = 5
    vad: bool = True
    level_audio: bool = False
    #: Audio track to listen to, counted from 0. ``None`` picks the Japanese one.
    audio_track: int | None = None
    line_length: int = 20
    max_lines: int = 2
    best_of: int | None = None
    patience: float | None = None
    length_penalty: float | None = None
    threads: int | None = None
    compute_type: str | None = None
    extra_asr_args: dict | None = None
    #: Listen again even when a transcript of this file is already there, and
    #: translate again what was translated before in the same way.
    transcribe_again: bool = False
    translate_again: bool = False

    translate: bool = False
    translate_engine: str = "local"
    target_languages: list[str] = field(default_factory=list)
    bilingual: bool = False
    #: Glossary and synopsis; ``None`` takes the ones from the settings.
    glossary: str | None = None
    synopsis: str | None = None
    #: Also put each subtitle next to the video, named so players find it.
    copy_next_to_video: bool = False

    @property
    def languages(self) -> list[str]:
        """Requested translation targets, minus the source language."""

        if not self.translate:
            return []
        return [str(code) for code in self.target_languages if code and str(code).lower() != "ja"]

    @property
    def stages(self) -> list[str]:
        out = ["Ingest", "Transcribe"]
        if self.generate_romaji:
            out.append("Romanize")
        if self.languages:
            out.append("Translate")
        return [*out, "Export"]


@dataclass
class JobResult:
    """What one file produced."""

    source: Path
    workdir: Path
    outputs: list[Path] = field(default_factory=list)
    #: Lines somebody should look at before trusting the file.
    notes: list[Segment] = field(default_factory=list)
    #: Things that went wrong without costing the whole job, in plain words.
    problems: list[str] = field(default_factory=list)
    #: Things that are fine but should not go unnoticed.
    remarks: list[str] = field(default_factory=list)
    #: What is saved was made in this run, so the next one can go on from it.
    renewed: bool = False


@dataclass
class PipelineCallbacks:
    on_stage_start: StageCallback | None = None
    on_stage_done: StageCallback | None = None
    on_stage_progress: ProgressCallback | None = None
    on_log: Callable[[str], None] | None = None
    on_error: Callable[[str, Exception], None] | None = None
    on_item_start: Callable[[Path], None] | None = None
    on_item_done: Callable[[JobResult], None] | None = None


def _carry_over(earlier: MasterDocument, doc: MasterDocument) -> None:
    """Keep the translations that this run is not about, as long as the lines are the same ones."""

    pairs = list(zip(earlier.segments, doc.segments, strict=False))
    if len(earlier.segments) == len(doc.segments) and all(
        old.ja_raw == new.ja_raw and abs(old.start - new.start) <= 0.01 for old, new in pairs
    ):
        for old, new in pairs:
            new.translations.update(old.translations)
        doc.meta.translated.update(earlier.meta.translated)


class PipelineRunner:
    """Execute the jp2subs pipeline while emitting structured events."""

    def __init__(self, callbacks: PipelineCallbacks | None = None):
        self.callbacks = callbacks or PipelineCallbacks()
        self._cancelled = False
        self._scale = Scale(())

    def cancel(self) -> None:
        self._cancelled = True

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    def run_all(self, jobs: Iterable[PipelineJob]) -> list[JobResult]:
        """Work through a queue. A file that fails is reported and the rest go on."""

        results = []
        for job in jobs:
            try:
                results.append(self.run(job))
            except Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad file must not stop the queue
                source = Path(job.source or "")
                results.append(JobResult(source, Path(job.workdir or ""), problems=[str(exc) or type(exc).__name__]))
        return results

    def run(self, job: PipelineJob) -> JobResult:
        """Process one file."""

        self._check()
        if not job.source:
            raise RuntimeError("Source file missing")
        source = Path(job.source)
        result = JobResult(source, Path(job.workdir or default_workdir_for_input(source)))
        self._scale = Scale(job.stages)
        if self.callbacks.on_item_start:
            self.callbacks.on_item_start(source)
        self._log(f"Folder: {result.workdir}")
        try:
            self._process(job, result)
        except Cancelled:
            raise
        except Exception as exc:
            if self._cancelled:  # a program that was stopped reports a failure of its own
                raise Cancelled from exc
            if self.callbacks.on_error:
                self.callbacks.on_error("pipeline", exc)
            raise
        if self.callbacks.on_item_done:
            self.callbacks.on_item_done(result)
        return result

    # -- steps -------------------------------------------------------------

    def _process(self, job: PipelineJob, result: JobResult) -> None:
        source, workdir = result.source, result.workdir
        try:
            io_mod.ensure_workdir(workdir)
        except OSError as exc:
            raise RuntimeError(f"Cannot write to {workdir}. Choose another output folder. ({exc})") from exc
        master_path = workdir / io_mod.DEFAULT_MASTER_NAME

        # Asked before listening, which replaces the transcript that helps to tell.
        earlier = io_mod.earlier_run(workdir) if made_from(workdir, source) else None
        transcript = self._listen(job, source, workdir)
        result.renewed = not job.languages
        doc = cues.build_document(
            transcript, source=str(source.absolute()), layout=cues.Layout(line=job.line_length, lines=job.max_lines)
        )
        if earlier:
            doc.meta.written = earlier.meta.written
            _carry_over(earlier, doc)
            self._keep_corrections(earlier, workdir)
        if job.translate_again:
            # Before anything is saved: an old text is no correction of a new one.
            for code in self._codes(job):
                doc.meta.translated.pop(code, None)
        if not doc.segments:
            result.problems.append("No speech was found in this file.")
        io_mod.save_master(doc, master_path)
        size = self._picture_size(source) if job.fmt == "ass" else None
        # Written now, so that nothing that fails later can take it away.
        self._write(job, result, doc, "ja", size=size)

        if job.generate_romaji:
            self._stage("Romanize", lambda: self._romanize(job, doc))
            io_mod.save_master(doc, master_path)
            self._write(job, result, doc, "romaji", size=size)

        translated: list[str] = []
        try:
            if job.languages:
                translated = self._stage("Translate", lambda: self._translate(job, doc, result))
            self._stage("Export", lambda: self._export(job, result, doc, translated, size))
        finally:
            io_mod.save_master(doc, master_path)
        result.notes = doc.notes()
        if result.notes:
            self._log(f"{len(result.notes)} line(s) worth checking:")
            for item in result.notes[:50]:
                self._log(f"  {format_clock(item.start)}  {item.ja_raw}  ({item.note})")

    @staticmethod
    def _codes(job: PipelineJob) -> list[str]:
        from .translation import resolve_many

        return [language.code for language in resolve_many(job.languages)]

    def _keep_corrections(self, earlier: MasterDocument, workdir: Path) -> None:
        """Note the translations somebody corrected in master.json, which is about to be written anew."""

        if not earlier.meta.translated:
            return
        from .translation import Memory

        try:
            memory = Memory(workdir / io_mod.TRANSLATIONS_NAME)
        except OSError as exc:
            self._log(f"{io_mod.TRANSLATIONS_NAME} could not be read: {message_text(exc)}")
            return
        memory.learn(earlier)
        memory.keep(self._log)

    def _listen(self, job: PipelineJob, source: Path, workdir: Path) -> Transcript:
        """The transcript: the saved one when it still applies, else a fresh one."""

        from .runtime.manager import manager

        saved = workdir / io_mod.TRANSCRIPT_NAME
        model = asr.resolve_model(job.model_size or manager.default_model())
        fingerprint = self._fingerprint(job, source, model.name)
        if not job.transcribe_again:
            transcript = io_mod.load_transcript(saved, fingerprint)
            if transcript:
                for stage in ("Ingest", "Transcribe"):
                    self._stage(stage, lambda: None)
                self._log("Using the transcript saved the last time this file was processed.")
                return transcript

        # The folder may be one of the user's own, with an audio.wav in it.
        wav = workdir / f"jp2subs-{os.getpid()}.wav"
        try:
            self._stage("Ingest", lambda: self._ingest(job, source, wav))
            transcript = self._stage("Transcribe", lambda: self._transcribe(job, wav, model))
        finally:
            # A hundred megabytes an hour that nothing needs any more.
            with suppress(OSError):
                wav.unlink(missing_ok=True)
        io_mod.save_transcript(transcript, saved, fingerprint)
        return transcript

    @staticmethod
    def _fingerprint(job: PipelineJob, source: Path, model: str) -> dict:
        """Everything that changes what the recogniser hears or answers."""

        try:
            stat = source.stat()
            identity = [stat.st_size, stat.st_mtime_ns]
        except OSError:
            identity = []
        return {
            "version": 1,
            "file": source.name,
            "identity": identity,
            "model": model,
            "track": job.audio_track,
            "level": job.level_audio,
            "vad": job.vad,
            "decoding": [job.beam_size, job.best_of, job.patience, job.length_penalty],
            "extra": {str(key): str(value) for key, value in sorted((job.extra_asr_args or {}).items())},
        }

    def _ingest(self, job: PipelineJob, source: Path, wav: Path) -> Path:
        return audio.ingest_media(
            source,
            wav.parent,
            name=wav.name,
            track=job.audio_track,
            level=job.level_audio,
            on_progress=self._emit_progress,
            on_log=self._log,
            is_cancelled=lambda: self._cancelled,
        )

    def _transcribe(self, job: PipelineJob, wav: Path, model: asr.SpeechModel) -> Transcript:
        from .asr.speech import wav_duration

        options = asr.AsrOptions(
            device=(job.device or "auto").lower(),
            beam_size=job.beam_size,
            vad=job.vad,
            best_of=job.best_of,
            patience=job.patience,
            length_penalty=job.length_penalty,
            threads=job.threads,
            compute_type=job.compute_type,
            extra=dict(job.extra_asr_args or {}),
        )
        hooks = asr.AsrHooks(
            on_tick=asr.progress_reporter(wav_duration(wav), self._emit_progress),
            on_log=self._log,
            is_cancelled=lambda: self._cancelled,
        )
        self._emit_progress(ProgressEvent("Transcribe", transcribe_time_percent(0, 1), "Transcribing..."))
        return asr.recognise(wav, model, options, hooks)

    def _romanize(self, job: PipelineJob, doc: MasterDocument) -> None:
        from .translation import parse_glossary

        glossary = job.glossary
        if glossary is None:
            from .config import load_config

            glossary = load_config().translation.glossary
        romanizer.romanize_segments(doc, names=parse_glossary(glossary), on_progress=self._emit_progress)

    def _translate(self, job: PipelineJob, doc: MasterDocument, result: JobResult) -> list[str]:
        """Translate into each language. Returns the ones that worked."""

        from .translation import Memory, build_provider, resolve_many, translate_document

        languages = resolve_many(job.languages)
        if not doc.segments:
            return []
        try:
            memory = Memory(result.workdir / io_mod.TRANSLATIONS_NAME)
            provider = build_provider(job.translate_engine, on_log=self._log)
        except Exception as exc:  # noqa: BLE001 - the Japanese subtitles are already safe
            self._problem(result, f"The subtitles were not translated. {exc}")
            return []
        result.renewed = True
        done: list[str] = []
        keep = io_mod.now_and_then(lambda: memory.keep(self._log))

        def report(event: ProgressEvent, number: int) -> None:
            self._emit_progress(self._share(event, number, len(languages)))
            keep()

        try:
            for number, language in enumerate(languages):
                try:
                    translate_document(
                        doc,
                        [language],
                        provider=provider,
                        glossary=job.glossary,
                        synopsis=job.synopsis,
                        memory=memory,
                        again=job.translate_again,
                        on_progress=lambda event, n=number: report(event, n),
                        on_log=self._log,
                        is_cancelled=lambda: self._cancelled,
                    )
                except Cancelled:
                    raise
                except Exception as exc:  # noqa: BLE001 - try the next language
                    if self._cancelled:
                        raise Cancelled from exc
                    text = f"Could not translate to {language.name}. {sentence(exc)}"
                    lines = memory.count(language.code, doc.segments)
                    if lines and memory.keep(self._log):
                        text += f" {lines} of {len(doc.segments)} lines are done. Start again and it continues from there."
                    self._problem(result, text)
                else:
                    done.append(language.code)
        finally:
            provider.close()
            memory.keep(self._log)  # also when it was stopped: these lines cost time or money
        return done

    def _problem(self, result: JobResult, text: str) -> None:
        result.problems.append(text)
        self._log(text)

    @staticmethod
    def _share(event: ProgressEvent, number: int, count: int) -> ProgressEvent:
        """Place one language's progress inside the stage that covers them all."""

        low, high = stage_percent("Translate", 0), stage_percent("Translate", 1)
        fraction = (event.percent - low) / max(1, high - low)
        event.percent = stage_percent("Translate", (number + fraction) / max(1, count))
        return event

    def _export(
        self,
        job: PipelineJob,
        result: JobResult,
        doc: MasterDocument,
        languages: list[str],
        size: tuple[int, int] | None,
    ) -> None:
        for number, lang in enumerate(languages, start=1):
            try:
                self._write(job, result, doc, lang, size=size)
                if job.bilingual:
                    self._write(job, result, doc, "ja", above=lang, size=size)
            except OSError as exc:  # open in another program, say; the next language may still work
                self._problem(result, f"The {lang} subtitles could not be written: {message_text(exc)}. Start again to retry.")
            self._emit_progress(
                ProgressEvent("Export", stage_percent("Export", number / len(languages)), "Exporting subtitles...")
            )
        if job.copy_next_to_video:
            self._copy_next_to_video(result, doc.meta.written)

    def _write(
        self,
        job: PipelineJob,
        result: JobResult,
        doc: MasterDocument,
        lang: str,
        *,
        above: str | None = None,
        size: tuple[int, int] | None = None,
    ) -> None:
        name = f"subs_{above}_bilingual" if above else f"subs_{lang}"
        path = result.workdir / f"{name}.{job.fmt}"
        self._note_kept(result, path, subtitles.update_subtitles(doc, path, job.fmt, lang, above, size=size))
        result.outputs.append(path)
        self._log(f"Exported: {path}")

    def _note_kept(self, result: JobResult, path: Path, kept: Path | None) -> None:
        if kept:
            text = f"{path.name} was not as this app had left it. That version is kept as {kept.name}."
            result.remarks.append(text)
            self._log(text)

    def _copy_next_to_video(self, result: JobResult, written: dict[str, str]) -> None:
        """``Movie.pt-BR.srt`` beside ``Movie.mkv``, which is what players pick up."""

        for path in list(result.outputs):
            tag = path.stem.removeprefix("subs_").replace("_bilingual", ".bilingual")
            target = result.source.with_name(f"{result.source.stem}.{tag}{path.suffix}")
            try:
                kept = io_mod.replace_output(target, path.read_bytes(), written)
            except OSError as exc:
                self._problem(result, f"Could not put {target.name} next to the video: {exc}")
                continue
            self._note_kept(result, target, kept)
            result.outputs.append(target)
            self._log(f"Copied next to the video: {target.name}")

    @staticmethod
    def _picture_size(source: Path) -> tuple[int, int] | None:
        """ASS text is placed on a picture of a given size; use the real one."""

        if not audio.is_video(source):
            return None
        from .video import probe

        return probe(source).size

    # -- plumbing ----------------------------------------------------------

    def _stage(self, name: str, step: Callable):
        self._check()
        if self.callbacks.on_stage_start:
            self.callbacks.on_stage_start(name)
        self._emit_progress(ProgressEvent(name, stage_percent(name, 0), f"{name}..."))
        outcome = step()
        self._check()
        self._emit_progress(ProgressEvent(name, stage_percent(name, 1), f"{name} done"))
        if self.callbacks.on_stage_done:
            self.callbacks.on_stage_done(name)
        return outcome

    def _emit_progress(self, event: ProgressEvent) -> None:
        if self.callbacks.on_stage_progress:
            self.callbacks.on_stage_progress(self._scale.fit(event))

    def _log(self, line: str) -> None:
        if self.callbacks.on_log:
            self.callbacks.on_log(line)

    def _check(self) -> None:
        if self._cancelled:
            raise Cancelled
