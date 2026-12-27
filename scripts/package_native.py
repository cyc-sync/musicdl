"""Assemble and verify the local macOS application before switching versions."""
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from importlib import metadata
import sysconfig
import wave
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]


def publish(staged: Path, target: Path):
    if target.is_symlink() or (target.exists() and not (target / "Contents/MacOS/MusicDLNative").is_file()):
        raise ValueError(f"目标不是预期的应用包，已停止 · {target}")
    backup = None
    if target.exists():
        backup = target.parent / "backups" / datetime.now().strftime("%Y%m%d-%H%M%S-%f") / target.name
        backup.parent.mkdir(parents=True, exist_ok=False)
        target.rename(backup)
    try:
        staged.rename(target)
    except BaseException:
        if backup:
            backup.rename(target)
        raise
    return backup


def bundle_runtime(resources: Path):
    if sys.version_info[:2] != (3, 12) or sys.base_prefix == sys.prefix:
        raise RuntimeError("请使用 uv 管理的 Python 3.12 项目环境构建")
    runtime = resources / "Runtime"
    python = runtime / "bin/python3"
    python.parent.mkdir(parents=True)
    shutil.copy2(Path(sys.base_prefix) / "bin/python3.12", python)
    stdlib = runtime / "lib/python3.12"
    shutil.copytree(sysconfig.get_path("stdlib"), stdlib, ignore=shutil.ignore_patterns(
        "__pycache__", "*.pyc", "site-packages", "ensurepip", "idlelib", "tkinter",
        "_tkinter*", "turtledemo", "test", "tests", ".DS_Store"))
    # uv records the build machine's absolute prefix in CPython's configuration.
    for config in stdlib.glob("_sysconfigdata_*.py"):
        source = config.read_text().replace(str(Path(sys.base_prefix).resolve()), "@RUNTIME@")
        config.write_text(source + """
import sys
for key, value in build_time_vars.items():
    if isinstance(value, str):
        build_time_vars[key] = value.replace("@RUNTIME@", sys.base_prefix)
""")
    site = stdlib / "site-packages"
    installed = Path(sysconfig.get_path("purelib"))
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    locked = {(pkg["name"], pkg["version"]) for pkg in lock["package"]}
    for dist in metadata.distributions(path=[str(installed)]):
        name = dist.name.lower().replace("_", "-")
        if name in {"musicdl-tool", "pytest", "pluggy", "iniconfig"}:
            continue
        if (name, dist.version) not in locked:
            raise ValueError(f"环境与 uv.lock 不一致 · {name}")
        for rel in dist.files or ():
            if (rel.is_absolute() or {"..", "__pycache__", "tests", "test"} & set(rel.parts)
                    or rel.suffix in {".pyc", ".pth"} or rel.name in {"direct_url.json", "uv_cache.json"}):
                continue
            if rel.parts[0] == "nodejs_wheel" and len(rel.parts) > 2 and str(rel) != "nodejs_wheel/bin/node":
                continue
            dest = site / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(installed / rel, dest)
    shutil.copytree(ROOT / "musicdl_tool", site / "musicdl_tool",
                    ignore=lambda _, files: [f for f in files if not f.endswith(".py")])

    def sign(path):
        libs = subprocess.check_output(["otool", "-arch", "arm64", "-L", path], text=True)
        # A dylib lists its own install name before its dependencies.
        ids = subprocess.check_output(["otool", "-arch", "arm64", "-D", path], text=True).splitlines()[1:]
        for line in libs.splitlines()[1:]:
            if line.strip().split(" (")[0] in ids:
                continue
            if line.startswith("\t") and not line.strip().startswith(("/usr/lib/", "/System/", "@loader_path/", "@rpath/")):
                raise ValueError(f"外部动态库依赖 · {path.name} · {line}")
        subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", path],
                       check=True, stderr=subprocess.PIPE)

    binaries = [python, site / "nodejs_wheel/bin/node", *runtime.rglob("*.dylib"), *runtime.rglob("*.so")]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(sign, binaries))


