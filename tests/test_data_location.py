"""Choosing where models and tools are installed."""
import json
import os
from pathlib import Path

import pytest

from jp2subs import diagnostics
from jp2subs.runtime import catalog, store
from jp2subs.runtime.manager import ComponentManager


@pytest.fixture
def sandbox(monkeypatch, tmp_path):
    """A fake profile: a config folder for the pointer, and a default data dir."""

    monkeypatch.delenv(store.ENV_DATA_DIR, raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "config"))
    monkeypatch.setattr(store.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    return tmp_path


def _installed_model(root, alias="small"):
    model_dir = root / "models" / alias
    model_dir.mkdir(parents=True)
    (model_dir / "config.json").write_text("{}", encoding="utf-8")
    (model_dir / "model.bin").write_bytes(b"0" * 64)
    return model_dir


def test_default_location_is_used_without_a_pointer(sandbox):
    assert store.data_dir() == sandbox / "share" / "jp2subs"
    assert store.configured_data_dir() is None
    assert not store.is_custom_location()


def test_pointer_file_moves_every_derived_path(sandbox):
    target = sandbox / "disk-d" / "jp2subs"

    store.set_data_dir(target)

    assert store.data_dir() == target
    assert store.models_dir() == target / "models"
    assert store.tools_dir() == target / "tools"
    assert store.manifest_path() == target / "components.json"
    assert store.is_custom_location()
    assert store.models_dir().is_dir()


def test_pointer_file_is_readable_json(sandbox):
    target = sandbox / "disk-d" / "jp2subs"

    store.set_data_dir(target)

    payload = json.loads(store.location_file().read_text(encoding="utf-8-sig"))
    assert payload == {"data_dir": str(target)}


def test_env_override_wins_over_the_saved_folder(sandbox, monkeypatch):
    store.set_data_dir(sandbox / "disk-d" / "jp2subs")
    monkeypatch.setenv(store.ENV_DATA_DIR, str(sandbox / "portable"))

    assert store.data_dir() == sandbox / "portable"
    assert store.env_override() == sandbox / "portable"


def test_going_back_to_the_default_removes_the_pointer(sandbox):
    store.set_data_dir(sandbox / "disk-d" / "jp2subs")

    store.set_data_dir(None)

    assert not store.location_file().exists()
    assert store.data_dir() == store.default_data_dir()


def test_a_broken_pointer_falls_back_to_the_default(sandbox):
    pointer = store.location_file()
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text("{ not json", encoding="utf-8")

    assert store.data_dir() == store.default_data_dir()


def test_switching_folders_carries_the_downloads_across(sandbox):
    _installed_model(store.data_dir())
    old = store.data_dir()
    target = sandbox / "disk-d" / "jp2subs"

    store.set_data_dir(target, move_existing=True)

    assert (target / "models" / "small" / "model.bin").read_bytes() == b"0" * 64
    assert not old.exists()


def test_switching_folders_can_leave_the_downloads_behind(sandbox):
    _installed_model(store.data_dir())
    old = store.data_dir()

    store.set_data_dir(sandbox / "disk-d" / "jp2subs", move_existing=False)

    assert (old / "models" / "small" / "model.bin").exists()
    assert not (store.data_dir() / "models" / "small").exists()


def test_across_drives_the_files_go_one_by_one(sandbox):
    source, target = store.data_dir(), sandbox / "disk-d" / "jp2subs"
    (source / "models" / "small").mkdir(parents=True)
    (source / "models" / "small" / "model.bin").write_bytes(b"x" * 200)
    (source / "components.json").write_text("{}", encoding="utf-8")
    # A folder of the same name makes the fast rename impossible, forcing the copy loop.
    (target / "models" / "small").mkdir(parents=True)

    seen = []
    store.set_data_dir(target, move_existing=True, on_progress=lambda done, total, name: seen.append((done, total)))

    assert (target / "models" / "small" / "model.bin").read_bytes() == b"x" * 200
    assert not source.exists()
    assert seen and seen[-1][0] == seen[-1][1] > 0


def test_an_interrupted_move_can_be_run_again(sandbox, monkeypatch):
    source, target = store.data_dir(), sandbox / "disk-d" / "jp2subs"
    for alias in ("medium", "small"):
        _installed_model(source, alias)
    store.write_manifest({"model:small": {"path": "x"}})
    (source / "tools" / "ffmpeg").mkdir(parents=True)
    (source / "tools" / "ffmpeg" / "ffmpeg.exe").write_bytes(b"0")
    for alias in ("medium", "small"):  # as on another drive: the files have to be copied
        (target / "models" / alias).mkdir(parents=True)
    real, moved = store.shutil.copy2, []

    def unplugged(item, destination):
        if len(moved) == 2:
            Path(destination).write_bytes(b"half")
            raise OSError("The device is not ready")
        moved.append(real(item, destination))

    monkeypatch.setattr(store.shutil, "copy2", unplugged)
    with pytest.raises(OSError, match="not ready"):
        store.set_data_dir(target, move_existing=True)
    # The old folder is still the one in use, and complete.
    assert store.data_dir() == source
    assert len(list(source.rglob("model.bin"))) == 2 and (source / "tools" / "ffmpeg" / "ffmpeg.exe").exists()

    monkeypatch.setattr(store.shutil, "copy2", real)
    store.remove_path(source / "tools" / "ffmpeg")
    store.set_data_dir(target, move_existing=True)
    assert {path.stat().st_size for path in target.rglob("model.bin")} == {64}
    assert len(list(target.rglob("*.*"))) == 5 and not source.exists()


@pytest.mark.skipif(os.name != "nt", reason="other systems delete files that are open")
def test_a_library_in_use_does_not_stop_the_move(sandbox):
    source, target = store.data_dir(), sandbox / "disk-d" / "jp2subs"
    _installed_model(source)
    (source / "tools" / "cuda").mkdir(parents=True)
    with (source / "tools" / "cuda" / "cublas.dll").open("wb") as library:
        library.write(b"0" * 10)
        library.flush()
        store.set_data_dir(target, move_existing=True)

        assert store.data_dir() == target
        assert (target / "tools" / "cuda" / "cublas.dll").stat().st_size == 10
        assert (target / "models" / "small" / "model.bin").exists()
        assert [path.name for path in source.rglob("*") if path.is_file()] == ["cublas.dll"]


@pytest.mark.parametrize("link_is", ["current", "target"])
def test_one_folder_under_two_names_is_not_emptied(sandbox, link_is):
    real, link = sandbox / "disk-d" / "jp2subs", sandbox / "link"
    model = _installed_model(real)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(real), str(link))
    else:
        link.symlink_to(real, target_is_directory=True)
    current, target = (link, real) if link_is == "current" else (real, link)
    store.location_file().parent.mkdir(parents=True, exist_ok=True)
    store.location_file().write_text(json.dumps({"data_dir": str(current)}), encoding="utf-8")

    store.set_data_dir(target, move_existing=True)
    assert store.data_dir() == target
    assert (model / "model.bin").stat().st_size == 64 and (model / "config.json").exists()


