"""Install, inspect and remove the components jp2subs downloads for itself."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatch
from pathlib import Path

from .. import hardware, process
from . import catalog, store
from .catalog import CT2, GGML, GGUF, Component, ComponentKind, RemoteFile
from .download import (
    CancelCheck,
    DownloadError,
    Progress,
    ProgressCallback,
    download_file,
    extract_archive,
    fetch_json,
    find_first,
    flatten_single_root,
    replace_tree,
    sha256_of,
)

HF_API = "https://huggingface.co/api/models"
HF_RESOLVE = "https://huggingface.co/{repo}/resolve/{revision}/{path}"
PYPI_API = "https://pypi.org/pypi/{dist}/{version}/json"

#: Files that live in Hugging Face repos but are useless to the speech engines.
_SKIP_SUFFIXES = {
    ".md", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".pt", ".pth", ".safetensors",
    ".onnx", ".msgpack", ".h5", ".tflite", ".ot", ".gguf",
}  # fmt: skip
_SKIP_NAMES = {".gitattributes", ".gitignore"}

_CT2_CONFIG = "config.json"
_CT2_WEIGHTS = "model.bin"

#: Microsoft's C++ runtime, which the engine needs and Windows does not include.
_VC_RUNTIME = ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll")


@dataclass
class ComponentStatus:
    """What the UI needs to render one row of the Components page."""

    component: Component
    installed: bool
    path: Path | None = None
    size: int = 0
    version: str = ""
    installed_at: str = ""
    #: Files are there but incomplete or of the wrong size.
    damaged: bool = False
    #: Bytes waiting from a download that was cancelled or interrupted.
    partial: int = 0
    #: Installed, but this version of the app comes with a newer one.
    outdated: bool = False

    @property
    def key(self) -> str:
        return self.component.key


class ComponentManager:
    """Owns the download directory and the record of what lives in it."""

    def __init__(self) -> None:
        self._manifest_cache: dict[str, dict] | None = None

    # -- manifest ---------------------------------------------------------

    def _manifest(self) -> dict[str, dict]:
        if self._manifest_cache is None:
            self._manifest_cache = store.read_manifest()
        return self._manifest_cache

    def _record(self, key: str, path: Path, *, version: str = "", component: Component | None = None) -> None:
        entry = {
            "path": str(path),
            "version": version,
            "size": store.dir_size(path),
            "installed_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        if component is not None:
            if component.revision:
                entry["revision"] = component.revision
            if component.custom:
                entry.update(_description(component))
            if any(item.is_archive for item in component.files):
                # Only the archives have published hashes, and they are gone.
                entry["unpacked"] = {
                    item.relative_to(path).as_posix(): sha256_of(item) for item in path.rglob("*") if item.is_file()
                }
        self._manifest_cache = store.change_manifest(key, entry)

    # -- custom (searched) models ----------------------------------------

    def custom_components(self) -> list[Component]:
        """Components rebuilt from manifest entries added via repository search."""

        items: list[Component] = []
        for record in self._manifest().values():
            repo_id = str(record.get("repo_id") or "")
            if not record.get("custom") or not repo_id:
                continue
            revision = str(record.get("revision") or "")
            files = tuple(
                RemoteFile(
                    str(name),
                    HF_RESOLVE.format(repo=repo_id, revision=revision or "main", path=name),
                    int(size or 0),
                    str(sha or ""),
                )
                for name, size, sha in record.get("files") or []
            )
            items.append(
                catalog.custom_model(
                    repo_id,
                    approx_size=int(record.get("approx_size") or 0),
                    name=str(record.get("name") or ""),
                    revision=revision,
                    files=files,
                    engine=str(record.get("engine") or CT2),
                )
            )
        return items

    def _resolve_component(self, key: str) -> Component | None:
        """Look a key up in the catalog, then among installed custom models."""

        found = catalog.component(key)
        if found:
            return found
        return next((item for item in self.custom_components() if item.key == key), None)

    def _forget(self, key: str) -> None:
        if key in store.read_manifest():
            self._manifest_cache = store.change_manifest(key, None)

    def refresh(self) -> None:
        """Drop cached manifest state so the next read hits disk."""

        self._manifest_cache = None

    def rebase(self) -> None:
        """Re-read the manifest and repoint it at the current data directory.

        Called after the user moves their components to another drive: the
        manifest travels with the files, so only the absolute paths it records
        are stale.
        """

        self.refresh()
        changed = False
        for key, record in self._manifest().items():
            item = self._resolve_component(key)
            if not item:
                continue
            path = str(self.install_path(item))
            if record.get("path") != path:
                record["path"] = path
                changed = True
        if changed:
            store.write_manifest(self._manifest())

    def relocate(
        self, target: str | Path | None, *, move: bool, on_progress: store.MoveProgress | None = None
    ) -> store.Relocation:
        """Use another folder from now on, with or without what is installed. ``None`` is the default one."""

        self.refresh()
        unlisted = {item.key: self.install_path(item) for item in self._unlisted()} if move else {}
        done = store.set_data_dir(target, move_existing=move, unlisted=unlisted, on_progress=on_progress)
        self.rebase()
        return done

    def _unlisted(self) -> list[Component]:
        """What works although the list does not have it: put there by hand, or lost from the list by version 2.

        Outside the standard folder it may just as well belong to another
        program. So the app uses it, but never deletes it.
        """

        listed = self._manifest()
        return [item for item in catalog.everything() if item.key not in listed and self._state(item) == "installed"]

    # -- paths ------------------------------------------------------------

    def install_path(self, item: Component) -> Path:
        """The folder a component owns. Removing it removes the component."""

        return store.data_dir() / item.place

    def _staging(self, item: Component) -> Path:
        final = self.install_path(item)
        return final.with_name(final.name + ".incomplete")

    def _aside(self, item: Component) -> Path:
        """Where the copy that is being replaced waits until the new one is in place."""

        final = self.install_path(item)
        return final.with_name(final.name + ".old")

    def _arrived(self, item: Component) -> int:
        """Bytes of an unfinished download."""

        staging = self._staging(item)
        return max(0, store.dir_size(staging) - store.dir_size(staging / store.DOWNLOAD_NOTE))

    def main_file(self, item: Component) -> Path | None:
        """The weights of a single-file model."""

        if item.engine not in (GGML, GGUF) or not item.files:
            return None
        return self.install_path(item) / item.files[0].name

    # -- status -----------------------------------------------------------

    def _state(self, item: Component) -> str:
        """``installed``, ``damaged`` or ``missing``. Checks sizes, not contents."""

        path = self.install_path(item)
        if item.key == "tool:ffmpeg":
            return "installed" if self._managed_ffmpeg() else "missing"
        if not path.is_dir():
            return "missing"
        if item.kind is ComponentKind.ENGINE:
            needed = ("whisper-cli.exe", "whisper.dll", "llama-server.exe", "ggml.dll", "ggml-base.dll")
            return "installed" if all((path / name).is_file() for name in needed) else "damaged"
        if item.kind is ComponentKind.ACCELERATION:
            return "installed" if any(path.rglob("*.dll")) else "missing"
        if item.engine == CT2:
            weights = path / _CT2_WEIGHTS
            if not weights.is_file() or not (path / _CT2_CONFIG).is_file():
                return "missing"
            expected = next((f.size for f in item.files if f.name == _CT2_WEIGHTS), 0)
            return "installed" if not expected or weights.stat().st_size == expected else "damaged"
        for entry in item.files:
            target = path / entry.name
            if not target.is_file():
                return "missing"
            if entry.size and target.stat().st_size != entry.size:
                return "damaged"
        return "installed"

    def is_installed(self, key: str) -> bool:
        item = self._resolve_component(key)
        return bool(item) and self._state(item) == "installed"

    def status(self, key: str) -> ComponentStatus | None:
        item = self._resolve_component(key)
        if not item:
            return None
        state = self._state(item)
        path = self.install_path(item)
        record = self._manifest().get(key, {})
        present = state != "missing"
        return ComponentStatus(
            component=item,
            installed=state == "installed",
            path=path if present else None,
            size=store.dir_size(path) if present else 0,
            version=str(record.get("version", "")),
            installed_at=str(record.get("installed_at", "")),
            damaged=state == "damaged",
            partial=0 if state == "installed" else self._arrived(item),
            outdated=state == "installed" and record.get("revision", item.revision) != item.revision,
        )

    def statuses(self, items: Iterable[Component] | None = None) -> list[ComponentStatus]:
        source = list(items) if items is not None else list(catalog.all_components())
        return [status for item in source if (status := self.status(item.key))]

    def installed_models(self) -> list[Component]:
        """Every speech model on disk: catalog entries, retired ones, then the user's own."""

        known = [*catalog.models(), *catalog.retired_models(), *self.custom_components()]
        return [item for item in known if self._state(item) == "installed"]

    def usable_models(self) -> list[Component]:
        """Installed models whose engine is there too."""

        engine = self.whisper_tools() is not None
        return [item for item in self.installed_models() if item.engine != GGML or engine]

    def missing_required(self, model: str = "") -> list[Component]:
        """Components without which the app cannot do its job.

        With *model*, the one that is about to be used. Otherwise any model
        that can run will do, also one from the user's own disk.
        """

        missing: list[Component] = []
        if not _has_ffmpeg():
            missing.append(catalog.ffmpeg_component())
        engine = catalog.engine_component()
        chosen = self.speech_model(model)
        if self._can_run(chosen.engine) if chosen else self.ready_models():
            return missing
        waiting = chosen or self._own_model() or any(item.engine == GGML for item in self.installed_models())
        if waiting and engine:
            return [*missing, engine]  # the model is there, only its engine is not
        recommended = catalog.component(catalog.recommended_model_key())
        if recommended and self._state(recommended) != "installed":
            if recommended.engine == GGML and engine and not self.whisper_tools():
                missing.append(engine)
            missing.append(recommended)
        return missing

    def _own_model(self):
        """The model from the user's own disk that the settings name, if it is there."""

        from ..config import load_config

        name = load_config().defaults.model_size
        return self.speech_model(name) if local_model(name) else None

    def _can_run(self, engine: str) -> bool:
        return engine != GGML or self.whisper_tools() is not None

    def ready_models(self) -> list[tuple[str, str]]:
        """Every speech model that can run now: its name in the settings, and one for people."""

        found = [(item.model_alias, f"{item.name} ({item.engine_label})") for item in self.usable_models()]
        own = self._own_model()
        if own and self._can_run(own.engine):
            found.append((own.name, f"{Path(own.path).name} (from this computer)"))
        return found

    def is_ready(self) -> bool:
        return not self.missing_required()

    def total_size(self) -> int:
        return store.used_space(also=[self.install_path(item) for item in self._unlisted()])

    # -- speech models ----------------------------------------------------

    def _find_model(self, name: str) -> Component | None:
        """Match a model by alias, key, repository id or folder name."""

        needle = (name or "").strip().lower()
        if not needle:
            return None
        found = catalog.model_for_alias(needle)
        if found:
            return found
        for item in self.custom_components():
            if needle in {item.model_alias.lower(), item.repo_id.lower(), item.key.lower()}:
                return item
        return None

    def model_status(self, name: str) -> ComponentStatus | None:
        """How the component that *name* stands for in the settings is doing."""

        item = self._find_model(name)
        return self.status(item.key) if item else None

    def _other_format(self, item: Component) -> Component | None:
        """The same model for the other engine, so a setting survives a new computer."""

        bare = item.model_alias.removeprefix("ggml:")
        other = bare if item.engine == GGML else f"ggml:{bare}"
        return catalog.model_for_alias(other)

    def speech_model(self, name: str):
        """Everything an engine needs to load *name*, or ``None`` when it is not here.

        *name* can also be a path: a CTranslate2 folder, or a ggml ``.bin`` file.
        """

        from ..asr.base import SpeechModel

        raw = (name or "").strip()
        if not raw:
            return None
        local = local_model(raw)
        if local:
            engine, path = local
            return SpeechModel(name=raw, engine=engine, path=str(path))

        item = self._find_model(raw)
        if item is None:
            return None
        usable = {model.key for model in self.usable_models()}
        if item.key not in usable:
            other = self._other_format(item)
            if other is None or other.key not in usable:
                # Installed without its engine: let the caller say what is missing.
                if self._state(item) != "installed":
                    return None
            else:
                item = other
        path = self.main_file(item) if item.engine == GGML else self.install_path(item)
        return SpeechModel(
            name=item.model_alias, engine=item.engine, path=str(path), dtw=item.dtw, clip_only=item.clip_only
        )

    def resolve_model(self, name: str) -> str:
        """Path of an installed model, or *name* unchanged when it is not one."""

        found = self.speech_model(name)
        return found.path if found else (name or "").strip()

    def default_model(self) -> str:
        """Best model that can run now, or the one to install when there is none."""

        usable = self.usable_models()
        preferred = catalog.recommended_model_key()
        for wanted in (
            lambda item: item.key == preferred,
            lambda item: item.recommended,
            lambda item: not item.retired,
            lambda item: True,
        ):
            match = next((item for item in usable if wanted(item)), None)
            if match:
                return match.model_alias
        item = catalog.component(preferred)
        return item.model_alias if item else "large-v3-turbo"

    def model_or_default(self, name: str) -> str:
        """*name* when it can be used here, else the best model that can."""

        return name if self.speech_model(name) else self.default_model()

    # -- translation ------------------------------------------------------

    def translators(self) -> list[Component]:
        """Installed AI translation models, best first."""

        return [
            item
            for item in catalog.translation_models()
            if item.engine == GGUF and self._state(item) == "installed"
        ]

    def translator_file(self, key: str = "") -> tuple[Component, Path] | None:
        """The translation model to load: *key* when installed, else the best there is."""

        installed = self.translators()
        chosen = next((item for item in installed if item.key == key), None)
        if chosen is None and installed:
            preferred = catalog.recommended_translation_key()
            chosen = next((item for item in installed if item.key == preferred), installed[0])
        if chosen is None:
            return None
        path = self.main_file(chosen)
        return (chosen, path) if path else None

    def translation_model_path(self) -> Path | None:
        """Folder of the NLLB translator from earlier versions, if it is still here."""

        for item in catalog.translation_models(include_retired=True):
            if item.engine == CT2 and self._state(item) == "installed":
                return self.install_path(item)
        return None

    def has_translation_model(self) -> bool:
        return self.translation_model_path() is not None

    # -- the engine -------------------------------------------------------

    def _engine_file(self, *names: str) -> Path | None:
        folder = store.tools_dir() / "engine"
        for name in names:
            for candidate in (folder / f"{name}.exe", folder / name):
                if candidate.is_file():
                    return candidate
        for name in names:
            on_path = shutil.which(name)
            if on_path:
                return Path(on_path)
        return None

    def whisper_tools(self):
        """whisper-cli and the voice detector, or ``None`` when they are not installed."""

        from ..asr.whispercpp import Tools

        cli = self._engine_file("whisper-cli")
        if not cli:
            return None
        detector = store.tools_dir() / "engine" / "ggml-silero-v6.2.0.bin"
        server = self.llama_server()
        return Tools(
            whisper_cli=cli,
            vad_cli=self._engine_file("whisper-vad-speech-segments"),
            vad_model=detector if detector.is_file() else None,
            pick_card=(lambda: hardware.engine_choice(server)[1]) if server else dict,
        )

    def llama_server(self) -> Path | None:
        return self._engine_file("llama-server")

    # -- ffmpeg -----------------------------------------------------------

    def _managed_ffmpeg(self) -> Path | None:
        root = store.tools_dir() / "ffmpeg"
        if not root.exists():
            return None
        names = ("ffmpeg.exe",) if process.IS_WINDOWS else ("ffmpeg",)
        found = find_first(root, names)
        return found if found and found.is_file() else None

    def ffmpeg_binary(self) -> str | None:
        found = self._managed_ffmpeg()
        return str(found) if found else None

    def ffprobe_binary(self) -> str | None:
        ffmpeg = self._managed_ffmpeg()
        if not ffmpeg:
            return None
        name = "ffprobe.exe" if process.IS_WINDOWS else "ffprobe"
        sibling = ffmpeg.with_name(name)
        if sibling.exists():
            return str(sibling)
        found = find_first(store.tools_dir() / "ffmpeg", (name,))
        return str(found) if found else None

    # -- CUDA -------------------------------------------------------------

    def cuda_bin_dir(self) -> Path | None:
        root = store.tools_dir() / "cuda"
        if root.exists() and any(root.rglob("*.dll")):
            return root
        return None

    def activate_cuda(self) -> bool:
        """Make managed CUDA libraries loadable by CTranslate2 in this process."""

        root = self.cuda_bin_dir()
        if not root:
            return False
        for directory in sorted({path.parent for path in root.rglob("*.dll")}):
            text = str(directory)
            if hasattr(os, "add_dll_directory"):
                try:
                    os.add_dll_directory(text)
                except OSError:  # pragma: no cover - defensive
                    continue
            if text not in os.environ.get("PATH", "").split(os.pathsep):
                os.environ["PATH"] = text + os.pathsep + os.environ.get("PATH", "")
        return True

    # -- install ----------------------------------------------------------

    def needed_for(self, key: str, *, component: Component | None = None) -> list[Component]:
        """A component and whatever it cannot run without, in the order to install them."""

        item = component or self._resolve_component(key)
        if not item:
            raise ValueError(f"Unknown component: {key}")
        engine = catalog.engine_component()
        if not catalog.can_run(item.engine):
            raise ValueError(
                f"{item.name} needs the graphics card engine, which exists for 64-bit Windows only so far. "
                "Here, use a faster-whisper model for speech, and DeepL, an AI service or Ollama for translation."
            )
        if item.engine in (GGML, GGUF) and engine and not self.is_installed(engine.key):
            return [engine, item]
        return [item]

    def describe_repository(self, repo_id: str, *, name: str = "") -> Component:
        """Pin a Hugging Face repository to its current commit, sizes and hashes."""

        data = fetch_json(f"{HF_API}/{repo_id}?blobs=true")
        revision = str(data.get("sha") or "main")
        engine, chosen = choose_model_files(data.get("siblings") or [])
        if not chosen:
            raise DownloadError(
                f"{repo_id} has no Whisper model this app can run. Look for a build with "
                "'faster-whisper', 'ct2' or 'ggml' in the name."
            )
        files = tuple(
            RemoteFile(
                path,
                HF_RESOLVE.format(repo=repo_id, revision=revision, path=path),
                int(entry.get("size") or 0),
                str((entry.get("lfs") or {}).get("sha256") or ""),
            )
            for entry in chosen
            for path in [str(entry["rfilename"])]
        )
        return catalog.custom_model(
            repo_id, name=name, revision=revision, files=files, engine=engine,
            approx_size=sum(item.size for item in files),
        )  # fmt: skip

    def install(
        self,
        key: str,
        *,
        component: Component | None = None,
        on_progress: ProgressCallback | None = None,
        is_cancelled: CancelCheck | None = None,
    ) -> Path:
        """Download, verify and put a component in place.

        Cancelling or losing the connection keeps what has arrived, so the next
        attempt continues from there.
        """

        item = component or self._resolve_component(key)
        if not item:
            raise ValueError(f"Unknown component: {key}")
        if item.retired:
            raise ValueError(f"{item.name} is no longer offered. {item.summary}")
        if item.custom and not item.files:
            item = self.describe_repository(item.repo_id, name=item.name)

        store.ensure_dirs()
        if item.custom and item.key not in self._manifest():
            # Not in the catalog, so without a note nobody would know what a
            # download that was interrupted belongs to.
            entry = {"path": str(self.install_path(item)), **_description(item)}
            self._manifest_cache = store.change_manifest(item.key, entry)
        final = self.install_path(item)
        staging = self._staging(item)
        steps = {
            ComponentKind.TOOL: self._install_ffmpeg,
            ComponentKind.ENGINE: self._install_engine,
            ComponentKind.ACCELERATION: self._install_wheels,
        }
        try:
            self._prepare_staging(item, staging)
            _check_space(item, staging)
            version = steps.get(item.kind, self._install_files)(item, staging, on_progress, is_cancelled)
        except Exception:
            if not self._arrived(item):
                self.discard_partial(item.key)  # nothing worth continuing
            raise

        final.parent.mkdir(parents=True, exist_ok=True)
        # The old copy steps aside first. That fails at once, and harmlessly,
        # when something in it is in use.
        aside = self._aside(item)
        store.remove_path(aside)
        try:
            if final.exists():
                final.rename(aside)
        except OSError as exc:
            raise RuntimeError(f"{item.name} is in use, so it was not replaced. Try again when nothing is running.") from exc
        try:
            replace_tree(staging, final)  # waits for a virus scanner that is still reading
        except OSError:
            if aside.exists():
                aside.rename(final)
            raise
        (final / store.DOWNLOAD_NOTE).unlink(missing_ok=True)
        with suppress(OSError):
            store.remove_path(aside)
        self._record(item.key, final, version=version, component=item)
        _emit(on_progress, item.name, 100, f"{item.name} installed")
        return final

    def uninstall(self, key: str) -> None:
        item = self._resolve_component(key)
        if not item:
            raise ValueError(f"Unknown component: {key}")
        store.remove_path(self._staging(item))
        store.remove_path(self.install_path(item))
        store.remove_path(self._aside(item))
        self._forget(item.key)

    def discard_partial(self, key: str) -> None:
        """Delete what an unfinished download left behind."""

        item = self._resolve_component(key)
        if item:
            store.remove_path(self._staging(item))
            if self._state(item) == "missing":
                self._forget(item.key)

    def verify(self, key: str, *, is_cancelled: CancelCheck | None = None) -> list[str] | None:
        """Re-read every file. Returns the names that are missing or wrong.

        ``None`` means that there is nothing to compare with: version 2 kept no
        note of what it unpacked.
        """

        item = self._resolve_component(key)
        if not item:
            raise ValueError(f"Unknown component: {key}")
        folder = self.install_path(item)
        if any(entry.is_archive for entry in item.files):
            known = dict(self._manifest().get(key, {}).get("unpacked") or {})
        else:
            known = {entry.name: entry.sha256 for entry in item.files if entry.sha256}
        if not known:
            return None
        return [
            name for name, expected in known.items()
            if not (folder / name).is_file() or sha256_of(folder / name, is_cancelled=is_cancelled) != expected
        ]  # fmt: skip

    # -- installers -------------------------------------------------------

    def _prepare_staging(self, item: Component, staging: Path) -> None:
        """Keep a partial download only when it is a piece of this exact version."""

        wanted = "\n".join([item.key, item.revision, *(f"{f.name} {f.sha256}" for f in item.files)])
        note = staging / store.DOWNLOAD_NOTE
        try:
            same = note.read_text(encoding="utf-8") == wanted
        except OSError:
            same = False
        if not same:
            store.remove_path(staging)
        staging.mkdir(parents=True, exist_ok=True)
        note.write_text(wanted, encoding="utf-8")

    def _fetch(
        self,
        item: Component,
        files: Iterable[RemoteFile],
        folder: Path,
        on_progress: ProgressCallback | None,
        is_cancelled: CancelCheck | None,
    ) -> list[Path]:
        """Download a component's files, reporting progress over the whole set."""

        entries = list(files)
        total = sum(entry.size for entry in entries) or item.approx_size
        done = 0
        paths = []
        for entry in entries:
            target = folder / entry.name
            if not (entry.size and target.is_file() and target.stat().st_size == entry.size):
                download_file(
                    entry.url,
                    target,
                    label=f"{item.name} · {Path(entry.name).name}" if len(entries) > 1 else item.name,
                    on_progress=on_progress,
                    is_cancelled=is_cancelled,
                    expected_size=entry.size,
                    sha256=entry.sha256,
                    base_downloaded=done,
                    base_total=total,
                )
            done += entry.size or target.stat().st_size
            paths.append(target)
        return paths

    def _install_files(
        self,
        item: Component,
        staging: Path,
        on_progress: ProgressCallback | None,
        is_cancelled: CancelCheck | None,
    ) -> str:
        self._fetch(item, item.files, staging, on_progress, is_cancelled)
        return item.repo_id

    def _install_ffmpeg(
        self,
        item: Component,
        staging: Path,
        on_progress: ProgressCallback | None,
        is_cancelled: CancelCheck | None,
    ) -> str:
        downloads = staging / "_download"
        try:
            archives = self._fetch(item, item.files, downloads, on_progress, is_cancelled)
        except Exception as exc:
            if getattr(exc, "code", None) != 404:
                raise
            archives = self._fetch(item, [_newest_ffmpeg()], downloads, on_progress, is_cancelled)

        _emit(on_progress, item.name, -1, "Unpacking FFmpeg")
        for archive in archives:
            extract_archive(archive, staging, on_progress=on_progress, label=item.name)
        shutil.rmtree(downloads, ignore_errors=True)
        note = staging / store.DOWNLOAD_NOTE
        kept = note.read_text(encoding="utf-8")
        note.unlink()
        flatten_single_root(staging)
        note.write_text(kept, encoding="utf-8")

        names = ("ffmpeg.exe",) if process.IS_WINDOWS else ("ffmpeg",)
        binary = find_first(staging, names)
        if not binary:
            raise RuntimeError("The downloaded FFmpeg archive did not contain an ffmpeg binary.")
        if not process.IS_WINDOWS:
            for name in ("ffmpeg", "ffprobe"):
                found = find_first(staging, (name,))
                if found:
                    found.chmod(found.stat().st_mode | 0o755)
        _prune_ffmpeg(staging)
        return _ffmpeg_version(binary)

    def _install_engine(
        self,
        item: Component,
        staging: Path,
        on_progress: ProgressCallback | None,
        is_cancelled: CancelCheck | None,
    ) -> str:
        downloads = staging / "_download"
        paths = self._fetch(item, item.files, downloads, on_progress, is_cancelled)
        _emit(on_progress, item.name, -1, "Unpacking the engine")
        for entry, path in zip(item.files, paths, strict=True):
            if not entry.is_archive:
                shutil.move(str(path), str(staging / entry.name))
                continue
            unpacked = downloads / (entry.name + ".unpacked")
            extract_archive(path, unpacked, keep=lambda name, entry=entry: _matches(name, entry.members))
            for found in sorted(unpacked.rglob("*")):
                if found.is_file():
                    shutil.move(str(found), str(staging / found.name))
        shutil.rmtree(downloads, ignore_errors=True)
        _supply_vc_runtime(staging)

        _emit(on_progress, item.name, -1, "Looking for graphics cards")
        hardware.engine_devices.cache_clear()
        devices = hardware.engine_devices(staging / "llama-server.exe")
        if devices is None:
            raise RuntimeError(
                "The engine was downloaded but does not start on this computer. Installing the "
                "Microsoft Visual C++ x64 runtime usually fixes this: "
                "https://aka.ms/vs/17/release/vc_redist.x64.exe"
            )
        return ", ".join(devices) or "No graphics card found; it will use the CPU"

    def _install_wheels(
        self,
        item: Component,
        staging: Path,
        on_progress: ProgressCallback | None,
        is_cancelled: CancelCheck | None,
    ) -> str:
        downloads = staging / "_wheels"
        entries = []
        for (dist, version), pinned in zip(item.wheels, item.files, strict=True):
            _emit(on_progress, item.name, 0, f"Looking up {dist}")
            entries.append(_wheel(dist, version, pinned))
        wheels = self._fetch(item, entries, downloads, on_progress, is_cancelled)
        moved = 0
        for wheel in wheels:
            unpacked = downloads / (wheel.name + ".unpacked")
            extract_archive(
                wheel, unpacked, keep=lambda name: _is_library(name), on_progress=on_progress, label=item.name
            )
            for library in unpacked.rglob("*"):
                if library.is_file():
                    shutil.move(str(library), str(staging / library.name))
                    moved += 1
        shutil.rmtree(downloads, ignore_errors=True)
        if not moved:
            raise RuntimeError("The download did not contain any CUDA libraries.")
        return ", ".join(f"{dist} {version}" for dist, version in item.wheels)


