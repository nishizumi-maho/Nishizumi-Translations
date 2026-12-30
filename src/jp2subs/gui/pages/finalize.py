"""Finalize page: put finished subtitles next to, inside or onto a video."""
from __future__ import annotations

import tempfile
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets

from ... import audio, video
from ...config import detect_ffmpeg
from .. import theme
from ..common import (
    Banner,
    Card,
    ComboBox,
    IconButton,
    ScrollPage,
    SpinBox,
    ask,
    boxed,
    browse_files,
    form_layout,
    hline,
    label,
    reveal,
    row_of,
)
from ..state import FinalizeJob, load_app_state
from ..workers import FinalizeWorker, Task

MODES = (
    (
        "sidecar",
        "Next to the video",
        "Copies the subtitles next to the video, named so players load them on their own. Instant.",
    ),
    (
        "softcode",
        "Inside the video, can be switched off",
        "Embeds the subtitles as tracks. Fast, and picture and sound stay exactly as they are.",
    ),
    (
        "hardcode",
        "Drawn into the picture",
        "Always visible and plays anywhere, but the whole video has to be encoded again.",
    ),
)

_SUBTITLE_FILTER = "Subtitles (*.srt *.vtt *.ass *.ssa);;All files (*)"


def ass_color(color: QtGui.QColor, alpha_percent: int = 100) -> str:
    """Convert a colour to the ``&HAABBGGRR`` string libass expects."""

    transparency = int(round(255 * (100 - max(0, min(100, alpha_percent))) / 100))
    return f"&H{transparency:02X}{color.blue():02X}{color.green():02X}{color.red():02X}"


