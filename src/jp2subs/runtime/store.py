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
import shutil
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

ENV_DATA_DIR = "JP2SUBS_DATA_DIR"

#: Written next to ``config.toml`` so the Windows installer can seed it too.
LOCATION_FILE = "data_location.json"

#: Reported while a relocation runs: bytes moved, bytes total, current file.
MoveProgress = Callable[[int, int, str], None]

#: What the app creates in its folder: a list of what is installed, and these,
#: with what goes into each. Speech models have names of their own.
MANIFEST = "components.json"
_FOLDERS: dict[str, frozenset[str]] = {
    "models": frozenset({"ggml", "translation"}),
    "tools": frozenset({"ffmpeg", "engine", "cuda"}),
    "cache": frozenset({"asr", "updates"}),
}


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


def unreachable() -> str:
    """Why nothing in the folder can be used right now. Empty when it can.

    Without its external disk or network drive the app looks as if nothing had
    ever been installed, and would offer to download it all again.
    """

    folder = data_dir()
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


def _load_manifest(folder: Path) -> dict[str, dict] | None:
    try:
        data = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # Other programs have a components.json too, with text at the top level.
    ours = isinstance(data, dict) and all(isinstance(entry, dict) for entry in data.values())
    return data if ours else None


def read_manifest(folder: Path | None = None) -> dict[str, dict]:
    """What is recorded as installed there. Empty when nothing readable is."""

    return _load_manifest(folder or data_dir()) or {}


def write_manifest(entries: dict[str, dict], folder: Path | None = None) -> None:
    target = (folder or data_dir()) / MANIFEST
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(entries, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temporary, target)


def own_folders(root: Path) -> list[Path]:
    """What the app itself put into *root*. Nothing else in there is ever moved, counted or deleted.

    People do point it at a folder they use for other things too, and "models"
    is what plenty of programs call theirs.
    """

    from . import catalog

    speech = {Path(str(entry.get("path") or "")).name for entry in read_manifest(root).values()}
    speech |= {item.model_alias for item in (*catalog.models(), *catalog.retired_models())}
    found: list[Path] = []
    for name, known in _FOLDERS.items():
        folder = root / name
        if folder.is_dir():
            wanted = known | speech if name == "models" else known
            found += [
                item for item in folder.iterdir()
                if item.name.removesuffix(".incomplete").removesuffix(".old") in wanted
            ]  # fmt: skip
    return found


def ensure_dirs() -> None:
    problem = unreachable()
    if problem:
        raise OSError(problem)
    for path in (data_dir(), models_dir(), tools_dir(), cache_dir()):
        path.mkdir(parents=True, exist_ok=True)


# -- choosing a location ---------------------------------------------------


def looks_like_data_dir(path: Path) -> bool:
    """True when *path* is empty or was already used by this app.

    A folder that merely has "models" in it is not enough. Plenty of programs
    keep one, and removing components must never reach their files.
    """

    path = Path(path)
    if not path.exists():
        return True
    if not path.is_dir():
        return False
    if _load_manifest(path) is not None:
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
    if not _same_place(current, target):
        if _is_within(target, current):
            return "That folder is inside the current one. Pick a folder outside it."
        if _is_within(current, target):
            return "That folder contains the current one. Pick a separate folder."
        if not looks_like_data_dir(target):
            return (
                f"{target} already holds other files. Pick an empty folder — "
                f"{target / 'jp2subs'} works — so removing components never touches them."
            )

    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    if not os.access(probe, os.W_OK):
        return f"{probe} is not writable. Pick a folder you own."
    return ""


def set_data_dir(
    path: str | Path | None,
    *,
    move_existing: bool = False,
    on_progress: MoveProgress | None = None,
) -> Path:
    """Point jp2subs at *path* (``None`` restores the default folder).

    With ``move_existing`` the components already downloaded travel to the new
    folder first, so the app never loses track of a multi-gigabyte model.
    """

    target = default_data_dir() if path is None else Path(path).expanduser()
    problem = validate_location(target)
    if problem:
        raise ValueError(problem)

    current = data_dir()
    moving = move_existing and not _same_place(current, target)
    clear = _bring_over(current, target, on_progress) if moving else None

    pointer = location_file()
    if target == default_data_dir():
        pointer.unlink(missing_ok=True)
    else:
        pointer.parent.mkdir(parents=True, exist_ok=True)
        # The installer reads this file as well. The mark at the start is how it
        # knows a folder such as D:\モデル is not written in the system code page.
        text = json.dumps({"data_dir": str(target)}, indent=2, ensure_ascii=False) + "\n"
        pointer.write_text(text, encoding="utf-8-sig")

    ensure_dirs()
    if clear:
        clear()
    return target


