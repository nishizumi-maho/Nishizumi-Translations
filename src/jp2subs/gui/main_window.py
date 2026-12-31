"""Application shell: sidebar navigation around a stack of pages."""
from __future__ import annotations

from PySide6 import QtCore, QtGui, QtWidgets

from .. import branding
from ..runtime import store
from ..runtime.manager import manager
from . import icons, theme
from .common import StatusChip, label, retheme_tree
from .pages.about import AboutPage
from .pages.components import ComponentsPage
from .pages.finalize import FinalizePage
from .pages.settings import SettingsPage
from .pages.transcribe import TranscribePage
from .setup_dialog import SetupDialog
from .state import load_app_state, persist_app_state
from .workers import cancel_all

NAV_ITEMS = (
    ("transcribe", "Transcribe", "waveform"),
    ("finalize", "Finalize", "film"),
    ("components", "Components", "download"),
    ("settings", "Settings", "sliders"),
    ("about", "About", "info"),
)


class NavButton(QtWidgets.QPushButton):
    """Sidebar entry whose icon tracks both the palette and the checked state."""

    def __init__(self, key: str, text: str, icon_name: str, parent: QtWidgets.QWidget | None = None):
        super().__init__(text, parent)
        self.key = key
        self._icon_name = icon_name
        self.setObjectName("NavItem")
        self.setCheckable(True)
        self.setCursor(QtCore.Qt.PointingHandCursor)
        self.setIconSize(QtCore.QSize(18, 18))
        self.toggled.connect(lambda _checked: self.retheme())
        self.retheme()

    def retheme(self) -> None:
        colors = theme.active_palette()
        color = colors.accent_fg if self.isChecked() else colors.text_muted
        self.setIcon(icons.icon(self._icon_name, 18, color))


