"""Audio tracks, naming, and what FFmpeg makes of it all.

The tests at the end run a real FFmpeg on one-second clips the size of a stamp.
They are about file names, tracks and formats, not about picture quality.
"""
from __future__ import annotations

import json
import subprocess
import wave
from array import array
from pathlib import Path

import pytest

from jp2subs import audio, video
from jp2subs.audio import AudioTrack, pick_track
from jp2subs.process import Cancelled
from jp2subs.video import BurnStyle, MediaInfo, Stream, SubtitleTrack, build_out_path

SRT = "1\n00:00:00,100 --> 00:00:00,900\n{}\n"


# -- which sound to listen to ----------------------------------------------


@pytest.mark.parametrize(
    ("tracks", "chosen"),
    [
        ([AudioTrack(0, language="eng", default=True), AudioTrack(1, language="jpn")], 1),
        ([AudioTrack(0, language="jpn", title="Commentary"), AudioTrack(1, language="jpn")], 1),
        ([AudioTrack(0, title="English 5.1"), AudioTrack(1, title="日本語")], 1),
        ([AudioTrack(0, language="ger"), AudioTrack(1, language="fre", default=True)], 1),
        ([AudioTrack(0), AudioTrack(1)], 0),
    ],
)
def test_the_japanese_track_is_picked(tracks, chosen):
    # The first one is often a dub, which turns into pages of confident nonsense.
    assert pick_track(tracks).index == chosen


def test_no_track_at_all():
    assert pick_track([]) is None


def test_supported_files():
    assert audio.is_video(Path("a.MKV")) and audio.is_audio(Path("b.opus"))
    assert not audio.is_supported(Path("c.txt"))
    assert "*.mkv" in audio.file_filter()


# -- names -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("subtitle", "mode", "container", "expected"),
    [
        ("subs_pt-BR.srt", "sidecar", None, "Movie.pt-BR.srt"),
        ("subs_romaji.ass", "sidecar", None, "Movie.romaji.ass"),
        ("whatever.srt", "sidecar", None, "Movie.srt"),
        ("subs_en.srt", "softcode", "mp4", "Movie.mp4"),
        ("subs_en.srt", "hardcode", "mp4", "Movie.hard.mp4"),
        ("subs_en.srt", "hardcode", "mkv", "Movie.hard.mkv"),
        # The same name as the video would overwrite it.
        ("subs_en.srt", "softcode", "mkv", "Movie.subs.mkv"),
    ],
)
def test_results_are_named_after_the_video(tmp_path, subtitle, mode, container, expected):
    result = build_out_path(tmp_path / "Movie.mkv", subtitle, None, True, None, container, mode)

    assert result == tmp_path / expected


def test_two_subtitles_never_land_on_one_name(tmp_path):
    names = ("subs_en.srt", "subs_en_bilingual.srt", "first.srt", "second.srt", "second.ass")
    targets = video.sidecar_targets(tmp_path / "Movie.mkv", [Path(name) for name in names], None)

    assert [path.name for path in targets] == [
        "Movie.en.srt", "Movie.en.bilingual.srt", "Movie.srt", "Movie.second.srt", "Movie.ass",
    ]  # fmt: skip


def test_a_name_can_be_given():
    assert build_out_path("Movie.mp4", "s.srt", Path("out"), True, ".soft", "mkv", "softcode") == Path("out/Movie.soft.mkv")
    assert build_out_path("Movie.mp4", "s.srt", None, True, None, "mkv", "softcode", out="x.mkv") == Path("x.mkv")


def test_nothing_is_written_over_an_input(tmp_path):
    movie, subs = tmp_path / "Movie.mkv", tmp_path / "s.srt"
    movie.write_bytes(b"0")
    subs.write_text(SRT.format("はい"), encoding="utf-8")

    with pytest.raises(ValueError, match="replace one of the input files"):
        video.mux(movie, [SubtitleTrack(subs)], movie)
    with pytest.raises(ValueError, match="replace the video"):
        video.copy_sidecar(movie, subs, movie)
    # A subtitle that is already in the right place is left there.
    assert video.copy_sidecar(movie, subs, subs).read_text("utf-8") == SRT.format("はい")


