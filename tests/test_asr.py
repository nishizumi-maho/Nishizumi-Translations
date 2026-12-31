"""Speech recognition around the engines: what they are given and what is made of the answer."""
from __future__ import annotations

import json
import math
import sys
import types
import wave
from array import array
from pathlib import Path

import pytest

from jp2subs import asr, process
from jp2subs.asr import cleanup, faster, whispercpp
from jp2subs.asr.base import AsrError, AsrHooks, AsrOptions, SpeechModel
from jp2subs.asr.speech import Loudness, SpeechMap, TimeMap, condense, tidy_starts, wav_duration
from jp2subs.models import RawSegment, Transcript, Word


def _wav(path: Path, *pieces: tuple[float, int]) -> Path:
    """Pieces of (seconds, loudness): a tone, or silence at 0."""

    samples = array("h")
    for seconds, level in pieces:
        samples.extend(int(level * math.sin(i / 6)) for i in range(int(seconds * 16000)))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(samples.tobytes())
    return path


# -- where somebody speaks -------------------------------------------------


def test_long_silences_are_left_out_and_times_mapped_back(tmp_path):
    audio = _wav(tmp_path / "a.wav", (3, 9000), (20, 0), (3, 9000))
    speech = SpeechMap([(0.0, 3.0), (23.0, 26.0)], 26.0)
    chunks = speech.chunks(Loudness(audio))

    assert chunks == [(0.0, 3.4), (22.6, 26.0)]
    times = condense(audio, tmp_path / "short.wav", chunks)
    assert wav_duration(tmp_path / "short.wav") == pytest.approx(6.8, abs=0.01)
    assert times.original(1.0) == pytest.approx(1.0)
    assert times.original(4.0) == pytest.approx(23.2)
    # A word ending exactly at the cut ends before it, not twenty seconds later.
    assert times.original(3.4, ending=True) == pytest.approx(3.4)
    assert times.original(3.4) == pytest.approx(22.6)


def test_music_between_lines_is_only_skipped_when_it_is_long(tmp_path):
    audio = _wav(tmp_path / "a.wav", (3, 9000), (6, 9000), (3, 9000))

    assert SpeechMap([(0.0, 3.0), (9.0, 12.0)], 12.0).chunks(Loudness(audio)) == [(0.0, 12.0)]


def test_short_pauses_stay():
    assert SpeechMap([(0.5, 3.0), (3.8, 6.0)], 6.5).chunks() == [(0.0, 6.5)]


def test_a_faint_voice_is_kept_although_it_places_no_line():
    speech = SpeechMap([(0.0, 2.0)], 60.0, [(0.0, 2.0), (40.0, 41.0)])

    assert any(start <= 40.0 and end >= 41.0 for start, end in speech.chunks())
    assert speech.coverage(40.0, 41.0) == 1.0
    assert speech.region_at(40.5) is None


def test_a_whisper_gets_a_clip_of_its_own():
    speech = SpeechMap([(1.0, 3.0)], 20.0, [(0.9, 3.2), (10.0, 11.0), (15.0, 15.1)])

    assert [pytest.approx(clip) for clip in speech.clips()] == [(0.85, 3.15), (9.85, 11.15)]
    assert speech.bounds(9.85, 11.15) == (10.0, 11.0)


def test_a_faint_sound_does_not_pull_the_next_line_forward():
    # From a news broadcast: the line at 2.91 used to appear at 1.71.
    speech = SpeechMap([(2.91, 5.15)], 20.0, [(1.76, 2.72), (2.85, 5.2)])
    clips = speech.clips()

    assert [pytest.approx(clip) for clip in clips] == [(1.61, 2.815), (2.815, 5.3)]
    assert [speech.bounds(*clip) for clip in clips] == [(1.76, 2.72), (2.91, 5.15)]


@pytest.mark.parametrize(
    ("sure", "whisper", "expected"),
    [
        ([(0, 5), (10, 18)], [(5.2, 9.8)], [(0, 5.1), (5.1, 9.9), (9.9, 18.15)]),
        ([(12, 18)], [(0, 11.8), (18.2, 30)], [(0, 11.9), (11.9, 18.1), (18.1, 30)]),
    ],
)
def test_a_long_phrase_is_not_cut_inside_a_voice(sure, whisper, expected):
    assert [pytest.approx(clip) for clip in SpeechMap(sure, 30.0, [*sure, *whisper]).clips()] == expected


