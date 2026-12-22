"""Native macOS desktop window runner for MusicDL Studio (powered by pywebview / WKWebView)."""
from __future__ import annotations

import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from .menubar import MacOSMenuBarController
from .storage_utils import DEFAULT_MUSIC_DIR, PROJECT_ROOT, is_music_volume_available
from .web import DEFAULT_HOST, DEFAULT_PORT, _WebAppState, _load_ui_state, _local_ui_url, _make_handler, _MusicDLHTTPServer

def _show_existing_window(url: str) -> None:
    """Best-effort activation of the running app so the Dock click gives feedback."""
    try:
        from AppKit import NSWorkspace, NSApplicationActivateIgnoringOtherApps
        for app in NSWorkspace.sharedWorkspace().runningApplications():
            if "MusicDL Studio" in (app.localizedName() or "") or (app.bundleIdentifier() or "") == "com.musicdl.studio":
                app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
                break
    except Exception:
        pass

def _existing_instance_url() -> str | None:
    """Return the UI URL of an already-running desktop instance, if any."""
    import urllib.request
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{DEFAULT_PORT}/", method="HEAD")
        with urllib.request.urlopen(req, timeout=0.5) as resp:
            return f"http://127.0.0.1:{DEFAULT_PORT}/" if resp.status == 200 else None
    except Exception: return None

def _kill_previous_instances() -> None:
    """Terminate leftover instances from earlier sessions (e.g. hidden in the menu bar)."""
    import os, signal
    me = os.getpid()
    parent = os.getppid()
    try:
        out = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True, timeout=5).stdout
    except Exception: return
    for line in out.splitlines():
        line = line.strip()
        parts = line.split(None, 1)
        if len(parts) < 2: continue
        pid_s, cmd = parts
        if "musicdl-tool" not in cmd or "desktop" not in cmd: continue
        try: pid = int(pid_s)
        except ValueError: continue
        if pid == me or pid == parent: continue
        try: os.kill(pid, signal.SIGTERM)
        except Exception: pass
    # 等待旧实例释放端口
    import time
    for _ in range(20):
        try:
            probe = __import__("socket").socket()
            probe.settimeout(0.2)
            probe.connect(("127.0.0.1", DEFAULT_PORT))
            probe.close()
            time.sleep(0.25)
        except OSError:
            break

def _install_reopen_handler(on_show: Callable[[], None] | None = None) -> None:
    """点程序坞图标时若应用已在运行但窗口隐藏，唤醒窗口。
    通过 monkey-patch pywebview 的 AppDelegate 注入 reopen 处理，
    避免与 pywebview 自己的 app delegate 冲突。"""
    try:
        from AppKit import NSApplication
        # monkey-patch pywebview 的 Cocoa delegate，加上 reopen 处理
        try:
            from webview.platforms import cocoa as _cocoa
            _AppDelegate = _cocoa.BrowserView.AppDelegate
            if not hasattr(_AppDelegate, "_musicdl_reopen_patched"):
                def _reopen(self, app, has_visible_windows):
                    try:
                        if on_show is not None: on_show()
                    except Exception: pass
                    return True  # 已处理，阻止 macOS 再启动第二个实例
                _AppDelegate.applicationShouldHandleReopen_hasVisibleWindows_ = _reopen
                _AppDelegate._musicdl_reopen_patched = True
        except Exception: pass
        # 仅依赖 applicationShouldHandleReopen_hasVisibleWindows_ 唤醒隐藏窗口，
        # 不再监听 NSApplicationDidBecomeActiveNotification，避免点菜单栏 ♪ 时误弹出主窗口
    except Exception: pass

_REOPEN_TARGET: list[object | None] = [None]

def _ensure_music_dir_available(music_dir: Path) -> bool:
    """Prompt the user on macOS if an external /Volumes music directory is not mounted."""
    parts = music_dir.parts
    is_external = len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes"
    if not is_external or is_music_volume_available(music_dir):
        return True
    vol_name = parts[2]
    safe_dir = str(music_dir).replace('"', '\\"')
    while not is_music_volume_available(music_dir):
        script = (
            f'display dialog "未检测到外置曲库目录：\\n{safe_dir}\\n\\n'
            f'请先插入「{vol_name}」后点击重试。" '
            'with title "MusicDL Studio" '
            'buttons {"退出", "重试"} default button "重试" cancel button "退出" with icon caution'
        )
        proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return False
    return True


