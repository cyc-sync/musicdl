"""Background watcher that ties MusicDL Studio Web UI lifecycle to foobar2000."""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from .fake_lossless import DEFAULT_MUSIC_DIR


def _log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _is_foobar_running() -> bool:
    try:
        res = subprocess.run(
            ["pgrep", "-x", "foobar2000"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return res.returncode == 0
    except OSError:
        return False


def _stop_child(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def watch_foobar(
    host: str | None = None,
    port: int | None = None,
    music_dir: str | Path = DEFAULT_MUSIC_DIR,
    interval: float = 2.0,
    open_browser: bool = False,
) -> int:
    if host is None or port is None:
        from .web import DEFAULT_HOST, DEFAULT_PORT

        if host is None:
            host = DEFAULT_HOST
        if port is None:
            port = DEFAULT_PORT
    stop = False

    def _handle_signal(signum: int, _frame: object) -> None:
        nonlocal stop
        _log(f"Received signal {signum}, shutting down watcher...")
        stop = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    child: subprocess.Popen[bytes] | None = None
    last_restart_wait = 0.0
    poll_interval = max(float(interval), 0.5)
    music_dir_str = str(music_dir)

    cmd = [
        sys.executable,
        "-m",
        "musicdl_tool.cli",
        "web",
        "--host",
        host,
        "--port",
        str(port),
        "--dir",
        music_dir_str,
    ]
    if not open_browser:
        cmd.append("--no-open")

    _log(f"Watcher started (http://{host}:{port}/, interval={poll_interval}s, music_dir={music_dir_str})")

    try:
        while not stop:
            running = _is_foobar_running()
            child_alive = child is not None and child.poll() is None

            if running and not child_alive:
                if child is not None:
                    rc = child.returncode
                    _log(f"MusicDL Studio exited unexpectedly (code={rc}); retrying in 3s...")
                    child = None
                    last_restart_wait = time.monotonic() + 3.0
                if time.monotonic() >= last_restart_wait:
                    _log("foobar2000 detected; starting MusicDL Studio...")
                    child = subprocess.Popen(cmd)
                    _log(f"MusicDL Studio started (pid={child.pid})")
            elif not running and child_alive:
                _log("foobar2000 exited; stopping MusicDL Studio...")
                _stop_child(child)
                _log("MusicDL Studio stopped.")
                child = None
                last_restart_wait = 0.0
            elif not running and child is not None:
                # Child already exited after foobar stopped
                child = None
                last_restart_wait = 0.0

            # Sleep in small chunks so SIGTERM responds promptly
            slept = 0.0
            while slept < poll_interval and not stop:
                step = min(0.25, poll_interval - slept)
                time.sleep(step)
                slept += step
    finally:
        if child is not None and child.poll() is None:
            _log("Stopping MusicDL Studio child process...")
            _stop_child(child)
        _log("Watcher stopped.")

    return 0
