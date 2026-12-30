"""Lightweight stdlib conversational memory for multi-turn PC assistant context.

Maintains a bounded ring buffer of chronological user/assistant turns with
action routes, metadata (opened app, last topic, news headlines, errors),
configurable TTL expiration, and compact formatting for Gemini & intent repair.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable


def _env_int(name: str, default: int, low: int, high: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return max(low, min(high, int(raw)))
    except Exception:
        return default


def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return max(low, min(high, float(raw)))
    except Exception:
        return default


class ConversationMemory:
    """Thread-safe bounded ring buffer with TTL expiry for multi-turn context."""

    def __init__(
        self,
        max_turns: int | None = None,
        ttl_minutes: float | None = None,
        mono_clock: Callable[[], float] | None = None,
        wall_clock: Callable[[], float] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._max_turns = max_turns if max_turns is not None else _env_int("CONVERSATION_MAX_TURNS", 12, 2, 50)
        self._ttl_minutes = (
            float(ttl_minutes)
            if ttl_minutes is not None
            else _env_float("CONVERSATION_TTL_MINUTES", 20.0, 0.01, 240.0)
        )
        self._mono = mono_clock or time.monotonic
        self._wall = wall_clock or time.time
        self._turns: list[dict[str, Any]] = []
        self._last_activity_mono: float = 0.0
        self._pending_slot: dict[str, Any] | None = None
        self._pending_slot_ts: float = 0.0
        self._pending_action: dict[str, Any] | None = None
        self._pending_action_ts: float = 0.0
        self._pending_action_ttl: float = 10.0
        self._pending_reply_ttl: float = 10.0
        self._last_file_path: str = ""

    def _expire_if_stale_locked(self, now_mono: float) -> bool:
        # Short TTL expiry for pending actions (default 10s).
        if self._pending_action is not None and (now_mono - self._pending_action_ts) > self._pending_action_ttl:
            self._pending_action = None
            self._pending_action_ts = 0.0
        if not self._turns or self._last_activity_mono <= 0.0:
            return False
        ttl_sec = max(0.05, self._ttl_minutes * 60.0)
        if (now_mono - self._last_activity_mono) > ttl_sec:
            self._turns.clear()
            self._last_activity_mono = 0.0
            self._pending_slot = None
            self._pending_slot_ts = 0.0
            self._pending_action = None
            self._pending_action_ts = 0.0
            return True
        return False

    def clear(self) -> None:
        with self._lock:
            self._turns.clear()
            self._last_activity_mono = 0.0
            self._pending_slot = None
            self._pending_slot_ts = 0.0
            self._pending_action = None
            self._pending_action_ts = 0.0
            self._last_file_path = ""

    def set_pending_slot(self, slot: dict[str, Any] | None) -> None:
        now_mono = self._mono()
        with self._lock:
            self._pending_slot = dict(slot) if slot else None
            self._pending_slot_ts = now_mono if slot else 0.0
            self._last_activity_mono = now_mono

    def get_pending_slot(self) -> dict[str, Any] | None:
        now_mono = self._mono()
        with self._lock:
            self._expire_if_stale_locked(now_mono)
            return dict(self._pending_slot) if self._pending_slot else None

    def clear_pending_slot(self) -> None:
        with self._lock:
            self._pending_slot = None
            self._pending_slot_ts = 0.0

    # ── Short-TTL pending actions (10s) for follow-up execution ──────────
    def set_pending_action(self, action: dict[str, Any] | None, ttl_seconds: float | None = None) -> None:
        now_mono = self._mono()
        with self._lock:
            self._pending_action = dict(action) if action else None
            self._pending_action_ts = now_mono if action else 0.0
            if ttl_seconds is not None:
                try:
                    self._pending_action_ttl = max(1.0, float(ttl_seconds))
                except Exception:
                    pass
            self._last_activity_mono = now_mono

    def get_pending_action(self) -> dict[str, Any] | None:
        now_mono = self._mono()
        with self._lock:
            self._expire_if_stale_locked(now_mono)
            if self._pending_action is not None:
                if (now_mono - self._pending_action_ts) > self._pending_action_ttl:
                    self._pending_action = None
                    self._pending_action_ts = 0.0
                else:
                    return dict(self._pending_action)
            return None

    def clear_pending_action(self) -> None:
        with self._lock:
            self._pending_action = None
            self._pending_action_ts = 0.0

    def has_recent_pending_reply(self, ttl_seconds: float | None = None) -> bool:
        """True when a pending_action/pending_slot is fresh enough (10s TTL) for wake bypass."""
        now_mono = self._mono()
        ttl = float(ttl_seconds) if ttl_seconds is not None else self._pending_reply_ttl
        with self._lock:
            self._expire_if_stale_locked(now_mono)
            if self._pending_action is not None and (now_mono - self._pending_action_ts) <= min(ttl, self._pending_action_ttl):
                return True
            if self._pending_slot is not None and (now_mono - self._pending_slot_ts) <= ttl:
                return True
            return False

    def set_last_file_path(self, path: str) -> None:
        with self._lock:
            self._last_file_path = str(path or "").strip()

    def get_last_file_path(self) -> str:
        with self._lock:
            return self._last_file_path

    def begin_turn(
        self,
        user_raw: str,
        user_en: str = "",
        lang: str = "en",
        route: str = "unknown",
        meta: dict[str, Any] | None = None,
    ) -> None:
        u_raw = str(user_raw or "").strip()
        u_en = str(user_en or u_raw).strip()
        if not u_raw and not u_en:
            return
        now_mono = self._mono()
        now_wall = self._wall()
        with self._lock:
            self._expire_if_stale_locked(now_mono)
            self._turns.append({
                "timestamp": now_wall,
                "mono_ts": now_mono,
                "user_raw": u_raw,
                "user_en": u_en,
                "lang": str(lang or "en"),
                "assistant_reply": "",
                "route": str(route or "unknown"),
                "meta": dict(meta or {}),
            })
            self._last_activity_mono = now_mono
            if len(self._turns) > self._max_turns:
                self._turns = self._turns[-self._max_turns :]

    def update_current_turn(
        self,
        *,
        user_raw: str | None = None,
        user_en: str | None = None,
        lang: str | None = None,
        assistant_reply: str | None = None,
        route: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        now_mono = self._mono()
        with self._lock:
            self._expire_if_stale_locked(now_mono)
            if not self._turns:
                return
            cur = self._turns[-1]
            if user_raw is not None and str(user_raw).strip():
                cur["user_raw"] = str(user_raw).strip()
            if user_en is not None and str(user_en).strip():
                cur["user_en"] = str(user_en).strip()
            if lang is not None and str(lang).strip():
                cur["lang"] = str(lang).strip()
            if assistant_reply is not None and str(assistant_reply).strip():
                cur["assistant_reply"] = str(assistant_reply).strip()
            if route is not None and str(route).strip():
                cur["route"] = str(route).strip()
            if meta:
                merged = dict(cur.get("meta") or {})
                merged.update(meta)
                cur["meta"] = merged
            self._last_activity_mono = now_mono

    def record_turn(
        self,
        user_raw: str = "",
        user_en: str = "",
        lang: str = "en",
        assistant_reply: str = "",
        route: str = "chat",
        meta: dict[str, Any] | None = None,
    ) -> None:
        u_raw = str(user_raw or "").strip()
        u_en = str(user_en or u_raw).strip()
        a_rep = str(assistant_reply or "").strip()
        if not u_raw and not u_en and not a_rep:
            return
        now_mono = self._mono()
        now_wall = self._wall()
        with self._lock:
            self._expire_if_stale_locked(now_mono)
            if not u_raw and not u_en:
                if self._turns:
                    cur = self._turns[-1]
                    if a_rep:
                        existing = str(cur.get("assistant_reply") or "").strip()
                        cur["assistant_reply"] = a_rep if not existing else f"{existing} {a_rep}".strip()
                    if route and cur.get("route") in ("unknown", ""):
                        cur["route"] = str(route)
                    if meta:
                        merged = dict(cur.get("meta") or {})
                        merged.update(meta)
                        cur["meta"] = merged
                    self._last_activity_mono = now_mono
                return
            self._turns.append({
                "timestamp": now_wall,
                "mono_ts": now_mono,
                "user_raw": u_raw,
                "user_en": u_en,
                "lang": str(lang or "en"),
                "assistant_reply": a_rep,
                "route": str(route or "chat"),
                "meta": dict(meta or {}),
            })
            self._last_activity_mono = now_mono
            if len(self._turns) > self._max_turns:
                self._turns = self._turns[-self._max_turns :]

    def get_turns(self) -> list[dict[str, Any]]:
        now_mono = self._mono()
        with self._lock:
            self._expire_if_stale_locked(now_mono)
            return [
                {
                    **t,
                    "meta": dict(t.get("meta") or {}),
                    "user": t.get("user_raw") or t.get("user_en") or "",
                    "assistant": t.get("assistant_reply") or "",
                }
                for t in self._turns
            ]

    def as_recent_turns(self, limit: int = 6) -> list[dict[str, str]]:
        turns = self.get_turns()
        if limit > 0:
            turns = turns[-limit:]
        return [
            {
                "user": str(t.get("user_raw") or t.get("user_en") or ""),
                "assistant": str(t.get("assistant_reply") or ""),
                "route": str(t.get("route") or ""),
            }
            for t in turns
        ]

    def get_recent_context_dict(self) -> dict[str, Any]:
        turns = self.get_turns()
        last_app = ""
        last_topic = ""
        last_error = ""
        last_failed_cmd = ""
        last_route = ""
        last_headlines: list[str] = []

        if turns:
            last_route = str(turns[-1].get("route") or "")

        for t in reversed(turns):
            route = str(t.get("route") or "")
            meta = t.get("meta") or {}
            if not last_app:
                if meta.get("app"):
                    last_app = str(meta["app"])
                elif route.startswith(("open_app:", "focus_app:")):
                    last_app = route.split(":", 1)[1].strip()
            if not last_topic:
                if meta.get("query"):
                    last_topic = str(meta["query"])
                elif route in ("battery_health", "notes_read", "news", "weather", "daily_briefing", "notifications", "meaning"):
                    last_topic = route
            if not last_headlines and isinstance(meta.get("headlines"), list):
                last_headlines = [str(h) for h in meta["headlines"] if h]
            if not last_error and (route == "error" or meta.get("error")):
                last_error = str(meta.get("error") or t.get("assistant_reply") or "")
                last_failed_cmd = str(meta.get("failed_cmd") or t.get("user_raw") or t.get("user_en") or "")

        return {
            "last_app": last_app,
            "last_topic": last_topic,
            "last_error": last_error,
            "last_failed_cmd": last_failed_cmd,
            "last_route": last_route,
            "last_headlines": last_headlines,
            "last_user_turns": [str(t.get("user_raw") or "") for t in turns[-4:]],
        }

    def format_for_llm(self, max_chars: int = 1400) -> str:
        """Compact chronological context + active PC state capped cleanly."""
        turns = self.get_turns()
        if not turns:
            return ""
        ctx = self.get_recent_context_dict()
        state_bits = []
        if ctx["last_app"]:
            state_bits.append(f"last_app={ctx['last_app']}")
        if ctx["last_topic"]:
            state_bits.append(f"last_topic={ctx['last_topic']}")
        if ctx["last_error"]:
            state_bits.append(f"last_error={ctx['last_error'][:120]}")
        header = ("Active PC context: " + ", ".join(state_bits) + "\n") if state_bits else ""

        lines: list[str] = []
        for t in turns:
            u = str(t.get("user_raw") or t.get("user_en") or "").strip()
            a = str(t.get("assistant_reply") or "").strip()
            r = str(t.get("route") or "chat").strip()
            line = f"[{r}] Ariyan: {u}"
            if a:
                line += f" -> Insane: {a[:180]}"
            lines.append(line)

        # Keep most recent turns fitting cleanly under max_chars
        budget = max(240, max_chars - len(header))
        kept: list[str] = []
        used = 0
        for line in reversed(lines):
            need = len(line) + (1 if kept else 0)
            if used + need > budget and kept:
                break
            kept.append(line[:budget])
            used += need
        kept.reverse()
        return (header + "\n".join(kept)).strip()

    def to_gemini_contents(self, max_turns: int = 10) -> list[dict[str, Any]]:
        """Convert stored turns into Gemini user/model multi-turn contents."""
        turns = self.get_turns()
        if max_turns > 0:
            turns = turns[-max_turns:]
        contents: list[dict[str, Any]] = []
        for t in turns:
            u = str(t.get("user_raw") or t.get("user_en") or "").strip()
            a = str(t.get("assistant_reply") or "").strip()
            if u:
                contents.append({"role": "user", "parts": [{"text": u}]})
            if a:
                contents.append({"role": "model", "parts": [{"text": a}]})
        return contents


_default_memory: ConversationMemory | None = None
_memory_lock = threading.Lock()


def get_conversation_memory() -> ConversationMemory:
    global _default_memory
    with _memory_lock:
        if _default_memory is None:
            _default_memory = ConversationMemory()
        return _default_memory
