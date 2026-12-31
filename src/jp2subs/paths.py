"""Path helpers shared by the command line and the app."""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from .io import earlier_run, heard_from


def strip_quotes(raw: str) -> str:
    return raw.strip().strip('"').strip("'")


def normalize_input_path(raw: str) -> Path:
    return Path(strip_quotes(raw)).expanduser()


def default_workdir_for_input(path: Path) -> Path:
    return plan_workdirs([path])[0]


def workdir_for(source: Path, chosen: Path) -> Path:
    """The folder somebody chose for a single file, or one inside it.

    Inside it when it holds another file's results, or when this file's are
    there, from a time when it was one of several.
    """

    inside = plan_workdirs([source], chosen)[0]
    return inside if made_from(inside, source) or made_from(chosen, source) is False else chosen


def plan_workdirs(sources: Sequence[Path], base: Path | None = None) -> list[Path]:
    """A folder of its own for every file, even when two share a name.

    ``ep1.mkv`` and ``ep1.mp4``, or ``ep1.mkv`` from two seasons collected in
    one output folder, would otherwise overwrite each other's subtitles. The
    first keeps the plain name; the rest add what sets them apart. A folder left
    by an earlier run counts too, unless that run was for this very file.
    """

    taken: set[str] = set()
    folders = []
    for source in sources:
        source = Path(source)
        # Windows drops dots and spaces at the end of a folder's name, but only
        # when it creates the folder, not when it looks for it.
        stem = source.stem.rstrip(". ") or "job"
        plain = (base or source.parent / "_jobs") / stem
        candidates = [
            plain,
            plain.with_name(source.name.replace(".", "_")),
            plain.with_name(f"{stem} ({source.parent.name or 'root'})"),
        ]
        if base and made_from(base, source):  # the other way round: it was alone before
            candidates.insert(0, base)
        number = 2
        while not (folder := next((item for item in candidates if _is_free(item, source, taken)), None)):
            candidates = [plain.with_name(f"{stem} ({number})")]
            number += 1
        taken.add(_key(folder))
        folders.append(folder)
    return folders


def _is_free(folder: Path, source: Path, taken: set[str]) -> bool:
    return _key(folder) not in taken and made_from(folder, source) is not False


def made_from(folder: Path, source: Path) -> bool | None:
    """Whether what is in *folder* was made from *source*. ``None`` when it does not say."""

    earlier = earlier_run(folder) if folder.is_dir() else None
    before = Path(earlier.meta.source if earlier else "")
    # Version 2 noted the sound it had extracted into the folder, not the video.
    if not before.name or (before.parent == folder and before.name == "audio.flac" != source.name):
        return None
    if before.name.casefold() != source.name.casefold():
        return False
    # Next to the file, the name says it all, also after the whole folder was
    # moved. One that collects from many places can hold ep1 of another season.
    if folder.parent == source.parent / "_jobs" or not before.is_absolute():
        return True
    try:
        return before.samefile(source)
    except OSError:  # it is not there any more; was the collection moved?
        return before.parent.name == source.absolute().parent.name and _same_size(folder, source)


def _same_size(folder: Path, source: Path) -> bool:
    """Whether what was heard came from a file as long as *source*. Season 1 of every show has an ep1."""

    size = next(iter(heard_from(folder).get("identity") or []), None)
    return source.is_file() and size == source.stat().st_size


def _key(path: Path) -> str:
    return str(path.absolute()).casefold()


def coerce_workdir(path: str | Path) -> Path:
    """Turn a file somebody typed where a folder belongs into a folder."""

    candidate = Path(path)
    if candidate.is_dir() or not candidate.suffix:
        return candidate
    from .audio import is_supported

    return candidate.with_suffix("") if is_supported(candidate) else candidate
