"""Settings, kept in ``config.toml`` in the user's configuration folder.

A settings file must never be the reason the app does not start. A value of the
wrong kind falls back to its default, and a file that cannot be read at all is
put aside and reported instead of raising. API keys are not in this file; see
:mod:`jp2subs.keystore`.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

#: Written into the file so a later version knows what it is reading.
CONFIG_VERSION = 3

_lock = threading.RLock()
_notices: list[str] = []
_told: set[str] = set()


def app_config_dir() -> Path:
    """``%APPDATA%/jp2subs`` on Windows, ``~/.config/jp2subs`` elsewhere."""

    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "jp2subs"
    return Path.home() / ".config" / "jp2subs"


def default_config_path() -> Path:
    return app_config_dir() / "config.toml"


def _notice(text: str) -> None:
    """Queue something to tell the user, once per run however often it comes up."""

    if text not in _told:
        _told.add(text)
        _notices.append(text)


def take_notices() -> list[str]:
    """Things the user should hear about once, such as a setting that was replaced."""

    with _lock:
        found = list(_notices)
        _notices.clear()
    return found


@dataclass
class TranslationConfig:
    enabled: bool = False
    #: ``local``, ``openai`` or ``deepl``. ``offline`` is the NLLB model of
    #: earlier versions, for people who still have it.
    provider: str = "local"
    target_languages: list[str] = field(default_factory=list)
    #: Also write a track with the translation on top and Japanese underneath.
    bilingual: bool = False
    #: Which service ``openai`` talks to; see :mod:`jp2subs.translation.presets`.
    preset: str = "openai"
    #: Address and model, where they differ from what the preset suggests.
    base_url: str = ""
    model: str = ""
    #: Installed translator to use, such as ``translate:hy-mt3-7b``. Empty picks the best one.
    local_model: str = ""
    keep_honorifics: bool = True
    #: ``Japanese = translation`` pairs, one per line.
    glossary: str = ""
    #: What the video is about, for engines that read it.
    synopsis: str = ""

    @property
    def address(self) -> str:
        """Where the ``openai`` engine sends its requests."""

        from .translation import presets

        return (self.base_url.strip() or presets.get(self.preset).base_url).rstrip("/")

    def key_for(self, service: str) -> str:
        """The API key for a service or preset, or an empty string."""

        from . import keystore

        return keystore.get(service)


@dataclass
class AppSettings:
    """Preferences for the desktop app itself rather than the pipeline."""

    #: ``system``, ``dark`` or ``light``.
    theme: str = "system"
    check_updates_on_start: bool = True
    include_prereleases: bool = False
    setup_completed: bool = False
    open_output_when_done: bool = False
    #: Put a copy of each subtitle next to the video, where players look for it.
    copy_next_to_video: bool = False
    prefer_gpu: bool = True
    #: The suggestion to install the graphics card engine was turned down.
    hide_engine_tip: bool = False
    last_update_check: str | None = None


@dataclass
class DefaultsConfig:
    """How speech is recognised and laid out unless a job says otherwise."""

    #: Component key, model name, or the path of a model of the user's own.
    model_size: str = "large-v3-turbo"
    beam_size: int = 5
    vad: bool = True
    #: Lift quiet voices before listening.
    level_audio: bool = False
    subtitle_format: str = "srt"
    romaji: bool = False
    #: Widest Japanese line, in full-width characters.
    line_length: int = 20
    max_lines: int = 2
    best_of: int | None = None
    patience: float | None = None
    length_penalty: float | None = None
    threads: int | None = None
    compute_type: str | None = None
    extra_asr_args: dict[str, object] | None = None

    def __post_init__(self) -> None:
        self.beam_size = min(20, max(1, self.beam_size))
        self.line_length = min(40, max(8, self.line_length))
        self.max_lines = min(4, max(1, self.max_lines))
        if self.subtitle_format not in ("srt", "vtt", "ass"):
            self.subtitle_format = "srt"


@dataclass
class AppConfig:
    ffmpeg_path: str | None = None
    translation: TranslationConfig = field(default_factory=TranslationConfig)
    defaults: DefaultsConfig = field(default_factory=DefaultsConfig)
    app: AppSettings = field(default_factory=AppSettings)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AppConfig:
        ffmpeg = data.get("ffmpeg_path")
        return cls(
            ffmpeg_path=ffmpeg if isinstance(ffmpeg, str) and ffmpeg else None,
            translation=TranslationConfig(**_usable(TranslationConfig, data.get("translation"))),
            defaults=DefaultsConfig(**_usable(DefaultsConfig, data.get("defaults"))),
            app=AppSettings(**_usable(AppSettings, data.get("app"))),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": CONFIG_VERSION,
            "ffmpeg_path": self.ffmpeg_path,
            "translation": asdict(self.translation),
            "defaults": asdict(self.defaults),
            "app": asdict(self.app),
        }


# -- ffmpeg ----------------------------------------------------------------


def detect_ffmpeg(configured_path: str | None = None) -> str | None:
    """Return the ffmpeg binary path if available.

    Preference order: an explicitly configured path that still exists, then the
    copy the app downloaded for the user, then whatever is on ``PATH``.
    """

    if configured_path and _is_program(configured_path):
        return configured_path
    from .runtime.manager import manager

    return manager.ffmpeg_binary() or shutil.which("ffmpeg")


def detect_ffprobe(configured_ffmpeg_path: str | None = None) -> str | None:
    """Return the ffprobe binary path, preferring the configured ffmpeg folder."""

    if configured_ffmpeg_path:
        ffmpeg_path = Path(configured_ffmpeg_path)
        candidate_name = "ffprobe.exe" if ffmpeg_path.suffix.lower() == ".exe" else "ffprobe"
        sibling = ffmpeg_path.with_name(candidate_name)
        if sibling.is_file():
            return str(sibling)
    from .runtime.manager import manager

    return manager.ffprobe_binary() or shutil.which("ffprobe")


def _is_program(path: str) -> bool:
    return Path(path).is_file() or shutil.which(path) is not None


def resolve_media_tool(binary: str) -> str:
    """Resolve ffmpeg/ffprobe through saved config while leaving other commands unchanged."""

    name = Path(binary).name.lower()
    if name not in {"ffmpeg", "ffmpeg.exe", "ffprobe", "ffprobe.exe"}:
        return binary

    cfg = load_config()
    if name in {"ffmpeg", "ffmpeg.exe"}:
        return detect_ffmpeg(cfg.ffmpeg_path) or binary
    return detect_ffprobe(cfg.ffmpeg_path) or binary


# -- reading ---------------------------------------------------------------


def load_config(path: Path | None = None) -> AppConfig:
    """Read the settings. Never raises because of what the file contains."""

    config_path = Path(path) if path else default_config_path()
    with _lock:
        try:
            text = _read(config_path)
        except FileNotFoundError:
            return AppConfig()
        except OSError as exc:
            _notice(f"Your settings could not be read, so the defaults are in use for now: {exc}")
            return AppConfig()
        except UnicodeDecodeError:
            return _start_over(config_path)

        try:
            data = json.loads(text) if text.lstrip().startswith("{") else _parse_toml(text)
        except ValueError:  # includes tomllib.TOMLDecodeError
            return _start_over(config_path)
        if not isinstance(data, dict):
            return _start_over(config_path)

        version = data.get("version")
        if not isinstance(version, int) or version < CONFIG_VERSION:
            left_behind: list[str] = []
            config = AppConfig.from_dict(_migrate(data, left_behind))
            if path is None:
                try:
                    if left_behind:
                        _keep_old_file(config_path, left_behind)
                    save_config(config)
                except OSError:
                    pass  # A read-only folder: the same conversion happens next time.
            return config
        return AppConfig.from_dict(data)


def _read(path: Path) -> str:
    """The file's text. Another program may hold it open for a moment."""

    for attempt in range(4):
        try:
            return path.read_text(encoding="utf-8-sig")
        except PermissionError:
            if attempt == 3:
                raise
            time.sleep(0.05 * (attempt + 1))
    raise AssertionError("unreachable")  # pragma: no cover


