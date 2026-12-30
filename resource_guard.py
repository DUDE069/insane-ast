"""Windows process priority & fullscreen detection — stdlib only.

Designed so importing this module at startup never pulls COM/CV2/PIL/pyautogui
or any heavy feature module.  All OS calls are guarded for non-Windows and for
missing/cannot-bind libraries so tests and CI (Linux/macOS/headless) work cleanly.
"""
from __future__ import annotations

import ctypes
import os
import threading
import time
from typing import Any


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return max(low, min(high, float(raw)))
    except Exception:
        return default


def _env_int(name: str, default: int, low: int, high: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return max(low, min(high, int(raw)))
    except Exception:
        return default


# ---------------------------------------------------------------------------
# Env-configurable shields (documented in .env.example)
# ---------------------------------------------------------------------------
REALTIME_AUTO_YIELD = _env_bool("REALTIME_AUTO_YIELD", True)
WHISPER_CPU_THREADS = _env_int("WHISPER_CPU_THREADS", 2, 1, 16)
WHISPER_IDLE_UNLOAD_SECONDS = _env_int(
    "WHISPER_IDLE_UNLOAD_SECONDS", 120, 5, 86400
)
LIVE_TRANSCRIPT_ONLY_WHEN_ACTIVE = _env_bool(
    "LIVE_TRANSCRIPT_ONLY_WHEN_ACTIVE", True
)
RESOURCE_GUARD_PRIORITY_ENABLED = _env_bool(
    "RESOURCE_GUARD_PRIORITY_ENABLED", True
)


BELOW_NORMAL_PRIORITY_CLASS = 0x00004000


_priority_set = False
_priority_lock = threading.Lock()


def set_below_normal_priority() -> bool:
    """Lower this Python process to Windows BELOW_NORMAL_PRIORITY_CLASS so
    foreground games, video players, browsers, editors, and mouse input always
    get scheduling priority over Insane.  No-op on non-Windows / failure."""
    global _priority_set
    if os.name != "nt" or not RESOURCE_GUARD_PRIORITY_ENABLED:
        return False
    with _priority_lock:
        if _priority_set:
            return True
        try:
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            current = kernel32.GetCurrentProcess()
            ok = bool(kernel32.SetPriorityClass(current, BELOW_NORMAL_PRIORITY_CLASS))
            _priority_set = ok
            return ok
        except Exception:
            _priority_set = False
            return False


def priority_was_set() -> bool:
    """True if below-normal priority was successfully applied (tests)."""
    return _priority_set


def reset_priority_for_tests() -> None:
    global _priority_set
    _priority_set = False


# ---------------------------------------------------------------------------
# Fullscreen foreground detection (Win32, stdlib ctypes)
# ---------------------------------------------------------------------------
_user32 = None
_shcore = None


def _win32_libs():
    global _user32, _shcore
    if os.name != "nt":
        return None, None
    if _user32 is None:
        try:
            _user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        except Exception:
            _user32 = None
    if _shcore is None and _user32 is not None:
        try:
            _shcore = ctypes.windll.shcore  # type: ignore[attr-defined]
        except Exception:
            _shcore = None
    return _user32, _shcore


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", ctypes.c_uint32),
    ]


def _window_rect(hwnd) -> _RECT | None:
    try:
        rect = _RECT()
        if _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return rect
    except Exception:
        pass
    return None


def _monitor_rect(hwnd) -> tuple[int, int, int, int] | None:
    try:
        monitor = _user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        if not monitor:
            return None
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if _user32.GetMonitorInfoW(monitor, ctypes.byref(mi)):
            m = mi.rcMonitor
            return (m.left, m.top, m.right, m.bottom)
    except Exception:
        pass
    return None


