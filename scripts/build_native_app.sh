#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
if [[ ! -x .venv/bin/python ]]; then
  echo "缺少项目环境，请先运行 uv sync --locked" >&2
  exit 1
fi
for tool in swift iconutil codesign plutil otool strip; do
  command -v "$tool" >/dev/null || { echo "缺少 $tool，请检查 Xcode Command Line Tools" >&2; exit 1; }
done
echo "[1/3] 检查 Python 桥接和音频依赖"
.venv/bin/python -c 'import av, bs4, httpx, mutagen, numpy; from musicdl_tool import native_bridge, health; from musicdl import musicdl'
echo "[2/3] 编译 MusicDLNative"
swift build --package-path native_app -c release
BIN="$(swift build --package-path native_app -c release --show-bin-path)/MusicDLNative"
echo "[3/3] 内嵌运行时、生成图标、签名并自检"
.venv/bin/python scripts/package_native.py "$BIN"
