"""The command line, from arguments to exit codes."""
from __future__ import annotations

import functools
import json
import sys
from pathlib import Path, PureWindowsPath

import pytest
from typer.testing import CliRunner

from jp2subs import cli, config, diagnostics, keystore
from jp2subs.io import save_master
from jp2subs.models import MasterDocument, Meta, Segment
from jp2subs.pipeline import JobResult

runner = CliRunner()


def _run(*arguments: str, answers: str = ""):
    return runner.invoke(cli.app, list(arguments), input=answers)


@pytest.fixture
def jobs(monkeypatch):
    """Record the jobs instead of running them."""

    seen = []

    class Recorder:
        def __init__(self, callbacks):
            pass

        def run_all(self, queue):
            seen.extend(queue)
            return [
                JobResult(Path(job.source), Path(job.workdir), [Path(job.workdir) / "subs_ja.srt"],
                          problems=["bad file"] if "bad" in Path(job.source).name else [])
                for job in queue
            ]  # fmt: skip

    monkeypatch.setattr(cli, "PipelineRunner", Recorder)
    return seen


@pytest.fixture
def master(tmp_path):
    path = tmp_path / "work" / "master.json"
    path.parent.mkdir()
    save_master(MasterDocument(Meta(source="a.mkv"), [Segment(1, 0, 2, "お茶です。", translations={"en": "Here's tea."})]), path)
    return path


# -- run and batch ---------------------------------------------------------


def test_run_passes_everything_on(jobs, tmp_path):
    source = tmp_path / "ep [v2] 1.mkv"
    source.write_bytes(b"0")
    result = _run(
        "run", str(source), "--to", "en,PT-br,en", "--engine", "deepl", "--romaji", "--bilingual",
        "--fmt", "ass", "--model", "small", "--device", "cpu", "--track", "2", "--again", "--next-to-video",
    )  # fmt: skip

    assert result.exit_code == 0, result.output
    [job] = jobs
    assert job.target_languages == ["en", "pt-BR"] and job.translate and job.translate_engine == "deepl"
    assert (job.generate_romaji, job.bilingual, job.fmt, job.model_size, job.device) == (True, True, "ass", "small", "cpu")
    assert (job.audio_track, job.transcribe_again, job.translate_again, job.copy_next_to_video) == (1, True, True, True)
    assert job.workdir == tmp_path / "_jobs" / "ep [v2] 1"
    # Rich would take [v2] for a colour and swallow it.
    assert "[v2]" in result.output.replace("\n", "")


def test_run_starts_from_the_settings(jobs, tmp_path):
    cfg = config.AppConfig()
    cfg.defaults.subtitle_format, cfg.defaults.line_length, cfg.app.prefer_gpu = "vtt", 14, False
    config.save_config(cfg)
    source = tmp_path / "a.mp3"
    source.write_bytes(b"0")
    _run("run", str(source), "--workdir", str(tmp_path / "x"))

    assert (jobs[0].fmt, jobs[0].line_length, jobs[0].device, jobs[0].translate) == ("vtt", 14, "cpu", False)
    assert jobs[0].workdir == tmp_path / "x"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["run", "nope.mkv"], "File not found"),
        (["run", "{file}", "--to", "klingon"], "not a language"),
        (["run", "{file}", "--fmt", "doc"], "not a subtitle format"),
        (["run", "{file}", "--device", "toaster"], "auto, gpu or cpu"),
    ],
)
def test_mistakes_are_explained(jobs, tmp_path, arguments, message):
    source = tmp_path / "a.mp3"
    source.write_bytes(b"0")
    result = _run(*[part.replace("{file}", str(source)) for part in arguments])

    assert result.exit_code != 0
    assert message in " ".join(result.output.replace("│", " ").split())
    assert jobs == []


def test_batch_finds_files_and_reports_the_bad_ones(jobs, tmp_path):
    for name in ("s1/ep1.mkv", "s2/ep1.mkv", "s1/bad.mp3", "s1/notes.txt", "s1/_jobs/ep1/audio.wav"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"0")
    result = _run("batch", str(tmp_path), "--workdir", str(tmp_path / "out"))

    assert sorted(Path(job.source).name for job in jobs) == ["bad.mp3", "ep1.mkv", "ep1.mkv"]
    assert len({job.workdir for job in jobs}) == 3
    assert result.exit_code == 1
    assert "2 of 3 files" in result.output

    jobs.clear()
    _run("batch", str(tmp_path), "--ext", "mp3")
    assert [Path(job.source).name for job in jobs] == ["bad.mp3"]
    assert _run("batch", str(tmp_path / "s2"), "--ext", "flac").exit_code == 1


