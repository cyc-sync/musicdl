from __future__ import annotations

"""
macOS CoreAudio nominal sample-rate inspection and auto-switching.

This module provides safe, bit-perfect playback support on macOS by querying
and switching the nominal sample rate of audio output devices via the
CoreAudio framework. All public functions are designed to never raise
exceptions; on non-macOS platforms or when CoreAudio loading fails, they
return safe no-op values.

Usage:
    from coreaudio_sample_rate import (
        find_coreaudio_device_id,
        get_device_sample_rate,
        get_device_available_sample_rates,
        set_device_sample_rate,
    )
"""

import os
import sys
import struct
import ctypes
import threading
import time

# ---------------------------------------------------------------------------
# Platform guard
# ---------------------------------------------------------------------------

_IS_DARWIN = sys.platform == "darwin"

# ---------------------------------------------------------------------------
# Lazy, thread-safe CoreAudio / CoreFoundation loading
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_ca_lib: ctypes.CDLL | None = None
_cf_lib: ctypes.CDLL | None = None
_load_attempted = False


def _load_frameworks() -> tuple[ctypes.CDLL | None, ctypes.CDLL | None]:
    """Lazily load CoreAudio and CoreFoundation frameworks (thread-safe)."""
    global _ca_lib, _cf_lib, _load_attempted

    if _load_attempted:
        return _ca_lib, _cf_lib

    with _lock:
        if _load_attempted:
            return _ca_lib, _cf_lib

        _load_attempted = True

        if not _IS_DARWIN:
            return None, None

        try:
            _cf_lib = ctypes.CDLL(
                "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
            )
            _ca_lib = ctypes.CDLL(
                "/System/Library/Frameworks/CoreAudio.framework/CoreAudio"
            )
        except OSError:
            _ca_lib = None
            _cf_lib = None

    return _ca_lib, _cf_lib


# ---------------------------------------------------------------------------
# Structure definitions
# ---------------------------------------------------------------------------


class AudioObjectPropertyAddress(ctypes.Structure):
    _fields_ = [
        ("mSelector", ctypes.c_uint32),
        ("mScope", ctypes.c_uint32),
        ("mElement", ctypes.c_uint32),
    ]


class AudioValueRange(ctypes.Structure):
    _fields_ = [
        ("mMinimum", ctypes.c_double),
        ("mMaximum", ctypes.c_double),
    ]


# ---------------------------------------------------------------------------
# FourCC helper
# ---------------------------------------------------------------------------


def _fourcc(code: str) -> int:
    """Convert a 4-character ASCII string to a big-endian uint32 FourCC code."""
    return struct.unpack(">I", code.encode("ascii"))[0]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

kAudioObjectSystemObject: int = 1
kAudioObjectPropertyScopeGlobal: int = _fourcc("glob")
kAudioObjectPropertyElementMain: int = 0
kAudioHardwarePropertyDefaultOutputDevice: int = _fourcc("dOut")
kAudioHardwarePropertyDevices: int = _fourcc("dev#")
kAudioObjectPropertyName: int = _fourcc("lnam")
kAudioDevicePropertyNominalSampleRate: int = _fourcc("nsrt")
kAudioDevicePropertyAvailableNominalSampleRates: int = _fourcc("nsr#")
kAudioDevicePropertyHogMode: int = _fourcc("hog ")
kAudioDevicePropertyStreams: int = _fourcc("stm#")
kAudioObjectPropertyScopeOutput: int = _fourcc("outp")
kCFStringEncodingUTF8: int = 0x08000100

# ---------------------------------------------------------------------------
# CoreFoundation function signatures
# ---------------------------------------------------------------------------


def _setup_cf_signatures(cf: ctypes.CDLL) -> None:
    cf.CFStringGetLength.argtypes = [ctypes.c_void_p]
    cf.CFStringGetLength.restype = ctypes.c_long

    cf.CFStringGetMaximumSizeForEncoding.argtypes = [ctypes.c_long, ctypes.c_uint32]
    cf.CFStringGetMaximumSizeForEncoding.restype = ctypes.c_long

    cf.CFStringGetCString.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_long,
        ctypes.c_uint32,
    ]
    cf.CFStringGetCString.restype = ctypes.c_bool

    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None


# ---------------------------------------------------------------------------
# CoreAudio function signatures
# ---------------------------------------------------------------------------


