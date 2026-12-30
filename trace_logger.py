"""Lightweight stdlib millisecond trace logger for INSANE Assistant.

Emits one compact line per pipeline event:

    [HH:MM:SS.mmm] [T###] EVENT detail

Events: CAPTURE, STT, GATE, ROUTE, EXEC_START, EXEC_END, SPEAK, TURN_DONE.

Design constraints:
- Stdlib only (no heavy imports, safe to import at startup).
- Single-line output, hard-capped detail length, no raw API keys, no giant JSON.
- Keeps a small in-memory ring buffer for diagnostics/tests.
"""
from __future__ import annotations

import datetime as _dt
import os
import re
import sys
import threading
from collections import deque
from typing import Any, Callable

TRACE_EVENTS = (
    "CAPTURE",
    "INPUT",
    "STT",
    "GATE",
    "ROUTE",
    "EXEC_START",
    "EXEC_END",
    "SPEAK",
    "TURN_DONE",
)

_MAX_DETAIL = 180
_MAX_EVENTS = 400

_lock = threading.Lock()
_turn_counter = 0
_thread_turn = threading.local()
_recent: deque[str] = deque(maxlen=_MAX_EVENTS)
_sink: Callable[[str], None] | None = None

_KEY_RE = re.compile(
    r"(?:\bAIza[0-9A-Za-z\-_]{8,}|\bAQ\.[0-9A-Za-z\-_]{8,}|\bsk-[0-9A-Za-z\-_]{8,})"
    r"|\b(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S+",
    re.IGNORECASE,
)


def sanitize_detail(detail: Any, max_len: int = _MAX_DETAIL) -> str:
    """Collapse to a single line, redact key-like tokens, and truncate."""
    if detail is None:
        return ""
    try:
        text = detail if isinstance(detail, str) else str(detail)
    except Exception:
        return ""
    text = text.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    text = _KEY_RE.sub("[REDACTED]", text)
    text = text.replace("{", "(").replace("}", ")")
    text = re.sub(r"\s+", " ", text).strip()
    limit = max(16, int(max_len or _MAX_DETAIL))
    if len(text) > limit:
        text = text[: max(0, limit - 3)].rstrip() + "..."
    return text


def new_turn() -> int:
    """Start a new trace turn and bind it to the current thread."""
    global _turn_counter
    with _lock:
        _turn_counter += 1
        turn_id = _turn_counter
    _thread_turn.id = turn_id
    return turn_id


def set_turn(turn_id: int) -> None:
    try:
        _thread_turn.id = int(turn_id)
    except Exception:
        pass


def current_turn_id() -> int:
    return int(getattr(_thread_turn, "id", 0) or 0)


def turn_label(turn_id: int | None = None) -> str:
    tid = int(turn_id) if turn_id is not None else current_turn_id()
    return f"T{tid:03d}" if tid > 0 else "T---"


def trace(event: str, detail: Any = "", *, turn_id: int | None = None) -> str:
    """Emit one millisecond trace line and store it in the recent ring buffer."""
    if not trace_enabled():
        return ""
    ev = str(event or "").strip().upper()
    if ev not in TRACE_EVENTS:
        ev = "ROUTE"
    now = _dt.datetime.now()
    stamp = now.strftime("%H:%M:%S.") + f"{now.microsecond // 1000:03d}"
    label = turn_label(turn_id)
    safe = sanitize_detail(detail)
    line = f"[{stamp}] [{label}] {ev}"
    if safe:
        line += f" {safe}"
    sink = None
    with _lock:
        _recent.append(line)
        sink = _sink
    try:
        if sink is not None:
            sink(line)
        else:
            print(line, flush=True)
    except Exception:
        pass
    return line


def get_recent_traces(limit: int | None = None) -> list[str]:
    with _lock:
        items = list(_recent)
    if limit is not None and limit >= 0:
        items = items[-limit:]
    return items


def clear_recent_traces() -> None:
    with _lock:
        _recent.clear()


def set_sink(sink: Callable[[str], None] | None) -> None:
    """Redirect trace output (useful for tests). Pass None to restore stdout."""
    global _sink
    with _lock:
        _sink = sink


def reset_for_tests() -> None:
    """Reset turn counter, ring buffer, and sink."""
    global _turn_counter, _sink
    with _lock:
        _turn_counter = 0
        _recent.clear()
        _sink = None
    try:
        _thread_turn.id = 0
    except Exception:
        pass


def trace_enabled() -> bool:
    raw = os.getenv("INSANE_TRACE_LOG", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")
