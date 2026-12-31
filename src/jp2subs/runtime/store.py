"""Filesystem layout for downloaded components.

Large payloads (multi-gigabyte Whisper models, ffmpeg, CUDA libraries) live in
the machine-local data directory rather than the roaming config directory, so
they never get synced across a domain profile.

The user is not stuck with that default. :func:`set_data_dir` records any
folder they pick — typically a roomier second disk — in a small pointer file
next to ``config.toml``, and every path below follows it. Resolution order is
``JP2SUBS_DATA_DIR`` (for portable runs and tests), then the pointer file,
then the per-platform default.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

ENV_DATA_DIR = "JP2SUBS_DATA_DIR"

#: Written next to ``config.toml`` so the Windows installer can seed it too.
LOCATION_FILE = "data_location.json"

#: Reported while a relocation runs: bytes moved, bytes total, current file.
MoveProgress = Callable[[int, int, str], None]

#: The list of what is installed, in the data folder.
MANIFEST = "components.json"
#: Lies in the folder of a download that is not finished and says what it is.
DOWNLOAD_NOTE = ".jp2subs-download"
#: What the app creates in the data folder, and the folders in there that take
#: components. Speech models for faster-whisper lie directly in "models".
_FOLDERS = ("models", "tools", "cache")
_PLACES = ("models", "models/ggml", "models/translation", "tools")
#: Working files. Nothing is lost with them.
_WORKSPACES = ("cache/asr", "cache/updates")
#: A component's folder, at the end of the path that the list has for it.
_PLACE = re.compile(r"(?:^|[\\/])((?:models(?:[\\/](?:ggml|translation))?|tools)[\\/][^\\/]*[^\\/.])$", re.IGNORECASE)


def default_data_dir() -> Path:
    """Where downloads land when the user has not chosen anywhere else."""

    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            return Path(base) / "jp2subs"
        return Path.home() / "AppData" / "Local" / "jp2subs"

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "jp2subs"

    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg) / "jp2subs"
    return Path.home() / ".local" / "share" / "jp2subs"


def env_override() -> Path | None:
    """Folder forced by ``JP2SUBS_DATA_DIR``, which outranks the saved choice."""

    override = os.environ.get(ENV_DATA_DIR)
    return Path(override).expanduser() if override else None


def location_file() -> Path:
    """Pointer file holding the folder the user picked."""

    from ..config import app_config_dir  # local import: config may reach back here

    return app_config_dir() / LOCATION_FILE


def configured_data_dir() -> Path | None:
    """The saved custom folder, or ``None`` when the default is in use."""

    try:
        data = json.loads(location_file().read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):  # not there, edited by hand, or half-written
        return None
    value = str(data.get("data_dir") or "").strip() if isinstance(data, dict) else ""
    return Path(value).expanduser() if value else None


def data_dir() -> Path:
    """Root directory for everything jp2subs downloads."""

    return env_override() or configured_data_dir() or default_data_dir()


def unreachable(folder: Path | None = None) -> str:
    """Why nothing in the folder can be used right now. Empty when it can.

    Without its external disk or network drive the app looks as if nothing had
    ever been installed, and would offer to download it all again.
    """

    folder = folder or data_dir()
    if not folder.anchor or Path(folder.anchor).exists():
        return ""
    return f"Your models are in {folder}, and that drive is not connected. Plug it in, or choose another folder."


def is_custom_location() -> bool:
    return data_dir() != default_data_dir()


def models_dir() -> Path:
    return data_dir() / "models"


def tools_dir() -> Path:
    return data_dir() / "tools"


def cache_dir() -> Path:
    return data_dir() / "cache"


def manifest_path() -> Path:
    return data_dir() / MANIFEST


def _load_manifest(folder: Path, *, certain: bool = False) -> dict[str, dict] | None:
    """The list of what is installed in *folder*, or ``None`` when there is none of ours.

    With *certain*, a list that is there but cannot be read right now is an error.
    """

    try:
        data = json.loads((folder / MANIFEST).read_bytes())
    except OSError as exc:
        if certain and not isinstance(exc, FileNotFoundError):
            raise
        return None
    except ValueError:
        # Version 2 could leave it cut off. What is in the usual places counts
        # as installed then, and the next change writes a complete list again.
        from . import catalog

        found = {item.key: folder / item.place for item in catalog.everything()}
        return {key: {"path": str(path)} for key, path in found.items() if path.is_dir()} or None
    # Other programs have a components.json too, with text at the top level.
    ours = isinstance(data, dict) and all(isinstance(entry, dict) for entry in data.values())
    return data if ours else None


def read_manifest(folder: Path | None = None) -> dict[str, dict]:
    """What is recorded as installed there. Empty when nothing readable is."""

    return _load_manifest(folder or data_dir()) or {}


def write_manifest(entries: dict[str, dict], folder: Path | None = None) -> None:
    from .download import replace_atomically

    target = (folder or data_dir()) / MANIFEST
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(entries, indent=2, sort_keys=True), encoding="utf-8")
    replace_atomically(temporary, target)


def change_manifest(key: str, entry: dict | None) -> dict[str, dict]:
    """Write one entry of the list, or take it off with ``None``. Returns the whole list.

    It is read again first: another window or a terminal may have installed
    something since, and what falls off the list is lost sight of.
    """

    ensure_dirs()
    entries = _load_manifest(data_dir(), certain=True) or {}
    if entry is None:
        entries.pop(key, None)
    else:
        entries[key] = entry
    write_manifest(entries)
    return entries


def own_folders(root: Path) -> list[Path]:
    """The folders below *root* that the app itself filled. Nothing else is ever moved, counted or deleted.

    People point it at a folder they use for other things too, and "models" or
    "tools" is what plenty of programs call theirs. So a name proves nothing:
    the list of what is installed does. Only the standard folder is the app's
    alone, and there the usual names will do as well.
    """

    from . import catalog

    usual = {item.place for item in catalog.everything()}
    listed = _load_manifest(root)
    places = {_place_of(str(entry.get("path") or "")) for entry in (listed or {}).values()} - {""}
    if root == default_data_dir():
        places |= usual
    found = [root / f"{place}{ending}" for place in sorted(places) for ending in ("", ".incomplete", ".old")]
    # Downloads that are not finished are not on the list yet. Version 2 left no note in them.
    found += [root / f"{place}.incomplete" for place in sorted(usual)]
    for name in _PLACES:
        if (root / name).is_dir():
            found += [item for item in (root / name).glob("*.incomplete") if (item / DOWNLOAD_NOTE).is_file()]
    if listed is not None:
        found += [root / name for name in _WORKSPACES]
    return [item for item in dict.fromkeys(found) if item.is_dir()]


def _place_of(path: str) -> str:
    """``models/ggml/small`` from the ``D:\\jp2subs\\models\\ggml\\small`` that the list has."""

    found = _PLACE.search(path)
    return found.group(1).replace("\\", "/") if found else ""


def ensure_dirs(root: Path | None = None) -> None:
    """Make the folder and what the app needs in it."""

    root = root or data_dir()
    problem = unreachable(root)
    if problem:
        raise OSError(problem)
    for name in _FOLDERS:
        (root / name).mkdir(parents=True, exist_ok=True)
    if not (root / MANIFEST).exists():
        write_manifest({}, root)  # from the start, this is what says whose folder it is


# -- choosing a location ---------------------------------------------------


def looks_like_data_dir(path: Path) -> bool:
    """True when *path* is empty or was already used by this app.

    A folder that merely has "models" in it is not enough. Plenty of programs
    keep one, and removing components must never reach their files. The standard
    folder is the app's own, whatever is left in it.
    """

    path = Path(path)
    if not path.exists():
        return True
    if not path.is_dir():
        return False
    if path == default_data_dir() or _load_manifest(path) is not None:
        return True
    return all(entry.name in _FOLDERS and not _has_files(entry) for entry in path.iterdir())


def validate_location(path: str | Path) -> str:
    """Return an empty string when *path* is usable, otherwise the reason why not.

    Returning a message rather than raising keeps the caller free to show it in
    a dialog, print it, or ignore it.
    """

    raw = str(path).strip()
    if not raw:
        return "Choose a folder for the models and tools."

    target = Path(raw).expanduser()
    if not target.is_absolute():
        return "Use a full path, for example D:\\jp2subs or /mnt/media/jp2subs."
    if target.exists() and not target.is_dir():
        return f"{target} is a file, not a folder."

    # Nesting is checked first: it is the more useful complaint when a folder
    # is both a parent of the current one and full of unrelated files.
    current = data_dir()
    if not same_place(current, target):
        if _is_within(target, current):
            return "That folder is inside the current one. Pick a folder outside it."
        if _is_within(current, target):
            return "That folder contains the current one. Pick a separate folder."
        if not looks_like_data_dir(target):
            return (
                f"{target} already holds other files. Pick an empty folder — "
                f"{target / 'jp2subs'} works — so removing components never touches them."
            )

    nearest = target
    while not nearest.exists() and nearest.parent != nearest:
        nearest = nearest.parent
    if not _seen_through(nearest, nearest):  # tried, because Windows calls every folder writable
        return f"{nearest} is not writable. Pick a folder you own."
    return ""


@dataclass
class Relocation:
    """What became of a change of folder."""

    location: Path
    before: Path
    #: Files that could not be deleted from the old folder, because something is using them.
    in_use: list[Path] = field(default_factory=list)
    #: What was copied and is still in the old folder: behind a link, or not on the app's list.
    kept: list[Path] = field(default_factory=list)

    def remarks(self) -> list[str]:
        """What the user should know about the old folder."""

        said = []
        if self.in_use:
            said.append(
                f"{len(self.in_use)} file(s) were in use and are still in {self.before}. "
                f"You can delete them once nothing uses them any more: {_some(self.in_use)}"
            )
        if self.kept:
            said.append(
                f"Copied and still in their old place, because other programs may use them too: {_some(self.kept)}"
            )
        return said


def _some(paths: Sequence[Path], most: int = 4) -> str:
    more = f" and {len(paths) - most} more" if len(paths) > most else ""
    return ", ".join(map(str, paths[:most])) + more


def set_data_dir(
    path: str | Path | None,
    *,
    move_existing: bool = False,
    unlisted: Mapping[str, Path] | None = None,
    on_progress: MoveProgress | None = None,
) -> Relocation:
    """Point jp2subs at *path* (``None`` restores the default folder).

    With ``move_existing`` the components already downloaded travel to the new
    folder first, so the app never loses track of a multi-gigabyte model.
    ``unlisted`` are components, by key, that work although the app's list does
    not have them. They are copied and stay where they are as well.
    """

    forced = env_override()
    if forced:
        raise ValueError(f"{ENV_DATA_DIR} is set to {forced} and wins over any saved folder. Clear it first.")
    target = default_data_dir() if path is None else Path(path).expanduser()
    problem = validate_location(target)
    if problem:
        raise ValueError(problem)

    current = data_dir()
    move = _Move(current, target, unlisted or {}) if move_existing and not same_place(current, target) else None
    try:
        if move:
            move.bring_over(on_progress)
        ensure_dirs(target)
        _remember(target)
    except BaseException:
        if move:
            move.undo()
        raise
    if move:
        move.clear_source()
        return Relocation(target, current, move.in_use, move.kept)
    return Relocation(target, current)


def _remember(target: Path) -> None:
    pointer = location_file()
    if target == default_data_dir():
        pointer.unlink(missing_ok=True)
        return
    pointer.parent.mkdir(parents=True, exist_ok=True)
    # The installer reads this file as well. The mark at the start is how it
    # knows a folder such as D:\モデル is not written in the system code page.
    text = json.dumps({"data_dir": str(target)}, indent=2, ensure_ascii=False) + "\n"
    pointer.write_text(text, encoding="utf-8-sig")


class _Move:
    """Takes what the app has from one data folder to another.

    A file held open by another program or a drive that fills up must leave a
    folder that works. So everything is brought over first, then the app
    switches to the new folder, and only then the old one is cleared.

    What lies behind a link or is not on the app's list is copied and never
    deleted: something else may use it too.
    """

    def __init__(self, source: Path, target: Path, unlisted: Mapping[str, Path]):
        self.source, self.target, self.unlisted = source, target, unlisted
        self.in_use: list[Path] = []
        self.kept: list[Path] = []
        self._folders: list[Path] = []
        self._renamed: list[tuple[Path, Path]] = []
        #: Files that have to be copied, with their copies, and which of them go afterwards.
        self._copies: list[tuple[Path, Path]] = []
        self._originals: list[tuple[Path, Path]] = []

    def bring_over(self, on_progress: MoveProgress | None) -> None:
        """Make everything available in the new folder.

        Across drives the files are copied one at a time so the caller can show
        progress, and an interrupted copy continues where it stopped. On the
        same drive folders are renamed. That takes no time and comes last, so
        that the old folder is complete for as long as it is the one in use.
        """

        self._folders = own_folders(self.source)
        others = [folder for folder in dict.fromkeys(self.unlisted.values()) if folder not in self._folders]
        self._refuse_strangers([*self._folders, *others])
        ensure_dirs(self.target)
        # First, so that a folder filled only halfway is still known to be ours.
        added = {key: {"path": str(folder)} for key, folder in self.unlisted.items()}
        write_manifest({**added, **read_manifest(self.target), **read_manifest(self.source)}, self.target)

        renaming = [folder for folder in self._folders if self._can_be_renamed(folder)]
        for folder in (*self._folders, *others):
            if folder not in renaming:
                self._collect(folder, ours=folder not in others)
        self._copy_all(on_progress)
        while stuck := self._rename(renaming):
            # Something in there is open. The others go back until it is copied.
            self.undo()
            renaming = [folder for folder in renaming if folder not in stuck]
            for folder in stuck:
                self._collect(folder, ours=True)
            self._copy_all(on_progress)

    def undo(self) -> None:
        """Put back what was renamed. Copies stay, for the next attempt."""

        while self._renamed:
            folder, place = self._renamed.pop()
            with suppress(OSError):
                place.rename(folder)

    def _refuse_strangers(self, folders: Sequence[Path]) -> None:
        """Stop before something in the new folder is overwritten that only has the same name."""

        known = own_folders(self.target)
        for folder in folders:
            place = self.target / folder.relative_to(self.source)
            if place not in known and _has_files(place) and not same_place(folder, place):
                raise ValueError(f"{place} is there already and does not come from this app. Move it away, or pick another folder.")

    def _can_be_renamed(self, folder: Path) -> bool:
        place = self.target / folder.relative_to(self.source)
        same_drive = folder.stat().st_dev == self.target.stat().st_dev
        return same_drive and not place.exists() and not _through_link(folder, self.source)

    def _rename(self, folders: Sequence[Path]) -> list[Path]:
        """Rename all of them. Returns the ones that would not go."""

        stuck = []
        for folder in folders:
            place = self.target / folder.relative_to(self.source)
            place.parent.mkdir(parents=True, exist_ok=True)
            try:
                folder.rename(place)
            except OSError:
                stuck.append(folder)
            else:
                self._renamed.append((folder, place))
        return stuck

    def _collect(self, folder: Path, *, ours: bool) -> None:
        """Note the files in a folder that have to be copied, and which of them go afterwards."""

        place = self.target / folder.relative_to(self.source)
        if place.exists() and same_place(folder, place):
            return  # there already, by another name
        ours = ours and not _through_link(folder, self.source)
        if not ours:
            self.kept.append(folder)
        for root, _folders, names in os.walk(folder, followlinks=True):
            for item in (Path(root, name) for name in names):
                if item.is_file():
                    pair = (item, place / item.relative_to(folder))
                    self._copies.append(pair)
                    if ours and not _through_link(item, folder):
                        self._originals.append(pair)

    def _copy_all(self, on_progress: MoveProgress | None) -> None:
        # What says that a download is ours goes first, in case this is interrupted.
        wanted = sorted((pair for pair in self._copies if not _is_copy(*pair)), key=lambda pair: pair[0].name != DOWNLOAD_NOTE)
        for _item, place in wanted:
            with suppress(OSError):
                _half_copied(place).unlink(missing_ok=True)  # it would count as used space
        needed, free = sum(_size_of(item) for item, _ in wanted), free_space(self.target)
        if free and free < needed * 1.01:
            raise ValueError(f"Moving needs {human_size(needed)}, but only {human_size(free)} is free on that drive.")
        done = 0
        for item, place in wanted:
            for size in _copy(item, place):
                done += size
                _report(on_progress, done, needed, str(item.relative_to(self.source)))
        if not wanted:
            _report(on_progress, 1, 1, "")

    def clear_source(self) -> None:
        """Delete the originals of what was copied, and the folders that are empty then."""

        for item, place in self._originals:
            try:
                if item.stat().st_size == place.stat().st_size and not item.samefile(place):
                    item.unlink()
            except OSError:
                self.in_use.append(item)
        for folder in self._folders:
            _remove_empty(folder)
        # What is still there stays on the list, and the list with it, so that
        # the folder can be used again.
        left = {
            key: entry for key, entry in read_manifest(self.source).items()
            if (place := _place_of(str(entry.get("path") or ""))) and _has_files(self.source / place)
        }  # fmt: skip
        with suppress(OSError):
            if left or self.kept or self.in_use:
                write_manifest(left, self.source)
            else:
                (self.source / MANIFEST).unlink()
        for name in ("models/ggml", "models/translation", *_FOLDERS, "."):
            folder = self.source / name
            if not _is_link(folder):
                with suppress(OSError):  # it holds something else as well, or was never made
                    folder.rmdir()


def same_place(left: Path, right: Path) -> bool:
    """Whether two paths lead to one folder: a link, a second drive letter, or two shares of a NAS."""

    if left == right:
        return True
    if not (left.is_dir() and right.is_dir()):
        return left.resolve() == right.resolve()
    with suppress(OSError):
        if left.samefile(right):
            return True
    # Two network shares give one folder two identities.
    return _seen_through(left, right)


def _seen_through(left: Path, right: Path) -> bool:
    """Whether a folder made in *left* turns up in *right*. False as well when none can be made."""

    probe = f".jp2subs-{uuid.uuid4().hex}"
    try:
        (left / probe).mkdir()
        return (right / probe).is_dir()
    except OSError:
        return False
    finally:
        with suppress(OSError):
            (left / probe).rmdir()


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _through_link(item: Path, root: Path) -> bool:
    """Whether the way from *root* down to *item* leads through a link, *item* included."""

    for step in (item, *item.parents):
        if step == root:
            break
        if _is_link(step):
            return True
    return False


def _is_copy(source: Path, target: Path) -> bool:
    """Whether *target* is a complete copy, as far as size and time tell."""

    try:
        here, there = source.stat(), target.stat()
    except OSError:
        return False
    return here.st_size == there.st_size and abs(here.st_mtime - there.st_mtime) <= 2


def _half_copied(target: Path) -> Path:
    return target.with_name(target.name + ".moving")


def _copy(source: Path, target: Path) -> Iterator[int]:
    """Copy a file, telling the size of every piece once it is written."""

    target.parent.mkdir(parents=True, exist_ok=True)
    partial = _half_copied(target)
    with source.open("rb") as reader, partial.open("wb") as writer:
        while piece := reader.read(16 * 1024**2):
            writer.write(piece)
            yield len(piece)
        # The original is deleted later. By then this has to be on the disk and
        # not only in memory, or a power cut leaves a file full of zeros.
        writer.flush()
        with suppress(OSError):  # not every network drive can
            os.fsync(writer.fileno())
    shutil.copystat(source, partial)
    os.replace(partial, target)


def _remove_empty(root: Path) -> None:
    """Remove a folder tree that holds no files. Files and links stay."""

    if _is_link(root) or not root.is_dir():
        return
    for folder in sorted((item for item in root.rglob("*") if item.is_dir()), reverse=True):  # the deepest first
        if not _through_link(folder, root):
            with suppress(OSError):
                folder.rmdir()
    with suppress(OSError):
        root.rmdir()


def _is_within(path: Path, parent: Path) -> bool:
    try:
        return path.resolve() != parent.resolve() and path.resolve().is_relative_to(parent.resolve())
    except OSError:  # pragma: no cover - unresolvable path
        return False


def _size_of(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:  # pragma: no cover - race with antivirus/cleanup
        return 0


def _report(on_progress: MoveProgress | None, moved: int, total: int, detail: str) -> None:
    if on_progress:
        on_progress(moved, total, detail)


# -- inspection ------------------------------------------------------------


def dir_size(path: Path) -> int:
    """Total size in bytes of a file or directory tree. Missing paths are 0."""

    path = Path(path)
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:  # pragma: no cover - race with antivirus/cleanup
            continue
    return total


def used_space(folder: Path | None = None, also: Iterable[Path] = ()) -> int:
    """Bytes taken by downloads, leaving out whatever else is in that folder."""

    return sum(map(dir_size, {*own_folders(folder or data_dir()), *also}))


def _has_files(path: Path) -> bool:
    return path.is_file() or any(item.is_file() for item in path.rglob("*"))


def free_space(path: Path | None = None) -> int:
    """Bytes available on the volume holding ``path`` (defaults to the data dir)."""

    target = Path(path) if path else data_dir()
    while not target.exists() and target.parent != target:
        target = target.parent
    try:
        return shutil.disk_usage(target).free
    except OSError:  # pragma: no cover - unusual filesystems
        return 0


def human_size(num_bytes: float | None) -> str:
    """Format a byte count the way a download dialog should show it."""

    if not num_bytes or num_bytes < 0:
        return "—"
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"  # pragma: no cover - unreachable


def remove_path(path: Path) -> None:
    """Delete a file or directory tree. An OSError names what is left when something is in use."""

    path = Path(path)
    for attempt in range(4):
        if attempt:  # a virus scanner lets go after a moment
            time.sleep(0.1 * 2**attempt)
        if path.is_file() or _is_link(path):  # of a link only the link, not what is behind it
            with suppress(OSError):
                path.unlink()
        else:
            shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return
    left = next((item for item in path.rglob("*") if item.is_file()), path)
    raise OSError(f"{left} could not be deleted. Another program, or this one, is using it.")
