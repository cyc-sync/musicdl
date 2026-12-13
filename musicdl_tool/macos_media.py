from __future__ import annotations

import sys
import threading
from typing import Any

# ---------------------------------------------------------------------------
# Platform guard & dynamic framework loading
# ---------------------------------------------------------------------------

_MP_AVAILABLE = False

if sys.platform == "darwin":
    try:
        import objc

        objc.loadBundle(
            "MediaPlayer",
            {},
            bundle_path="/System/Library/Frameworks/MediaPlayer.framework",
            scan_classes=False,
        )

        MPNowPlayingInfoCenter = objc.lookUpClass("MPNowPlayingInfoCenter")
        MPRemoteCommandCenter = objc.lookUpClass("MPRemoteCommandCenter")
        MPMediaItemArtwork = objc.lookUpClass("MPMediaItemArtwork")

        from Foundation import NSData, NSMutableDictionary, NSNumber
        from AppKit import NSImage

        _MP_AVAILABLE = True
    except Exception:
        _MP_AVAILABLE = False

# ---------------------------------------------------------------------------
# Constants — string values matching Apple's MediaPlayer keys
# ---------------------------------------------------------------------------

MPMediaItemPropertyTitle = "title"
MPMediaItemPropertyArtist = "artist"
MPMediaItemPropertyAlbumTitle = "albumTitle"
MPMediaItemPropertyPlaybackDuration = "playbackDuration"
MPMediaItemPropertyArtwork = "artwork"

MPNowPlayingInfoPropertyElapsedPlaybackTime = "elapsedPlaybackTime"
MPNowPlayingInfoPropertyPlaybackRate = "playbackRate"
MPNowPlayingInfoPropertyDefaultPlaybackRate = "defaultPlaybackRate"

MPNowPlayingPlaybackStatePlaying = 1
MPNowPlayingPlaybackStatePaused = 2
MPNowPlayingPlaybackStateStopped = 3

MPRemoteCommandHandlerStatusSuccess = 0
MPRemoteCommandHandlerStatusCommandFailed = 200


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------