def test_a_drive_without_room_is_noticed_first(sandbox, monkeypatch):
    _installed_model(store.data_dir())
    target = sandbox / "disk-d" / "jp2subs"
    (target / "models" / "small").mkdir(parents=True)
    monkeypatch.setattr(store, "free_space", lambda path=None: 10)

    with pytest.raises(ValueError, match="only 10 B is free"):
        store.set_data_dir(target, move_existing=True)
    assert list(target.rglob("*.bin")) == []


def test_moving_leaves_everything_else_in_the_folder_alone(sandbox):
    # The installer of version 2 let people pick a folder that was already in use.
    shared = sandbox / "ComfyUI"
    _installed_model(shared)
    (shared / "output").mkdir()
    (shared / "output" / "picture.png").write_bytes(b"mine")
    (shared / "notes.txt").write_text("mine", encoding="utf-8")
    store.write_manifest({"model:small": {"path": "x"}}, shared)
    store.location_file().parent.mkdir(parents=True, exist_ok=True)
    store.location_file().write_text(json.dumps({"data_dir": str(shared)}), encoding="utf-8")
    assert store.used_space() == 66

    store.set_data_dir(sandbox / "disk-d" / "jp2subs", move_existing=True)

    assert sorted(path.name for path in shared.rglob("*")) == ["notes.txt", "output", "picture.png"]
    assert (store.models_dir() / "small" / "model.bin").exists()


