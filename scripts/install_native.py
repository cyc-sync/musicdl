"""Install a first standalone copy without replacing an existing app or user data."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile

from scripts.package_native import ROOT, verify


def migrate(source: Path, target: Path):
    if target.is_symlink() or target.parent.is_symlink():
        raise ValueError("数据目录不能是符号链接")
    if target.exists() or not source.is_dir():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as work:
        staged = Path(work) / "data"
        staged.mkdir(mode=0o700)
        for item in source.rglob("*"):
            rel = item.relative_to(source)
            if rel.parts[0] in {"pymusicdl_cache", "cover-cache", "server.log"}:
                continue
            if item.is_symlink():
                raise ValueError("源数据中存在符号链接，已停止迁移")
            if not item.is_file() or item.name.endswith(("-shm", "-wal", "-journal", ".tmp", ".DS_Store")):
                continue
            dest = staged / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if item.suffix in {".db", ".sqlite", ".sqlite3"}:
                with closing(sqlite3.connect(item.as_uri() + "?mode=ro", uri=True)) as old, \
                        closing(sqlite3.connect(dest)) as new:
                    old.backup(new)
                    if new.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                        raise ValueError("数据库校验失败")
                    if item.name == "library.db":
                        query = "SELECT COUNT(*) FROM tracks"
                        if old.execute(query).fetchone() != new.execute(query).fetchone():
                            raise ValueError("曲库记录数不一致")
            else:
                shutil.copy2(item, dest)
                if item.suffix == ".json":
                    json.loads(dest.read_bytes())
                    if item.read_bytes() != dest.read_bytes():
                        raise ValueError("数据复制不完整")
        if target.exists() or target.is_symlink():
            raise FileExistsError(target)
        staged.rename(target)
    return True


def install():
    app = Path("/Applications/MusicDL.app")
    support = Path.home() / "Library/Application Support/MusicDL"
    if app.exists() or app.is_symlink():
        raise FileExistsError("应用已存在，请退出后在访达中手动替换应用包")
    with tempfile.TemporaryDirectory(dir=app.parent, prefix=".MusicDL-") as work:
        staged = Path(work) / app.name
        subprocess.run(["/usr/bin/ditto", ROOT / "dist" / app.name, staged], check=True)
        verify(staged)
        if subprocess.run(["/usr/bin/pgrep", "-x", "MusicDLNative"], stdout=subprocess.DEVNULL).returncode != 1:
            raise RuntimeError("请先退出 MusicDL 再迁移数据")
        copied = migrate(ROOT / "data", support / "data")
        if app.exists() or app.is_symlink():
            raise FileExistsError(app)
        staged.rename(app)
    print("已复制并校验旧数据" if copied else "保留现有用户目录")
    print(f"已安装至 {app}")


if __name__ == "__main__":
    install()
