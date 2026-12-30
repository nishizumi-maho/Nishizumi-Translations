"""Shared fixtures. Every test gets a profile of its own and no way onto the internet."""
from __future__ import annotations

import os
import shutil
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from jp2subs import config, hardware, keystore  # noqa: E402
from jp2subs.runtime import catalog, download, store  # noqa: E402
from jp2subs.runtime.manager import manager as shared_manager  # noqa: E402

RADEON = hardware.Gpu("AMD Radeon RX 6900 XT", "amd", 16 * hardware.GiB)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path_factory):
    """No real settings, keys, models, graphics card or network."""

    home = tmp_path_factory.mktemp("profile")
    monkeypatch.setenv("APPDATA", str(home / "config"))
    monkeypatch.setenv(store.ENV_DATA_DIR, str(home / "components"))
    for name in keystore.ENVIRONMENT.values():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "_notices", [])
    monkeypatch.setattr(config, "_told", set())
    monkeypatch.setattr(hardware, "gpus", lambda: ())
    real_open = download._open

    def offline(request, timeout):
        assert download.is_local(request.full_url), f"a test tried to reach {request.full_url}"
        return real_open(request, timeout)

    monkeypatch.setattr(download, "_open", offline)
    shared_manager.refresh()
    yield home
    shared_manager.refresh()


@pytest.fixture
def sandbox(isolated):
    """The folder components are installed into."""

    folder = isolated / "components"
    folder.mkdir()
    return folder


@pytest.fixture
def manager(sandbox):
    return shared_manager


@pytest.fixture
def make_link():
    """Give a folder a second name, the way people do to keep models on another disk."""

    def make(link: Path, real: Path) -> None:
        link.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform.startswith("win"):
            import _winapi

            _winapi.CreateJunction(str(real), str(link))
        else:
            link.symlink_to(real, target_is_directory=True)

    return make


@pytest.fixture
def windows(monkeypatch):
    """Offer what is offered on 64-bit Windows, wherever the tests run."""

    monkeypatch.setattr(catalog, "is_windows", lambda: True)
    monkeypatch.setattr(catalog, "is_x64", lambda: True)


@pytest.fixture
def radeon(monkeypatch, windows):
    monkeypatch.setattr(hardware, "gpus", lambda: (RADEON,))
    return RADEON


@pytest.fixture
def small_catalog(monkeypatch):
    """The real catalog with downloads of a few bytes, so copies can be faked."""

    def shrink(items):
        return tuple(replace(i, files=tuple(replace(f, size=16, sha256="") for f in i.files)) for i in items)

    for name in ("_GGML_MODELS", "_CT2_MODELS", "_TRANSLATION_MODELS"):
        monkeypatch.setattr(catalog, name, shrink(getattr(catalog, name)))


@pytest.fixture
def install(manager, small_catalog):
    """Put a component on disk without downloading it. Returns its folder."""

    def place(key: str, *, size: int = 16) -> Path:
        item = catalog.component(key)
        assert item is not None, key
        folder = manager.install_path(item)
        folder.mkdir(parents=True, exist_ok=True)
        if item.kind is catalog.ComponentKind.ENGINE:
            for name in ("whisper-cli.exe", "whisper-vad-speech-segments.exe", "whisper.dll", "llama-server.exe"):
                (folder / name).write_bytes(b"0")
            for name in ("ggml.dll", "ggml-base.dll", "ggml-silero-v6.2.0.bin"):
                (folder / name).write_bytes(b"0")
        elif key == "tool:ffmpeg":
            suffix = ".exe" if sys.platform.startswith("win") else ""
            (folder / "bin").mkdir(exist_ok=True)
            for name in ("ffmpeg", "ffprobe"):
                (folder / "bin" / f"{name}{suffix}").write_bytes(b"0")
        else:
            for entry in item.files:
                (folder / entry.name).write_bytes(b"0" * size)
            if item.engine == catalog.CT2:
                (folder / "config.json").write_text("{}", encoding="utf-8")
                (folder / "model.bin").write_bytes(b"0" * size)
        manager.refresh()
        return folder

    return place


class Server:
    """A web server on this machine whose answers a test decides."""

    def __init__(self):
        #: Path to ``handler(request) -> None``; the request is the HTTP handler itself.
        self.routes = {}
        #: Method, path, headers and body of everything that was asked.
        self.requests: list[tuple[str, str, dict, bytes]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                owner.requests.append((self.command, self.path, dict(self.headers), body))
                self.body = body
                owner.routes[self.path.split("?")[0]](self)

            do_GET = do_POST = do_HEAD = _serve

            def reply(self, status: int, body: bytes = b"", **headers: str) -> None:
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                for name, value in headers.items():
                    self.send_header(name.replace("_", "-"), value)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def server():
    running = Server()
    yield running
    running.close()


@pytest.fixture
def real_ffmpeg(isolated):
    """A real FFmpeg, for the tests that are about what FFmpeg makes of our options."""

    found = os.environ.get("JP2SUBS_TEST_FFMPEG") or shutil.which("ffmpeg")
    if not found:
        pytest.skip("FFmpeg is not installed")
    config.save_config(config.AppConfig(ffmpeg_path=found))
    return found
