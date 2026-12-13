"""Native macOS desktop window runner for MusicDL Studio (powered by pywebview / WKWebView)."""

from __future__ import annotations

import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from .fake_lossless import DEFAULT_MUSIC_DIR
from .menubar import MacOSMenuBarController
from .web import DEFAULT_HOST, DEFAULT_PORT, _WebAppState, _local_ui_url, _make_handler


def run_desktop_app(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    music_dir: str | Path = DEFAULT_MUSIC_DIR,
) -> int:
    import webview

    state = _WebAppState(music_dir=Path(music_dir))
    handler = _make_handler(state)
    try:
        server = ThreadingHTTPServer((host, port), handler)
    except OSError:
        server = ThreadingHTTPServer((host, 0), handler)

    actual_port = int(server.server_address[1])
    state.server_port = actual_port
    url = _local_ui_url(host, actual_port)

    window_ref: list[object | None] = [None]

    def _show_window() -> None:
        win = window_ref[0]
        if win is not None:
            try:
                if hasattr(win, "restore"):
                    win.restore()
                if hasattr(win, "show"):
                    win.show()
            except Exception:
                pass
        try:
            from AppKit import NSApplication

            NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        except Exception:
            pass

    menubar = MacOSMenuBarController(state.player, on_show_window=_show_window)
    state.menubar = menubar
    state.player.add_listener(menubar.on_player_event)

    server_thread = threading.Thread(target=server.serve_forever, daemon=True, name="musicdl-http")
    server_thread.start()

    print(f"MusicDL Studio Desktop 已启动: {url}")
    print(f"音乐目录: {state.music_dir}")

    try:
        window_ref[0] = webview.create_window(
            title="MusicDL Studio",
            url=url,
            width=1360,
            height=860,
            min_size=(960, 640),
            background_color="#0e1015",
        )
        webview.start(func=lambda: menubar.activate())
    finally:
        state.shutdown()
        server.shutdown()
        server.server_close()

    return 0