def run_desktop_app(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, music_dir: str | Path = DEFAULT_MUSIC_DIR,) -> int:
    import webview
    existing = _existing_instance_url()
    if existing:
        # 已有实例在运行（通常藏在菜单栏）：直接唤醒它的窗口，不再新开进程
        try:
            import urllib.request as _urllib
            req = _urllib.Request(f"{existing}api/app/show", data=b'{}', headers={'Content-Type': 'application/json'}, method='POST')
            _urllib.urlopen(req, timeout=3)
        except Exception: pass
        _show_existing_window(existing)
        return 0
    _kill_previous_instances()
    target_dir = Path(music_dir)
    if not _ensure_music_dir_available(target_dir):
        print(f"未检测到曲库目录 {target_dir}，已退出。")
        return 0
    state = _WebAppState(music_dir=target_dir)
    handler = _make_handler(state)
    try:
        server = _MusicDLHTTPServer((host, port), handler)
    except OSError: server = _MusicDLHTTPServer((host, 0), handler)
    state.server_port = int(server.server_address[1])
    url = _local_ui_url(host, state.server_port)
    window_ref: list[object | None] = [None]
    allow_close = [False]
    web_unloaded = [False]
    unload_timer_ref: list[threading.Timer | None] = [None]
    unload_lock = threading.Lock()

    def _cancel_unload_timer() -> None:
        with unload_lock:
            t = unload_timer_ref[0]
            unload_timer_ref[0] = None
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass

    def _schedule_webview_unload(delay_sec: float = 15.0) -> None:
        _cancel_unload_timer()
        def _unload() -> None:
            win = window_ref[0]
            if win is None or allow_close[0]:
                return
            try:
                win.load_url("about:blank")
                web_unloaded[0] = True
            except Exception:
                pass
        t = threading.Timer(delay_sec, _unload)
        t.daemon = True
        with unload_lock:
            unload_timer_ref[0] = t
        t.start()

    def _show_window() -> None:
        _cancel_unload_timer()
        win = window_ref[0]
        if win is not None:
            try:
                if web_unloaded[0]:
                    web_unloaded[0] = False
                    win.load_url(url)
                if getattr(win, "state", "") == "minimized": win.restore()
                win.show()
            except Exception: pass
        try:
            from AppKit import NSApplication
            NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        except Exception: pass

    cleanup_done = [False]
    _cleanup_lock = threading.Lock()
    def _graceful_cleanup() -> None:
        _cancel_unload_timer()
        with _cleanup_lock:
            if cleanup_done[0]: return
            cleanup_done[0] = True
            try:
                player = getattr(state, 'player', None)
                if player is not None:
                    player.save_playback_state()
            except Exception: pass
        try: state.shutdown()
        except Exception: pass
        def _shutdown_server():
            try: server.shutdown()
            except Exception: pass
            try: server.server_close()
            except Exception: pass
        t = threading.Thread(target=_shutdown_server, daemon=True)
        t.start()
        t.join(timeout=1.5)

    def _quit_app() -> None:
        allow_close[0] = True
        _graceful_cleanup()
        win = window_ref[0]
        if win is not None:
            try:
                win.destroy()
            except Exception: pass
        try:
            from AppKit import NSApplication
            NSApplication.sharedApplication().terminate_(None)
            return
        except Exception:
            pass
        import os
        os._exit(0)
    menubar = MacOSMenuBarController(state.player, on_show_window=_show_window, on_quit=_quit_app)
    state.menubar = menubar
    state.player.add_listener(menubar.on_player_event)
    _install_reopen_handler(on_show=_show_window)
    threading.Thread(target=server.serve_forever, daemon=True, name="musicdl-http").start()
    print(f"MusicDL Studio Desktop 已启动: {url}\n音乐目录: {state.music_dir}")
    # 窗口初始底色跟随已保存的主题，避免浅色主题启动时先黑屏闪一下
    saved_theme = _load_ui_state().get("theme")
    if saved_theme == "system":
        try:
            r = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"], capture_output=True, text=True, timeout=2)
            saved_theme = "dark" if "dark" in (r.stdout or "").lower() else "light"
        except Exception:
            saved_theme = "dark"
    window_bg = "#f4f5fa" if saved_theme == "light" else "#0e0f15"
    try:
        win = webview.create_window(title="MusicDL Studio", url=url, width=1360, height=860, min_size=(960, 640), background_color=window_bg,)
        window_ref[0] = win

        # 关闭窗口 = 隐藏窗口并在空闲后卸载 WebView 页面（释放 DOM/JS/SSE 内存，音乐继续播，Dock 图标常驻）
        # 真正退出请用：右键程序坞图标 → 退出，或 Cmd+Q，或菜单栏 ♪ → 退出
        def _on_closing() -> bool:
            if allow_close[0]: return True  # 真正退出时放行
            try:
                win.hide()
                _schedule_webview_unload(15.0)
                return False
            except Exception:
                try: state.player.save_playback_state()
                except Exception: pass
                return True
        win.events.closing += _on_closing
        # 让右键程序坞→退出 / Cmd+Q 能真正终止进程（绕过 pywebview 的窗口关闭检查）
        try:
            from webview.platforms import cocoa as _cocoa
            _AppDelegate = _cocoa.BrowserView.AppDelegate
            if not hasattr(_AppDelegate, "_musicdl_terminate_patched"):
                def _should_terminate(self, app):
                    allow_close[0] = True
                    _graceful_cleanup()
                    from Foundation import YES
                    return YES
                _AppDelegate.applicationShouldTerminate_ = _should_terminate
                _AppDelegate._musicdl_terminate_patched = True
        except Exception: pass
        # private_mode=False: 保留 WKWebView 的 localStorage / cookies,
        # 让界面状态（搜索词、候选结果、视图等）跨重启持久化
        webview.start(func=lambda: menubar.activate(), private_mode=False,
                      storage_path=str(PROJECT_ROOT / "data" / "webview_store"))
    finally:
        _graceful_cleanup()
    return 0