def test_a_track_knows_its_language(tmp_path):
    (tmp_path / "subs_en_bilingual.srt").write_text("x", encoding="utf-8")
    (tmp_path / "mystery.srt").write_text(SRT.format("こんにちは"), encoding="utf-8")
    (tmp_path / "plain.srt").write_text(SRT.format("Hello"), encoding="utf-8")

    def shown(name, language=None):
        track = SubtitleTrack.from_file(tmp_path / name, language)
        return track.language, track.title

    assert shown("subs_en_bilingual.srt") == ("eng", "English + Japanese")
    assert shown("mystery.srt") == ("jpn", "Japanese")
    assert shown("plain.srt") == ("und", "")
    assert shown("plain.srt", "pt-BR") == ("por", "Portuguese (Brazil)")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "cp932"])
def test_old_encodings_are_read(tmp_path, encoding):
    path = tmp_path / "s.srt"
    path.write_bytes(SRT.format("こんにちは、世界").encode(encoding))

    assert "こんにちは、世界" in video._read_text(path)


def test_what_a_container_can_hold():
    assert video.validate_subtitle_format("mkv", "a.ass") == "ass"
    assert video.validate_subtitle_format("mkv", "a.vtt") == "srt"
    assert video.validate_subtitle_format("mp4", "a.srt") == "mov_text"
    with pytest.raises(ValueError, match="MP4 does not support ASS"):
        video.validate_subtitle_format("mp4", "a.ass")
    with pytest.raises(ValueError, match="not a subtitle file"):
        video.validate_subtitle_format("mkv", "a.txt")


# -- options for FFmpeg ----------------------------------------------------


def test_existing_tracks_are_carried_over_untouched():
    info = MediaInfo(10, (
        Stream(0, "video", "h264"),
        Stream(1, "audio", "flac"),
        Stream(2, "subtitle", "ass", default=True),
        Stream(3, "attachment", "ttf"),
        Stream(4, "data", "bin"),
    ))  # fmt: skip
    kept, options = video._keep_streams(info, "mkv", print)

    assert kept == 1
    assert [options[i + 1] for i, value in enumerate(options) if value == "-map"] == ["0:0", "0:1", "0:2", "0:3"]
    # Version 2 turned every existing ASS track into plain SRT.
    assert not any(value.startswith("-c:s") for value in options)
    assert options[options.index("-disposition:s:0") + 1] == "-default"


def test_a_cover_picture_does_not_get_the_tag_of_the_video():
    streams = (Stream(0, "video", "mjpeg"), Stream(1, "video", "hevc"), Stream(2, "audio", "aac"))
    _, options = video._keep_streams(MediaInfo(streams=streams), "mp4", lambda line: None)

    assert options[options.index("-tag:v:1") + 1] == "hvc1" and "-tag:v" not in options


def test_a_finished_encode_survives_a_file_that_is_open(tmp_path, monkeypatch):
    def refuse(source, target):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(video, "replace_atomically", refuse)
    old, log = tmp_path / "Movie.hard.mp4", []
    old.write_bytes(b"old")
    with video._finished_file(old, [], log.append) as output:
        output.partial.write_bytes(b"an hour of work")

    assert output.path.name == "Movie.hard (2).mp4" and output.path.read_bytes() == b"an hour of work"
    assert old.read_bytes() == b"old" and "could not be replaced" in log[0]
    with pytest.raises(RuntimeError), video._finished_file(old, [], log.append) as output:
        output.partial.write_bytes(b"half")
        raise RuntimeError("ffmpeg stopped")
    assert not output.partial.exists()


def test_what_mp4_cannot_hold_is_converted_or_left_out():
    info = MediaInfo(10, (
        Stream(0, "video", "hevc"),
        Stream(1, "audio", "dts", channels=6),
        Stream(2, "audio", "aac"),
        Stream(3, "subtitle", "hdmv_pgs_subtitle"),
        Stream(4, "subtitle", "subrip"),
    ))  # fmt: skip
    log = []
    kept, options = video._keep_streams(info, "mp4", log.append)

    assert kept == 1
    assert "0:3" not in options
    assert options[options.index("-c:a:0") + 1] == "aac" and "-c:a:1" not in options
    assert options[options.index("-c:s:0") + 1] == "mov_text"
    assert options[options.index("-tag:v:0") + 1] == "hvc1"
    assert len(log) == 2


@pytest.mark.parametrize(
    ("codec", "wanted"),
    [
        ("libx264", ["-crf 18", "-preset slow", "-pix_fmt yuv420p"]),
        ("libx265", ["-crf 18", "-tag:v hvc1", "-pix_fmt yuv420p10le"]),
        ("h264_amf", ["-rc cqp", "-qp_i 18", "-pix_fmt nv12"]),
        ("hevc_nvenc", ["-cq 18", "-b:v 0", "-pix_fmt p010le"]),
        ("av1_qsv", ["-global_quality 18"]),
        ("av1_amf", ["-qp_i 72"]),
        ("libvpx-vp9", ["-crf 18"]),
    ],
)
def test_encoders_get_options_they_understand(codec, wanted):
    options = " ".join(video.encoder_arguments(codec, 18, ten_bit=True))

    assert all(item in options for item in wanted), options


