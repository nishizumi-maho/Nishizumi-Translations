"""Reusable building blocks shared by every page."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets

from .. import audio, keystore
from ..runtime.store import human_size
from . import icons, theme


def hline() -> QtWidgets.QFrame:
    line = QtWidgets.QFrame()
    line.setObjectName("Divider")
    line.setFrameShape(QtWidgets.QFrame.HLine)
    line.setFixedHeight(1)
    return line


def label(text: str, role: str = "") -> QtWidgets.QLabel:
    widget = QtWidgets.QLabel(text)
    if role:
        widget.setObjectName(role)
    widget.setWordWrap(True)
    return widget


def retheme_tree(root: QtWidgets.QWidget) -> None:
    """Re-render anything that painted itself with the previous palette.

    The stylesheet handles most of the app, but widgets that rasterise icons or
    build inline styles need a nudge after the palette changes.
    """

    for widget in [root, *root.findChildren(QtWidgets.QWidget)]:
        hook = getattr(widget, "retheme", None)
        if callable(hook):
            hook()


def form_layout() -> QtWidgets.QFormLayout:
    """The label-and-field layout every card uses."""

    form = QtWidgets.QFormLayout()
    form.setSpacing(11)
    form.setLabelAlignment(QtCore.Qt.AlignLeft)
    form.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
    return form


def row_of(*widgets: QtWidgets.QWidget, stretch: int = -1) -> QtWidgets.QHBoxLayout:
    """Widgets side by side. The one at *stretch* takes the free space, or the gap after the last."""

    row = QtWidgets.QHBoxLayout()
    row.setSpacing(8)
    for index, widget in enumerate(widgets):
        row.addWidget(widget, 1 if index == stretch else 0)
    if stretch < 0:
        row.addStretch(1)
    return row


def boxed(layout: QtWidgets.QLayout) -> QtWidgets.QWidget:
    """A layout as a widget, without the margins Qt would add around it."""

    layout.setContentsMargins(0, 0, 0, 0)
    holder = QtWidgets.QWidget()
    holder.setLayout(layout)
    return holder


def with_hint(field: QtWidgets.QWidget | QtWidgets.QLayout, hint: QtWidgets.QLabel) -> QtWidgets.QVBoxLayout:
    """A field with its explanation right below it."""

    column = QtWidgets.QVBoxLayout()
    column.setSpacing(5)
    if isinstance(field, QtWidgets.QLayout):
        column.addLayout(field)
    else:
        column.addWidget(field)
    column.addWidget(hint)
    return column


# -- inputs ----------------------------------------------------------------


class WheelGuard(QtCore.QObject):
    """Makes the mouse behave on long pages.

    The wheel no longer changes a field it only passes over, which is how a beam
    size turns into 12 unnoticed; a field reacts once it has been clicked. And a
    click does not leave the keyboard's focus frame around a button.
    """

    _FIELDS = (QtWidgets.QComboBox, QtWidgets.QAbstractSpinBox)

    def eventFilter(self, watched: QtCore.QObject, event: QtCore.QEvent) -> bool:  # noqa: N802
        if isinstance(watched, self._FIELDS):
            if event.type() == QtCore.QEvent.Type.Polish:
                watched.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
            elif event.type() == QtCore.QEvent.Type.Wheel and not watched.hasFocus():
                event.ignore()  # lets the page behind it scroll
                return True
        elif isinstance(watched, QtWidgets.QAbstractButton) and event.type() == QtCore.QEvent.Type.Polish:
            watched.setFocusPolicy(QtCore.Qt.FocusPolicy.TabFocus)
        return False


def _chevron(painter: QtGui.QPainter, center: QtCore.QPointF, size: float, *, up: bool, enabled: bool) -> None:
    colors = theme.active_palette()
    pen = QtGui.QPen(QtGui.QColor(colors.text_muted if enabled else colors.border_strong), 1.6)
    pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    tip = -size / 2 if up else size / 2
    painter.drawPolyline(
        [
            center + QtCore.QPointF(-size, -tip),
            center + QtCore.QPointF(0, tip),
            center + QtCore.QPointF(size, -tip),
        ]
    )


class ComboBox(QtWidgets.QComboBox):
    """Combo box with an arrow that fits the rounded field."""

    def __init__(self, parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        self.setMaxVisibleItems(16)
        # Long names must not decide how wide the page gets.
        self.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(12)

    def select(self, data: object) -> bool:
        """Pick the entry holding *data*. False when there is none."""

        index = self.findData(data)
        if index >= 0:
            self.setCurrentIndex(index)
        return index >= 0

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # noqa: N802
        super().paintEvent(event)
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        _chevron(painter, QtCore.QPointF(self.width() - 16, self.height() / 2), 4, up=False, enabled=self.isEnabled())


def _paint_steppers(field: QtWidgets.QAbstractSpinBox) -> None:
    painter = QtGui.QPainter(field)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    x, middle = field.width() - 13, field.height() / 2
    _chevron(painter, QtCore.QPointF(x, middle - 5.5), 3, up=True, enabled=field.isEnabled())
    _chevron(painter, QtCore.QPointF(x, middle + 5.5), 3, up=False, enabled=field.isEnabled())


class SpinBox(QtWidgets.QSpinBox):
    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # noqa: N802
        super().paintEvent(event)
        _paint_steppers(self)


class DoubleSpinBox(QtWidgets.QDoubleSpinBox):
    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # noqa: N802
        super().paintEvent(event)
        _paint_steppers(self)


class KeyField(QtWidgets.QWidget):
    """Entry for an API key. A saved key is never shown again, only replaced or removed."""

    changed = QtCore.Signal()

    def __init__(self, service: str = "", placeholder: str = "", parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        self._service = service
        self._placeholder = placeholder
        self.edit = QtWidgets.QLineEdit()
        self.edit.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.edit.setAccessibleName("API key")
        self.edit.editingFinished.connect(self.save)
        self.remove_btn = QtWidgets.QPushButton("Remove key")
        self.remove_btn.clicked.connect(self._remove)
        layout = row_of(self.edit, self.remove_btn, stretch=0)
        layout.setContentsMargins(0, 0, 0, 0)
        self.setLayout(layout)
        self.refresh()

    def set_service(self, service: str, placeholder: str) -> None:
        """Show another service's key. Whatever was typed for the last one is saved first."""

        self.save()
        self._service, self._placeholder = service, placeholder
        self.refresh()

    def refresh(self) -> None:
        fixed = keystore.is_from_environment(self._service)
        saved = bool(keystore.get(self._service))
        self.edit.setEnabled(not fixed)
        self.remove_btn.setVisible(saved and not fixed)
        if fixed:
            self.edit.setPlaceholderText(f"Taken from {keystore.ENVIRONMENT[self._service]}")
        elif saved:
            self.edit.setPlaceholderText("A key is saved. Paste another one to replace it.")
        else:
            self.edit.setPlaceholderText(self._placeholder)

    def save(self) -> None:
        text = self.edit.text().strip()
        if not text or not self._service:
            return
        self.edit.clear()
        try:
            keystore.put(self._service, text)
        except OSError as exc:
            QtWidgets.QMessageBox.critical(self, "The key could not be saved", str(exc))
            return
        self.refresh()
        self.changed.emit()

    def _remove(self) -> None:
        keystore.put(self._service, None)
        self.refresh()
        self.changed.emit()


