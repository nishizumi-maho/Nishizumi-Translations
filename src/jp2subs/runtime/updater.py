"""Check GitHub for newer releases and install them without leaving the app.

The installer is not code-signed, so nothing about the file itself proves where
it came from. The updater makes up for that by failing closed: an installer is
only offered from this project's own release, only runs when its SHA-256 matches
the one GitHub recorded for it, and is checked again right before it starts.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import urllib.parse
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from .. import __version__
from . import store
from .download import (
    CancelCheck,
    DownloadError,
    ProgressCallback,
    download_file,
    fetch_bytes,
    fetch_json,
    sha256_of,
)

REPO = "nishizumi-maho/Nishizumi-Translations"
RELEASES_API = f"https://api.github.com/repos/{REPO}/releases"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"

_VERSION_RE = re.compile(r"^\s*v?(\d+)\.(\d+)\.(\d+)(?:[-.]?([0-9A-Za-z.\-]+))?\s*$")
_SHA256_RE = re.compile(r"\b[0-9a-f]{64}\b")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class ReleaseInfo:
    """A published release, reduced to what the update dialog needs."""

    version: str
    tag: str
    name: str
    notes: str
    html_url: str
    published_at: str = ""
    prerelease: bool = False
    asset_name: str = ""
    asset_url: str = ""
    asset_size: int = 0
    #: Hash GitHub computed when the asset was uploaded.
    asset_sha256: str = ""
    #: Address of the ``.sha256`` file published next to it, for older releases.
    checksum_url: str = ""

    @property
    def has_installer(self) -> bool:
        return bool(self.asset_url)


def current_version() -> str:
    return __version__


def parse_version(text: str) -> tuple[int, int, int, str] | None:
    """Split ``v2.1.0`` / ``2.1.0-rc1`` into comparable parts."""

    match = _VERSION_RE.match(text or "")
    if not match:
        return None
    major, minor, patch, suffix = match.groups()
    return int(major), int(minor), int(patch), (suffix or "")


def _suffix_key(suffix: str) -> list[tuple[int, int | str]]:
    """Orders ``rc10`` after ``rc2``, which plain text comparison does not."""

    return [
        (0, int(part)) if part.isdigit() else (1, part.lower())
        for part in re.findall(r"\d+|[A-Za-z]+", suffix)
    ]


def is_newer(candidate: str, baseline: str) -> bool:
    """True when ``candidate`` is a strictly newer version than ``baseline``.

    A release with no pre-release suffix beats one that has it, so ``2.1.0``
    is newer than ``2.1.0-rc1``.
    """

    left = parse_version(candidate)
    right = parse_version(baseline)
    if left is None or right is None:
        return False
    if left[:3] != right[:3]:
        return left[:3] > right[:3]
    if left[3] == right[3]:
        return False
    if not left[3]:
        return True
    if not right[3]:
        return False
    return _suffix_key(left[3]) > _suffix_key(right[3])


def _pick_asset(assets: list[dict]) -> tuple[str, str, int]:
    """Choose the best downloadable artifact for the running platform."""

    def score(name: str) -> int:
        lowered = name.lower()
        if sys.platform.startswith("win"):
            if lowered.endswith(".exe") and "setup" in lowered:
                return 100
            if lowered.endswith(".exe"):
                return 90
            if "win" in lowered and lowered.endswith(".zip"):
                return 60
        elif sys.platform == "darwin":
            if lowered.endswith(".dmg"):
                return 100
            if "macos" in lowered and lowered.endswith(".zip"):
                return 80
        else:
            if lowered.endswith(".appimage"):
                return 100
            if "linux" in lowered and lowered.endswith((".tar.gz", ".zip")):
                return 80
        return 0

    best: tuple[int, str, str, int] = (0, "", "", 0)
    for asset in assets:
        name = str(asset.get("name", ""))
        if name.lower().endswith((".sha256", ".txt", ".asc", ".json")):
            continue
        value = score(name)
        if value > best[0]:
            best = (value, name, str(asset.get("browser_download_url", "")), int(asset.get("size") or 0))
    return best[1], best[2], best[3]


def _to_release(payload: dict) -> ReleaseInfo:
    tag = str(payload.get("tag_name", ""))
    assets = [asset for asset in payload.get("assets") or [] if isinstance(asset, dict)]
    name, url, size = _pick_asset(assets)
    by_name = {str(asset.get("name", "")): asset for asset in assets}
    digest = str((by_name.get(name) or {}).get("digest") or "")
    checksum = by_name.get(f"{name}.sha256") or {}
    return ReleaseInfo(
        version=tag.lstrip("vV"),
        tag=tag,
        name=str(payload.get("name") or tag),
        notes=str(payload.get("body") or ""),
        html_url=str(payload.get("html_url") or RELEASES_PAGE),
        published_at=str(payload.get("published_at") or ""),
        prerelease=bool(payload.get("prerelease")),
        asset_name=name,
        asset_url=url,
        asset_size=size,
        asset_sha256=digest.removeprefix("sha256:") if digest.startswith("sha256:") else "",
        checksum_url=str(checksum.get("browser_download_url") or ""),
    )


def latest_release(*, include_prerelease: bool = False) -> ReleaseInfo | None:
    """Newest published release, ignoring drafts."""

    payloads = fetch_json(f"{RELEASES_API}?per_page=20")
    if isinstance(payloads, dict):  # pragma: no cover - defensive
        payloads = [payloads]

    best: ReleaseInfo | None = None
    for payload in payloads:
        if payload.get("draft"):
            continue
        if payload.get("prerelease") and not include_prerelease:
            continue
        release = _to_release(payload)
        # Other products have been released from this repository under their own
        # tag prefix; only plain version tags are this app.
        if not parse_version(release.tag):
            continue
        if best is None or is_newer(release.version, best.version):
            best = release
    return best


def check_for_updates(*, include_prerelease: bool = False) -> ReleaseInfo | None:
    """The latest release when it is newer than what is running, else ``None``."""

    release = latest_release(include_prerelease=include_prerelease)
    if release and is_newer(release.version, current_version()):
        return release
    return None


def _is_own_asset(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    return (
        parts.scheme == "https"
        and parts.hostname == "github.com"
        and parts.path.startswith(f"/{REPO}/releases/download/")
    )


def _expected_hash(release: ReleaseInfo) -> str:
    """SHA-256 the installer must have. Without one, nothing gets installed."""

    if _SHA256_RE.fullmatch(release.asset_sha256.lower()):
        return release.asset_sha256.lower()
    if release.checksum_url and _is_own_asset(release.checksum_url):
        text = fetch_bytes(release.checksum_url).decode("ascii", "replace").lower()
        found = _SHA256_RE.search(text)
        if found:
            return found.group(0)
    raise DownloadError(
        "This release does not publish a checksum for its installer, so the app will not run it. "
        "You can download it yourself from the release page."
    )


def download_update(
    release: ReleaseInfo,
    *,
    on_progress: ProgressCallback | None = None,
    is_cancelled: CancelCheck | None = None,
) -> Path:
    """Fetch the release installer, verified, and return its path."""

    if not release.has_installer:
        raise RuntimeError("This release has no downloadable installer for your platform.")
    if not _is_own_asset(release.asset_url) or not _SAFE_NAME_RE.fullmatch(release.asset_name):
        raise DownloadError("The update points outside this project's releases, so it was not downloaded.")
    expected = _expected_hash(release)
    store.ensure_dirs()
    folder = store.cache_dir() / "updates"
    target = folder / release.tag / release.asset_name
    _forget_old_updates(folder, keep=release.tag)
    if not (target.exists() and sha256_of(target) == expected):
        download_file(
            release.asset_url,
            target,
            label=release.asset_name,
            on_progress=on_progress,
            is_cancelled=is_cancelled,
            expected_size=release.asset_size,
            sha256=expected,
        )
    _verified[target.resolve()] = expected
    return target


#: Installers this process downloaded and checked, with the hash they had.
_verified: dict[Path, str] = {}


def _forget_old_updates(folder: Path, *, keep: str) -> None:
    if folder.is_dir():
        for item in folder.iterdir():
            if item.name != keep:
                with suppress(OSError):  # the next update tries again
                    store.remove_path(item)


def launch_installer(path: Path) -> None:
    """Start the downloaded installer and leave it to take over.

    The caller is expected to quit straight after so the installer can replace
    files that are currently in use.
    """

    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Installer not found: {path}")
    expected = _verified.get(path.resolve())
    if expected is None or sha256_of(path) != expected:
        raise DownloadError("The installer changed after it was downloaded, so it was not started.")

    if sys.platform.startswith("win"):
        if path.suffix.lower() == ".exe":
            os.startfile(str(path))
            return
        os.startfile(str(path.parent))
        return

    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen([opener, str(path)])