# -- working with master.json ----------------------------------------------


def test_export_writes_next_to_the_master(master):
    assert _run("export", str(master), "--fmt", "vtt").exit_code == 0
    assert "お茶です。" in (master.parent / "subs_ja.vtt").read_text("utf-8")

    both = master.parent / "both.srt"
    assert _run("export", str(master), "--above", "en", "--out", str(both)).exit_code == 0
    assert "Here's tea.\nお茶です。" in both.read_text("utf-8")


def test_export_refuses_a_language_that_is_not_there(master):
    result = _run("export", str(master), "--lang", "fr")

    assert result.exit_code == 1 and "has no 'fr' text" in result.output
    assert not (master.parent / "subs_fr.srt").exists()


def test_romanize(master):
    assert _run("romanize", str(master)).exit_code == 0
    assert "ocha desu." in (master.parent / "subs_romaji.srt").read_text("utf-8")
    assert json.loads(master.read_text("utf-8"))["segments"][0]["romaji"] == "ocha desu."


def test_a_corrected_track_is_kept(master):
    corrected = master.parent / "subs_romaji.srt"
    assert "kept as" not in _run("romanize", str(master)).output
    assert "kept as" not in _run("romanize", str(master)).output
    corrected.write_text("corrected by hand", encoding="utf-8")

    assert "that version is kept as subs_romaji.srt.bak" in _run("romanize", str(master)).output
    assert (master.parent / "subs_romaji.srt.bak").read_text("utf-8") == "corrected by hand"


def test_translate_saves_while_it_works(tmp_path, monkeypatch):
    # The window can be closed, or the power can fail, and then nothing is saved at the end.
    path = tmp_path / "master.json"
    save_master(MasterDocument(Meta(source="a.mkv"), [Segment(n, n, n + 0.9, f"行{n}") for n in range(1, 5)]), path)
    monkeypatch.setattr(cli.io, "now_and_then", functools.partial(cli.io.now_and_then, every=0))
    lines, seen, broken = tmp_path / "translations.json", [], []

    class Slow:
        name, batch_size = "slow", 2

        def translate(self, wanted, target, **_):
            seen.append(lines.read_text("utf-8").count("EN ") if lines.exists() else 0)
            if len(seen) > 1 and broken:
                raise RuntimeError("the quota is used up")
            return [f"EN {line}" for line in wanted]

        def close(self):
            pass

    monkeypatch.setattr("jp2subs.translation.engine.build_provider", lambda *_args, **_kw: Slow())
    result = _run("translate", str(path), "--to", "en")
    assert result.exit_code == 0, result.output
    assert seen == [0, 2]
    # Done, unless it is asked for.
    _run("translate", str(path), "--to", "en")
    assert len(seen) == 2
    _run("translate", str(path), "--to", "en", "--again")
    assert len(seen) == 4

    # A line that was corrected, and a service that gives up.
    path.write_text(path.read_text("utf-8").replace('"ja_raw": "行3"', '"ja_raw": "直した行"'), encoding="utf-8")
    _run("translate", str(path), "--to", "en")
    assert len(seen) == 5 and "EN 直した行" in (tmp_path / "subs_en.srt").read_text("utf-8")
    broken.append(True)
    seen.clear()
    output = _run("translate", str(path), "--to", "en", "--again").output.replace("\n", " ")
    assert "2 of 4 lines are done" in output and "Leave --again out next time" in output
    assert "EN 直した行" in (tmp_path / "subs_en.srt").read_text("utf-8") and "EN 行4" in path.read_text("utf-8")


def test_translate_keeps_what_arrived_before_a_failure(master, monkeypatch):
    def half(doc, targets, **options):
        assert options["glossary"] == "お茶 = tea"
        doc.segments[0].translations["es"] = "Aquí está el té."
        raise RuntimeError("connection lost")

    monkeypatch.setattr("jp2subs.translation.translate_document", half)
    glossary = master.parent / "names.txt"
    glossary.write_text("お茶 = tea", encoding="utf-8")
    result = _run("translate", str(master), "--to", "es", "--glossary", str(glossary))

    assert isinstance(result.exception, RuntimeError)
    assert "té" in master.read_text("utf-8")


# -- components and keys ---------------------------------------------------