def _start_over(path: Path) -> AppConfig:
    """Put an unreadable file aside and carry on with the defaults."""

    aside = path.with_name(f"{path.stem}.broken{path.suffix}")
    try:
        os.replace(path, aside)
        kept = f" The old file is kept as {aside.name}."
    except OSError:
        kept = ""
    _notice(f"Your settings file was damaged, so the app started with the default settings.{kept}")
    return AppConfig()


def _parse_toml(raw: str) -> dict[str, Any]:
    import tomllib

    return tomllib.loads(_HAND_TYPED_PATH.sub(_double_backslashes, raw))


#: A Windows path pasted with single backslashes. TOML reads ``C:\\tools`` typed
#: that way as a tab followed by "ools", or refuses the file altogether.
_HAND_TYPED_PATH = re.compile(r'^(\s*\w+\s*=\s*")([A-Za-z]:\\(?!\\)[^"\n]*)(")', re.MULTILINE)


def _double_backslashes(match: re.Match[str]) -> str:
    return match.group(1) + match.group(2).replace("\\", "\\\\") + match.group(3)


def _usable(kind: type, data: Any) -> dict[str, Any]:
    """The entries of *data* that fit the fields of a dataclass."""

    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    for item in fields(kind):
        if item.name in data:
            fits, value = _fit(str(item.type), data[item.name])
            if fits:
                out[item.name] = value
    return out


