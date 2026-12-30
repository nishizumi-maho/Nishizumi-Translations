"""Installing, recognising and removing components."""
import hashlib
import json
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from jp2subs import config, process
from jp2subs.runtime import catalog, store
from jp2subs.runtime import manager as manager_module
from jp2subs.runtime.catalog import CT2, GGML, RemoteFile
from jp2subs.runtime.download import DownloadCancelled, DownloadError
from jp2subs.runtime.manager import choose_model_files, local_model

REPO = "someone/whisper-ja-ct2"


# -- what is installed -----------------------------------------------------


def test_a_model_is_installed_when_all_of_it_is_there(manager, install):
    assert manager.status("model:large-v3").installed is False

    folder = install("model:large-v3")
    status = manager.status("model:large-v3")
    assert status.installed and status.path == folder and status.size > 0

    (folder / "model.bin").unlink()
    assert not manager.is_installed("model:large-v3")


@pytest.mark.parametrize("key", ["model:large-v3", "ggml:large-v3", "translate:hy-mt3-7b"])
def test_a_file_that_is_cut_short_counts_as_damaged(manager, install, key):
    install(key, size=7)
    status = manager.status(key)

    assert status.damaged and not status.installed


def test_a_newer_build_in_the_app_is_noticed(manager, install, windows):
    folder = install("engine:ggml")
    item = catalog.engine_component()
    manager._record(item.key, folder, component=item)
    assert not manager.status(item.key).outdated

    manager._record(item.key, folder, component=replace(item, revision="older"))
    assert manager.status(item.key).outdated


def test_a_damaged_manifest_is_ignored(manager):
    store.ensure_dirs()
    store.manifest_path().write_text("not json", encoding="utf-8")
    manager.refresh()

    assert manager.status("model:small").installed is False


# -- which model runs ------------------------------------------------------


def test_the_default_model_is_the_best_one_that_can_run(manager, install, radeon):
    assert manager.default_model() == "ggml:large-v3-turbo"  # nothing there: the one to install

    install("model:small")
    assert manager.default_model() == "small"
    # The model alone is no use without the engine that reads it.
    install("ggml:large-v3-turbo")
    assert manager.default_model() == "small"
    install("engine:ggml")
    assert manager.default_model() == "ggml:large-v3-turbo"


def test_a_setting_from_another_computer_finds_the_same_model(manager, install, windows):
    install("engine:ggml")
    install("ggml:large-v3-turbo")
    found = manager.speech_model("large-v3-turbo")

    assert (found.name, found.engine) == ("ggml:large-v3-turbo", GGML)
    assert Path(found.path).suffix == ".bin"
    assert manager.speech_model("large-v3") is None


def test_a_model_of_the_users_own_is_given_by_path(manager, tmp_path):
    folder = tmp_path / "my model"
    folder.mkdir()
    assert manager.speech_model(str(folder)) is None  # an empty folder is not a model

    (folder / "model.bin").write_bytes(b"0")
    assert manager.speech_model(str(folder)).engine == CT2

    single = tmp_path / "ggml-custom.bin"
    single.write_bytes(b"lmgg" + b"0" * 12)
    assert local_model(str(single)) == (GGML, single)
    single.write_bytes(b"PK\x03\x04")
    assert local_model(str(single)) is None
    assert local_model("large-v3") is None


def test_a_missing_model_falls_back_to_one_that_works(manager, install):
    install("model:small")

    assert manager.model_or_default("C:\\gone\\whisper-ct2") == "small"
    assert manager.model_or_default("small") == "small"


def test_what_is_still_needed(manager, install, radeon, monkeypatch):
    monkeypatch.setattr(config.shutil, "which", lambda name: None)

    assert [item.key for item in manager.missing_required()] == ["tool:ffmpeg", "engine:ggml", "ggml:large-v3-turbo"]
    install("tool:ffmpeg")
    install("ggml:small")
    assert [item.key for item in manager.missing_required()] == ["engine:ggml"]
    install("engine:ggml")
    assert manager.is_ready()


def test_a_model_of_the_users_own_is_enough(manager, install, radeon, tmp_path):
    own = tmp_path / "ggml-custom.bin"
    own.write_bytes(b"lmgg" + b"0" * 12)
    settings = config.AppConfig()
    settings.defaults.model_size = str(own)
    config.save_config(settings)
    install("tool:ffmpeg")

    # Its engine is missing, not another model.
    assert [item.key for item in manager.missing_required()] == ["engine:ggml"] and manager.ready_models() == []
    install("model:small")
    assert manager.is_ready() and [item.key for item in manager.missing_required(str(own))] == ["engine:ggml"]
    install("engine:ggml")
    assert manager.missing_required(str(own)) == []
    assert manager.ready_models()[-1] == (str(own), "ggml-custom.bin (from this computer)")


