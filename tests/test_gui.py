"""The desktop app, driven without a screen."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6 import QtCore, QtGui, QtWidgets  # noqa: E402

from jp2subs import hardware, keystore, video  # noqa: E402
from jp2subs.config import AppConfig, load_config, save_config  # noqa: E402
from jp2subs.gui import common, icons, main, storage, theme, workers  # noqa: E402
from jp2subs.gui.main_window import MainWindow  # noqa: E402
from jp2subs.gui.pages import transcribe  # noqa: E402
from jp2subs.gui.pages.components import ComponentsPage  # noqa: E402
from jp2subs.gui.pages.finalize import FinalizePage, ass_color  # noqa: E402
from jp2subs.gui.pages.settings import SettingsPage  # noqa: E402
from jp2subs.gui.pages.transcribe import TranscribePage, parse_extra_args  # noqa: E402
from jp2subs.gui.setup_dialog import SetupDialog  # noqa: E402
from jp2subs.models import Segment  # noqa: E402
from jp2subs.pipeline import JobResult  # noqa: E402
from jp2subs.runtime import manager as manager_module  # noqa: E402
from jp2subs.runtime import store  # noqa: E402

CHECKED = QtCore.Qt.CheckState.Checked


@pytest.fixture(scope="module")
def app():
    made = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    guard = common.WheelGuard(made)
    made.installEventFilter(guard)
    theme.apply_app_theme(made, "dark")
    yield made
    workers.cancel_all()
    made.removeEventFilter(guard)


@pytest.fixture(autouse=True)
def boxes(app, monkeypatch):
    """Message boxes would wait for a click forever; note them down instead."""

    shown = []
    answers = {"question": QtWidgets.QMessageBox.StandardButton.No}
    for name in ("information", "warning", "critical", "question"):

        def record(_parent, title, text, *_args, kind=name, **_kw):
            shown.append((kind, title, text))
            return answers.get(kind, QtWidgets.QMessageBox.StandardButton.Ok)

        monkeypatch.setattr(QtWidgets.QMessageBox, name, record)
    shown.append(answers)  # tests change the answer through boxes[0]
    # Trying the encoders of a real graphics card is not what these tests are about.
    monkeypatch.setattr(video, "available_encoders", lambda: [video.ENCODERS[0]])
    yield shown
    workers.cancel_all()


def _until(app, condition, seconds: float = 8.0) -> None:
    """Let events run until something is true."""

    timer = QtCore.QElapsedTimer()
    timer.start()
    while not condition():
        assert timer.elapsed() < seconds * 1000, "nothing happened in time"
        app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 20)


# -- looks -----------------------------------------------------------------


def test_every_page_opens_in_every_theme(app):
    window = MainWindow()
    window.show()
    for name in ("light", "system", "dark"):
        window.apply_theme(name)
        for key in window._pages:
            window.go_to(key)
            app.processEvents()
            assert window.stack.currentWidget() is window._pages[key]
            assert window._nav_buttons[key].isChecked()
    window.close()


def _colours(widget: QtWidgets.QWidget, box: QtCore.QRect) -> set[str]:
    image = widget.grab(box).toImage()
    return {image.pixelColor(x, y).name() for x in range(image.width()) for y in range(image.height())}


@pytest.mark.parametrize("kind", [QtWidgets.QCheckBox, QtWidgets.QRadioButton])
def test_a_ticked_box_shows_a_tick(app, kind):
    # Version 2 drew a plain coloured square.
    box = kind("Text")
    box.setChecked(True)
    box.resize(120, 30)
    indicator = QtCore.QRect(0, 4, 20, 22)
    colors = theme.active_palette()

    assert {colors.accent, colors.accent_text} <= _colours(box, indicator)
    box.setAutoExclusive(False)
    box.setChecked(False)
    assert colors.accent_text not in _colours(box, indicator)


def test_text_can_be_read_in_both_themes():
    def luminance(value: str) -> float:
        parts = [int(value[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (p / 12.92 if p <= 0.03928 else ((p + 0.055) / 1.055) ** 2.4 for p in parts)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    def contrast(a: str, b: str) -> float:
        high, low = sorted((luminance(a), luminance(b)), reverse=True)
        return (high + 0.05) / (low + 0.05)

    for colors in (theme.DARK, theme.LIGHT):
        for text in (colors.text, colors.text_muted, colors.text_faint):
            for background in (colors.canvas, colors.surface, colors.surface_alt):
                assert contrast(text, background) >= 4.5, (colors.name, text, background)
        assert contrast(colors.accent_fg, colors.accent_soft) >= 4.5


@pytest.mark.parametrize("ratio", [1.0, 1.5, 2.0])
def test_icons_are_whole_on_every_screen(app, monkeypatch, ratio):
    # At 150 % they used to be drawn half as large again and cut off.
    screen = type("Screen", (), {"devicePixelRatio": lambda self: ratio})()
    monkeypatch.setattr(icons.QtGui.QGuiApplication, "primaryScreen", staticmethod(lambda: screen))
    image = icons.pixmap("film", 20, "#ffffff").toImage()
    solid = [(x, y) for x in range(image.width()) for y in range(image.height()) if image.pixelColor(x, y).alpha() > 40]

    assert image.width() == int(20 * ratio)
    assert max(x for x, _ in solid) < image.width() - 1
    assert max(y for _, y in solid) < image.height() - 2 * ratio


# -- shared widgets --------------------------------------------------------


def _wheel(widget: QtWidgets.QWidget) -> None:
    middle = QtCore.QPointF(widget.rect().center())
    event = QtGui.QWheelEvent(
        middle, widget.mapToGlobal(middle), QtCore.QPoint(), QtCore.QPoint(0, 120),
        QtCore.Qt.MouseButton.NoButton, QtCore.Qt.KeyboardModifier.NoModifier,
        QtCore.Qt.ScrollPhase.NoScrollPhase, False,
    )  # fmt: skip
    QtWidgets.QApplication.sendEvent(widget, event)


def test_the_wheel_leaves_fields_alone_until_they_are_used(app):
    window = QtWidgets.QWidget()
    layout = QtWidgets.QVBoxLayout(window)
    spin, combo = common.SpinBox(), common.ComboBox()
    combo.addItems(["a", "b", "c"])
    combo.setCurrentIndex(1)
    spin.setValue(5)
    layout.addWidget(spin)
    layout.addWidget(combo)
    window.show()
    window.setFocus()
    app.processEvents()
    for field in (spin, combo):
        _wheel(field)
    assert (spin.value(), combo.currentIndex()) == (5, 1)

    window.activateWindow()
    spin.setFocus()
    app.processEvents()
    if spin.hasFocus():  # some platforms give no window the focus
        _wheel(spin)
        assert spin.value() == 6
    window.close()


def test_a_key_field_never_shows_the_key(app):
    field = common.KeyField("deepl", "Paste a key")
    assert field.edit.placeholderText() == "Paste a key"
    field.edit.setText("top-secret:fx")
    field.save()

    assert keystore.get("deepl") == "top-secret:fx"
    assert field.edit.text() == "" and "saved" in field.edit.placeholderText()
    assert field.edit.echoMode() == QtWidgets.QLineEdit.EchoMode.Password
    field.remove_btn.click()
    assert keystore.get("deepl") == ""


def test_a_dropped_folder_stands_for_its_media(tmp_path):
    for name in ("b.mkv", "a.mp3", "notes.txt", "_jobs/a/audio.wav"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"0")
    urls = [QtCore.QUrl.fromLocalFile(str(tmp_path)), QtCore.QUrl("https://example.com/x.mp3")]

    assert [Path(path).name for path in common.dropped_files(urls)] == ["a.mp3", "b.mkv"]


def test_extra_options_are_parsed():
    assert parse_extra_args("a=true b=0.5\nc=4 d=text broken =x") == {"a": True, "b": 0.5, "c": 4, "d": "text"}
    assert parse_extra_args("") is None


# -- workers ---------------------------------------------------------------


def test_workers_answer_in_the_window_thread(app):
    seen = []

    def note(result):
        seen.append((result, threading.get_ident() == threading.main_thread().ident))

    good = workers.Task(lambda: "done")
    good.signals.done.connect(note)
    good.start()
    bad = workers.Task(lambda: 1 / 0)
    bad.signals.failed.connect(note)
    bad.start()
    _until(app, lambda: len(seen) == 2)

    assert sorted(seen) == [("division by zero", True), ("done", True)]


def test_installing_brings_the_engine_along(app, manager, install, windows, monkeypatch):
    done = []
    monkeypatch.setattr(workers.manager, "install", lambda key, **_: done.append(key))
    worker = workers.ComponentInstallWorker("ggml:small")
    worker.signals.done.connect(lambda key: done.append(f"finished {key}"))
    worker.start()
    _until(app, lambda: len(done) == 3)

    assert done == ["engine:ggml", "ggml:small", "finished ggml:small"]


# -- transcribe page -------------------------------------------------------


@pytest.fixture
def media(tmp_path):
    def make(*names: str) -> list[str]:
        for name in names:
            (tmp_path / name).write_bytes(b"0")
        return [str(tmp_path / name) for name in names]

    return make


class FakeWorker:
    """A pipeline worker whose outcome the test decides."""

    made: list[FakeWorker] = []

    def __init__(self, job):
        self.job, self.signals, self.stopped = job, workers.Signals(), False
        FakeWorker.made.append(self)

    def start(self):
        pass

    def cancel(self):
        self.stopped = True

    def finish(self, **fields):
        self.signals.done.emit(JobResult(self.job.source, self.job.workdir, [self.job.workdir / "subs_ja.srt"], **fields))


@pytest.fixture
def page(app, manager, install, monkeypatch):
    install("tool:ffmpeg")
    install("model:small")
    FakeWorker.made = []
    monkeypatch.setattr(transcribe, "PipelineWorker", FakeWorker)
    return TranscribePage()


def _tick(page, *codes):
    for item in page._language_items():
        if item.data(QtCore.Qt.ItemDataRole.UserRole) in codes:
            item.setCheckState(CHECKED)


def test_choices_reach_the_job_and_the_settings(page, media, tmp_path):
    keystore.put("deepl", "k")
    page._add_sources(media("a.mkv"))
    page.format_combo.select("ass")
    page.romaji_check.setChecked(True)
    page.translate_check.setChecked(True)
    page.refresh_components()
    page.engine_combo.select("deepl")
    _tick(page, "en", "pt-BR")
    page.glossary_edit.setPlainText("美咲 = Misaki")
    page.track_spin.setValue(2)
    page.line_spin.setValue(14)
    page.translate_again_check.setChecked(True)
    page.start()
    [worker] = FakeWorker.made
    job = worker.job
    # Asked for once is not asked for every time.
    assert job.translate_again and not job.transcribe_again and not page.translate_again_check.isChecked()

    assert (job.fmt, job.generate_romaji, job.translate_engine, job.languages) == ("ass", True, "deepl", ["en", "pt-BR"])
    assert (job.audio_track, job.line_length, job.model_size, job.glossary) == (1, 14, "small", "美咲 = Misaki")
    assert job.workdir == tmp_path / "_jobs" / "a"
    saved = load_config()
    assert (saved.translation.provider, saved.translation.target_languages) == ("deepl", ["en", "pt-BR"])
    assert saved.translation.glossary == "美咲 = Misaki" and saved.defaults.subtitle_format == "ass"
    assert page.is_running and not page.run_btn.isEnabled() and page.cancel_btn.isEnabled()


def test_a_failed_file_does_not_stop_the_others(page, media):
    # Version 2 threw the rest of the queue away.
    paths = media("a.mp3", "b.mp3", "c.mkv")
    page._add_sources(paths)
    page.start()
    FakeWorker.made[0].finish(notes=[Segment(1, 65, 66, "変だ", note="Hard to hear")])
    FakeWorker.made[1].signals.failed.emit("no audio that can be read")
    FakeWorker.made[2].finish(problems=["Could not translate to English."])

    assert [page.queue.state(path) for path in paths] == ["done", "failed", "warning"]
    assert page.stage_label.text() == "2 of 3 files are done"
    assert page.results_list.count() == 2
    assert "b.mp3: no audio" in page.problem_banner.text() and "c.mkv: Could not" in page.problem_banner.text()
    assert "01:05   変だ   (Hard to hear)" in page.notes_list.item(0).text()
    assert not page.is_running and page.run_btn.isEnabled()

    sent = []
    page.finalize_requested.connect(lambda source, subs: sent.append((Path(source).name, len(subs))))
    page.finalize_btn.click()
    assert sent == [("c.mkv", 1)]


def test_stopping_the_queue(page, media):
    page._add_sources(media("a.mp3", "b.mp3"))
    page.start()
    page.cancel()
    assert FakeWorker.made[0].stopped
    FakeWorker.made[0].signals.cancelled.emit()

    assert len(FakeWorker.made) == 1 and not page.is_running
    assert page.stage_label.text() == "Stopped"


def test_files_that_are_not_media_are_named(page, media, boxes):
    page._add_sources(media("a.mp3", "notes.txt"))

    assert page.queue.count() == 1
    assert "notes.txt" in boxes[1][2]


def test_a_translator_that_is_not_set_up_is_settled_first(page, media, monkeypatch):
    page._add_sources(media("a.mp3"))
    page.translate_check.setChecked(True)
    page.engine_combo.select("deepl")
    _tick(page, "en")
    went = []
    page.navigate.connect(went.append)

    monkeypatch.setattr(transcribe, "ask", lambda *a, **k: "setup")
    page.start()
    assert went == ["settings"] and FakeWorker.made == []
    monkeypatch.setattr(transcribe, "ask", lambda *a, **k: "skip")
    page.start()
    assert FakeWorker.made[0].job.languages == []


def test_a_model_folder_that_is_gone_is_mentioned(app, manager, install):
    install("model:small")
    cfg = AppConfig()
    cfg.defaults.model_size = "C:\\model\\whisper-jp-ct2"
    save_config(cfg)
    page = TranscribePage()

    assert page.model_combo.currentData() == "small"
    assert "C:\\model\\whisper-jp-ct2 is not there any more" in page.model_hint.text()


def test_an_own_model_can_be_picked(page, tmp_path):
    folder = tmp_path / "mine"
    folder.mkdir()
    (folder / "model.bin").write_bytes(b"0")
    page._fill_models(str(folder))

    assert page.model_combo.currentData() == str(folder)
    assert "mine" in page.model_combo.currentText()


def test_the_engine_is_suggested_to_people_with_a_card(app, manager, install, radeon):
    install("tool:ffmpeg")
    install("model:small")
    page = TranscribePage()
    assert not page.engine_tip.isHidden() and "RX 6900 XT" in page.engine_tip.text()

    page.engine_tip.dismissed.emit()
    assert page.engine_tip.isHidden()
    assert TranscribePage().engine_tip.isHidden()


# -- components page -------------------------------------------------------


def _row(page, key):
    return next(row for row in page._rows if row.component.key == key)


def test_rows_say_what_can_be_done(app, manager, install, radeon):
    install("ggml:small")
    install("ggml:large-v3", size=3)
    folder = install("ggml:large-v3-turbo")
    folder.rename(folder.with_name(folder.name + ".incomplete"))
    page = ComponentsPage()

    def state(key):
        row = _row(page, key)
        return row.status_chip.text(), row.install_btn.text() if not row.install_btn.isHidden() else ""

    assert state("ggml:small") == ("Installed", "")
    assert state("ggml:large-v3") == ("Damaged", "Repair")
    assert state("ggml:large-v3-turbo") == ("Paused", "Continue")
    assert state("translate:hy-mt3-7b") == ("Not installed", "Install")
    _row(page, "ggml:large-v3-turbo").discard_btn.click()
    assert state("ggml:large-v3-turbo") == ("Not installed", "Install")


def test_the_page_follows_the_graphics_card(app, manager, monkeypatch, windows):
    keys = {row.component.key for row in ComponentsPage()._rows}
    assert "accel:cuda" not in keys and "ggml:small" in keys

    monkeypatch.setattr(hardware, "gpus", lambda: (hardware.Gpu("NVIDIA RTX 4070", "nvidia", 12 * hardware.GiB),))
    assert "accel:cuda" in {row.component.key for row in ComponentsPage()._rows}


def test_models_of_earlier_versions_can_be_removed(app, manager, boxes, small_catalog):
    folder = manager.install_path(manager._find_model("tiny"))
    folder.mkdir(parents=True)
    (folder / "config.json").write_text("{}")
    (folder / "model.bin").write_bytes(b"0")
    page = ComponentsPage()
    row = _row(page, "model:tiny")
    assert row.install_btn.isHidden()

    boxes[0]["question"] = QtWidgets.QMessageBox.StandardButton.Yes
    row.remove_btn.click()
    assert not folder.exists()
    assert page._own_card.isHidden()


# -- settings page ---------------------------------------------------------


def test_opening_the_settings_changes_nothing(app):
    cfg = AppConfig()
    cfg.translation.preset, cfg.translation.base_url, cfg.translation.model = "custom", "https://llm.example/v1", "big"
    cfg.translation.glossary = "a = b"
    cfg.defaults.patience, cfg.defaults.compute_type, cfg.defaults.extra_asr_args = 1.25, "int8", {"x": 1}
    save_config(cfg)

    assert SettingsPage()._read() == load_config() == cfg


def test_settings_are_saved(app):
    page = SettingsPage()
    page.theme_combo.select("light")
    page.preset_combo.select("gemini")
    page.line_spin.setValue(13)
    page.deepl_key.edit.setText("k:fx")
    page.save()
    saved = load_config()

    assert (saved.app.theme, saved.translation.preset, saved.defaults.line_length) == ("light", "gemini", 13)
    assert saved.translation.model == ""  # the suggested one, which may change with an update
    assert keystore.get("deepl") == "k:fx"
    assert "DeepL" in page.translation_status.text()


def test_each_service_brings_its_own_fields(app):
    page = SettingsPage()
    page.preset_combo.select("ollama")
    assert not page.address_edit.isHidden() and "11434" in page.address_edit.placeholderText()
    assert page.model_combo.currentText() == ""
    page.preset_combo.select("openai")
    assert page.address_edit.isHidden()
    assert page.model_combo.currentText() == "gpt-6-luna"


def test_a_service_can_be_tried_out(app, monkeypatch):
    from jp2subs.gui.pages import settings

    tried = []
    monkeypatch.setattr(settings, "try_out", lambda engine, cfg: tried.append((engine, cfg.translation.preset)) or "Nice day.")
    page = SettingsPage()
    page.preset_combo.select("gemini")  # not saved yet, and still what gets tested
    page.test_service_btn.click()
    _until(app, lambda: "works" in page.test_result.text())

    assert tried == [("openai", "gemini")] and "Nice day." in page.test_result.text()
    assert page.test_service_btn.isEnabled()


def test_the_folder_set_from_outside_cannot_be_changed(app, sandbox):
    page = SettingsPage()

    assert page.location_edit.text() == str(sandbox)
    assert not page.location_change_btn.isEnabled() and not page.location_reset_btn.isEnabled()


# -- finalize page ---------------------------------------------------------


class FakeFinalizer:
    made: list[FakeFinalizer] = []

    def __init__(self, job):
        self.job, self.signals = job, workers.Signals()
        FakeFinalizer.made.append(self)

    start = cancel = lambda self: None


@pytest.fixture
def finalize(app, manager, install, monkeypatch, tmp_path):
    from jp2subs.gui.pages import finalize as module

    install("tool:ffmpeg")
    FakeFinalizer.made = []
    monkeypatch.setattr(module, "FinalizeWorker", FakeFinalizer)
    movie, subs = tmp_path / "Movie.mkv", tmp_path / "subs_en.srt"
    movie.write_bytes(b"0")
    subs.write_text("x", encoding="utf-8")
    page = FinalizePage()
    page.set_files(str(movie), [str(subs)])
    return page


def test_burning_in_takes_the_chosen_look(finalize):
    finalize._mode_buttons["hardcode"].setChecked(True)
    finalize._on_mode_changed()
    finalize.own_look_check.setChecked(True)
    finalize.font_size_spin.setValue(80)
    finalize.box_check.setChecked(True)
    finalize.alignment_combo.select(8)
    finalize.start()
    job = FakeFinalizer.made[0].job

    assert (job.mode, job.container, job.codec, job.quality, job.preset) == ("hardcode", "mp4", "libx264", 18, "slow")
    assert (job.style.size, job.style.alignment, job.style.box) == (80, 8, "&H66000000")
    FakeFinalizer.made[0].signals.progress.emit(40)
    assert finalize.progress_bar.value() == 40
    FakeFinalizer.made[0].signals.done.emit(Path("out.mp4"))
    assert not finalize.open_btn.isHidden() and not finalize.is_running


def test_without_a_choice_the_file_keeps_its_look(finalize):
    finalize.start()
    job = FakeFinalizer.made[0].job

    assert (job.mode, job.container, job.style) == ("softcode", "mkv", None)


def test_replacing_a_file_is_asked_first(finalize, monkeypatch, tmp_path):
    from jp2subs.gui.pages import finalize as module

    asked = []
    monkeypatch.setattr(module, "ask", lambda parent, title, text, choices, default="": asked.append(text) or "")
    (tmp_path / "Movie.en.srt").write_text("mine", encoding="utf-8")
    finalize._mode_buttons["sidecar"].setChecked(True)
    finalize._on_mode_changed()
    finalize.start()
    assert "Movie.en.srt" in asked[0] and FakeFinalizer.made == []

    (tmp_path / "Movie.en.srt").unlink()
    finalize.start()
    assert len(asked) == 1 and len(FakeFinalizer.made) == 1


def test_the_encoder_decides_quality_and_speed(finalize):
    finalize._on_encoders([video.encoder("libx264"), video.encoder("hevc_amf")])
    finalize.encoder_combo.select("hevc_amf")

    assert finalize.quality_spin.value() == 20
    assert finalize.preset_combo.isHidden()


def test_missing_files_are_named(finalize, boxes):
    finalize.set_files("nowhere.mkv", [])
    finalize.start()

    assert boxes[1][1] == "Video missing" and FakeFinalizer.made == []


def test_colours_for_subtitles():
    assert ass_color(QtGui.QColor(255, 0, 0)) == "&H000000FF"
    assert ass_color(QtGui.QColor(0, 0, 0), 50) == "&H80000000"


# -- what goes from page to page -------------------------------------------


def test_the_way_to_settings_and_back_loses_nothing(app, boxes, monkeypatch, media):
    window = MainWindow()
    page = window.transcribe_page
    page._add_sources(media("a.mp3"))
    page.translate_check.setChecked(True)
    page.engine_combo.select("deepl")
    for item in page._language_items():
        if item.data(QtCore.Qt.ItemDataRole.UserRole) == "de":
            item.setCheckState(CHECKED)
    page.glossary_edit.setPlainText("澪 = Mio")
    page.line_spin.setValue(18)
    monkeypatch.setattr(transcribe, "ask", lambda *_args, **_kw: "setup")
    page.start()  # DeepL has no key yet, so off to Settings

    window.settings_page.beam_spin.setValue(3)
    window.settings_page.save()
    assert page.translate_check.isChecked() and page.selected_languages() == ["de"]
    assert page.glossary_edit.toPlainText() == "澪 = Mio" and page.engine_combo.currentData() == "deepl"
    assert (page.line_spin.value(), page.beam_spin.value()) == (18, 3)
    window.close()


def test_saving_settings_keeps_the_format_chosen_elsewhere(app):
    window = MainWindow()
    window.transcribe_page.format_combo.select("ass")
    window.transcribe_page._remember()
    window.settings_page.open_output_check.setChecked(True)
    window.settings_page.save()

    assert load_config().defaults.subtitle_format == "ass" and load_config().app.open_output_when_done
    assert window.transcribe_page.format_combo.currentData() == "ass"
    window.close()


def test_a_model_from_disk_is_enough_to_start(app, page, manager, monkeypatch, tmp_path):
    manager.uninstall("model:small")
    own = tmp_path / "whisper-ct2"
    own.mkdir()
    (own / "model.bin").write_bytes(b"0")
    page.refresh_components()
    assert not page.run_btn.isEnabled()

    monkeypatch.setattr(transcribe, "ask", lambda *_args, **_kw: "folder")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", lambda *_args, **_kw: str(own))
    page._choose_own_model()
    assert page.run_btn.isEnabled() and page.readiness.isHidden()


def test_the_model_made_for_the_card_takes_over(app, page, install, radeon):
    install("model:large-v3-turbo")
    page.refresh_components()
    page.model_combo.select("large-v3-turbo")
    install("ggml:large-v3-turbo")
    page.adopt("ggml:large-v3-turbo")
    assert page.model_combo.currentData() == "large-v3-turbo"  # its engine is still missing

    install("engine:ggml")
    page.refresh_components()  # it is there now, but nobody has just installed it
    assert page.model_combo.currentData() == "large-v3-turbo"
    page.adopt("ggml:large-v3-turbo")
    assert page.model_combo.currentData() == load_config().defaults.model_size == "ggml:large-v3-turbo"
    page.model_combo.select("large-v3-turbo")  # going back is a choice and stays one
    page.refresh_components()
    assert page.model_combo.currentData() == "large-v3-turbo"


def test_a_chosen_model_has_to_have_its_engine(app, radeon, page, monkeypatch, tmp_path):
    own = tmp_path / "mine.bin"
    own.write_bytes(b"lmgg" + b"0" * 12)
    monkeypatch.setattr(transcribe, "ask", lambda *_args, **_kw: "file")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", lambda *_args, **_kw: (str(own), ""))
    page._choose_own_model()
    # It used to extract the sound for minutes and fail then.
    assert not page.run_btn.isEnabled() and "This model needs: " in page.readiness.text()

    page.model_combo.select("small")
    page._on_model_activated(page.model_combo.currentIndex())
    assert page.run_btn.isEnabled() and page.readiness.isHidden()


def test_a_model_that_is_repaired_is_used_again(app, radeon, page, install):
    # The same model for the processor, from version 2, stands in for it meanwhile.
    for key in ("ggml:large-v3-turbo", "model:large-v3-turbo"):
        install(key)
    engine = install("engine:ggml")
    page._keep_model("ggml:large-v3-turbo")
    page.reload_config()
    assert page.model_combo.currentData() == "ggml:large-v3-turbo"

    (engine / "whisper-cli.exe").unlink()  # a virus scanner did not like it
    page.refresh_components()
    assert page.model_combo.currentData() == "large-v3-turbo" and page.run_btn.isEnabled()
    assert "cannot run at the moment" in page.model_hint.text()
    page._remember()
    assert load_config().defaults.model_size == "ggml:large-v3-turbo"

    install("engine:ggml")
    page.refresh_components()
    assert page.model_combo.currentData() == "ggml:large-v3-turbo" and "at the moment" not in page.model_hint.text()
    # Picking the stand-in makes it the choice.
    (engine / "whisper-cli.exe").unlink()
    page.refresh_components()
    page._on_model_activated(page.model_combo.currentIndex())
    page._remember()
    assert load_config().defaults.model_size == "large-v3-turbo"


def test_a_damaged_model_without_another_format_is_waited_for(app, page, install):
    folder = install("model:ja-760m")
    page._keep_model("ja-760m")
    page.reload_config()
    assert page.model_combo.currentData() == "ja-760m"

    (folder / "model.bin").write_bytes(b"0")  # cut short
    page.refresh_components()
    assert page.model_combo.currentData() == "small" and "cannot run at the moment" in page.model_hint.text()
    page._remember()
    assert load_config().defaults.model_size == "ja-760m"
    install("model:ja-760m")
    page.refresh_components()
    assert page.model_combo.currentData() == "ja-760m"

    # Taken off on purpose: the other one is the choice from now on.
    manager_module.manager.uninstall("model:ja-760m")
    page.refresh_components()
    page._remember()
    assert load_config().defaults.model_size == "small"


def test_the_usual_setting_stays_on_the_card(app, radeon, page, install):
    for key in ("engine:ggml", "ggml:large-v3-turbo"):
        install(key)
    page.reload_config()  # "large-v3-turbo", which means either format
    assert page.model_combo.currentData() == "ggml:large-v3-turbo"
    install("model:large-v3-turbo")
    page.refresh_components()
    assert page.model_combo.currentData() == "ggml:large-v3-turbo"


def test_a_model_that_no_engine_here_can_run_is_refused(app, page, monkeypatch, tmp_path, boxes):
    monkeypatch.setattr(transcribe.catalog, "is_windows", lambda: False)
    monkeypatch.setattr("shutil.which", lambda name: None)
    own = tmp_path / "mine.bin"
    own.write_bytes(b"lmgg" + b"0" * 12)
    monkeypatch.setattr(transcribe, "ask", lambda *_args, **_kw: "file")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", lambda *_args, **_kw: (str(own), ""))
    before = load_config().defaults.model_size
    page._choose_own_model()
    assert "whisper-cli" in boxes[1][2] and load_config().defaults.model_size == before

    # It can come from the settings as well, copied from another computer.
    page._keep_model(str(own))
    page.reload_config()
    assert page.model_combo.currentData() == "small" and "cannot run on this system" in page.model_hint.text()
    assert page.run_btn.isEnabled()


def test_only_something_new_is_announced(app, manager, install, monkeypatch):
    page = ComponentsPage()
    row = next(row for row in page._rows if row.component.key == "model:small")
    told = []
    page.component_installed.connect(told.append)
    monkeypatch.setattr(workers.manager, "install", lambda key, **_: install(key))
    for _again in range(2):  # the second time it is a repair or an update
        row.start_install()
        _until(app, lambda: not row.is_busy)
        assert told == ["model:small"]


def test_a_drive_that_comes_back_changes_no_setting(app, radeon, install, monkeypatch):
    for key in ("tool:ffmpeg", "engine:ggml", "ggml:large-v3-turbo", "model:ja-760m"):
        install(key)
    cfg = AppConfig()
    cfg.defaults.model_size = "ja-760m"
    save_config(cfg)
    with monkeypatch.context() as unplugged:
        unplugged.setattr(store, "unreachable", lambda: "The drive is not connected.")
        unplugged.setattr(manager_module.ComponentManager, "usable_models", lambda self: [])
        window = MainWindow()

    monkeypatch.setattr(MainWindow, "isActiveWindow", lambda self: True)
    window.changeEvent(QtCore.QEvent(QtCore.QEvent.Type.ActivationChange))
    assert window.transcribe_page.model_combo.currentData() == load_config().defaults.model_size == "ja-760m"
    window.close()


def test_back_to_the_defaults_reaches_every_page(app, boxes):
    boxes[0]["question"] = QtWidgets.QMessageBox.StandardButton.Yes
    window = MainWindow()
    page = window.transcribe_page
    page.glossary_edit.setPlainText("澪 = Mio")
    page.romaji_check.setChecked(True)
    page._remember()
    window.settings_page.reset()

    assert page.glossary_edit.toPlainText() == "" and not page.romaji_check.isChecked()
    window.close()


def test_a_drive_that_is_plugged_in_later_is_noticed(app, install, monkeypatch):
    install("tool:ffmpeg")
    install("model:small")
    # Not monkeypatch.undo(): that would also undo the throwaway profile.
    with monkeypatch.context() as unplugged:
        unplugged.setattr(store, "unreachable", lambda: "The drive is not connected.")
        unplugged.setattr(manager_module.ComponentManager, "usable_models", lambda self: [])
        window = MainWindow()
        assert not window.transcribe_page.run_btn.isEnabled()

    monkeypatch.setattr(MainWindow, "isActiveWindow", lambda self: True)
    window.changeEvent(QtCore.QEvent(QtCore.QEvent.Type.ActivationChange))
    assert window.transcribe_page.run_btn.isEnabled()
    window.close()


def test_the_encoder_check_keeps_what_was_chosen_meanwhile(finalize):
    finalize.quality_spin.setValue(23)
    finalize.preset_combo.select("fast")
    finalize._on_encoders([video.encoder("libx264"), video.encoder("hevc_amf")])

    assert (finalize.quality_spin.value(), finalize.preset_combo.currentData()) == (23, "fast")


def test_a_search_during_a_download_leaves_it_alone(app, manager):
    from jp2subs.runtime.search import SearchResult

    page = ComponentsPage()
    results = [SearchResult(repo_id=f"owner/{name}", files=("model.bin", "config.json")) for name in ("a", "b")]
    page._on_search_results(results)
    busy = page._search_rows[0]
    busy._worker = object()
    page._search_rows = page._drop_rows(page._search_rows)
    page._on_search_results(results)

    assert [row.component.repo_id for row in page._search_rows] == ["owner/a", "owner/b"]
    assert page._search_rows[0] is busy and not page._search_rows[1].install_btn.isEnabled()
    busy._worker = None


def test_a_file_is_the_same_file_however_it_is_written(app):
    queue = common.FileQueue()
    assert queue.add_path("C:/Videos/a.mkv")
    assert not queue.add_path(str(Path("C:/Videos/a.mkv")))
    queue.set_state(Path("C:/Videos/a.mkv"), "done")
    assert queue.state(Path("C:/Videos/a.mkv")) == "done"


def test_the_folder_stays_while_something_uses_it(app, boxes, monkeypatch):
    monkeypatch.setattr(storage, "busy", lambda: True)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", lambda *_args, **_kw: pytest.fail("asked anyway"))

    assert storage.change_location(QtWidgets.QWidget()) is False
    assert boxes[1][1] == "Something is still running"


@pytest.fixture
def one_model(monkeypatch, tmp_path):
    """A folder chosen in the settings, with one model in it."""

    monkeypatch.delenv(store.ENV_DATA_DIR)
    for name in ("LOCALAPPDATA", "XDG_DATA_HOME", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "profile"))
    folder = tmp_path / "disk" / "jp2subs"
    store.set_data_dir(folder)
    weights = folder / "models" / "small" / "model.bin"
    weights.parent.mkdir()
    weights.write_bytes(b"0" * 64)
    store.write_manifest({"model:small": {"path": str(weights.parent)}})
    return weights


def test_one_folder_by_another_name_is_not_moved_onto_itself(app, boxes, one_model, tmp_path, make_link, monkeypatch):
    link = tmp_path / "other name"
    make_link(link, store.data_dir())
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", lambda *_args, **_kw: str(link))
    monkeypatch.setattr(storage, "_ask_about_existing", lambda *_args: pytest.fail("there is nothing to move"))

    assert storage.change_location(QtWidgets.QWidget()) is True
    assert store.data_dir() == link and one_model.exists()
    assert "delete" not in boxes[-1][2]


def test_what_is_installed_moves_to_the_folder_that_was_picked(app, boxes, one_model, tmp_path, monkeypatch):
    target = tmp_path / "new" / "jp2subs"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", lambda *_args, **_kw: str(target))
    monkeypatch.setattr(storage, "_ask_about_existing", lambda *_args: True)

    assert storage.change_location(QtWidgets.QWidget()) is True
    assert (target / "models" / "small" / "model.bin").exists() and not one_model.exists()
    assert str(target) in boxes[-1][2] and "in use" not in boxes[-1][2]


# -- first run -------------------------------------------------------------


def test_the_first_run_installs_what_this_computer_needs(app, manager, small_catalog, radeon, monkeypatch):
    monkeypatch.setattr("jp2subs.config.shutil.which", lambda name: None)
    dialog = SetupDialog()

    assert [item.key for item in dialog._wanted()] == ["tool:ffmpeg", "engine:ggml", "ggml:large-v3-turbo"]
    dialog._translator_check.setChecked(True)
    assert [item.key for item in dialog._wanted()][-1] == "translate:hy-mt3-7b"
    assert "AI translator" in dialog._status.text()


def test_the_first_run_uses_what_it_installed(app, radeon, install, monkeypatch):
    monkeypatch.setattr("jp2subs.config.shutil.which", lambda name: None)

    def install_everything(dialog):
        for item in dialog._wanted():
            install(item.key)
            dialog.installed.append(item.key)

    monkeypatch.setattr(SetupDialog, "exec", install_everything)
    window = MainWindow()
    window.cfg.app.check_updates_on_start = False
    window.run_first_run_checks()
    assert window.transcribe_page.model_combo.currentData() == load_config().defaults.model_size == "ggml:large-v3-turbo"
    assert window.transcribe_page.run_btn.isEnabled()
    window.close()


def test_a_drive_that_is_not_connected_does_not_start_the_setup(app, manager, monkeypatch):
    monkeypatch.setattr(store, "unreachable", lambda: "Your models are in F:\\jp2subs, and that drive is not connected.")
    monkeypatch.setattr(SetupDialog, "exec", lambda self: pytest.fail("the setup would download everything again"))
    window = MainWindow()
    window.cfg.app.check_updates_on_start = False
    window.run_first_run_checks()

    assert "not connected" in window.transcribe_page.readiness.text()
    assert "not connected" in window.components_page.summary_banner.text()
    assert "not connected" in window.statusBar().currentMessage()
    window.close()


def test_the_first_run_works_through_its_list(app, manager, install, monkeypatch, boxes):
    from jp2subs.gui import setup_dialog

    install("tool:ffmpeg")
    tried = []

    def fail(key, **_):
        tried.append(key)
        raise RuntimeError("no connection")

    monkeypatch.setattr(workers.manager, "install", fail)
    monkeypatch.setattr(setup_dialog.store, "free_space", lambda path=None: 0)
    dialog = SetupDialog()
    dialog._start()
    _until(app, lambda: dialog._worker is None and len(boxes) > 1)

    assert tried == ["model:large-v3-turbo"]
    assert "no connection" in boxes[1][2]
    assert dialog._install_btn.isEnabled()


# -- window ----------------------------------------------------------------


def test_closing_during_a_job_asks_first(app, page, media, boxes):
    window = MainWindow()
    window.show()
    window.transcribe_page._add_sources(media("a.mp3"))
    window.transcribe_page.start()
    window.close()
    assert window.isVisible() and boxes[1][0] == "question"

    boxes[0]["question"] = QtWidgets.QMessageBox.StandardButton.Yes
    window.close()
    assert not window.isVisible()


def test_subtitles_travel_to_the_finalize_page(app, tmp_path):
    window = MainWindow()
    window.transcribe_page.finalize_requested.emit("C:/Movie.mkv", ["C:/a.srt", "C:/b.srt"])

    assert window.stack.currentWidget() is window.finalize_page
    assert window.finalize_page.video_edit.text() == "C:/Movie.mkv"
    assert len(window.finalize_page._subtitles) == 2


def test_an_unexpected_error_is_written_down(boxes):
    try:
        raise KeyError("surprise")
    except KeyError as error:
        main._report_crash(KeyError, error, error.__traceback__)

    assert "surprise" in main.error_log().read_text("utf-8")
    assert str(main.error_log()) in boxes[1][2]