def _fit(declared: str, value: Any) -> tuple[bool, Any]:
    kind = declared.removesuffix(" | None")
    if kind == "bool":
        return isinstance(value, bool), value
    if kind == "int":
        return isinstance(value, int) and not isinstance(value, bool), value
    if kind == "float":
        fits = isinstance(value, int | float) and not isinstance(value, bool)
        return fits, float(value) if fits else value
    if kind == "str":
        return isinstance(value, str), value
    if kind.startswith("list"):
        return isinstance(value, list), [str(item) for item in value] if isinstance(value, list) else value
    return isinstance(value, dict), value


# -- earlier versions ------------------------------------------------------


def _keep_old_file(path: Path, services: list[str]) -> None:
    """Some keys could not be stored, so the file they are in must not be replaced without a copy."""

    aside = path.with_name(f"{path.stem}.old{path.suffix}")
    shutil.copyfile(path, aside)
    _notice(
        f"Your key for {' and '.join(services)} could not be stored safely. It is still in {aside.name}, "
        f"in the settings folder. Add it again in Settings, then delete that file."
    )


def _migrate(data: dict[str, Any], left_behind: list[str]) -> dict[str, Any]:
    """Bring settings written by 2.x up to date, moving API keys out of the file.

    Services whose key could not be stored are added to *left_behind*.
    """

    from . import keystore
    from .translation import presets

    data = dict(data)
    old = data.get("translation")
    old = dict(old) if isinstance(old, dict) else {}

    address = str(old.pop("openai_base_url", "") or "").strip().rstrip("/")
    preset = presets.for_url(address) if address else presets.get(presets.OPENAI)
    old["preset"] = preset.key
    if address and address != preset.base_url:
        old["base_url"] = address

    keys = {"deepl": old.pop("deepl_api_key", None), preset.key: old.pop("openai_api_key", None)}
    for service, key in keys.items():
        if isinstance(key, str) and key.strip():
            try:
                keystore.put(service, key)
            except OSError:
                left_behind.append(service)

    model = str(old.pop("openai_model", "") or "").strip()
    if preset.key == presets.OPENAI and model in presets.RETIRED_OPENAI_MODELS:
        if old.get("provider") == "openai":
            _notice(
                f"OpenAI is retiring {model}, so translations now use {preset.model}. "
                "You can choose another model in Settings."
            )
        model = ""
    old["model"] = "" if model == preset.model else model

    if old.get("provider") == "offline":
        from .runtime.manager import manager

        if not manager.has_translation_model():
            old["provider"] = "local"
    data["translation"] = old

    defaults = data.get("defaults")
    if isinstance(defaults, dict) and isinstance(defaults.get("extra_asr_args"), dict):
        # 2.x wrote these two into every file, and they hurt recognition.
        extra = {k: v for k, v in defaults["extra_asr_args"].items() if k not in ("suppress_blank", "suppress_tokens")}
        data["defaults"] = {**defaults, "extra_asr_args": extra}
    return data


# -- writing ---------------------------------------------------------------


def save_config(config: AppConfig, path: Path | None = None) -> Path:
    """Write the settings. A crash halfway leaves the previous file in place."""

    import tomli_w

    from .runtime.download import replace_atomically

    config_path = Path(path) if path else default_config_path()
    text = tomli_w.dumps(_without_none(config.to_dict()), multiline_strings=True)
    with _lock:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = config_path.with_name(f"{config_path.name}.{os.getpid()}.tmp")
        temporary.write_text(text, encoding="utf-8", newline="\n")
        replace_atomically(temporary, config_path)
    return config_path


def _without_none(value: Any) -> Any:
    """TOML has no null; a missing entry reads back as the default."""

    if isinstance(value, dict):
        return {key: _without_none(item) for key, item in value.items() if item is not None}
    if isinstance(value, str):
        return value.replace("\r\n", "\n").replace("\r", "\n")
    return value
