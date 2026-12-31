"""Settings page: preferences, translation services, tool paths and defaults."""
from __future__ import annotations

import copy

from PySide6 import QtCore, QtGui, QtWidgets

from ...config import AppConfig, detect_ffmpeg
from ...process import IS_WINDOWS
from ...runtime import store
from ...runtime.manager import manager
from ...subtitles import FORMATS
from ...translation import presets
from ...translation.chat import list_models
from ...translation.engine import DEEPL, OPENAI, available_engines, try_out
from ..common import (
    Card,
    Collapsible,
    ComboBox,
    DoubleSpinBox,
    IconButton,
    KeyField,
    ScrollPage,
    SpinBox,
    boxed,
    form_layout,
    hline,
    label,
    reveal,
    row_of,
    with_hint,
)
from ..state import load_app_state, persist_app_state
from ..storage import change_location, location_summary, reset_location
from ..workers import Task
from .transcribe import FORMAT_NAMES, parse_extra_args


class SettingsPage(ScrollPage):
    """Everything persisted to ``config.toml``, grouped by what it affects."""

    theme_changed = QtCore.Signal(str)
    navigate = QtCore.Signal(str)
    settings_saved = QtCore.Signal()
    #: Everything is back to the defaults, also what other pages show.
    settings_reset = QtCore.Signal()
    #: The folder for models and tools moved, so every page has to look again.
    components_changed = QtCore.Signal()

    def __init__(self, parent: QtWidgets.QWidget | None = None):
        super().__init__("Settings", "Preferences are saved to your user profile.", parent)
        self.cfg = load_app_state()
        self._task: Task | None = None

        self._build_appearance_card()
        self._build_translation_card()
        self._build_defaults_card()
        self._build_tools_card()
        self._build_updates_card()
        self._build_buttons()
        self.content.addStretch(1)
        self._show(self.cfg)

    # -- construction -----------------------------------------------------

    def _build_appearance_card(self) -> None:
        card = Card("Appearance", "", icon_name="spark")
        form = form_layout()
        self.theme_combo = ComboBox()
        for text, value in (("Same as the system", "system"), ("Dark", "dark"), ("Light", "light")):
            self.theme_combo.addItem(text, value)
        self.theme_combo.currentIndexChanged.connect(lambda _i: self.theme_changed.emit(self.theme_combo.currentData()))
        form.addRow("Theme", self.theme_combo)
        self.open_output_check = QtWidgets.QCheckBox("Open the output folder when a run finishes")
        form.addRow("After a run", self.open_output_check)
        card.body.addLayout(form)
        self.content.addWidget(card)

    def _build_translation_card(self) -> None:
        card = Card(
            "Translation",
            "The AI translator on this computer needs nothing here. Everything else is optional.",
            icon_name="external",
        )
        self.translation_status = label("", "CardHint")
        card.body.addWidget(self.translation_status)

        form = form_layout()
        self.local_model_combo = ComboBox()
        self.local_model_label = label("On this computer")
        form.addRow(self.local_model_label, self.local_model_combo)
        self.honorifics_check = QtWidgets.QCheckBox("Keep honorifics such as -san and -senpai")
        form.addRow("Style", self.honorifics_check)
        card.body.addLayout(form)

        card.body.addWidget(hline())
        card.body.addWidget(label("AI service", "CardTitle"))
        form = form_layout()
        self.preset_combo = ComboBox()
        for preset in presets.PRESETS:
            self.preset_combo.addItem(preset.name, preset.key)
        self.preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        self.preset_note = label("", "Faint")
        form.addRow("Service", with_hint(self.preset_combo, self.preset_note))
        self.address_edit = QtWidgets.QLineEdit()
        self.address_label = label("Address")
        form.addRow(self.address_label, self.address_edit)
        self.service_key = KeyField()
        self.service_key.changed.connect(self._refresh_translation_status)
        form.addRow("Key", self.service_key)
        self.model_combo = ComboBox()
        self.model_combo.setEditable(True)
        self.model_combo.setInsertPolicy(QtWidgets.QComboBox.InsertPolicy.NoInsert)
        self.model_combo.setAccessibleName("Model of the AI service")
        self.models_btn = QtWidgets.QPushButton("Load the list")
        self.models_btn.setToolTip("Ask the service which models it offers.")
        self.models_btn.clicked.connect(self._load_models)
        form.addRow("Model", row_of(self.model_combo, self.models_btn, stretch=0))
        card.body.addLayout(form)

        self.test_service_btn = QtWidgets.QPushButton("Test the service")
        self.test_service_btn.clicked.connect(lambda: self._test(OPENAI))
        self.find_btn = QtWidgets.QPushButton("Look for Ollama or LM Studio")
        self.find_btn.clicked.connect(self._find_local)
        card.body.addLayout(row_of(self.test_service_btn, self.find_btn))

        card.body.addWidget(hline())
        card.body.addWidget(label("DeepL", "CardTitle"))
        form = form_layout()
        self.deepl_key = KeyField("deepl", "Paste a DeepL API key. Free keys end in :fx")
        self.deepl_key.changed.connect(self._refresh_translation_status)
        form.addRow("Key", self.deepl_key)
        card.body.addLayout(form)
        self.test_deepl_btn = QtWidgets.QPushButton("Test DeepL")
        self.test_deepl_btn.clicked.connect(lambda: self._test(DEEPL))
        card.body.addLayout(row_of(self.test_deepl_btn))

        self.test_result = label("", "CardHint")
        self.test_result.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        self.test_result.setVisible(False)
        card.body.addWidget(self.test_result)
        card.body.addWidget(
            label(
                "Keys are saved the moment you enter them, "
                + ("encrypted for your Windows account." if IS_WINDOWS else "in a file only you can read."),
                "Faint",
            )
        )
        self.content.addWidget(card)

    def _build_defaults_card(self) -> None:
        card = Card("Transcription defaults", "What a new run starts with.", icon_name="sliders")
        form = form_layout()
        self.format_combo = ComboBox()
        for fmt in FORMATS:
            self.format_combo.addItem(FORMAT_NAMES[fmt], fmt)
        form.addRow("Subtitle format", self.format_combo)
        self.line_spin = SpinBox()
        self.line_spin.setRange(8, 40)
        self.line_spin.setSuffix(" characters")
        form.addRow("Japanese line", self.line_spin)
        self.lines_spin = SpinBox()
        self.lines_spin.setRange(1, 4)
        form.addRow("Lines per subtitle", self.lines_spin)
        self.prefer_gpu_check = QtWidgets.QCheckBox("Use the graphics card when it helps")
        form.addRow("Run on", self.prefer_gpu_check)
        self.vad_check = QtWidgets.QCheckBox("Skip long stretches without speech")
        form.addRow("Silence", self.vad_check)
        self.level_check = QtWidgets.QCheckBox("Lift quiet voices before listening")
        form.addRow("Volume", self.level_check)
        card.body.addLayout(form)

        advanced = Collapsible("Advanced recognition defaults")
        form = form_layout()
        self.beam_spin = SpinBox()
        self.beam_spin.setRange(1, 20)
        form.addRow("Beam size", self.beam_spin)
        self.best_of_spin = SpinBox()
        self.best_of_spin.setRange(0, 10)
        self.best_of_spin.setSpecialValueText("Automatic")
        form.addRow("Best of", self.best_of_spin)
        self.patience_spin = DoubleSpinBox()
        self.patience_spin.setRange(0.0, 10.0)
        self.patience_spin.setSpecialValueText("Automatic")
        form.addRow("Patience", self.patience_spin)
        self.length_penalty_spin = DoubleSpinBox()
        self.length_penalty_spin.setRange(-5.0, 5.0)
        form.addRow("Length penalty (0 = automatic)", self.length_penalty_spin)
        self.threads_spin = SpinBox()
        self.threads_spin.setRange(0, 128)
        self.threads_spin.setSpecialValueText("Automatic")
        form.addRow("Processor threads", self.threads_spin)
        self.compute_combo = ComboBox()
        self.compute_combo.addItem("Automatic", None)
        for kind in ("float16", "int8", "int8_float16", "float32"):
            self.compute_combo.addItem(kind, kind)
        form.addRow("faster-whisper precision", self.compute_combo)
        self.extra_args_edit = QtWidgets.QPlainTextEdit()
        self.extra_args_edit.setPlaceholderText("key=value pairs, one per line")
        self.extra_args_edit.setMaximumHeight(80)
        form.addRow("faster-whisper options", self.extra_args_edit)
        advanced.body.addLayout(form)
        card.body.addWidget(advanced)
        self.content.addWidget(card)

    def _build_tools_card(self) -> None:
        card = Card(
            "Tools and storage",
            "Leave the FFmpeg path empty to use the copy the app installed.",
            icon_name="cpu",
        )
        form = form_layout()
        self.ffmpeg_edit = QtWidgets.QLineEdit()
        self.ffmpeg_edit.setPlaceholderText("Managed automatically")
        self.ffmpeg_edit.setAccessibleName("FFmpeg path")
        self.ffmpeg_edit.editingFinished.connect(self._refresh_ffmpeg_status)
        browse_btn = QtWidgets.QPushButton("Browse")
        browse_btn.clicked.connect(self._choose_ffmpeg)
        self.ffmpeg_status = label("", "Faint")
        form.addRow("FFmpeg path", with_hint(row_of(self.ffmpeg_edit, browse_btn, stretch=0), self.ffmpeg_status))

        self.location_edit = QtWidgets.QLineEdit()
        self.location_edit.setReadOnly(True)
        self.location_edit.setAccessibleName("Install location")
        self.location_edit.setToolTip("Models, FFmpeg and the engine are installed here. Any drive will do.")
        self.location_change_btn = QtWidgets.QPushButton("Change")
        self.location_change_btn.clicked.connect(lambda: self._relocate(change_location))
        self.location_reset_btn = QtWidgets.QPushButton("Use default")
        self.location_reset_btn.clicked.connect(lambda: self._relocate(reset_location))
        form.addRow(
            "Install location",
            row_of(self.location_edit, self.location_change_btn, self.location_reset_btn, stretch=0),
        )
        card.body.addLayout(form)
        card.body.addWidget(
            label(
                "Models take several gigabytes. Point this at another disk if the system drive is tight. The change "
                "applies at once, and the app offers to carry what is already downloaded across.",
                "Faint",
            )
        )
        self.storage_label = label("", "CardHint")
        open_data = IconButton("Open data folder", "folder")
        open_data.clicked.connect(lambda: reveal(store.data_dir()))
        manage = IconButton("Manage components", "download")
        manage.clicked.connect(lambda: self.navigate.emit("components"))
        card.body.addLayout(row_of(self.storage_label, open_data, manage, stretch=0))
        self.content.addWidget(card)

    def _build_updates_card(self) -> None:
        card = Card("Updates", "", icon_name="download")
        form = form_layout()
        self.check_updates_check = QtWidgets.QCheckBox("Check for a new version when the app starts")
        form.addRow("On startup", self.check_updates_check)
        self.prerelease_check = QtWidgets.QCheckBox("Include pre-releases")
        form.addRow("Channel", self.prerelease_check)
        card.body.addLayout(form)
        check_now = IconButton("Check for updates now", "refresh")
        check_now.clicked.connect(lambda: self.navigate.emit("about"))
        card.body.addLayout(row_of(check_now))
        self.content.addWidget(card)

    def _build_buttons(self) -> None:
        save_btn = IconButton("Save settings", "check", primary=True)
        save_btn.clicked.connect(self.save)
        reload_btn = QtWidgets.QPushButton("Undo changes")
        reload_btn.clicked.connect(self.reload)
        reset_btn = QtWidgets.QPushButton("Reset to defaults")
        reset_btn.setObjectName("Danger")
        reset_btn.clicked.connect(self.reset)
        for button in (save_btn, reload_btn, reset_btn):
            button.setMinimumHeight(36)
        self.saved_label = label("", "Faint")
        self.content.addWidget(boxed(row_of(save_btn, reload_btn, reset_btn, self.saved_label, stretch=3)))

    # -- translation ------------------------------------------------------

    @property
    def _preset(self) -> presets.Preset:
        return presets.get(self.preset_combo.currentData() or presets.OPENAI)

    def _on_preset_changed(self) -> None:
        """Another service: its own key, its own suggestions, its own address."""

        preset = self._preset
        self.preset_note.setText(preset.note)
        self.service_key.set_service(preset.key, "Paste an API key" if preset.needs_key else "Usually not needed")
        self.address_edit.setText("")
        self.address_edit.setPlaceholderText(preset.base_url or "https://example.com/v1")
        changeable = preset.is_local or preset.key == presets.CUSTOM
        self.address_edit.setVisible(changeable)
        self.address_label.setVisible(changeable)
        self._offer_models([name for name in (preset.model, preset.better_model) if name], preset.model)
        self._refresh_translation_status()

    def _offer_models(self, names: list[str], chosen: str) -> None:
        self.model_combo.clear()
        self.model_combo.addItems(names)
        self.model_combo.setEditText(chosen)
        line = self.model_combo.lineEdit()
        if line:
            line.setPlaceholderText("Load the list, or type a model name")

    def _start_task(self, task: Task, on_done) -> None:
        """Run one of the network checks, one at a time."""

        if self._task:
            return
        self._task = task
        for button in (self.models_btn, self.test_service_btn, self.test_deepl_btn, self.find_btn):
            button.setEnabled(False)
        self._tell("Asking...")
        self._on_task_done = on_done
        task.signals.done.connect(self._finish_task)
        task.signals.failed.connect(self._fail_task)
        task.start()

    def _tell(self, text: str) -> None:
        self.test_result.setText(text)
        self.test_result.setVisible(bool(text))

    def _release_task(self) -> None:
        self._task = None
        for button in (self.models_btn, self.test_service_btn, self.test_deepl_btn, self.find_btn):
            button.setEnabled(True)

    @QtCore.Slot(object)
    def _finish_task(self, result: object) -> None:
        self._release_task()
        self._on_task_done(result)

    @QtCore.Slot(str)
    def _fail_task(self, message: str) -> None:
        self._release_task()
        self._tell(f"It did not work: {message}")

    def _load_models(self) -> None:
        self.service_key.save()
        settings = self._read().translation
        if not settings.address:
            self._tell("Enter the address of the service first.")
            return
        task = Task(list_models, settings.address, settings.key_for(settings.preset))
        self._start_task(task, self._on_models)

    def _on_models(self, names: object) -> None:
        found = [str(name) for name in names]  # type: ignore[attr-defined]
        chosen = self.model_combo.currentText().strip()
        self._offer_models(found, chosen or (found[0] if found else ""))
        self._tell(f"{len(found)} model(s) offered. Pick one from the list." if found else "The service lists no models.")

    def _test(self, engine: str) -> None:
        for field in (self.service_key, self.deepl_key):
            field.save()
        self._start_task(Task(try_out, engine, self._read()), lambda text: self._tell(f"It works: {text}"))

    def _find_local(self) -> None:
        self._start_task(Task(presets.find_local_servers), self._on_local_servers)

    def _on_local_servers(self, servers: object) -> None:
        found = list(servers)  # type: ignore[call-overload]
        if not found:
            self._tell("Nothing found. Start Ollama, or the local server in LM Studio, and try again.")
            return
        server = found[0]
        preset = presets.for_url(server.base_url)
        self.preset_combo.setCurrentIndex(self.preset_combo.findData(preset.key))
        if preset.key == presets.CUSTOM:
            self.address_edit.setText(server.base_url)
        self._offer_models(list(server.models), server.models[0] if server.models else "")
        names = ", ".join(item.name for item in found)
        self._tell(f"Found {names}. Save the settings to use it.")

    def _refresh_translation_status(self) -> None:
        engines = available_engines(self._read())
        ready = [engine.name for engine in engines if engine.ready]
        self.translation_status.setText(
            "Ready: " + ", ".join(ready)
            if ready
            else "Nothing is set up yet. Install the AI translator on the Components page, or add a key below."
        )

    def _fill_local_models(self, chosen: str) -> None:
        installed = manager.translators()
        self.local_model_combo.clear()
        self.local_model_combo.addItem("Automatic: the best one installed", "")
        for item in installed:
            self.local_model_combo.addItem(item.name, item.key)
        self.local_model_combo.select(chosen)
        self.local_model_combo.setVisible(len(installed) > 1)
        self.local_model_label.setVisible(len(installed) > 1)

    # -- tools ------------------------------------------------------------

    def _relocate(self, action) -> None:
        if action(self):
            self.refresh_components()
            self.components_changed.emit()

    def _choose_ffmpeg(self) -> None:
        pattern = "ffmpeg (ffmpeg.exe ffmpeg);;All files (*)"
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Select the ffmpeg program", "", pattern)
        if path:
            self.ffmpeg_edit.setText(path)
            self._refresh_ffmpeg_status()

    def _refresh_ffmpeg_status(self) -> None:
        configured = self.ffmpeg_edit.text().strip()
        found = detect_ffmpeg(configured or None)
        if configured and found != configured:
            self.ffmpeg_status.setText("There is no program at that path" + (f"; using {found}" if found else "."))
        elif configured:
            self.ffmpeg_status.setText("Using the path above.")
        else:
            self.ffmpeg_status.setText(f"Using {found}" if found else "Not installed yet. The Components page has it.")

    def refresh_components(self) -> None:
        manager.refresh()
        self._fill_local_models(self.local_model_combo.currentData() or self.cfg.translation.local_model)
        self._refresh_ffmpeg_status()
        self._refresh_translation_status()
        forced = store.env_override()
        self.location_edit.setText(str(store.data_dir()))
        self.location_change_btn.setEnabled(forced is None)
        self.location_reset_btn.setEnabled(forced is None and store.is_custom_location())
        if forced:
            self.location_edit.setToolTip(f"Set by {store.ENV_DATA_DIR}.")
        self.storage_label.setText(location_summary())

    # -- form and file ----------------------------------------------------

    def _show(self, cfg: AppConfig) -> None:
        """Put settings on screen."""

        app, defaults, translation = cfg.app, cfg.defaults, cfg.translation
        self.theme_combo.blockSignals(True)
        self.theme_combo.select(app.theme)
        self.theme_combo.blockSignals(False)
        self.open_output_check.setChecked(app.open_output_when_done)
        self.check_updates_check.setChecked(app.check_updates_on_start)
        self.prerelease_check.setChecked(app.include_prereleases)
        self.prefer_gpu_check.setChecked(app.prefer_gpu)

        self._fill_local_models(translation.local_model)
        self.honorifics_check.setChecked(translation.keep_honorifics)
        self.preset_combo.blockSignals(True)
        self.preset_combo.select(translation.preset)
        self.preset_combo.blockSignals(False)
        self._on_preset_changed()
        self.address_edit.setText(translation.base_url)
        if translation.model:
            self.model_combo.setEditText(translation.model)

        self.ffmpeg_edit.setText(cfg.ffmpeg_path or "")
        self.format_combo.select(defaults.subtitle_format)
        self.line_spin.setValue(defaults.line_length)
        self.lines_spin.setValue(defaults.max_lines)
        self.vad_check.setChecked(defaults.vad)
        self.level_check.setChecked(defaults.level_audio)
        self.beam_spin.setValue(defaults.beam_size)
        self.best_of_spin.setValue(defaults.best_of or 0)
        self.patience_spin.setValue(defaults.patience or 0.0)
        self.length_penalty_spin.setValue(defaults.length_penalty or 0.0)
        self.threads_spin.setValue(defaults.threads or 0)
        self.compute_combo.select(defaults.compute_type)
        extra = (defaults.extra_asr_args or {}).items()
        self.extra_args_edit.setPlainText("\n".join(f"{key}={value}" for key, value in extra))
        self.refresh_components()

    def _read(self) -> AppConfig:
        """The settings on screen, on top of whatever this page does not show."""

        cfg = copy.deepcopy(self.cfg)
        cfg.app.theme = self.theme_combo.currentData()
        cfg.app.open_output_when_done = self.open_output_check.isChecked()
        cfg.app.check_updates_on_start = self.check_updates_check.isChecked()
        cfg.app.include_prereleases = self.prerelease_check.isChecked()
        cfg.app.prefer_gpu = self.prefer_gpu_check.isChecked()

        preset = self._preset
        address = self.address_edit.text().strip().rstrip("/")
        model = self.model_combo.currentText().strip()
        cfg.translation.preset = preset.key
        cfg.translation.base_url = "" if address == preset.base_url else address
        cfg.translation.model = "" if model == preset.model else model
        cfg.translation.local_model = self.local_model_combo.currentData() or ""
        cfg.translation.keep_honorifics = self.honorifics_check.isChecked()

        cfg.ffmpeg_path = self.ffmpeg_edit.text().strip() or None
        defaults = cfg.defaults
        defaults.subtitle_format = self.format_combo.currentData()
        defaults.line_length = self.line_spin.value()
        defaults.max_lines = self.lines_spin.value()
        defaults.vad = self.vad_check.isChecked()
        defaults.level_audio = self.level_check.isChecked()
        defaults.beam_size = self.beam_spin.value()
        defaults.best_of = self.best_of_spin.value() or None
        defaults.patience = self.patience_spin.value() or None
        defaults.length_penalty = self.length_penalty_spin.value() or None
        defaults.threads = self.threads_spin.value() or None
        defaults.compute_type = self.compute_combo.currentData()
        defaults.extra_asr_args = parse_extra_args(self.extra_args_edit.toPlainText())
        return cfg

    def _catch_up(self) -> None:
        """Read the file again. The Transcribe page may have saved another subtitle format since."""

        shown, self.cfg = self.cfg, load_app_state()
        if self.format_combo.currentData() == shown.defaults.subtitle_format:
            self.format_combo.select(self.cfg.defaults.subtitle_format)

    def showEvent(self, event: QtGui.QShowEvent) -> None:  # noqa: N802
        super().showEvent(event)
        self._catch_up()

    def save(self) -> None:
        for field in (self.service_key, self.deepl_key):
            field.save()
        # The Transcribe page keeps its own choices in the same file.
        self._catch_up()
        self.cfg = self._read()
        try:
            persist_app_state(self.cfg)
        except OSError as exc:
            QtWidgets.QMessageBox.critical(self, "The settings could not be saved", str(exc))
            return
        self.saved_label.setText("Saved")
        QtCore.QTimer.singleShot(2500, self.saved_label.clear)
        self._refresh_translation_status()
        self.settings_saved.emit()

    def reload(self) -> None:
        self.cfg = load_app_state()
        self._show(self.cfg)
        self.theme_changed.emit(self.cfg.app.theme)

    def reset(self) -> None:
        answer = QtWidgets.QMessageBox.question(
            self,
            "Reset settings?",
            "Every preference goes back to its default. Models, tools and API keys are kept.",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        fresh = AppConfig()
        fresh.app.setup_completed = True
        persist_app_state(fresh)
        self.reload()
        self.settings_reset.emit()