def _is_explorer_or_desktop(hwnd) -> bool:
    """Ignore the desktop shell / Explorer windows when judging fullscreen."""
    try:
        cls = ctypes.create_unicode_buffer(256)
        _user32.GetClassNameW(hwnd, cls, 256)
        name = cls.value.lower()
        if name in ("progman", "workerw", "shell_traywnd"):
            return True
    except Exception:
        pass
    try:
        title = ctypes.create_unicode_buffer(512)
        _user32.GetWindowTextW(hwnd, title, 512)
        t = title.value.lower()
        if t in ("program manager", "task switching"):
            return True
    except Exception:
        pass
    return False


def is_fullscreen_foreground() -> bool:
    """Return True if the foreground window fills its monitor (movie/game/presentation).

    Compares the foreground window client rect against its monitor rect.  Ignores
    desktop/explorer shell windows and invalid or zero-size rectangles.  No-op on
    non-Windows or when Win32 cannot bind.
    """
    user32, _ = _win32_libs()
    if user32 is None:
        return False
    try:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        if _is_explorer_or_desktop(hwnd):
            return False
        win_rect = _window_rect(hwnd)
        if win_rect is None:
            return False
        win_w = win_rect.right - win_rect.left
        win_h = win_rect.bottom - win_rect.top
        if win_w <= 0 or win_h <= 0:
            return False
        mon_rect = _monitor_rect(hwnd)
        if mon_rect is None:
            return False
        mon_w = mon_rect[2] - mon_rect[0]
        mon_h = mon_rect[3] - mon_rect[1]
        if mon_w <= 0 or mon_h <= 0:
            return False
        # Within a few pixels is treated as fullscreen (taskbar may shave 1-2 px).
        tol = 4
        return (
            abs(win_rect.left - mon_rect[0]) <= tol
            and abs(win_rect.top - mon_rect[1]) <= tol
            and abs(win_rect.right - mon_rect[2]) <= tol
            and abs(win_rect.bottom - mon_rect[3]) <= tol
        )
    except Exception:
        return False


def fullscreen_foreground_active() -> bool:
    """Alias used by ai_assistant / tests for readability."""
    return is_fullscreen_foreground()


# ---------------------------------------------------------------------------
# Whisper idle auto-unload tracking (thread-safe)
# ---------------------------------------------------------------------------
_whisper_last_used_ts: float | None = None
_whisper_unload_lock = threading.Lock()


def record_whisper_use(now: float | None = None) -> None:
    """Call whenever Whisper is loaded or used so idle-unload clock resets."""
    global _whisper_last_used_ts
    t = time.monotonic() if now is None else float(now)
    with _whisper_unload_lock:
        _whisper_last_used_ts = t


def whisper_idle_seconds(now: float | None = None) -> float:
    """Seconds since last Whisper use (or `inf` if never used)."""
    t = time.monotonic() if now is None else float(now)
    with _whisper_unload_lock:
        if _whisper_last_used_ts is None:
            return float("inf")
        return max(0.0, t - _whisper_last_used_ts)


def should_unload_idle_whisper(now: float | None = None) -> bool:
    """True when Whisper has been idle >= WHISPER_IDLE_UNLOAD_SECONDS."""
    return whisper_idle_seconds(now) >= WHISPER_IDLE_UNLOAD_SECONDS


def reset_whisper_unload_for_tests() -> None:
    global _whisper_last_used_ts
    with _whisper_unload_lock:
        _whisper_last_used_ts = None


__all__ = [
    "set_below_normal_priority",
    "priority_was_set",
    "reset_priority_for_tests",
    "is_fullscreen_foreground",
    "fullscreen_foreground_active",
    "REALTIME_AUTO_YIELD",
    "WHISPER_CPU_THREADS",
    "WHISPER_IDLE_UNLOAD_SECONDS",
    "LIVE_TRANSCRIPT_ONLY_WHEN_ACTIVE",
    "record_whisper_use",
    "should_unload_idle_whisper",
    "whisper_idle_seconds",
    "reset_whisper_unload_for_tests",
]