# -- helpers ---------------------------------------------------------------


def _description(item: Component) -> dict:
    """What the manifest has to carry to rebuild a component that is not in the catalog."""

    return {
        "custom": True,
        "repo_id": item.repo_id,
        "name": item.name,
        "engine": item.engine,
        "approx_size": item.size,
        "revision": item.revision,
        "files": [[entry.name, entry.size, entry.sha256] for entry in item.files],
    }


def local_model(raw: str) -> tuple[str, Path] | None:
    """Engine and path when *raw* names a model on disk, else ``None``."""

    if not any(sep in raw for sep in ("/", "\\", ":")) and not raw.lower().endswith(".bin"):
        return None
    path = Path(raw).expanduser()
    try:
        if (path / _CT2_WEIGHTS).is_file():
            return CT2, path
        if path.is_file():
            with path.open("rb") as handle:
                if handle.read(4) in (b"lmgg", b"ggml"):
                    return GGML, path
    except OSError:
        return None
    return None


def choose_model_files(siblings: list[dict]) -> tuple[str, list[dict]]:
    """Which files of a repository make a model, and for which engine.

    ggml repositories usually hold one model at several precisions; q5 keeps the
    accuracy at a third of the size, so it wins.
    """

    names = {str(entry.get("rfilename", "")): entry for entry in siblings}
    if _CT2_WEIGHTS in names and _CT2_CONFIG in names:
        return CT2, [entry for name, entry in names.items() if name and _keep_model_file(name)]
    ggml = [name for name in names if fnmatch(name.rsplit("/", 1)[-1].lower(), "ggml*.bin")]
    ggml = [name for name in ggml if "encoder" not in name and ".en" not in name]
    for wanted in ("q5_0", "q5_1", "q8_0", ""):
        match = sorted((name for name in ggml if wanted in name), key=len)
        if match:
            return GGML, [names[match[0]]]
    return "", []