def test_phrases_for_clip_models_have_a_limit():
    speech = SpeechMap([(0.0, 10.0), (10.6, 25.0)], 30.0)
    clips = speech.clips(longest=15.0)

    assert all(end - start <= 15.0 for start, end in clips)
    assert clips[0][0] == 0.0 and clips[-1][1] >= 25.0


def test_no_voice_at_all():
    assert not SpeechMap([], 30.0)
    assert SpeechMap([], 30.0).chunks() == []


# -- taking out what was made up -------------------------------------------


def _said(text: str, start: float = 0.0, length: float = 2.0) -> RawSegment:
    step = length / len(text)
    return RawSegment(start, start + length, text, [Word(ch, start + i * step, start + (i + 1) * step) for i, ch in enumerate(text)])


def test_the_famous_sign_off_goes_only_when_nobody_spoke():
    invented, real = _said("ご視聴ありがとうございました。", 50.0), _said("ご視聴ありがとうございました。", 10.0)
    transcript = Transcript([real, invented], duration=60.0, speech=[(9.8, 12.2)])
    cleanup.clean(transcript)

    assert transcript.segments == [real]
    assert transcript.dropped[0]["reason"] == "invented over silence"
    assert transcript.dropped[0]["start"] == 50.0


def test_nothing_goes_without_evidence():
    transcript = Transcript([_said("ありがとうございました")], duration=5.0)

    assert len(cleanup.clean(transcript).segments) == 1


def test_a_loop_inside_a_line_is_kept_once():
    transcript = cleanup.clean(Transcript([_said("そうだね、" * 12 + "うん")], duration=5.0))
    [segment] = transcript.segments

    assert segment.text == "そうだね、うん"
    assert "".join(word.text for word in segment.words) == segment.text


@pytest.mark.parametrize("text", ["ははははははははははは", "わーーーーーーーっ！", "ドドドドドドドドド", "やだやだやだやだやだ"])
def test_real_repetition_stays(text):
    assert cleanup.clean(Transcript([_said(text)], duration=5.0)).segments[0].text == text


def test_the_same_line_over_and_over():
    long = [_said("それでは次のニュースです。", i * 2.0) for i in range(6)]
    short = [_said("はい。", 20 + i) for i in range(4)]
    kept = cleanup.clean(Transcript([*long, *short], duration=40.0)).segments

    assert [segment.text for segment in kept] == ["それでは次のニュースです。", *["はい。"] * 4]


def test_the_same_line_whispered_three_times():
    # Nothing here is a sure voice, but one does begin before every line.
    lines = [_said("だいじょうぶだよ", start) for start in (10.0, 14.0, 18.0)]
    faint = [(10.0, 12.0), (14.0, 16.0), (18.0, 20.0)]
    assert len(cleanup.clean(Transcript([*lines], 30.0, speech=[], faint_speech=faint)).segments) == 3
    assert len(cleanup.clean(Transcript([*lines], 30.0, speech=[], faint_speech=[(9.0, 21.0)])).segments) == 1


def test_people_do_say_the_same_thing_one_after_the_other():
    greetings = [_said("おはようございます。", 10.0 + 4 * i) for i in range(3)]
    voices = [(item.start, item.end) for item in greetings]
    assert len(cleanup.clean(Transcript(greetings, duration=30.0, speech=voices)).segments) == 3
    # The first was said, the other two are echoes in the silence after it.
    assert len(cleanup.clean(Transcript(greetings, duration=30.0, speech=voices[:1])).segments) == 1

    loop = [_said("おはようございます。", 2.0 * i) for i in range(12)]
    assert len(cleanup.clean(Transcript(loop, duration=30.0, speech=[(0.0, 24.0)])).segments) == 1
    assert len(cleanup.clean(Transcript(loop, duration=30.0, speech=[(0.0, 24.0)]), by_clip=True).segments) == 12


# -- whisper.cpp -----------------------------------------------------------


def _token(text: str, dtw: int, p: float = 0.9) -> dict:
    return {"text": text, "t_dtw": dtw, "p": p, "offsets": {"from": 0, "to": 5000}}


def test_token_times_become_word_times():
    item = {
        "text": "お茶です",
        "offsets": {"from": 0, "to": 5000},
        "tokens": [_token("[_BEG_]", -1), _token("お茶", 330), _token("です", 370)],
    }
    speech = SpeechMap([(3.0, 4.0)], 5.0)
    [segment] = whispercpp.parse_segments([item], TimeMap([(0.0, 0.0, 5.0)]), speech, timed=True)

    assert segment.text == "お茶です"
    assert [word.text for word in segment.words] == ["お茶", "です"]
    # whisper.cpp says the segment starts at 0; the voice starts at 3.
    assert segment.start == pytest.approx(3.0, abs=0.05)
    assert segment.words[1].start == pytest.approx(3.3)
    assert segment.end == pytest.approx(3.7)


