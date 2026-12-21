"""Build a native macOS .app bundle for MusicDL Studio in dist/MusicDL Studio.app."""

from __future__ import annotations

import math
import plistlib
import shutil
import stat
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = PROJECT_ROOT / "dist"
APP_NAME = "MusicDL Studio"
APP_BUNDLE = DIST_DIR / f"{APP_NAME}.app"


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def _generate_icon_png(out_path: Path, size: int = 1024) -> None:
    """Generate a crisp dark-indigo vinyl icon PNG without external imaging libs."""
    cx = (size - 1) / 2.0
    cy = (size - 1) / 2.0
    corner = size * 0.22
    raw = bytearray()

    for y in range(size):
        raw.append(0)  # filter byte
        dy = y - cy
        for x in range(size):
            dx = x - cx
            # Rounded-rect SDF alpha
            qx = abs(dx) - (size * 0.46 - corner)
            qy = abs(dy) - (size * 0.46 - corner)
            dist_rect = math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - corner
            if dist_rect > 1.0:
                raw.extend((0, 0, 0, 0))
                continue
            alpha = 255 if dist_rect <= -1.0 else int(max(0, min(255, (1.0 - dist_rect) * 127.5)))

            # Background gradient (deep slate to indigo)
            t = (x + y) / (2.0 * size)
            r = int(18 + 32 * t)
            g = int(20 + 28 * t)
            b = int(38 + 68 * t)

            rad = math.hypot(dx, dy) / (size * 0.5)
            # Vinyl disc
            if rad < 0.72:
                groove = 0.5 + 0.5 * math.sin(rad * 160.0)
                base = 16 + int(10 * groove)
                r, g, b = base, base + 2, base + 10
                # Soft sheen highlight
                ang = math.atan2(dy, dx)
                sheen = max(0.0, math.cos(2.0 * (ang - 0.7))) ** 4
                r = min(255, r + int(45 * sheen))
                g = min(255, g + int(50 * sheen))
                b = min(255, b + int(75 * sheen))
            # Center indigo-teal label
            if rad < 0.27:
                lt = (dx / (size * 0.27) + 1.0) * 0.5
                r = int(79 + 30 * (1.0 - lt))
                g = int(70 + 130 * lt)
                b = int(229 - 35 * lt)
            # Spindle hole
            if rad < 0.055:
                r, g, b = 14, 16, 24

            raw.extend((r, g, b, alpha))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    png = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")
    out_path.write_bytes(png)


def _build_icns(png_path: Path, icns_path: Path) -> None:
    with tempfile.TemporaryDirectory() as td:
        iconset = Path(td) / "AppIcon.iconset"
        iconset.mkdir()
        sizes = [
            (16, "icon_16x16.png"),
            (32, "icon_16x16@2x.png"),
            (32, "icon_32x32.png"),
            (64, "icon_32x32@2x.png"),
            (128, "icon_128x128.png"),
            (256, "icon_128x128@2x.png"),
            (256, "icon_256x256.png"),
            (512, "icon_256x256@2x.png"),
            (512, "icon_512x512.png"),
            (1024, "icon_512x512@2x.png"),
        ]
        for px, name in sizes:
            subprocess.run(
                ["sips", "-z", str(px), str(px), str(png_path), "--out", str(iconset / name)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        subprocess.run(
            ["iconutil", "-c", "icns", str(iconset), "-o", str(icns_path)],
            check=True,
        )


def build_app() -> Path:
    contents = APP_BUNDLE / "Contents"
    macos_dir = contents / "MacOS"
    res_dir = contents / "Resources"

    if APP_BUNDLE.exists():
        shutil.rmtree(APP_BUNDLE)
    macos_dir.mkdir(parents=True, exist_ok=True)
    res_dir.mkdir(parents=True, exist_ok=True)

    plist_data = {
        "CFBundleName": APP_NAME,
        "CFBundleDisplayName": APP_NAME,
        "CFBundleIdentifier": "com.musicdl.studio",
        "CFBundleVersion": "1.0.0",
        "CFBundleShortVersionString": "1.0.0",
        "CFBundlePackageType": "APPL",
        "CFBundleExecutable": APP_NAME,
        "CFBundleIconFile": "AppIcon",
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "12.0",
    }
    with (contents / "Info.plist").open("wb") as f:
        plistlib.dump(plist_data, f)

    launcher = macos_dir / APP_NAME
    launcher.write_text(
        f"""#!/bin/zsh -f
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export LANG="${{LANG:-en_US.UTF-8}}"
cd "{PROJECT_ROOT}" || exit 1
mkdir -p data
if [ -f data/desktop.log ] && [ "$(stat -f%z data/desktop.log 2>/dev/null || echo 0)" -gt 5242880 ]; then
  mv -f data/desktop.log data/desktop.log.prev
fi
exec "{PROJECT_ROOT}/.venv/bin/musicdl-tool" desktop >> data/desktop.log 2>&1
""",
        encoding="utf-8",
    )
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    with tempfile.TemporaryDirectory() as td:
        master_png = Path(td) / "master_1024.png"
        _generate_icon_png(master_png, 1024)
        _build_icns(master_png, res_dir / "AppIcon.icns")

    try:
        subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(APP_BUNDLE)], check=False)
    except Exception:
        pass

    print(f"Built {APP_BUNDLE}")
    return APP_BUNDLE


if __name__ == "__main__":
    build_app()