def _keep_model_file(name: str) -> bool:
    lowered = name.lower()
    if Path(lowered).name in _SKIP_NAMES:
        return False
    return not any(lowered.endswith(suffix) for suffix in _SKIP_SUFFIXES)


def _matches(name: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch(name.lower(), pattern.lower()) for pattern in patterns)


def _is_library(name: str) -> bool:
    return name.lower().endswith(".dll") if process.IS_WINDOWS else ".so" in name.lower()


def _check_space(item: Component, staging: Path) -> None:
    needed = item.size - store.dir_size(staging)
    if item.kind is not ComponentKind.MODEL and item.kind is not ComponentKind.TRANSLATION:
        needed = int(needed * 2.2)  # archives need room for their contents as well
    free = store.free_space()
    if free and needed > 0 and free < needed * 1.05:
        raise DownloadError(
            f"{item.name} needs about {store.human_size(needed)} but only {store.human_size(free)} is "
            f"free on the drive holding {store.data_dir()}. Free some space, or choose another folder."
        )


def _supply_vc_runtime(folder: Path) -> None:
    """Give the engine Microsoft's C++ runtime when Windows does not have it.

    Qt ships the same redistributable files, so a clean computer needs no
    separate installer.
    """

    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    if not process.IS_WINDOWS or all((system / name).is_file() for name in _VC_RUNTIME):
        return
    try:
        import PySide6
    except ImportError:
        return
    source = Path(PySide6.__file__).parent
    for name in _VC_RUNTIME:
        candidate = next((p for p in (source / name, source.parent / name) if p.is_file()), None)
        if candidate:
            shutil.copy2(candidate, folder / name)