def test_half_a_character_at_a_segment_edge_is_dropped():
    item = {"text": "はい\ufffd", "offsets": {"from": 0, "to": 1000}, "tokens": []}
    [segment] = whispercpp.parse_segments([item], TimeMap([]), None, timed=False)

    assert segment.text == "はい"


@pytest.fixture
def fake_engine(tmp_path, monkeypatch):
    """whisper.cpp with its programs replaced by a script of exit codes."""

    script = {"codes": [0], "commands": [], "environments": [], "voices": [(10, 150)]}

    def stream(command, *, cwd=None, env=None, on_line=None, **_):
        command = [str(part) for part in command]
        if "vad" in command[0]:
            lines = [f"start = {a}.00, end = {b}.00" for a, b in script["voices"]]
            return 0, "\n".join([f"Detected {len(lines)} speech segments", *lines])
        script["commands"].append(command)
        script["environments"].append(env or {})
        code = script["codes"].pop(0) if len(script["codes"]) > 1 else script["codes"][0]
        if code == 0:
            on_line("ggml_vulkan: 0 = AMD Radeon RX 6900 XT (AMD proprietary driver)")
            item = {"text": "はい", "offsets": {"from": 0, "to": 1500}, "tokens": [_token("はい", 60)]}
            names = [value for flag, value in zip(command, command[1:], strict=False) if flag == "-f"]
            for name in names:
                on_line(f"main: processing '{name}' (32000 samples, 2.0 sec), 4 threads")
                if "-nt" not in command:
                    on_line("[00:00:00.000 --> 00:00:01.500]  はい")
                target = "result.json" if len(names) == 1 else f"{name}.json"
                (Path(cwd) / target).write_text(json.dumps({"transcription": [item]}), encoding="utf-8")
        return code, "error: something broke"

    monkeypatch.setattr(whispercpp.process, "stream", stream)
    tools = whispercpp.Tools(Path("whisper-cli"), Path("whisper-vad"), Path("silero.bin"), lambda: {"GGML_VK_VISIBLE_DEVICES": "1"})
    script["engine"] = whispercpp.WhisperCpp(tools, tmp_path / "work")
    script["audio"] = _wav(tmp_path / "ひらがな.wav", (2, 9000))
    return script


MODEL = SpeechModel("ggml:large-v3-turbo", "ggml", "model.bin", dtw="large.v3.turbo")


def _listen(fake, options=None, log=None):
    return fake["engine"].transcribe(fake["audio"], MODEL, options or AsrOptions(), AsrHooks(on_log=log))


def test_a_run_on_the_graphics_card(fake_engine):
    ticks = []
    hooks = AsrHooks(on_tick=lambda seconds, text: ticks.append((seconds, text)))
    transcript = fake_engine["engine"].transcribe(fake_engine["audio"], MODEL, AsrOptions(), hooks)

    assert transcript.device == "AMD Radeon RX 6900 XT"
    assert [segment.text for segment in transcript.segments] == ["はい"]
    assert transcript.speech == [(0.1, 1.5)]
    assert ticks == [(1.5, "はい")]
    [command] = fake_engine["commands"]
    # Carrying text over makes it loop; its own silence filter glues lines together.
    assert command[command.index("-mc") + 1] == "0"
    assert "--vad" not in command
    # The program cannot open a path with Japanese in it, so it gets a plain name.
    assert command[command.index("-f") + 1] == "audio.wav"
    assert fake_engine["environments"][0]["GGML_VK_VISIBLE_DEVICES"] == "1"
    assert list((fake_engine["engine"].workspace).iterdir()) == []


def test_a_model_for_short_clips_reports_each_of_them(fake_engine):
    fake_engine["voices"] = [(10, 50), (100, 130), (180, 195)]
    ticks = []
    model = SpeechModel("ggml:anime-whisper", "ggml", "model.bin", clip_only=True)
    hooks = AsrHooks(on_tick=lambda seconds, text: ticks.append(round(seconds, 2)))
    transcript = fake_engine["engine"].transcribe(fake_engine["audio"], model, AsrOptions(), hooks)

    assert len(transcript.segments) == 3
    assert ticks == [0.0, 0.85, 1.65]