class MacOSMediaController:
    """macOS Now Playing integration via MPNowPlayingInfoCenter and
    MPRemoteCommandCenter.  Acts as a safe no-op when PyObjC / MediaPlayer
    is unavailable."""

    def __init__(self, player: Any) -> None:
        self._player = player
        self._enabled = False
        self._lock = threading.Lock()
        self._command_tokens: list[tuple[Any, Any]] = []
        self._handlers: list[Any] = []
        self._artwork_cache_file: str | None = None
        self._artwork_cache_obj: Any = None
        self._shutdown = False

        if not _MP_AVAILABLE:
            return

        try:
            self._register_commands()
            self._enabled = True
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Command registration
    # ------------------------------------------------------------------

    def _register_commands(self) -> None:
        center = MPRemoteCommandCenter.sharedCommandCenter()

        # play
        cmd = center.playCommand()
        handler = self._make_handler(lambda event: self._player.resume())
        token = cmd.addTargetWithHandler_(handler)
        cmd.setEnabled_(True)
        self._command_tokens.append((cmd, token))
        self._handlers.append(handler)

        # pause
        cmd = center.pauseCommand()
        handler = self._make_handler(lambda event: self._player.pause())
        token = cmd.addTargetWithHandler_(handler)
        cmd.setEnabled_(True)
        self._command_tokens.append((cmd, token))
        self._handlers.append(handler)

        # togglePlayPause
        cmd = center.togglePlayPauseCommand()
        handler = self._make_handler(lambda event: self._player.toggle_pause())
        token = cmd.addTargetWithHandler_(handler)
        cmd.setEnabled_(True)
        self._command_tokens.append((cmd, token))
        self._handlers.append(handler)

        # nextTrack
        cmd = center.nextTrackCommand()
        handler = self._make_handler(lambda event: self._player.next_track())
        token = cmd.addTargetWithHandler_(handler)
        cmd.setEnabled_(True)
        self._command_tokens.append((cmd, token))
        self._handlers.append(handler)

        # previousTrack
        cmd = center.previousTrackCommand()
        handler = self._make_handler(lambda event: self._player.prev_track())
        token = cmd.addTargetWithHandler_(handler)
        cmd.setEnabled_(True)
        self._command_tokens.append((cmd, token))
        self._handlers.append(handler)

        # changePlaybackPosition
        cmd = center.changePlaybackPositionCommand()

        def _seek_handler(event: Any) -> None:
            try:
                pos = float(event.positionTime())
                self._player.seek(pos)
            except Exception:
                pass

        handler = self._make_handler(_seek_handler)
        token = cmd.addTargetWithHandler_(handler)
        cmd.setEnabled_(True)
        self._command_tokens.append((cmd, token))
        self._handlers.append(handler)

    @staticmethod
    def _make_handler(fn: Any) -> Any:
        """Wrap *fn* so it always returns the success status code and never
        raises."""

        def _handler(event: Any) -> int:
            try:
                fn(event)
            except Exception:
                pass
            return MPRemoteCommandHandlerStatusSuccess

        return _handler

    # ------------------------------------------------------------------
    # Artwork
    # ------------------------------------------------------------------

    def _get_artwork(self, current_file: str | None) -> Any:
        """Return an MPMediaItemArtwork for *current_file*, or None."""
        if not _MP_AVAILABLE or current_file is None:
            return None

        # Return cached artwork if same file
        if self._artwork_cache_file == current_file and self._artwork_cache_obj is not None:
            return self._artwork_cache_obj

        try:
            from pathlib import Path
            from .player import extract_cover
        except Exception:
            return None

        try:
            if hasattr(self._player, "_resolve_file"):
                resolved, _rel = self._player._resolve_file(current_file)
            else:
                resolved = Path(current_file)
            cover = extract_cover(resolved)
        except Exception:
            return None

        if not cover:
            return None
        data = cover[0] if isinstance(cover, tuple) else cover
        if not data:
            return None

        try:
            ns_data = NSData.dataWithBytes_length_(data, len(data))
            ns_image = NSImage.alloc().initWithData_(ns_data)
            if ns_image is None:
                return None

            size = ns_image.size()

            def _request_handler(bounds: Any) -> Any:
                return ns_image

            artwork = None
            try:
                artwork = MPMediaItemArtwork.alloc().initWithBoundsSize_requestHandler_(
                    size, _request_handler
                )
            except TypeError:
                # Fallback for older API: initWithImage_
                try:
                    artwork = MPMediaItemArtwork.alloc().initWithImage_(ns_image)
                except Exception:
                    return None
            if artwork is None:
                return None

            self._artwork_cache_file = current_file
            self._artwork_cache_obj = artwork
            self._artwork_cache_img = ns_image
            return artwork
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Now Playing info update
    # ------------------------------------------------------------------

    def on_player_event(self, event_type: str, state: dict[str, Any]) -> None:
        """Called from the player thread whenever state changes."""
        if not self._enabled or self._shutdown:
            return

        try:
            status = state.get("status")
            current_file = state.get("current_file")
            track = state.get("track") or {}
            position = float(state.get("position") or 0.0)
            duration = float(state.get("duration") or 0.0)

            center = MPNowPlayingInfoCenter.defaultCenter()

            if status == "stopped" or not current_file:
                center.setNowPlayingInfo_(None)
                center.setPlaybackState_(MPNowPlayingPlaybackStateStopped)
                return

            info = NSMutableDictionary.alloc().init()

            title = track.get("title") or ""
            artist = track.get("artist") or ""
            album = track.get("album") or ""

            info.setObject_forKey_(title, MPMediaItemPropertyTitle)
            info.setObject_forKey_(artist, MPMediaItemPropertyArtist)
            info.setObject_forKey_(album, MPMediaItemPropertyAlbumTitle)
            info.setObject_forKey_(
                NSNumber.numberWithFloat_(duration),
                MPMediaItemPropertyPlaybackDuration,
            )
            info.setObject_forKey_(
                NSNumber.numberWithFloat_(position),
                MPNowPlayingInfoPropertyElapsedPlaybackTime,
            )

            playback_rate = 1.0 if status == "playing" else 0.0
            info.setObject_forKey_(
                NSNumber.numberWithFloat_(playback_rate),
                MPNowPlayingInfoPropertyPlaybackRate,
            )
            info.setObject_forKey_(
                NSNumber.numberWithFloat_(1.0),
                MPNowPlayingInfoPropertyDefaultPlaybackRate,
            )

            artwork = self._get_artwork(current_file)
            if artwork is not None:
                info.setObject_forKey_(artwork, MPMediaItemPropertyArtwork)

            center.setNowPlayingInfo_(info)

            if status == "playing":
                center.setPlaybackState_(MPNowPlayingPlaybackStatePlaying)
            else:
                center.setPlaybackState_(MPNowPlayingPlaybackStatePaused)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def shutdown(self) -> None:
        """Remove all command targets and clear Now Playing info."""
        self._shutdown = True

        # Remove command targets
        for cmd, token in self._command_tokens:
            try:
                cmd.removeTarget_(token)
            except Exception:
                pass
        self._command_tokens.clear()
        self._handlers.clear()

        # Clear Now Playing info
        if _MP_AVAILABLE:
            try:
                center = MPNowPlayingInfoCenter.defaultCenter()
                center.setNowPlayingInfo_(None)
                center.setPlaybackState_(MPNowPlayingPlaybackStateStopped)
            except Exception:
                pass

        self._artwork_cache_file = None
        self._artwork_cache_obj = None