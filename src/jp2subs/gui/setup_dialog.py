"""First-run dialog that installs the pieces the app cannot work without."""
from __future__ import annotations

from PySide6 import QtCore, QtGui, QtWidgets

from .. import branding, hardware
from ..config import detect_ffmpeg, load_config
from ..runtime import catalog, store
from ..runtime.catalog import Component
from ..runtime.manager import manager
from . import icons
from .common import Card, IconButton, StatusChip, hline, label, row_of
from .storage import change_location
from .workers import ComponentInstallWorker

#: Offered on first run, best first. The full catalog stays on the Components page.
STARTER_MODELS = ("large-v3-turbo", "large-v3", "small")


def starter_models() -> list[Component]:
    """The starter models in the format this machine runs best."""

    prefix = "ggml:" if catalog.preferred_engine() == catalog.GGML else ""
    found = (catalog.model_for_alias(prefix + name) for name in STARTER_MODELS)
    return [item for item in found if item]


class SetupDialog(QtWidgets.QDialog):
    """Walks a new user through downloading the tools and one speech model."""

    def __init__(self, parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle(f"Set up {branding.APP_NAME}")
        self.setModal(True)
        self.resize(700, 720)

        self._queue: list[Component] = []
        self._current: Component | None = None
        self._worker: ComponentInstallWorker | None = None
        self._failed: list[str] = []
        #: Keys of what was downloaded here.
        self.installed: list[str] = []
        self._closing = False

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(26, 24, 26, 22)
        layout.setSpacing(18)
        layout.addLayout(self._build_header())

        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        container = QtWidgets.QWidget()
        self._body = QtWidgets.QVBoxLayout(container)
        self._body.setContentsMargins(0, 0, 8, 0)
        self._body.setSpacing(14)
        scroll.setWidget(container)
        layout.addWidget(scroll, 1)

        self._build_model_card()
        self._build_translator_card()
        self._build_location_card()
        self._body.addStretch(1)
        layout.addWidget(self._build_progress_area())
        layout.addLayout(self._build_buttons())
        self._refresh()

    # -- construction -----------------------------------------------------

    def _build_header(self) -> QtWidgets.QHBoxLayout:
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(14)
        logo = QtWidgets.QLabel()
        logo.setPixmap(icons.app_logo(48))
        logo.setFixedSize(48, 48)
        row.addWidget(logo, 0, QtCore.Qt.AlignmentFlag.AlignTop)
        text = QtWidgets.QVBoxLayout()
        text.setSpacing(3)
        text.addWidget(label(f"Welcome to {branding.APP_NAME}", "PageTitle"))
        text.addWidget(
            label("A few things are downloaded once, then you are set. Everything can be changed later.", "PageSubtitle")
        )
        row.addLayout(text, 1)
        return row

    def _build_model_card(self) -> None:
        gpu = hardware.best_gpu()
        hint = (
            f"Found {gpu.name}. These models run on it, together with a small engine that is installed along."
            if gpu and catalog.preferred_engine() == catalog.GGML
            else "Bigger models understand Japanese better and take longer."
        )
        self._model_card = Card("Speech model", hint, icon_name="waveform")
        self._model_chip = StatusChip("None installed", "neutral")
        self._model_card.add_header_widget(self._model_chip)
        self._model_group = QtWidgets.QButtonGroup(self)
        self._models: list[tuple[QtWidgets.QRadioButton, Component]] = []
        recommended = catalog.recommended_model_key()
        for index, item in enumerate(starter_models()):
            if index:
                self._model_card.body.addWidget(hline())
            radio = QtWidgets.QRadioButton(item.name)
            radio.setChecked(item.key == recommended)
            radio.toggled.connect(lambda _on: self._update_summary())
            self._model_group.addButton(radio)
            self._models.append((radio, item))
            chips = [StatusChip("Recommended", "accent")] if item.key == recommended else []
            chips += [StatusChip(text, "neutral") for text in (item.quality, item.speed) if text]
            size = label(store.human_size(item.size), "Faint")
            size.setWordWrap(False)
            row = row_of(radio, *chips)
            row.addWidget(size)
            self._model_card.body.addLayout(row)
            note = label(item.summary, "CardHint")
            note.setContentsMargins(26, 0, 0, 0)
            self._model_card.body.addWidget(note)
        self._body.addWidget(self._model_card)

    def _build_translator_card(self) -> None:
        self._translator_check: QtWidgets.QCheckBox | None = None
        if catalog.engine_component() is None:
            return
        self._translator = catalog.component(catalog.recommended_translation_key())
        assert self._translator is not None
        card = Card("Translation (optional)", self._translator.summary, icon_name="external")
        self._translator_check = QtWidgets.QCheckBox(
            f"Also install the {self._translator.name} ({store.human_size(self._translator.size)})"
        )
        self._translator_check.toggled.connect(lambda _on: self._update_summary())
        card.body.addWidget(self._translator_check)
        self._body.addWidget(card)

    def _build_location_card(self) -> None:
        card = Card("Install location", "Any drive with room works; it need not be the one with the app.", icon_name="folder")
        self._location_value = label("", "CardTitle")
        card.body.addWidget(self._location_value)
        self._location_hint = label("", "Faint")
        self._change_btn = IconButton("Change folder", "folder")
        self._change_btn.clicked.connect(self._change_location)
        card.body.addLayout(row_of(self._location_hint, self._change_btn, stretch=0))
        self._body.addWidget(card)

    def _build_progress_area(self) -> QtWidgets.QWidget:
        holder = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self._progress = QtWidgets.QProgressBar()
        self._progress.setObjectName("Slim")
        self._progress.setTextVisible(False)
        self._progress.setVisible(False)
        layout.addWidget(self._progress)
        self._status = label("", "Faint")
        layout.addWidget(self._status)
        return holder

    def _build_buttons(self) -> QtWidgets.QHBoxLayout:
        self._skip_btn = QtWidgets.QPushButton("Skip for now")
        self._skip_btn.clicked.connect(self.reject)
        self._cancel_btn = QtWidgets.QPushButton("Cancel download")
        self._cancel_btn.clicked.connect(self._cancel)
        self._cancel_btn.setVisible(False)
        self._install_btn = IconButton("Install and continue", "download", primary=True)
        self._install_btn.setMinimumHeight(38)
        self._install_btn.clicked.connect(self._start)
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(9)
        row.addWidget(self._skip_btn)
        row.addStretch(1)
        row.addWidget(self._cancel_btn)
        row.addWidget(self._install_btn)
        return row

    # -- state ------------------------------------------------------------

    def _change_location(self) -> None:
        if change_location(self):
            self._refresh()

    def _refresh(self) -> None:
        manager.refresh()
        self._location_value.setText(str(store.data_dir()))
        free = store.free_space()
        self._location_hint.setText(f"{store.human_size(free)} free on that drive." if free else "")

        usable = manager.usable_models()
        names = ", ".join(item.name for item in usable)
        self._model_chip.set_status(f"Installed: {names}" if usable else "None installed", "success" if usable else "neutral")
        for radio, item in self._models:
            here = manager.is_installed(item.key)
            radio.setText(f"{item.name} (installed)" if here else item.name)
            radio.setEnabled(not usable)
        if self._translator_check and self._translator:
            here = manager.is_installed(self._translator.key)
            self._translator_check.setEnabled(not here)
            if here:
                self._translator_check.setText(f"{self._translator.name} is installed")
        self._update_summary()

    def _wanted(self) -> list[Component]:
        """What still has to be downloaded, with everything it depends on."""

        wanted: list[Component] = []
        if not detect_ffmpeg(load_config().ffmpeg_path):
            wanted.append(catalog.ffmpeg_component())
        if not manager.ready_models():
            chosen = next((item for radio, item in self._models if radio.isChecked()), None)
            wanted += manager.needed_for(chosen.key) if chosen else []
        if self._translator_check and self._translator_check.isChecked() and self._translator:
            wanted += manager.needed_for(self._translator.key)
        unique = {item.key: item for item in wanted}
        return [item for item in unique.values() if not manager.is_installed(item.key)]

    def _update_summary(self) -> None:
        if self._worker:
            return
        wanted = self._wanted()
        self._install_btn.setText("Install and continue" if wanted else "Done")
        names = ", ".join(item.name for item in wanted)
        size = store.human_size(sum(item.size for item in wanted))
        self._status.setText(f"To download: {names}. {size} in total." if wanted else "Everything is in place.")

    # -- install ----------------------------------------------------------

    def _start(self) -> None:
        self._queue = self._wanted()
        self._failed = []
        if not self._queue:
            self.accept()
            return
        needed, free = sum(item.size for item in self._queue), store.free_space()
        if free and free < needed * 1.15:
            QtWidgets.QMessageBox.warning(
                self,
                "Not enough disk space",
                f"About {store.human_size(needed)} is needed but only {store.human_size(free)} is free "
                f"on the drive holding\n{store.data_dir()}.",
            )
            return
        self._set_busy(True)
        self._install_next()

    def _set_busy(self, busy: bool) -> None:
        for widget in (self._install_btn, self._skip_btn, self._change_btn, self._model_card):
            widget.setEnabled(not busy)
        if self._translator_check:
            self._translator_check.setEnabled(not busy)
        self._cancel_btn.setEnabled(busy)
        self._cancel_btn.setVisible(busy)
        self._progress.setVisible(busy)

    def _install_next(self) -> None:
        if not self._queue:
            self._finish()
            return
        self._current = self._queue.pop(0)
        self._status.setText(f"Downloading {self._current.name}...")
        self._progress.setRange(0, 0)
        worker = ComponentInstallWorker(self._current.key)
        worker.signals.progress.connect(self._on_progress)
        worker.signals.detail.connect(self._on_detail)
        worker.signals.done.connect(self._on_one_finished)
        worker.signals.failed.connect(self._on_failed)
        worker.signals.cancelled.connect(self._on_cancelled)
        self._worker = worker
        worker.start()

    def _cancel(self) -> None:
        self._queue = []
        if self._worker:
            self._worker.cancel()
            self._cancel_btn.setEnabled(False)
            self._status.setText("Stopping...")

    @QtCore.Slot(int)
    def _on_progress(self, percent: int) -> None:
        self._progress.setRange(0, 0 if percent < 0 else 100)
        if percent >= 0:
            self._progress.setValue(percent)

    @QtCore.Slot(str)
    def _on_detail(self, detail: str) -> None:
        self._status.setText(f"{self._current.name if self._current else ''} · {detail}")

    @QtCore.Slot(object)
    def _on_one_finished(self, key: object) -> None:
        self.installed.append(str(key))
        self._worker = None
        self._install_next()

    @QtCore.Slot(str)
    def _on_failed(self, message: str) -> None:
        self._worker = None
        self._failed.append(f"{self._current.name if self._current else 'Download'}: {message}")
        self._install_next()

    @QtCore.Slot()
    def _on_cancelled(self) -> None:
        self._worker = None
        self._set_busy(False)
        self._refresh()
        self._status.setText("Stopped. What has arrived is kept, so installing again continues from there.")
        if self._closing:
            super().reject()

    def _finish(self) -> None:
        self._set_busy(False)
        self._refresh()
        if not self._failed:
            self.accept()
            return
        QtWidgets.QMessageBox.warning(
            self,
            "Some downloads did not finish",
            "\n\n".join(self._failed) + "\n\nTry again here, or later on the Components page.",
        )

    def reject(self) -> None:
        """Closing the window stops a download first, so nothing runs on unseen."""

        if self._worker:
            self._closing = True
            self._cancel()
            return
        super().reject()

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:  # noqa: N802
        if self._worker:
            event.ignore()
            self.reject()
            return
        super().closeEvent(event)