def test_names_lead_to_the_format_this_machine_runs(radeon):
    assert cli._resolve_component_key("large-v3-turbo") == "ggml:large-v3-turbo"
    assert cli._resolve_component_key("model:large-v3") == "model:large-v3"
    assert cli._resolve_component_key("engine") == "engine:ggml"
    assert cli._resolve_component_key("translator") == "translate:hy-mt3-7b"
    assert cli._resolve_component_key("translator-light") == "translate:hy-mt3-1.8b"
    assert cli._resolve_component_key("ja-760m") == "model:ja-760m"


def test_component_list_shows_whole_keys(manager, install):
    install("model:small")
    output = _run("components", "list").output

    assert "model:large-v3-turbo" in output
    assert "installed" in output


def test_an_unknown_component_is_refused():
    assert _run("components", "install", "nope").exit_code != 0
    assert _run("components", "remove", "owner/never-installed").exit_code != 0


def test_remove_takes_the_format_that_is_installed(manager, install, radeon):
    folder = install("model:large-v3-turbo")  # from version 2; this card would get the other one now
    assert "Removed model:large-v3-turbo" in _run("components", "remove", "large-v3-turbo").output
    assert not folder.exists()
    assert "is not installed" in _run("components", "remove", "large-v3-turbo").output

    install("model:large-v3-turbo")
    install("ggml:large-v3-turbo")
    assert "installed twice" in _run("components", "remove", "large-v3-turbo").output


def test_only_what_is_typed_wins_over_the_settings(manager, install, tmp_path):
    install("model:small")
    settings = config.AppConfig()
    settings.defaults.vad, settings.defaults.beam_size = False, 8
    config.save_config(settings)

    job = cli._make_job(tmp_path / "a.mkv", tmp_path, vad=None, beam_size=None)
    assert (job.vad, job.beam_size) == (False, 8)
    job = cli._make_job(tmp_path / "a.mkv", tmp_path, vad=True, beam_size=2)
    assert (job.vad, job.beam_size) == (True, 2)


def test_verify_reports_damage(manager, install):
    folder = install("ggml:small")
    assert _run("components", "verify", "ggml:small").exit_code == 0
    next(folder.iterdir()).write_bytes(b"cut")

    # The small test catalog has no hashes, so size is what counts there.
    assert not manager.is_installed("ggml:small")


def test_keys_are_asked_for_and_never_shown():
    result = _run("keys", "set", "deepl", answers="top-secret:fx\n")
    assert result.exit_code == 0 and "top-secret" not in result.output
    assert keystore.get("deepl") == "top-secret:fx"

    listed = _run("keys", "list").output
    assert "stored" in listed and "top-secret" not in listed
    _run("keys", "remove", "deepl")
    assert keystore.get("deepl") == ""
    assert _run("keys", "set", "myspace").exit_code != 0


# -- health ----------------------------------------------------------------


def test_doctor_says_what_to_do(monkeypatch):
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    result = _run("doctor")

    assert result.exit_code == 1
    assert "jp2subs components install ffmpeg" in result.output
    assert "jp2subs setup" in result.output


def test_a_run_that_starts_over_every_time_never_ends(monkeypatch, tmp_path):
    source = tmp_path / "a.mkv"
    source.write_bytes(b"0")

    class Broken:
        def __init__(self, callbacks):
            pass

        def run_all(self, queue):
            return [JobResult(job.source, job.workdir, problems=["It broke off."], renewed=renewed) for job in queue]

    monkeypatch.setattr(cli, "PipelineRunner", Broken)
    renewed = True
    assert "Leave --again out next time" in _run("run", str(source), "--to", "en", "--again").output
    assert "--again" not in _run("run", str(source), "--to", "en").output
    # It never got as far as making anything new. Without --again it would take the old for the new.
    renewed = False
    assert "--again" not in _run("run", str(source), "--to", "en", "--again").output


def test_a_translation_that_never_began_is_not_continued(tmp_path, monkeypatch):
    path = tmp_path / "master.json"
    save_master(MasterDocument(Meta(source="a.mkv"), [Segment(1, 0, 2, "お茶です。")]), path)

    def missing(*_args, **_kw):
        raise RuntimeError("The AI translator is not installed.")

    monkeypatch.setattr("jp2subs.translation.engine.build_provider", missing)
    assert "--again" not in _run("translate", str(path), "--to", "en", "--again").output


def test_translate_writes_the_subtitles_even_when_the_lines_cannot_be_kept(tmp_path, monkeypatch):
    path = tmp_path / "master.json"
    save_master(MasterDocument(Meta(source="a.mkv"), [Segment(1, 0, 2, "お茶です。")]), path)
    monkeypatch.setattr("jp2subs.translation.engine.build_provider", lambda *_args, **_kw: Tea())
    monkeypatch.setattr("jp2subs.translation.Memory.save", lambda self: (_ for _ in ()).throw(PermissionError(13, "in use")))
    result = _run("translate", str(path), "--to", "en")
    assert result.exit_code == 0 and "translations.json could not be saved" in result.output.replace("\n", " ")
    assert "Tea." in (tmp_path / "subs_en.srt").read_text("utf-8")


