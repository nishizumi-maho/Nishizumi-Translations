"""Utilities to persist and load jp2subs documents."""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable
from contextlib import suppress
from itertools import count
from pathlib import Path
from typing import Any

from .models import MasterDocument, Transcript

DEFAULT_MASTER_NAME = "master.json"
TRANSCRIPT_NAME = "transcript.json"
TRANSLATIONS_NAME = "translations.json"


def write_json(data: Any, path: str | Path) -> Path:
    return _write(Path(path), json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))


def _write(target: Path, data: bytes) -> Path:
    """Write a file so that neither an interruption nor a power cut leaves half of one behind."""

    from .runtime.download import replace_atomically

    temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    with temporary.open("wb") as handle:
        handle.write(data)
        handle.flush()
        with suppress(OSError):  # not every network drive can
            os.fsync(handle.fileno())
    return replace_atomically(temporary, target)


def load_master(path: str | Path) -> MasterDocument:
    return MasterDocument.from_dict(json.loads(Path(path).read_text(encoding="utf-8-sig")))


def save_master(doc: MasterDocument, path: str | Path) -> None:
    write_json(doc.to_dict(), path)


def now_and_then(save: Callable[[], None], every: float = 15.0) -> Callable[[], None]:
    """Something to call often during long work. It saves now and then, for the day the power fails."""

    saved = time.monotonic()

    def keep() -> None:
        nonlocal saved
        if time.monotonic() - saved >= every:
            save()
            saved = time.monotonic()

    return keep


def earlier_run(workdir: Path) -> MasterDocument | None:
    """What the run before left in a folder, if there was one."""

    try:
        return load_master(workdir / DEFAULT_MASTER_NAME)
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def replace_output(path: str | Path, data: bytes, written: dict[str, str]) -> Path | None:
    """Write a subtitle file over the one of an earlier run.

    People correct subtitles by hand and run the same file again for one more
    language, and a video may have had subtitles of that name all along. So a
    file that is not as this app left it is kept under another name, which is
    returned.
    """

    path = Path(path)
    kept = None
    if path.is_file():
        before = path.read_bytes()
        if before != data and written.get(path.name) != _checksum(before):
            names = (path.with_name(f"{path.name}.bak{number if number > 1 else ''}") for number in count(1))
            kept = next(name for name in names if not name.exists())
            kept.write_bytes(before)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write(path, data)
    written[path.name] = _checksum(data)
    return kept


def _checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def save_transcript(transcript: Transcript, path: str | Path, fingerprint: dict[str, Any]) -> None:
    """Keep what was heard, with a note of what it was heard from."""

    write_json({"fingerprint": fingerprint, **transcript.to_dict()}, path)


def load_transcript(path: str | Path, fingerprint: dict[str, Any]) -> Transcript | None:
    """The saved transcript, if it was made from the same file in the same way."""

    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if data.get("fingerprint") != json.loads(json.dumps(fingerprint)):
            return None
        return Transcript.from_dict(data)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return None


def heard_from(workdir: Path) -> dict[str, Any]:
    """The note of what the saved transcript in a folder was made from."""

    try:
        return dict(json.loads((workdir / TRANSCRIPT_NAME).read_text(encoding="utf-8"))["fingerprint"])
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def ensure_workdir(workdir: str | Path) -> Path:
    workdir_path = Path(workdir)
    workdir_path.mkdir(parents=True, exist_ok=True)
    return workdir_path


def master_path_from_workdir(workdir: str | Path) -> Path:
    return ensure_workdir(workdir) / DEFAULT_MASTER_NAME