def test_models_of_another_program_stay_where_they_are(sandbox):
    # D:\\AI with nothing but "models" in it passed for ours in version 2.
    shared = sandbox / "AI"
    _installed_model(shared, "owner__own-model")
    _installed_model(shared, "checkpoints")
    (shared / "tools" / "blender").mkdir(parents=True)
    (shared / "tools" / "blender" / "blender.exe").write_bytes(b"0")
    store.write_manifest({"model:hf:owner/own-model": {"path": str(shared / "models" / "owner__own-model")}}, shared)
    store.location_file().parent.mkdir(parents=True, exist_ok=True)
    store.location_file().write_text(json.dumps({"data_dir": str(shared)}), encoding="utf-8")
    assert store.used_space() == 66

    store.set_data_dir(sandbox / "disk-d" / "jp2subs", move_existing=True)

    left = {path.relative_to(shared).as_posix() for path in shared.rglob("*") if path.is_file()}
    assert left == {"models/checkpoints/config.json", "models/checkpoints/model.bin", "tools/blender/blender.exe"}
    assert [path.name for path in store.models_dir().iterdir()] == ["owner__own-model"]


def test_moving_into_a_folder_used_before_keeps_what_it_lists(sandbox):
    target = sandbox / "disk-d" / "jp2subs"
    _installed_model(target, "older")
    store.write_manifest({"model:older": {"path": "a"}, "model:small": {"path": "b"}}, target)
    _installed_model(store.data_dir())
    store.write_manifest({"model:small": {"path": "c"}})

    store.set_data_dir(target, move_existing=True)

    assert store.read_manifest() == {"model:older": {"path": "a"}, "model:small": {"path": "c"}}
    assert (target / "models" / "older").is_dir() and (target / "models" / "small").is_dir()


def test_an_unplugged_drive_is_not_taken_for_a_fresh_start(sandbox, monkeypatch):
    assert store.unreachable() == ""
    monkeypatch.setattr(store, "data_dir", lambda: sandbox / "models")
    monkeypatch.setattr(store.Path, "exists", lambda path: False)

    assert "that drive is not connected" in store.unreachable()
    with pytest.raises(OSError, match="not connected"):
        store.ensure_dirs()
    [folder] = [item for item in diagnostics.checks() if item.name == "Download folder"]
    assert folder.ok is False and "not connected" in folder.fix


def test_validate_location_rejects_a_relative_path(sandbox):
    assert "full path" in store.validate_location("models")


def test_validate_location_rejects_a_file(sandbox):
    target = sandbox / "notes.txt"
    target.write_text("hi", encoding="utf-8")

    assert "not a folder" in store.validate_location(target)


def test_validate_location_rejects_a_folder_holding_other_files(sandbox):
    busy = sandbox / "documents"
    busy.mkdir()
    (busy / "thesis.docx").write_text("mine", encoding="utf-8")

    problem = store.validate_location(busy)

    assert "already holds other files" in problem
    assert str(busy / "jp2subs") in problem


def test_validate_location_accepts_an_existing_component_folder(sandbox):
    target = sandbox / "disk-d" / "jp2subs"
    (target / "models").mkdir(parents=True)
    assert store.validate_location(target) == ""

    _installed_model(target)
    store.write_manifest({"model:small": {"path": "x"}}, target)
    assert store.validate_location(target) == ""


@pytest.mark.parametrize("name", ["models/checkpoint.safetensors", "tools/readme.txt", "components.json"])
def test_a_folder_of_another_program_is_not_taken_for_ours(sandbox, name):
    other = sandbox / "other"
    (other / name).parent.mkdir(parents=True)
    # The components.json of a web project, for one.
    (other / name).write_text('{"style": "default", "aliases": {}}', encoding="utf-8")

    assert "already holds other files" in store.validate_location(other)


def test_validate_location_rejects_nesting_inside_the_current_folder(sandbox):
    assert "inside the current one" in store.validate_location(store.data_dir() / "deeper")


def test_validate_location_rejects_a_parent_of_the_current_folder(sandbox):
    store.ensure_dirs()

    assert "contains the current one" in store.validate_location(store.data_dir().parent)


def test_set_data_dir_refuses_an_unusable_folder(sandbox):
    with pytest.raises(ValueError):
        store.set_data_dir("relative/path")


def test_rebase_repoints_the_manifest_after_a_move(sandbox, small_catalog):
    manager = ComponentManager()
    (_installed_model(store.data_dir()) / "model.bin").write_bytes(b"0" * 16)
    manager._record("model:small", store.data_dir() / "models" / "small")
    target = sandbox / "disk-d" / "jp2subs"

    store.set_data_dir(target, move_existing=True)
    manager.rebase()

    recorded = json.loads(store.manifest_path().read_text(encoding="utf-8"))
    assert recorded["model:small"]["path"] == str(target / "models" / "small")
    assert manager.is_installed("model:small")
    assert manager.speech_model("small").path == str(manager.install_path(catalog.component("model:small")))
