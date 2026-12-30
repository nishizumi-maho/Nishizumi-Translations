"""What works, what is missing, and a report that is safe to paste into a bug report."""
from __future__ import annotations

import os
import platform
import re
import sys
from dataclasses import dataclass
from importlib import metadata, util
from pathlib import Path

from . import __version__, hardware


@dataclass(frozen=True)
class Check:
    """One thing the app relies on."""

    name: str
    #: ``True`` works, ``False`` needs fixing, ``None`` is optional and not set up.
    ok: bool | None
    detail: str
    #: What to do about it, when there is something to do.
    fix: str = ""


def checks() -> list[Check]:
    """Everything a run depends on, in the order a run needs it."""

    return [_folder(), _ffmpeg(), _engine(), _speech_models(), _faster_whisper(), _translation()]


def problems() -> list[Check]:
    return [item for item in checks() if item.ok is False]


def _folder() -> Check:
    from .runtime import store
    from .runtime.manager import manager

    folder = store.data_dir()
    free = store.free_space()
    problem = store.unreachable() or (store.validate_location(folder) if folder.exists() else "")
    if problem:
        return Check("Download folder", False, str(folder), problem)
    detail = f"{folder} · {store.human_size(manager.total_size())} used"
    if free:
        detail += f", {store.human_size(free)} free"
    return Check("Download folder", True, detail)


def _ffmpeg() -> Check:
    from .config import detect_ffmpeg, detect_ffprobe, load_config
    from .video import ffmpeg_version

    configured = load_config().ffmpeg_path
    path = detect_ffmpeg(configured)
    if not path:
        return Check("FFmpeg", False, "not found", "Run 'jp2subs components install ffmpeg'.")
    try:
        version = ffmpeg_version().split(" Copyright", 1)[0]
    except RuntimeError as exc:
        return Check("FFmpeg", False, f"{path}: {exc}", "Reinstall it with 'jp2subs components install ffmpeg'.")
    if not detect_ffprobe(configured):
        return Check("FFmpeg", False, f"{version}, but ffprobe is missing", "Reinstall it from the Components page.")
    return Check("FFmpeg", True, f"{version} · {path}")


def _engine() -> Check:
    from .runtime import catalog
    from .runtime.manager import manager

    name = "Graphics card engine"
    if catalog.engine_component() is None and manager.whisper_tools() is None:
        return Check(name, None, "not available for this system; faster-whisper models are used instead")
    server = manager.llama_server()
    if manager.whisper_tools() is None or server is None:
        needed = any(item.engine == catalog.GGML for item in manager.installed_models())
        fix = "Run 'jp2subs components install engine'."
        return Check(name, False if needed else None, "not installed", fix)
    devices = hardware.engine_devices(server)
    if devices is None:
        return Check(name, False, "installed but does not start", "Reinstall it with 'jp2subs components install engine'.")
    return Check(name, True, f"runs on {', '.join(devices)}" if devices else "runs on the CPU, no graphics card found")


def _speech_models() -> Check:
    from .runtime.manager import manager

    ready = manager.ready_models()
    if not ready:
        return Check("Speech model", False, "none that can run", "Run 'jp2subs setup' to install the recommended one.")
    return Check("Speech model", True, ", ".join(name for name, _label in ready))


def _faster_whisper() -> Check:
    from .runtime import catalog
    from .runtime.manager import manager

    name = "faster-whisper"
    if util.find_spec("faster_whisper") is None:
        needed = any(item.engine == catalog.CT2 for item in manager.installed_models())
        fix = "Install it with: pip install \"jp2subs[asr]\". The Windows installer includes it."
        return Check(name, False if needed else None, "not installed", fix)
    detail = _version("faster-whisper")
    if manager.cuda_bin_dir():
        detail += ", NVIDIA libraries installed"
    return Check(name, True, detail)


def _translation() -> Check:
    from .translation import available_engines

    engines = available_engines()
    ready = [engine.name for engine in engines if engine.ready]
    if ready:
        return Check("Translation", True, ", ".join(ready))
    return Check("Translation", None, "not set up", engines[0].reason)


# -- report ----------------------------------------------------------------

PACKAGES = (
    "faster-whisper", "ctranslate2", "onnxruntime", "PySide6-Essentials", "SudachiPy", "budoux", "typer",
)  # fmt: skip


def _version(package: str) -> str:
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return "?"


def report() -> str:
    """Plain text describing this installation. No file names, no keys, no user name."""

    from .config import load_config
    from .runtime.manager import local_model, manager

    packaged = "installer" if getattr(sys, "frozen", False) else "source"
    lines = [
        f"Nishizumi Translations {__version__} ({packaged})",
        f"System: {platform.platform()}, Python {platform.python_version()}",
        f"Graphics: {', '.join(f'{gpu.name} {gpu.memory / hardware.GiB:.0f} GB' for gpu in hardware.gpus()) or 'none found'}",
        f"Processor: {os.cpu_count()} threads",
        "",
    ]
    for item in checks():
        mark = {True: "ok", False: "PROBLEM", None: "not set up"}[item.ok]
        lines.append(f"{item.name}: {mark} - {item.detail}" + (f" -> {item.fix}" if item.fix and item.ok is False else ""))
    installed = [status for status in manager.statuses() if status.installed or status.damaged]
    lines += ["", "Components:"]
    lines += [f"  {status.key} {status.version}{' DAMAGED' if status.damaged else ''}".rstrip() for status in installed]
    lines += ["", "Packages: " + ", ".join(f"{name} {_version(name)}" for name in PACKAGES)]
    text = "\n".join(lines)
    model = load_config().defaults.model_size
    return anonymous(text.replace(model, "a model from this computer") if local_model(model) else text)


def anonymous(text: str) -> str:
    """Take the user's folder and name out of *text*."""

    home = Path.home()
    for spelled in {str(home), home.as_posix()}:
        text = re.sub(re.escape(spelled), "~", text, flags=re.IGNORECASE)
    if len(home.name) > 2:
        text = re.sub(rf"(?<=[\\/]){re.escape(home.name)}(?=[\\/])", "<user>", text, flags=re.IGNORECASE)
    return text