# -- buttons and panels ----------------------------------------------------


class IconButton(QtWidgets.QPushButton):
    """Push button whose icon follows the active palette."""

    def __init__(
        self,
        text: str,
        icon_name: str,
        *,
        role: str = "text_muted",
        primary: bool = False,
        parent: QtWidgets.QWidget | None = None,
    ):
        super().__init__(text, parent)
        self._icon_name = icon_name
        self._role = role
        if primary:
            self.setObjectName("Primary")
        self.retheme()

    def retheme(self) -> None:
        color = "#ffffff" if self.objectName() == "Primary" else getattr(
            theme.active_palette(), self._role, theme.active_palette().text_muted
        )
        icon = icons.icon(self._icon_name, 15, color)
        faint = icons.pixmap(self._icon_name, 15, theme.active_palette().text_faint)
        icon.addPixmap(faint, QtGui.QIcon.Mode.Disabled)
        self.setIcon(icon)


class Card(QtWidgets.QFrame):
    """A titled panel. ``body`` is the layout callers add their content to."""

    def __init__(
        self,
        title: str = "",
        hint: str = "",
        *,
        icon_name: str = "",
        parent: QtWidgets.QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("Card")

        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 18)
        outer.setSpacing(12)

        self.header = QtWidgets.QHBoxLayout()
        self.header.setSpacing(10)

        self._icon_name = icon_name
        self._mark: QtWidgets.QLabel | None = None

        if title:
            if icon_name:
                mark = QtWidgets.QLabel()
                mark.setPixmap(icons.pixmap(icon_name, 18, theme.active_palette().accent))
                mark.setFixedWidth(20)
                self._mark = mark
                self.header.addWidget(mark, 0, QtCore.Qt.AlignTop)

            titles = QtWidgets.QVBoxLayout()
            titles.setSpacing(2)
            titles.addWidget(label(title, "CardTitle"))
            if hint:
                titles.addWidget(label(hint, "CardHint"))
            self.header.addLayout(titles, 1)
            outer.addLayout(self.header)

        self.body = QtWidgets.QVBoxLayout()
        self.body.setSpacing(10)
        outer.addLayout(self.body)

    def add_header_widget(self, widget: QtWidgets.QWidget) -> None:
        self.header.addWidget(widget, 0, QtCore.Qt.AlignTop)

    def retheme(self) -> None:
        if self._mark and self._icon_name:
            self._mark.setPixmap(icons.pixmap(self._icon_name, 18, theme.active_palette().accent))