def test_more_candidates_than_the_engine_follows(fake_engine):
    log = []
    _listen(fake_engine, AsrOptions(beam_size=20, best_of=10), log.append)
    [command] = fake_engine["commands"]

    assert command[command.index("-bs") + 1] == command[command.index("-bo") + 1] == "8"
    assert "at most 8" in log[0]


def test_a_crashing_driver_costs_a_retry_and_not_the_file(fake_engine):
    fake_engine["codes"] = [0xC0000005, 0xC0000005, 0]
    log = []
    transcript = _listen(fake_engine, log=log.append)

    assert len(fake_engine["commands"]) == 3
    assert fake_engine["environments"][1]["GGML_VK_DISABLE_COOPMAT"] == "1"
    assert "-ng" in fake_engine["commands"][2]
    assert transcript.device == "CPU"
    assert any("graphics driver crashed" in line for line in log)
    assert any("ran on the CPU" in line for line in log)


def test_when_nothing_works_the_reason_is_given(fake_engine):
    fake_engine["codes"] = [0xC0000135]

    with pytest.raises(AsrError, match="Visual C\\+\\+"):
        _listen(fake_engine)


def test_the_processor_can_be_asked_for(fake_engine):
    _listen(fake_engine, AsrOptions(device="cpu"))

    assert len(fake_engine["commands"]) == 1 and "-ng" in fake_engine["commands"][0]


def test_a_silent_file_is_not_transcribed(fake_engine):
    fake_engine["voices"] = []
    transcript = _listen(fake_engine)

    assert transcript.segments == [] and transcript.speech == []
    assert fake_engine["commands"] == []


@pytest.mark.skipif(not process.IS_WINDOWS, reason="only Windows passes arguments in a code page")
def test_a_model_in_a_japanese_folder_is_still_reachable(tmp_path):
    folder = tmp_path / "モデル"
    folder.mkdir()
    (folder / "model.bin").write_bytes(b"0")
    work = folder / "work"
    work.mkdir()

    assert whispercpp._reachable(folder / "model.bin", work) == "..\\model.bin"


# -- faster-whisper --------------------------------------------------------


@pytest.fixture
def fake_faster(monkeypatch, tmp_path):
    seen = {"loads": [], "arguments": [], "broken": set()}

    class Model:
        def __init__(self, path, device, compute_type, cpu_threads):
            seen["loads"].append((device, compute_type))
            self.device = device

        def transcribe(self, samples, **arguments):
            seen["arguments"].append(arguments)
            seen["seconds"] = len(samples) / 16000

            def results():
                # The CUDA libraries load with the first window, not with the model.
                if self.device in seen["broken"]:
                    raise RuntimeError("Library cublas64_12.dll is not found")
                word = types.SimpleNamespace(word="はい", start=0.2, end=0.6, probability=0.8)
                yield types.SimpleNamespace(text=" はい", start=0.0, end=1.0, words=[word], no_speech_prob=0.1)

            return results(), None

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=Model))
    monkeypatch.setattr(faster, "_detect_speech", lambda samples, duration, hooks: SpeechMap([(0.1, 1.8)], duration))
    monkeypatch.setattr(faster, "cuda_available", lambda: False)
    seen["audio"] = _wav(tmp_path / "a.wav", (2, 9000))
    return seen


CT2_MODEL = SpeechModel("large-v3-turbo", "ct2", "folder")


def test_the_processor_runs_in_int8(fake_faster):
    transcript = faster.FasterWhisper().transcribe(fake_faster["audio"], CT2_MODEL, AsrOptions(compute_type="float16"), AsrHooks())

    assert fake_faster["loads"] == [("cpu", "int8")]
    assert transcript.segments[0].text == "はい"
    assert transcript.segments[0].confidence == pytest.approx(0.8)


def test_missing_cuda_libraries_lead_back_to_the_processor(fake_faster, monkeypatch):
    monkeypatch.setattr(faster, "cuda_available", lambda: True)
    fake_faster["broken"] = {"cuda"}
    log = []
    transcript = faster.FasterWhisper().transcribe(fake_faster["audio"], CT2_MODEL, AsrOptions(), AsrHooks(on_log=log.append))

    assert [device for device, _ in fake_faster["loads"]] == ["cuda", "cpu"]
    assert transcript.device == "CPU" and len(transcript.segments) == 1
    assert "cublas64_12.dll" in log[0]


def test_an_older_card_gets_a_format_it_can_calculate_in(monkeypatch):
    able = {"int8", "int8_float32", "float32"}  # a GTX 1060
    monkeypatch.setitem(sys.modules, "ctranslate2", types.SimpleNamespace(get_supported_compute_types=lambda device: able))
    assert faster._cuda_type(None) == faster._cuda_type("float16") == "int8_float32"
    assert faster._cuda_type("int8") == "int8"
    able.add("float16")
    assert faster._cuda_type(None) == "float16"