def test_nothing_is_asked_for_that_is_there_already(manager, install, monkeypatch, tmp_path):
    monkeypatch.setattr(catalog, "is_windows", lambda: False)  # there is no engine to offer
    monkeypatch.setattr("shutil.which", lambda name: None)
    own = tmp_path / "ggml-custom.bin"
    own.write_bytes(b"lmgg" + b"0" * 12)
    install("tool:ffmpeg")
    recommended = catalog.recommended_model_key()
    assert [item.key for item in manager.missing_required(str(own))] == [recommended]
    install(recommended)
    assert manager.missing_required(str(own)) == []


def test_an_ffmpeg_of_the_users_own_is_enough(manager, install, monkeypatch, tmp_path):
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    install("model:small")
    assert [item.key for item in manager.missing_required()] == ["tool:ffmpeg"]

    own = tmp_path / ("ffmpeg.exe" if process.IS_WINDOWS else "ffmpeg")
    own.write_bytes(b"0")
    settings = config.AppConfig(ffmpeg_path=str(own))
    config.save_config(settings)
    assert manager.is_ready()


def test_the_engine_comes_along_with_what_needs_it(manager, install, windows):
    assert [item.key for item in manager.needed_for("translate:hy-mt3-1.8b")] == ["engine:ggml", "translate:hy-mt3-1.8b"]
    assert [item.key for item in manager.needed_for("model:small")] == ["model:small"]
    install("engine:ggml")
    assert [item.key for item in manager.needed_for("ggml:small")] == ["ggml:small"]


def test_what_cannot_run_here_is_not_downloaded(manager, monkeypatch):
    monkeypatch.setattr(catalog, "is_windows", lambda: False)
    monkeypatch.setattr(catalog.shutil, "which", lambda name: None)

    for key in ("ggml:small", "translate:hy-mt3-1.8b"):
        with pytest.raises(ValueError, match="Windows only so far"):
            manager.needed_for(key)
    assert [item.key for item in manager.needed_for("model:small")] == ["model:small"]


def test_the_translator_of_the_users_choice(manager, install):
    assert manager.translator_file() is None
    install("translate:hy-mt3-7b")
    install("translate:hy-mt3-1.8b")

    assert manager.translator_file("translate:hy-mt3-7b")[0].key == "translate:hy-mt3-7b"
    # No choice, no graphics card: the light one.
    assert manager.translator_file()[0].key == "translate:hy-mt3-1.8b"


def test_ffmpeg_is_found_next_to_ffprobe(manager, install):
    assert manager.ffmpeg_binary() is None
    folder = install("tool:ffmpeg")

    assert Path(manager.ffmpeg_binary()).parent == folder / "bin"
    assert Path(manager.ffprobe_binary()).stem == "ffprobe"


# -- installing ------------------------------------------------------------


def _served(server, name: str, data: bytes, **fields) -> RemoteFile:
    server.routes[f"/{name}"] = lambda request: request.reply(200, data)
    return RemoteFile(name, f"{server.url}/{name}", len(data), hashlib.sha256(data).hexdigest(), **fields)


@pytest.fixture
def offered(monkeypatch, server):
    """A ggml model that can really be downloaded, from this computer."""

    item = replace(catalog.component("ggml:small"), files=(_served(server, "ggml-small.bin", b"weights" * 100),))
    monkeypatch.setattr(catalog, "_GGML_MODELS", (item,))
    return item


def test_installing_downloads_verifies_and_records(manager, offered):
    folder = manager.install(offered.key)

    assert (folder / "ggml-small.bin").read_bytes() == b"weights" * 100
    assert manager.is_installed(offered.key)
    assert manager.verify(offered.key) == []
    assert [item.name for item in folder.iterdir()] == ["ggml-small.bin"]
    assert json.loads(store.manifest_path().read_text("utf-8"))[offered.key]["revision"] == offered.revision


def test_verify_finds_a_file_that_changed(manager, offered):
    folder = manager.install(offered.key)
    (folder / "ggml-small.bin").write_bytes(b"w3ights" * 100)

    assert manager.is_installed(offered.key)  # same size, so only a close look tells
    assert manager.verify(offered.key) == ["ggml-small.bin"]


def test_a_cancelled_install_can_be_continued_or_discarded(manager, offered):
    staging = manager._staging(offered)
    with pytest.raises(DownloadCancelled):
        manager.install(offered.key, is_cancelled=lambda: True)
    assert not manager.is_installed(offered.key)
    assert not staging.exists()  # nothing had arrived yet

    staging.mkdir()
    (staging / "ggml-small.bin.part").write_bytes(b"weights" * 50)
    assert manager.status(offered.key).partial > 0
    manager.discard_partial(offered.key)
    assert manager.status(offered.key).partial == 0


