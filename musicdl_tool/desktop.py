"""Native macOS desktop window runner for MusicDL Studio (powered by pywebview / WKWebView)."""
from __future__ import annotations

import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from .client import PROJECT_ROOT
from .fake_lossless import DEFAULT_MUSIC_DIR
from .menubar import MacOSMenuBarController
from .web import DEFAULT_HOST, DEFAULT_PORT, _WebAppState, _local_ui_url, _make_handler

def _show_existing_window(url: str) -> None:
    """Best-effort activation of the running app so the Dock click gives feedback."""
    try:
        from AppKit import NSWorkspace
        for app in NSWorkspace.sharedWorkspace().runningApplications():
            if "MusicDL Studio" in (app.localizedName() or ""):
                app.activateWithOptions_(0)
                break
    except Exception: pass
    try:
        import subprocess
        subprocess.run(["open", url], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception: pass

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
        if pid == me: continue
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
        # 同时监听应用激活通知作为兜底（点 Dock 图标激活应用时触发）
        from Foundation import NSObject, NSNotificationCenter
        class _ReopenTarget(NSObject):
            _show = None
            def onAppActivated_(self, notification):
                try:
                    if self._show is not None: self._show()
                except Exception: pass
        target = _ReopenTarget.alloc().init()
        target._show = on_show
        nc = NSNotificationCenter.defaultCenter()
        nc.addObserver_selector_name_object_(
            target, "onAppActivated:", "NSApplicationDidBecomeActiveNotification", None
        )
        _REOPEN_TARGET[0] = target  # 防 GC
    except Exception: pass

_REOPEN_TARGET: list[object | None] = [None]

def run_desktop_app(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, music_dir: str | Path = DEFAULT_MUSIC_DIR,) -> int:
    import webview
    existing = _existing_instance_url()
    if existing:
        # 已有实例在运行（通常藏在菜单栏）：直接唤醒它的窗口，不再新开进程
        try:
            import requests
            requests.post(f"{existing}api/app/show", timeout=3)
        except Exception: pass
        _show_existing_window(existing)
        return 0
    _kill_previous_instances()
    state = _WebAppState(music_dir=Path(music_dir))
    handler = _make_handler(state)
    try:
        server = ThreadingHTTPServer((host, port), handler)
    except OSError: server = ThreadingHTTPServer((host, 0), handler)
    state.server_port = int(server.server_address[1])
    url = _local_ui_url(host, state.server_port)
    window_ref: list[object | None] = [None]
    allow_close = [False]

    def _show_window() -> None:
        win = window_ref[0]
        if win is not None:
            try:
                if getattr(win, "state", "") == "minimized": win.restore()
                win.show()
            except Exception: pass
        try:
            from AppKit import NSApplication
            NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        except Exception: pass

    def _quit_app() -> None:
        allow_close[0] = True
        # 退出前保存队列 + 当前曲目（os._exit 会绕过正常 shutdown 流程）
        try: state.player.save_playback_state()
        except Exception: pass
        try: state.player.stop()
        except Exception: pass
        win = window_ref[0]
        if win is not None:
            try:
                win.destroy()
            except Exception: pass
        # 菜单栏“退出”直接结束进程，确保彻底关闭
        import os
        os._exit(0)
    menubar = MacOSMenuBarController(state.player, on_show_window=_show_window, on_quit=_quit_app)
    state.menubar = menubar
    state.player.add_listener(menubar.on_player_event)
    _install_reopen_handler(on_show=_show_window)
    threading.Thread(target=server.serve_forever, daemon=True, name="musicdl-http").start()
    print(f"MusicDL Studio Desktop 已启动: {url}\n音乐目录: {state.music_dir}")
    try:
        win = webview.create_window(title="MusicDL Studio", url=url, width=1360, height=860, min_size=(960, 640), background_color="#0e1015",)
        window_ref[0] = win

        # 关闭窗口 = 只隐藏窗口，进程继续（音乐继续播，Dock 图标常驻）
        # 真正退出请用：右键程序坞图标 → 退出，或 Cmd+Q，或菜单栏 ♪ → 退出
        def _on_closing() -> bool:
            if allow_close[0]: return True  # 真正退出时放行
            try:
                win.hide()
                return False
            except Exception:
                return True
        win.events.closing += _on_closing
        # 让右键程序坞→退出 / Cmd+Q 能真正终止进程（绕过 pywebview 的窗口关闭检查）
        try:
            from webview.platforms import cocoa as _cocoa
            _AppDelegate = _cocoa.BrowserView.AppDelegate
            if not hasattr(_AppDelegate, "_musicdl_terminate_patched"):
                def _should_terminate(self, app):
                    allow_close[0] = True
                    try: state.player.save_playback_state()
                    except Exception: pass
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
        # 只有真正退出（_quit_app 或 webview 结束）才走到这里：保存状态并关闭服务
        try: state.player.save_playback_state()
        except Exception: pass
        state.shutdown()
        server.shutdown()
        server.server_close()
    return 0