class StatusChip(QtWidgets.QLabel):
    """Small coloured pill: installed / missing / recommended and friends."""

    TONES = ("neutral", "accent", "success", "warning", "danger")

    def __init__(self, text: str = "", tone: str = "neutral", parent: QtWidgets.QWidget | None = None):
        super().__init__(text, parent)
        self.setAlignment(QtCore.Qt.AlignCenter)
        self._tone = tone
        self.set_tone(tone)

    def set_tone(self, tone: str) -> None:
        self._tone = tone if tone in self.TONES else "neutral"
        colors = theme.active_palette()
        mapping = {
            "neutral": (colors.surface_alt, colors.text_muted, colors.border_strong),
            "accent": (colors.accent_soft, colors.accent_fg, colors.accent),
            "success": (colors.success_soft, colors.success, colors.success),
            "warning": (colors.warning_soft, colors.warning, colors.warning),
            "danger": (colors.danger_soft, colors.danger, colors.danger),
        }
        background, foreground, border = mapping[self._tone]
        self.setStyleSheet(
            f"background-color: {background}; color: {foreground};"
            f" border: 1px solid {border}; border-radius: 9px;"
            " padding: 2px 9px; font-size: 11px; font-weight: 600;"
        )

    def set_status(self, text: str, tone: str) -> None:
        self.setText(text)
        self.set_tone(tone)

    def retheme(self) -> None:
        self.set_tone(self._tone)


