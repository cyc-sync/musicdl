from __future__ import annotations

import sys
import threading
from typing import Any

_MP_AVAILABLE = False

MPMediaItemPropertyTitle = "title"
MPMediaItemPropertyArtist = "artist"
MPMediaItemPropertyAlbumTitle = "albumTitle"
MPMediaItemPropertyPlaybackDuration = "playbackDuration"
MPMediaItemPropertyArtwork = "artwork"

MPNowPlayingInfoPropertyElapsedPlaybackTime = "MPNowPlayingInfoPropertyElapsedPlaybackTime"
MPNowPlayingInfoPropertyPlaybackRate = "MPNowPlayingInfoPropertyPlaybackRate"
MPNowPlayingInfoPropertyDefaultPlaybackRate = "MPNowPlayingInfoPropertyDefaultPlaybackRate"

MPNowPlayingPlaybackStatePlaying = 1
MPNowPlayingPlaybackStatePaused = 2
MPNowPlayingPlaybackStateStopped = 3

MPRemoteCommandHandlerStatusSuccess = 0
MPRemoteCommandHandlerStatusCommandFailed = 200

_MediaCommandTarget: Any = None

if sys.platform == "darwin":
    try:
        import objc
        from Foundation import NSData, NSMutableDictionary, NSNumber, NSObject
        from AppKit import NSImage
        _mp_bundle = objc.loadBundle("MediaPlayer", {}, bundle_path="/System/Library/Frameworks/MediaPlayer.framework", scan_classes=False,)
        _mp_vars: dict[str, Any] = {}
        try:
            objc.loadBundleVariables(
                _mp_bundle,
                _mp_vars,
                [
                    ("MPMediaItemPropertyTitle", b"@"),
                    ("MPMediaItemPropertyArtist", b"@"),
                    ("MPMediaItemPropertyAlbumTitle", b"@"),
                    ("MPMediaItemPropertyPlaybackDuration", b"@"),
                    ("MPMediaItemPropertyArtwork", b"@"),
                    ("MPNowPlayingInfoPropertyElapsedPlaybackTime", b"@"),
                    ("MPNowPlayingInfoPropertyPlaybackRate", b"@"),
                    ("MPNowPlayingInfoPropertyDefaultPlaybackRate", b"@"),
                ],
            )
            MPMediaItemPropertyTitle = str(_mp_vars.get("MPMediaItemPropertyTitle") or MPMediaItemPropertyTitle)
            MPMediaItemPropertyArtist = str(_mp_vars.get("MPMediaItemPropertyArtist") or MPMediaItemPropertyArtist)
            MPMediaItemPropertyAlbumTitle = str(_mp_vars.get("MPMediaItemPropertyAlbumTitle") or MPMediaItemPropertyAlbumTitle)
            MPMediaItemPropertyPlaybackDuration = str(_mp_vars.get("MPMediaItemPropertyPlaybackDuration") or MPMediaItemPropertyPlaybackDuration)
            MPMediaItemPropertyArtwork = str(_mp_vars.get("MPMediaItemPropertyArtwork") or MPMediaItemPropertyArtwork)
            MPNowPlayingInfoPropertyElapsedPlaybackTime = str(_mp_vars.get("MPNowPlayingInfoPropertyElapsedPlaybackTime") or MPNowPlayingInfoPropertyElapsedPlaybackTime)
            MPNowPlayingInfoPropertyPlaybackRate = str(_mp_vars.get("MPNowPlayingInfoPropertyPlaybackRate") or MPNowPlayingInfoPropertyPlaybackRate)
            MPNowPlayingInfoPropertyDefaultPlaybackRate = str(_mp_vars.get("MPNowPlayingInfoPropertyDefaultPlaybackRate") or MPNowPlayingInfoPropertyDefaultPlaybackRate)
        except Exception: pass
        MPNowPlayingInfoCenter = objc.lookUpClass("MPNowPlayingInfoCenter")
        MPRemoteCommandCenter = objc.lookUpClass("MPRemoteCommandCenter")
        MPMediaItemArtwork = objc.lookUpClass("MPMediaItemArtwork")

        class _MusicDLMediaCommandTarget(NSObject):

            def initWithPlayer_(self, player: Any) -> Any:
                self = objc.super(_MusicDLMediaCommandTarget, self).init()
                if self is None: return None
                self._player = player
                return self
            @objc.typedSelector(b"q@:@")
            def handlePlay_(self, _event: Any) -> int:
                try:
                    self._player.resume()
                except Exception: return MPRemoteCommandHandlerStatusCommandFailed
                return MPRemoteCommandHandlerStatusSuccess
            @objc.typedSelector(b"q@:@")
            def handlePause_(self, _event: Any) -> int:
                try:
                    self._player.pause()
                except Exception: return MPRemoteCommandHandlerStatusCommandFailed
                return MPRemoteCommandHandlerStatusSuccess
            @objc.typedSelector(b"q@:@")
            def handleTogglePlayPause_(self, _event: Any) -> int:
                try:
                    self._player.toggle_pause()
                except Exception: return MPRemoteCommandHandlerStatusCommandFailed
                return MPRemoteCommandHandlerStatusSuccess
            @objc.typedSelector(b"q@:@")
            def handleNextTrack_(self, _event: Any) -> int:
                try:
                    self._player.next_track()
                except Exception: return MPRemoteCommandHandlerStatusCommandFailed
                return MPRemoteCommandHandlerStatusSuccess
            @objc.typedSelector(b"q@:@")
            def handlePrevTrack_(self, _event: Any) -> int:
                try:
                    self._player.prev_track()
                except Exception: return MPRemoteCommandHandlerStatusCommandFailed
                return MPRemoteCommandHandlerStatusSuccess
            @objc.typedSelector(b"q@:@")
            def handleSeek_(self, event: Any) -> int:
                try:
                    pos = float(event.positionTime())
                    self._player.seek(pos)
                except Exception: return MPRemoteCommandHandlerStatusCommandFailed
                return MPRemoteCommandHandlerStatusSuccess
        _MediaCommandTarget = _MusicDLMediaCommandTarget
        _MP_AVAILABLE = True
    except Exception: _MP_AVAILABLE = False

