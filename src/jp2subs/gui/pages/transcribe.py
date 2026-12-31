"""Transcribe page: the main drag-drop-run workflow."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets

from ... import audio, hardware
from ...config import AppConfig
from ...paths import plan_workdirs, workdir_for
from ...progress import format_clock
from ...runtime import catalog, store
from ...runtime.manager import manager
from ...subtitles import FORMATS
from .. import icons, theme
from ..common import (
    Banner,
    Card,
    Collapsible,
    ComboBox,
    DropZone,
    FileQueue,
    IconButton,
    ScrollPage,
    SpinBox,
    StageTimeline,
    ask,
    boxed,
    browse_files,
    form_layout,
    hline,
    label,
    reveal,
    row_of,
    with_hint,
)
from ..state import JobResult, PipelineJob, load_app_state, persist_app_state
from ..workers import PipelineWorker

STAGES = ("Ingest", "Transcribe", "Romanize", "Translate", "Export")

FORMAT_NAMES = {
    "srt": "SRT: plays everywhere",
    "vtt": "WebVTT: for web pages",
    "ass": "ASS: styled, for MKV and burning in",
}

DOWNLOAD_MORE = "__download_more__"
USE_OWN = "__use_own__"

#: Where a list entry keeps the path it stands for, and the video it belongs to.
_PATH = QtCore.Qt.ItemDataRole.UserRole
_SOURCE = QtCore.Qt.ItemDataRole.UserRole + 1


def parse_extra_args(raw: str) -> dict[str, object] | None:
    """Parse ``key=value`` pairs, separated by spaces or newlines."""

    payload: dict[str, object] = {}
    for token in raw.split():
        key, found, value = token.partition("=")
        if found and key.strip():
            payload[key.strip()] = _parse_extra_value(value.strip())
    return payload or None


def _parse_extra_value(value: str) -> object:
    lowered = value.lower()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    for kind in (int, float):
        try:
            return kind(value)
        except ValueError:
            continue
    return value


class TranscribePage(ScrollPage):
    """Queue media, pick a model, run the pipeline."""

    navigate = QtCore.Signal(str)
    #: A video and the subtitles made for it, to be put together.
    finalize_requested = QtCore.Signal(str, list)
    #: A model from the user's own disk was picked, which can make the app ready.
    model_chosen = QtCore.Signal()

    def __init__(self, parent: QtWidgets.QWidget | None = None):
        super().__init__("Transcribe", "Drop Japanese audio or video in and get subtitles out.", parent)
        self.cfg = load_app_state()
        self.results: list[JobResult] = []
        self._pending: list[PipelineJob] = []
        self._total = 0
        self._worker: PipelineWorker | None = None
        self._current_stage = ""
        #: A model that was chosen and cannot run at the moment. The box shows another one meanwhile.
        self._waiting_for = ""

        self._build_banners()
        self._build_sources_card()
        self._build_options_card()
        self._build_translation_card()
        self._build_run_row()
        self._build_progress_card()
        self._build_results_card()
        self.content.addStretch(1)

        self.refresh_components()
        self.reload_config()

    @property
    def is_running(self) -> bool:
        return self._worker is not None

    # -- construction -----------------------------------------------------

    def _build_banners(self) -> None:
        self.readiness = Banner("", "warning", "Open Components")
        self.readiness.action_clicked.connect(lambda: self.navigate.emit("components"))
        self.content.addWidget(self.readiness)

        self.engine_tip = Banner("", "accent", "Open Components", dismiss_text="Not now")
        self.engine_tip.action_clicked.connect(lambda: self.navigate.emit("components"))
        self.engine_tip.dismissed.connect(self._dismiss_engine_tip)
        self.content.addWidget(self.engine_tip)

    def _build_sources_card(self) -> None:
        card = Card("Source files", "Drop files or folders on this panel, or browse.", icon_name="film")

        self.dropzone = DropZone()
        self.dropzone.files_dropped.connect(self._add_sources)
        self.dropzone.browse_requested.connect(self._choose_sources)
        card.body.addWidget(self.dropzone)

        self.queue = FileQueue()
        self.queue.files_dropped.connect(self._add_sources)
        self.queue.setVisible(False)
        card.body.addWidget(self.queue)

        self.queue_count = label("", "Faint")
        self._add_btn = IconButton("Add files", "plus")
        self._add_btn.clicked.connect(self._choose_sources)
        self._remove_btn = QtWidgets.QPushButton("Remove selected")
        self._remove_btn.clicked.connect(self._remove_selected)
        self._clear_btn = QtWidgets.QPushButton("Clear")
        self._clear_btn.clicked.connect(self._clear_sources)
        self.queue_actions = boxed(
            row_of(self.queue_count, self._add_btn, self._remove_btn, self._clear_btn, stretch=0)
        )
        self.queue_actions.setVisible(False)
        card.body.addWidget(self.queue_actions)
        self.content.addWidget(card)

    def _build_options_card(self) -> None:
        card = Card("Transcription options", "", icon_name="sliders")
        form = form_layout()

        self.model_combo = ComboBox()
        self.model_combo.activated.connect(self._on_model_activated)
        self.model_combo.currentIndexChanged.connect(self._update_model_hint)
        self.model_hint = label("", "Faint")
        form.addRow("Model", with_hint(self.model_combo, self.model_hint))

        self.format_combo = ComboBox()
        for fmt in FORMATS:
            self.format_combo.addItem(FORMAT_NAMES[fmt], fmt)
        form.addRow("Subtitle format", self.format_combo)

        self.romaji_check = QtWidgets.QCheckBox("Also export a romaji subtitle track")
        form.addRow("Romaji", self.romaji_check)

        self.workdir_edit = QtWidgets.QLineEdit()
        self.workdir_edit.setPlaceholderText("Automatic: a _jobs folder next to each input file")
        self.workdir_edit.setAccessibleName("Output folder")
        workdir_btn = QtWidgets.QPushButton("Browse")
        workdir_btn.clicked.connect(self._choose_workdir)
        form.addRow("Output folder", row_of(self.workdir_edit, workdir_btn, stretch=0))

        self.beside_check = QtWidgets.QCheckBox("Also put a copy next to the video, named so players find it")
        form.addRow("", self.beside_check)

        card.body.addLayout(form)
        card.body.addWidget(hline())
        card.body.addWidget(self._advanced_section())
        self.content.addWidget(card)

    def _advanced_section(self) -> Collapsible:
        section = Collapsible("Advanced settings")
        form = form_layout()

        self.device_combo = ComboBox()
        self.device_combo.addItem("Automatic (graphics card when it helps)", "auto")
        self.device_combo.addItem("Graphics card", "gpu")
        self.device_combo.addItem("Processor only", "cpu")
        form.addRow("Run on", self.device_combo)

        self.track_spin = SpinBox()
        self.track_spin.setRange(0, 32)
        self.track_spin.setSpecialValueText("Automatic (the Japanese one)")
        form.addRow("Audio track", self.track_spin)

        self.again_check = QtWidgets.QCheckBox("Listen again")
        self.translate_again_check = QtWidgets.QCheckBox("Translate again")
        for box in (self.again_check, self.translate_again_check):
            box.setToolTip("For the next start only. What was done before in the same way is used again otherwise.")
        boxes = row_of(self.again_check, self.translate_again_check)
        boxes.setSpacing(18)
        form.addRow("Ignore what is saved", boxes)

        self.vad_check = QtWidgets.QCheckBox("Skip long stretches without speech")
        form.addRow("Silence", self.vad_check)

        self.level_check = QtWidgets.QCheckBox("Lift quiet voices before listening")
        form.addRow("Volume", self.level_check)

        self.line_spin = SpinBox()
        self.line_spin.setRange(8, 40)
        self.line_spin.setSuffix(" characters")
        self.line_spin.setToolTip("Widest Japanese line. Television uses 13 to 16; 20 suits a computer screen.")
        form.addRow("Line length", self.line_spin)

        self.beam_spin = SpinBox()
        self.beam_spin.setRange(1, 20)
        self.beam_spin.setToolTip("How many alternatives are weighed. Above 5 costs time and rarely changes the text.")
        form.addRow("Beam size", self.beam_spin)

        self.threads_spin = SpinBox()
        self.threads_spin.setRange(0, 128)
        self.threads_spin.setSpecialValueText("Automatic")
        form.addRow("Processor threads", self.threads_spin)

        self.extra_args_edit = QtWidgets.QPlainTextEdit()
        self.extra_args_edit.setPlaceholderText("repetition_penalty=1.1")
        self.extra_args_edit.setMaximumHeight(64)
        self.extra_args_edit.setToolTip("Options passed on to faster-whisper as key=value. Ignored by other engines.")
        form.addRow("faster-whisper options", self.extra_args_edit)

        section.body.addLayout(form)
        return section

    def _build_translation_card(self) -> None:
        from ...translation import LANGUAGES

        card = Card(
            "Translate the subtitles",
            "Optional. Produces a subtitle file per language on top of the Japanese one.",
            icon_name="external",
        )
        self.translate_check = QtWidgets.QCheckBox("Translate after transcribing")
        self.translate_check.toggled.connect(self._on_translate_toggled)
        card.body.addWidget(self.translate_check)

        self.translate_body = QtWidgets.QWidget()
        body = QtWidgets.QVBoxLayout(self.translate_body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(11)

        form = form_layout()
        self.engine_combo = ComboBox()
        self.engine_combo.currentIndexChanged.connect(self._update_engine_hint)
        self.engine_hint = label("", "Faint")
        form.addRow("Translator", with_hint(self.engine_combo, self.engine_hint))
        body.addLayout(form)

        body.addWidget(label("Languages", "CardHint"))
        self.language_list = QtWidgets.QListWidget()
        self.language_list.setAccessibleName("Languages to translate into")
        self.language_list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        self.language_list.setFlow(QtWidgets.QListView.Flow.LeftToRight)
        self.language_list.setWrapping(True)
        self.language_list.setResizeMode(QtWidgets.QListView.ResizeMode.Adjust)
        self.language_list.setGridSize(QtCore.QSize(192, 34))
        self.language_list.setFixedHeight(216)
        for language in LANGUAGES:
            if language.code == "ja":
                continue
            item = QtWidgets.QListWidgetItem(language.name)
            item.setData(_PATH, language.code)
            item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(QtCore.Qt.CheckState.Unchecked)
            self.language_list.addItem(item)
        self.language_list.itemChanged.connect(lambda _item: self._update_language_summary())
        body.addWidget(self.language_list)
        self.language_summary = label("", "Faint")
        body.addWidget(self.language_summary)

        self.bilingual_check = QtWidgets.QCheckBox("Also write a bilingual track (translation above, Japanese below)")
        body.addWidget(self.bilingual_check)

        names = Collapsible("Names and context")
        names.body.addWidget(
            label("How names and terms are written, one per line. They are used for romaji as well.", "CardHint")
        )
        self.glossary_edit = QtWidgets.QPlainTextEdit()
        self.glossary_edit.setPlaceholderText("西住みほ = Miho Nishizumi\n黒森峰 = Kuromorimine")
        self.glossary_edit.setMaximumHeight(96)
        self.glossary_edit.setAccessibleName("Names and terms")
        names.body.addWidget(self.glossary_edit)
        names.body.addWidget(label("What the video is about. AI translators use it to pick the right tone.", "CardHint"))
        self.synopsis_edit = QtWidgets.QLineEdit()
        self.synopsis_edit.setPlaceholderText("School comedy. Miho is shy and polite; her sister speaks bluntly.")
        self.synopsis_edit.setAccessibleName("What the video is about")
        names.body.addWidget(self.synopsis_edit)
        body.addWidget(names)

        self.translate_body.setVisible(False)
        card.body.addWidget(self.translate_body)
        self.content.addWidget(card)

    def _build_run_row(self) -> None:
        self.run_btn = IconButton("Start transcription", "play", primary=True)
        self.run_btn.setMinimumHeight(38)
        self.run_btn.clicked.connect(self.start)
        self.cancel_btn = IconButton("Cancel", "stop")
        self.cancel_btn.setMinimumHeight(38)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self.cancel)
        self.content.addWidget(boxed(row_of(self.run_btn, self.cancel_btn)))

    def _build_progress_card(self) -> None:
        self.progress_card = Card("Progress", "", icon_name="waveform")
        body = QtWidgets.QHBoxLayout()
        body.setSpacing(22)
        self.timeline = StageTimeline(STAGES)
        body.addWidget(self.timeline, 0, QtCore.Qt.AlignmentFlag.AlignTop)

        right = QtWidgets.QVBoxLayout()
        right.setSpacing(8)
        self.job_label = label("", "Faint")
        right.addWidget(self.job_label)
        self.stage_label = label("Idle", "CardTitle")
        right.addWidget(self.stage_label)
        self.progress_bar = QtWidgets.QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setTextVisible(False)
        right.addWidget(self.progress_bar)
        self.detail_label = label("", "Faint")
        right.addWidget(self.detail_label)
        right.addStretch(1)
        body.addLayout(right, 1)
        self.progress_card.body.addLayout(body)

        log_section = Collapsible("Show log")
        self.log_view = QtWidgets.QPlainTextEdit()
        self.log_view.setObjectName("LogView")
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(4000)
        log_section.body.addWidget(self.log_view)
        self.progress_card.body.addWidget(log_section)
        self.progress_card.setVisible(False)
        self.content.addWidget(self.progress_card)

    def _build_results_card(self) -> None:
        self.results_card = Card("Finished files", "Double-click a file to open its folder.", icon_name="check")
        self.problem_banner = Banner("", "warning")
        self.results_card.body.addWidget(self.problem_banner)

        self.results_list = QtWidgets.QListWidget()
        self.results_list.setAccessibleName("Finished files")
        self.results_list.itemDoubleClicked.connect(lambda item: reveal(item.data(_PATH)))
        self.results_card.body.addWidget(self.results_list)

        open_btn = IconButton("Open output folder", "folder")
        open_btn.clicked.connect(self._open_results_folder)
        self.finalize_btn = IconButton("Put into the video", "film")
        self.finalize_btn.clicked.connect(self._send_to_finalize)
        self.results_card.body.addLayout(row_of(open_btn, self.finalize_btn))

        self.notes_section = Collapsible("Lines worth checking")
        self.notes_section.body.addWidget(
            label("Hard to hear, not translated, or heard where no voice was detected.", "CardHint")
        )
        self.notes_list = QtWidgets.QListWidget()
        self.notes_list.setAccessibleName("Lines worth checking")
        self.notes_list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.notes_section.body.addWidget(self.notes_list)
        copy_btn = QtWidgets.QPushButton("Copy the list")
        copy_btn.clicked.connect(self._copy_notes)
        self.notes_section.body.addLayout(row_of(copy_btn))
        self.results_card.body.addWidget(self.notes_section)

        self.results_card.setVisible(False)
        self.content.addWidget(self.results_card)

    # -- components -------------------------------------------------------

    def refresh_components(self) -> None:
        """Re-read what is installed: models, translators and what is missing."""

        manager.refresh()
        self._fill_models(self._waiting_for or self.model_combo.currentData() or self.cfg.defaults.model_size)
        self._fill_engines()
        self._update_readiness()

    @QtCore.Slot(str)
    def adopt(self, key: str) -> None:
        """Use a model that has just been installed, when the app was the one to suggest it.

        That is the chosen model in the format for the graphics card, or the
        usual one for this computer. Only an installation may change what is
        chosen: models also turn up because a drive was plugged in.
        """

        item = catalog.component(key)
        wanted = str(self._waiting_for or self.model_combo.currentData() or self.cfg.defaults.model_size)
        if item is None or catalog.preferred_engine() != catalog.GGML or wanted.startswith("ggml:") or own_path(wanted):
            return
        if key in (f"ggml:{wanted}", catalog.recommended_model_key()) and item in manager.usable_models():
            self._keep_model(item.model_alias)
            self._fill_models(item.model_alias)
            self._update_readiness()

    def _keep_model(self, name: str) -> None:
        self.cfg = load_app_state()
        self.cfg.defaults.model_size = name
        persist_app_state(self.cfg)

    def _fill_models(self, wanted: str) -> None:
        combo = self.model_combo
        combo.blockSignals(True)
        combo.clear()
        usable = manager.usable_models()
        for item in usable:
            combo.addItem(f"{item.name}   ·   {item.engine_label}", item.model_alias)
        own = manager.speech_model(wanted) if wanted not in (DOWNLOAD_MORE, USE_OWN) else None
        if own and own.name == own_path(wanted) and catalog.can_run(own.engine):
            combo.addItem(f"{Path(wanted).name}   ·   from this computer", wanted)
        found = combo.count() > 0
        if found:
            combo.insertSeparator(combo.count())
        else:
            combo.addItem("No model installed yet", None)
        combo.addItem("Use a model from this computer...", USE_OWN)
        combo.addItem("Download another model...", DOWNLOAD_MORE)
        if found and not combo.select(own.name if own else ""):
            combo.select(manager.default_model())
        self._last_model = combo.currentIndex()
        # Only what somebody chose for certain. The bare names of version 2 stand
        # for either format, and are shown in the one that runs, if one does.
        status = manager.model_status(str(wanted))
        broken = own is None and status is not None and status.damaged
        chosen = str(wanted).startswith("ggml:") or own_path(str(wanted)) or broken
        self._waiting_for = str(wanted) if chosen and combo.currentData() != wanted else ""
        combo.blockSignals(False)
        self._update_model_hint()

    def _update_model_hint(self) -> None:
        name = self.model_combo.currentData()
        item = next((item for item in manager.usable_models() if item.model_alias == name), None)
        text = " ".join(filter(None, (item.summary, item.notes))) if item else ""
        if name and own_path(self._waiting_for):
            reason = "cannot run on this system" if manager.speech_model(self._waiting_for) else "is not there any more"
            text = f"{self._waiting_for} {reason}, so this one is used instead."
        status = manager.model_status(self._waiting_for)
        if name and status and (status.installed or status.damaged):
            text = (
                f"{status.component.name} ({status.component.engine_label}) cannot run at the moment, "
                "so this one is used instead. The Components page says what is missing."
            )
        self.model_hint.setText(text)
        self.model_hint.setVisible(bool(text))

    def _on_model_activated(self, index: int) -> None:
        chosen = self.model_combo.itemData(index)
        if chosen not in (DOWNLOAD_MORE, USE_OWN):
            self._last_model = index
            self._waiting_for = ""
            self._update_model_hint()
            self._update_readiness()
            return
        # Neither entry is a model, so the box goes back to the one it had.
        self.model_combo.setCurrentIndex(self._last_model)
        if chosen == DOWNLOAD_MORE:
            self.navigate.emit("components")
        else:
            self._choose_own_model()

    def _choose_own_model(self) -> None:
        kind = ask(
            self,
            "Use your own model",
            "What did you download?\n\nA folder with model.bin and config.json runs on faster-whisper. "
            "A single ggml .bin file runs on the graphics card engine.",
            [("folder", "A folder"), ("file", "A .bin file")],
        )
        path = ""
        if kind == "folder":
            path = QtWidgets.QFileDialog.getExistingDirectory(self, "Choose the model folder")
        elif kind == "file":
            path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Choose the model file", "", "ggml models (*.bin)")
        if not path:
            return
        found = manager.speech_model(path)
        if found is None:
            QtWidgets.QMessageBox.warning(
                self, "Not a model this app can run", f"{path}\n\nIt is neither a CTranslate2 folder nor a ggml file."
            )
            return
        if not catalog.can_run(found.engine):
            QtWidgets.QMessageBox.warning(
                self,
                "This model cannot run here",
                "ggml models need whisper.cpp, which the app does not bring along for this system. "
                "Install it yourself, so that whisper-cli is on the PATH, or use a CTranslate2 folder.",
            )
            return
        if found.engine == catalog.GGML and manager.whisper_tools() is None:
            QtWidgets.QMessageBox.information(
                self, "One more thing to install", "This model needs the graphics card engine from the Components page."
            )
        self._keep_model(path)
        self._fill_models(path)
        self._update_readiness()
        self.model_chosen.emit()

    def _fill_engines(self) -> None:
        from ...translation import available_engines

        wanted = self.engine_combo.currentData() or self.cfg.translation.provider
        self._engines = {engine.key: engine for engine in available_engines(self.cfg)}
        self.engine_combo.blockSignals(True)
        self.engine_combo.clear()
        for engine in self._engines.values():
            self.engine_combo.addItem(engine.name if engine.ready else f"{engine.name}  (not set up)", engine.key)
        self.engine_combo.select(wanted)
        self.engine_combo.blockSignals(False)
        self._update_engine_hint()

    def _update_engine_hint(self) -> None:
        engine = self._engines.get(self.engine_combo.currentData())
        if engine:
            self.engine_hint.setText(engine.description if engine.ready else f"{engine.reason} {engine.description}")

    def _update_readiness(self) -> None:
        missing = manager.missing_required(self.model_combo.currentData() or "")
        self.readiness.setVisible(bool(missing))
        if missing:
            names = ", ".join(item.name for item in missing)
            needed = "This model needs" if manager.is_ready() else "Before the first run you need"
            self.readiness.set_message(
                store.unreachable() or f"{needed}: {names}. The app downloads and installs it for you."
            )
        self.run_btn.setEnabled(not missing and not self.is_running)

        gpu = hardware.best_gpu()
        engine = catalog.engine_component()
        useful = bool(gpu and engine and not missing and not manager.is_installed(engine.key))
        self.engine_tip.setVisible(useful and not self.cfg.app.hide_engine_tip)
        if useful and gpu:
            self.engine_tip.set_message(
                f"Your {gpu.name} can do the listening several times faster than the processor. "
                "Install the graphics card engine and the Turbo model made for it."
            )

    def _dismiss_engine_tip(self) -> None:
        self.cfg = load_app_state()
        self.cfg.app.hide_engine_tip = True
        persist_app_state(self.cfg)
        self.engine_tip.setVisible(False)

    # -- settings ---------------------------------------------------------

    def _shared(self) -> list[tuple[Callable[[AppConfig], object], Callable]]:
        """Choices that are on the Settings page as well: how to read each, and how to show it here."""

        def show_extra(extra: dict | None) -> None:
            self.extra_args_edit.setPlainText("\n".join(f"{key}={value}" for key, value in (extra or {}).items()))

        return [
            (lambda cfg: cfg.defaults.subtitle_format, self.format_combo.select),
            (lambda cfg: "auto" if cfg.app.prefer_gpu else "cpu", self.device_combo.select),
            (lambda cfg: cfg.defaults.vad, self.vad_check.setChecked),
            (lambda cfg: cfg.defaults.level_audio, self.level_check.setChecked),
            (lambda cfg: cfg.defaults.line_length, self.line_spin.setValue),
            (lambda cfg: cfg.defaults.beam_size, self.beam_spin.setValue),
            (lambda cfg: cfg.defaults.threads or 0, self.threads_spin.setValue),
            (lambda cfg: cfg.defaults.extra_asr_args, show_extra),
        ]

    def settings_changed(self) -> None:
        """Take over what was changed in Settings, and leave everything else on this page as it is."""

        before, self.cfg = self.cfg, load_app_state()
        for read, show in self._shared():
            if read(before) != read(self.cfg):
                show(read(self.cfg))

    def reload_config(self) -> None:
        """Show what the settings say."""

        self.cfg = load_app_state()
        defaults, translation = self.cfg.defaults, self.cfg.translation
        self._fill_models(defaults.model_size)
        self.romaji_check.setChecked(defaults.romaji)
        self.beside_check.setChecked(self.cfg.app.copy_next_to_video)
        for read, show in self._shared():
            show(read(self.cfg))

        self._fill_engines()
        self.engine_combo.select(translation.provider)
        self.translate_check.setChecked(translation.enabled)
        self.bilingual_check.setChecked(translation.bilingual)
        self.glossary_edit.setPlainText(translation.glossary)
        self.synopsis_edit.setText(translation.synopsis)
        wanted = {code.lower() for code in translation.target_languages}
        states = (QtCore.Qt.CheckState.Unchecked, QtCore.Qt.CheckState.Checked)
        for item in self._language_items():
            item.setCheckState(states[str(item.data(_PATH)).lower() in wanted])
        self._update_language_summary()

    def _remember(self) -> None:
        """Keep the choices worth having again next time."""

        cfg = load_app_state()
        cfg.defaults.model_size = self._waiting_for or self.model_combo.currentData() or cfg.defaults.model_size
        cfg.defaults.subtitle_format = self.format_combo.currentData()
        cfg.defaults.romaji = self.romaji_check.isChecked()
        cfg.app.copy_next_to_video = self.beside_check.isChecked()
        cfg.translation.enabled = self.translate_check.isChecked()
        cfg.translation.provider = self.engine_combo.currentData() or cfg.translation.provider
        cfg.translation.bilingual = self.bilingual_check.isChecked()
        cfg.translation.target_languages = self.selected_languages()
        cfg.translation.glossary = self.glossary_edit.toPlainText().strip()
        cfg.translation.synopsis = self.synopsis_edit.text().strip()
        if cfg != load_app_state():
            persist_app_state(cfg)
        self.cfg = cfg

    def _on_translate_toggled(self, checked: bool) -> None:
        self.translate_body.setVisible(checked)

    def _language_items(self) -> list[QtWidgets.QListWidgetItem]:
        return [self.language_list.item(index) for index in range(self.language_list.count())]

    def selected_languages(self) -> list[str]:
        checked = QtCore.Qt.CheckState.Checked
        return [str(item.data(_PATH)) for item in self._language_items() if item.checkState() == checked]

    def _update_language_summary(self) -> None:
        chosen = self.selected_languages()
        self.language_summary.setText(f"Selected: {', '.join(chosen)}" if chosen else "No language selected yet.")

    # -- queue ------------------------------------------------------------

    def _choose_sources(self) -> None:
        if not self.is_running:
            self._add_sources(browse_files(self))

    def _add_sources(self, paths: list[str]) -> None:
        if self.is_running:
            return
        refused = []
        for path in paths:
            if audio.is_supported(Path(path)):
                self.queue.add_path(str(path))
            else:
                refused.append(Path(path).name)
        self._sync_queue()
        if refused:
            QtWidgets.QMessageBox.information(
                self,
                "Some files were left out",
                "These are not audio or video this app reads:\n\n" + "\n".join(refused[:12]),
            )

    def _remove_selected(self) -> None:
        self.queue.remove_selected()
        self._sync_queue()

    def _clear_sources(self) -> None:
        self.queue.clear()
        self._sync_queue()

    def _sync_queue(self) -> None:
        count = self.queue.count()
        self.queue.setVisible(bool(count))
        self.queue_actions.setVisible(bool(count))
        self.dropzone.setVisible(not count)
        self.queue_count.setText(f"{count} file{'s' if count != 1 else ''} in the queue")
        for button in (self._add_btn, self._remove_btn, self._clear_btn):
            button.setEnabled(not self.is_running)

    def _choose_workdir(self) -> None:
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "Choose an output folder", self.workdir_edit.text())
        if path:
            self.workdir_edit.setText(path)

    # -- run --------------------------------------------------------------

    def _build_job(self, source: Path, workdir: Path) -> PipelineJob:
        defaults = self.cfg.defaults
        return PipelineJob(
            source=source,
            workdir=workdir,
            fmt=self.format_combo.currentData(),
            generate_romaji=self.romaji_check.isChecked(),
            model_size=self.model_combo.currentData() or "",
            device=self.device_combo.currentData(),
            beam_size=self.beam_spin.value(),
            vad=self.vad_check.isChecked(),
            level_audio=self.level_check.isChecked(),
            audio_track=self.track_spin.value() - 1 if self.track_spin.value() else None,
            line_length=self.line_spin.value(),
            max_lines=defaults.max_lines,
            best_of=defaults.best_of,
            patience=defaults.patience,
            length_penalty=defaults.length_penalty,
            threads=self.threads_spin.value() or None,
            compute_type=defaults.compute_type,
            extra_asr_args=parse_extra_args(self.extra_args_edit.toPlainText()),
            transcribe_again=self.again_check.isChecked(),
            translate_again=self.translate_again_check.isChecked(),
            translate=self.translate_check.isChecked(),
            translate_engine=self.engine_combo.currentData() or "local",
            target_languages=self.selected_languages(),
            bilingual=self.bilingual_check.isChecked(),
            glossary=self.glossary_edit.toPlainText(),
            synopsis=self.synopsis_edit.text(),
            copy_next_to_video=self.beside_check.isChecked(),
        )

    def _folders(self, sources: list[Path]) -> list[Path]:
        chosen = self.workdir_edit.text().strip()
        if chosen and len(sources) == 1:
            return [workdir_for(sources[0], Path(chosen))]
        return plan_workdirs(sources, Path(chosen) if chosen else None)

    def start(self) -> None:
        sources = self.queue.paths()
        if not sources:
            QtWidgets.QMessageBox.information(self, "Nothing queued", "Add at least one audio or video file first.")
            return
        self._remember()  # first: the way to Settings and back must not lose what was typed here
        if not self._translation_is_ready():
            return

        folders = self._folders(sources)
        self._pending = [self._build_job(source, folder) for source, folder in zip(sources, folders, strict=True)]
        self._total = len(self._pending)
        for box in (self.again_check, self.translate_again_check):
            box.setChecked(False)  # it costs time or money, so it has to be asked for every time
        self.results = []
        for source in sources:
            self.queue.set_state(source, "waiting")
        self.log_view.clear()
        self.results_list.clear()
        self.notes_list.clear()
        self.results_card.setVisible(False)
        self.progress_card.setVisible(True)
        self.timeline.set_active_stages(self._pending[0].stages)
        self._start_next()

    def _translation_is_ready(self) -> bool:
        """Settle translation problems now rather than after an hour of listening."""

        if not self.translate_check.isChecked():
            return True
        if not self.selected_languages():
            QtWidgets.QMessageBox.information(
                self, "Pick a language", "Translation is switched on, but no language is ticked."
            )
            return False
        self._fill_engines()
        engine = self._engines.get(self.engine_combo.currentData())
        if engine is None or engine.ready:
            return True
        answer = ask(
            self,
            f"{engine.name} is not set up",
            engine.reason,
            [("setup", "Set it up"), ("skip", "Transcribe only")],
            "setup",
        )
        if answer == "setup":
            self.navigate.emit("components" if engine.key == "local" else "settings")
        elif answer == "skip":
            self.translate_check.setChecked(False)
            return True
        return False

    def _start_next(self) -> None:
        job = self._pending.pop(0)
        worker = PipelineWorker(job)
        self._worker = worker
        self.run_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self._sync_queue()

        assert job.source is not None
        self.queue.set_state(job.source, "active", "working")
        number = self._total - len(self._pending)
        self.job_label.setText(f"File {number} of {self._total}: {job.source.name}" if self._total > 1 else job.source.name)
        self._log(f"--- {job.source.name} ---")
        self.timeline.reset()
        self.progress_bar.setValue(0)
        self.stage_label.setText("Preparing...")
        self.detail_label.setText("")

        signals = worker.signals
        signals.log.connect(self._log)
        signals.progress.connect(self.progress_bar.setValue)
        signals.stage.connect(self.stage_label.setText)
        signals.detail.connect(self.detail_label.setText)
        signals.stage_started.connect(self._on_stage_started)
        signals.stage_done.connect(self._on_stage_done)
        signals.done.connect(self._on_done)
        signals.failed.connect(self._on_failed)
        signals.cancelled.connect(self._on_cancelled)
        worker.start()

    def cancel(self) -> None:
        self._pending = []
        if self._worker:
            self._worker.cancel()
            self.cancel_btn.setEnabled(False)
            self.stage_label.setText("Stopping...")

    @QtCore.Slot(str)
    def _on_stage_started(self, stage: str) -> None:
        self._current_stage = stage
        self.timeline.set_state(stage, "active")

    @QtCore.Slot(str)
    def _on_stage_done(self, stage: str) -> None:
        self.timeline.set_state(stage, "done")

    @QtCore.Slot(str)
    def _log(self, line: str) -> None:
        self.log_view.appendPlainText(line)

    @QtCore.Slot(object)
    def _on_done(self, result: JobResult) -> None:
        self.results.append(result)
        count = len(result.outputs)
        note = f"{count} file{'s' if count != 1 else ''}"
        if result.problems:
            note += ", not everything worked"
        self.queue.set_state(result.source, "warning" if result.problems else "done", note)
        self._show_result(result)
        self._after_file()

    @QtCore.Slot(str)
    def _on_failed(self, message: str) -> None:
        assert self._worker is not None and self._worker.job.source is not None
        source = self._worker.job.source
        self.results.append(JobResult(source, Path(self._worker.job.workdir or ""), problems=[message]))
        self.queue.set_state(source, "failed", "failed")
        self.timeline.set_state(self._current_stage, "failed")
        self._log(f"Error: {message}")
        self._after_file()

    @QtCore.Slot()
    def _on_cancelled(self) -> None:
        if self._worker and self._worker.job.source:
            self.queue.set_state(self._worker.job.source, "waiting", "stopped")
        self._pending = []
        self._log("Stopped.")
        self._finish("Stopped")

    def _after_file(self) -> None:
        """One file is over; a failure does not stop the others."""

        self._worker = None
        if self._pending:
            self._start_next()
            return
        failed = [item for item in self.results if not item.outputs]
        if len(failed) == self._total:
            self._finish("It did not work")
        else:
            self.progress_bar.setValue(100)
            self._finish("All done" if not failed else f"{self._total - len(failed)} of {self._total} files are done")
            if self.cfg.app.open_output_when_done:
                self._open_results_folder()

    def _finish(self, headline: str) -> None:
        self._worker = None
        self.stage_label.setText(headline)
        written = sum(len(item.outputs) for item in self.results)
        self.detail_label.setText(f"{written} subtitle files written" if written else "")
        self.job_label.setText("")
        self.cancel_btn.setEnabled(False)
        self._sync_queue()
        self._update_readiness()

        problems = []
        for item in self.results:
            prefix = f"{item.source.name}: " if self._total > 1 else ""
            problems += [prefix + text for text in (*item.problems, *item.remarks)]
        self.problem_banner.setVisible(bool(problems))
        if problems:
            shown = "\n".join(problems[:6]) + (f"\nand {len(problems) - 6} more" if len(problems) > 6 else "")
            self.problem_banner.set_message(shown, "warning" if written else "danger")
        self.results_list.setVisible(bool(written))
        self.finalize_btn.setVisible(any(audio.is_video(item.source) and item.outputs for item in self.results))
        self.notes_section.setVisible(self.notes_list.count() > 0)
        self.notes_section.set_expanded(self.notes_list.count() <= 8)
        self.results_card.setVisible(bool(self.results))

    # -- results ----------------------------------------------------------

    def _show_result(self, result: JobResult) -> None:
        done = icons.icon("check", 15, theme.active_palette().success)
        prefix = f"{result.source.stem}   ·   " if self._total > 1 else ""
        for path in result.outputs:
            entry = QtWidgets.QListWidgetItem(done, prefix + path.name)
            entry.setData(_PATH, str(path))
            entry.setData(_SOURCE, str(result.source))
            entry.setToolTip(str(path))
            self.results_list.addItem(entry)
        for note in result.notes:
            text = f"{format_clock(note.start)}   {note.ja_raw}   ({note.note})"
            self.notes_list.addItem(prefix + text)

    def _copy_notes(self) -> None:
        lines = [self.notes_list.item(index).text() for index in range(self.notes_list.count())]
        QtGui.QGuiApplication.clipboard().setText("\n".join(lines))

    def _open_results_folder(self) -> None:
        item = self.results_list.currentItem() or self.results_list.item(0)
        if item:
            reveal(item.data(_PATH))

    def _send_to_finalize(self) -> None:
        """Hand a video and its subtitles over, translations first."""

        item = self.results_list.currentItem()
        wanted = item.data(_SOURCE) if item else None
        candidates = [r for r in self.results if r.outputs and audio.is_video(r.source)]
        result = next((r for r in candidates if str(r.source) == wanted), candidates[0] if candidates else None)
        if result is None:
            return
        tracks = [path for path in result.outputs if path.parent == result.workdir]
        tracks.sort(key=lambda path: (path.stem in ("subs_ja", "subs_romaji"), "_bilingual" in path.stem))
        self.finalize_requested.emit(str(result.source), [str(path) for path in tracks])


def own_path(name: str) -> str:
    """*name* when it is written like a path of the user's own, else an empty string."""

    return name if any(mark in name for mark in ("/", "\\")) or name[1:2] == ":" else ""
