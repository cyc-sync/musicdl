"""Tests for custom download directory routing, recursive library scanning, and album downloads."""

from __future__ import annotations

import io
import json
import time
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import patch

try:
    import pytest
except ImportError:
    import contextlib
    import types

    @contextlib.contextmanager
    def _raises(exc_type):
        try:
            yield
        except exc_type:
            return
        raise AssertionError(f"Expected {exc_type.__name__} to be raised")

    pytest = types.SimpleNamespace(raises=_raises)  # type: ignore[assignment]

from musicdl_tool import playlist_import, tags, web
from musicdl_tool.download_queue import DownloadQueueManager


class _DummyResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict[str, Any]:
        return self._payload


class _DummyHttpxClient:
    def __init__(self, responses: list[_DummyResponse]) -> None:
        self._responses = list(responses)

    def __enter__(self) -> "_DummyHttpxClient":
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def get(self, url: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> _DummyResponse:
        return self._responses.pop(0)


def _dispatch_raw(
    handler_cls: type[Any],
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, bytes]:
    raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
    h = handler_cls.__new__(handler_cls)
    h.client_address = ("127.0.0.1", 54321)
    h.path = path
    h.command = method
    h.request_version = "HTTP/1.1"
    h.requestline = f"{method} {path} HTTP/1.1"
    hdrs = Message()
    hdrs["Content-Length"] = str(len(raw_body))
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    h.headers = hdrs
    h.rfile = io.BytesIO(raw_body)
    h.wfile = io.BytesIO()
    h._headers_buffer = []

    if method == "GET":
        h.do_GET()
    else:
        h.do_POST()

    raw_resp = h.wfile.getvalue()
    head, _, payload = raw_resp.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("latin1")
    status = int(status_line.split(" ", 2)[1])
    return status, payload


def _dispatch_json(
    handler_cls: type[Any],
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    status, payload = _dispatch_raw(handler_cls, method, path, body=body)
    return status, json.loads(payload.decode("utf-8")) if payload else {}


def test_resolve_target_dir_modes_and_security(tmp_path: Path) -> None:
    music_dir = tmp_path / "音乐"
    (music_dir / "单曲").mkdir(parents=True)
    (music_dir / "专辑").mkdir(parents=True)
    external_dir = tmp_path / "外部下载"
    external_dir.mkdir()

    mgr = DownloadQueueManager(music_dir=music_dir, db_path=tmp_path / "dl.db")
    try:
        # Empty defaults to 单曲/ when it exists
        assert mgr.resolve_target_dir("").resolve() == (music_dir / "单曲").resolve()

        # Relative album path resolves under music_dir
        album_dir = mgr.resolve_target_dir("专辑/陈奕迅 - DUO")
        assert album_dir.resolve() == (music_dir / "专辑" / "陈奕迅 - DUO").resolve()

        # Custom absolute path resolves directly
        assert mgr.resolve_target_dir(str(external_dir)).resolve() == external_dir.resolve()

        # Rejects path traversal
        with pytest.raises(ValueError):
            mgr.resolve_target_dir("../escape")

        # Rejects unmounted /Volumes/<disk> path
        with pytest.raises(RuntimeError):
            mgr.resolve_target_dir("/Volumes/__NON_EXISTENT_TF_CARD_999__/音乐")
    finally:
        mgr.shutdown()


def test_resolve_target_dir_fallback_without_singles(tmp_path: Path) -> None:
    music_dir = tmp_path / "音乐"
    music_dir.mkdir()
    mgr = DownloadQueueManager(music_dir=music_dir, db_path=tmp_path / "dl.db")
    try:
        assert mgr.resolve_target_dir("").resolve() == music_dir.resolve()
    finally:
        mgr.shutdown()


def test_parse_search_and_fetch_netease_album() -> None:
    assert playlist_import.parse_album_url("https://music.163.com/#/album?id=34567") == ("netease", "34567")
    assert playlist_import.parse_album_url("987654") == ("netease", "987654")
    assert playlist_import.parse_album_url("not-a-valid-album") is None
    with pytest.raises(ValueError):
        playlist_import.fetch_online_album("not-a-valid-album")

    search_payload = {
        "result": {
            "albums": [
                {
                    "id": 34567,
                    "name": "DUO",
                    "artist": {"name": "陈奕迅"},
                    "size": 2,
                    "publishTime": 1277942400000,
                    "picUrl": "https://img.example/duo.jpg",
                }
            ]
        }
    }
    with patch("musicdl_tool.playlist_import.httpx.Client", return_value=_DummyHttpxClient([_DummyResponse(search_payload)])):
        albums = playlist_import.search_netease_albums("陈奕迅 DUO", limit=5)
    assert len(albums) == 1
    assert albums[0]["id"] == "34567"
    assert albums[0]["artist"] == "陈奕迅"
    assert albums[0]["year"] == "2010"

    album_payload = {
        "code": 200,
        "album": {
            "id": 34567,
            "name": "DUO",
            "artist": {"name": "陈奕迅"},
            "publishTime": 1277942400000,
            "picUrl": "https://img.example/duo.jpg",
        },
        "songs": [
            {"id": 101, "name": "今天等我来", "ar": [{"name": "陈奕迅"}], "no": 1, "dt": 240000},
            {"id": 102, "name": "好歌献给你", "ar": [{"name": "陈奕迅"}], "no": 2, "dt": 215000},
        ],
    }
    with patch("musicdl_tool.playlist_import.httpx.Client", return_value=_DummyHttpxClient([_DummyResponse(album_payload)])):
        detail = playlist_import.fetch_online_album("https://music.163.com/#/album?id=34567")
    assert detail["name"] == "DUO"
    assert detail["artist"] == "陈奕迅"
    assert detail["track_count"] == 2
    assert detail["tracks"][0]["title"] == "今天等我来"
    assert detail["tracks"][0]["track_number"] == 1


def test_scan_library_recursive_posix_paths(tmp_path: Path) -> None:
    music_dir = tmp_path / "音乐"
    (music_dir / "单曲").mkdir(parents=True)
    (music_dir / "专辑" / "陈奕迅 - DUO" / "CD1").mkdir(parents=True)
    (music_dir / "检测报告").mkdir(parents=True)

    f1 = music_dir / "单曲" / "陈奕迅 - 十年.flac"
    f2 = music_dir / "专辑" / "陈奕迅 - DUO" / "CD1" / "01 - 今天等我来.flac"
    f_skip = music_dir / "检测报告" / "ignored.flac"
    f_hidden = music_dir / "单曲" / "._陈奕迅 - 十年.flac"
    for p in (f1, f2, f_skip, f_hidden):
        p.write_bytes(b"fake-audio")

    def _fake_read_tags(path: Path) -> dict[str, Any]:
        return {
            "file": path.name,
            "ext": path.suffix.lower(),
            "title": path.stem,
            "artist": "陈奕迅",
            "album": "DUO",
            "tracknumber": "1",
            "discnumber": "1",
        }

    with patch("musicdl_tool.tags.read_tags", side_effect=_fake_read_tags):
        manifest = tags.scan_library(music_dir, tmp_path / "manifest.json")

    files = sorted(t["file"] for t in manifest["tracks"])
    assert files == [
        "专辑/陈奕迅 - DUO/CD1/01 - 今天等我来.flac",
        "单曲/陈奕迅 - 十年.flac",
    ]


def test_web_endpoints_dirs_download_and_album(tmp_path: Path) -> None:
    music_dir = tmp_path / "音乐"
    (music_dir / "单曲").mkdir(parents=True)
    (music_dir / "专辑" / "陈奕迅 - DUO").mkdir(parents=True)
    ext_dir = tmp_path / "外置临时目录"
    ext_dir.mkdir()

    state = web._WebAppState(
        music_dir=music_dir,
        manifest_path=tmp_path / "tags_manifest.json",
        download_db_path=tmp_path / "downloads.db",
        library_db_path=tmp_path / "library.db",
        analytics_db_path=tmp_path / "analytics.db",
        playlists_path=tmp_path / "playlists.json",
        enable_media_controller=False,
    )
    pl_music = state.playlists.create_playlist("音乐", tracks=[])
    pl_duo = state.playlists.create_playlist("陈奕迅 - DUO", tracks=[])
    handler_cls = web._make_handler(state)

    try:
        # 1. GET /api/download/dirs
        status, data = _dispatch_json(handler_cls, "GET", "/api/download/dirs")
        assert status == 200
        assert data["default_target_dir"] == "单曲"
        assert data["existing_albums"] == ["陈奕迅 - DUO"]

        # 2. POST /api/fs/pick-folder with pick_only=True
        with patch("musicdl_tool.web._pick_folder_macos", return_value=str(music_dir / "专辑" / "陈奕迅 - DUO")):
            status, pick = _dispatch_json(handler_cls, "POST", "/api/fs/pick-folder", {"pick_only": True, "prompt": "测试"})
        assert status == 200
        assert pick["cancelled"] is False
        assert pick["relative_path"] == "专辑/陈奕迅 - DUO"

        # 3. POST /api/download with save_mode="album"
        cid = web._cache_put(
            {
                "engine": "pymusicdl",
                "song": {"name": "今天等我来", "artist": "陈奕迅", "album": "DUO", "source": "netease", "ext": ".flac"},
            }
        )

        def _fake_downloader(engine: str, song: dict[str, Any], dest_dir: Path, filename: str, progress_cb: Any = None) -> Path:
            dest_dir.mkdir(parents=True, exist_ok=True)
            out = dest_dir / f"{filename}.flac"
            out.write_bytes(b"fake-flac-data")
            return out

        state.downloads._downloader_fn = _fake_downloader

        with patch("musicdl_tool.web.postprocess_track", return_value={"summary": "ok"}), \
             patch("musicdl_tool.web._upsert_manifest_track", return_value={}):
            status, dl = _dispatch_json(handler_cls, "POST", "/api/download", {"candidate_id": cid, "save_mode": "album"})
            assert status == 200
            jid = dl["job_id"]
            assert dl["job"]["target_dir"] == "专辑/陈奕迅 - DUO"

            deadline = time.time() + 5.0
            final_job: dict[str, Any] = {}
            while time.time() < deadline:
                _, final_job = _dispatch_json(handler_cls, "GET", f"/api/download/status?job_id={jid}")
                if final_job.get("stage") in ("done", "error", "cancelled"):
                    break
                time.sleep(0.05)

            assert final_job["stage"] == "done"
            assert final_job["file"] == "专辑/陈奕迅 - DUO/陈奕迅 - 今天等我来.flac"
            assert (music_dir / "专辑" / "陈奕迅 - DUO" / "陈奕迅 - 今天等我来.flac").exists()

            # Verify playlist auto-routing: went to "陈奕迅 - DUO", NOT "音乐"
            duo_tracks = state.playlists.get_playlist(pl_duo["id"])["tracks"]
            music_tracks = state.playlists.get_playlist(pl_music["id"])["tracks"]
            assert "专辑/陈奕迅 - DUO/陈奕迅 - 今天等我来.flac" in duo_tracks
            assert "专辑/陈奕迅 - DUO/陈奕迅 - 今天等我来.flac" not in music_tracks

            # 4. POST /api/download to custom external directory
            cid2 = web._cache_put(
                {
                    "engine": "pymusicdl",
                    "song": {"name": "浮夸", "artist": "陈奕迅", "album": "U87", "source": "netease", "ext": ".flac"},
                }
            )
            status, dl2 = _dispatch_json(
                handler_cls,
                "POST",
                "/api/download",
                {"candidate_id": cid2, "save_mode": "custom", "target_dir": str(ext_dir)},
            )
            assert status == 200
            jid2 = dl2["job_id"]
            deadline = time.time() + 5.0
            final_job2: dict[str, Any] = {}
            while time.time() < deadline:
                _, final_job2 = _dispatch_json(handler_cls, "GET", f"/api/download/status?job_id={jid2}")
                if final_job2.get("stage") in ("done", "error", "cancelled"):
                    break
                time.sleep(0.05)
            assert final_job2["stage"] == "done"
            assert (ext_dir / "陈奕迅 - 浮夸.flac").exists()
            assert final_job2["file"] == str((ext_dir / "陈奕迅 - 浮夸.flac").resolve())

        # 5. POST /api/album/search, /api/album/fetch, /api/album/download
        mock_album = {
            "source": "netease",
            "id": "34567",
            "name": "U87",
            "artist": "陈奕迅",
            "year": "2005",
            "cover": "",
            "track_count": 2,
            "tracks": [
                {"title": "烂", "artist": "陈奕迅", "album": "U87", "track_number": 1, "duration": 220.0},
                {"title": "阿牛", "artist": "陈奕迅", "album": "U87", "track_number": 2, "duration": 200.0},
            ],
        }
        with patch(
            "musicdl_tool.web.search_netease_albums",
            return_value=[{"id": "34567", "name": "U87", "artist": "陈奕迅", "track_count": 2, "year": "2005", "cover": ""}],
        ):
            status, sres = _dispatch_json(handler_cls, "POST", "/api/album/search", {"query": "陈奕迅 U87"})
            assert status == 200
            assert sres["count"] == 1

        with patch("musicdl_tool.web.fetch_online_album", return_value=mock_album):
            status, fres = _dispatch_json(handler_cls, "POST", "/api/album/fetch", {"url_or_id": "34567"})
            assert status == 200
            assert fres["default_target_dir"] == "专辑/陈奕迅 - U87"
            assert len(fres["diff"]["missing"]) == 2

        def _fake_search(self: Any, query: str, sources: Any = None) -> list[dict[str, Any]]:
            return [{"name": query, "artist": "陈奕迅", "album": "U87", "source": "netease", "ext": ".flac", "quality_tier": 3}]

        with patch("musicdl_tool.pymusicdl_client.PyMusicDLClient.search", _fake_search), \
             patch("musicdl_tool.web.postprocess_track", return_value={"summary": "ok"}), \
             patch("musicdl_tool.web._upsert_manifest_track", return_value={}):
            status, ares = _dispatch_json(
                handler_cls,
                "POST",
                "/api/album/download",
                {
                    "album_name": "U87",
                    "album_artist": "陈奕迅",
                    "tracks": mock_album["tracks"],
                    "target_dir": "专辑/陈奕迅 - U87",
                    "only_missing": True,
                    "create_playlist": True,
                },
            )
            assert status == 200
            assert ares["queued_total"] == 2
            assert ares["playlist"]["name"] == "陈奕迅 - U87"

            deadline = time.time() + 6.0
            f_a = music_dir / "专辑" / "陈奕迅 - U87" / "01 - 烂.flac"
            f_b = music_dir / "专辑" / "陈奕迅 - U87" / "02 - 阿牛.flac"
            while time.time() < deadline and not (f_a.exists() and f_b.exists()):
                time.sleep(0.05)
            assert f_a.exists() and f_b.exists()

        # 6. GET / serves updated HTML with new UI hooks
        status, html_bytes = _dispatch_raw(handler_cls, "GET", "/")
        html = html_bytes.decode("utf-8")
        assert status == 200
        assert "searchModeTabs" in html
        assert "albumSearchPanel" in html
        assert "btnPickDlDir" in html
    finally:
        state.shutdown()


def test_album_playlist_order_multidisc_and_failure_visibility(tmp_path: Path) -> None:
    music_dir = tmp_path / "音乐"
    (music_dir / "单曲").mkdir(parents=True)
    (music_dir / "专辑").mkdir(parents=True)

    # Pre-existing local track for track #2 ("天下无双 (Live)") inside 单曲/
    existing_single = music_dir / "单曲" / "张学友 - 天下无双 (Live).flac"
    existing_single.write_bytes(b"fake-local-single")

    state = web._WebAppState(
        music_dir=music_dir,
        manifest_path=tmp_path / "tags_manifest.json",
        download_db_path=tmp_path / "downloads.db",
        library_db_path=tmp_path / "library.db",
        analytics_db_path=tmp_path / "analytics.db",
        playlists_path=tmp_path / "playlists.json",
        enable_media_controller=False,
    )
    handler_cls = web._make_handler(state)

    try:
        # Simulate 2-CD concert album where CD2 track_number resets to 1
        concert_tracks = [
            {"title": "First Of May (live)", "artist": "张学友", "album": "活出生命Live演唱会", "track_number": 1, "duration": 200.0},
            {"title": "天下无双 (Live)", "artist": "张学友", "album": "活出生命Live演唱会", "track_number": 2, "duration": 240.0},
            {"title": "但愿人长久 (live)", "artist": "张学友", "album": "活出生命Live演唱会", "track_number": 1, "duration": 230.0},
            {"title": "无音源测试曲", "artist": "张学友", "album": "活出生命Live演唱会", "track_number": 2, "duration": 210.0},
        ]

        # Seed library index with the existing local track
        def _fake_read_tags(path: Path) -> dict[str, Any]:
            if "天下无双" in path.name:
                return {"file": path.name, "ext": ".flac", "title": "天下无双 (Live)", "artist": "张学友", "album": "活出生命Live演唱会", "duration": 240.0}
            return {"file": path.name, "ext": ".flac", "title": path.stem, "artist": "张学友", "album": "活出生命Live演唱会", "duration": 200.0}

        with patch("musicdl_tool.library_db.read_tags", side_effect=_fake_read_tags), \
             patch("musicdl_tool.web.read_tags", side_effect=_fake_read_tags):
            state.library.sync(force_full=True)

            # Force out-of-order download completion: track #3 finishes BEFORE track #1
            def _out_of_order_downloader(engine: str, song: dict[str, Any], dest_dir: Path, filename: str, progress_cb: Any = None) -> Path:
                if filename.startswith("01 -"):
                    time.sleep(0.25)
                dest_dir.mkdir(parents=True, exist_ok=True)
                out = dest_dir / f"{filename}.flac"
                out.write_bytes(b"fake-flac")
                return out

            state.downloads._downloader_fn = _out_of_order_downloader

            def _fake_search(self: Any, query: str, sources: Any = None) -> list[dict[str, Any]]:
                if "无音源测试曲" in query:
                    return [{"name": "无音源测试曲", "artist": "张学友", "download_url": "", "ext": ".flac", "quality_tier": 3}]
                # Only return match when (live) is stripped for track 3 to test fallback query
                if "但愿人长久" in query and "live" in query.lower():
                    return []
                return [
                    {"name": query, "artist": "张学友", "album": "活出生命Live演唱会", "source": "kuwo", "download_url": "mock-preview-stream", "preview_only": True, "ext": ".mp3", "quality_tier": 1},
                    {"name": query, "artist": "张学友", "album": "活出生命Live演唱会", "source": "netease", "download_url": "mock-full-stream", "preview_only": False, "ext": ".flac", "quality_tier": 3},
                ]

            with patch("musicdl_tool.pymusicdl_client.PyMusicDLClient.search", _fake_search), \
                 patch("musicdl_tool.web.postprocess_track", return_value={"summary": "ok"}), \
                 patch("musicdl_tool.web._upsert_manifest_track", return_value={}):
                status, res = _dispatch_json(
                    handler_cls,
                    "POST",
                    "/api/album/download",
                    {
                        "album_name": "活出生命Live演唱会",
                        "album_artist": "张学友",
                        "tracks": concert_tracks,
                        "target_dir": "专辑/张学友 - 活出生命Live演唱会",
                        "only_missing": True,
                        "create_playlist": True,
                    },
                )
                assert status == 200
                assert res["queued_total"] == 3
                assert res["skipped_existing"] == 1
                pl_id = res["playlist"]["id"]

                # Wait until 2 downloadable tracks finish and 1 unmatchable track records error
                deadline = time.time() + 6.0
                while time.time() < deadline:
                    jobs = state.downloads.list_jobs(limit=20)
                    done_cnt = sum(1 for j in jobs if j["stage"] == "done")
                    err_cnt = sum(1 for j in jobs if j["stage"] == "error")
                    if done_cnt == 2 and err_cnt == 1:
                        break
                    time.sleep(0.05)

                jobs = state.downloads.list_jobs(limit=20)
                assert sum(1 for j in jobs if j["stage"] == "done") == 2
                err_jobs = [j for j in jobs if j["stage"] == "error"]
                assert len(err_jobs) == 1
                assert err_jobs[0]["filename"] == "04 - 无音源测试曲"

                # Multi-disc numbering: CD2 #1 saved as 03 - 但愿人长久 (live).flac, NOT colliding with 01!
                assert (music_dir / "专辑" / "张学友 - 活出生命Live演唱会" / "01 - First Of May (live).flac").exists()
                assert (music_dir / "专辑" / "张学友 - 活出生命Live演唱会" / "03 - 但愿人长久 (live).flac").exists()

                # Playlist order MUST strictly match album tracklist: [01 downloaded, 02 existing single, 03 downloaded]
                pl = state.playlists.get_playlist(pl_id)
                assert pl["tracks"] == [
                    "专辑/张学友 - 活出生命Live演唱会/01 - First Of May (live).flac",
                    "单曲/张学友 - 天下无双 (Live).flac",
                    "专辑/张学友 - 活出生命Live演唱会/03 - 但愿人长久 (live).flac",
                ]
    finally:
        state.shutdown()


def test_download_queue_dedup_by_filename_and_target_dir(tmp_path: Path) -> None:
    music_dir = tmp_path / "音乐"
    (music_dir / "专辑").mkdir(parents=True)
    gate = [True]

    def _slow_dl(engine: str, song: dict[str, Any], dest_dir: Path, filename: str, progress_cb: Any = None) -> Path:
        while gate[0]:
            time.sleep(0.02)
        dest_dir.mkdir(parents=True, exist_ok=True)
        out = dest_dir / f"{filename}.flac"
        out.write_bytes(b"ok")
        return out

    mgr = DownloadQueueManager(music_dir=music_dir, db_path=tmp_path / "dl.db", downloader_fn=_slow_dl)
    try:
        j1 = mgr.enqueue("alb_aaa", "pymusicdl", {"name": "Song"}, "01 - Song", target_dir="专辑/Test")
        j2 = mgr.enqueue("alb_bbb", "pymusicdl", {"name": "Song"}, "01 - Song", target_dir="专辑/Test")
        assert j1["job_id"] == j2["job_id"]
    finally:
        gate[0] = False
        mgr.shutdown()


def test_album_candidate_prefers_exact_album_and_strict_local_match(tmp_path: Path) -> None:
    from musicdl_tool.library_db import LibraryIndex
    from musicdl_tool.pymusicdl_client import PyMusicDLClient

    queries_seen: list[str] = []

    class _MockClient(PyMusicDLClient):
        def search(self, query: str, sources: list[str] | None = None) -> list[dict[str, Any]]:
            queries_seen.append(query)
            if "活出生命Live演唱会" in query:
                return [
                    {
                        "id": "right_live",
                        "source": "kuwo",
                        "name": "天黑黑 (Live)",
                        "artist": "张学友",
                        "album": "活出生命Live演唱会 (Live)",
                        "duration": 250.0,
                        "ext": ".flac",
                        "size_mb": 26.0,
                        "quality_tier": 3,
                        "preview_only": False,
                        "download_url": "mock-right-live",
                    }
                ]
            # Primary query only returns a different concert (larger file size!) + a different song on the right album
            return [
                {
                    "id": "wrong_concert",
                    "source": "kuwo",
                    "name": "天黑黑 (Live)",
                    "artist": "张学友",
                    "album": "学友光年世界巡回演唱会’07-香港站",
                    "duration": 256.7,
                    "ext": ".flac",
                    "size_mb": 34.0,
                    "quality_tier": 3,
                    "preview_only": False,
                    "download_url": "mock-wrong-concert",
                },
                {
                    "id": "wrong_song_right_album",
                    "source": "kuwo",
                    "name": "听海 (Live)",
                    "artist": "张学友",
                    "album": "活出生命Live演唱会 (Live)",
                    "duration": 287.0,
                    "ext": ".flac",
                    "size_mb": 35.0,
                    "quality_tier": 3,
                    "preview_only": False,
                    "download_url": "mock-wrong-song",
                },
            ]

    client = _MockClient()
    best = web._pick_best_album_candidate(
        client,
        title="天黑黑 (live)",
        artist="张学友",
        expected_duration=250.0,
        sources=None,
        expected_album="活出生命Live演唱会",
    )
    assert best is not None
    assert best["id"] == "right_live"
    assert any("活出生命Live演唱会" in q for q in queries_seen)

    # Strict local matching must NOT match a different concert/studio version as already existing
    music_dir = tmp_path / "音乐"
    (music_dir / "单曲").mkdir(parents=True)
    f_wrong = music_dir / "单曲" / "张学友 - 天黑黑 (07香港).flac"
    f_right = music_dir / "单曲" / "张学友 - 天下无双 (Live).flac"
    f_wrong.write_bytes(b"a")
    f_right.write_bytes(b"b")

    lib = LibraryIndex(music_dir=music_dir, db_path=tmp_path / "lib.db")
    try:
        def _fake_tags(path: Path) -> dict[str, Any]:
            if "天黑黑" in path.name:
                return {"file": path.name, "ext": ".flac", "title": "天黑黑 (Live)", "artist": "张学友", "album": "学友光年世界巡回演唱会’07-香港站", "duration": 256.7}
            return {"file": path.name, "ext": ".flac", "title": "天下无双 (Live)", "artist": "张学友", "album": "活出生命Live演唱会 (Live)", "duration": 227.1}

        with patch("musicdl_tool.library_db.read_tags", side_effect=_fake_tags):
            lib.sync(force_full=True)

        diff = playlist_import.match_playlist_against_library(
            [
                {"title": "天黑黑 (live)", "artist": "张学友", "album": "活出生命Live演唱会", "track_number": 4},
                {"title": "天下无双 (live)", "artist": "张学友", "album": "活出生命Live演唱会", "track_number": 8},
            ],
            lib,
            strict_album=True,
        )
        assert diff["items"][0]["status"] == "missing"
        assert diff["items"][1]["status"] == "local"
        assert diff["items"][1]["local_file"] == "单曲/张学友 - 天下无双 (Live).flac"

        # Verify has_stale_paths detects deleted file
        assert lib.has_stale_paths() is False
        f_wrong.unlink()
        assert lib.has_stale_paths() is True
    finally:
        lib.close()


def test_postprocess_force_cover_and_album_aware_enrichment(tmp_path: Path) -> None:
    from musicdl_tool import postprocess

    track_path = tmp_path / "01 - 天黑黑 (Live).flac"
    track_path.write_bytes(b"fake-audio")

    written_tags: dict[str, str] = {}
    embedded_covers: list[bytes] = []

    def _fake_read_tags(_p: Path) -> dict[str, Any]:
        return {
            "title": "天黑黑 (Live)",
            "artist": "张学友",
            "album": "旧精选集",
            "albumartist": "Various Artists",
            "date": "2007",
            "tracknumber": "1",
            "has_cover": True,
        }

    def _fake_write_tags(_p: Path, updates: dict[str, str]) -> None:
        written_tags.update(updates)

    def _fake_embed_cover(_p: Path, img_bytes: bytes) -> None:
        embedded_covers.append(img_bytes)

    with (
        patch.object(postprocess, "read_replaygain_db", return_value=-5.0),
        patch.object(postprocess, "read_tags", side_effect=_fake_read_tags),
        patch.object(postprocess, "write_tags", side_effect=_fake_write_tags),
        patch.object(postprocess, "embed_cover", side_effect=_fake_embed_cover),
        patch.object(postprocess, "search_netease") as mock_netease,
    ):
        res = postprocess.postprocess_track(
            track_path,
            library=None,
            fetch_lyrics=False,
            enrich_missing=True,
            check_quality=False,
            cover_bytes=b"\xff\xd8\xffalbum-cover",
            force_cover=True,
            album_override="活出生命Live演唱会",
            albumartist_override="张学友",
            date_override="2004",
        )

    assert res["cover_embedded"] is True
    assert embedded_covers == [b"\xff\xd8\xffalbum-cover"]
    assert written_tags == {
        "album": "活出生命Live演唱会",
        "albumartist": "张学友",
        "date": "2004",
    }
    assert mock_netease.call_count == 0

    # Standalone enrichment without cover_bytes should include album in query and prefer matching album
    captured_queries: list[str] = []
    embedded_covers.clear()

    def _fake_read_tags_no_cover(_p: Path) -> dict[str, Any]:
        return {
            "title": "天黑黑 (Live)",
            "artist": "张学友",
            "album": "活出生命Live演唱会",
            "has_cover": False,
        }

    def _fake_search_netease(query: str, limit: int = 5, client: Any = None) -> list[dict[str, Any]]:
        captured_queries.append(query)
        return [
            {
                "title": "天黑黑 (Live)",
                "artist": "张学友",
                "album": "学友光年世界巡回演唱会",
                "cover_url": "mock-cover-wrong",
            },
            {
                "title": "天黑黑 (Live)",
                "artist": "张学友",
                "album": "活出生命Live演唱会",
                "cover_url": "mock-cover-right",
            },
        ]

    downloaded_urls: list[str] = []

    def _fake_download_cover(url: str, _client: Any) -> bytes:
        downloaded_urls.append(url)
        return b"\xff\xd8\xffright-cover"

    with (
        patch.object(postprocess, "read_replaygain_db", return_value=-5.0),
        patch.object(postprocess, "read_tags", side_effect=_fake_read_tags_no_cover),
        patch.object(postprocess, "write_tags", side_effect=_fake_write_tags),
        patch.object(postprocess, "embed_cover", side_effect=_fake_embed_cover),
        patch.object(postprocess, "search_netease", side_effect=_fake_search_netease),
        patch.object(postprocess, "download_cover", side_effect=_fake_download_cover),
    ):
        res2 = postprocess.postprocess_track(
            track_path,
            library=None,
            fetch_lyrics=False,
            enrich_missing=True,
            check_quality=False,
        )

    assert res2["cover_embedded"] is True
    assert captured_queries and "活出生命Live演唱会" in captured_queries[0]
    assert downloaded_urls == ["mock-cover-right"]
    assert embedded_covers == [b"\xff\xd8\xffright-cover"]


def test_album_download_unifies_cover_for_new_and_existing_tracks(tmp_path: Path) -> None:
    from musicdl_tool import postprocess

    music_dir = tmp_path / "音乐"
    alb_dir = music_dir / "专辑" / "张学友 - 活出生命Live演唱会"
    singles_dir = music_dir / "单曲"
    alb_dir.mkdir(parents=True)
    singles_dir.mkdir(parents=True)

    existing_track = alb_dir / "01 - 忘记你我做不到.flac"
    existing_track.write_bytes(b"existing-audio")
    single_track = singles_dir / "张学友 - 吻别.flac"
    single_track.write_bytes(b"single-audio")

    state = web._WebAppState(
        music_dir=music_dir,
        manifest_path=tmp_path / "tags_manifest.json",
        download_db_path=tmp_path / "downloads.db",
        library_db_path=tmp_path / "library.db",
        analytics_db_path=tmp_path / "analytics.db",
        playlists_path=tmp_path / "playlists.json",
        enable_media_controller=False,
    )
    handler_cls = web._make_handler(state)

    embedded_by_file: dict[str, bytes] = {}
    written_by_file: dict[str, dict[str, str]] = {}
    download_calls: list[str] = []

    def _fake_download_cover(url: str, _client: Any) -> bytes:
        download_calls.append(url)
        return b"\xff\xd8\xffunified-album-cover"

    def _fake_read_tags(p: Path) -> dict[str, Any]:
        return {"title": p.stem, "artist": "张学友", "album": "杂项合集", "has_cover": True}

    def _fake_write_tags(p: Path, updates: dict[str, str]) -> None:
        written_by_file.setdefault(p.name, {}).update(updates)

    def _fake_embed_cover(p: Path, img_bytes: bytes) -> None:
        embedded_by_file[p.name] = img_bytes

    try:
        with (
            patch.object(web, "download_cover", side_effect=_fake_download_cover),
            patch.object(postprocess, "read_replaygain_db", return_value=-5.0),
            patch.object(postprocess, "read_tags", side_effect=_fake_read_tags),
            patch.object(postprocess, "write_tags", side_effect=_fake_write_tags),
            patch.object(postprocess, "embed_cover", side_effect=_fake_embed_cover),
            patch.object(postprocess, "get_lyrics", return_value={"lyrics": ""}),
            patch.object(web, "_upsert_manifest_track", return_value=None),
        ):
            status, payload = _dispatch_json(
                handler_cls,
                "POST",
                "/api/album/download",
                body={
                    "album_name": "活出生命Live演唱会",
                    "album_artist": "张学友",
                    "album_cover": "mock-live2004-cover",
                    "album_year": "2004",
                    "tracks": [
                        {"title": "忘记你我做不到", "artist": "张学友", "album": "活出生命Live演唱会"},
                    ],
                    "target_dir": "专辑/张学友 - 活出生命Live演唱会",
                    "only_missing": True,
                    "create_playlist": False,
                },
            )
            assert status == 200 and payload["ok"] is True

            deadline = time.time() + 3.0
            while existing_track.name not in embedded_by_file and time.time() < deadline:
                time.sleep(0.02)

            assert embedded_by_file.get(existing_track.name) == b"\xff\xd8\xffunified-album-cover"
            assert written_by_file.get(existing_track.name, {}).get("album") == "活出生命Live演唱会"
            assert written_by_file.get(existing_track.name, {}).get("albumartist") == "张学友"
            assert written_by_file.get(existing_track.name, {}).get("date") == "2004"
            assert single_track.name not in embedded_by_file

            # Simulate a newly downloaded track completing in the same album folder
            new_track = alb_dir / "02 - 天黑黑 (Live).flac"
            new_track.write_bytes(b"new-audio")
            state._on_download_complete(new_track, play_after=False)

            assert embedded_by_file.get(new_track.name) == b"\xff\xd8\xffunified-album-cover"
            assert written_by_file.get(new_track.name, {}).get("album") == "活出生命Live演唱会"
            # Album cover should be fetched once and reused from cache
            assert download_calls == ["mock-live2004-cover"]
    finally:
        state.shutdown()


def test_api_cover_uses_no_cache_header(tmp_path: Path) -> None:
    music_dir = tmp_path / "音乐"
    (music_dir / "单曲").mkdir(parents=True)
    track = music_dir / "单曲" / "test.flac"
    track.write_bytes(b"fake-audio")

    state = web._WebAppState(
        music_dir=music_dir,
        manifest_path=tmp_path / "tags_manifest.json",
        download_db_path=tmp_path / "downloads.db",
        library_db_path=tmp_path / "library.db",
        analytics_db_path=tmp_path / "analytics.db",
        playlists_path=tmp_path / "playlists.json",
        enable_media_controller=False,
    )
    handler_cls = web._make_handler(state)
    try:
        with patch.object(web, "extract_cover", return_value=(b"\xff\xd8\xffimg", "image/jpeg")):
            h = handler_cls.__new__(handler_cls)
            h.client_address = ("127.0.0.1", 54321)
            h.path = "/api/cover?file=%E5%8D%95%E6%9B%B2/test.flac"
            h.command = "GET"
            h.request_version = "HTTP/1.1"
            h.requestline = f"GET {h.path} HTTP/1.1"
            h.headers = Message()
            h.rfile = io.BytesIO(b"")
            h.wfile = io.BytesIO()
            h._headers_buffer = []
            h.do_GET()

        raw_resp = h.wfile.getvalue()
        head, _, payload = raw_resp.partition(b"\r\n\r\n")
        head_text = head.decode("latin1")
        assert "200" in head_text.splitlines()[0]
        assert "Cache-Control: no-cache" in head_text
        assert payload == b"\xff\xd8\xffimg"
    finally:
        state.shutdown()


import tempfile as _tempfile
import unittest as _unittest


class TestAlbumAndDirsUnittest(_unittest.TestCase):
    def test_resolve_target_dir_modes_and_security(self) -> None:
        with _tempfile.TemporaryDirectory() as td:
            test_resolve_target_dir_modes_and_security(Path(td))

    def test_resolve_target_dir_fallback_without_singles(self) -> None:
        with _tempfile.TemporaryDirectory() as td:
            test_resolve_target_dir_fallback_without_singles(Path(td))

    def test_parse_search_and_fetch_netease_album(self) -> None:
        test_parse_search_and_fetch_netease_album()

    def test_scan_library_recursive_posix_paths(self) -> None:
        with _tempfile.TemporaryDirectory() as td:
            test_scan_library_recursive_posix_paths(Path(td))

    def test_web_endpoints_dirs_download_and_album(self) -> None:
        with _tempfile.TemporaryDirectory() as td:
            test_web_endpoints_dirs_download_and_album(Path(td))

    def test_album_playlist_order_multidisc_and_failure_visibility(self) -> None:
        with _tempfile.TemporaryDirectory() as td:
            test_album_playlist_order_multidisc_and_failure_visibility(Path(td))

    def test_download_queue_dedup_by_filename_and_target_dir(self) -> None:
        with _tempfile.TemporaryDirectory() as td:
            test_download_queue_dedup_by_filename_and_target_dir(Path(td))

    def test_album_candidate_prefers_exact_album_and_strict_local_match(self) -> None:
        with _tempfile.TemporaryDirectory() as td:
            test_album_candidate_prefers_exact_album_and_strict_local_match(Path(td))

    def test_postprocess_force_cover_and_album_aware_enrichment(self) -> None:
        with _tempfile.TemporaryDirectory() as td:
            test_postprocess_force_cover_and_album_aware_enrichment(Path(td))

    def test_album_download_unifies_cover_for_new_and_existing_tracks(self) -> None:
        with _tempfile.TemporaryDirectory() as td:
            test_album_download_unifies_cover_for_new_and_existing_tracks(Path(td))

    def test_api_cover_uses_no_cache_header(self) -> None:
        with _tempfile.TemporaryDirectory() as td:
            test_api_cover_uses_no_cache_header(Path(td))