def test_the_look_scales_with_the_script():
    style = BurnStyle(size=60, outline=3, alignment=8)
    full, converted = style.entries(1080), style.entries(288)

    assert full["Fontsize"] == "60.0" and converted["Fontsize"] == "16.0"
    # libass counts positions the old way here: 8 would be the left edge.
    assert full["Alignment"] == "6"
    assert BurnStyle(box="&H60000000").entries(1080)["BorderStyle"] == "4"


def test_awkward_names_are_escaped():
    escaped = video._escape_filter_value("C:/It's [here], 100%;")

    assert escaped == "C\\\\:/It\\\\\\'s \\[here\\]\\, 100%\\;"


# -- with a real FFmpeg ----------------------------------------------------


@pytest.fixture
def clip(real_ffmpeg, tmp_path):
    """One second of picture with an English and a Japanese sound track and a styled subtitle."""

    folder = tmp_path / "It's here, [v2] ひらがな"
    folder.mkdir()
    signs = folder / "signs.srt"
    signs.write_text(SRT.format("SIGN"), encoding="utf-8")
    target = folder / "動画's.mkv"
    command = [real_ffmpeg, "-v", "error", "-y", "-threads", "1"]
    command += ["-f", "lavfi", "-i", "testsrc=size=160x90:rate=5:duration=1"]
    command += ["-f", "lavfi", "-i", "sine=frequency=300:duration=1", "-f", "lavfi", "-i", "sine=frequency=900:duration=1"]
    command += ["-i", str(signs), "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:s"]
    command += ["-c:v", "libx264", "-preset", "ultrafast", "-c:a", "flac", "-c:s", "ass"]
    command += ["-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=jpn"]
    command += ["-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=Signs", str(target)]
    subprocess.run(command, check=True, capture_output=True, stdin=subprocess.DEVNULL)
    return target


def test_the_japanese_sound_is_extracted(clip, tmp_path):
    log = []
    result = audio.ingest_media(clip, tmp_path / "work", on_log=log.append)

    with wave.open(str(result), "rb") as handle:
        assert (handle.getframerate(), handle.getnchannels()) == (16000, 1)
        samples = memoryview(handle.readframes(8000)).cast("h")
    crossings = sum(1 for a, b in zip(samples, samples[1:], strict=False) if (a < 0) != (b < 0))
    assert crossings == pytest.approx(900, abs=40)  # half a second of the 900 Hz track
    assert "jpn" in log[0]


@pytest.mark.parametrize(("name", "codecs"), [("late.mkv", ("mpeg4", "flac")), ("late.ts", ("mpeg2video", "aac"))])
@pytest.mark.parametrize("track", [None, 0])
def test_sound_that_begins_late_keeps_its_place(real_ffmpeg, tmp_path, name, codecs, track):
    late = tmp_path / name
    command = [real_ffmpeg, "-v", "error", "-threads", "1", "-f", "lavfi", "-i", "color=black:size=64x64:rate=25:duration=1.5"]
    command += ["-itsoffset", "1", "-f", "lavfi", "-i", "sine=duration=0.5", "-c:v", codecs[0], "-c:a", codecs[1], str(late)]
    subprocess.run(command, check=True, timeout=60, stdin=subprocess.DEVNULL)
    wav = audio.ingest_media(late, tmp_path / "work", track=track, on_log=lambda _line: None)

    with wave.open(str(wav), "rb") as handle:
        samples = array("h", handle.readframes(handle.getnframes()))
    assert len(samples) / 16000 == pytest.approx(1.5, abs=0.08)
    first = next(index for index, value in enumerate(samples) if abs(value) > 500)
    assert first / 16000 == pytest.approx(1.0, abs=0.05)


