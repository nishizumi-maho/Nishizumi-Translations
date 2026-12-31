"""GUI launcher."""
from __future__ import annotations

import sys
import traceback
from datetime import datetime
from pathlib import Path
from types import TracebackType

from PySide6 import QtGui, QtWidgets

from .. import branding
from ..config import app_config_dir, load_config, take_notices
from . import icons
from .common import WheelGuard
from .main_window import MainWindow
from .theme import apply_app_theme

#: Start a new log rather than let an old one grow for years.
_LOG_LIMIT = 512 * 1024


def _configure_application(app: QtWidgets.QApplication) -> None:
    app.setApplicationName(branding.APP_NAME)
    app.setApplicationDisplayName(branding.APP_NAME)
    app.setApplicationVersion(branding.VERSION)
    app.setOrganizationName(branding.PUBLISHER)
    app.setDesktopFileName(branding.APP_ID)

    if sys.platform.startswith("win"):
        try:
            import ctypes

            # Without an explicit AppUserModelID Windows groups the app under
            # the Python launcher and shows the wrong taskbar icon.
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                f"{branding.PUBLISHER}.{branding.APP_ID}.{branding.VERSION}"
            )
            # The installer waits on this mutex (AppMutex in jp2subs.iss) so an
            # update can close a running copy instead of failing on locked files.
            ctypes.windll.kernel32.CreateMutexW(None, False, "NishizumiTranslationsSingleInstance")
        except Exception:  # noqa: BLE001 - cosmetic only
            pass


def error_log() -> Path:
    return app_config_dir() / "error.log"


def _report_crash(kind: type[BaseException], error: BaseException, trace: TracebackType | None) -> None:
    """Write an unexpected error down and say so.

    The installed app has no console, so without this a failure inside a button
    simply looks like a button that does nothing.
    """

    if issubclass(kind, KeyboardInterrupt):
        QtWidgets.QApplication.quit()
        return
    text = "".join(traceback.format_exception(kind, error, trace))
    if sys.stderr:
        sys.stderr.write(text)
    path = error_log()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not path.exists() or path.stat().st_size > _LOG_LIMIT
        with path.open("w" if fresh else "a", encoding="utf-8") as handle:
            handle.write(f"--- {datetime.now():%Y-%m-%d %H:%M:%S} version {branding.VERSION}\n{text}\n")
        where = f"\n\nDetails are in {path}"
    except OSError:
        where = ""
    QtWidgets.QMessageBox.critical(None, branding.APP_NAME, f"Something went wrong: {error}{where}")


def build_window() -> MainWindow:
    """Create the main window against an already-themed application."""

    window = MainWindow()
    window.setWindowIcon(QtGui.QIcon(icons.app_logo(64)))
    return window


def launch() -> None:
    """Entry point for `jp2subs ui` and the `jp2subs-gui` script."""

    if "--self-test" in sys.argv:
        from .selftest import run

        sys.exit(run())

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    assert isinstance(app, QtWidgets.QApplication)
    _configure_application(app)
    sys.excepthook = _report_crash
    guard = WheelGuard(app)
    app.installEventFilter(guard)

    config = load_config()
    apply_app_theme(app, config.app.theme)

    window = build_window()
    window.show()
    window.show_notices(take_notices())
    window.run_first_run_checks()
    sys.exit(app.exec())