class MacOSMediaController:

    def __init__(self, player: Any) -> None:
        self._player = player
        self._enabled = False
        self._lock = threading.Lock()
        self._registered_cmds: list[tuple[Any, str]] = []
        self._target: Any = None
        self._artwork_cache_file: str | None = None
        self._artwork_cache_obj: Any = None
        self._artwork_cache_img: Any = None
        self._shutdown = False
        if not _MP_AVAILABLE or _MediaCommandTarget is None: return
        try:
            self._register_commands()
            self._enabled = True
        except Exception: pass

    def _register_commands(self) -> None:
        center = MPRemoteCommandCenter.sharedCommandCenter()
        target = _MediaCommandTarget.alloc().initWithPlayer_(self._player)
        self._target = target
        mappings = [
            (center.playCommand(), "handlePlay:"),
            (center.pauseCommand(), "handlePause:"),
            (center.togglePlayPauseCommand(), "handleTogglePlayPause:"),
            (center.nextTrackCommand(), "handleNextTrack:"),
            (center.previousTrackCommand(), "handlePrevTrack:"),
            (center.changePlaybackPositionCommand(), "handleSeek:"),
        ]
        for cmd, selector in mappings:
            cmd.setEnabled_(True)
            cmd.addTarget_action_(target, selector)
            self._registered_cmds.append((cmd, selector))

    def _get_artwork(self, current_file: str | None) -> Any:
        if not _MP_AVAILABLE or current_file is None: return None
        with self._lock:
            if self._artwork_cache_file == current_file:
                return self._artwork_cache_obj
        try:
            from pathlib import Path
            from .player import extract_cover
        except Exception: return None
        try:
            if hasattr(self._player, "_resolve_file"): resolved, _rel = self._player._resolve_file(current_file)
            else: resolved = Path(current_file)
            cover = extract_cover(resolved)
        except Exception:
            with self._lock:
                self._artwork_cache_file = current_file
                self._artwork_cache_obj = None
                self._artwork_cache_img = None
            return None
        if not cover:
            with self._lock:
                self._artwork_cache_file = current_file
                self._artwork_cache_obj = None
                self._artwork_cache_img = None
            return None
        data = cover[0] if isinstance(cover, tuple) else cover
        if not data: return None
        try:
            import objc
            with objc.autorelease_pool():
                ns_data = NSData.dataWithBytes_length_(data, len(data))
                ns_image = NSImage.alloc().initWithData_(ns_data)
                if ns_image is None: return None
                artwork = None
                try:
                    artwork = MPMediaItemArtwork.alloc().initWithImage_(ns_image)
                except Exception: artwork = None
                if artwork is None: return None
                with self._lock:
                    self._artwork_cache_file = current_file
                    self._artwork_cache_obj = artwork
                    self._artwork_cache_img = ns_image
                return artwork
        except Exception: return None

    def on_player_event(self, event_type: str, state: dict[str, Any]) -> None:
        with self._lock:
            if not self._enabled or self._shutdown: return
            cache_file = self._artwork_cache_file
            cache_obj = self._artwork_cache_obj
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
            title = str(track.get("title") or "").strip()
            if not title: title = str(current_file).rsplit("/", 1)[-1]
            artist = str(track.get("artist") or "")
            album = str(track.get("album") or "")
            info.setObject_forKey_(title, MPMediaItemPropertyTitle)
            info.setObject_forKey_(artist, MPMediaItemPropertyArtist)
            info.setObject_forKey_(album, MPMediaItemPropertyAlbumTitle)
            info.setObject_forKey_(NSNumber.numberWithDouble_(duration), MPMediaItemPropertyPlaybackDuration,)
            info.setObject_forKey_(NSNumber.numberWithDouble_(position), MPNowPlayingInfoPropertyElapsedPlaybackTime,)
            playback_rate = 1.0 if status == "playing" else 0.0
            info.setObject_forKey_(NSNumber.numberWithDouble_(playback_rate), MPNowPlayingInfoPropertyPlaybackRate,)
            info.setObject_forKey_(NSNumber.numberWithDouble_(1.0), MPNowPlayingInfoPropertyDefaultPlaybackRate,)
            if cache_file == current_file and cache_obj is not None:
                artwork = cache_obj
            else:
                artwork = self._get_artwork(current_file)
            if artwork is not None: info.setObject_forKey_(artwork, MPMediaItemPropertyArtwork)
            center.setNowPlayingInfo_(info)
            if status == "playing": center.setPlaybackState_(MPNowPlayingPlaybackStatePlaying)
            else: center.setPlaybackState_(MPNowPlayingPlaybackStatePaused)
        except Exception: pass

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
            for cmd, selector in self._registered_cmds:
                try:
                    cmd.removeTarget_action_(self._target, selector)
                except Exception:
                    try:
                        cmd.removeTarget_(self._target)
                    except Exception: pass
            self._registered_cmds.clear()
            self._target = None
            self._artwork_cache_file = None
            self._artwork_cache_obj = None
            self._artwork_cache_img = None
        if _MP_AVAILABLE:
            try:
                center = MPNowPlayingInfoCenter.defaultCenter()
                center.setNowPlayingInfo_(None)
                center.setPlaybackState_(MPNowPlayingPlaybackStateStopped)
            except Exception: pass
