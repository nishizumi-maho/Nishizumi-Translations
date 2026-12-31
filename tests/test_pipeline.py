"""The whole job: what is saved when, and what a failure costs."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from jp2subs import audio, io, pipeline, translation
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


def _english(files: dict[Path, Path], **fields) -> list[pipeline.JobResult]:
    jobs = [_job(source, work, translate=True, target_languages=["en"], **fields) for source, work in files.items()]
    return PipelineRunner().run_all(jobs)


class Quota:
    """A service that answers *each_day* lines and then no more until the next day."""

    batch_size = 1
    name = "quota"

    def __init__(self, each_day):
        self.each_day = each_day
        self.sent: list[str] = []
        self.next_day()

    def next_day(self):
        self.left = self.each_day

    def translate(self, lines, target, **_):
        if not self.left:
            raise translation.TranslationError("the quota is used up")
        self.left -= 1
        self.sent += [f"{target.code} {line}" for line in lines]
        return [f"{self.name} {line}" for line in lines]

    def close(self):
        pass


@pytest.fixture
def talk(stub, monkeypatch):
    """Let every file have that many lines."""

    def set_length(count: int, last: str = "") -> None:
        heard = [RawSegment(n * 2.0, n * 2.0 + 1.5, f"{number}番です。") for n, number in enumerate("一二三四五六七八九十"[:count])]
        heard += [RawSegment(count * 2.0, count * 2.0 + 6.0, last)] if last else []
        monkeypatch.setattr(pipeline.asr, "recognise", lambda *_: Transcript(heard, count * 2.0 + 8))

    return set_length


def _use(monkeypatch, translator) -> None:
    monkeypatch.setattr(translation, "build_provider", lambda engine, cfg=None, on_log=None: translator)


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


def test_translated_lines_are_not_paid_for_twice(stub, media, tmp_path, monkeypatch):
    source, work, service = media("ep1.mp3"), tmp_path / "w", Quota(1)
    _use(monkeypatch, service)
    [first] = _english({source: work})
    assert first.problems == [
        "Could not translate to English. the quota is used up. 1 of 2 lines are done. Start again and it continues from there."
    ]
    service.next_day()
    [second] = _english({source: work})
    assert service.sent == ["en お茶です。", "en ありがとう。"] and second.problems == []
    assert "quota お茶です。" in (work / "subs_en.srt").read_text("utf-8")

    service.each_day = 9
    service.next_day()
    # Finished, and nothing is different this time.
    [third] = _english({source: work})
    assert third.problems == [] and (work / "subs_en.srt") in third.outputs and len(service.sent) == 2
    # Somebody who does want another try, or another name for somebody.
    _english({source: work}, translate_again=True)
    assert len(service.sent) == 4
    job = _job(source, work, translate=True, target_languages=["en"])
    job.glossary = "お茶 = green tea"
    PipelineRunner().run(job)
    assert len(service.sent) == 6


def test_a_queue_is_paid_for_once(stub, media, tmp_path, monkeypatch):
    # Files that were done used to be sent again whenever a later one had failed.
    queue = {media(f"ep{n}.mp3"): tmp_path / str(n) for n in (1, 2, 3)}
    service = Quota(2)
    _use(monkeypatch, service)
    for day in (1, 2, 3):
        service.next_day()
        results = _english(queue)
        assert [bool(result.problems) for result in results] == [n > day for n in (1, 2, 3)]
        assert len(service.sent) == day * 2

    # Neither when a file is added later.
    service.next_day()
    queue[media("ep4.mp3")] = tmp_path / "4"
    assert not any(result.problems for result in _english(queue)) and len(service.sent) == 8


def test_every_language_keeps_what_it_has(stub, media, tmp_path, monkeypatch):
    service, source = Quota(3), media("ep1.mp3")
    _use(monkeypatch, service)
    for languages in (["en", "es"], ["en"], ["es", "en"]):  # Spanish breaks off, and is left out once
        service.next_day()
        result = PipelineRunner().run(_job(source, tmp_path / "w", translate=True, target_languages=languages))
        assert len(result.problems) == (languages == ["en", "es"])
    assert len(service.sent) == 4


def test_starting_over_is_about_the_languages_that_are_asked_for(stub, media, tmp_path, monkeypatch):
    service, source, work = Quota(99), media("ep1.mp3"), tmp_path / "w"
    _use(monkeypatch, service)

    def start(*languages, **fields):
        before = len(service.sent)
        PipelineRunner().run(_job(source, work, translate=bool(languages), target_languages=list(languages), **fields))
        return service.sent[before:]

    assert len(start("en", "es")) == 4
    assert [line[:2] for line in start("en", translate_again=True)] == ["en", "en"]
    assert start(translate_again=True) == [] and start("en", "es") == []
    # What a run is not about stays in master.json, for "jp2subs export".
    start("en")
    assert set(io.load_master(work / "master.json").segments[0].translations) == {"en", "es"}


def test_corrections_in_the_document_survive_the_next_run(media, talk, tmp_path, monkeypatch):
    talk(3)
    source, work, service = media("ep1.mp3"), tmp_path / "w", Quota(99)
    _use(monkeypatch, service)
    _english({source: work})
    doc = io.load_master(work / "master.json")
    doc.segments[1].translations["en"] = "Corrected by hand"
    io.save_master(doc, work / "master.json")

    def subtitles():
        return (work / "subs_en.srt").read_text("utf-8")

    # Also when a run in between has nothing to do with it.
    PipelineRunner().run(_job(source, work))
    assert io.load_master(work / "master.json").segments[1].translations["en"] == "Corrected by hand"
    PipelineRunner().run(_job(source, work, translate=True, target_languages=["en", "es"]))
    assert "Corrected by hand" in subtitles() and len([line for line in service.sent if line.startswith("en")]) == 3
    [result] = _english({source: work}, translate_again=True)
    assert "Corrected by hand" not in subtitles() and result.renewed


def test_starting_over_that_breaks_off_does_not_bring_the_old_text_back(media, talk, tmp_path, monkeypatch):
    talk(4)
    source, work, first, second = media("ep1.mp3"), tmp_path / "w", Quota(99), Quota(2)
    _use(monkeypatch, first)
    _english({source: work})
    first.name = second.name = "quota"
    second.translate = lambda lines, target, real=second.translate, **more: [f"new {text}" for text in real(lines, target, **more)]
    _use(monkeypatch, second)
    assert _english({source: work}, translate_again=True)[0].problems
    second.next_day()
    assert _english({source: work})[0].problems == []
    assert (work / "subs_en.srt").read_text("utf-8").count("new ") == 4


def test_half_a_translation_is_never_in_the_document(media, talk, tmp_path, monkeypatch):
    talk(5, "昨日は朝から雨だったので、今日は晴れて本当によかったと思います。")
    source, work, first, other = media("ep1.mp3"), tmp_path / "w", Quota(99), Quota(2)
    other.name = "other"
    _use(monkeypatch, first)
    _english({source: work})

    def texts():
        return {segment.translations.get("en", "")[:5] for segment in io.load_master(work / "master.json").segments}

    _use(monkeypatch, other)
    [failed] = _english({source: work})
    assert "2 of 6 lines are done" in failed.problems[0] and texts() == {"quota"}
    # Back to the first one, which has done all of it.
    _use(monkeypatch, first)
    _english({source: work})
    assert len(first.sent) == 6

    # Cut in another way, without translating: rather nothing than the few lines that are left.
    PipelineRunner().run(_job(source, work, line_length=8))
    assert texts() == {""}
    # Only the long line is another one now, and none is when it is as before.
    [result] = _english({source: work}, line_length=8)
    assert result.problems == [] and texts() == {"quota"}
    assert len(first.sent) > 6 and not any("番です" in line for line in first.sent[6:])
    sent = len(first.sent)
    _english({source: work})
    assert len(first.sent) == sent


def test_a_translator_that_answers_nothing_costs_the_other_ones_lines_nothing(media, talk, tmp_path, monkeypatch):
    talk(10)
    source, work, good = media("ep1.mp3"), tmp_path / "w", Quota(6)
    _use(monkeypatch, good)
    _english({source: work})

    silent = Quota(99)
    silent.name = "silent"
    silent.translate = lambda lines, target, **_: [""] * len(lines)
    _use(monkeypatch, silent)
    [failed] = _english({source: work})
    # These lines were not done by the one that failed, and it would not go on from there.
    assert "None of the first" in failed.problems[0] and "are done" not in failed.problems[0]

    good.next_day()
    _use(monkeypatch, good)
    [result] = _english({source: work})
    assert result.problems == [] and len(good.sent) == 10
    assert (work / "subs_en.srt").read_text("utf-8").count("quota") == 10


def test_translations_that_cannot_be_kept_are_still_written(stub, media, tmp_path, monkeypatch):
    def full(memory):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(translation.Memory, "save", full)
    log = []
    job = _job(media("ep1.mp3"), tmp_path / "w", translate=True, target_languages=["en"])
    result = PipelineRunner(PipelineCallbacks(on_log=log.append)).run(job)
    assert result.problems == [] and (tmp_path / "w" / "subs_en.srt").exists()
    assert any("translations.json could not be saved" in line for line in log)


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
    assert PipelineRunner().run(_job(source, work, **job)).problems == []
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


def test_what_is_saved_is_on_the_disk(tmp_path, monkeypatch):
    # After a power cut the file could be there under its new name, full of zeros.
    flushed = []

    def flush(handle):
        flushed.append(handle)
        raise OSError("not on this drive")

    monkeypatch.setattr(io.os, "fsync", flush)
    io.write_json({"a": "茶"}, tmp_path / "x.json")
    io.replace_output(tmp_path / "subs.srt", b"1", {})
    assert len(flushed) == 2
    assert (tmp_path / "x.json").read_text("utf-8") == '{\n  "a": "茶"\n}'
    assert [path.name for path in sorted(tmp_path.iterdir())] == ["subs.srt", "x.json"]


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
    # The first one is gone, and the other show is still another show.
    assert plan_workdirs([tmp_path / "other/s1/ep1.mkv"], collected) == [collected / "ep1_mkv"]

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


def test_a_file_finds_its_folder_alone_and_among_others(stub, media, tmp_path):
    first, second, new = media("ep1.mkv"), media("ep2.mkv"), media("ep3.mkv")
    together, alone = tmp_path / "together", tmp_path / "alone"
    for source, folder in zip([first, second], plan_workdirs([first, second], together), strict=True):
        PipelineRunner().run(_job(source, folder))
    PipelineRunner().run(_job(second, workdir_for(second, alone)))

    assert workdir_for(second, together) == together / "ep2"
    assert workdir_for(new, together) == together
    assert plan_workdirs([first, second], alone) == [alone / "ep1", alone]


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