class Tea:
    name, batch_size = "tea", 20

    def translate(self, wanted, target, **_):
        return ["Tea."] * len(wanted)

    def close(self):
        pass


def test_the_report_is_safe_to_share(monkeypatch, tmp_path):
    keystore.put("deepl", "top-secret:fx")
    assert "top-secret" not in diagnostics.report()

    model = tmp_path / "Clients" / "tanaka-interview.bin"
    model.parent.mkdir()
    model.write_bytes(b"lmgg" + b"0" * 12)
    settings = config.AppConfig()
    settings.defaults.model_size = str(model)
    config.save_config(settings)
    monkeypatch.setattr("jp2subs.runtime.manager.ComponentManager._can_run", lambda self, engine: True)
    assert "a model from this computer" in diagnostics.report() and "tanaka" not in diagnostics.report()

    # Spelled the way Windows does, on whatever system this runs.
    monkeypatch.setattr(diagnostics.Path, "home", classmethod(lambda cls: PureWindowsPath("C:/Users/Maho")))
    assert diagnostics.anonymous(r"C:\Users\Maho\x and c:/users/maho/y") == r"~\x and ~/y"
    assert diagnostics.anonymous(r"D:\backup\Maho\z") == r"D:\backup\<user>\z"


def test_notices_are_shown_once():
    path = config.default_config_path()
    path.parent.mkdir(parents=True)
    path.write_text("broken [", encoding="utf-8")

    assert "damaged" in _run("languages").output
    assert "damaged" not in _run("languages").output


# -- guided runs -----------------------------------------------------------


def test_the_wizard_builds_a_job(jobs, tmp_path, manager, install):
    install("model:small")
    keystore.put("deepl", "k")
    source = tmp_path / "a.mp3"
    source.write_bytes(b"0")
    # file, folder, romaji: yes, languages, format: VTT
    result = _run("wizard", answers=f'"{source}"\n{tmp_path / "out"}\n2\nxx\nen\n2\n')

    assert result.exit_code == 0, result.output
    [job] = jobs
    assert (job.source, job.workdir) == (source, tmp_path / "out")
    assert (job.generate_romaji, job.target_languages, job.translate_engine, job.fmt) == (True, ["en"], "deepl", "vtt")


def test_a_model_from_this_computer_is_enough_everywhere(jobs, tmp_path, manager, install):
    own = tmp_path / "my model"
    own.mkdir()
    (own / "model.bin").write_bytes(b"0")
    settings = config.AppConfig()
    settings.defaults.model_size = str(own)
    config.save_config(settings)
    install("tool:ffmpeg")
    source = tmp_path / "a.mp3"
    source.write_bytes(b"0")

    assert "my model (from this computer)" in _run("setup").output  # and nothing is downloaded
    [check] = [item for item in diagnostics.checks() if item.name == "Speech model"]
    assert check.ok and "my model" in check.detail
    result = _run("wizard", answers=f"{source}\n\n1\n1\n")
    assert result.exit_code == 0, result.output
    assert [job.model_size for job in jobs] == [str(own)]


def test_the_wizard_needs_a_file_and_a_model(tmp_path):
    assert "File not found" in _run("wizard", answers="/no/such/file.mp4\n").output
    source = tmp_path / "a.mp3"
    source.write_bytes(b"0")
    assert "jp2subs setup" in _run("wizard", answers=f"{source}\n").output


def test_finalize_copies_a_sidecar(tmp_path):
    movie, subs = tmp_path / "Movie.mkv", tmp_path / "work" / "subs_en.srt"
    subs.parent.mkdir()
    movie.write_bytes(b"0")
    subs.write_text("x", encoding="utf-8")

    assert _run("finalize", answers=f"{movie}\n{subs}\n1\n\n").exit_code == 0
    assert (tmp_path / "Movie.en.srt").exists()


# -- entry point -----------------------------------------------------------


def test_errors_are_one_line(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["jp2subs", "export", "missing.json"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()

    assert stopped.value.code == 1
    output = capsys.readouterr().out
    assert output.startswith("Error:") and "Traceback" not in output


def test_version():
    from jp2subs import __version__

    assert __version__ in _run("--version").output
