"""Global double-Esc emergency stop (two Esc presses within 600ms).

Thread-safe and dependency-light. The global keyboard hook is loaded lazily
only when start_kill_switch_monitor() is called.
"""
from __future__ import annotations

import threading
import time
from typing import Callable

ESC_WINDOW_SECONDS = 0.60

_stop_event = threading.Event()
_state_lock = threading.Lock()
_last_esc = 0.0
_callbacks: list[Callable[[str], None]] = []
_keyboard_handle = None


def trigger_abort(reason: str = "abort requested") -> None:
    _stop_event.set()
    cbs = list(_callbacks)
    for cb in cbs:
        try:
            cb(reason)
        except Exception:
            pass


def clear_abort() -> None:
    _stop_event.clear()


def is_aborted() -> bool:
    return _stop_event.is_set()


def register_esc_press(timestamp: float | None = None, on_stop: Callable[[str], None] | None = None) -> bool:
    """Register one Esc press. Returns True when this completed a double-Esc."""
    global _last_esc
    now = time.monotonic() if timestamp is None else float(timestamp)
    with _state_lock:
        if _last_esc and (now - _last_esc) <= ESC_WINDOW_SECONDS:
            _last_esc = 0.0
            double = True
        else:
            _last_esc = now
            double = False
    if double:
        if on_stop is not None:
            try:
                on_stop("Esc pressed twice")
            except Exception:
                pass
        trigger_abort("double-Esc")
    return double


class KillSwitchMonitor:
    """Optional global keyboard listener for double-Esc."""

    def __init__(self, on_stop: Callable[[str], None] | None = None) -> None:
        self.on_stop = on_stop
        self._active = False
        self._lock = threading.Lock()

    def start(self) -> bool:
        global _keyboard_handle
        with self._lock:
            if self._active:
                return True
            try:
                import keyboard  # lazy global hook
                _keyboard_handle = keyboard.on_press_key(
                    "esc", lambda _e: register_esc_press(on_stop=self.on_stop),
                    suppress=False,
                )
                self._active = True
                return True
            except Exception:
                self._active = False
                return False

    def stop(self) -> None:
        global _keyboard_handle
        with self._lock:
            if not self._active:
                return
            try:
                import keyboard
                if _keyboard_handle is not None:
                    keyboard.unhook(_keyboard_handle)
            except Exception:
                pass
            _keyboard_handle = None
            self._active = False

    @property
    def active(self) -> bool:
        return self._active


_default_monitor = KillSwitchMonitor()


def start_kill_switch_monitor(on_stop: Callable[[str], None] | None = None) -> bool:
    if on_stop is not None:
        _default_monitor.on_stop = on_stop
    return _default_monitor.start()


def stop_kill_switch_monitor() -> None:
    _default_monitor.stop()
