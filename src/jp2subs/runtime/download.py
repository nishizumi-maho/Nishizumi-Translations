"""Resumable, verified HTTPS downloads and archive extraction.

A file only takes its final name once its size, and its SHA-256 when one is
known, match. Until then it is a ``.part`` file that a later attempt picks up
where it stopped. Only the standard library is used, so the frozen app never
depends on ``requests`` being importable; certificates come from the operating
system, which keeps downloads working behind a company proxy.
"""
from __future__ import annotations

import errno
import hashlib
import ipaddress
import json
import shutil
import ssl
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from .. import __version__

USER_AGENT = f"jp2subs/{__version__} (+https://github.com/nishizumi-maho/Nishizumi-Translations)"
CHUNK_SIZE = 1024 * 512
NETWORK_TIMEOUT = 60

#: Waits between attempts at a transfer that keeps failing, in seconds.
_RETRY_DELAYS = (1.0, 3.0, 8.0)
#: How long to keep trying a rename a virus scanner is sitting on, in seconds.
_REPLACE_DELAYS = (0.2, 0.4, 0.8, 1.6, 3.0, 5.0, 5.0, 5.0, 5.0)


class DownloadCancelled(RuntimeError):
    """Raised when a caller's ``is_cancelled`` callback returns True."""


class DownloadError(RuntimeError):
    """The file did not arrive, or is not the file that was asked for."""


@dataclass
class Progress:
    """A single progress tick, shaped for direct display in a UI."""

    label: str
    downloaded: int = 0
    total: int = 0
    #: 0-100 for the whole operation, or -1 when the total is unknown.
    percent: int = 0
    speed_bps: float = 0.0
    eta_seconds: float | None = None
    detail: str = ""


ProgressCallback = Callable[[Progress], None]
CancelCheck = Callable[[], bool]


# -- requests --------------------------------------------------------------


@lru_cache(maxsize=1)
def _ssl_context() -> ssl.SSLContext:
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:  # pragma: no cover - a trimmed-down install
        return ssl.create_default_context()


def is_local(url: str) -> bool:
    """Whether *url* points at this machine, where plain HTTP is fine."""

    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1"}


def _is_home_network(url: str) -> bool:
    """An address that only exists at home, such as another computer running Ollama."""

    host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return bool(host) and ("." not in host or host.endswith(_HOME_NAMES))


#: Endings that no server on the internet can have (RFC 6762, RFC 8375, ICANN),
#: and Tailscale's, which is encrypted all the way.
_HOME_NAMES = (".local", ".lan", ".home", ".internal", ".home.arpa", ".ts.net")


def _check_url(url: str, *, redirected: bool = False) -> None:
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme == "https" or (scheme == "http" and is_local(url)):
        return
    # Somebody typed this address in. No server on the internet gets to send us there.
    if scheme == "http" and not redirected and _is_home_network(url):
        return
    raise DownloadError(
        f"Refusing to use an address that is not HTTPS: {url}. Plain HTTP is fine for a computer in your own "
        "network, given by its IP address or a name such as 'nas'."
    )


class _SafeRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but never from HTTPS down to plain HTTP."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl, redirected=True)
        follow = super().redirect_request(req, fp, code, msg, headers, newurl)
        # A key belongs to the host it was sent to, not to wherever that host
        # points: file hosts redirect to a storage provider.
        if follow is not None:
            here = urllib.parse.urlsplit(req.full_url).hostname
            if urllib.parse.urlsplit(newurl).hostname != here:
                for name in ("Authorization", "X-api-key"):
                    follow.headers.pop(name, None)
                    follow.unredirected_hdrs.pop(name, None)
        return follow


def _open(request: urllib.request.Request, timeout: float):
    _check_url(request.full_url)
    handlers: list[urllib.request.BaseHandler] = [
        urllib.request.HTTPSHandler(context=_ssl_context()),
        _SafeRedirects(),
    ]
    if is_local(request.full_url) or _is_home_network(request.full_url):
        # Python would send even this to the proxy of the system, which cannot
        # reach it, and which has no business reading the dialogue.
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers).open(request, timeout=timeout)


def _request(url: str, *, headers: dict[str, str] | None = None) -> urllib.request.Request:
    merged = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
    if headers:
        merged.update(headers)
    return urllib.request.Request(url, headers=merged)


def fetch_bytes(
    url: str, *, headers: dict[str, str] | None = None, timeout: float = NETWORK_TIMEOUT
) -> bytes:
    with _open(_request(url, headers=headers), timeout) as response:
        return response.read()


def fetch_json(url: str, *, headers: dict[str, str] | None = None, timeout: float = NETWORK_TIMEOUT) -> Any:
    merged = {"Accept": "application/json"}
    if headers:
        merged.update(headers)
    return json.loads(fetch_bytes(url, headers=merged, timeout=timeout).decode("utf-8"))