@pytest.mark.parametrize("level", [False, True])
def test_a_recording_that_changes_to_stereo_and_back_stays_in_time(real_ffmpeg, tmp_path, level):
    # Television does that around advertisements. What came after used to be shifted, or to be missing.
    beep = "sine=f=600:d=1:r=48000,volume='between(t,0.4,0.6)':eval=frame"
    with (tmp_path / "tv.ts").open("wb") as whole:
        for number, channels in enumerate("121"):
            piece = tmp_path / f"{number}.ts"
            command = [real_ffmpeg, "-v", "error", "-threads", "1", "-f", "lavfi", "-i", beep, "-ac", channels]
            command += ["-c:a", "aac", "-output_ts_offset", str(number), str(piece)]
            subprocess.run(command, check=True, timeout=60, stdin=subprocess.DEVNULL)
            whole.write(piece.read_bytes())
    wav = audio.decode(tmp_path / "tv.ts", tmp_path / "out.wav", level=level)

    with wave.open(str(wav), "rb") as handle:
        samples = array("h", handle.readframes(handle.getnframes()))
    loud = [max(samples[at : at + 160]) > 1000 for at in range(0, len(samples), 160)]
    begins = [at / 100 for at, now in enumerate(loud) if now and not any(loud[max(0, at - 10) : at])]
    assert begins == pytest.approx([0.4, 1.4, 2.4], abs=0.15)
    assert not list(tmp_path.glob("*.mka"))


def test_the_clock_of_another_programme_is_no_delay(monkeypatch):
    # One recording with several channels in it, and a clock for each.
    streams = [{"codec_name": "aac", "start_time": start} for start in ("21000.180", "21001.100", "57000.412")]
    answer = json.dumps({"streams": streams, "format": {"format_name": "mpegts", "start_time": "21000.180"}})
    monkeypatch.setattr(audio, "resolve_media_tool", lambda name: name)
    monkeypatch.setattr(audio.process, "run", lambda *_args, **_kw: subprocess.CompletedProcess([], 0, answer, ""))
    assert [track.delay for track in audio.audio_tracks("x.ts")] == pytest.approx([0.0, 0.92, 0.0])


def test_a_track_without_sound_is_named(monkeypatch, tmp_path):
    source = tmp_path / "silent movie.mkv"
    source.write_bytes(b"0")
    monkeypatch.setattr(audio, "run_command", lambda command, *_args, **_kw: Path(command[-1]).write_bytes(b"header"))

    with pytest.raises(RuntimeError, match="silent movie.mkv has no audio that can be read"):
        audio.decode(source, tmp_path / "out.wav")
    assert [path.name for path in tmp_path.iterdir()] == [source.name]


def test_embedding_keeps_everything_and_labels_the_new_track(clip):
    subs = clip.parent / "subs_pt-BR.srt"
    subs.write_bytes(SRT.format("Olá, você!").encode("utf-8"))
    out = video.mux(clip, [SubtitleTrack.from_file(subs)], clip.with_name("out.mkv"))
    info = video.probe(out)

    assert [item.kind for item in info.streams] == ["video", "audio", "audio", "subtitle", "subtitle"]
    signs, added = info.of("subtitle")
    assert (signs.codec, signs.title, signs.default) == ("ass", "Signs", False)
    assert (added.language, added.title, added.default) == ("por", "Portuguese (Brazil)", True)
    assert [item.codec for item in info.of("audio")] == ["flac", "flac"]


def test_burning_in_works_with_awkward_names(clip):
    subs = clip.parent / "It's (final), 100%.srt"
    subs.write_text(SRT.format("こんにちは"), encoding="utf-8")
    shares = []
    out = video.run_ffmpeg_burn(clip, subs, clip.with_name("out.mp4"), preset="ultrafast", on_progress=shares.append)
    info = video.probe(out)

    assert info.size == (160, 90)
    assert len(info.of("audio")) == 2 and not info.of("subtitle")
    assert shares and max(shares) <= 1.0
    assert not list(clip.parent.glob("*.partial*"))


def test_a_stopped_job_leaves_nothing_behind(clip):
    subs = clip.parent / "s.srt"
    subs.write_text(SRT.format("はい"), encoding="utf-8")

    with pytest.raises(Cancelled):
        video.mux(clip, [SubtitleTrack(subs)], clip.with_name("out.mkv"), is_cancelled=lambda: True)
    assert not list(clip.parent.glob("out*"))


def test_a_preview_shows_the_subtitle(clip, tmp_path):
    subs = clip.parent / "s.srt"
    subs.write_text(SRT.format("はい"), encoding="utf-8")

    assert video.preview(clip, subs, tmp_path / "p.png", style=BurnStyle(size=120)).read_bytes().startswith(b"\x89PNG")


def test_ffmpeg_explains_itself(real_ffmpeg, tmp_path):
    broken = tmp_path / "ひらがな.mp4"
    broken.write_bytes(b"not a video")

    with pytest.raises(RuntimeError, match="ffmpeg audio extraction failed"):
        audio.ingest_media(broken, tmp_path / "work")
    assert video.ffmpeg_version().startswith("ffmpeg version")
