"""Utilities to persist and load jp2subs documents."""
from __future__ import annotations

import hashlib
import json
import os
from itertools import count
from pathlib import Path
from typing import Any

from .models import MasterDocument, Transcript

DEFAULT_MASTER_NAME = "master.json"
TRANSCRIPT_NAME = "transcript.json"


def write_json(data: Any, path: str | Path) -> Path:
    """Write JSON so that an interrupted save never leaves half a file behind."""

    from .runtime.download import replace_atomically

    target = Path(path)
    temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8", newline="\n")
    return replace_atomically(temporary, target)


def load_master(path: str | Path) -> MasterDocument:
    return MasterDocument.from_dict(json.loads(Path(path).read_text(encoding="utf-8-sig")))


def save_master(doc: MasterDocument, path: str | Path) -> None:
    write_json(doc.to_dict(), path)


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

    from .runtime.download import replace_atomically

    path = Path(path)
    kept = None
    if path.is_file():
        before = path.read_bytes()
        if before != data and written.get(path.name) != _checksum(before):
            names = (path.with_name(f"{path.name}.bak{number if number > 1 else ''}") for number in count(1))
            kept = next(name for name in names if not name.exists())
            kept.write_bytes(before)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_bytes(data)
    replace_atomically(temporary, path)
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


def ensure_workdir(workdir: str | Path) -> Path:
    workdir_path = Path(workdir)
    workdir_path.mkdir(parents=True, exist_ok=True)
    return workdir_path


def master_path_from_workdir(workdir: str | Path) -> Path:
    return ensure_workdir(workdir) / DEFAULT_MASTER_NAME