class ColorField(QtWidgets.QWidget):
    """Swatch button that opens a colour picker."""

    changed = QtCore.Signal()

    def __init__(self, title: str, initial: str, parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        self._title = title
        self.color = QtGui.QColor(initial)
        self._swatch = QtWidgets.QFrame()
        self._swatch.setFixedSize(28, 24)
        self._button = QtWidgets.QPushButton("Choose")
        self._button.setAccessibleName(f"Choose {title.lower()}")
        self._button.clicked.connect(self._pick)
        layout = row_of(self._swatch, self._button)
        layout.setContentsMargins(0, 0, 0, 0)
        self.setLayout(layout)
        self.retheme()

    def retheme(self) -> None:
        border = theme.active_palette().border_strong
        self._swatch.setStyleSheet(
            f"background-color: {self.color.name()}; border: 1px solid {border}; border-radius: 6px;"
        )

    def _pick(self) -> None:
        chosen = QtWidgets.QColorDialog.getColor(self.color, self, self._title)
        if chosen.isValid():
            self.color = chosen
            self.retheme()
            self.changed.emit()


class FinalizePage(ScrollPage):
    """Turn subtitle files plus a video into a deliverable."""

    navigate = QtCore.Signal(str)

    def __init__(self, parent: QtWidgets.QWidget | None = None):
        super().__init__("Finalize", "Put finished subtitles next to a video, inside it, or into the picture.", parent)
        self._worker: FinalizeWorker | None = None
        self._probe: Task | None = None
        self._preview: Task | None = None
        self._result: Path | None = None
        self._subtitles: list[Path] = []
        self._encoders: list[video.Encoder] = [video.ENCODERS[0]]

        self.readiness = Banner("", "warning", "Open Components")
        self.readiness.action_clicked.connect(lambda: self.navigate.emit("components"))
        self.content.addWidget(self.readiness)
        self._build_files_card()
        self._build_mode_card()
        self._build_burn_card()
        self._build_run_row()
        self._build_status_card()
        self.content.addStretch(1)

        self._fill_encoders()
        self._on_mode_changed()
        self.refresh_components()

    @property
    def is_running(self) -> bool:
        return self._worker is not None

    # -- construction -----------------------------------------------------

    def _build_files_card(self) -> None:
        card = Card("Input files", "", icon_name="film")
        form = form_layout()

        self.video_edit = QtWidgets.QLineEdit()
        self.video_edit.setPlaceholderText("Path to the video file")
        self.video_edit.setAccessibleName("Video file")
        video_btn = QtWidgets.QPushButton("Browse")
        video_btn.clicked.connect(self._choose_video)
        form.addRow("Video", row_of(self.video_edit, video_btn, stretch=0))

        self.subs_edit = QtWidgets.QLineEdit()
        self.subs_edit.setPlaceholderText("One or more subtitle files; the first is the default")
        self.subs_edit.setAccessibleName("Subtitle files")
        self.subs_edit.textEdited.connect(self._on_subtitles_typed)
        subs_btn = QtWidgets.QPushButton("Browse")
        subs_btn.clicked.connect(self._choose_subtitles)
        form.addRow("Subtitles", row_of(self.subs_edit, subs_btn, stretch=0))

        self.out_dir_edit = QtWidgets.QLineEdit()
        self.out_dir_edit.setPlaceholderText("Same folder as the video")
        self.out_dir_edit.setAccessibleName("Output folder")
        out_btn = QtWidgets.QPushButton("Browse")
        out_btn.clicked.connect(self._choose_out_dir)
        form.addRow("Save to", row_of(self.out_dir_edit, out_btn, stretch=0))
        card.body.addLayout(form)
        self.content.addWidget(card)

    def _build_mode_card(self) -> None:
        card = Card("Where should the subtitles go?", "", icon_name="sliders")
        self._mode_group = QtWidgets.QButtonGroup(self)
        self._mode_buttons: dict[str, QtWidgets.QRadioButton] = {}
        for key, title, description in MODES:
            button = QtWidgets.QRadioButton(title)
            self._mode_group.addButton(button)
            self._mode_buttons[key] = button
            card.body.addWidget(button)
            hint = label(description, "CardHint")
            hint.setContentsMargins(26, 0, 0, 4)
            card.body.addWidget(hint)
        self._mode_buttons["softcode"].setChecked(True)
        self._mode_group.buttonClicked.connect(lambda _button: self._on_mode_changed())

        self.container_combo = ComboBox()
        self.container_combo.setMinimumWidth(360)
        self.container_label = label("File type", "CardHint")
        self.container_label.setWordWrap(False)
        card.body.addLayout(row_of(self.container_label, self.container_combo))
        self.content.addWidget(card)

    def _build_burn_card(self) -> None:
        self.burn_card = Card("Encoding and look", "", icon_name="spark")
        form = form_layout()
        self.encoder_combo = ComboBox()
        self.encoder_combo.currentIndexChanged.connect(self._on_encoder_changed)
        form.addRow("Encoder", self.encoder_combo)
        self.quality_spin = SpinBox()
        self.quality_spin.setRange(10, 45)
        self.quality_spin.setToolTip("Lower keeps more detail and makes a bigger file.")
        form.addRow("Quality (lower is better)", self.quality_spin)
        self.preset_combo = ComboBox()
        self.preset_label = label("Encoder speed")
        form.addRow(self.preset_label, self.preset_combo)
        self.burn_card.body.addLayout(form)
        self.burn_card.body.addWidget(hline())

        self.own_look_check = QtWidgets.QCheckBox("Choose the look of the text here")
        self.own_look_check.setToolTip(
            "Off: an ASS file keeps its own look, and SRT or VTT gets a clear white one."
        )
        self.own_look_check.toggled.connect(lambda on: self._look_box.setVisible(on))
        self.burn_card.body.addWidget(self.own_look_check)
        self._look_box = boxed(self._look_form())
        self._look_box.setVisible(False)
        self.burn_card.body.addWidget(self._look_box)

        self.preview_btn = IconButton("Preview on the video", "film")
        self.preview_btn.clicked.connect(self._show_preview)
        self.preview_hint = label("", "Faint")
        self.burn_card.body.addLayout(row_of(self.preview_btn, self.preview_hint, stretch=1))
        self.preview_image = QtWidgets.QLabel()
        self.preview_image.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.preview_image.setVisible(False)
        self.burn_card.body.addWidget(self.preview_image)
        self.content.addWidget(self.burn_card)

    def _look_form(self) -> QtWidgets.QFormLayout:
        look = video.BurnStyle()
        form = form_layout()
        self.font_combo = ComboBox()
        self.font_combo.addItem("Automatic", "")
        for family in QtGui.QFontDatabase.families():
            if not family.startswith("@"):
                self.font_combo.addItem(family, family)
        form.addRow("Font", self.font_combo)

        self.font_size_spin = self._spin(20, 160, look.size)
        self.font_size_spin.setToolTip("For a picture 1080 lines high; it scales with the video.")
        form.addRow("Size", self.font_size_spin)
        self.bold_check = QtWidgets.QCheckBox("Bold")
        self.bold_check.setChecked(look.bold)
        self.italic_check = QtWidgets.QCheckBox("Italic")
        form.addRow("Style", row_of(self.bold_check, self.italic_check))
        self.text_color = ColorField("Text colour", "#ffffff")
        form.addRow("Text colour", self.text_color)
        self.outline_spin = self._spin(0, 12, int(look.outline))
        form.addRow("Outline", self.outline_spin)
        self.shadow_spin = self._spin(0, 12, int(look.shadow))
        form.addRow("Shadow", self.shadow_spin)

        self.box_check = QtWidgets.QCheckBox("Draw a box behind the text")
        form.addRow("Box", self.box_check)
        self.box_color = ColorField("Box colour", "#000000")
        self.box_opacity = self._spin(0, 100, 60)
        self.box_opacity.setSuffix(" % solid")
        form.addRow("Box colour", row_of(self.box_color, self.box_opacity))

        self.alignment_combo = ComboBox()
        for text, value in (
            ("Bottom", 2),
            ("Bottom left", 1),
            ("Bottom right", 3),
            ("Middle", 5),
            ("Middle left", 4),
            ("Middle right", 6),
            ("Top", 8),
            ("Top left", 7),
            ("Top right", 9),
        ):
            self.alignment_combo.addItem(text, value)
        form.addRow("Position", self.alignment_combo)
        self.margin_spin = self._spin(0, 400, look.margin)
        form.addRow("Distance from the edge", self.margin_spin)
        return form

    @staticmethod
    def _spin(low: int, high: int, value: int) -> SpinBox:
        spin = SpinBox()
        spin.setRange(low, high)
        spin.setValue(value)
        return spin

    def _build_run_row(self) -> None:
        self.run_btn = IconButton("Create the file", "play", primary=True)
        self.run_btn.setMinimumHeight(38)
        self.run_btn.clicked.connect(self.start)
        self.cancel_btn = IconButton("Cancel", "stop")
        self.cancel_btn.setMinimumHeight(38)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self.cancel)
        self.content.addWidget(boxed(row_of(self.run_btn, self.cancel_btn)))

    def _build_status_card(self) -> None:
        self.status_card = Card("Status", "", icon_name="waveform")
        self.progress_bar = QtWidgets.QProgressBar()
        self.progress_bar.setTextVisible(False)
        self.status_card.body.addWidget(self.progress_bar)
        self.status_label = label("", "CardHint")
        self.status_label.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status_card.body.addWidget(self.status_label)
        self.open_btn = IconButton("Open output folder", "folder")
        self.open_btn.clicked.connect(lambda: reveal(self._result) if self._result else None)
        self.status_card.body.addLayout(row_of(self.open_btn))
        self.status_card.setVisible(False)
        self.content.addWidget(self.status_card)

    # -- components -------------------------------------------------------

    def refresh_components(self) -> None:
        ready = bool(detect_ffmpeg(load_app_state().ffmpeg_path))
        self.readiness.setVisible(not ready)
        if not ready:
            self.readiness.set_message("This page needs FFmpeg. Install it on the Components page.")
        self.run_btn.setEnabled(ready and not self.is_running)

    def showEvent(self, event: QtGui.QShowEvent) -> None:  # noqa: N802
        super().showEvent(event)
        if len(self._encoders) == 1 and self._probe is None and self.readiness.isHidden():
            # Trying the graphics card's encoders takes a moment, so it waits
            # until somebody opens the page.
            self._probe = Task(video.available_encoders)
            self._probe.signals.done.connect(self._on_encoders)
            self._probe.start()

    @QtCore.Slot(object)
    def _on_encoders(self, found: list[video.Encoder]) -> None:
        if found:
            self._encoders = found
            self._fill_encoders()

    def _fill_encoders(self) -> None:
        chosen = self.encoder_combo.currentData()
        self.encoder_combo.blockSignals(True)
        self.encoder_combo.clear()
        for item in self._encoders:
            self.encoder_combo.addItem(item.name, item.codec)
        self.encoder_combo.select(chosen)
        self.encoder_combo.blockSignals(False)
        if self.encoder_combo.currentData() != chosen:  # else quality and speed stay as they were set
            self._on_encoder_changed()

    def _on_encoder_changed(self) -> None:
        item = video.encoder(self.encoder_combo.currentData() or "libx264")
        self.quality_spin.setValue(item.quality)
        self.preset_combo.clear()
        for preset in item.presets:
            self.preset_combo.addItem(preset, preset)
        self.preset_combo.select(item.preset)
        self.preset_combo.setVisible(bool(item.presets))
        self.preset_label.setVisible(bool(item.presets))

    # -- choices ----------------------------------------------------------

    @property
    def mode(self) -> str:
        return next(key for key, button in self._mode_buttons.items() if button.isChecked())

    def _on_mode_changed(self) -> None:
        mode = self.mode
        types = {
            "softcode": (("MKV: takes every kind of subtitle", "mkv"), ("MP4: for phones and TVs, no ASS", "mp4")),
            "hardcode": (("MP4: plays everywhere", "mp4"), ("MKV: keeps every sound format", "mkv")),
        }.get(mode, ())
        self.container_combo.clear()
        for text, value in types:
            self.container_combo.addItem(text, value)
        self.container_combo.setVisible(bool(types))
        self.container_label.setVisible(bool(types))
        self.burn_card.setVisible(mode == "hardcode")

    def _choose_video(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Choose a video", "", audio.file_filter("Video files", audio.SUPPORTED_VIDEO)
        )
        if path:
            self.video_edit.setText(path)

    def _choose_subtitles(self) -> None:
        start = str(self._subtitles[0].parent) if self._subtitles else ""
        paths = browse_files(self, "Choose one or more subtitle files", _SUBTITLE_FILTER, start)
        if paths:
            self._set_subtitles([Path(path) for path in paths])

    def _set_subtitles(self, paths: list[Path]) -> None:
        self._subtitles = paths
        self.subs_edit.setText("; ".join(str(path) for path in paths))

    def _on_subtitles_typed(self, text: str) -> None:
        self._subtitles = [Path(part.strip().strip('"')) for part in text.split(";") if part.strip()]

    def _choose_out_dir(self) -> None:
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "Choose an output folder", self.out_dir_edit.text())
        if path:
            self.out_dir_edit.setText(path)

    def set_files(self, video_path: str, subtitles: list[str]) -> None:
        """Fill the page in, used when arriving from the Transcribe page."""

        self.video_edit.setText(video_path)
        self._set_subtitles([Path(path) for path in subtitles])

    def _style(self) -> video.BurnStyle | None:
        if not self.own_look_check.isChecked():
            return None
        return video.BurnStyle(
            font=self.font_combo.currentData() or "",
            size=self.font_size_spin.value(),
            bold=self.bold_check.isChecked(),
            italic=self.italic_check.isChecked(),
            outline=self.outline_spin.value(),
            shadow=self.shadow_spin.value(),
            margin=self.margin_spin.value(),
            alignment=self.alignment_combo.currentData(),
            color=ass_color(self.text_color.color),
            box=ass_color(self.box_color.color, self.box_opacity.value()) if self.box_check.isChecked() else "",
        )

    def _files(self) -> tuple[Path, list[Path]] | None:
        """The video and the subtitles, or ``None`` after explaining what is wrong."""

        source = Path(self.video_edit.text().strip().strip('"'))
        if not source.is_file():
            QtWidgets.QMessageBox.warning(self, "Video missing", "Choose a video file that exists.")
            return None
        missing = [path for path in self._subtitles if not path.is_file()]
        if missing or not self._subtitles:
            text = f"This file does not exist:\n{missing[0]}" if missing else "Choose at least one subtitle file."
            QtWidgets.QMessageBox.warning(self, "Subtitle missing", text)
            return None
        return source, self._subtitles

    # -- preview ----------------------------------------------------------

    def _show_preview(self) -> None:
        files = self._files()
        if not files or self._preview:
            return
        target = Path(tempfile.gettempdir()) / "jp2subs-preview.png"
        self.preview_btn.setEnabled(False)
        self.preview_hint.setText("Drawing one subtitle onto its frame...")
        self._preview = Task(video.preview, files[0], files[1][0], target, style=self._style())
        self._preview.signals.done.connect(self._on_preview)
        self._preview.signals.failed.connect(self._on_preview_failed)
        self._preview.start()

    @QtCore.Slot(object)
    def _on_preview(self, path: Path) -> None:
        self._preview = None
        self.preview_btn.setEnabled(True)
        image = QtGui.QPixmap(str(path))
        Path(path).unlink(missing_ok=True)
        ratio = self.devicePixelRatioF()
        width = max(320, min(960, self.burn_card.width() - 40))
        scaled = image.scaled(
            int(width * ratio),
            int(540 * ratio),
            QtCore.Qt.AspectRatioMode.KeepAspectRatio,
            QtCore.Qt.TransformationMode.SmoothTransformation,
        )
        scaled.setDevicePixelRatio(ratio)
        self.preview_image.setPixmap(scaled)
        self.preview_image.setVisible(True)
        self.preview_hint.setText("The longest of the first subtitles, on the frame it belongs to.")

    @QtCore.Slot(str)
    def _on_preview_failed(self, message: str) -> None:
        self._preview = None
        self.preview_btn.setEnabled(True)
        self.preview_hint.setText(message)

    # -- run --------------------------------------------------------------

    def start(self) -> None:
        files = self._files()
        if not files:
            return
        source, subtitles = files
        mode = self.mode
        if mode == "hardcode" and len(subtitles) > 1:
            QtWidgets.QMessageBox.information(
                self, "Only one can be drawn", f"The picture gets the first subtitle:\n{subtitles[0].name}"
            )
        out_dir = self.out_dir_edit.text().strip()
        job = FinalizeJob(
            video=source,
            subtitles=subtitles,
            mode=mode,
            out_dir=Path(out_dir) if out_dir else None,
            container=self.container_combo.currentData() or "mkv",
            codec=self.encoder_combo.currentData() or "libx264",
            quality=self.quality_spin.value(),
            preset=self.preset_combo.currentData() or "",
            style=self._style(),
        )
        taken = [path for path in job.targets() if path.exists() and path not in subtitles]
        if taken:
            names = "\n".join(path.name for path in taken)
            text = f"This is already in {taken[0].parent}:\n\n{names}"
            if ask(self, "Replace what is there?", text, [("replace", "Replace")]) != "replace":
                return
        worker = FinalizeWorker(job)
        self._worker = worker
        self._result = None
        self._remarks: list[str] = []
        worker.signals.progress.connect(self._on_progress)
        worker.signals.log.connect(self._remarks.append)
        worker.signals.done.connect(self._on_done)
        worker.signals.failed.connect(self._on_failed)
        worker.signals.cancelled.connect(lambda: self._finish("Stopped. No unfinished file was left behind."))

        self.status_card.setVisible(True)
        self.progress_bar.setRange(0, 0)
        self.open_btn.setVisible(False)
        self.status_label.setText("FFmpeg is working...")
        self.run_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        worker.start()

    def cancel(self) -> None:
        if self._worker:
            self._worker.cancel()
            self.cancel_btn.setEnabled(False)
            self.status_label.setText("Stopping...")

    @QtCore.Slot(int)
    def _on_progress(self, percent: int) -> None:
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(percent)
        self.status_label.setText(f"FFmpeg is working... {percent} %")

    @QtCore.Slot(object)
    def _on_done(self, path: Path) -> None:
        self._result = Path(path)
        self._finish("\n".join([f"Done: {path}", *self._remarks]), 100)
        self.open_btn.setVisible(True)

    @QtCore.Slot(str)
    def _on_failed(self, message: str) -> None:
        self._finish(f"It did not work: {message}")

    def _finish(self, text: str, percent: int = 0) -> None:
        self._worker = None
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(percent)
        self.status_label.setText(text)
        self.cancel_btn.setEnabled(False)
        self.refresh_components()
