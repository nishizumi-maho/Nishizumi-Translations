"""Downloads: complete, correct, resumable, and only from where they should be."""
import hashlib
import tarfile
import zipfile

import pytest

from jp2subs.runtime import download

DATA = bytes(range(256)) * 400
DIGEST = hashlib.sha256(DATA).hexdigest()


@pytest.fixture(autouse=True)
def impatient(monkeypatch):
    monkeypatch.setattr(download, "_RETRY_DELAYS", (0, 0, 0))


def _ranged(request):
    """Serve DATA the way a file host does, honouring Range."""

    asked = request.headers.get("Range")
    if not asked:
        request.reply(200, DATA)
        return
    start = int(asked.removeprefix("bytes=").rstrip("-"))
    request.reply(206, DATA[start:], Content_Range=f"bytes {start}-{len(DATA) - 1}/{len(DATA)}")


# -- transfers -------------------------------------------------------------


def test_a_download_is_checked_and_put_in_place(server, tmp_path):
    server.routes["/file"] = _ranged
    ticks = []
    target = download.download_file(
        f"{server.url}/file", tmp_path / "a.bin", expected_size=len(DATA), sha256=DIGEST, on_progress=ticks.append
    )

    assert target.read_bytes() == DATA
    assert ticks[-1].percent == 100
    assert not (tmp_path / "a.bin.part").exists()


def test_an_interrupted_download_continues(server, tmp_path):
    server.routes["/file"] = _ranged
    (tmp_path / "a.bin.part").write_bytes(DATA[:50_000])

    download.download_file(f"{server.url}/file", tmp_path / "a.bin", expected_size=len(DATA), sha256=DIGEST)

    assert (tmp_path / "a.bin").read_bytes() == DATA
    assert server.requests[0][2]["Range"] == "bytes=50000-"


def test_a_server_without_resume_starts_over(server, tmp_path):
    server.routes["/file"] = lambda request: request.reply(200, DATA)
    (tmp_path / "a.bin.part").write_bytes(b"wrong beginning")

    download.download_file(f"{server.url}/file", tmp_path / "a.bin", expected_size=len(DATA), sha256=DIGEST)

    assert (tmp_path / "a.bin").read_bytes() == DATA


def test_a_connection_that_drops_is_not_a_finished_file(server, tmp_path):
    # Version 2 took whatever had arrived for the complete file.
    calls = []

    def flaky(request):
        calls.append(1)
        if len(calls) == 1:
            request.send_response(200)
            request.send_header("Content-Length", str(len(DATA)))
            request.end_headers()
            request.wfile.write(DATA[:30_000])
            request.wfile.flush()
            request.connection.close()
            return
        _ranged(request)

    server.routes["/file"] = flaky
    download.download_file(f"{server.url}/file", tmp_path / "a.bin", expected_size=len(DATA), sha256=DIGEST)

    assert (tmp_path / "a.bin").read_bytes() == DATA
    assert len(calls) == 2


@pytest.mark.parametrize(("options", "message"), [({"sha256": "0" * 64}, "checksum"), ({"expected_size": 5}, "wrong size")])
def test_a_wrong_file_is_deleted(server, tmp_path, options, message):
    server.routes["/file"] = _ranged

    with pytest.raises(download.DownloadError, match=message):
        download.download_file(f"{server.url}/file", tmp_path / "a.bin", **options)
    assert list(tmp_path.iterdir()) == []


def test_server_trouble_is_retried_and_a_missing_file_is_not(server, tmp_path):
    answers = [500, 503]

    def recovering(request):
        if answers:
            request.reply(answers.pop(0))
        else:
            _ranged(request)

    server.routes["/busy"] = recovering
    server.routes["/gone"] = lambda request: request.reply(404)
    download.download_file(f"{server.url}/busy", tmp_path / "a.bin")
    assert (tmp_path / "a.bin").read_bytes() == DATA

    with pytest.raises(Exception, match="404"):
        download.download_file(f"{server.url}/gone", tmp_path / "b.bin")
    assert sum(1 for request in server.requests if request[1] == "/gone") == 1


def test_cancelling_keeps_what_has_arrived(server, tmp_path, monkeypatch):
    server.routes["/file"] = _ranged
    monkeypatch.setattr(download, "CHUNK_SIZE", 1000)
    asked = []

    def cancel_later():
        asked.append(1)
        return len(asked) > 20

    with pytest.raises(download.DownloadCancelled):
        download.download_file(f"{server.url}/file", tmp_path / "a.bin", is_cancelled=cancel_later)
    assert 0 < (tmp_path / "a.bin.part").stat().st_size < len(DATA)


