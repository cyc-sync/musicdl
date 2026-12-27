"""Run with PYTHONPATH=. .venv/bin/python tests/layout_check.py on a Mac."""
from contextlib import closing
from pathlib import Path
import os
import subprocess
import tempfile
import shutil
from musicdl_tool.library_db import LibraryIndex

root = Path(__file__).resolve().parents[1]
source = root / "native_app/Sources/MusicDLNative"
tmp = Path(tempfile.mkdtemp(prefix="musicdl-ui-"))
(tmp / ".fixture").touch()
(tmp / ".venv").symlink_to(root / ".venv", target_is_directory=True)
shutil.copytree(root / "musicdl_tool", tmp / "musicdl_tool", ignore=shutil.ignore_patterns("__pycache__"))
music = tmp / "fixture"
music.mkdir()
with closing(LibraryIndex(music, tmp / "data/library.db")) as db:
    for i in range(12):
        file = f"{i:02}.flac"
        db._conn.execute("""INSERT INTO tracks (file,title,artist,album,ext,sample_rate,bits_per_sample,
                         duration,size_bytes,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                         (file, f"本地测试曲目 {i+1:02}", "示例歌手", "示例专辑", ".flac",
                          96000 if i % 2 else 44100, 24 if i % 2 else 16, 183+i, 20000000, i))
    db._conn.commit()
exe = tmp / "render"
subprocess.run(["swiftc", "-parse-as-library", "-module-cache-path", str(root / "native_app/.build/check-cache"),
                *(str(p) for p in source.rglob("*.swift") if p.name != "MusicDLNativeApp.swift"),
                str(root / "tests/LayoutCheck.swift"), "-lsqlite3", "-o", str(exe)], check=True)
env = dict(os.environ, MUSICDL_PROJECT_ROOT=str(tmp), MUSICDL_MUSIC_DIR=str(music))
print(tmp, flush=True)
subprocess.run([exe], env=env, cwd=tmp, check=True, timeout=40)
