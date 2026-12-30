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


def _installed_model(root, alias="small", *, listed=True):
    model_dir = root / "models" / alias
    model_dir.mkdir(parents=True)
    (model_dir / "config.json").write_text("{}", encoding="utf-8")
    (model_dir / "model.bin").write_bytes(b"0" * 64)
    if listed:
        _list(root, f"models/{alias}")
    return model_dir


def _list(root, *places):
    """Add to the app's list of what it installed in *root*."""

    entries = {place: {"path": str(root / place)} for place in places}
    store.write_manifest({**store.read_manifest(root), **entries}, root)


def _use(folder):
    """Make *folder* the one in use, whatever is in it. Version 2 took any."""

    store.location_file().parent.mkdir(parents=True, exist_ok=True)
    store.location_file().write_text(json.dumps({"data_dir": str(folder)}), encoding="utf-8")


def _files(root):
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}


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
    (_installed_model(source) / "model.bin").write_bytes(b"x" * 200)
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
    (source / "tools" / "ffmpeg").mkdir(parents=True)
    (source / "tools" / "ffmpeg" / "ffmpeg.exe").write_bytes(b"0")
    _list(source, "tools/ffmpeg")
    for alias in ("medium", "small"):  # as on another drive: the files have to be copied
        (target / "models" / alias).mkdir(parents=True)
    real, moved = store._copy, []

    def unplugged(item, destination):
        if len(moved) == 2:
            store._half_copied(destination).write_bytes(b"half")
            raise OSError("The device is not ready")
        moved.append(item)
        yield from real(item, destination)

    monkeypatch.setattr(store, "_copy", unplugged)
    with pytest.raises(OSError, match="not ready"):
        store.set_data_dir(target, move_existing=True)
    # The old folder is still the one in use, and complete.
    assert store.data_dir() == source
    assert len(list(source.rglob("model.bin"))) == 2 and (source / "tools" / "ffmpeg" / "ffmpeg.exe").exists()

    monkeypatch.setattr(store, "_copy", real)
    store.remove_path(source / "tools" / "ffmpeg")
    store.set_data_dir(target, move_existing=True)
    assert {path.stat().st_size for path in target.rglob("model.bin")} == {64}
    assert len(list(target.rglob("*.*"))) == 5 and not source.exists()


@pytest.mark.skipif(os.name != "nt", reason="other systems delete files that are open")
def test_a_library_in_use_does_not_stop_the_move(sandbox):
    source, target = store.data_dir(), sandbox / "disk-d" / "jp2subs"
    _installed_model(source)
    (source / "tools" / "cuda").mkdir(parents=True)
    _list(source, "tools/cuda")
    with (source / "tools" / "cuda" / "cublas.dll").open("wb") as library:
        library.write(b"0" * 10)
        library.flush()
        done = store.set_data_dir(target, move_existing=True)

        assert store.data_dir() == target and done.in_use == [source / "tools" / "cuda" / "cublas.dll"]
        assert f"1 file(s) were in use and are still in {source}" in done.remarks()[0]
        assert (target / "tools" / "cuda" / "cublas.dll").stat().st_size == 10
        assert (target / "models" / "small" / "model.bin").exists()
        # The rest is gone, and the way back is open.
        assert _files(source) == {"components.json", "tools/cuda/cublas.dll"}
        assert list(store.read_manifest(source)) == ["tools/cuda"] and store.validate_location(source) == ""


@pytest.mark.parametrize("link_is", ["current", "target"])
def test_one_folder_under_two_names_is_not_emptied(sandbox, make_link, link_is):
    real, link = sandbox / "disk-d" / "jp2subs", sandbox / "link"
    model = _installed_model(real)
    make_link(link, real)
    current, target = (link, real) if link_is == "current" else (real, link)
    _use(current)

    store.set_data_dir(target, move_existing=True)
    assert store.data_dir() == target
    assert (model / "model.bin").stat().st_size == 64 and (model / "config.json").exists()


def test_two_shares_of_a_nas_are_one_folder(sandbox, make_link, monkeypatch):
    # The home folder and the folder of all homes, with a serial number each.
    real, share = sandbox / "home" / "jp2subs", sandbox / "homes"
    _installed_model(real)
    make_link(share, real)
    _use(real)
    monkeypatch.setattr(store.Path, "samefile", lambda left, right: str(left) == str(right))
    monkeypatch.setattr(store.Path, "resolve", lambda path, strict=False: path)

    assert store.same_place(real, share) and not store.same_place(real, sandbox)
    store.set_data_dir(share, move_existing=True)
    assert _files(real) == {"components.json", "models/small/config.json", "models/small/model.bin"}