#: The static builds ship a media player and manuals we never invoke.
_FFMPEG_KEEP_STEMS = {"ffmpeg", "ffprobe"}


def _prune_ffmpeg(root: Path) -> None:
    """Drop everything except the ffmpeg/ffprobe binaries and their libraries."""

    for item in list(root.rglob("*")):
        if not item.is_file() or item.name == store.DOWNLOAD_NOTE:
            continue
        stem = item.stem.lower()
        suffix = item.suffix.lower()
        # Match the executables themselves, not documentation like doc/ffmpeg.html.
        if stem in _FFMPEG_KEEP_STEMS and suffix in {"", ".exe"}:
            continue
        if suffix in {".dll", ".so", ".dylib"} or ".so." in item.name:
            continue
        if item.name.upper().startswith("LICENSE"):
            continue
        item.unlink(missing_ok=True)

    for directory in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()


def _ffmpeg_version(binary: Path) -> str:
    """Ask the binary what it is, rather than guessing from a folder name."""

    try:
        result = process.run([binary, "-version"], timeout=20)
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - defensive
        return ""
    first_line = (result.stdout or "").splitlines()
    parts = first_line[0].split() if first_line else []
    return parts[2] if len(parts) > 2 else ""


def _newest_ffmpeg() -> RemoteFile:
    """The current build of the same FFmpeg branch, with the digest GitHub records."""

    system = "win" if process.IS_WINDOWS else "linux"
    if system not in catalog.FFMPEG_FALLBACK or sys.platform == "darwin":
        raise DownloadError("This FFmpeg build is no longer available. Update the app and try again.")
    repo, tag, name = catalog.FFMPEG_FALLBACK[system]
    release = fetch_json(f"https://api.github.com/repos/{repo}/releases/tags/{tag}")
    for asset in release.get("assets") or []:
        digest = str(asset.get("digest") or "")
        if asset.get("name") == name and digest.startswith("sha256:"):
            return RemoteFile(
                name,
                str(asset["browser_download_url"]),
                int(asset.get("size") or 0),
                digest.removeprefix("sha256:"),
                is_archive=True,
            )
    raise DownloadError("No FFmpeg build could be found. Update the app and try again.")


def _wheel(dist: str, version: str, pinned: RemoteFile) -> RemoteFile:
    """Address of a pinned PyPI wheel. Its digest is the one in our catalog."""

    data = fetch_json(PYPI_API.format(dist=dist, version=version))
    for entry in data.get("urls") or []:
        if entry.get("filename") == pinned.name and not entry.get("yanked"):
            return RemoteFile(pinned.name, str(entry["url"]), pinned.size, pinned.sha256)
    raise DownloadError(f"{dist} {version} is not available for this platform any more. Update the app.")


def _has_ffmpeg() -> bool:
    """Ours, one on PATH, or the one named in Settings."""

    from ..config import detect_ffmpeg, load_config

    return detect_ffmpeg(load_config().ffmpeg_path) is not None


def _emit(on_progress: ProgressCallback | None, label: str, percent: int, detail: str) -> None:
    if on_progress:
        on_progress(Progress(label=label, percent=percent, detail=detail))


#: Shared instance; the GUI and CLI both use this rather than constructing their own.
manager = ComponentManager()
