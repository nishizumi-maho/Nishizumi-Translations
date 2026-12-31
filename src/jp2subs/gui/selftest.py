"""Checks that a packaged build is complete.

A bundle can start fine and still miss a data file that is only read when a
certain button is pressed. ``NishizumiTranslations --self-test`` touches each of
those once, without a network, a model or a visible window.
"""
from __future__ import annotations

import os
import sys
import traceback
from collections.abc import Callable
from pathlib import Path


def _romaji() -> str:
    from ..romanizer import romanize

    assert romanize("私は学校へ行きます。") == "watashi wa gakkou e ikimasu."
    return "dictionary found"


def _line_breaks() -> str:
    from ..linebreak import wrap

    for lang, text in (("ja", "明日の試合は絶対に勝つって約束したから負けられない"), ("zh-Hant", "因為我答應過明天的比賽一定會贏所以不能輸"), ("th", "ฉันสัญญาไว้ว่าจะชนะการแข่งขันพรุ่งนี้ให้ได้เลย")):
        assert wrap(text, lang)
    return "language models found"


def _certificates() -> str:
    from ..runtime.download import _ssl_context

    return type(_ssl_context()).__module__


def _speech_engine() -> str:
    import ctranslate2
    import numpy

    from ..asr.faster import library
    from ..diagnostics import _version

    whisper = library()
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    # Loads the voice detector that ships as a data file inside the package.
    assert get_speech_timestamps(numpy.zeros(16000, dtype="float32"), VadOptions()) == []
    # The bug report reads it from the metadata, which has to be packaged as well.
    assert _version("faster-whisper") == whisper.__version__
    return f"faster-whisper {whisper.__version__}, CTranslate2 {ctranslate2.__version__}"


def _settings() -> str:
    import tomli_w

    from ..config import AppConfig, _without_none

    return f"{len(tomli_w.dumps(_without_none(AppConfig().to_dict())).splitlines())} lines"


def _window() -> str:
    from PySide6 import QtWidgets

    from . import theme
    from .main_window import MainWindow
    from .workers import cancel_all

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])
    assert isinstance(app, QtWidgets.QApplication)
    theme.apply_app_theme(app, "dark")
    window = MainWindow()
    for key in window._pages:
        if key != "finalize":  # opening it tries the encoders of the graphics card
            window.go_to(key)
            app.processEvents()
    cancel_all()
    return f"{len(window._pages)} pages, drawn by '{app.platformName()}'"


CHECKS: tuple[tuple[str, Callable[[], str]], ...] = (
    ("romaji", _romaji),
    ("line breaks", _line_breaks),
    ("certificates", _certificates),
    ("speech engine", _speech_engine),
    ("settings", _settings),
    ("window", _window),
)


def run() -> int:
    """Run every check. Returns the number that failed."""

    lines, failed = [], 0
    for name, check in CHECKS:
        try:
            lines.append(f"ok      {name}: {check()}")
        except Exception:  # noqa: BLE001 - the point is to report it
            failed += 1
            lines.append(f"FAILED  {name}\n{traceback.format_exc()}")
    text = "\n".join(lines) + "\n"
    target = os.environ.get("JP2SUBS_SELF_TEST_LOG")
    if target:
        Path(target).write_text(text, encoding="utf-8")
    elif sys.stdout:
        sys.stdout.write(text)
    return failed
