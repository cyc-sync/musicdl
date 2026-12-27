"""Shared, resumable transfers. Publish validated files without overwriting."""
from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
from typing import Callable

import httpx
from mutagen import File as MutagenFile

from .tags import AUDIO_EXTS


def _publish(part: Path, target: Path) -> Path:
    # Darwin's exclusive rename also works on removable volumes without hard links.
    if sys.platform == "darwin":
        rename = ctypes.CDLL(None, use_errno=True).renamex_np
        rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    for number in range(1, 10001):
        name = target if number == 1 else target.with_stem(f"{target.stem} ({number})")
        try:
            if sys.platform == "darwin":
                if rename(os.fsencode(part), os.fsencode(name), 0x4):  # RENAME_EXCL
                    code = ctypes.get_errno()
                    raise OSError(code, os.strerror(code), str(name))
            else:
                os.link(part, name)
                part.unlink()
            return name
        except FileExistsError:
            continue
        except OSError as exc:
            if exc.errno != errno.ENOTSUP:
                raise
            raise RuntimeError("此卷不支持安全重命名，已保留临时文件") from exc
    raise FileExistsError("同名文件过多")


def transfer(dest: Path, stem: str, url: str, *, headers: dict, cookies: dict | None,
             params: dict, extension: Callable[[httpx.Headers], str], minimum: int,
             progress: Callable | None, before_publish: Callable | None = None) -> Path:
    request = httpx.Request("GET", url, params=params or None)
    key = hashlib.sha256(f"{stem}\0{request.url}".encode()).hexdigest()
    part = dest / f".musicdl-{key}.part"
    validator = part.with_suffix(".validator")
    fd = os.open(part, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as fp:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("该文件正在下载") from exc
        if not os.path.samestat(os.fstat(fd), part.stat()) or os.fstat(fd).st_nlink != 1:
            raise RuntimeError("临时文件已改变")
        offset = fp.seek(0, os.SEEK_END)
        token = ""
        if offset:
            try:
                meta_fd = os.open(validator, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                pass
            else:
                with os.fdopen(meta_fd, "rb") as meta:
                    attrs = os.fstat(meta_fd)
                    if stat.S_ISREG(attrs.st_mode) and attrs.st_nlink == 1 and attrs.st_size <= 1024:
                        token = meta.read().decode("ascii", errors="ignore")
        h = httpx.Headers(headers)
        h["Accept-Encoding"] = "identity"
        h.pop("Range", None)
        h.pop("If-Range", None)
        if offset and token:
            h["Range"] = f"bytes={offset}-"
            h["If-Range"] = token
        with httpx.Client(timeout=httpx.Timeout(30, connect=15), cookies=cookies,
                          follow_redirects=True, verify=True) as client:
            for attempt in range(2):
                with client.stream("GET", request.url, headers=h) as r:
                    tag = r.headers.get("etag", "")
                    if not tag or tag.startswith("W/"):
                        tag = r.headers.get("last-modified", "")
                    if r.status_code == 206:
                        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("content-range", ""))
                        if ("Range" not in h or not match or int(match[1]) != offset
                                or int(match[2]) < offset or int(match[2]) >= int(match[3])
                                or (tag and tag != token)):
                            validator.unlink(missing_ok=True)
                            raise RuntimeError("续传范围或文件版本不匹配，重试时将重新下载")
                        expected = int(match[3])
                        end = int(match[2]) + 1
                    elif r.status_code == 416 and "Range" in h and not attempt:
                        del h["Range"], h["If-Range"]
                        continue
                    else:
                        r.raise_for_status()
                        if r.status_code != 200:
                            raise RuntimeError(f"下载响应异常 HTTP {r.status_code}")
                        length = r.headers.get("content-length")
                        expected = end = int(length) if length else None
                        offset = 0
                    ext = extension(r.headers).lower()
                    if ext not in AUDIO_EXTS or r.headers.get("content-encoding", "identity") != "identity":
                        raise ValueError("不支持的音频扩展名或传输编码")
                    if not offset:
                        fp.seek(0)
                        fp.truncate()
                        validator.unlink(missing_ok=True)
                        if tag:
                            with validator.open("x") as meta:
                                meta.write(tag)
                    total = offset
                    if progress:
                        progress(total, expected)
                    for chunk in r.iter_bytes(chunk_size=65536):
                        if end is not None and total + len(chunk) > end:
                            raise RuntimeError("响应超过声明的长度")
                        fp.write(chunk)
                        total += len(chunk)
                        if progress:
                            progress(total, expected)
                    fp.flush()
                    if expected is not None and total != expected:
                        raise RuntimeError("下载尚未完整，已保留断点")
                    break
        try:
            audio = MutagenFile(str(part)) if total >= minimum else None
            if getattr(audio, "info", None) is None:
                raise ValueError("文件过小或不是有效音频")
        except Exception:
            validator.unlink(missing_ok=True)
            raise
        if before_publish:
            before_publish()
        validator.unlink(missing_ok=True)
        return _publish(part, dest / f"{stem}{ext}")