def test_a_card_that_refuses_leads_back_to_the_processor(fake_faster, monkeypatch):
    monkeypatch.setattr(faster, "cuda_available", lambda: True)

    def load(factory, path, device, options, real=faster._load):
        if device == "cuda":
            raise ValueError("Requested float16 compute type, but the target device does not support it")
        return real(factory, path, device, options)

    monkeypatch.setattr(faster, "_load", load)
    transcript = faster.FasterWhisper().transcribe(fake_faster["audio"], CT2_MODEL, AsrOptions(), AsrHooks())
    assert transcript.device == "CPU" and len(transcript.segments) == 1


def test_a_word_does_not_begin_before_the_silence_that_was_cut():
    # Whisper heard it across the cut: 0.3 s before it and 0.6 s after.
    speech = SpeechMap([(2.0, 10.0), (130.0, 134.0)], 140.0)
    words = [Word("この", 10.1, 130.6, 0.9), Word("電車", 130.6, 131.0, 0.9)]
    tidy_starts(words, speech)

    assert (words[0].start, words[1].start) == (130.0, 130.6)


def test_a_word_next_to_a_cut_stays_on_its_side():
    times = TimeMap([(0.0, 0.0, 10.4), (10.4, 129.6, 10.0)])

    assert times.span(10.1, 11.0) == pytest.approx((129.6, 130.2))  # the first word after two minutes of silence
    assert times.span(9.6, 10.6) == pytest.approx((9.6, 10.4))  # the last one before it
    assert times.span(3.0, 3.5) == (3.0, 3.5)


def test_the_first_word_after_a_pause_goes_with_its_own_voice(tmp_path):
    # Something faint went on after the last word, so more of this one lies before the cut than after it.
    audio = _wav(tmp_path / "a.wav", (10.3, 9000), (19.7, 0), (3, 9000))
    speech = SpeechMap([(0.0, 10.0), (30.0, 33.0)], 33.0, [(0.0, 10.3), (30.0, 33.0)])
    times = condense(audio, tmp_path / "short.wav", speech.chunks(), speech)

    assert times.pieces == [(0.0, 0.0, pytest.approx(10.7)), (pytest.approx(10.7), pytest.approx(29.6), pytest.approx(3.4))]
    assert times.leads == pytest.approx([0.0, 0.4])
    assert times.span(10.0, 11.35) == pytest.approx((29.6, 30.25))
    assert times.span(10.0, 10.85) == pytest.approx((10.0, 10.7))
    # With music in the gap two seconds of it stay, and a word that ends in those belongs to nobody after them.
    assert TimeMap(times.pieces, [2.0, 2.0]).span(10.0, 11.35) == pytest.approx((10.0, 10.7))


def test_a_clip_model_gets_nothing_where_nobody_speaks(fake_faster, monkeypatch):
    monkeypatch.setattr(faster, "_detect_speech", lambda samples, duration, hooks: SpeechMap([], duration))
    model = SpeechModel("anime-whisper", "ct2", "folder", clip_only=True)
    transcript = faster.FasterWhisper().transcribe(fake_faster["audio"], model, AsrOptions(), AsrHooks())

    assert transcript.segments == [] and fake_faster["loads"] == []


def test_settings_that_make_japanese_loop_are_off(fake_faster):
    options = AsrOptions(extra={"repetition_penalty": 1.1, "suppress_tokens": -1})
    faster.FasterWhisper().transcribe(fake_faster["audio"], CT2_MODEL, options, AsrHooks())
    [arguments] = fake_faster["arguments"]

    assert arguments["condition_on_previous_text"] is False
    assert arguments["language"] == "ja"
    assert arguments["repetition_penalty"] == 1.1
    assert "suppress_tokens" not in arguments
    # One fixed temperature would switch off the retries of a failed window.
    assert "temperature" not in arguments


# -- choosing the engine ---------------------------------------------------


def test_a_missing_model_is_explained():
    with pytest.raises(AsrError, match="not installed.*Components page"):
        asr.resolve_model("large-v3")


def test_a_model_without_its_engine_is_explained(manager, install, windows, tmp_path):
    install("ggml:small")

    with pytest.raises(AsrError, match="graphics card engine"):
        asr.recognise(_wav(tmp_path / "a.wav", (1, 0)), "ggml:small")
