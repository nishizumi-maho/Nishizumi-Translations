"""The whole job: what is saved when, and what a failure costs."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from jp2subs import audio, pipeline, translation
from jp2subs.asr.base import AsrError, SpeechModel
from jp2subs.models import RawSegment, Transcript
from jp2subs.paths import plan_workdirs, workdir_for
from jp2subs.pipeline import PipelineCallbacks, PipelineJob, PipelineRunner
from jp2subs.process import Cancelled
from jp2subs.progress import ProgressEvent, Scale, format_clock, stage_percent, transcribe_time_percent


class Stub:
    """The slow parts, replaced. Each test can make one of them fail."""

    def __init__(self):
        self.listened = 0
        self.fail_for: set[str] = set()
        self.closed = 0
        self.during_translation = lambda: None

    def ingest(self, source, workdir, *, name="audio.wav", **_):
        if "broken" in Path(source).name:
            raise RuntimeError("no audio that can be read")
        target = Path(workdir) / name
        target.write_bytes(b"RIFF")
        return target

    def recognise(self, wav, model, options, hooks):
        self.listened += 1
        assert Path(wav).exists()
        return Transcript(
            [RawSegment(0.5, 2.0, "お茶です。"), RawSegment(3.0, 5.0, "ありがとう。")], 6.0, "whisper.cpp", model.name
        )

    # What the pipeline asks of a translator.
    name = "stub"
    batch_size = 20

    def translate(self, lines, target, **_):
        self.during_translation()
        if target.code in self.fail_for:
            raise translation.TranslationError("the free quota is used up")
        return [f"{target.code} {number}" for number, _ in enumerate(lines)]

    def close(self):
        self.closed += 1


@pytest.fixture
def stub(monkeypatch):
    made = Stub()
    monkeypatch.setattr(pipeline.audio, "ingest_media", made.ingest)
    monkeypatch.setattr(pipeline.asr, "recognise", made.recognise)
    monkeypatch.setattr(pipeline.asr, "resolve_model", lambda name: SpeechModel(name or "default", "ct2", "folder"))
    monkeypatch.setattr("jp2subs.asr.speech.wav_duration", lambda path: 6.0)
    monkeypatch.setattr(translation, "build_provider", lambda engine, cfg=None, on_log=None: made)
    return made


@pytest.fixture
def media(tmp_path):
    def make(name: str) -> Path:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
        return path

    return make


def _job(source: Path, workdir: Path, **fields) -> PipelineJob:
    return PipelineJob(source=source, workdir=workdir, glossary="", synopsis="", **fields)


def test_a_full_run(stub, media, tmp_path):
    work = tmp_path / "work"
    job = _job(media("ep1.mp3"), work, generate_romaji=True, translate=True, target_languages=["en", "ja"], bilingual=True)
    result = PipelineRunner().run(job)

    assert [path.name for path in result.outputs] == ["subs_ja.srt", "subs_romaji.srt", "subs_en.srt", "subs_en_bilingual.srt"]
    assert all(path.exists() for path in result.outputs)
    assert result.problems == []
    assert "en 0" in (work / "subs_en.srt").read_text("utf-8")
    assert "ocha desu." in (work / "subs_romaji.srt").read_text("utf-8")
    assert stub.closed == 1
    # A hundred megabytes an hour that nobody needs afterwards.
    assert not list(work.glob("*.wav"))


def test_a_failing_translation_does_not_cost_the_transcription(stub, media, tmp_path):
    # Version 2 wrote the subtitles after translating, so this lost everything.
    stub.fail_for = {"en"}
    result = PipelineRunner().run(_job(media("ep1.mp3"), tmp_path / "w", translate=True, target_languages=["en", "es"]))

    assert [path.name for path in result.outputs] == ["subs_ja.srt", "subs_es.srt"]
    assert "Could not translate to English. the free quota is used up" in result.problems[0]


def test_translated_lines_are_not_paid_for_twice(stub, media, tmp_path):
    source, work, sent = media("ep1.mp3"), tmp_path / "w", []
    stub.batch_size = 1

    def translate(lines, target, **_):
        if stub.fail_for:
            stub.fail_for = set() if sent else stub.fail_for
            if sent:
                raise translation.TranslationError("the connection was lost")
        sent.extend(lines)
        return [f"EN {line}" for line in lines]

    stub.translate = translate
    stub.fail_for = {"en"}
    first = PipelineRunner().run(_job(source, work, translate=True, target_languages=["en"]))
    assert "1 of 2 lines were done by then" in first.problems[0]
    second = PipelineRunner().run(_job(source, work, translate=True, target_languages=["en"]))
    assert sent == ["お茶です。", "ありがとう。"] and second.problems == []
    assert "EN お茶です。" in (work / "subs_en.srt").read_text("utf-8")

    # Finished, so another run is a wish for a new translation.
    PipelineRunner().run(_job(source, work, translate=True, target_languages=["en"]))
    assert len(sent) == 4


def test_a_file_that_cannot_be_written_does_not_cost_the_translation(stub, media, tmp_path, monkeypatch):
    source, work, sent = media("ep1.mp3"), tmp_path / "w", []
    stub.translate = lambda lines, target, **_: sent.extend(lines) or [f"EN {line}" for line in lines]
    real = pipeline.subtitles.update_subtitles

    def locked(doc, path, *args, **options):
        if path.name == "subs_en.srt":
            raise PermissionError(13, "in use")
        return real(doc, path, *args, **options)

    monkeypatch.setattr(pipeline.subtitles, "update_subtitles", locked)
    job = {"translate": True, "target_languages": ["en", "es"]}
    first = PipelineRunner().run(_job(source, work, **job))
    assert [path.name for path in first.outputs] == ["subs_ja.srt", "subs_es.srt"]
    assert "en subtitles could not be written" in first.problems[0]

    monkeypatch.setattr(pipeline.subtitles, "update_subtitles", real)
    assert PipelineRunner().run(_job(source, work, translate=True, target_languages=["en"])).problems == []
    assert len(sent) == 4  # two lines, two languages


def test_a_translator_that_does_not_start(stub, media, tmp_path, monkeypatch):
    def refuse(*_args, **_kw):
        raise translation.TranslationError("The AI translator is not installed.")

    monkeypatch.setattr(translation, "build_provider", refuse)
    result = PipelineRunner().run(_job(media("ep1.mp3"), tmp_path / "w", translate=True, target_languages=["en"]))

    assert [path.name for path in result.outputs] == ["subs_ja.srt"]
    assert "not installed" in result.problems[0]


def test_a_second_run_uses_the_saved_transcript(stub, media, tmp_path):
    source, work = media("ep1.mp3"), tmp_path / "w"
    PipelineRunner().run(_job(source, work))
    result = PipelineRunner().run(_job(source, work, translate=True, target_languages=["en"]))
    assert stub.listened == 1
    assert (work / "subs_en.srt") in result.outputs

    # A new layout works from the same transcript, a new model does not.
    PipelineRunner().run(_job(source, work, line_length=12))
    assert stub.listened == 1
    PipelineRunner().run(_job(source, work, model_size="other"))
    assert stub.listened == 2
    PipelineRunner().run(_job(source, work, model_size="other", transcribe_again=True))
    assert stub.listened == 3


def test_a_changed_file_is_listened_to_again(stub, media, tmp_path):
    source, work = media("ep1.mp3"), tmp_path / "w"
    PipelineRunner().run(_job(source, work))
    source.write_bytes(b"another recording under the same name")
    PipelineRunner().run(_job(source, work))
    assert stub.listened == 2

    (work / "transcript.json").write_text("{ half a file", encoding="utf-8")
    PipelineRunner().run(_job(source, work))
    assert stub.listened == 3


def test_one_bad_file_does_not_stop_the_queue(stub, media, tmp_path):
    jobs = [_job(media(name), tmp_path / name[:3]) for name in ("ep1.mp3", "broken.mp3", "ep3.mp3")]
    results = PipelineRunner().run_all(jobs)

    assert [bool(result.outputs) for result in results] == [True, False, True]
    assert results[1].problems == ["no audio that can be read"]


def test_stopping_ends_the_whole_queue(stub, media, tmp_path):
    runner = PipelineRunner()
    stub.during_translation = runner.cancel
    jobs = [_job(media(f"ep{n}.mp3"), tmp_path / str(n), translate=True, target_languages=["en"]) for n in (1, 2)]

    with pytest.raises(Cancelled):
        runner.run_all(jobs)
    assert stub.listened == 1
    assert stub.closed == 1
    # What was finished before stays.
    assert (tmp_path / "1" / "subs_ja.srt").exists()


def test_a_missing_model_is_noticed_before_any_work(media, tmp_path):
    with pytest.raises(AsrError, match="not installed"):
        PipelineRunner().run(_job(media("ep1.mp3"), tmp_path / "w", model_size="large-v3"))
    assert not (tmp_path / "w" / "audio.wav").exists()


def test_a_file_without_speech_says_so(stub, media, tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline.asr, "recognise", lambda *a: Transcript([], 6.0))
    result = PipelineRunner().run(_job(media("ep1.mp3"), tmp_path / "w", translate=True, target_languages=["en"]))

    assert result.problems == ["No speech was found in this file."]


def test_copies_next_to_the_video_are_named_for_players(stub, media, tmp_path):
    source = media("Show/ep1.mp3")
    PipelineRunner().run(
        _job(source, tmp_path / "w", translate=True, target_languages=["pt-BR"], bilingual=True, copy_next_to_video=True)
    )

    assert {path.name for path in source.parent.glob("*.srt")} == {"ep1.ja.srt", "ep1.pt-BR.srt", "ep1.pt-BR.bilingual.srt"}


def test_corrected_subtitles_survive_the_next_run(stub, media, tmp_path):
    movie, work = media("Movie.mkv"), tmp_path / "w"
    own = tmp_path / "Movie.en.srt"
    own.write_text("the subtitles the video came with", encoding="utf-8")
    first = PipelineRunner().run(_job(movie, work, translate=True, target_languages=["en"], copy_next_to_video=True))
    assert first.problems == []
    assert first.remarks == ["Movie.en.srt was not as this app had left it. That version is kept as Movie.en.srt.bak."]
    assert (tmp_path / "Movie.en.srt.bak").read_text("utf-8") == "the subtitles the video came with"

    # Nobody touched these, so another run simply replaces them.
    stub.batch_size = 1
    again = _job(movie, work, line_length=12, translate=True, target_languages=["en"], copy_next_to_video=True)
    assert PipelineRunner().run(again).remarks == []

    for text in ("corrected by hand", "and once more"):
        (work / "subs_ja.srt").write_text(text, encoding="utf-8")
        result = PipelineRunner().run(_job(movie, work))
        assert len(result.remarks) == 1
        assert "お茶です。" in (work / "subs_ja.srt").read_text("utf-8")
    assert (work / "subs_ja.srt.bak").read_text("utf-8") == "corrected by hand"
    assert (work / "subs_ja.srt.bak2").read_text("utf-8") == "and once more"


def test_a_recording_of_the_users_own_is_left_alone(stub, media, tmp_path):
    own = media("audio.wav")
    PipelineRunner().run(_job(media("interview.mp4"), tmp_path))
    assert own.read_bytes() == b"audio.wav"

    (tmp_path / "x").mkdir()
    with pytest.raises(ValueError, match="replace audio.wav itself"):
        audio.decode(own, tmp_path / "x" / ".." / "audio.wav")


def test_doubtful_lines_are_reported(stub, media, tmp_path, monkeypatch):
    heard = Transcript([RawSegment(20.0, 22.0, "誰もいない。")], 30.0, speech=[(0.0, 1.0)])
    monkeypatch.setattr(pipeline.asr, "recognise", lambda *a: heard)
    log = []
    result = PipelineRunner(PipelineCallbacks(on_log=log.append)).run(_job(media("ep1.mp3"), tmp_path / "w"))

    assert [note.ja_raw for note in result.notes] == ["誰もいない。"]
    assert any("No voice was detected" in line for line in log)
    master = json.loads((tmp_path / "w" / "master.json").read_text("utf-8"))
    assert master["segments"][0]["note"]


def test_the_bar_only_moves_forward_and_reaches_the_end(stub, media, tmp_path):
    events = []
    callbacks = PipelineCallbacks(on_stage_progress=events.append)
    PipelineRunner(callbacks).run(_job(media("ep1.mp3"), tmp_path / "w", translate=True, target_languages=["en", "es"]))
    percents = [event.percent for event in events]

    assert percents == sorted(percents)
    assert percents[0] == 0 and percents[-1] == 100


# -- folders ---------------------------------------------------------------


def test_every_file_gets_its_own_folder(tmp_path):
    # Version 2 let these overwrite each other's subtitles.
    sources = [tmp_path / name for name in ("s1/ep1.mkv", "s2/ep1.mkv", "s1/ep1.mp4", "s1/EP1.avi")]

    beside = plan_workdirs(sources)
    assert beside[0] == tmp_path / "s1" / "_jobs" / "ep1"
    assert beside[1] == tmp_path / "s2" / "_jobs" / "ep1"
    collected = plan_workdirs(sources, tmp_path / "out")
    for folders in (beside, collected):
        assert len({str(folder).casefold() for folder in folders}) == 4
    assert plan_workdirs(sources, tmp_path / "out") == collected


def test_a_folder_of_an_earlier_run_stays_with_its_file(stub, media, tmp_path):
    first, second = media("Movie.mkv"), media("Movie.mp4")
    done = PipelineRunner().run(PipelineJob(source=first, glossary="", synopsis=""))
    assert done.workdir == tmp_path / "_jobs" / "Movie"

    # On another day, so not in the same queue.
    assert plan_workdirs([first]) == [done.workdir]
    assert plan_workdirs([second]) == [tmp_path / "_jobs" / "Movie_mp4"]
    collected = tmp_path / "out"
    PipelineRunner().run(_job(media("s1/ep1.mkv"), collected / "ep1"))
    assert plan_workdirs([media("s1/ep1.mkv")], collected) == [collected / "ep1"]
    assert plan_workdirs([media("s2/ep1.mkv")], collected) == [collected / "ep1_mkv"]
    # Season 1 of another show has a folder and a file of the same name.
    assert plan_workdirs([media("other/s1/ep1.mkv")], collected) == [collected / "ep1_mkv"]
    (tmp_path / "s1").rename(tmp_path / "moved")
    (tmp_path / "moved" / "ep1.mkv").replace(media("library/s1/ep1.mkv"))
    assert plan_workdirs([tmp_path / "library/s1/ep1.mkv"], collected) == [collected / "ep1"]

    # Version 2 did not write down which file it was.
    (done.workdir / "master.json").write_text(
        json.dumps({"meta": {"source": str(done.workdir / "audio.flac")}, "segments": []}), encoding="utf-8"
    )
    assert plan_workdirs([second]) == [done.workdir]


def test_the_folder_of_the_videos_as_output_folder(stub, media, tmp_path):
    first, second = media("ep1.mkv"), media("ep2.mkv")
    PipelineRunner().run(_job(first, tmp_path))

    assert workdir_for(first, tmp_path) == tmp_path
    assert workdir_for(second, tmp_path) == tmp_path / "ep2"


def test_a_chosen_folder_keeps_the_subtitles_of_another_file(stub, media, tmp_path):
    PipelineRunner().run(_job(media("one.mkv"), tmp_path / "w"))
    result = PipelineRunner().run(_job(media("two.mkv"), tmp_path / "w", line_length=4))

    assert "kept as subs_ja.srt.bak" in result.remarks[0]


# -- progress --------------------------------------------------------------


def test_transcription_time_becomes_a_percentage():
    assert transcribe_time_percent(50, 100) == stage_percent("Transcribe", 0.5)
    assert transcribe_time_percent(150, 100) == stage_percent("Transcribe", 1)
    assert transcribe_time_percent(10, 0) == stage_percent("Transcribe", 0)


def test_the_bar_fits_the_stages_there_are():
    short = Scale(["Ingest", "Transcribe", "Export"])
    done = short.fit(ProgressEvent("Transcribe", stage_percent("Transcribe", 1), ""))
    assert done.percent > 90

    long = Scale(["Ingest", "Transcribe", "Translate", "Export"])
    assert long.fit(ProgressEvent("Transcribe", stage_percent("Transcribe", 1), "")).percent < 60


def test_clock():
    assert format_clock(65) == "01:05"
    assert format_clock(3725) == "1:02:05"