class MainWindow(QtWidgets.QMainWindow):
    """The single window the app runs in."""

    def __init__(self) -> None:
        super().__init__()
        self._drive_missing = False
        self.cfg = load_app_state()

        self.setWindowTitle(branding.window_title())
        self.setWindowIcon(QtGui.QIcon(icons.app_logo(64)))
        self.resize(1180, 800)
        self.setMinimumSize(940, 640)

        self._nav_buttons: dict[str, NavButton] = {}
        self._checked_startup_updates = False

        self._build_ui()
        self._wire_pages()
        self._refresh_readiness()

        # Otherwise the first menu entry starts out framed as if tabbed to.
        self.stack.setFocus()

        self._theme = self.cfg.app.theme
        QtGui.QGuiApplication.styleHints().colorSchemeChanged.connect(self._on_system_theme_changed)

    # -- construction -----------------------------------------------------

    def _build_ui(self) -> None:
        canvas = QtWidgets.QWidget()
        canvas.setObjectName("Canvas")
        layout = QtWidgets.QHBoxLayout(canvas)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        layout.addWidget(self._build_sidebar(), 0)

        self.stack = QtWidgets.QStackedWidget()
        self.transcribe_page = TranscribePage()
        self.finalize_page = FinalizePage()
        self.components_page = ComponentsPage()
        self.settings_page = SettingsPage()
        self.about_page = AboutPage()

        self._pages = {
            "transcribe": self.transcribe_page,
            "finalize": self.finalize_page,
            "components": self.components_page,
            "settings": self.settings_page,
            "about": self.about_page,
        }
        for page in self._pages.values():
            self.stack.addWidget(page)

        layout.addWidget(self.stack, 1)
        self.setCentralWidget(canvas)

        status = QtWidgets.QStatusBar()
        status.setSizeGripEnabled(True)
        self.setStatusBar(status)

        self.go_to("transcribe")

    def _build_sidebar(self) -> QtWidgets.QFrame:
        sidebar = QtWidgets.QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(224)

        layout = QtWidgets.QVBoxLayout(sidebar)
        layout.setContentsMargins(16, 20, 16, 16)
        layout.setSpacing(6)

        brand = QtWidgets.QHBoxLayout()
        brand.setSpacing(11)
        self._brand_logo = QtWidgets.QLabel()
        self._brand_logo.setPixmap(icons.app_logo(36))
        self._brand_logo.setFixedSize(36, 36)
        brand.addWidget(self._brand_logo, 0)

        brand_text = QtWidgets.QVBoxLayout()
        brand_text.setSpacing(0)
        name = label("Nishizumi", "BrandName")
        name.setWordWrap(False)
        brand_text.addWidget(name)
        version = label(f"Translations · {branding.VERSION}", "BrandVersion")
        version.setWordWrap(False)
        brand_text.addWidget(version)
        brand.addLayout(brand_text, 1)
        layout.addLayout(brand)
        layout.addSpacing(18)

        for key, text, icon_name in NAV_ITEMS:
            button = NavButton(key, text, icon_name)
            button.clicked.connect(lambda _checked=False, target=key: self.go_to(target))
            layout.addWidget(button)
            self._nav_buttons[key] = button

        layout.addStretch(1)

        self.readiness_chip = StatusChip("Checking...", "neutral")
        layout.addWidget(self.readiness_chip)
        self.storage_label = label("", "Faint")
        layout.addWidget(self.storage_label)

        return sidebar

    def _wire_pages(self) -> None:
        self.transcribe_page.navigate.connect(self.go_to)
        self.transcribe_page.finalize_requested.connect(self._on_finalize_requested)
        self.transcribe_page.model_chosen.connect(self._refresh_readiness)
        self.transcribe_page.model_chosen.connect(self.components_page.refresh)
        self.finalize_page.navigate.connect(self.go_to)
        self.settings_page.navigate.connect(self.go_to)

        self.components_page.components_changed.connect(self._on_components_changed)
        self.components_page.component_installed.connect(self.transcribe_page.adopt)
        self.settings_page.theme_changed.connect(self.apply_theme)
        self.settings_page.settings_saved.connect(self._on_settings_saved)
        self.settings_page.settings_reset.connect(self.transcribe_page.reload_config)
        self.settings_page.settings_reset.connect(self._on_settings_saved)
        self.settings_page.components_changed.connect(self._on_components_changed)
        self.settings_page.components_changed.connect(self.components_page.refresh)
        self.about_page.update_available.connect(self._on_update_available)

    # -- navigation -------------------------------------------------------

    def go_to(self, key: str) -> None:
        page = self._pages.get(key)
        if not page:
            return
        self.stack.setCurrentWidget(page)
        for nav_key, button in self._nav_buttons.items():
            button.setChecked(nav_key == key)

    # -- state ------------------------------------------------------------

    def _on_components_changed(self) -> None:
        self.transcribe_page.refresh_components()
        self.finalize_page.refresh_components()
        self.settings_page.refresh_components()
        self.about_page.refresh_components()
        self._refresh_readiness()

    @QtCore.Slot(str, list)
    def _on_finalize_requested(self, video: str, subtitles: list) -> None:
        self.finalize_page.set_files(video, subtitles)
        self.go_to("finalize")

    def _on_settings_saved(self) -> None:
        self.cfg = load_app_state()
        self.transcribe_page.settings_changed()
        self._on_components_changed()  # the path of FFmpeg is a setting too

    @QtCore.Slot(object)
    def _on_update_available(self, release: object) -> None:
        """A background check found a newer release; point the user at About."""

        version = getattr(release, "version", "")
        self._nav_buttons["about"].setText("About  •")
        self._nav_buttons["about"].setToolTip(f"Version {version} is available")
        self.statusBar().showMessage(
            f"Version {version} is available. Open About to install it.", 15000
        )

    def changeEvent(self, event: QtCore.QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QtCore.QEvent.Type.ActivationChange and self.isActiveWindow() and self._drive_missing:
            if not store.unreachable():  # it has been plugged in since
                self.components_page.refresh()
                self._on_components_changed()

    def _refresh_readiness(self) -> None:
        manager.refresh()
        self._drive_missing = bool(store.unreachable())
        if manager.is_ready():
            self.readiness_chip.set_status("Ready", "success")
            self.statusBar().showMessage("Ready. Drop a file on the Transcribe page to start.")
        else:
            missing = ", ".join(item.name for item in manager.missing_required())
            self.readiness_chip.set_status("Drive missing" if store.unreachable() else "Setup needed", "warning")
            self.statusBar().showMessage(store.unreachable() or f"Still to install: {missing}")

        total = manager.total_size()
        self.storage_label.setText(
            f"{store.human_size(total)} installed" if total else "No components installed yet"
        )

    def apply_theme(self, name: str) -> None:
        """Switch palettes live, then repaint everything that draws itself."""

        app = QtWidgets.QApplication.instance()
        if not isinstance(app, QtWidgets.QApplication):
            return
        self._theme = name
        theme.apply_app_theme(app, name)
        retheme_tree(self)
        self._brand_logo.setPixmap(icons.app_logo(36))
        self.setWindowIcon(QtGui.QIcon(icons.app_logo(64)))

    def _on_system_theme_changed(self) -> None:
        if self._theme == "system":
            self.apply_theme("system")

    # -- lifecycle --------------------------------------------------------

    def show_notices(self, notices: list[str]) -> None:
        """Tell the user about settings that were repaired or replaced."""

        if notices:
            QtWidgets.QMessageBox.information(self, branding.APP_NAME, "\n\n".join(notices))

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:  # noqa: N802
        """Never close on a running job without asking, and never leave one behind."""

        if self.transcribe_page.is_running or self.finalize_page.is_running:
            answer = QtWidgets.QMessageBox.question(
                self,
                "A file is still being processed",
                "Closing the app stops it. Close anyway?",
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No,
            )
            if answer != QtWidgets.QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        cancel_all()
        super().closeEvent(event)

    def run_first_run_checks(self) -> None:
        """Offer the setup dialog, then check for updates if the user wants that."""

        if not manager.is_ready() and not self.cfg.app.setup_completed and not store.unreachable():
            dialog = SetupDialog(self)
            dialog.exec()
            self.cfg = load_app_state()
            self.cfg.app.setup_completed = True
            persist_app_state(self.cfg)
            for key in dialog.installed:
                self.transcribe_page.adopt(key)
            self._on_components_changed()
            self.components_page.refresh()

        if not manager.is_ready():
            self.go_to("components")

        if self.cfg.app.check_updates_on_start and not self._checked_startup_updates:
            self._checked_startup_updates = True
            QtCore.QTimer.singleShot(1200, lambda: self.about_page.check_for_updates(silent=True))
