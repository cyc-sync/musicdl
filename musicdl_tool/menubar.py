from __future__ import annotations

import sys
import threading
from typing import Any, Callable

_APPKIT_AVAILABLE = False
if sys.platform == "darwin":
    try:
        import objc  # noqa: F401
        from AppKit import NSStatusBar, NSVariableStatusItemLength, NSMenu, NSMenuItem, NSObject
        from PyObjCTools import AppHelper
        _APPKIT_AVAILABLE = True
    except Exception: _APPKIT_AVAILABLE = False

if _APPKIT_AVAILABLE:
    class _MenuBarTarget(NSObject):
        def initWithController_(self, controller: Any):
            self = objc.super(_MenuBarTarget, self).init()
            if self is not None: self._controller = controller
            return self

        def onPlayPause_(self, _sender: Any):
            try: self._controller._player.toggle_pause()
            except Exception: pass

        def onPrev_(self, _sender: Any):
            try: self._controller._player.prev_track()
            except Exception: pass

        def onNext_(self, _sender: Any):
            try: self._controller._player.next_track()
            except Exception: pass

        def onToggleLyrics_(self, sender: Any):
            try:
                self._controller._lock.acquire()
                try:
                    self._controller._show_lyrics = not self._controller._show_lyrics
                    if sender is not None: sender.setState_(1 if self._controller._show_lyrics else 0)
                    if not self._controller._show_lyrics:
                        title = self._controller._last_track_title[:24] if self._controller._last_track_title else ""
                        self._controller._apply_title(f"♪ {title}" if title else "♪")
                finally:
                    self._controller._lock.release()
            except Exception: pass

        def onShowWindow_(self, _sender: Any):
            try:
                if self._controller._on_show_window: self._controller._on_show_window()
            except Exception: pass

        def onQuit_(self, _sender: Any):
            try:
                if self._controller._on_quit: self._controller._on_quit()
            except Exception: pass

class MacOSMenuBarController:

    def __init__(self, player: Any, on_show_window: Callable[[], None] | None = None, on_quit: Callable[[], None] | None = None,) -> None:
        self._player = player
        self._on_show_window = on_show_window
        self._on_quit = on_quit
        self._lock = threading.Lock()
        self._enabled = _APPKIT_AVAILABLE
        self._activated = False
        self._shutdown = False
        self._show_lyrics = True
        self._last_title = "♪"
        self._last_track_title = ""
        self._status_item = self._menu = self._header_item = self._play_item = self._lyric_toggle_item = self._target = None

    def activate(self) -> bool:
        if not _APPKIT_AVAILABLE or self._shutdown: return False
        try:
            AppHelper.callAfter(self._setup_on_main)
            return True
        except Exception: return False

    def _add_item(self, title: str, action: str | None = None, key: str = "", enabled: bool = True, state: int | None = None):
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, key)
        item.setEnabled_(enabled)
        if action and self._target is not None: item.setTarget_(self._target)
        if state is not None: item.setState_(state)
        self._menu.addItem_(item)
        return item

    def _setup_on_main(self) -> None:
        if self._shutdown: return
        try:
            self._status_item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
            if (btn := self._status_item.button()) is not None: btn.setTitle_("♪")
            self._menu = NSMenu.alloc().init()
            self._target = _MenuBarTarget.alloc().initWithController_(self)
            self._header_item = self._add_item("未在播放", enabled=False)
            self._menu.addItem_(NSMenuItem.separatorItem())
            self._play_item = self._add_item("播放 / 暂停", "onPlayPause:")
            self._add_item("上一首", "onPrev:")
            self._add_item("下一首", "onNext:")
            self._menu.addItem_(NSMenuItem.separatorItem())
            self._lyric_toggle_item = self._add_item("显示菜单栏歌词", "onToggleLyrics:", state=1)
            if self._on_show_window is not None: self._add_item("打开 MusicDL Studio", "onShowWindow:")
            if self._on_quit is not None:
                self._menu.addItem_(NSMenuItem.separatorItem())
                self._add_item("退出 MusicDL Studio", "onQuit:", "q")
            self._status_item.setMenu_(self._menu)
            self._activated = True
            try:
                st = self._player.get_state()
                if callable(st):
                    st = st()
                status = st.get("status", "")
                track = st.get("track") or {}
                title, artist = track.get("title") or "", track.get("artist") or ""
                header = (f"{title} - {artist}" if artist else title) if (status == "playing" and title) else (f"已暂停: {title}" if status == "paused" and title else ("已暂停" if status == "paused" else "未在播放"))
                self._header_item.setTitle_(header)
                self._last_track_title = title if status == "playing" else ""
                self._apply_title(f"♪ {title[:24]}" if (status == "playing" and title) else "♪")
            except Exception: pass
        except Exception: pass

    def _apply_title(self, title: str) -> None:
        with self._lock:
            if not self._activated or self._shutdown or title == self._last_title: return
            self._last_title = title
        item = self._status_item
        if item is None:
            return
        def _set() -> None:
            try:
                if self._shutdown:
                    return
                btn = item.button()
                if btn is not None:
                    btn.setTitle_(title)
            except Exception:
                pass
        try:
            AppHelper.callAfter(_set)
        except Exception:
            pass

    def set_lyric_line(self, text: str | None) -> None:
        if not self._show_lyrics or self._shutdown: return
        cleaned = (text or "").replace("\n", " ").replace("\r", " ").strip()
        if not cleaned:
            self._apply_title(f"♪ {self._last_track_title[:24]}" if self._last_track_title else "♪")
            return
        self._apply_title(f"♪ {cleaned[:27] + '…' if len(cleaned) > 28 else cleaned}")

    def on_player_event(self, event_type: str, state: dict[str, Any]) -> None:
        if self._shutdown or not self._enabled: return
        status = state.get("status", "")
        track = state.get("track") or {}
        title, artist = track.get("title") or "", track.get("artist") or ""
        with self._lock:
            self._last_track_title = title if status == "playing" else ""
        if self._activated and self._header_item is not None:
            header = (f"{title} - {artist}" if artist else title) if (status == "playing" and title) else (f"已暂停: {title}" if status == "paused" and title else ("已暂停" if status == "paused" else "未在播放"))
            try:
                AppHelper.callAfter(lambda h=header, it=self._header_item: it.setTitle_(h))
            except Exception: pass
        if status == "stopped": self._apply_title("♪")
        elif event_type in ("track_changed", "state_changed"): self._apply_title(f"♪ {title[:24]}" if (status == "playing" and title) else "♪")

    def shutdown(self) -> None:
        self._shutdown = True
        item = self._status_item
        self._status_item = self._menu = self._header_item = self._play_item = self._lyric_toggle_item = self._target = None
        if item is not None:
            def _rm() -> None:
                try:
                    NSStatusBar.systemStatusBar().removeStatusItem_(item)
                except Exception:
                    pass
            try:
                AppHelper.callAfter(_rm)
            except Exception:
                pass

    def show_window(self) -> None:
        """Bring the app window back to front (used when the Dock icon is clicked while running)."""
        if self._shutdown or not _APPKIT_AVAILABLE: return
        def _activate():
            try:
                if self._on_show_window is not None:
                    self._on_show_window()
                    return
                from AppKit import NSApplication
                NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            except Exception: pass
        AppHelper.callAfter(_activate)
