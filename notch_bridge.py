"""Lightweight local WebSocket bridge: ws://127.0.0.1:8765/insane-face

Publishes compact JSON state to INSANE-ISLAND:
    {"state": ..., "speaker": ..., "audio_level": ..., "status_text": ...}

Design rules:
- Zero broadcast traffic while idle (only state changes are sent).
- Audio updates during listening/speaking are throttled to ~25 Hz (40ms).
- asyncio/websockets are loaded lazily inside the bridge daemon thread.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from typing import Any

VALID_STATES = ("idle", "ready", "listening", "thinking", "acting", "speaking", "error")
VALID_SPEAKERS = ("none", "user", "assistant")
DEFAULT_PORT = 8765
DEFAULT_PATH = "/insane-face"
ERROR_AUTO_RESET_SECONDS = 1.5


class NotchBridge:
    def __init__(self, host: str = "127.0.0.1", port: int | None = None,
                 path: str = DEFAULT_PATH, throttle_hz: float = 25.0,
                 auto_reset_error: bool = True) -> None:
        self.host = host
        if port is None:
            try:
                port = int(os.getenv("INSANE_BRIDGE_PORT", str(DEFAULT_PORT)))
            except Exception:
                port = DEFAULT_PORT
        self.port = int(port)
        self.path = path if path.startswith("/") else "/" + path
        self.throttle_hz = max(1.0, float(throttle_hz))
        self._audio_interval = 1.0 / self.throttle_hz
        self.auto_reset_error = auto_reset_error

        self._lock = threading.Lock()
        self._state = "idle"
        self._speaker = "none"
        self._audio_level = 0.0
        self._status_text = ""
        self._widgets: dict[str, Any] = {}
        self._last_emit = 0.0
        self._error_timer: threading.Timer | None = None

        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_async: asyncio.Event | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._start_error: str | None = None
        self._clients: set[Any] = set()
        self._client_count = 0

    # ---------- payload / state ----------
    @staticmethod
    def _coerce(state: str, speaker: str | None, audio_level: float | None,
                status_text: str | None) -> tuple[str, str, float, str]:
        st = str(state or "idle").strip().lower()
        if st not in VALID_STATES:
            st = "idle"
        if speaker is None:
            sp = "user" if st == "listening" else "assistant" if st == "speaking" else "none"
        else:
            sp = str(speaker).strip().lower()
            if sp not in VALID_SPEAKERS:
                sp = "none"
        try:
            lvl = 0.0 if audio_level is None else float(audio_level)
        except Exception:
            lvl = 0.0
        lvl = round(max(0.0, min(1.0, lvl)), 3)
        if st in ("idle", "ready", "thinking", "acting", "error"):
            # Non-speaking/quiet states never carry residual energy.
            if st != "listening":
                lvl = 0.0
        txt = "" if status_text is None else str(status_text).strip()[:120]
        return st, sp, lvl, txt

    @staticmethod
    def _sanitize_widgets(widgets: dict[str, Any] | None) -> dict[str, Any]:
        if not isinstance(widgets, dict) or not widgets:
            return {}
        clean: dict[str, Any] = {}
        timer = widgets.get("timer")
        if isinstance(timer, dict):
            try:
                rem = max(0, int(timer.get("remaining_sec", 0)))
                lbl = str(timer.get("label") or "Timer").strip()[:32]
                clean["timer"] = {"remaining_sec": rem, "label": lbl}
            except Exception:
                pass
        alarm = widgets.get("alarm")
        if isinstance(alarm, dict):
            tstr = str(alarm.get("target_time") or "").strip()[:24]
            if tstr:
                lbl = str(alarm.get("label") or "Alarm").strip()[:32]
                clean["alarm"] = {"target_time": tstr, "label": lbl}
        if "volume_pct" in widgets and widgets["volume_pct"] is not None:
            try:
                clean["volume_pct"] = max(0, min(100, int(widgets["volume_pct"])))
            except Exception:
                pass
        thermal = widgets.get("thermal")
        if isinstance(thermal, dict):
            t_out: dict[str, Any] = {}
            if thermal.get("cpu_c") is not None:
                try:
                    t_out["cpu_c"] = round(float(thermal["cpu_c"]), 1)
                except Exception:
                    pass
            if thermal.get("battery_pct") is not None:
                try:
                    t_out["battery_pct"] = max(0, min(100, int(thermal["battery_pct"])))
                except Exception:
                    pass
            if "alert" in thermal:
                t_out["alert"] = bool(thermal["alert"])
            if t_out:
                clean["thermal"] = t_out
        return clean

    def _build_payload_locked(self) -> dict[str, Any]:
        p: dict[str, Any] = {
            "state": self._state,
            "speaker": self._speaker,
            "audio_level": self._audio_level,
            "status_text": self._status_text,
        }
        if self._widgets:
            p["widgets"] = json.loads(json.dumps(self._widgets))
        return p

    def payload(self) -> dict[str, Any]:
        with self._lock:
            return self._build_payload_locked()

    @staticmethod
    def _encode(payload: dict[str, Any]) -> str:
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)

    def set_state(self, state: str, speaker: str | None = None,
                  audio_level: float | None = None, status_text: str | None = None,
                  widgets: dict[str, Any] | None = None,
                  force: bool = False) -> bool:
        """Update state; returns True when a broadcast was scheduled."""
        st, sp, lvl, txt = self._coerce(state, speaker, audio_level, status_text)
        now = time.monotonic()
        emit = False
        with self._lock:
            next_widgets = self._widgets if widgets is None else self._sanitize_widgets(widgets)
            widgets_changed = (next_widgets != self._widgets)
            state_changed = (
                st != self._state or sp != self._speaker
                or txt != self._status_text or widgets_changed
            )
            audio_active = st in ("listening", "speaking")
            if force or state_changed:
                emit = True
            elif audio_active:
                if (now - self._last_emit) >= self._audio_interval - 0.001:
                    emit = True
            if emit:
                self._state, self._speaker = st, sp
                self._audio_level, self._status_text = lvl, txt
                self._widgets = next_widgets
                self._last_emit = now
                payload = self._build_payload_locked()
            else:
                payload = None

            if st == "error" and self.auto_reset_error:
                if self._error_timer is not None:
                    self._error_timer.cancel()
                self._error_timer = threading.Timer(
                    ERROR_AUTO_RESET_SECONDS, self._auto_reset_error)
                self._error_timer.daemon = True
                self._error_timer.start()
            elif st != "error" and self._error_timer is not None:
                self._error_timer.cancel()
                self._error_timer = None

        if emit and payload is not None:
            self._broadcast_threadsafe(payload)
            return True
        return False

    def set_widgets(self, widgets: dict[str, Any] | None) -> bool:
        """Replace active widgets while preserving current assistant state."""
        with self._lock:
            st, sp, lvl, txt = self._state, self._speaker, self._audio_level, self._status_text
        return self.set_state(st, speaker=sp, audio_level=lvl, status_text=txt,
                              widgets=widgets if widgets is not None else {})

    def update_widget(self, key: str, value: Any | None) -> bool:
        """Set or clear a single live widget ('timer', 'alarm', 'volume_pct', 'thermal')."""
        with self._lock:
            merged = dict(self._widgets)
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
            st, sp, lvl, txt = self._state, self._speaker, self._audio_level, self._status_text
        return self.set_state(st, speaker=sp, audio_level=lvl, status_text=txt, widgets=merged)

    def _auto_reset_error(self) -> None:
        with self._lock:
            if self._state != "error":
                return
            self._error_timer = None
        self.set_state("idle", speaker="none", audio_level=0.0, status_text="")

    def _current_json(self) -> str:
        return self._encode(self.payload())

    # ---------- server thread ----------
    def start(self, wait: bool = True, timeout: float = 5.0) -> "NotchBridge":
        if self._thread and self._thread.is_alive():
            return self
        self._ready.clear()
        self._start_error = None
        self._thread = threading.Thread(target=self._thread_main,
                                        name="insane-notch-bridge", daemon=True)
        self._thread.start()
        if wait and not self._ready.wait(timeout):
            raise RuntimeError("notch bridge start timed out")
        if self._start_error:
            raise RuntimeError(self._start_error)
        return self

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._serve())
        except Exception as exc:
            self._start_error = f"{type(exc).__name__}: {exc}"
            self._ready.set()

    async def _serve(self) -> None:
        # Lazy import: websockets is only loaded when the bridge actually starts.
        from websockets.asyncio.server import serve

        self._loop = asyncio.get_running_loop()
        self._stop_async = asyncio.Event()
        try:
            async with serve(self._handle_client, self.host, self.port,
                             ping_interval=20, ping_timeout=20) as server:
                try:
                    sockets = getattr(server, "sockets", None) or []
                    if sockets:
                        self.port = int(sockets[0].getsockname()[1])
                except Exception:
                    pass
                self._ready.set()
                await self._stop_async.wait()
        finally:
            self._clients.clear()
            self._client_count = 0

    async def _handle_client(self, websocket: Any) -> None:
        try:
            request = getattr(websocket, "request", None)
            req_path = getattr(request, "path", "") if request is not None else ""
            if not (req_path == self.path or req_path.startswith(self.path + "?")):
                await websocket.close(code=1008, reason="unsupported path")
                return
            self._clients.add(websocket)
            self._client_count = len(self._clients)
            current = self.payload()
            # Never emit idle chatter; only seed active state or active widgets on connect.
            if (
                current["state"] != "idle"
                or current["speaker"] != "none"
                or current["audio_level"] > 0
                or current.get("widgets")
            ):
                await websocket.send(self._encode(current))
            await websocket.wait_closed()
        except Exception:
            pass
        finally:
            self._clients.discard(websocket)
            self._client_count = len(self._clients)

    async def _broadcast(self, payload: dict[str, Any]) -> None:
        if not self._clients:
            return
        text = self._encode(payload)
        dead = []
        for ws in list(self._clients):
            try:
                await ws.send(text)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._clients.discard(ws)
            try:
                await ws.close()
            except Exception:
                pass
        self._client_count = len(self._clients)

    def _broadcast_threadsafe(self, payload: dict[str, Any]) -> None:
        if self._client_count <= 0:
            return
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._broadcast(payload), loop)
        except Exception:
            pass

    def stop(self) -> None:
        with self._lock:
            if self._error_timer is not None:
                self._error_timer.cancel()
                self._error_timer = None
        loop, stop_async = self._loop, self._stop_async
        if loop is not None and stop_async is not None:
            try:
                loop.call_soon_threadsafe(stop_async.set)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        self._loop = None
        self._stop_async = None


_default_bridge: NotchBridge | None = None
_default_lock = threading.Lock()


def get_bridge() -> NotchBridge | None:
    return _default_bridge


def start_bridge(port: int | None = None) -> NotchBridge:
    global _default_bridge
    with _default_lock:
        if _default_bridge is not None:
            return _default_bridge
        bridge = NotchBridge(port=port)
        bridge.start()
        _default_bridge = bridge
        return bridge


def stop_bridge() -> None:
    global _default_bridge
    with _default_lock:
        if _default_bridge is not None:
            _default_bridge.stop()
            _default_bridge = None


def set_assistant_state(state: str, speaker: str | None = None,
                        audio_level: float | None = None,
                        status_text: str | None = None,
                        widgets: dict[str, Any] | None = None) -> bool:
    bridge = get_bridge()
    if bridge is None:
        return False
    return bridge.set_state(state, speaker=speaker, audio_level=audio_level,
                            status_text=status_text, widgets=widgets)


def set_assistant_widget(key: str, value: Any | None) -> bool:
    bridge = get_bridge()
    if bridge is None:
        return False
    return bridge.update_widget(key, value)
