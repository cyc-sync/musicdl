"""Focused regression tests for the slimmed Python on-demand bridge."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from musicdl_tool.library_db import LibraryIndex
from musicdl_tool.lossless_check import check_lossless
from musicdl_tool.playlists import PlaylistStore
from musicdl_tool.storage_utils import normalize_track_key


def test_normalize_track_key():
    assert normalize_track_key("单曲\\A - B.flac") == "单曲/A - B.flac"
    assert normalize_track_key("") == ""


def test_library_index_empty_status(tmp_path: Path):
    db = LibraryIndex(music_dir=tmp_path, db_path=tmp_path / "lib.db")
    try:
        st = db.get_status()
        assert st["total_tracks"] == 0
    finally:
        db.close()


def test_playlist_store_roundtrip(tmp_path: Path):
    store = PlaylistStore(music_dir=tmp_path, storage_path=tmp_path / "playlists.json")
    pl = store.create_playlist("测试歌单")
    assert pl["name"] == "测试歌单"
    listed = store.list_playlists()
    assert any(p["name"] == "测试歌单" for p in listed)


def test_native_bridge_cli_help():
    res = subprocess.run(
        [sys.executable, "-m", "musicdl_tool.native_bridge", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0
    for cmd in ("search", "download", "sync-library", "import-foobar", "decode-pcm"):
        assert cmd in res.stdout


def test_lossless_check_callable():
    assert callable(check_lossless)