def post_json(
    url: str,
    payload: Any,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = NETWORK_TIMEOUT,
) -> Any:
    """POST a JSON body and decode the JSON response."""

    # Japanese stays as it is: escaping it doubles the size of a request, and
    # services such as DeepL limit that size.
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    merged = {"User-Agent": USER_AGENT, "Content-Type": "application/json", "Accept": "application/json"}
    if headers:
        merged.update(headers)
    request = urllib.request.Request(url, data=body, headers=merged, method="POST")
    with _open(request, timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def remote_size(url: str, *, timeout: float = NETWORK_TIMEOUT) -> int:
    """Content length for ``url``, or 0 when the server will not say."""

    request = _request(url)
    request.method = "HEAD"
    try:
        with _open(request, timeout) as response:
            return int(response.headers.get("Content-Length") or 0)
    except (urllib.error.URLError, DownloadError, ValueError, OSError):
        return 0


# -- downloading -----------------------------------------------------------


def _check_cancelled(is_cancelled: CancelCheck | None) -> None:
    if is_cancelled and is_cancelled():
        raise DownloadCancelled("Cancelled by user")


def sha256_of(path: Path, *, is_cancelled: CancelCheck | None = None) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while chunk := handle.read(1 << 22):
            _check_cancelled(is_cancelled)
            digest.update(chunk)
    return digest.hexdigest()


def download_file(
    url: str,
    dest: Path,
    *,
    label: str | None = None,
    on_progress: ProgressCallback | None = None,
    is_cancelled: CancelCheck | None = None,
    resume: bool = True,
    expected_size: int = 0,
    sha256: str = "",
    base_downloaded: int = 0,
    base_total: int = 0,
) -> Path:
    """Download ``url`` to ``dest`` and check that it is complete and correct.

    A dropped connection is retried and continues where it stopped. With
    ``expected_size`` or ``sha256`` the finished file must match exactly.
    ``base_downloaded``/``base_total`` let a caller fold this file into a larger
    operation so the reported percentage covers the whole set.
    """

    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    if not resume:
        part.unlink(missing_ok=True)
    display = label or dest.name
    meter = _Meter(display, on_progress, base_downloaded, base_total, expected_size)

    last: Exception | None = None
    for attempt in range(len(_RETRY_DELAYS) + 1):
        _check_cancelled(is_cancelled)
        if attempt:
            time.sleep(_RETRY_DELAYS[attempt - 1])
        try:
            _transfer(url, part, meter, is_cancelled, expected_size)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and part.exists():
                part.unlink(missing_ok=True)  # what we have is not a piece of this file
                last = exc
                continue
            if exc.code < 500 and exc.code not in (408, 429):
                raise
            last = exc
            continue
        except (urllib.error.URLError, ConnectionError, TimeoutError, _Incomplete) as exc:
            last = exc
            continue
        break
    else:
        raise DownloadError(f"{display} could not be downloaded: {last}") from last

    _verify(part, display, expected_size, sha256, is_cancelled)
    return replace_atomically(part, dest)


class _Incomplete(Exception):
    """The server closed the connection before sending everything it announced."""


def _transfer(
    url: str, part: Path, meter: _Meter, is_cancelled: CancelCheck | None, expected_size: int
) -> None:
    already = part.stat().st_size if part.exists() else 0
    if expected_size and already == expected_size:
        return
    if expected_size and already > expected_size:
        part.unlink()
        already = 0
    headers = {"Range": f"bytes={already}-"} if already else {}
    with _open(_request(url, headers=headers), NETWORK_TIMEOUT) as response:
        if already and response.status != 206:
            already = 0  # the server ignored the range, so this is the whole file again
        announced = int(response.headers.get("Content-Length") or 0)
        total = already + announced if announced else expected_size
        meter.start(already, total)
        done = already
        with part.open("ab" if already else "wb") as handle:
            while True:
                _check_cancelled(is_cancelled)
                chunk = response.read(CHUNK_SIZE)
                if not chunk:
                    break
                handle.write(chunk)
                done += len(chunk)
                meter.update(done)
    # http.client reports a connection that dropped early as a normal end.
    if total and done < total:
        raise _Incomplete(f"the connection ended after {done:,} of {total:,} bytes")


class _Meter:
    """Turns byte counts into progress ticks, a few times a second."""

    def __init__(
        self, label: str, callback: ProgressCallback | None, base: int, base_total: int, expected: int
    ):
        self.label, self.callback = label, callback
        self.base, self.base_total, self.expected = base, base_total, expected
        self.total = base_total or expected
        self.started = time.monotonic()
        self.first = 0
        self.last = 0.0

    def start(self, already: int, total: int) -> None:
        self.total = self.base_total or total or self.expected
        self.started = time.monotonic()
        self.first = already

    def update(self, done: int) -> None:
        now = time.monotonic()
        overall = self.base + done
        if not self.callback or (now - self.last < 0.2 and overall != self.total):
            return
        self.last = now
        speed = (done - self.first) / max(now - self.started, 1e-6)
        eta = max(self.total - overall, 0) / speed if speed > 0 and self.total else None
        self.callback(
            Progress(
                label=self.label,
                downloaded=overall,
                total=self.total,
                percent=min(100, int(overall * 100 / self.total)) if self.total else -1,
                speed_bps=speed,
                eta_seconds=eta,
                detail=self.label,
            )
        )


def _verify(
    part: Path, label: str, expected_size: int, sha256: str, is_cancelled: CancelCheck | None
) -> None:
    size = part.stat().st_size
    if expected_size and size != expected_size:
        part.unlink(missing_ok=True)
        raise DownloadError(f"{label} has the wrong size: {size:,} bytes instead of {expected_size:,}.")
    if sha256 and sha256_of(part, is_cancelled=is_cancelled) != sha256.lower():
        part.unlink(missing_ok=True)
        raise DownloadError(
            f"{label} did not match its published checksum and was deleted. "
            "Try again; if it keeps happening, something on the network is changing the file."
        )


# -- putting files in place ------------------------------------------------


def replace_atomically(source: Path, dest: Path) -> Path:
    """Move *source* onto *dest*, waiting out whatever is holding the file.

    On Windows an antivirus opens a file the moment the last handle closes, and
    a rename inside that window fails with "access denied", which names the
    symptom and not the cause. It is worst exactly where it hurts: right after
    a large download. Waiting is nearly always enough. When it is not, copying
    still works, because a copy never has to unlink the file being scanned.
    """

    for delay in _REPLACE_DELAYS:
        try:
            source.replace(dest)
            return dest
        except PermissionError:
            time.sleep(delay)
        except OSError as exc:
            # A data folder that spans two drives needs the copy path instead.
            if exc.errno != errno.EXDEV:
                raise
            break

    shutil.copyfile(source, dest)
    try:
        source.unlink()
    except OSError:  # pragma: no cover - the scanner still has it; harmless
        pass
    return dest


def replace_tree(source: Path, dest: Path) -> Path:
    """Same idea for a folder: retry the rename while something holds a file.

    No copy fallback here: a half-copied component would look installed without
    being usable, so it is better to fail and let the caller retry.
    """

    for delay in _REPLACE_DELAYS:
        try:
            source.replace(dest)
            return dest
        except PermissionError:
            time.sleep(delay)
    source.replace(dest)  # one last attempt, so the real error surfaces
    return dest


# -- archives --------------------------------------------------------------


def _is_within(root: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def extract_archive(
    archive: Path,
    target_dir: Path,
    *,
    keep: Callable[[str], bool] | None = None,
    on_progress: ProgressCallback | None = None,
    label: str | None = None,
) -> Path:
    """Extract a zip/tar archive, refusing entries that escape ``target_dir``.

    ``keep`` is asked about each member's file name, so a component can take the
    three programs it needs out of an archive of forty.
    """

    archive = Path(archive)
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    display = label or archive.name

    def wanted(name: str) -> bool:
        if not _is_within(target_dir, target_dir / name):
            raise RuntimeError(f"Refusing to extract entry outside target: {name}")
        return keep is None or keep(name.replace("\\", "/").rsplit("/", 1)[-1])

    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as bundle:
            names = [info for info in bundle.infolist() if not info.is_dir() and wanted(info.filename)]
            for index, info in enumerate(names, start=1):
                bundle.extract(info, target_dir)
                _emit_extract_progress(on_progress, display, index, len(names))
        return target_dir

    if tarfile.is_tarfile(archive):
        with tarfile.open(archive) as bundle:
            members = [member for member in bundle.getmembers() if not member.isdir() and wanted(member.name)]
            for index, member in enumerate(members, start=1):
                bundle.extract(member, target_dir, filter="data")
                _emit_extract_progress(on_progress, display, index, len(members))
        return target_dir

    raise RuntimeError(f"Unsupported archive format: {archive.name}")


def _emit_extract_progress(on_progress: ProgressCallback | None, label: str, index: int, total: int) -> None:
    if not on_progress or not total:
        return
    if index % 25 and index != total:
        return
    on_progress(
        Progress(
            label=label,
            downloaded=index,
            total=total,
            percent=int(index * 100 / total),
            detail=f"Extracting {index}/{total} files",
        )
    )


def flatten_single_root(directory: Path) -> Path:
    """Collapse ``dir/only-child/*`` into ``dir/*`` (archives love a wrapper folder)."""

    directory = Path(directory)
    entries = [item for item in directory.iterdir() if item.name != "__MACOSX"]
    if len(entries) != 1 or not entries[0].is_dir():
        return directory

    inner = entries[0]
    for item in list(inner.iterdir()):
        shutil.move(str(item), str(directory / item.name))
    inner.rmdir()
    return directory


def find_first(root: Path, names: Iterable[str]) -> Path | None:
    """Locate the first file matching any of ``names`` anywhere under ``root``."""

    for name in names:
        matches = sorted(Path(root).rglob(name))
        if matches:
            return matches[0]
    return None
