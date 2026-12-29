"""Lightweight, lazy-loaded desktop automation package for INSANE Assistant.

Adapted patterns (MIT) from OpenSky and Freefall. See THIRD_PARTY_NOTICES.md.
"""

from .engine import DesktopEngine, execute_step, route_step
from .kill_switch import (
    KillSwitchMonitor,
    clear_abort,
    is_aborted,
    register_esc_press,
    start_kill_switch_monitor,
    stop_kill_switch_monitor,
    trigger_abort,
)
from .screen_capture import capture_screen, changed_share, wait_for_settle
from .safety import needs_review

__all__ = [
    "DesktopEngine",
    "execute_step",
    "route_step",
    "KillSwitchMonitor",
    "clear_abort",
    "is_aborted",
    "register_esc_press",
    "start_kill_switch_monitor",
    "stop_kill_switch_monitor",
    "trigger_abort",
    "capture_screen",
    "changed_share",
    "wait_for_settle",
    "needs_review",
]
