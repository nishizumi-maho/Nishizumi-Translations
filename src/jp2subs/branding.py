"""Names and links used by the GUI, the installer and the update checker.

Kept in one place so a rename does not mean hunting through string literals.
"""
from __future__ import annotations

from . import __version__

#: What the product calls itself to users.
APP_NAME = "Nishizumi Translations"
#: Short technical name: the Python package, the CLI, the config folder.
APP_ID = "jp2subs"
APP_TAGLINE = "Japanese audio and video, turned into subtitles."
PUBLISHER = "nishizumi-maho"

REPO_OWNER = "nishizumi-maho"
REPO_NAME = "Nishizumi-Translations"
REPO_URL = f"https://github.com/{REPO_OWNER}/{REPO_NAME}"
ISSUES_URL = f"{REPO_URL}/issues"
RELEASES_URL = f"{REPO_URL}/releases"
DOCS_URL = f"{REPO_URL}#readme"

VERSION = __version__


APP_DESCRIPTION = (
    "Transcribes Japanese speech with Whisper, translates it with the dialogue in view, adds romaji, "
    "writes SRT, VTT and ASS files, and puts them into videos with FFmpeg."
)
CREDITS = (
    "MIT licensed. Built with PySide6, whisper.cpp, llama.cpp, faster-whisper, SudachiPy, BudouX and FFmpeg. "
    "Licences of everything included are in THIRD-PARTY-NOTICES."
)


def window_title() -> str:
    return f"{APP_NAME} {VERSION}"
