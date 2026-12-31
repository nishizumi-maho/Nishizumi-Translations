"""Components page: one-click download and removal of models and tools."""
from __future__ import annotations

from collections.abc import Sequence

from PySide6 import QtCore, QtWidgets

from ... import hardware
from ...runtime import catalog, store
from ...runtime.catalog import CT2, GGML, Component
from ...runtime.manager import manager
from ...runtime.search import SUGGESTED_QUERIES
from ..common import Banner, Card, Collapsible, IconButton, ScrollPage, StatusChip, hline, label, reveal, row_of
from ..storage import change_location
from ..workers import ComponentInstallWorker, ModelSearchWorker


class ComponentRow(QtWidgets.QFrame):
    """One installable item: description, size, status and action buttons."""

    changed = QtCore.Signal()
    install_started = QtCore.Signal()
    #: The key of something that was not there before.
    installed = QtCore.Signal(str)

    def __init__(self, component: Component, extra: str = "", parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("Inset")
        self.component = component
        self._extra = extra
        self._worker: ComponentInstallWorker | None = None
        #: A question about this row is on the screen, so it must not go away.
        self.is_asking = False

        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(15, 13, 15, 13)
        outer.setSpacing(9)
        top = QtWidgets.QHBoxLayout()
        top.setSpacing(11)

        text_box = QtWidgets.QVBoxLayout()
        text_box.setSpacing(5)
        title_row = QtWidgets.QHBoxLayout()
        title_row.setSpacing(7)
        title = label(component.name, "CardTitle")
        title.setWordWrap(False)
        title_row.addWidget(title, 0)
        self.status_chip = StatusChip("Not installed", "neutral")
        title_row.addWidget(self.status_chip, 0)
        for text, tone in self._trait_chips():
            title_row.addWidget(StatusChip(text, tone), 0)
        title_row.addStretch(1)
        text_box.addLayout(title_row)
        text_box.addWidget(label(component.summary, "CardHint"))
        if component.notes:
            text_box.addWidget(label(component.notes, "Faint"))
        self.size_label = label("", "Faint")
        text_box.addWidget(self.size_label)
        top.addLayout(text_box, 1)

        buttons = QtWidgets.QVBoxLayout()
        buttons.setSpacing(6)
        buttons.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop)
        self.install_btn = self._button("Install", "Primary", self.start_install)
        self.cancel_btn = self._button("Cancel", "", self.cancel)
        self.discard_btn = self._button("Discard", "", self._discard)
        self.remove_btn = self._button("Remove", "Danger", self._remove)
        for button in (self.install_btn, self.cancel_btn, self.discard_btn, self.remove_btn):
            buttons.addWidget(button)
        top.addLayout(buttons, 0)
        outer.addLayout(top)

        self.progress = QtWidgets.QProgressBar()
        self.progress.setObjectName("Slim")
        self.progress.setTextVisible(False)
        outer.addWidget(self.progress)
        self.detail_label = label("", "Faint")
        outer.addWidget(self.detail_label)
        self.refresh()

    # -- presentation -----------------------------------------------------

    def _button(self, text: str, role: str, action) -> QtWidgets.QPushButton:
        button = QtWidgets.QPushButton(text)
        if role:
            button.setObjectName(role)
        button.setMinimumWidth(112)
        button.setAccessibleName(f"{text} {self.component.name}")
        button.clicked.connect(action)
        return button

    def _trait_chips(self) -> list[tuple[str, str]]:
        item = self.component
        chips = []
        if item.required:
            chips.append(("Required", "warning"))
        elif item.key in recommended_keys():
            chips.append(("Recommended", "accent"))
        chips += [(text, "neutral") for text in (item.quality, item.speed) if text]
        return chips

    @property
    def is_busy(self) -> bool:
        return self._worker is not None

    def refresh(self) -> None:
        if self.is_busy:
            return
        status = manager.status(self.component.key)
        installed = bool(status and status.installed)
        damaged = bool(status and status.damaged)
        partial = status.partial if status else 0
        outdated = bool(status and status.outdated)
        size = store.human_size(self.component.size) if self.component.size else ""

        if status and installed:
            self.status_chip.set_status("Update available" if outdated else "Installed", "accent" if outdated else "success")
            details = [f"{store.human_size(status.size)} on disk", status.version]
        elif damaged:
            self.status_chip.set_status("Damaged", "danger")
            details = ["Files are missing or cut short. Installing again repairs it."]
        elif partial:
            self.status_chip.set_status("Paused", "warning")
            details = [f"{store.human_size(partial)} of {size} downloaded. Continue any time."]
        else:
            self.status_chip.set_status("Not installed", "neutral")
            details = [f"{size} to download" if size else "", self._extra]
        if self.component.license:
            details.append(f"Licence: {self.component.license}")
        self.size_label.setText(" · ".join(text for text in details if text))

        self.install_btn.setText("Update" if outdated else "Repair" if damaged else "Continue" if partial else "Install")
        self.install_btn.setVisible((not installed or outdated) and not self.component.retired)
        self.remove_btn.setVisible(installed or damaged)
        self.discard_btn.setVisible(bool(partial))
        self.cancel_btn.setVisible(False)
        self.progress.setVisible(False)
        self.detail_label.setVisible(False)

    def set_locked(self, locked: bool) -> None:
        """Disable the buttons while another component is installing."""

        if not self.is_busy:
            for button in (self.install_btn, self.remove_btn, self.discard_btn):
                button.setEnabled(not locked)

    # -- actions ----------------------------------------------------------

    def start_install(self) -> None:
        if self.is_busy:
            return
        worker = ComponentInstallWorker(self.component.key, component=self.component)
        self._worker = worker
        signals = worker.signals
        signals.progress.connect(self._on_progress)
        signals.stage.connect(self._on_stage)
        signals.detail.connect(self._on_detail)
        before = manager.status(self.component.key)
        new = before is None or not (before.installed or before.damaged)
        signals.done.connect(lambda _key: self._finish(new))
        signals.cancelled.connect(lambda: self._finish())
        signals.failed.connect(self._on_failed)

        self._stage = ""
        self.status_chip.set_status("Installing", "accent")
        for button in (self.install_btn, self.remove_btn, self.discard_btn):
            button.setVisible(False)
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setVisible(True)
        self.progress.setRange(0, 0)
        self.progress.setVisible(True)
        self.detail_label.setText("Starting download...")
        self.detail_label.setVisible(True)
        self.install_started.emit()
        worker.start()

    def cancel(self) -> None:
        if self._worker:
            self._worker.cancel()
            self.detail_label.setText("Stopping. What has arrived is kept.")
            self.cancel_btn.setEnabled(False)

    def _discard(self) -> None:
        try:
            manager.discard_partial(self.component.key)
        except OSError as exc:
            QtWidgets.QMessageBox.critical(self.window(), "Could not delete it", str(exc))
        self.refresh()
        self.changed.emit()

    def _remove(self) -> None:
        # The window as parent, not this row: search results that arrive in the
        # meantime rebuild the list, and would take the open question with them.
        self.is_asking = True
        answer = QtWidgets.QMessageBox.question(
            self.window(),
            f"Remove {self.component.name}?",
            f"This deletes the downloaded files from\n{manager.install_path(self.component)}\n\n"
            + ("It is no longer offered for download." if self.component.retired else "You can install it again at any time."),
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        self.is_asking = False
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            manager.uninstall(self.component.key)
        except OSError as exc:
            QtWidgets.QMessageBox.critical(self.window(), "Could not remove it", str(exc))
        self.refresh()
        self.changed.emit()

    # -- worker callbacks -------------------------------------------------

    @QtCore.Slot(int)
    def _on_progress(self, percent: int) -> None:
        self.progress.setRange(0, 0 if percent < 0 else 100)
        if percent >= 0:
            self.progress.setValue(percent)

    @QtCore.Slot(str)
    def _on_stage(self, name: str) -> None:
        self._stage = "" if name == self.component.name else f"{name} first · "

    @QtCore.Slot(str)
    def _on_detail(self, detail: str) -> None:
        self.detail_label.setText(self._stage + detail)

    def _finish(self, new: bool = False) -> None:
        self._worker = None
        self.refresh()
        if new:
            self.installed.emit(self.component.key)
        self.changed.emit()

    @QtCore.Slot(str)
    def _on_failed(self, message: str) -> None:
        self._finish()
        QtWidgets.QMessageBox.critical(self.window(), f"Could not install {self.component.name}", message)


def recommended_keys() -> set[str]:
    """What this machine should have, judged by its graphics card."""

    engine = catalog.engine_component()
    keys = {catalog.ffmpeg_component().key, catalog.recommended_model_key(), catalog.recommended_translation_key()}
    if engine and hardware.best_gpu():
        keys.add(engine.key)
    return keys


class ComponentsPage(ScrollPage):
    """Everything the app can fetch on the user's behalf, in one place."""

    components_changed = QtCore.Signal()
    #: The key of something that was not there before.
    component_installed = QtCore.Signal(str)

    def __init__(self, parent: QtWidgets.QWidget | None = None):
        super().__init__(
            "Components",
            "Models and tools download straight into the app. Nothing to install by hand.",
            parent,
        )
        self._rows: list[ComponentRow] = []
        self._search_rows: list[ComponentRow] = []
        self._own_rows: list[ComponentRow] = []
        self._search: ModelSearchWorker | None = None

        for text, icon_name, action in (
            ("Open folder", "folder", lambda: reveal(store.data_dir())),
            ("Change location", "sliders", self._change_location),
            ("Refresh", "refresh", self._on_row_changed),
        ):
            button = IconButton(text, icon_name)
            button.clicked.connect(lambda _checked=False, run=action: run())
            self.header.add_action(button)

        self.summary_banner = Banner("", "accent")
        self.content.addWidget(self.summary_banner)
        self._build_sections()
        self.content.addStretch(1)
        self.refresh()

    # -- construction -----------------------------------------------------

    def _build_sections(self) -> None:
        engine = catalog.engine_component()
        gpu = hardware.best_gpu()
        self._add_card(
            "Tools",
            f"Found in this computer: {hardware.summary()}.",
            "cpu",
            [catalog.ffmpeg_component(), *([engine] if engine else [])],
        )

        preferred = catalog.preferred_engine()
        hints = {
            GGML: "Run on any graphics card through the engine above, or on the processor.",
            CT2: "Run on faster-whisper: quick on a processor, and on NVIDIA cards with the CUDA libraries.",
        }
        card = self._add_card(
            "Speech models", hints[preferred] + " One is enough.", "waveform", catalog.models(preferred)
        )
        other = CT2 if preferred == GGML else GGML
        if other == CT2 or engine:
            more = Collapsible("The same models for the other engine")
            more.body.addWidget(label(hints[other], "CardHint"))
            self._add_rows(more.body, catalog.models(other))
            card.body.addWidget(more)

        self._build_search_card()
        self._own_card = Card(
            "Added by you",
            "Models from the search, and ones from earlier versions that are no longer offered but keep working.",
            icon_name="check",
        )
        self._own_box = QtWidgets.QVBoxLayout()
        self._own_box.setSpacing(10)
        self._own_card.body.addLayout(self._own_box)
        self.content.addWidget(self._own_card)

        if engine:
            self._add_card(
                "Subtitle translation",
                "Translates on this computer, free of charge, without sending anything anywhere. "
                "DeepL and AI services can be set up in Settings instead.",
                "external",
                catalog.translation_models(),
            )
        cuda = catalog.cuda_component()
        if cuda and (manager.is_installed(cuda.key) or (gpu and gpu.vendor == "nvidia")):
            self._add_card("NVIDIA", "Only for the faster-whisper models.", "spark", [cuda])

    def _add_card(self, title: str, hint: str, icon_name: str, items: Sequence[Component]) -> Card:
        card = Card(title, hint, icon_name=icon_name)
        self._add_rows(card.body, items)
        self.content.addWidget(card)
        return card

    def _add_rows(self, layout: QtWidgets.QVBoxLayout, items: Sequence[Component]) -> None:
        for index, item in enumerate(items):
            if index:
                layout.addWidget(hline())
            layout.addWidget(self._new_row(item))

    def _new_row(self, item: Component, extra: str = "") -> ComponentRow:
        row = ComponentRow(item, extra)
        row.changed.connect(self._on_row_changed)
        row.installed.connect(self.component_installed)
        row.install_started.connect(self._on_install_started)
        row.set_locked(any(other.is_busy for other in self._rows))
        self._rows.append(row)
        return row

    def _drop_rows(self, rows: list[ComponentRow]) -> list[ComponentRow]:
        """Take rows off the page, except one that is still downloading or waiting for an answer."""

        kept = [row for row in rows if row.is_busy or row.is_asking]
        for row in rows:
            if row not in kept:
                self._rows.remove(row)
                row.setParent(None)
                row.deleteLater()
        return kept

    # -- search -----------------------------------------------------------

    def _build_search_card(self) -> None:
        card = Card(
            "Find another model",
            "Search Hugging Face for Whisper models in ggml or CTranslate2 format, including ones "
            "published after this app was built.",
            icon_name="download",
        )
        self.search_edit = QtWidgets.QLineEdit()
        self.search_edit.setPlaceholderText("Words to look for, or paste an owner/model address")
        self.search_edit.setAccessibleName("Search for models")
        self.search_edit.returnPressed.connect(self._run_search)
        self.search_btn = IconButton("Search", "search", primary=True)
        self.search_btn.clicked.connect(self._run_search)
        card.body.addLayout(row_of(self.search_edit, self.search_btn, stretch=0))

        chips = [label("Try:", "Faint")]
        for term in SUGGESTED_QUERIES[catalog.preferred_engine()]:
            chip = QtWidgets.QPushButton(term)
            chip.setObjectName("Ghost")
            chip.clicked.connect(lambda _checked=False, value=term: self._search_for(value))
            chips.append(chip)
        card.body.addLayout(row_of(*chips))

        self.search_status = label("", "Faint")
        self.search_status.setVisible(False)
        card.body.addWidget(self.search_status)
        self.search_results_box = QtWidgets.QVBoxLayout()
        self.search_results_box.setSpacing(10)
        card.body.addLayout(self.search_results_box)
        self.content.addWidget(card)

    def _search_for(self, term: str) -> None:
        self.search_edit.setText(term)
        self._run_search()

    def _run_search(self) -> None:
        if self._search:
            return
        self._search_rows = self._drop_rows(self._search_rows)
        self._refresh_own()
        self.search_status.setVisible(True)
        self.search_status.setText("Searching Hugging Face...")
        self.search_btn.setEnabled(False)
        self._search = ModelSearchWorker(self.search_edit.text().strip() or "whisper japanese")
        self._search.signals.done.connect(self._on_search_results)
        self._search.signals.failed.connect(self._on_search_failed)
        self._search.start()

    @QtCore.Slot(object)
    def _on_search_results(self, results: list) -> None:
        self._search = None
        self.search_btn.setEnabled(True)
        if not results:
            self.search_status.setText(
                "Nothing this app can run was found. Usable models usually have 'ggml', 'ct2' or "
                "'faster-whisper' in the name."
            )
            return
        self.search_status.setText(f"{len(results)} usable model(s). They install like any other component.")
        shown = {row.component.key for row in self._search_rows}
        for result in results:
            component = catalog.custom_model(
                result.repo_id, approx_size=result.size, name=result.repo_id, engine=result.engine
            )
            if component.key in shown:  # still downloading from the search before
                continue
            facts = [f"For {component.engine_label}", f"{result.downloads:,} downloads"]
            facts += [f"licence: {result.license}"] if result.license else []
            row = self._new_row(component, " · ".join(facts))
            self.search_results_box.addWidget(row)
            self._search_rows.append(row)
        self._refresh_own()

    @QtCore.Slot(str)
    def _on_search_failed(self, message: str) -> None:
        self._search = None
        self.search_btn.setEnabled(True)
        self.search_status.setText(f"The search did not work: {message}")

    # -- keeping it current -----------------------------------------------

    def _refresh_own(self) -> None:
        self._own_rows = self._drop_rows(self._own_rows)
        # A search result on screen already has its own Remove button.
        shown = {row.component.key for row in (*self._search_rows, *self._own_rows)}
        items = [*manager.custom_components(), *catalog.retired_models()]
        items += [item for item in catalog.translation_models(include_retired=True) if item.retired]
        for item in items:
            status = manager.status(item.key)
            if item.key not in shown and status and (status.installed or status.damaged or status.partial):
                row = self._new_row(item)
                self._own_box.addWidget(row)
                self._own_rows.append(row)
        self._own_card.setVisible(bool(self._own_rows))

    def _on_install_started(self) -> None:
        for row in self._rows:
            row.set_locked(True)

    def _on_row_changed(self) -> None:
        self.refresh()
        self.components_changed.emit()

    def _change_location(self) -> None:
        if change_location(self):
            self.refresh()
            self.components_changed.emit()

    def refresh(self) -> None:
        manager.refresh()
        self._refresh_own()
        busy = any(row.is_busy for row in self._rows)
        for row in self._rows:
            row.refresh()
            row.set_locked(busy)
        self._update_summary()

    def _update_summary(self) -> None:
        missing = manager.missing_required()
        if missing:
            names = ", ".join(item.name for item in missing)
            self.summary_banner.set_message(
                store.unreachable() or f"Still needed: {names}. Install it below and the app is ready to go.", "warning"
            )
            return
        used, free = store.human_size(manager.total_size()), store.human_size(store.free_space())
        count = len(manager.usable_models())
        self.summary_banner.set_message(
            f"Ready to transcribe · {count} speech model{'s' if count != 1 else ''} · "
            f"{used} used, {free} free in {store.data_dir()}",
            "success",
        )