class Banner(QtWidgets.QFrame):
    """Inline notice with an optional action button and an optional way to dismiss it."""

    action_clicked = QtCore.Signal()
    dismissed = QtCore.Signal()

    def __init__(
        self,
        text: str = "",
        tone: str = "warning",
        action_text: str = "",
        *,
        dismiss_text: str = "",
        parent: QtWidgets.QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("Banner")
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(14, 11, 14, 11)
        layout.setSpacing(11)

        self._icon = QtWidgets.QLabel()
        layout.addWidget(self._icon, 0, QtCore.Qt.AlignTop)

        self._label = label(text)
        layout.addWidget(self._label, 1)

        self._button = QtWidgets.QPushButton(action_text)
        self._button.setObjectName("Ghost")
        self._button.clicked.connect(self.action_clicked)
        self._button.setVisible(bool(action_text))
        layout.addWidget(self._button, 0, QtCore.Qt.AlignVCenter)

        self._dismiss = QtWidgets.QPushButton(dismiss_text)
        self._dismiss.setObjectName("Ghost")
        self._dismiss.clicked.connect(self.dismissed)
        self._dismiss.setVisible(bool(dismiss_text))
        layout.addWidget(self._dismiss, 0, QtCore.Qt.AlignVCenter)

        self._tone = tone
        self.set_tone(tone)

    def text(self) -> str:
        return self._label.text()

    def set_tone(self, tone: str) -> None:
        self._tone = tone
        colors = theme.active_palette()
        mapping = {
            "accent": (colors.accent_soft, colors.accent_fg, "info"),
            "success": (colors.success_soft, colors.success, "check"),
            "warning": (colors.warning_soft, colors.warning, "alert"),
            "danger": (colors.danger_soft, colors.danger, "alert"),
        }
        background, accent, icon_name = mapping.get(tone, mapping["warning"])
        self.setStyleSheet(
            f"QFrame#Banner {{ background-color: {background}; border: 1px solid {accent};"
            " border-radius: 11px; }"
        )
        self._label.setStyleSheet(f"color: {colors.text}; background: transparent; border: none;")
        self._button.setStyleSheet(f"QPushButton {{ color: {accent}; font-weight: 700; padding: 4px 6px; }}")
        self._icon.setPixmap(icons.pixmap(icon_name, 18, accent))

    def set_message(self, text: str, tone: str = "", action_text: str | None = None) -> None:
        self._label.setText(text)
        if tone:
            self.set_tone(tone)
        if action_text is not None:
            self._button.setText(action_text)
            self._button.setVisible(bool(action_text))

    def retheme(self) -> None:
        self.set_tone(self._tone)


class Collapsible(QtWidgets.QWidget):
    """Disclosure section used to keep advanced options out of the way."""

    def __init__(self, title: str, *, expanded: bool = False, parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self._toggle = QtWidgets.QToolButton()
        self._toggle.setObjectName("Disclosure")
        self._toggle.setText(title)
        self._toggle.setCheckable(True)
        self._toggle.setChecked(expanded)
        self._toggle.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
        self._toggle.setArrowType(QtCore.Qt.DownArrow if expanded else QtCore.Qt.RightArrow)
        self._toggle.setCursor(QtCore.Qt.PointingHandCursor)
        self._toggle.toggled.connect(self._on_toggled)
        layout.addWidget(self._toggle, 0, QtCore.Qt.AlignLeft)

        self._content = QtWidgets.QWidget()
        self.body = QtWidgets.QVBoxLayout(self._content)
        self.body.setContentsMargins(2, 0, 0, 0)
        self.body.setSpacing(10)
        self._content.setVisible(expanded)
        layout.addWidget(self._content)

    def _on_toggled(self, checked: bool) -> None:
        self._content.setVisible(checked)
        self._toggle.setArrowType(QtCore.Qt.DownArrow if checked else QtCore.Qt.RightArrow)

    def set_expanded(self, expanded: bool) -> None:
        self._toggle.setChecked(expanded)


class DropZone(QtWidgets.QFrame):
    """Dashed target that accepts dropped media files."""

    files_dropped = QtCore.Signal(list)
    browse_requested = QtCore.Signal()

    def __init__(self, parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("DropZone")
        self.setAcceptDrops(True)
        self.setCursor(QtCore.Qt.PointingHandCursor)
        self.setMinimumHeight(128)
        self._hover = False

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(6)
        layout.setAlignment(QtCore.Qt.AlignCenter)

        self._icon = QtWidgets.QLabel()
        self._icon.setAlignment(QtCore.Qt.AlignCenter)
        layout.addWidget(self._icon)

        self._title = label("Drop audio or video here", "CardTitle")
        self._title.setAlignment(QtCore.Qt.AlignCenter)
        layout.addWidget(self._title)

        self._hint = label("mp4 · mkv · webm · mov · avi · ts · mp3 · flac · wav · m4a · opus · and more", "Faint")
        self._hint.setAlignment(QtCore.Qt.AlignCenter)
        layout.addWidget(self._hint)

        browse = QtWidgets.QPushButton("Choose files")
        browse.clicked.connect(self.browse_requested)
        row = QtWidgets.QHBoxLayout()
        row.addStretch(1)
        row.addWidget(browse)
        row.addStretch(1)
        layout.addLayout(row)

        self._restyle()

    def _restyle(self) -> None:
        colors = theme.active_palette()
        border = colors.accent if self._hover else colors.border_strong
        background = colors.accent_soft if self._hover else colors.surface_alt
        # QLabel derives from QFrame, so the selector has to name this widget or
        # every child label picks up the dashed border too.
        self.setStyleSheet(
            f"QFrame#DropZone {{ border: 2px dashed {border}; border-radius: 13px;"
            f" background-color: {background}; }}"
        )
        self._icon.setPixmap(icons.pixmap("download", 30, colors.accent if self._hover else colors.text_faint))

    def dragEnterEvent(self, event: QtGui.QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            self._hover = True
            self._restyle()
            event.acceptProposedAction()

    def dragLeaveEvent(self, event: QtCore.QEvent) -> None:  # noqa: N802
        self._hover = False
        self._restyle()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QtGui.QDropEvent) -> None:  # noqa: N802
        self._hover = False
        self._restyle()
        paths = dropped_files(event.mimeData().urls())
        if paths:
            self.files_dropped.emit(paths)
            event.acceptProposedAction()

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:  # noqa: N802
        if event.button() == QtCore.Qt.LeftButton:
            self.browse_requested.emit()
        super().mousePressEvent(event)

    def retheme(self) -> None:
        self._restyle()


def dropped_files(urls: Iterable[QtCore.QUrl]) -> list[str]:
    """Local files from a drop. A folder stands for the media files inside it."""

    paths: list[str] = []
    for url in urls:
        if not url.isLocalFile():
            continue
        path = Path(url.toLocalFile())
        if path.is_dir():
            found = (item for item in path.rglob("*") if item.is_file() and audio.is_supported(item))
            paths += [str(item) for item in sorted(found) if "_jobs" not in item.parts]
        else:
            paths.append(str(path))
    return paths


class FileQueue(QtWidgets.QListWidget):
    """Queue of source files that also accepts drops of its own."""

    files_dropped = QtCore.Signal(list)

    #: State to icon and colour role.
    _LOOKS = {
        "waiting": ("film", "text_muted"),
        "active": ("play", "accent_fg"),
        "done": ("check", "success"),
        "warning": ("alert", "warning"),
        "failed": ("alert", "danger"),
    }

    def __init__(self, parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("DropList")
        self.setAcceptDrops(True)
        self.setDragDropMode(QtWidgets.QAbstractItemView.DropOnly)
        self.setSelectionMode(QtWidgets.QAbstractItemView.ExtendedSelection)
        self.setUniformItemSizes(True)
        self.setAccessibleName("Files to process")
        self._states: dict[str, tuple[str, str]] = {}

    def dragEnterEvent(self, event: QtGui.QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event: QtGui.QDragMoveEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event: QtGui.QDropEvent) -> None:  # noqa: N802
        paths = dropped_files(event.mimeData().urls())
        if paths:
            self.files_dropped.emit(paths)
            event.acceptProposedAction()
        else:
            super().dropEvent(event)

    def _items(self) -> list[QtWidgets.QListWidgetItem]:
        return [self.item(index) for index in range(self.count())]

    def paths(self) -> list[Path]:
        return [Path(item.data(QtCore.Qt.UserRole)) for item in self._items()]

    def contains(self, path: str) -> bool:
        return any(item.data(QtCore.Qt.UserRole) == path for item in self._items())

    def add_path(self, path: str) -> bool:
        path = str(Path(path))  # Qt writes C:/Videos where everybody else writes C:\Videos
        if self.contains(path):
            return False
        item = QtWidgets.QListWidgetItem()
        item.setData(QtCore.Qt.UserRole, path)
        try:
            item.setToolTip(f"{path}\n{human_size(Path(path).stat().st_size)}")
        except OSError:
            item.setToolTip(path)
        self.addItem(item)
        self.set_state(path, "waiting")
        return True

    def remove_selected(self) -> None:
        for item in self.selectedItems():
            self._states.pop(item.data(QtCore.Qt.UserRole), None)
            self.takeItem(self.row(item))

    def set_state(self, path: Path | str, state: str, note: str = "") -> None:
        """Show how far a file has got."""

        for item in self._items():
            if item.data(QtCore.Qt.UserRole) == str(path):
                self._states[str(path)] = (state, note)
                name = Path(path).name
                item.setText(f"{name}   ·   {note}" if note else name)
                icon_name, role = self._LOOKS[state]
                item.setIcon(icons.icon(icon_name, 16, getattr(theme.active_palette(), role)))

    def state(self, path: Path | str) -> str:
        return self._states.get(str(path), ("", ""))[0]

    def retheme(self) -> None:
        for path, (state, note) in list(self._states.items()):
            self.set_state(path, state, note)


class StageTimeline(QtWidgets.QWidget):
    """Vertical list of pipeline stages with pending/active/done states."""

    def __init__(self, stages: Iterable[str], parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        self._rows: dict[str, tuple[QtWidgets.QLabel, QtWidgets.QLabel]] = {}

        self._states: dict[str, str] = {}
        self._holders: dict[str, QtWidgets.QWidget] = {}

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(9)

        for stage in stages:
            holder = QtWidgets.QWidget()
            row = QtWidgets.QHBoxLayout(holder)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(9)
            marker = QtWidgets.QLabel()
            marker.setFixedSize(18, 18)
            text = QtWidgets.QLabel(stage)
            row.addWidget(marker, 0)
            row.addWidget(text, 1)
            layout.addWidget(holder)
            self._rows[stage] = (marker, text)
            self._holders[stage] = holder

        self.reset()

    def set_active_stages(self, stages: Iterable[str]) -> None:
        """Show only the stages this run will actually go through."""

        wanted = set(stages)
        for stage, holder in self._holders.items():
            holder.setVisible(stage in wanted)

    def reset(self) -> None:
        for stage in self._rows:
            self.set_state(stage, "pending")

    def retheme(self) -> None:
        for stage, state in list(self._states.items()):
            self.set_state(stage, state)

    def set_state(self, stage: str, state: str) -> None:
        entry = self._rows.get(stage)
        if not entry:
            return
        self._states[stage] = state
        marker, text = entry
        colors = theme.active_palette()

        if state == "done":
            marker.setPixmap(icons.pixmap("check", 16, colors.success))
            text.setStyleSheet(f"color: {colors.text_muted};")
        elif state == "active":
            marker.setPixmap(icons.pixmap("play", 14, colors.accent_fg))
            text.setStyleSheet(f"color: {colors.accent_fg}; font-weight: 600;")
        elif state == "failed":
            marker.setPixmap(icons.pixmap("alert", 16, colors.danger))
            text.setStyleSheet(f"color: {colors.danger};")
        else:
            dot = QtGui.QPixmap(16, 16)
            dot.fill(QtCore.Qt.transparent)
            painter = QtGui.QPainter(dot)
            painter.setRenderHint(QtGui.QPainter.Antialiasing)
            painter.setPen(QtGui.QPen(QtGui.QColor(colors.border_strong), 1.6))
            painter.drawEllipse(QtCore.QPointF(8, 8), 4.5, 4.5)
            painter.end()
            marker.setPixmap(dot)
            text.setStyleSheet(f"color: {colors.text_faint};")


class PageHeader(QtWidgets.QWidget):
    """Title, subtitle and an optional row of actions at the top of each page."""

    def __init__(self, title: str, subtitle: str = "", parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        text_box = QtWidgets.QVBoxLayout()
        text_box.setSpacing(3)
        text_box.addWidget(label(title, "PageTitle"))
        self._subtitle = label(subtitle, "PageSubtitle")
        self._subtitle.setVisible(bool(subtitle))
        text_box.addWidget(self._subtitle)
        layout.addLayout(text_box, 1)

        self.actions = QtWidgets.QHBoxLayout()
        self.actions.setSpacing(8)
        layout.addLayout(self.actions, 0)

    def add_action(self, widget: QtWidgets.QWidget) -> None:
        self.actions.addWidget(widget, 0, QtCore.Qt.AlignVCenter)


class ScrollPage(QtWidgets.QWidget):
    """Page scaffold: fixed header plus a scrolling column of cards."""

    def __init__(self, title: str, subtitle: str = "", parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(28, 24, 28, 20)
        outer.setSpacing(18)

        self.header = PageHeader(title, subtitle)
        outer.addWidget(self.header)

        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        outer.addWidget(scroll, 1)

        container = QtWidgets.QWidget()
        self.content = QtWidgets.QVBoxLayout(container)
        self.content.setContentsMargins(0, 0, 8, 4)
        self.content.setSpacing(16)
        scroll.setWidget(container)


def browse_files(
    parent: QtWidgets.QWidget, title: str = "Choose media files", filters: str = "", folder: str = ""
) -> list[str]:
    paths, _ = QtWidgets.QFileDialog.getOpenFileNames(parent, title, folder, filters or audio.file_filter())
    return paths


def ask(
    parent: QtWidgets.QWidget, title: str, text: str, choices: Sequence[tuple[str, str]], default: str = ""
) -> str:
    """Put a question with buttons that say what they do. Returns the key of the one pressed, or ''."""

    box = QtWidgets.QMessageBox(parent)
    box.setIcon(QtWidgets.QMessageBox.Icon.Question)
    box.setWindowTitle(title)
    box.setText(text)
    buttons = {}
    for key, caption in choices:
        button = box.addButton(caption, QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        buttons[button] = key
        if key == default:
            box.setDefaultButton(button)
    box.addButton(QtWidgets.QMessageBox.StandardButton.Cancel)
    box.exec()
    return buttons.get(box.clickedButton(), "")


def reveal(path: Path | str) -> None:
    """Open a file's folder in the platform file manager."""

    target = Path(path)
    if target.is_file():
        target = target.parent
    if not target.exists():
        return
    QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(target)))
