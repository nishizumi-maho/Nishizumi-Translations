import importlib.util
import json
import re
import sys
import tomllib
from pathlib import Path

import pytest

import jp2subs
from jp2subs import branding
from jp2subs.runtime import store, updater

ROOT = Path(__file__).resolve().parent.parent


def test_version_is_semver():
    assert re.fullmatch(r"\d+\.\d+\.\d+", jp2subs.__version__)


def test_branding_reuses_the_package_version():
    assert branding.VERSION == jp2subs.__version__
    assert jp2subs.__version__ in branding.window_title()


def test_pyproject_reads_the_version_from_the_package():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert "version" in data["project"]["dynamic"]
    assert data["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "jp2subs.__version__"}


def test_updater_points_at_this_repository():
    assert updater.REPO == f"{branding.REPO_OWNER}/{branding.REPO_NAME}"
    assert updater.current_version() == jp2subs.__version__


SCRIPT = (ROOT / "installer" / "jp2subs.iss").read_text(encoding="utf-8")


def test_the_installer_matches_the_app():
    assert f'#define MyAppName "{branding.APP_NAME}"' in SCRIPT
    assert "PrivilegesRequired=lowest" in SCRIPT
    # The app holds this mutex so the installer can tell that it is running.
    assert "AppMutex=NishizumiTranslationsSingleInstance" in SCRIPT
    assert "NishizumiTranslationsSingleInstance" in (ROOT / "src/jp2subs/gui/main.py").read_text("utf-8")
    # Inno Setup reads a script without a byte order mark in the system code page.
    assert SCRIPT.isascii()


def test_an_update_starts_from_a_clean_program_folder():
    assert 'Type: filesandordirs; Name: "{app}\\_internal"' in SCRIPT


def test_uninstalling_only_deletes_a_folder_that_is_all_ours():
    checked = {
        (place.replace("\\", "/"), frozenset(filter(None, known.split("|"))), listed)
        for place, known, listed in re.findall(r"HasStrangers\(Folder, '(.*?)', '(.*?)', (\w+|'')\)", SCRIPT)
    }
    # What lies where a component goes counts as ours only when the list has it.
    assert checked == {
        ("", frozenset({store.MANIFEST, store.MANIFEST + ".tmp", "desktop.ini", *store._FOLDERS}), "''"),
        ("models", frozenset({"ggml", "translation"}), "List"),
        ("models/ggml", frozenset(), "List"),
        ("models/translation", frozenset(), "List"),
        ("tools", frozenset(), "List"),
        ("cache", frozenset(name.split("/")[1] for name in store._WORKSPACES), "''"),
    }
    assert {place for place, _known, listed in checked if listed == "List"} == set(store._PLACES)
    assert store.DOWNLOAD_NOTE in SCRIPT
    before, after = SCRIPT.split("DelTree(DataDir", 1)
    assert "HoldsOtherFiles(DataDir)" in before.rsplit("procedure", 1)[1] and "DelTree" not in after


def test_the_installer_and_the_app_share_one_note_of_the_model_folder():
    assert "CreateInputDirPage" in SCRIPT and store.LOCATION_FILE in SCRIPT and '"data_dir"' in SCRIPT
    # The file is the only truth. What was picked when the program was first
    # installed would undo a change made in the app since.
    assert "ShownDataDir := ConfiguredDataDir();" in SCRIPT
    assert "SetPreviousData" not in SCRIPT and "GetPreviousData(" not in SCRIPT


def test_a_japanese_model_folder_is_noted_in_a_way_both_can_read(monkeypatch, tmp_path):
    monkeypatch.delenv(store.ENV_DATA_DIR)
    folder = tmp_path / "モデル"
    store.set_data_dir(folder)
    raw = store.location_file().read_bytes()

    assert raw.startswith(b"\xef\xbb\xbf") and "モデル".encode() in raw
    assert store.data_dir() == folder
    # Versions before 3.0 wrote it this way.
    store.location_file().write_text(json.dumps({"data_dir": str(folder)}), encoding="utf-8")
    assert store.data_dir() == folder


# -- packaging -------------------------------------------------------------


def test_the_bundle_brings_the_data_files_the_libraries_read():
    script = (ROOT / "build_executable.py").read_text(encoding="utf-8")

    for package in ("budoux", "sudachipy", "sudachidict_small", "faster_whisper"):
        assert f"--collect-data={package}" in script


def test_the_bundle_brings_the_licence_texts(tmp_path):
    spec = importlib.util.spec_from_file_location("build_executable", ROOT / "build_executable.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    build.copy_licenses(tmp_path / "licenses")
    names = {path.name.split("-")[0] for path in (tmp_path / "licenses").iterdir()}

    # Qt and CTranslate2 name their licence without including the text.
    assert {"LGPL", "GPL", "Apache", "CTranslate2.txt", "budoux", "sudachidict"} <= names
    assert "av" not in names and "pytest" not in names


@pytest.mark.skipif(importlib.util.find_spec("faster_whisper") is None, reason="needs faster-whisper")
def test_a_complete_install_passes_its_own_check(monkeypatch, tmp_path):
    pytest.importorskip("PySide6")
    from jp2subs.gui import selftest

    log = tmp_path / "log.txt"
    monkeypatch.setenv("JP2SUBS_SELF_TEST_LOG", str(log))
    assert selftest.run() == 0, log.read_text("utf-8")
    assert log.read_text("utf-8").count("ok ") == len(selftest.CHECKS)
    # The installer leaves PyAV out, whose Windows build contains GPL codecs.
    assert not hasattr(sys.modules["av"], "open")


def test_no_copyleft_library_is_required():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    wanted = " ".join([*project["dependencies"], *sum(project["optional-dependencies"].values(), [])])

    assert "pykakasi" not in wanted
    assert "PySide6-Essentials" in wanted  # LGPL, and replaceable in the installed folder


def test_actions_are_pinned_to_a_commit():
    for path in (ROOT / ".github" / "workflows").glob("*.yml"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if "uses:" in line:
                assert re.search(r"@[0-9a-f]{40} # v\d", line), f"{path.name}: {line.strip()}"