def _bring_over(source: Path, target: Path, on_progress: MoveProgress | None) -> Callable[[], None]:
    """Make everything the app has in *source* available in *target*.

    On the same drive folders are renamed. Across drives the files are copied
    one at a time so the caller can show progress, and an interrupted copy
    continues where it stopped.

    Nothing is deleted yet. A file held open by another program or a drive that
    fills up must leave a folder that still works. The function returned clears
    *source*, for when the new folder is in use.
    """

    target.mkdir(parents=True, exist_ok=True)
    # First, so that a folder filled only halfway is still known to be ours.
    manifest = {**read_manifest(target), **read_manifest(source)}
    if manifest:
        write_manifest(manifest, target)

    folders = own_folders(source)
    renamed: list[tuple[Path, Path]] = []
    files: list[Path] = []
    try:
        for folder in folders:
            place = target / folder.relative_to(source)
            if not place.exists():
                place.parent.mkdir(parents=True, exist_ok=True)
                try:
                    folder.rename(place)
                    renamed.append((folder, place))
                    continue
                except OSError:
                    pass  # different volume, or something has a file open: copy instead
            files += [item for item in folder.rglob("*") if item.is_file()]

        total = sum(_size_of(item) for item in files)
        needed = total - sum(_size_of(target / item.relative_to(source)) for item in files)
        free = free_space(target)
        if files and free and free < needed * 1.01:
            raise ValueError(f"Moving needs {human_size(needed)}, but only {human_size(free)} is free on that drive.")
        copied = 0
        for item in files:
            relative = item.relative_to(source)
            _copy(item, target / relative)
            copied += _size_of(item)
            _report(on_progress, copied, total, str(relative))
    except BaseException:
        for folder, place in renamed:
            with suppress(OSError):
                place.rename(folder)
        raise
    if not files:
        _report(on_progress, 1, 1, "")

    def clear() -> None:
        for item in files:
            with suppress(OSError):  # still in use; it stays behind and does no harm
                item.unlink()
        with suppress(OSError):
            (source / MANIFEST).unlink()
        for folder in folders:
            _remove_empty(folder)
        for folder in (*(source / name for name in _FOLDERS), source):
            with suppress(OSError):  # it holds something else as well, or was never made
                folder.rmdir()

    return clear


def _same_place(left: Path, right: Path) -> bool:
    """Whether two paths lead to one folder, as a link or a second drive letter can make them."""

    try:
        return left.samefile(right)
    except OSError:  # one of them is not there yet
        return left.resolve() == right.resolve()


def _copy(source: Path, target: Path) -> None:
    """Copy a file, unless an earlier attempt already did."""

    if target.is_file():
        here, there = source.stat(), target.stat()
        if here.st_size == there.st_size and abs(here.st_mtime - there.st_mtime) < 2:
            return
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".moving")
    shutil.copy2(source, partial)
    os.replace(partial, target)


def _remove_empty(root: Path) -> None:
    """Remove a folder tree that holds no files. Anything with a file in it stays."""

    folders = [item for item in root.rglob("*") if item.is_dir()] if root.is_dir() else []
    for folder in [*sorted(folders, reverse=True), root]:  # the deepest first
        with suppress(OSError):
            folder.rmdir()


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


def used_space(folder: Path | None = None) -> int:
    """Bytes taken by downloads, leaving out whatever else is in that folder."""

    return sum(dir_size(item) for item in own_folders(folder or data_dir()))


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
        if path.is_file():
            with suppress(OSError):
                path.unlink()
        else:
            shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return
    left = next((item for item in path.rglob("*") if item.is_file()), path)
    raise OSError(f"{left} could not be deleted. Another program, or this one, is using it.")
