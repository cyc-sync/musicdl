import io
import json
import os
import sys
import wave
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from musicdl_tool import library_db, native_bridge
from musicdl_tool.client import MusicDLClient
from musicdl_tool.library_db import LibraryIndex
from musicdl_tool.pymusicdl_client import PyMusicDLClient

SONG = {"name": "test", "ext": ".wav", "id": "1", "source": "mock",
        "download_url": "https://example.invalid/test?token=mock"}


@pytest.fixture
def silence():
    out = io.BytesIO()
    with wave.open(out, "wb") as fp:
        fp.setparams((1, 2, 44100, 0, "NONE", ""))
        fp.writeframes(bytes(160000))
    return out.getvalue()


@pytest.fixture
def network(monkeypatch):
    original = httpx.Client
    responses = []

    def client(**kwargs):
        assert kwargs["verify"] is True
        return original(transport=httpx.MockTransport(lambda req: responses.pop(0)(req)), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    return responses


def test_partial_scan_and_empty_scan(tmp_path, monkeypatch):
    album = tmp_path / "album"
    album.mkdir()
    for i in range(6):
        ((tmp_path if i == 0 else album) / f"{i}.flac").touch()
    scan = os.scandir

    def broken(path):
        if Path(path) == album:
            raise PermissionError("offline")
        return scan(path)

    with closing(LibraryIndex(tmp_path, tmp_path / "test.db")) as db:
        assert db.sync()["total_tracks"] == 6
        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", broken)
            assert db.sync()["skipped"] == "incomplete_scan"
            assert db.get_status()["total_tracks"] == 6
        for file in album.glob("*.flac"):
            file.unlink()
        assert db.sync()["removed"] == 5
        (tmp_path / "0.flac").unlink()
        assert db.sync()["skipped"] == "empty_scan_guard"
        assert db.get_status()["total_tracks"] == 1


def test_search_error(monkeypatch, capsys):
    def timeout(*args, **kwargs):
        raise TimeoutError("offline")
    monkeypatch.setattr(PyMusicDLClient, "search", timeout)
    assert native_bridge.main(["search", "test"]) == 1
    assert "offline" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("engine", [MusicDLClient, PyMusicDLClient])
def test_no_overwrite(tmp_path, network, silence, monkeypatch, engine):
    monkeypatch.setattr(MusicDLClient, "ensure_server", lambda self: None)
    existing = tmp_path / "test.wav"
    existing.write_bytes(b"original")
    network.append(lambda _: httpx.Response(200, content=silence))
    saved = engine().download(SONG, tmp_path)
    assert saved.name == "test (2).wav"
    assert saved.read_bytes() == silence
    assert existing.read_bytes() == b"original"


@pytest.mark.parametrize("mode", ["valid", "wrong", "restart", "expired"])
def test_resume(tmp_path, network, silence, mode):
    class Broken(httpx.SyncByteStream):
        def __iter__(self):
            yield silence[:65536]
            raise httpx.ReadTimeout("interrupted")

    network.append(lambda _: httpx.Response(200, stream=Broken(), headers={"etag": '"v1"'}))
    client = PyMusicDLClient()
    with pytest.raises(httpx.ReadTimeout):
        client.download(SONG, tmp_path)
    part = next(tmp_path.glob("*.part"))
    assert part.stat().st_size == 65536

    def resume(req):
        assert req.headers["if-range"] == '"v1"'
        assert req.headers["range"] == "bytes=65536-"
        assert req.url.query == b"token=mock"
        if mode == "restart":
            return httpx.Response(200, content=silence)
        if mode == "expired":
            return httpx.Response(416)
        start = 65536 if mode == "valid" else 0
        return httpx.Response(206, content=silence[65536:], headers={
            "content-range": f"bytes {start}-{len(silence)-1}/{len(silence)}"})

    network.append(resume)
    if mode == "expired":
        network.append(lambda req: httpx.Response(200 if "range" not in req.headers else 416, content=silence))
    if mode == "wrong":
        with pytest.raises(RuntimeError, match="续传"):
            client.download(SONG, tmp_path)
        assert part.stat().st_size == 65536
        network.append(lambda req: httpx.Response(200 if "range" not in req.headers else 416, content=silence))
        assert client.download(SONG, tmp_path).read_bytes() == silence
    else:
        assert client.download(SONG, tmp_path).read_bytes() == silence
        assert not part.exists()


def test_download_indexes_one_file(tmp_path, monkeypatch, capsys, network, silence):
    path = tmp_path / "test.db"
    monkeypatch.setattr(library_db, "DEFAULT_LIBRARY_DB_PATH", path)
    monkeypatch.setattr(LibraryIndex, "sync", lambda *_: pytest.fail("unexpected scan"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(SONG)))
    monkeypatch.setattr(native_bridge.signal, "signal", lambda *_: None)
    network.append(lambda _: httpx.Response(200, content=silence))
    assert native_bridge.main(["download", "--music-dir", str(tmp_path)]) == 0
    last = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert last["event"] == "done" and not last["warnings"]
    with closing(LibraryIndex(tmp_path, path)) as db:
        assert db.get_status()["total_tracks"] == 1


def test_scan_does_not_overwrite_concurrent_download(tmp_path, monkeypatch, silence):
    db_path = tmp_path / "db"
    song = tmp_path / "test.wav"
    song.write_bytes(silence)
    read = library_db.read_tags
    with closing(LibraryIndex(tmp_path, db_path)) as scanner, closing(LibraryIndex(tmp_path, db_path)) as writer:
        def concurrent(path):
            monkeypatch.setattr(library_db, "read_tags", read)
            writer.upsert_track(song, {"verdict": "likely_lossless"})
            return read(path)

        monkeypatch.setattr(library_db, "read_tags", concurrent)
        assert scanner.sync()["skipped"] == "concurrent_change"
        assert scanner.get_tracks_map([song.name])[song.name]["lossless_verdict"] == "likely_lossless"


def test_download_rejects_directory_escape(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(SONG)))
    assert native_bridge.main(["download", "--music-dir", str(tmp_path), "--dest-dir", str(tmp_path.parent)]) == 1
    assert "曲库内" in json.loads(capsys.readouterr().out)["error"]


def test_decoder_never_writes_errors_as_audio(tmp_path, silence):
    import subprocess
    path = tmp_path / "silence.wav"
    args = [sys.executable, "-m", "musicdl_tool.native_bridge", "decode-pcm", str(path), "--sample-rate", "44100"]
    failure = subprocess.run(args, capture_output=True, timeout=10)
    assert failure.returncode != 0 and failure.stderr and not failure.stdout
    path.write_bytes(silence)
    result = subprocess.run(args, capture_output=True, timeout=10, check=True)
    assert result.stdout == bytes(80000 * 8)
