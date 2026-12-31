"""About page, which is also where updates are checked and installed."""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets

from ... import branding, diagnostics
from ...runtime import store, updater
from ...runtime.manager import manager
from .. import icons
from ..common import Banner, Card, IconButton, ScrollPage, label, reveal, row_of
from ..state import load_app_state, persist_app_state
from ..workers import Task, UpdateDownloadWorker


class AboutPage(ScrollPage):
    """Version, links, and the whole check/download/install update flow."""

    #: Emitted with a ReleaseInfo when a check finds a newer version.
    update_available = QtCore.Signal(object)

    def __init__(self, parent: QtWidgets.QWidget | None = None):
        super().__init__("About", branding.APP_TAGLINE, parent)
        self._release: updater.ReleaseInfo | None = None
        self._check: Task | None = None
        self._silent = True
        self._download: UpdateDownloadWorker | None = None
        self._report: Task | None = None
        self._installer_path: Path | None = None

        self._build_identity_card()
        self._build_update_card()
        self._build_help_card()
        self._build_storage_card()
        self.content.addStretch(1)
        self.refresh_components()

    # -- construction -----------------------------------------------------

    def _build_identity_card(self) -> None:
        card = Card()
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(16)
        self._logo = QtWidgets.QLabel()
        self._logo.setPixmap(icons.app_logo(56))
        self._logo.setFixedSize(56, 56)
        row.addWidget(self._logo, 0, QtCore.Qt.AlignmentFlag.AlignTop)

        text = QtWidgets.QVBoxLayout()
        text.setSpacing(4)
        text.addWidget(label(branding.APP_NAME, "PageTitle"))
        text.addWidget(label(f"Version {branding.VERSION}", "CardHint"))
        text.addWidget(label(branding.APP_DESCRIPTION, "CardHint"))
        row.addLayout(text, 1)
        card.body.addLayout(row)
        self.content.addWidget(card)

    def _build_update_card(self) -> None:
        card = Card("Updates", "", icon_name="download")
        self.update_banner = Banner("Not checked yet since the app started.", "accent")
        card.body.addWidget(self.update_banner)

        self.notes_view = QtWidgets.QTextBrowser()
        self.notes_view.setOpenExternalLinks(True)
        self.notes_view.setMaximumHeight(220)
        self.notes_view.setVisible(False)
        card.body.addWidget(self.notes_view)

        self.update_progress = QtWidgets.QProgressBar()
        self.update_progress.setObjectName("Slim")
        self.update_progress.setTextVisible(False)
        self.update_progress.setVisible(False)
        card.body.addWidget(self.update_progress)
        self.update_detail = label("", "Faint")
        self.update_detail.setVisible(False)
        card.body.addWidget(self.update_detail)

        self.check_btn = IconButton("Check for updates", "refresh")
        self.check_btn.clicked.connect(lambda: self.check_for_updates(silent=False))
        self.download_btn = IconButton("Download", "download", primary=True)
        self.download_btn.clicked.connect(self._download_update)
        self.install_btn = IconButton("Install now", "check", primary=True)
        self.install_btn.clicked.connect(self._run_installer)
        self.release_page_btn = QtWidgets.QPushButton("Open release page")
        self.release_page_btn.clicked.connect(self._open_release_page)
        for button in (self.download_btn, self.install_btn, self.release_page_btn):
            button.setVisible(False)
        card.body.addLayout(row_of(self.check_btn, self.download_btn, self.install_btn, self.release_page_btn))
        self.content.addWidget(card)

    def _build_help_card(self) -> None:
        card = Card("Project and help", "", icon_name="external")
        buttons = []
        for text, url in (
            ("Source code", branding.REPO_URL),
            ("Documentation", branding.DOCS_URL),
            ("Report an issue", branding.ISSUES_URL),
            ("All releases", branding.RELEASES_URL),
        ):
            button = QtWidgets.QPushButton(text)
            button.clicked.connect(lambda _checked=False, target=url: _open(target))
            buttons.append(button)
        card.body.addLayout(row_of(*buttons))

        self.report_btn = IconButton("Copy a report for bug reports", "info")
        self.report_btn.setToolTip("Versions, graphics card and what is installed. No file names and no keys.")
        self.report_btn.clicked.connect(self._copy_report)
        self.report_status = label("", "Faint")
        card.body.addLayout(row_of(self.report_btn, self.report_status, stretch=1))
        card.body.addWidget(label(branding.CREDITS, "Faint"))
        self.content.addWidget(card)

    def _build_storage_card(self) -> None:
        card = Card("Storage", "", icon_name="folder")
        self.storage_label = label("", "CardHint")
        card.body.addWidget(self.storage_label)
        open_btn = IconButton("Open data folder", "folder")
        open_btn.clicked.connect(lambda: reveal(store.data_dir()))
        card.body.addLayout(row_of(open_btn))
        self.content.addWidget(card)

    # -- storage and report -----------------------------------------------

    def refresh_components(self) -> None:
        total = manager.total_size()
        self.storage_label.setText(
            f"{store.human_size(total)} of models and tools in {store.data_dir()}"
            if total
            else f"Nothing downloaded yet. Components will go to {store.data_dir()}"
        )

    def _copy_report(self) -> None:
        if self._report:
            return
        self.report_btn.setEnabled(False)
        self.report_status.setText("Looking...")
        self._report = Task(diagnostics.report)
        self._report.signals.done.connect(self._on_report)
        self._report.signals.failed.connect(self._on_report_failed)
        self._report.start()

    @QtCore.Slot(object)
    def _on_report(self, text: object) -> None:
        self._report = None
        self.report_btn.setEnabled(True)
        QtGui.QGuiApplication.clipboard().setText(str(text))
        self.report_status.setText("Copied. Paste it into the issue.")

    @QtCore.Slot(str)
    def _on_report_failed(self, message: str) -> None:
        self._report = None
        self.report_btn.setEnabled(True)
        self.report_status.setText(message)

    # -- update flow ------------------------------------------------------

    def check_for_updates(self, *, silent: bool = False) -> None:
        """Ask GitHub for a newer release. ``silent`` hides everything but good news."""

        self._silent = silent
        if self._check:
            return
        self.check_btn.setEnabled(False)
        if not silent:
            self.update_banner.set_message("Checking for updates...", "accent")
        self._check = Task(updater.check_for_updates, include_prerelease=load_app_state().app.include_prereleases)
        self._check.signals.done.connect(self._on_checked)
        self._check.signals.failed.connect(self._on_check_failed)
        self._check.start()

    @QtCore.Slot(object)
    def _on_checked(self, release: updater.ReleaseInfo | None) -> None:
        self._check = None
        self.check_btn.setEnabled(True)
        self._remember_check_time()
        self._release = release
        for widget in (self.download_btn, self.install_btn, self.release_page_btn, self.notes_view):
            widget.setVisible(False)
        if release is None:
            self.update_banner.set_message(f"You are on the latest version ({branding.VERSION}).", "success")
            return

        self.update_available.emit(release)
        self.release_page_btn.setVisible(True)
        if release.notes:
            self.notes_view.setMarkdown(release.notes)
            self.notes_view.setVisible(True)
        if release.has_installer:
            self.update_banner.set_message(
                f"Version {release.version} is available. You have {branding.VERSION}.", "accent"
            )
            self.download_btn.setText(f"Download ({store.human_size(release.asset_size)})")
            self.download_btn.setVisible(True)
        else:
            self.update_banner.set_message(
                f"Version {release.version} is available, but it has no installer for this system. "
                "Get it from the release page.",
                "warning",
            )

    @QtCore.Slot(str)
    def _on_check_failed(self, message: str) -> None:
        self._check = None
        self.check_btn.setEnabled(True)
        if not self._silent:
            self.update_banner.set_message(f"Could not check for updates: {message}", "danger")

    def _remember_check_time(self) -> None:
        cfg = load_app_state()
        cfg.app.last_update_check = datetime.now(UTC).isoformat(timespec="seconds")
        try:
            persist_app_state(cfg)
        except OSError:
            pass  # only a date for the record

    def _download_update(self) -> None:
        if not self._release or self._download:
            return
        self.download_btn.setEnabled(False)
        self.update_progress.setRange(0, 0)
        self.update_progress.setVisible(True)
        self.update_detail.setText("Starting download...")
        self.update_detail.setVisible(True)
        worker = UpdateDownloadWorker(self._release)
        worker.signals.progress.connect(self._on_download_progress)
        worker.signals.detail.connect(self.update_detail.setText)
        worker.signals.done.connect(self._on_downloaded)
        worker.signals.failed.connect(self._on_download_failed)
        worker.signals.cancelled.connect(lambda: self._on_download_failed(""))
        self._download = worker
        worker.start()

    @QtCore.Slot(int)
    def _on_download_progress(self, percent: int) -> None:
        self.update_progress.setRange(0, 0 if percent < 0 else 100)
        if percent >= 0:
            self.update_progress.setValue(percent)

    @QtCore.Slot(object)
    def _on_downloaded(self, path: Path) -> None:
        self._download = None
        self._installer_path = Path(path)
        self.update_progress.setVisible(False)
        self.update_detail.setText(f"Downloaded and verified: {self._installer_path.name}")
        self.download_btn.setEnabled(True)
        self.download_btn.setVisible(False)
        self.install_btn.setVisible(True)
        self.update_banner.set_message("The update is ready. Installing closes the app and starts the installer.", "accent")

    @QtCore.Slot(str)
    def _on_download_failed(self, message: str) -> None:
        self._download = None
        self.download_btn.setEnabled(True)
        self.update_progress.setVisible(False)
        self.update_detail.setVisible(False)
        if message:
            self.update_banner.set_message(f"The update was not downloaded: {message}", "danger")

    def _run_installer(self) -> None:
        if not self._installer_path:
            return
        answer = QtWidgets.QMessageBox.question(
            self,
            "Install the update?",
            f"{branding.APP_NAME} will close so the installer can replace it.\n\n{self._installer_path.name}",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.Yes,
        )
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            updater.launch_installer(self._installer_path)
        except Exception as exc:  # noqa: BLE001
            QtWidgets.QMessageBox.critical(self, "Could not start the installer", str(exc))
            return
        QtWidgets.QApplication.quit()

    def _open_release_page(self) -> None:
        _open(self._release.html_url if self._release else branding.RELEASES_URL)

    def retheme(self) -> None:
        self._logo.setPixmap(icons.app_logo(56))


def _open(url: str) -> None:
    QtGui.QDesktopServices.openUrl(QtCore.QUrl(url))