def _setup_ca_signatures(ca: ctypes.CDLL) -> None:
    ca.AudioObjectGetPropertyDataSize.argtypes = [
        ctypes.c_uint32,
        ctypes.POINTER(AudioObjectPropertyAddress),
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    ca.AudioObjectGetPropertyDataSize.restype = ctypes.c_int32  # OSStatus

    ca.AudioObjectGetPropertyData.argtypes = [
        ctypes.c_uint32,
        ctypes.POINTER(AudioObjectPropertyAddress),
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    ca.AudioObjectGetPropertyData.restype = ctypes.c_int32  # OSStatus

    ca.AudioObjectSetPropertyData.argtypes = [
        ctypes.c_uint32,
        ctypes.POINTER(AudioObjectPropertyAddress),
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    ca.AudioObjectSetPropertyData.restype = ctypes.c_int32  # OSStatus


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _read_device_name(ca: ctypes.CDLL, cf: ctypes.CDLL, device_id: int) -> str | None:
    """Read the human-readable name of an audio device. Always releases the CFString."""
    cf_str = ctypes.c_void_p()
    addr = AudioObjectPropertyAddress(
        mSelector=kAudioObjectPropertyName,
        mScope=kAudioObjectPropertyScopeGlobal,
        mElement=kAudioObjectPropertyElementMain,
    )
    data_size = ctypes.c_uint32(0)

    status = ca.AudioObjectGetPropertyDataSize(
        ctypes.c_uint32(device_id),
        ctypes.byref(addr),
        0,
        None,
        ctypes.byref(data_size),
    )
    if status != 0 or data_size.value == 0:
        return None

    status = ca.AudioObjectGetPropertyData(
        ctypes.c_uint32(device_id),
        ctypes.byref(addr),
        0,
        None,
        ctypes.byref(data_size),
        ctypes.byref(cf_str),
    )
    if status != 0 or not cf_str:
        return None

    try:
        length = cf.CFStringGetLength(cf_str)
        max_size = cf.CFStringGetMaximumSizeForEncoding(length, kCFStringEncodingUTF8)
        if max_size <= 0:
            return None

        buf = ctypes.create_string_buffer(max_size + 1)
        success = cf.CFStringGetCString(cf_str, buf, max_size + 1, kCFStringEncodingUTF8)
        if not success:
            return None

        return buf.value.decode("utf-8", errors="replace")
    finally:
        cf.CFRelease(cf_str)


def _has_output_streams(ca: ctypes.CDLL, device_id: int) -> bool:
    """Check whether a device has output streams (scope 'outp')."""
    addr = AudioObjectPropertyAddress(
        mSelector=kAudioDevicePropertyStreams,
        mScope=kAudioObjectPropertyScopeOutput,
        mElement=kAudioObjectPropertyElementMain,
    )
    data_size = ctypes.c_uint32(0)

    status = ca.AudioObjectGetPropertyDataSize(
        ctypes.c_uint32(device_id),
        ctypes.byref(addr),
        0,
        None,
        ctypes.byref(data_size),
    )
    if status != 0:
        return False

    return data_size.value > 0


# ---------------------------------------------------------------------------
# Public functions (never raise)
# ---------------------------------------------------------------------------


def find_coreaudio_device_id(device_name: str | None = None) -> int | None:
    """
    Find a CoreAudio device ID.

    If *device_name* is None or empty, returns the default output device ID.
    Otherwise enumerates devices, skipping those without output streams, and
    matches by stripped case-insensitive equality first, then substring.
    Falls back to default output device if no match is found.
    """
    try:
        ca, cf = _load_frameworks()
        if ca is None or cf is None:
            return None

        _setup_ca_signatures(ca)
        _setup_cf_signatures(cf)

        if not device_name:
            # Query default output device
            addr = AudioObjectPropertyAddress(
                mSelector=kAudioHardwarePropertyDefaultOutputDevice,
                mScope=kAudioObjectPropertyScopeGlobal,
                mElement=kAudioObjectPropertyElementMain,
            )
            data_size = ctypes.c_uint32(0)
            status = ca.AudioObjectGetPropertyDataSize(
                ctypes.c_uint32(kAudioObjectSystemObject),
                ctypes.byref(addr),
                0,
                None,
                ctypes.byref(data_size),
            )
            if status != 0 or data_size.value == 0:
                return None

            device_id = ctypes.c_uint32(0)
            status = ca.AudioObjectGetPropertyData(
                ctypes.c_uint32(kAudioObjectSystemObject),
                ctypes.byref(addr),
                0,
                None,
                ctypes.byref(data_size),
                ctypes.byref(device_id),
            )
            if status != 0:
                return None

            return int(device_id.value)

        # Enumerate all devices
        addr = AudioObjectPropertyAddress(
            mSelector=kAudioHardwarePropertyDevices,
            mScope=kAudioObjectPropertyScopeGlobal,
            mElement=kAudioObjectPropertyElementMain,
        )
        data_size = ctypes.c_uint32(0)
        status = ca.AudioObjectGetPropertyDataSize(
            ctypes.c_uint32(kAudioObjectSystemObject),
            ctypes.byref(addr),
            0,
            None,
            ctypes.byref(data_size),
        )
        if status != 0 or data_size.value == 0:
            return None

        num_devices = data_size.value // ctypes.sizeof(ctypes.c_uint32)
        device_ids = (ctypes.c_uint32 * num_devices)()
        status = ca.AudioObjectGetPropertyData(
            ctypes.c_uint32(kAudioObjectSystemObject),
            ctypes.byref(addr),
            0,
            None,
            ctypes.byref(data_size),
            device_ids,
        )
        if status != 0:
            return None

        target = device_name.strip().lower()

        # First pass: exact match (case-insensitive, stripped)
        for i in range(num_devices):
            did = int(device_ids[i])
            if not _has_output_streams(ca, did):
                continue
            name = _read_device_name(ca, cf, did)
            if name is None:
                continue
            if name.strip().lower() == target:
                return did

        # Second pass: substring match
        for i in range(num_devices):
            did = int(device_ids[i])
            if not _has_output_streams(ca, did):
                continue
            name = _read_device_name(ca, cf, did)
            if name is None:
                continue
            if target in name.strip().lower():
                return did

        # Fallback to default output device
        addr = AudioObjectPropertyAddress(
            mSelector=kAudioHardwarePropertyDefaultOutputDevice,
            mScope=kAudioObjectPropertyScopeGlobal,
            mElement=kAudioObjectPropertyElementMain,
        )
        data_size = ctypes.c_uint32(0)
        status = ca.AudioObjectGetPropertyDataSize(
            ctypes.c_uint32(kAudioObjectSystemObject),
            ctypes.byref(addr),
            0,
            None,
            ctypes.byref(data_size),
        )
        if status != 0 or data_size.value == 0:
            return None

        device_id = ctypes.c_uint32(0)
        status = ca.AudioObjectGetPropertyData(
            ctypes.c_uint32(kAudioObjectSystemObject),
            ctypes.byref(addr),
            0,
            None,
            ctypes.byref(data_size),
            ctypes.byref(device_id),
        )
        if status != 0:
            return None

        return int(device_id.value)
    except Exception:
        return None


def get_device_sample_rate(device_id: int) -> float | None:
    """Query the nominal sample rate of a device. Returns None on failure."""
    try:
        ca, _ = _load_frameworks()
        if ca is None:
            return None

        _setup_ca_signatures(ca)

        addr = AudioObjectPropertyAddress(
            mSelector=kAudioDevicePropertyNominalSampleRate,
            mScope=kAudioObjectPropertyScopeGlobal,
            mElement=kAudioObjectPropertyElementMain,
        )
        data_size = ctypes.c_uint32(0)
        status = ca.AudioObjectGetPropertyDataSize(
            ctypes.c_uint32(device_id),
            ctypes.byref(addr),
            0,
            None,
            ctypes.byref(data_size),
        )
        if status != 0 or data_size.value == 0:
            return None

        rate = ctypes.c_double(0.0)
        status = ca.AudioObjectGetPropertyData(
            ctypes.c_uint32(device_id),
            ctypes.byref(addr),
            0,
            None,
            ctypes.byref(data_size),
            ctypes.byref(rate),
        )
        if status != 0:
            return None

        return float(rate.value)
    except Exception:
        return None


def get_device_available_sample_rates(device_id: int) -> list[tuple[float, float]]:
    """
    Query available nominal sample rate ranges for a device.

    Returns a list of (mMinimum, mMaximum) tuples. Empty list on failure.
    """
    try:
        ca, _ = _load_frameworks()
        if ca is None:
            return []

        _setup_ca_signatures(ca)

        addr = AudioObjectPropertyAddress(
            mSelector=kAudioDevicePropertyAvailableNominalSampleRates,
            mScope=kAudioObjectPropertyScopeGlobal,
            mElement=kAudioObjectPropertyElementMain,
        )
        data_size = ctypes.c_uint32(0)
        status = ca.AudioObjectGetPropertyDataSize(
            ctypes.c_uint32(device_id),
            ctypes.byref(addr),
            0,
            None,
            ctypes.byref(data_size),
        )
        if status != 0 or data_size.value == 0:
            return []

        num_ranges = data_size.value // ctypes.sizeof(AudioValueRange)
        ranges_buf = (AudioValueRange * num_ranges)()
        status = ca.AudioObjectGetPropertyData(
            ctypes.c_uint32(device_id),
            ctypes.byref(addr),
            0,
            None,
            ctypes.byref(data_size),
            ranges_buf,
        )
        if status != 0:
            return []

        result: list[tuple[float, float]] = []
        for i in range(num_ranges):
            result.append((float(ranges_buf[i].mMinimum), float(ranges_buf[i].mMaximum)))

        return result
    except Exception:
        return []


def set_device_sample_rate(
    device_name: str | None,
    target_rate: int,
    wait_timeout: float = 0.4,
) -> tuple[bool, float | None, str]:
    """
    Attempt to switch the nominal sample rate of a device.

    Returns (success, actual_rate, status_message).
    Never raises exceptions.
    """
    try:
        if not _IS_DARWIN:
            return (False, None, "unsupported_platform")

        ca, cf = _load_frameworks()
        if ca is None or cf is None:
            return (False, None, "unsupported_platform")

        _setup_ca_signatures(ca)
        _setup_cf_signatures(cf)

        if target_rate <= 0:
            return (False, None, "invalid_target_rate")

        device_id = find_coreaudio_device_id(device_name)
        if device_id is None:
            return (False, None, "device_not_found")

        current_rate = get_device_sample_rate(device_id)

        # Check available ranges
        ranges = get_device_available_sample_rates(device_id)
        if ranges:
            supported = any(
                lo - 1.0 <= target_rate <= hi + 1.0 for lo, hi in ranges
            )
            if not supported:
                return (False, current_rate, "rate_not_supported")

        # Already at target?
        if current_rate is not None and abs(current_rate - target_rate) <= 1.0:
            return (True, current_rate, "unchanged")

        # Set the property
        addr = AudioObjectPropertyAddress(
            mSelector=kAudioDevicePropertyNominalSampleRate,
            mScope=kAudioObjectPropertyScopeGlobal,
            mElement=kAudioObjectPropertyElementMain,
        )
        rate_val = ctypes.c_double(float(target_rate))
        status = ca.AudioObjectSetPropertyData(
            ctypes.c_uint32(device_id),
            ctypes.byref(addr),
            0,
            None,
            ctypes.sizeof(ctypes.c_double),
            ctypes.byref(rate_val),
        )
        if status != 0:
            return (False, current_rate, f"osstatus_{status}")

        # Poll until the rate changes
        deadline = time.monotonic() + wait_timeout
        while time.monotonic() < deadline:
            actual = get_device_sample_rate(device_id)
            if actual is not None and abs(actual - target_rate) <= 1.0:
                return (True, actual, "switched")
            time.sleep(0.02)

        final_rate = get_device_sample_rate(device_id)
        if final_rate is not None and abs(final_rate - target_rate) <= 1.0:
            return (True, final_rate, "switched")
        return (False, final_rate, "switch_timeout")
    except Exception as exc:
        return (False, None, f"error:{exc}")


def get_device_hog_pid(device_id: int) -> int | None:
    """Return the PID currently holding exclusive (hog) mode on a device, or -1/None."""
    try:
        if not _IS_DARWIN:
            return None
        ca, _cf = _load_frameworks()
        if ca is None:
            return None
        _setup_ca_signatures(ca)
        addr = AudioObjectPropertyAddress(
            mSelector=kAudioDevicePropertyHogMode,
            mScope=kAudioObjectPropertyScopeGlobal,
            mElement=kAudioObjectPropertyElementMain,
        )
        pid = ctypes.c_int32(-1)
        data_size = ctypes.c_uint32(ctypes.sizeof(pid))
        status = ca.AudioObjectGetPropertyData(
            ctypes.c_uint32(device_id),
            ctypes.byref(addr),
            0,
            None,
            ctypes.byref(data_size),
            ctypes.byref(pid),
        )
        if status != 0:
            return None
        return int(pid.value)
    except Exception:
        return None


def set_device_hog_mode(
    device_name: str | None,
    exclusive: bool,
) -> tuple[bool, str]:
    """Acquire or release CoreAudio exclusive (hog) mode for the given device.

    Returns (success, status_message). Never raises exceptions.
    """
    try:
        if not _IS_DARWIN:
            return (False, "unsupported_platform")
        ca, _cf = _load_frameworks()
        if ca is None:
            return (False, "unsupported_platform")
        _setup_ca_signatures(ca)
        device_id = find_coreaudio_device_id(device_name)
        if device_id is None:
            return (False, "device_not_found")
        addr = AudioObjectPropertyAddress(
            mSelector=kAudioDevicePropertyHogMode,
            mScope=kAudioObjectPropertyScopeGlobal,
            mElement=kAudioObjectPropertyElementMain,
        )
        target_pid = ctypes.c_int32(os.getpid() if exclusive else -1)
        status = ca.AudioObjectSetPropertyData(
            ctypes.c_uint32(device_id),
            ctypes.byref(addr),
            0,
            None,
            ctypes.sizeof(target_pid),
            ctypes.byref(target_pid),
        )
        if status != 0:
            return (False, f"osstatus_{status}")
        return (True, "acquired" if exclusive else "released")
    except Exception as exc:
        return (False, f"error:{exc}")
