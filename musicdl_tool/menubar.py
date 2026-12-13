from __future__ import annotations

import sys
import threading
from typing import Any, Callable

_APPKIT_AVAILABLE = False

if sys.platform == "darwin":
    try:
        import objc  # noqa: F401
        from AppKit import (
            NSApp,
            NSStatusBar,
            NSVariableStatusItemLength,
            NSMenu,
            NSMenuItem,
            NSObject,
        )
        from PyObjCTools import AppHelper
        _APPKIT_AVAILABLE = True
    except Exception:
        _APPKIT_AVAILABLE = False

if _APPKIT_AVAILABLE:

    class _MenuBarTarget(NSObject):
        """Lightweight ObjC action target that forwards menu actions to the controller."""

        def initWithController_(self, controller: Any):
            self = objc.super(_MenuBarTarget, self).init()
            if self is not None:
                self._controller = controller
            return self

        def onPlayPause_(self, sender: Any):
            try:
                self._controller._player.toggle_pause()
            except Exception:
                pass

        def onPrev_(self, sender: Any):
            try:
                self._controller._player.prev_track()
            except Exception:
                pass

        def onNext_(self, sender: Any):
            try:
                self._controller._player.next_track()
            except Exception:
                pass

        def onToggleLyrics_(self, sender: Any):
            try:
                self._controller._show_lyrics = not self._controller._show_lyrics
                if sender is not None:
                    sender.setState_(1 if self._controller._show_lyrics else 0)
            except Exception:
                pass

        def onShowWindow_(self, sender: Any):
            try:
                if self._controller._on_show_window is not None:
                    self._controller._on_show_window()
            except Exception:
                pass


class MacOSMenuBarController:
    """macOS menu bar mini-player and live lyrics status item for MusicDL Studio."""

    def __init__(
        self,
        player: Any,
        on_show_window: Callable[[], None] | None = None,
    ) -> None:
        self._player = player
        self._on_show_window = on_show_window
        self._lock = threading.Lock()
        self._enabled = _APPKIT_AVAILABLE
        self._activated = False
        self._shutdown = False
        self._show_lyrics = True
        self._last_title = "♪"
        self._last_track_title = ""
        self._status_item = None
        self._menu = None
        self._header_item = None
        self._play_item = None
        self._lyric_toggle_item = None
        self._target = None

    def activate(self) -> bool:
        """Set up the status bar item on the main thread. Returns True if scheduled."""
        if not _APPKIT_AVAILABLE or self._shutdown:
            return False
        try:
            AppHelper.callAfter(self._setup_on_main)
            return True
        except Exception:
            return False

    def _setup_on_main(self) -> None:
        """Create the status item and menu. Called on the main thread."""
        if self._shutdown:
            return
        try:
            status_bar = NSStatusBar.systemStatusBar()
            self._status_item = status_bar.statusItemWithLength_(NSVariableStatusItemLength)

            button = self._status_item.button()
            if button is not None:
                button.setTitle_("♪")

            self._menu = NSMenu.alloc().init()

            self._header_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "未在播放", None, ""
            )
            self._header_item.setEnabled_(False)
            self._menu.addItem_(self._header_item)

            self._menu.addItem_(NSMenuItem.separatorItem())

            self._target = _MenuBarTarget.alloc().initWithController_(self)

            play_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "播放 / 暂停", "onPlayPause:", ""
            )
            play_item.setTarget_(self._target)
            self._play_item = play_item
            self._menu.addItem_(play_item)

            prev_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "上一首", "onPrev:", ""
            )
            prev_item.setTarget_(self._target)
            self._menu.addItem_(prev_item)

            next_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "下一首", "onNext:", ""
            )
            next_item.setTarget_(self._target)
            self._menu.addItem_(next_item)

            self._menu.addItem_(NSMenuItem.separatorItem())

            lyric_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "显示菜单栏歌词", "onToggleLyrics:", ""
            )
            lyric_item.setTarget_(self._target)
            lyric_item.setState_(1)
            self._lyric_toggle_item = lyric_item
            self._menu.addItem_(lyric_item)

            if self._on_show_window is not None:
                show_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    "打开 MusicDL Studio", "onShowWindow:", ""
                )
                show_item.setTarget_(self._target)
                self._menu.addItem_(show_item)

            if self._status_item is not None:
                self._status_item.setMenu_(self._menu)

            self._activated = True
        except Exception:
            pass

    def _apply_title(self, title: str) -> None:
        """Update the status item button title safely."""
        if not self._activated or self._shutdown:
            return
        if title == self._last_title:
            return
        self._last_title = title
        try:
            if self._status_item is not None:
                button = self._status_item.button()
                if button is not None:
                    AppHelper.callAfter(button.setTitle_, title)
        except Exception:
            pass

    def set_lyric_line(self, text: str | None) -> None:
        """Display a lyric line in the menu bar title."""
        if not self._show_lyrics or self._shutdown:
            return

        if text is None:
            text = ""

        cleaned = text.replace("\n", " ").replace("\r", " ").strip()

        if not cleaned:
            if self._last_track_title:
                cleaned = f"♪ {self._last_track_title[:24]}"
            else:
                cleaned = "♪"
            self._apply_title(cleaned)
            return

        if len(cleaned) > 28:
            cleaned = cleaned[:27] + "…"

        self._apply_title(f"♪ {cleaned}")

    def on_player_event(self, event_type: str, state: dict[str, Any]) -> None:
        """Handle player state changes and update the menu bar accordingly."""
        if self._shutdown or not self._enabled:
            return

        status = state.get("status", "")
        track = state.get("track") or {}
        title = track.get("title") or ""
        artist = track.get("artist") or ""

        self._last_track_title = title if status == "playing" else ""

        if self._activated:
            try:
                if status == "playing" and title:
                    header_text = f"{title} - {artist}" if artist else title
                elif status == "paused":
                    header_text = f"已暂停: {title}" if title else "已暂停"
                else:
                    header_text = "未在播放"

                if self._header_item is not None:
                    AppHelper.callAfter(self._header_item.setTitle_, header_text)
            except Exception:
                pass

        if status == "stopped":
            self._apply_title("♪")
        elif event_type in ("track_changed", "state_changed"):
            if status == "playing" and title:
                self._apply_title(f"♪ {title[:24]}")
            else:
                self._apply_title("♪")

    def shutdown(self) -> None:
        """Tear down the status item and release references."""
        self._shutdown = True
        try:
            if self._status_item is not None:
                item = self._status_item
                AppHelper.callAfter(
                    NSStatusBar.systemStatusBar().removeStatusItem_, item
                )
        except Exception:
            pass
        self._status_item = None
        self._menu = None
        self._header_item = None
        self._play_item = None
        self._lyric_toggle_item = None
        self._target = None