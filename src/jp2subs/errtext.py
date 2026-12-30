"""Readable, English text for the errors the app shows.

Windows answers ``OSError.strerror`` in its own display language, which would
drop a Portuguese or Japanese sentence into the middle of an English message.
The C runtime's ``os.strerror`` is always English and Python maps the Windows
codes it knows to an ``errno``, so the text is rebuilt from the codes. The
Windows code stays in the message because that is what people search for.

Shared with LyricLoom, where this module was first written.
"""
from __future__ import annotations

import errno
import json
import os
import urllib.error

#: Windows errors whose ``errno`` is too vague to help: Python reports several
#: different sharing and permission problems as EACCES, and unknown ones as EINVAL.
_WINERROR_TEXT = {
    3: "The path was not found",
    5: "Access is denied",
    32: "The file is being used by another process",
    33: "Another process has locked a part of the file",
    80: "The file already exists",
    112: "There is not enough space on the disk",
    123: "The file name, folder name or volume label is not valid",
    145: "The folder is not empty",
    183: "The file already exists",
    193: "The file is not a valid Windows program",
    206: "The file name or extension is too long",
    225: "Windows blocked the file because it contains a virus or unwanted software",
    267: "The folder name is not valid",
    448: "Windows refused to follow a folder link. Close the app and start it again from the Start menu",
    740: "The operation needs administrator rights",
    1223: "The operation was cancelled",
    1314: "The account does not have the required privilege",
    1920: "The file cannot be accessed by the system",
}

_HTTP_HINTS = {
    401: "the key was not accepted",
    402: "the account has no credit left",
    403: "access was refused",
    404: "nothing was found at that address",
    413: "the request was too large",
    429: "too many requests, or the quota is used up",
    456: "the DeepL quota for this period is used up",
}


def _code_text(number: int | None, winerror: int) -> str:
    known = _WINERROR_TEXT.get(winerror)
    if known:
        return known
    if number not in (None, errno.EINVAL):
        return os.strerror(number)
    return "Windows could not complete the operation"


def os_error_text(exc: OSError) -> str:
    """The message of *exc* in English, whatever the Windows display language."""

    winerror = getattr(exc, "winerror", None)
    if winerror is None:
        return str(exc)
    text = f"[WinError {winerror}] {_code_text(exc.errno, winerror)}"
    names = [repr(str(name)) for name in (exc.filename, exc.filename2) if name is not None]
    if names:
        text += ": " + " -> ".join(names)
    return text


def sentence(text: object) -> str:
    """The same text with a full stop, so that another sentence can follow."""

    said = str(text).strip()
    return said if said.endswith((".", "!", "?", "…")) else f"{said}."


def http_error_text(exc: urllib.error.HTTPError) -> str:
    """What a web service said, not just the status line.

    The body of an API error is where the reason is. It is read once and cached
    on the exception, since the stream can only be consumed once.
    """

    hint = _HTTP_HINTS.get(exc.code, "")
    detail = http_error_detail(exc)
    text = f"HTTP {exc.code}"
    if hint:
        text += f" ({hint})"
    return f"{text}: {detail}" if detail else text


def http_error_detail(exc: urllib.error.HTTPError) -> str:
    body = http_error_body(exc)
    try:
        data = json.loads(body)
    except ValueError:
        return " ".join(body.split())[:300]
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        return str(data)[:300]
    error = data.get("error", data)
    if isinstance(error, dict):
        return str(error.get("message") or error.get("detail") or error)[:300]
    return str(error)[:300]


def http_error_body(exc: urllib.error.HTTPError) -> str:
    cached = getattr(exc, "_jp2subs_body", None)
    if cached is None:
        try:
            cached = exc.read().decode("utf-8", "replace")
        except (OSError, ValueError, AttributeError):
            cached = ""
        exc._jp2subs_body = cached  # type: ignore[attr-defined]
    return cached


def message_text(exc: BaseException) -> str:
    """The message of any exception, fit for a dialog."""

    if isinstance(exc, urllib.error.HTTPError):
        return http_error_text(exc)
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        inner = message_text(reason) if isinstance(reason, BaseException) else str(reason)
        return f"Could not reach the server: {inner}"
    if isinstance(exc, OSError):
        return os_error_text(exc).strip()
    return str(exc).strip() or type(exc).__name__