@pytest.mark.parametrize("place", ["models", "models/small", "models/ggml/small"])
@pytest.mark.parametrize("same_drive", [True, False])
def test_files_behind_a_link_are_copied_and_never_deleted(sandbox, make_link, monkeypatch, place, same_drive):
    # One folder of models that several programs share, reached through a link.
    source, target, shared = store.data_dir(), sandbox / "disk-d" / "jp2subs", sandbox / "shared"
    own = "models/ggml/small" if "ggml" in place else "models/small"
    (source / own).parent.mkdir(parents=True)
    behind = shared / Path(own).relative_to(place)
    behind.mkdir(parents=True)
    (behind / "model.bin").write_bytes(b"0" * 64)
    (shared / "other.bin").write_bytes(b"theirs")
    if place == "models":
        (source / "models").rmdir()
    make_link(source / place, shared)
    _list(source, own)
    if not same_drive:
        monkeypatch.setattr(store.Path, "rename", _another_drive)
    before = _files(shared)

    done = store.set_data_dir(target, move_existing=True)

    assert _files(shared) == before
    assert (target / own / "model.bin").stat().st_size == 64 and not store._is_link(target / own)
    # Said, still on the old list, and so no obstacle on the way back.
    assert done.kept == [source / own] and str(source / own) in done.remarks()[0]
    assert store.validate_location(source) == ""
    store.set_data_dir(source, move_existing=True)
    assert _files(shared) == before and (source / own / "model.bin").stat().st_size == 64


def _another_drive(path, target):
    raise OSError(17, "The system cannot move the file to a different disk drive")


def test_a_new_folder_that_leads_back_to_the_old_one_loses_nothing(sandbox, make_link):
    source, target = store.data_dir(), sandbox / "disk-d" / "jp2subs"
    model = _installed_model(source)
    make_link(target / "models", source / "models")
    _list(target, "models/small")

    store.set_data_dir(target, move_existing=True)

    assert _files(model) == {"config.json", "model.bin"} and store.used_space() == 66


def test_the_old_folder_stays_in_use_when_the_new_one_cannot_be_noted(sandbox, monkeypatch):
    model = _installed_model(store.data_dir())

    def refused(target):
        raise PermissionError("data_location.json")

    monkeypatch.setattr(store, "_remember", refused)
    with pytest.raises(PermissionError):
        store.set_data_dir(sandbox / "disk-d" / "jp2subs", move_existing=True)
    assert _files(model) == {"config.json", "model.bin"} and store.used_space() == 66


@pytest.mark.parametrize("move", [True, False])
def test_a_folder_that_cannot_be_used_is_not_switched_to(sandbox, monkeypatch, move):
    # Windows calls every folder writable until something is written.
    model = _installed_model(store.data_dir())
    old, target = store.data_dir(), sandbox / "program files" / "jp2subs"
    real = store.Path.mkdir

    def denied(path, *args, **options):
        if "program files" in str(path) and path.name != "program files":
            raise PermissionError(13, "Access is denied")
        return real(path, *args, **options)

    target.parent.mkdir()
    monkeypatch.setattr(store.Path, "mkdir", denied)
    assert "not writable" in store.validate_location(target)
    monkeypatch.setattr(store, "validate_location", lambda path: "")
    with pytest.raises(PermissionError):
        store.set_data_dir(target, move_existing=move)
    assert store.data_dir() == old and _files(model) == {"config.json", "model.bin"}


