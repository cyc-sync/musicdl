"""User-facing console commands. The streaming app protocol lives in native_bridge."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

from .storage_utils import DEFAULT_MUSIC_DIR, PROJECT_ROOT


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="musicdl-tool", description="MusicDL 本地曲库与音频工具")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("desktop", help="打开 macOS 原生应用")
    sub.add_parser("doctor", help="检查运行环境与打包状态")
    check = sub.add_parser("check-lossless", help="分析单个本地音频的频谱")
    check.add_argument("file", type=Path)
    compare = sub.add_parser("compare-audio", help="比对两个本地文件的音频指纹")
    compare.add_argument("first", type=Path)
    compare.add_argument("second", type=Path)
    health = sub.add_parser("health", help="体检本地曲库，保留报告")
    health.add_argument("--dir", type=Path, default=DEFAULT_MUSIC_DIR)
    health.add_argument("--deep", action="store_true", help="完整解码、频谱与音频指纹")
    health.add_argument("--force", action="store_true", help="深度体检时跳过缓存")
    health.add_argument("--full", action="store_true", help="输出完整报告")
    tags = sub.add_parser("scan-tags", help="导出本地标签清单")
    tags.add_argument("--dir", type=Path, default=DEFAULT_MUSIC_DIR)
    tags.add_argument("--output", type=Path, required=True)
    search = sub.add_parser("search", help="按关键词查询，仅显示公开元数据")
    search.add_argument("query")
    search.add_argument("--sources", help="逗号分隔的来源名称")
    args = parser.parse_args(argv)
    app = PROJECT_ROOT / "dist/MusicDL.app"
    if args.command == "desktop" and Path("/Applications/MusicDL.app").is_dir():
        app = Path("/Applications/MusicDL.app")
    binary = app / "Contents/MacOS/MusicDLNative"
    status = 0
    try:
        if args.command == "desktop":
            if not binary.is_file():
                raise FileNotFoundError("请先运行 bash scripts/build_native_app.sh")
            return subprocess.run(["/usr/bin/open", str(app)], check=False).returncode
        if args.command == "doctor":
            from importlib.util import find_spec
            missing = [name for name in ("httpx", "bs4", "musicdl", "mutagen", "numpy", "av")
                       if find_spec(name) is None]
            status = int(bool(missing) or not binary.is_file())
            result = dict(python=sys.version.split()[0], missing=missing, app_ready=binary.is_file(),
                          music_dir=str(DEFAULT_MUSIC_DIR), music_online=DEFAULT_MUSIC_DIR.is_dir())
        elif args.command == "health":
            from .health import execute
            if args.force and not args.deep:
                parser.error("--force 需要同时指定 --deep")
            report = execute(args.dir, dict(action="scan", deep=args.deep, force=args.force))["report"]
            result = report if args.full else report["summary"]
        elif args.command == "check-lossless":
            from .lossless_check import check_lossless
            result = check_lossless(args.file)
            status = int(result["verdict"] == "error")
        elif args.command == "compare-audio":
            from .lossless_check import compare_audio_content
            result = compare_audio_content(args.first, args.second)
        elif args.command == "scan-tags":
            from .tags import scan_library
            if args.output.suffix.lower() != ".json" or args.output.exists() or args.output.is_symlink():
                raise ValueError("请指定尚不存在的 .json 输出文件")
            manifest = scan_library(args.dir, args.output)
            result = {key: value for key, value in manifest.items() if key != "tracks"}
        else:
            from contextlib import redirect_stdout
            from .pymusicdl_client import PyMusicDLClient
            sources = args.sources.split(",") if args.sources else None
            with redirect_stdout(sys.stderr):
                items = PyMusicDLClient().search(args.query, sources=sources)
            result = [{k: item.get(k) for k in ("name", "artist", "album", "duration", "source", "ext", "size_mb")}
                      for item in items]
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return status
    except Exception as exc:
        print(f"MusicDL · {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
