"""Updates: found reliably, and never run unless they are what was published."""
import hashlib
import sys
from dataclasses import replace

import pytest

from jp2subs import __version__
from jp2subs.runtime import updater
from jp2subs.runtime.download import DownloadError

INSTALLER = b"MZ pretend installer"
BASE = "https://github.com/nishizumi-maho/Nishizumi-Translations/releases/download/v9.0.0"


def test_versions_are_parsed():
    assert updater.parse_version("v2.1.0") == (2, 1, 0, "")
    assert updater.parse_version("2.1.0-rc1") == (2, 1, 0, "rc1")
    assert updater.parse_version("lyricloom-v1.0.0") is None
    assert updater.parse_version("") is None


@pytest.mark.parametrize(
    ("candidate", "baseline", "expected"),
    [
        ("2.1.0", "2.0.0", True),
        ("2.0.0", "2.1.0", False),
        ("2.1.0", "2.1.0", False),
        ("2.10.0", "2.9.0", True),
        ("3.0.0", "2.99.99", True),
        # A final release beats its own pre-releases, and vice versa.
        ("2.1.0", "2.1.0-rc1", True),
        ("2.1.0-rc1", "2.1.0", False),
        ("2.1.0-rc10", "2.1.0-rc9", True),
        ("garbage", "2.0.0", False),
    ],
)
def test_is_newer(candidate, baseline, expected):
    assert updater.is_newer(candidate, baseline) is expected


def _payload(tag="v9.0.0", **fields):
    name = f"Nishizumi-Translations-Setup-{tag[1:]}.exe"
    return {
        "tag_name": tag,
        "body": "notes",
        "html_url": "https://github.com/x/y",
        "assets": [
            {"name": "source.zip", "browser_download_url": "u1", "size": 1},
            {
                "name": name,
                "browser_download_url": f"{BASE}/{name}",
                "size": len(INSTALLER),
                "digest": f"sha256:{hashlib.sha256(INSTALLER).hexdigest()}",
            },
            {"name": f"{name}.sha256", "browser_download_url": f"{BASE}/{name}.sha256", "size": 90},
        ],
        **fields,
    }


@pytest.fixture
def release(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    return updater._to_release(_payload())


def test_a_release_names_its_installer(release):
    assert release.version == "9.0.0"
    assert release.asset_name.endswith("Setup-9.0.0.exe")
    assert release.asset_sha256 == hashlib.sha256(INSTALLER).hexdigest()
    assert release.has_installer


def test_drafts_and_previews_and_other_products_are_skipped(monkeypatch):
    payloads = [
        {"tag_name": "v9.9.0", "draft": True},
        {"tag_name": "v9.5.0-rc1", "prerelease": True},
        {"tag_name": "lyricloom-v99.0.0"},
        {"tag_name": "v9.2.0"},
        {"tag_name": "v9.1.0"},
    ]
    monkeypatch.setattr(updater, "fetch_json", lambda _url: payloads)

    assert updater.check_for_updates().tag == "v9.2.0"
    assert updater.check_for_updates(include_prerelease=True).tag == "v9.5.0-rc1"
    monkeypatch.setattr(updater, "fetch_json", lambda _url: [{"tag_name": f"v{__version__}"}])
    assert updater.check_for_updates() is None


@pytest.fixture
def delivered(monkeypatch):
    """Let the download succeed with whatever bytes a test puts in here."""

    content = {"data": INSTALLER}

    def fake_download(url, target, *, sha256="", **_):
        target.parent.mkdir(parents=True, exist_ok=True)
        if hashlib.sha256(content["data"]).hexdigest() != sha256:
            raise DownloadError("did not match its published checksum")
        target.write_bytes(content["data"])
        return target

    monkeypatch.setattr(updater, "download_file", fake_download)
    return content


@pytest.fixture
def started(monkeypatch):
    opened = []
    monkeypatch.setattr(updater.os, "startfile", opened.append, raising=False)
    return opened


def test_a_verified_installer_is_started(release, delivered, started):
    path = updater.download_update(release)
    updater.launch_installer(path)

    assert started == [str(path)]


def test_a_changed_installer_is_neither_kept_nor_started(release, delivered, started):
    delivered["data"] = b"MZ something else"
    with pytest.raises(DownloadError, match="checksum"):
        updater.download_update(release)

    delivered["data"] = INSTALLER
    path = updater.download_update(release)
    path.write_bytes(b"MZ swapped after the download")
    with pytest.raises(DownloadError, match="changed after it was downloaded"):
        updater.launch_installer(path)
    assert started == []


def test_the_checksum_file_serves_older_releases(release, delivered, monkeypatch):
    digest = hashlib.sha256(INSTALLER).hexdigest()
    monkeypatch.setattr(updater, "fetch_bytes", lambda url: f"{digest} *Setup.exe\n".encode())

    assert updater.download_update(replace(release, asset_sha256="")).exists()


def test_without_a_checksum_nothing_is_installed(release, delivered):
    with pytest.raises(DownloadError, match="does not publish a checksum"):
        updater.download_update(replace(release, asset_sha256="", checksum_url=""))


@pytest.mark.parametrize(
    "fields",
    [
        {"asset_url": "https://evil.example/Setup.exe"},
        {"asset_url": "https://github.com/someone-else/repo/releases/download/v9/Setup.exe"},
        {"asset_name": "..\\..\\Startup\\run.exe"},
    ],
)
def test_only_this_projects_releases_are_used(release, delivered, fields):
    with pytest.raises(DownloadError, match="outside this project"):
        updater.download_update(replace(release, **fields))


def test_a_release_without_an_installer_says_so():
    with pytest.raises(RuntimeError, match="no downloadable installer"):
        updater.download_update(updater.ReleaseInfo("9.0.0", "v9.0.0", "", "", ""))


def test_a_file_nobody_verified_is_not_started(tmp_path, started):
    with pytest.raises(FileNotFoundError):
        updater.launch_installer(tmp_path / "nope.exe")
    stray = tmp_path / "Setup.exe"
    stray.write_bytes(INSTALLER)
    with pytest.raises(DownloadError):
        updater.launch_installer(stray)
    assert started == []