# -- addresses -------------------------------------------------------------


@pytest.mark.parametrize("url", ["http://example.com/a", "ftp://example.com/a", "file:///etc/passwd", "http://8.8.8.8/v1"])
def test_only_https_is_used_on_the_internet(url):
    with pytest.raises(download.DownloadError, match="not HTTPS"):
        download._check_url(url)


@pytest.mark.parametrize("url", ["https://example.com/a", "http://localhost:1234/v1", "http://192.168.0.12:11434/v1"])
def test_plain_http_is_fine_at_home(url):
    download._check_url(url)


def test_a_redirect_cannot_lead_somewhere_unsafe(server, tmp_path):
    server.routes["/file"] = lambda request: request.reply(302, Location="http://example.com/file")
    server.routes["/lan"] = lambda request: request.reply(302, Location="http://192.168.0.1/admin")

    for path in ("/file", "/lan"):
        with pytest.raises(download.DownloadError, match="not HTTPS"):
            download.download_file(server.url + path, tmp_path / "a.bin")


def test_a_key_does_not_follow_a_redirect_to_another_host(server):
    seen = {}

    def elsewhere(request):
        seen.update(request.headers)
        request.reply(200, b"{}")

    server.routes["/there"] = elsewhere
    server.routes["/here"] = lambda request: request.reply(302, Location=server.url.replace("127.0.0.1", "localhost") + "/there")
    download.fetch_json(f"{server.url}/here", headers={"Authorization": "Bearer secret"})

    assert "Authorization" not in seen


def test_japanese_is_sent_as_it_is(server):
    server.routes["/v2"] = lambda request: request.reply(200, b'{"ok": true}')

    assert download.post_json(f"{server.url}/v2", {"text": "日本語"}) == {"ok": True}
    assert "日本語" in server.requests[0][3].decode("utf-8")


# -- archives --------------------------------------------------------------


def _zip(tmp_path, entries):
    archive = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        for name, content in entries.items():
            handle.writestr(name, content)
    return archive


def test_an_archive_unpacks_only_what_is_wanted(tmp_path):
    archive = _zip(tmp_path, {"bin/ffmpeg.exe": "binary", "doc/README": "text"})
    download.extract_archive(archive, tmp_path / "out", keep=lambda name: name.endswith(".exe"))

    assert (tmp_path / "out" / "bin" / "ffmpeg.exe").read_text() == "binary"
    assert not (tmp_path / "out" / "doc").exists()


def test_archives_cannot_write_outside_their_folder(tmp_path):
    evil_zip = _zip(tmp_path, {"../escaped.txt": "nope"})
    payload = tmp_path / "payload.txt"
    payload.write_text("nope", encoding="utf-8")
    evil_tar = tmp_path / "evil.tar"
    with tarfile.open(evil_tar, "w") as handle:
        handle.add(payload, arcname="../escaped.txt")

    for archive in (evil_zip, evil_tar):
        with pytest.raises(RuntimeError, match="outside target"):
            download.extract_archive(archive, tmp_path / "out")
    assert not (tmp_path / "escaped.txt").exists()


def test_an_unknown_archive_is_refused(tmp_path):
    blob = tmp_path / "file.bin"
    blob.write_bytes(b"not an archive")

    with pytest.raises(RuntimeError, match="Unsupported archive"):
        download.extract_archive(blob, tmp_path / "out")


def test_flatten_single_root(tmp_path):
    inner = tmp_path / "ffmpeg-8.1-win64" / "bin"
    inner.mkdir(parents=True)
    (inner / "ffmpeg.exe").write_text("x", encoding="utf-8")
    download.flatten_single_root(tmp_path)
    assert (tmp_path / "bin" / "ffmpeg.exe").exists()

    (tmp_path / "other").mkdir()
    download.flatten_single_root(tmp_path)
    assert (tmp_path / "bin").exists() and (tmp_path / "other").exists()


# -- putting files in place ------------------------------------------------


def test_a_file_held_by_a_scanner_is_waited_for(tmp_path, monkeypatch):
    source, target = tmp_path / "new", tmp_path / "old"
    source.write_text("new")
    target.write_text("old")
    monkeypatch.setattr(download, "_REPLACE_DELAYS", (0, 0, 0))
    failures = [PermissionError("in use"), PermissionError("in use")]
    real = type(source).replace

    def busy(self, other):
        if failures:
            raise failures.pop()
        return real(self, other)

    monkeypatch.setattr(type(source), "replace", busy)
    download.replace_atomically(source, target)

    assert target.read_text() == "new"