def test_a_failed_install_leaves_the_working_copy_alone(manager, offered, server):
    folder = manager.install(offered.key)
    server.routes["/ggml-small.bin"] = lambda request: request.reply(200, b"evil")

    with pytest.raises(DownloadError):
        manager.install(offered.key)
    assert (folder / "ggml-small.bin").read_bytes() == b"weights" * 100


@pytest.mark.skipif(not process.IS_WINDOWS, reason="other systems rename folders with open files")
def test_replacing_something_in_use_leaves_both_copies_alone(manager, offered, server):
    folder = manager.install(offered.key)
    with (folder / "ggml-small.bin").open("rb"), pytest.raises(RuntimeError, match="is in use"):
        manager.install(offered.key)

    assert manager.is_installed(offered.key)
    requests = len(server.requests)
    manager.install(offered.key)  # what had been downloaded is still there
    assert len(server.requests) == requests
    assert sorted(item.name for item in folder.parent.iterdir()) == [folder.name]


def test_a_full_disk_is_noticed_before_downloading(manager, offered, monkeypatch, server):
    monkeypatch.setattr(store, "free_space", lambda path=None: 10)

    with pytest.raises(DownloadError, match="free"):
        manager.install(offered.key)
    assert server.requests == []


def test_retired_components_are_not_installed(manager):
    with pytest.raises(ValueError, match="no longer offered"):
        manager.install("model:tiny")
    with pytest.raises(ValueError, match="Unknown component"):
        manager.install("model:nope")


def test_the_engine_is_put_together_from_official_archives(manager, server, windows, monkeypatch, tmp_path):
    def archive(name: str, *members: str) -> bytes:
        path = tmp_path / name
        with zipfile.ZipFile(path, "w") as bundle:
            for member in members:
                bundle.writestr(member, member)
        return path.read_bytes()

    whisper = archive("w.zip", "Release/whisper-cli.exe", "Release/whisper.dll", "Release/bench.exe")
    llama = archive("l.zip", "llama-server.exe", "ggml.dll", "ggml-base.dll", "llama-quantize.exe")
    engine = replace(
        catalog.engine_component(),
        files=(
            _served(server, "w.zip", whisper, is_archive=True, members=("whisper-cli.exe", "whisper.dll")),
            _served(server, "l.zip", llama, is_archive=True, members=("llama-server.exe", "ggml*.dll")),
            _served(server, "vad.bin", b"detector"),
        ),
    )
    monkeypatch.setattr(catalog, "_ENGINE_WINDOWS", engine)
    monkeypatch.setattr(manager_module.hardware, "engine_devices", _Devices(("AMD Radeon RX 6900 XT",)))

    folder = manager.install(engine.key)

    names = {item.name for item in folder.iterdir()}
    assert {"whisper-cli.exe", "whisper.dll", "llama-server.exe", "ggml.dll", "ggml-base.dll", "vad.bin"} <= names
    assert not {"bench.exe", "llama-quantize.exe", "w.zip", "_download"} & names
    assert manager.status(engine.key).version == "AMD Radeon RX 6900 XT"
    # The archives are gone, so what came out of them was noted down.
    assert manager.verify(engine.key) == []
    (folder / "ggml.dll").write_bytes(b"changed")
    assert manager.verify(engine.key) == ["ggml.dll"]
    del manager._manifest()[engine.key]["unpacked"]  # as version 2 left it
    assert manager.verify(engine.key) is None


class _Devices:
    """Stands in for asking the engine which cards it sees."""

    def __init__(self, answer):
        self.answer = answer

    def __call__(self, _server):
        return self.answer

    def cache_clear(self):
        pass


def test_uninstall_removes_everything(manager, offered):
    folder = manager.install(offered.key)
    manager.uninstall(offered.key)

    assert not folder.exists()
    assert offered.key not in json.loads(store.manifest_path().read_text("utf-8"))
    with pytest.raises(ValueError):
        manager.uninstall("model:nope")


# -- models found through search -------------------------------------------


def _own_model(manager):
    item = catalog.custom_model(REPO, name="Mine", engine=CT2)
    folder = manager.install_path(item)
    folder.mkdir(parents=True)
    (folder / "config.json").write_text("{}", encoding="utf-8")
    (folder / "model.bin").write_bytes(b"0" * 16)
    manager._record(item.key, folder, component=item)
    manager.refresh()
    return item, folder