def test_nothing_in_the_new_folder_is_overwritten(sandbox):
    # Chosen in version 2, which took any folder, and left with "Start fresh".
    source, target = store.data_dir(), sandbox / "AI"
    _installed_model(target, "medium")
    own = target / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe"
    for path, text in ((own, b"theirs"), (source / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe", b"ours")):
        path.parent.mkdir(parents=True)
        path.write_bytes(text)
    model = _installed_model(source)
    _list(source, "tools/ffmpeg")

    with pytest.raises(ValueError, match="does not come from this app"):
        store.set_data_dir(target, move_existing=True)
    assert own.read_bytes() == b"theirs" and _files(model) == {"config.json", "model.bin"}
    assert store.data_dir() == source and list(store.read_manifest(target)) == ["models/medium"]


def test_a_forced_folder_is_not_emptied(sandbox, monkeypatch):
    stick = sandbox / "stick"
    model = _installed_model(stick)
    monkeypatch.setenv(store.ENV_DATA_DIR, str(stick))
    with pytest.raises(ValueError, match="wins over any saved folder"):
        store.set_data_dir(sandbox / "disk-d" / "jp2subs", move_existing=True)
    assert _files(model) == {"config.json", "model.bin"}


def test_what_the_list_lost_still_comes_along(sandbox, windows, install):
    # Version 2 copied one list over another when folders were joined.
    _use(sandbox / "AI")
    manager = ComponentManager()
    folders = {key: install(key) for key in ("model:small", "ggml:small", "translate:hy-mt3-1.8b", "engine:ggml")}
    manager._record("model:small", folders["model:small"])
    assert manager.total_size() == sum(map(store.dir_size, folders.values()))
    old, target = store.data_dir(), sandbox / "disk-d" / "jp2subs"

    done = manager.relocate(target, move=True)

    assert all(manager.is_installed(key) for key in folders) and store.data_dir() == target
    assert set(store.read_manifest()) == set(folders)
    # It may be somebody else's, so it stays where it was as well.
    assert set(done.kept) == {folder for key, folder in folders.items() if key != "model:small"}
    assert not (old / "models" / "small").exists() and (old / "tools" / "engine").is_dir()
    # The folder can be used again, for a fresh start.
    assert store.validate_location(old) == ""
    # In the standard folder everything is the app's, on the list or not.
    manager.relocate(None, move=True)
    store.write_manifest({})
    done = manager.relocate(sandbox / "disk-e" / "jp2subs", move=True)
    assert done.remarks() == [] and all(manager.is_installed(key) for key in folders)
    assert set(store.read_manifest()) == set(folders) and not store.default_data_dir().exists()


def test_another_window_does_not_take_entries_off_the_list(sandbox, install):
    first, second = ComponentManager(), ComponentManager()
    assert first._manifest() == {}
    second._record("model:small", install("model:small"))
    first._record("ggml:small", install("ggml:small"))
    assert set(store.read_manifest()) == {"model:small", "ggml:small"}
    second._forget("ggml:small")
    assert set(store.read_manifest()) == {"model:small"}


def test_a_list_that_cannot_be_read_right_now_is_not_replaced(sandbox, monkeypatch):
    _installed_model(store.data_dir())
    before = store.manifest_path().read_text("utf-8")
    real = store.Path.read_bytes

    def busy(path):
        if path.name == store.MANIFEST:
            raise PermissionError(13, "in use")
        return real(path)

    with monkeypatch.context() as locked:
        locked.setattr(store.Path, "read_bytes", busy)
        with pytest.raises(PermissionError):
            store.change_manifest("model:medium", {"path": "x"})
    assert store.manifest_path().read_text("utf-8") == before


def test_a_copy_is_on_the_disk_before_the_original_goes(sandbox, monkeypatch):
    source, target = store.data_dir(), sandbox / "disk-d" / "jp2subs"
    model = _installed_model(source)
    (model / "config.json").chmod(0o444)  # cannot be opened for writing, and neither can its copy
    monkeypatch.setattr(store.Path, "rename", _another_drive)
    real, flushed = os.fsync, []
    monkeypatch.setattr(store.os, "fsync", lambda handle: (flushed.append(os.fstat(handle).st_size), real(handle)))

    store.set_data_dir(target, move_existing=True)

    assert 64 in flushed
    assert _files(target / "models" / "small") == {"config.json", "model.bin"}


def test_the_old_folder_is_complete_until_the_new_one_is_in_use(sandbox, windows, install, monkeypatch):
    # Closed in the task manager while the one that has to be copied is on its way.
    _use(sandbox / "AI")
    manager = ComponentManager()
    folders = {key: install(key) for key in ("model:small", "engine:ggml", "ggml:small")}
    for key in ("model:small", "engine:ggml"):
        manager._record(key, folders[key])
    monkeypatch.setattr(store._Move, "undo", lambda self: None)
    with monkeypatch.context() as interrupted:
        interrupted.setattr(store, "_copy", lambda item, place: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            manager.relocate(sandbox / "disk-d" / "jp2subs", move=True)
    assert store.data_dir() == sandbox / "AI" and all(manager.is_installed(key) for key in folders)
    manager.relocate(sandbox / "disk-d" / "jp2subs", move=True)
    assert all(manager.is_installed(key) for key in folders)


def test_half_a_copy_does_not_take_the_room_for_a_whole_one(sandbox, monkeypatch):
    model = _installed_model(store.data_dir())
    target = sandbox / "disk-d" / "jp2subs"
    half = store._half_copied(target / "models" / "small" / "model.bin")
    half.parent.mkdir(parents=True)
    half.write_bytes(b"0" * 50)
    _list(target, "models/small")
    monkeypatch.setattr(store, "free_space", lambda path=None: 100 - (50 if half.exists() else 0))

    store.set_data_dir(target, move_existing=True)
    assert _files(target / "models" / "small") == {"config.json", "model.bin"} and not model.exists()


def test_the_way_back_to_the_standard_folder_is_always_open(sandbox):
    standard = store.default_data_dir()
    _use(sandbox / "AI")
    (standard / "models" / "mine").mkdir(parents=True)
    (standard / "models" / "mine" / "notes.txt").write_text("mine", encoding="utf-8")
    assert store.validate_location(standard) == ""
    store.set_data_dir(None, move_existing=True)
    assert store.data_dir() == standard and (standard / "models" / "mine" / "notes.txt").exists()


def test_a_download_that_version_2_left_unfinished_comes_along(sandbox, small_catalog):
    # It was not on the list and had no note in it.
    _use(sandbox / "AI")
    manager = ComponentManager()
    item = catalog.component("model:large-v3")
    manager._staging(item).mkdir(parents=True)
    (manager._staging(item) / "model.bin.part").write_bytes(b"0" * 10)
    _installed_model(store.data_dir())
    assert store.used_space() == 76

    manager.relocate(sandbox / "disk-d" / "jp2subs", move=True)
    assert manager.status(item.key).partial == 10 and not (sandbox / "AI").exists()


def test_a_first_download_that_is_not_finished_comes_along(sandbox, small_catalog):
    manager = ComponentManager()
    item = catalog.component("model:small")
    store.ensure_dirs()
    manager._prepare_staging(item, manager._staging(item))
    (manager._staging(item) / "model.bin.part").write_bytes(b"0" * 10)
    old = store.data_dir()
    assert store.used_space() > 10 and store.looks_like_data_dir(old)

    store.set_data_dir(sandbox / "disk-d" / "jp2subs", move_existing=True)
    assert manager._arrived(item) == 10 and not old.exists()


def test_a_list_that_was_cut_off_is_put_together_again(sandbox, small_catalog):
    # Version 2 wrote it in place. By name alone, but only then.
    _installed_model(store.data_dir())
    _installed_model(store.data_dir(), "checkpoints", listed=False)
    store.manifest_path().write_text('{"model:small": {"pa', encoding="utf-8")
    assert store.used_space() == 66 and list(store.read_manifest()) == ["model:small"]

    other = sandbox / "web project"
    _installed_model(other)
    store.write_manifest({"style": "of a web project"}, other)
    assert store.own_folders(other) == [] and store.read_manifest(other) == {}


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
    _use(shared)
    assert store.used_space() == 66

    store.set_data_dir(sandbox / "disk-d" / "jp2subs", move_existing=True)

    assert sorted(path.name for path in shared.rglob("*")) == ["notes.txt", "output", "picture.png"]
    assert (store.models_dir() / "small" / "model.bin").exists()


def test_models_of_another_program_stay_where_they_are(sandbox):
    # D:\\AI with nothing but "models" in it passed for ours in version 2.
    shared = sandbox / "AI"
    _installed_model(shared, "owner__own-model")
    # Also under names that the app uses itself.
    theirs = ["models/checkpoints/a", "models/large-v3/model.bin", "models/ggml/mine.bin", "tools/ffmpeg/bin/ffmpeg.exe",
              "tools/engine.old/a.dll", "models/x.incomplete/a", "cache/huggingface/a"]  # fmt: skip
    for name in theirs:
        (shared / name).parent.mkdir(parents=True, exist_ok=True)
        (shared / name).write_bytes(b"0")
    _use(shared)
    assert store.used_space() == 66

    store.set_data_dir(sandbox / "disk-d" / "jp2subs", move_existing=True)

    assert _files(shared) == set(theirs)
    assert [path.name for path in store.models_dir().iterdir()] == ["owner__own-model"]


def test_moving_into_a_folder_used_before_keeps_what_it_lists(sandbox):
    target = sandbox / "disk-d" / "jp2subs"
    older = _installed_model(target, "older")
    _list(target, "models/small")
    small = _installed_model(store.data_dir())

    store.set_data_dir(target, move_existing=True)

    assert store.read_manifest() == {"models/older": {"path": str(older)}, "models/small": {"path": str(small)}}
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
