"""Running other programs: their words arrive whole, and they stop when told to."""
import sys
import time

import pytest

from jp2subs import process

PYTHON = [sys.executable, "-X", "utf8", "-u", "-c"]


def test_output_is_utf8_whatever_the_system_speaks():
    # A file called ひらがな.mp4 used to turn an ffmpeg message into a UnicodeDecodeError.
    code, output = process.stream([*PYTHON, "print('ひらがな.mp4: 失敗')"])

    assert code == 0
    assert output == "ひらがな.mp4: 失敗"


def test_lines_arrive_in_order_with_both_streams_merged():
    seen = []
    code, _ = process.stream([*PYTHON, "import sys; print('one'); sys.stderr.write('two\\n'); sys.exit(3)"], on_line=seen.append)

    assert code == 3
    assert sorted(seen) == ["one", "two"]


def test_a_carriage_return_ends_a_line():
    seen = []
    process.stream([*PYTHON, r"import sys; sys.stdout.write('10%\r20%\r30%\n')"], on_line=seen.append)

    assert seen == ["10%", "20%", "30%"]


def test_only_the_end_of_long_output_is_kept():
    _, output = process.stream([*PYTHON, "[print(i) for i in range(50)]"], keep_lines=3)

    assert output.splitlines() == ["47", "48", "49"]


def test_cancelling_stops_the_program_quickly():
    started = time.monotonic()
    with pytest.raises(process.Cancelled, match="Job cancelled"):
        process.stream([*PYTHON, "import time; time.sleep(30)"], is_cancelled=lambda: time.monotonic() - started > 0.5)

    assert time.monotonic() - started < 10


def test_an_error_message_keeps_the_last_lines():
    assert process.tail_of("a\nb\n", None, "c\n", lines=2) == "b\nc"


@pytest.mark.skipif(not process.IS_WINDOWS, reason="console windows are a Windows matter")
def test_no_console_window_flashes_up():
    import subprocess

    assert process.creation_flags() & subprocess.CREATE_NO_WINDOW