def test_an_own_model_survives_a_restart(manager):
    item, folder = _own_model(manager)

    assert [found.repo_id for found in manager.custom_components()] == [REPO]
    assert item.key in [found.key for found in manager.usable_models()]
    for name in (REPO, item.key, item.model_alias):
        assert manager.speech_model(name).path == str(folder)

    manager.uninstall(item.key)
    assert manager.custom_components() == []


def test_an_unfinished_own_model_is_not_forgotten(manager, server, monkeypatch):
    monkeypatch.setattr("jp2subs.runtime.download._RETRY_DELAYS", (0, 0, 0))
    server.routes["/model.bin"] = lambda request: request.reply(200, b"0" * 900)
    files = tuple(RemoteFile(name, f"{server.url}/{name}", size) for name, size in (("config.json", 0), ("model.bin", 900)))
    item = catalog.custom_model(REPO, name="Mine", engine=CT2, files=files)
    with pytest.raises(DownloadError):
        manager.install(item.key, component=item)  # config.json is not there
    assert manager.custom_components() == []

    (manager._staging(item)).mkdir(parents=True)
    with pytest.raises(DownloadCancelled):
        monkeypatch.setattr(manager, "_arrived", lambda item: 400)
        manager.install(item.key, component=item, is_cancelled=lambda: True)
    assert manager._staging(item) in store.own_folders(store.data_dir())  # it travels to another drive as well
    manager.refresh()  # a restart
    assert [found.name for found in manager.custom_components()] == ["Mine"]
    assert manager.status(item.key).partial == 400 and not manager.status(item.key).installed
    manager.discard_partial(item.key)
    assert manager.custom_components() == [] and not manager._staging(item).exists()


def test_a_repository_is_pinned_to_what_it_holds_now(manager, monkeypatch):
    answer = {
        "sha": "abc123",
        "siblings": [
            {"rfilename": "README.md", "size": 10},
            {"rfilename": "config.json", "size": 5},
            {"rfilename": "model.bin", "size": 900, "lfs": {"sha256": "f" * 64}},
        ],
    }
    monkeypatch.setattr(manager_module, "fetch_json", lambda url: answer)
    item = manager.describe_repository(REPO)

    assert [file.name for file in item.files] == ["config.json", "model.bin"]
    assert item.files[1].sha256 == "f" * 64
    assert all("/resolve/abc123/" in file.url for file in item.files)

    monkeypatch.setattr(manager_module, "fetch_json", lambda url: {"siblings": [{"rfilename": "model.safetensors"}]})
    with pytest.raises(DownloadError, match="no Whisper model"):
        manager.describe_repository(REPO)


def test_which_files_make_a_model():
    def names(*files):
        engine, chosen = choose_model_files([{"rfilename": name} for name in files])
        return engine, [entry["rfilename"] for entry in chosen]

    assert names("model.bin", "config.json", "vocabulary.json", "x.png") == (CT2, ["model.bin", "config.json", "vocabulary.json"])
    # Several precisions in one repository: the one that keeps the accuracy at a third of the size.
    assert names("ggml-ja.bin", "ggml-ja-q5_0.bin", "ggml-ja-q8_0.bin") == (GGML, ["ggml-ja-q5_0.bin"])
    assert names("ggml-ja.bin", "ggml-ja-encoder.mlmodelc.bin") == (GGML, ["ggml-ja.bin"])
    assert names("pytorch_model.bin") == ("", [])


def test_a_yanked_wheel_is_not_used(monkeypatch):
    pinned = RemoteFile("lib-1.0-py3-none-win_amd64.whl", "", 5, "a" * 64)
    entry = {"filename": pinned.name, "url": "https://files.example/lib.whl"}
    monkeypatch.setattr(manager_module, "fetch_json", lambda url: {"urls": [entry]})
    assert manager_module._wheel("lib", "1.0", pinned).url == entry["url"]

    entry["yanked"] = True
    with pytest.raises(DownloadError, match="not available"):
        manager_module._wheel("lib", "1.0", pinned)


def test_only_what_is_used_of_ffmpeg_is_kept(tmp_path):
    for name in ("bin/ffmpeg.exe", "bin/ffprobe.exe", "bin/ffplay.exe", "bin/avcodec-62.dll", "doc/ffmpeg.html", "LICENSE.txt"):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"0")
    manager_module._prune_ffmpeg(tmp_path)

    left = sorted(item.name for item in tmp_path.rglob("*") if item.is_file())
    assert left == ["LICENSE.txt", "avcodec-62.dll", "ffmpeg.exe", "ffprobe.exe"]
    assert not (tmp_path / "doc").exists()