def verify(app: Path):
    if any(p.is_symlink() for p in app.rglob("*")):
        raise RuntimeError("应用包含符号链接")
    exe = app / "Contents/MacOS/MusicDLNative"
    python = app / "Contents/Resources/Runtime/bin/python3"
    with tempfile.TemporaryDirectory(prefix="MusicDL 独立测试 ") as work:
        root = Path(work)
        music = root / "音乐"
        music.mkdir()
        support = root / "Application Support/MusicDL"
        env = dict(PATH="/usr/bin:/bin", HOME=work, TMPDIR=work, MUSICDL_SUPPORT_ROOT=str(support),
                   MUSICDL_PROJECT_ROOT="/missing", MUSICDL_MUSIC_DIR=str(music),
                   PYTHONHOME="/missing", PYTHONPATH="/missing", VIRTUAL_ENV="/missing")
        def run(*args, payload=None):
            return subprocess.check_output(args, input=payload, cwd=root, env=env, timeout=45)

        def check(expected):
            result = json.loads(run(exe, "--self-test"))
            if result.get("ok") is not True or result.get("tracks_loaded") != expected:
                raise RuntimeError("隔离环境自检失败")

        check(0)
        sample = music / "静音 01.wav"
        with wave.open(str(sample), "wb") as wav:
            wav.setparams((2, 2, 48000, 0, "NONE", ""))
            wav.writeframes(bytes(48000 * 4))
        bridge = [python, "-I", "-B", "-m", "musicdl_tool.native_bridge"]
        run(*bridge, "sync-library", "--music-dir", music)
        check(1)
        if run(*bridge, "decode-pcm", sample) != bytes(48000 * 8):
            raise RuntimeError("静音解码验证失败")
        events = run(*bridge, "health", "--music-dir", music, payload=b'{"action":"scan","deep":true}')
        report = json.loads(events.splitlines()[-1])
        if not report["ok"] or report["report"]["summary"]["count"] != 1:
            raise RuntimeError("独立版深度体检失败")
    subprocess.run(["codesign", "--verify", "--deep", "--strict", app], check=True)


def package(binary: Path):
    dist = ROOT / "dist"
    target = dist / "MusicDL.app"
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    dist.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dist, prefix=".build-") as work:
        temp = Path(work)
        app = temp / target.name
        contents = app / "Contents"
        exe = contents / "MacOS/MusicDLNative"
        resources = contents / "Resources"
        resources.mkdir(parents=True)
        bundle_runtime(resources)
        exe.parent.mkdir()
        shutil.copy2(binary, exe)
        subprocess.run(["strip", "-S", "-x", exe], check=True)
        iconset = temp / "MusicDL.iconset"
        iconset.mkdir()
        subprocess.run(["swift", str(ROOT / "scripts/icon.swift"), iconset], check=True)
        subprocess.run(["iconutil", "-c", "icns", iconset, "-o", resources / "MusicDL.icns"], check=True)
        info = dict(CFBundleDevelopmentRegion="zh_CN", CFBundleExecutable=exe.name,
                    CFBundleIdentifier="com.musicdl.native", CFBundleInfoDictionaryVersion="6.0",
                    CFBundleName="MusicDL", CFBundleDisplayName="MusicDL", CFBundlePackageType="APPL",
                    CFBundleIconFile="MusicDL.icns", CFBundleShortVersionString=version, CFBundleVersion=version,
                    LSMinimumSystemVersion="14.0", NSHighResolutionCapable=True)
        plist = contents / "Info.plist"
        plist.write_bytes(plistlib.dumps(info))
        subprocess.run(["plutil", "-lint", plist], check=True)
        subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", app], check=True)
        verify(app)
        backup = publish(app, target)
        if backup:
            print(f"旧版应用已备份至 {backup}")
    print(f"MusicDL {version} 已生成 · {target}")


if __name__ == "__main__":
    package(Path(sys.argv[1]))
