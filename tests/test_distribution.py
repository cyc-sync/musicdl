import json
from pathlib import Path
import subprocess
import sys
import tomllib
import wave

import pytest

from musicdl_tool import cli
from scripts.package_native import publish


def test_installed_cli_and_metadata(tmp_path):
    executable = Path(sys.executable).parent / "musicdl-tool"
    help_text = subprocess.check_output([executable, "--help"], text=True, cwd=tmp_path)
    for command in ("desktop", "doctor", "check-lossless", "compare-audio", "health", "scan-tags"):
        assert command in help_text
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    lock = tomllib.loads(Path("uv.lock").read_text())
    locked = next(item for item in lock["package"] if item["name"] == project["name"])
    assert locked["version"] == project["version"]
    assert not {"pywebview", "sounddevice", "pyobjc-core"} & {item["name"] for item in lock["package"]}


def test_cli_local_audio(tmp_path, capsys):
    source = tmp_path / "silence.wav"
    with wave.open(str(source), "wb") as wav:
        wav.setparams((1, 2, 44100, 0, "NONE", ""))
        wav.writeframes(bytes(44100 * 2))
    assert cli.main(["check-lossless", str(source)]) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "unknown"
    report = tmp_path / "report.json"
    args = ["scan-tags", "--dir", str(tmp_path), "--output", str(report)]
    assert cli.main(args) == 0
    original = report.read_bytes()
    assert json.loads(original)["total_tracks"] == 1
    assert cli.main(args) == 1
    assert report.read_bytes() == original


def test_publish_backup_and_failed_swap(tmp_path):
    target = tmp_path / "MusicDL.app"
    exe = Path("Contents/MacOS/MusicDLNative")
    (target / exe).parent.mkdir(parents=True)
    (target / exe).write_text("before")
    with pytest.raises(FileNotFoundError):
        publish(tmp_path / "missing", target)
    assert (target / exe).read_text() == "before"
    staged = tmp_path / "staged"
    (staged / exe).parent.mkdir(parents=True)
    (staged / exe).write_text("after")
    backup = publish(staged, target)
    assert (target / exe).read_text() == "after"
    assert (backup / exe).read_text() == "before"


def test_refuse_unrelated_directory(tmp_path):
    existing = tmp_path / "MusicDL.app"
    existing.mkdir()
    with pytest.raises(ValueError):
        publish(tmp_path / "other", existing)
    assert existing.is_dir()


def test_migrate_live_wal_and_preserve_existing_data(tmp_path):
    import sqlite3
    from contextlib import closing
    from scripts.install_native import migrate

    source = tmp_path / "source"
    source.mkdir()
    target = tmp_path / "support/data"
    (source / "playlists.json").write_text("[]")
    with closing(sqlite3.connect(source / "library.db")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE tracks(name TEXT)")
        db.execute("INSERT INTO tracks VALUES ('sample')")
        db.commit()
        assert migrate(source, target)
    with closing(sqlite3.connect(target / "library.db")) as db:
        assert db.execute("SELECT name FROM tracks").fetchone() == ("sample",)
    (source / "playlists.json").write_text("[1]")
    assert not migrate(source, target)
    assert (target / "playlists.json").read_text() == "[]"


def test_migration_rejects_partial_data(tmp_path):
    from scripts.install_native import migrate

    source = tmp_path / "data"
    source.mkdir()
    (source / "playlists.json").write_text("{")
    target = tmp_path / "support/data"
    with pytest.raises(ValueError):
        migrate(source, target)
    assert not target.exists()
