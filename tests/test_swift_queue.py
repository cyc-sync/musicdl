"""Exercise the real macOS queue and pipes using an isolated local fake worker."""
import base64
import json
import wave
from contextlib import closing
from musicdl_tool.library_db import LibraryIndex
import os
import struct
import shutil
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS native app")
def test_swift_queue(tmp_path):
    root = Path(__file__).resolve().parents[1]
    source = root / "native_app/Sources/MusicDLNative"
    exe = tmp_path / "queue-check"
    subprocess.run([
        "swiftc", "-parse-as-library", "-module-cache-path", str(root / "native_app/.build/check-cache"),
        *(str(p) for p in source.glob("*.swift") if p.name not in {"MusicDLNativeApp.swift", "Views.swift"}),
        str(root / "tests/QueueCheck.swift"), "-lsqlite3", "-o", str(exe),
    ], check=True, timeout=150)
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    package = tmp_path / "musicdl_tool"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "native_bridge.py").write_text("""
import sys, time, json
from pathlib import Path
sys.stderr.write("x" * 300000)
job = json.load(sys.stdin)
assert len(job["payload"]) == 300000
if job["id"] == 4 and not Path("failed").exists():
    Path("failed").touch()
    print(json.dumps(dict(ok=False, event="error", error="mock failure")))
    sys.exit(1)
print(json.dumps(dict(event="progress", percent=25)), flush=True)
for _ in range(500):
    if Path("release").exists():
        break
    time.sleep(0.02)
else:
    sys.exit(2)
print(json.dumps(dict(event="done", ok=True, path="test.wav")))
""")
    # Minimal FLAC picture block containing a one-pixel PNG, no audio.
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
    block = bytes(28) + struct.pack(">I", len(png)) + png
    (tmp_path / "cover.flac").write_bytes(b"fLaC" + bytes([134]) + len(block).to_bytes(3, "big") + block)
    data_dir = tmp_path / "data"
    for name in ["a.wav", "b.wav"]:
        with wave.open(str(tmp_path / name), "wb") as fp:
            fp.setparams((1, 2, 44100, 0, "NONE", ""))
            fp.writeframes(bytes(176400))
    with closing(LibraryIndex(tmp_path, data_dir / "library.db")) as db:
        for name in ["a.wav", "b.wav"]:
            db.upsert_track(tmp_path / name)
    (data_dir / "player_state.playback.json").write_text(json.dumps({
        "queue": ["missing.wav", "a.wav", "b.wav", "a.wav"], "queue_index": 3,
        "current_file": "a.wav", "position": 0.5, "play_mode": "sequence",
        "history": ["b.wav", "a.wav"],
    }))
    # Exercise the actual JSON bridge in a separate project with no access to the real index.
    health = tmp_path / "health-fixture"
    (health / "music").mkdir(parents=True)
    shutil.copytree(root / "musicdl_tool", health / "musicdl_tool", ignore=shutil.ignore_patterns("__pycache__"))
    (health / ".venv").symlink_to(Path(sys.prefix), target_is_directory=True)
    for name in ["a.wav", "b.wav"]:
        shutil.copy2(tmp_path / name, health / "music" / name)
    env = dict(os.environ, MUSICDL_PROJECT_ROOT=str(tmp_path), MUSICDL_MUSIC_DIR=str(tmp_path))
    subprocess.run([exe], env=env, cwd=tmp_path, check=True, timeout=25)
