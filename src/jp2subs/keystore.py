"""API keys, kept out of ``config.toml``.

On Windows each key is encrypted with DPAPI for the current user, so a copied
config folder or a pasted screenshot of ``config.toml`` gives nothing away.
Elsewhere the file is readable by its owner only. An environment variable
always wins, which suits scripts and shared machines.

The DPAPI calls come from LyricLoom.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
from pathlib import Path

FILE_NAME = "keys.json"
_PROTECTED = "dpapi:"
_PLAIN = "plain:"

#: Service name to the environment variable its own tools already use.
ENVIRONMENT = {
    "deepl": "DEEPL_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}


def path() -> Path:
    from .config import app_config_dir

    return app_config_dir() / FILE_NAME


def get(service: str) -> str:
    """The key for *service*, or an empty string when there is none."""

    variable = ENVIRONMENT.get(service)
    if variable and os.environ.get(variable, "").strip():
        return os.environ[variable].strip()
    return _decode(_load().get(service, ""))


def is_from_environment(service: str) -> bool:
    variable = ENVIRONMENT.get(service)
    return bool(variable and os.environ.get(variable, "").strip())


def put(service: str, key: str | None) -> None:
    """Store *key*, or forget it when it is empty."""

    data = _load(certain=True)
    value = (key or "").strip()
    if value:
        data[service] = _encode(value)
    elif service in data:
        del data[service]
    else:
        return
    _save(data)


# -- file ------------------------------------------------------------------


def _load(*, certain: bool = False) -> dict[str, str]:
    """What is stored. With *certain* a file that cannot be read raises an OSError:
    written back as if it were empty, it would lose every other key.
    """

    for attempt in range(4):
        try:
            data = json.loads(path().read_text(encoding="utf-8"))
            break
        except (FileNotFoundError, ValueError):
            return {}
        except OSError:  # held by another program, usually for a moment
            if attempt == 3:
                if certain:
                    raise
                return {}
            time.sleep(0.05 * (attempt + 1))
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _save(data: dict[str, str]) -> None:
    from .runtime.download import replace_atomically

    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if not data:
        target.unlink(missing_ok=True)
        return
    temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
    replace_atomically(temporary, target)


def _encode(value: str) -> str:
    raw = value.encode("utf-8")
    if sys.platform.startswith("win"):
        return _PROTECTED + base64.b64encode(_dpapi(raw, protect=True)).decode("ascii")
    return _PLAIN + base64.b64encode(raw).decode("ascii")


def _decode(stored: str) -> str:
    try:
        if stored.startswith(_PROTECTED):
            return _dpapi(base64.b64decode(stored[len(_PROTECTED) :]), protect=False).decode("utf-8")
        if stored.startswith(_PLAIN):
            return base64.b64decode(stored[len(_PLAIN) :]).decode("utf-8")
    except (OSError, ValueError):
        # Encrypted by another Windows account, or damaged: the user has to add
        # it again, which the settings page shows as "no key".
        return ""
    return ""


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    """CryptProtectData / CryptUnprotectData for the current Windows user."""

    if not sys.platform.startswith("win"):
        raise OSError("Windows DPAPI is not available on this platform")
    import ctypes
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source = DataBlob(len(data), buffer)
    result = DataBlob()
    no_prompt = 0x1

    if protect:
        function = crypt32.CryptProtectData
        description: object = "Nishizumi Translations API key"
        description_type: object = wintypes.LPCWSTR
    else:
        function = crypt32.CryptUnprotectData
        description = None
        description_type = ctypes.c_void_p
    function.argtypes = [
        ctypes.POINTER(DataBlob),
        description_type,
        ctypes.POINTER(DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DataBlob),
    ]
    function.restype = wintypes.BOOL
    if not function(ctypes.byref(source), description, None, None, None, no_prompt, ctypes.byref(result)):
        raise OSError(ctypes.get_last_error(), "Windows could not encrypt or decrypt the key")
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        kernel32.LocalFree(ctypes.cast(result.pbData, ctypes.c_void_p))
