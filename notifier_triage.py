"""Optional, lazy Windows Toast Notification Reader & Hinglish Announcer.

Monitors ``%LOCALAPPDATA%\\Microsoft\\Windows\\Notifications\\wpndatabase.db``
(and its ``-wal`` journal) on a lightweight background daemon thread using
Python stdlib ``sqlite3`` and ``xml.etree.ElementTree`` (zero extra packages).

Honest Windows platform boundary:
- Windows toast listeners / ``wpndatabase.db`` can ONLY read desktop toast
  notifications emitted to Windows Notification Center on this PC.
- Windows CANNOT scrape private WhatsApp or Instagram threads when toast
  notifications are disabled, muted, or phone-only.

Safe no-op guarantee:
- Importing this module runs no DB queries, audio probes, or background threads.
- If ``wpndatabase.db`` is missing or locked/unreadable, ``start()`` returns
  ``False`` or handles lock errors cleanly without interrupting Windows.
"""
from __future__ import annotations

from collections import deque
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Callable
import xml.etree.ElementTree as ET

_CODER_APP_HINTS = (
    "antigravity",
    "claude",
    "codex",
    "opencode",
    "cursor",
    "vscode",
    "visual studio code",
    "windsurf",
    "copilot",
    "github",
    "windowsterminal",
    "powershell",
    "pwsh",
)
_CODER_TEXT_HINTS = (
    "coding agent",
    "agent finished",
    "build finished",
    "task finished",
    "build completed",
    "task completed",
)
_WHATSAPP_HINTS = ("whatsapp",)
_INSTAGRAM_HINTS = ("instagram",)
_DISCORD_HINTS = ("discord",)
_PHONE_LINK_HINTS = ("yourphone", "phonelink", "phone link")
_BLUETOOTH_AUDIO_HINTS = (
    "bluetooth",
    "headset",
    "hands-free",
    "airpods",
    "buds",
    "earbuds",
    "triggr",
    "sony wh",
    "bose",
    "jbl",
    "boat",
    "tws",
    "wireless",
)

DEFAULT_WPN_DB_PATH = os.path.join(
    os.environ.get("LOCALAPPDATA", ""),
    "Microsoft",
    "Windows",
    "Notifications",
    "wpndatabase.db",
)

PLATFORM_BOUNDARY_NOTE = (
    "Windows can only summarize desktop toast notifications it receives; "
    "private WhatsApp/Instagram threads cannot be read if toasts are disabled or phone-only."
)

_ACTIVE_LISTENER: "NotificationTriageListener | None" = None
_ACTIVE_LOCK = threading.Lock()


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _short_clean(text: str, limit: int = 90) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 3)].rstrip() + "..."


def _notch_badge(text: str, limit: int = 12) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 3)].rstrip() + "..."

_WA_GENERIC_SENDERS = frozenset({
    "whatsapp",
    "whatsapp business",
    "whatsapp business api",
    "whatsapp messenger",
})
_WA_DEDUP_WINDOW_SEC = 30.0
_SPEAK_MIN_INTERVAL_SEC = 8.0


def _norm_wa_text(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    return cleaned.strip(" \t\r\n:;,.!?-–—\"'")


def _is_generic_whatsapp_sender(sender: str) -> bool:
    norm = _norm_wa_text(sender)
    return not norm or norm in _WA_GENERIC_SENDERS


def _whatsapp_snippets(sender: str, body: str) -> list[tuple[str, str]]:
    """Return normalized (sender, message) pairs for WhatsApp dedup."""
    sender_norm = _norm_wa_text(sender)
    body_raw = str(body or "")
    if _is_generic_whatsapp_sender(sender):
        pairs: list[tuple[str, str]] = []
        pieces = [p.strip() for p in re.split(r"[\r\n]+", body_raw) if p.strip()]
        for piece in pieces:
            parts = [
                p.strip()
                for p in re.split(r"(?:^|\s)(?=[A-Z][\w.'()\- ]{0,40}:\s)", piece)
                if p.strip()
            ]
            for part in parts:
                match = re.match(r"^(.{1,60}?)\s*:\s*(.*)$", part)
                if match:
                    s_norm = _norm_wa_text(match.group(1))
                    b_norm = _norm_wa_text(match.group(2))
                    if s_norm or b_norm:
                        pairs.append((s_norm, b_norm))
                else:
                    b_norm = _norm_wa_text(part)
                    if b_norm:
                        pairs.append(("", b_norm))
        if not pairs:
            b_norm = _norm_wa_text(body_raw)
            if b_norm:
                pairs.append(("", b_norm))
        return pairs
    b_norm = _norm_wa_text(body_raw)
    if sender_norm or b_norm:
        return [(sender_norm, b_norm)]
    return []


def friendly_app_name(app_id: str) -> str:
    low = str(app_id or "").lower()
    if "whatsapp" in low:
        return "WhatsApp"
    if "instagram" in low:
        return "Instagram"
    if "discord" in low:
        return "Discord"
    if "yourphone" in low or "phonelink" in low:
        return "Phone Link"
    if "antigravity" in low:
        return "Antigravity"
    if "opencode" in low:
        return "OpenCode"
    if "vscode" in low or "visual studio code" in low:
        return "VS Code"
    if "cursor" in low:
        return "Cursor"
    if "claude" in low:
        return "Claude"
    if "codex" in low:
        return "Codex"
    if "windowsterminal" in low or "terminal" in low:
        return "Terminal"
    if "powershell" in low or "pwsh" in low:
        return "PowerShell"
    if "chrome" in low:
        return "Chrome"
    if "edge" in low or "msedge" in low:
        return "Edge"
    if "brave" in low:
        return "Brave"
    raw = str(app_id or "").strip()
    if "!" in raw:
        raw = raw.split("!", 1)[0]
    if "." in raw:
        raw = raw.rsplit(".", 1)[-1]
    return _short_clean(raw or "System", 24)


def is_bluetooth_audio_connected() -> bool:
    """Best-effort check whether a Bluetooth headset/audio device is active."""
    try:
        import sounddevice as sd
        default_dev = getattr(sd.default, "device", None)
        devices = sd.query_devices()
        check_indices = []
        if isinstance(default_dev, (list, tuple)):
            for idx in default_dev:
                if isinstance(idx, int) and 0 <= idx < len(devices):
                    check_indices.append(idx)
        for idx in check_indices:
            name = str(devices[idx].get("name") or "").lower()
            if any(h in name for h in _BLUETOOTH_AUDIO_HINTS):
                return True
        for d in devices:
            if int(d.get("max_output_channels", 0)) > 0:
                name = str(d.get("name") or "").lower()
                if "hands-free" in name or "bthhfenum" in name:
                    return True
    except Exception:
        pass
    return False


def parse_toast_payload(payload: bytes | str | None) -> tuple[str, str]:
    """Parse Windows toast XML `<text>` elements into `(sender_or_chat, message_body)`."""
    if payload is None:
        return "", ""
    if isinstance(payload, (bytes, bytearray, memoryview)):
        raw_bytes = bytes(payload)
        try:
            xml_text = raw_bytes.decode("utf-8", errors="ignore")
        except Exception:
            xml_text = raw_bytes.decode("latin-1", errors="ignore")
    else:
        xml_text = str(payload)
    xml_text = xml_text.replace("\x00", "").strip()
    if not xml_text:
        return "", ""

    texts: list[str] = []
    try:
        root = ET.fromstring(xml_text)
        binding_texts: list[str] = []
        all_texts: list[str] = []
        for elem in root.iter():
            tag = elem.tag.rsplit("}", 1)[-1].lower()
            if tag == "binding":
                for child in elem.iter():
                    if child.tag.rsplit("}", 1)[-1].lower() == "text":
                        txt = re.sub(r"\s+", " ", "".join(child.itertext())).strip()
                        if txt:
                            binding_texts.append(txt)
            elif tag == "text":
                txt = re.sub(r"\s+", " ", "".join(elem.itertext())).strip()
                if txt:
                    all_texts.append(txt)
        texts = binding_texts or all_texts
    except ET.ParseError:
        for match in re.findall(r"<text[^>]*>(.*?)</text>", xml_text, flags=re.IGNORECASE | re.DOTALL):
            clean = re.sub(r"<[^>]+>", " ", match)
            clean = re.sub(r"\s+", " ", clean).strip()
            if clean:
                texts.append(clean)

    if not texts:
        return "", ""
    sender_or_chat = _short_clean(texts[0], 64)
    message_body = _short_clean(" ".join(texts[1:]), 110) if len(texts) > 1 else ""
    return sender_or_chat, message_body


def _resolve_language(language: str | None) -> str:
    raw = (language if language is not None else os.getenv("TRIAGE_LANGUAGE", "hinglish")).strip().lower()
    if raw in ("en", "english"):
        return "en"
    return "hinglish"


def classify_notification(
    app_id: str,
    title: str = "",
    body: str = "",
    mute_instagram: bool | None = None,
    language: str | None = None,
) -> dict[str, Any]:
    """Classify an incoming Windows toast into whatsapp / coder / instagram / discord / phone / system."""
    if mute_instagram is None:
        mute_instagram = _env_bool("TRIAGE_MUTE_INSTAGRAM", False)
    lang = _resolve_language(language)
    is_hi = lang != "en"

    app_name = friendly_app_name(app_id)
    app_low = str(app_id or "").lower()
    title_clean = _short_clean(title, 56)
    body_clean = _short_clean(body, 96)
    combined = f"{app_low} {title_clean.lower()} {body_clean.lower()}"

    # App identity takes priority for messaging platforms so chats mentioning
    # IDE/terminal words aren't misrouted as coding-agent completions.
    if any(h in app_low for h in _WHATSAPP_HINTS) or (
        app_low in ("", "chrome", "msedge", "edge", "brave") and "whatsapp" in combined
    ):
        sender = title_clean or "someone"
        if is_hi:
            summary = (
                f"Ariyan, WhatsApp pe {sender} chat se naya message aaya hai: {body_clean}"
                if body_clean
                else f"Ariyan, WhatsApp pe {sender} chat se naya message aaya hai."
            )
        else:
            summary = f"WhatsApp from {sender}: {body_clean or 'sent a new message'}"
        return {
            "category": "whatsapp",
            "app_name": "WhatsApp",
            "speak": True,
            "summary": summary,
            "notch_status": _notch_badge(f"WA: {sender}"),
        }

    if any(h in app_low for h in _INSTAGRAM_HINTS) or (
        app_low in ("", "chrome", "msedge", "edge", "brave") and "instagram" in combined
    ):
        if mute_instagram:
            return {
                "category": "instagram",
                "app_name": "Instagram",
                "speak": False,
                "summary": "",
                "notch_status": "",
            }
        if "like" in combined:
            one_liner = (
                "Instagram pe kisi ne aapki reel like ki hai"
                if is_hi
                else "Instagram: Someone liked your reel."
            )
            badge = "IG: Like"
        elif "comment" in combined:
            one_liner = (
                f"Instagram pe {title_clean or 'kisi'} ne comment kiya hai: {body_clean}".rstrip(": ")
                if is_hi
                else f"Instagram comment from {title_clean or 'someone'}."
            )
            badge = "IG: Reply"
        elif "follow" in combined:
            one_liner = (
                "Instagram pe naya follower aaya hai."
                if is_hi
                else "Instagram: You have a new follower."
            )
            badge = "IG: Follow"
        else:
            if is_hi:
                if title_clean and body_clean:
                    one_liner = f"Instagram pe {title_clean}: {body_clean}"
                else:
                    one_liner = f"Instagram pe {body_clean or title_clean or 'naya notification hai'}"
            else:
                one_liner = f"Instagram: {body_clean or title_clean or 'new activity'}."
            badge = "IG: Alert"
        return {
            "category": "instagram",
            "app_name": "Instagram",
            "speak": True,
            "summary": one_liner,
            "notch_status": _notch_badge(badge),
        }

    if any(h in app_low for h in _CODER_APP_HINTS) or any(h in combined for h in _CODER_TEXT_HINTS):
        is_error = any(w in combined for w in ("error", "failed", "blocked", "exception"))
        if is_error:
            detail = body_clean or title_clean
            summary = (
                f"Tumhare coding agent mein issue aaya hai: {detail}. Check karna hai?"
                if is_hi
                else f"Your coding agent hit an issue: {detail}. Want me to check?"
            )
            badge = "Coder Err"
        else:
            summary = (
                "Tumhare coding agent ka kaam complete ho gaya hai, check karna hai?"
                if is_hi
                else "Your coding agent finished its work — want me to check?"
            )
            badge = "Coder Done"
        return {
            "category": "coder",
            "app_name": app_name if app_name != "System" else "Coding Agent",
            "speak": True,
            "summary": summary,
            "notch_status": badge,
        }

    if any(h in app_low for h in _DISCORD_HINTS):
        sender = title_clean or "Discord"
        msg = body_clean or ("naya message aaya hai" if is_hi else "new message")
        summary = f"Discord pe {sender}: {msg}" if is_hi else f"Discord from {sender}: {msg}"
        return {
            "category": "discord",
            "app_name": "Discord",
            "speak": True,
            "summary": summary,
            "notch_status": _notch_badge(f"DC: {sender}"),
        }

    if any(h in app_low for h in _PHONE_LINK_HINTS):
        sender = title_clean or "Phone"
        msg = body_clean or ("naya notification hai" if is_hi else "new notification")
        summary = f"Phone Link pe {sender}: {msg}" if is_hi else f"Phone Link from {sender}: {msg}"
        return {
            "category": "phone_link",
            "app_name": "Phone Link",
            "speak": True,
            "summary": summary,
            "notch_status": "Phone Link",
        }

    if any(w in combined for w in ("battery", "thermal", "critical", "restart", "error", "warning")):
        detail = title_clean or body_clean
        summary = f"System alert: {detail}." if is_hi else f"System notice: {detail}."
        return {
            "category": "system",
            "app_name": app_name,
            "speak": bool(detail),
            "summary": summary if detail else "",
            "notch_status": "Sys Alert",
        }

    brief = f"{app_name}: {title_clean} - {body_clean}".strip(" :-") if (title_clean or body_clean) else ""
    return {
        "category": "system",
        "app_name": app_name,
        "speak": False,
        "summary": brief,
        "notch_status": "",
    }


def _stat_tuple(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (-1, -1)


def _db_signature(db_path: Path) -> tuple[tuple[int, int], tuple[int, int]]:
    wal_path = Path(str(db_path) + "-wal")
    return (_stat_tuple(db_path), _stat_tuple(wal_path))


def _connect_readonly(db_path: Path, timeout: float = 0.5) -> sqlite3.Connection:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=timeout, check_same_thread=False)


class NotificationTriageListener:
    """Lightweight read-only Windows ``wpndatabase.db`` toast watcher + Hinglish announcer."""

    def __init__(
        self,
        speak_fn: Callable[[str], None] | None = None,
        require_bluetooth: bool | None = None,
        poll_interval: float = 1.5,
        db_path: str | Path | None = None,
        language: str | None = None,
        mute_instagram: bool | None = None,
        notch_status_fn: Callable[[str], None] | None = None,
        can_announce_fn: Callable[[], bool] | None = None,
        dedup_window_sec: float = 15.0,
        ring_buffer_size: int = 10,
        clock_fn: Callable[[], float] | None = None,
        wa_dedup_window_sec: float = _WA_DEDUP_WINDOW_SEC,
        min_speak_interval_sec: float = _SPEAK_MIN_INTERVAL_SEC,
    ) -> None:
        self.speak_fn = speak_fn
        self.require_bluetooth = (
            _env_bool("TRIAGE_ONLY_ON_BLUETOOTH", False)
            if require_bluetooth is None
            else bool(require_bluetooth)
        )
        self.poll_interval = max(0.05, float(poll_interval))
        resolved_db = db_path if db_path is not None else (os.getenv("WPN_DB_PATH") or DEFAULT_WPN_DB_PATH)
        self.db_path = Path(resolved_db) if resolved_db else Path("")
        self.language = language
        self.mute_instagram = mute_instagram
        self.notch_status_fn = notch_status_fn
        self.can_announce_fn = can_announce_fn
        self.dedup_window_sec = max(0.0, float(dedup_window_sec))
        self.wa_dedup_window_sec = max(0.0, float(wa_dedup_window_sec))
        self.speak_rate_limit_sec = max(0.0, float(min_speak_interval_sec))
        self._clock = clock_fn or time.monotonic

        self.available = False
        self.reason = "not started"
        self.sql_query_count = 0
        self._last_id = 0
        self._last_sig: tuple[tuple[int, int], tuple[int, int]] | None = None
        self._seen_ids: set[int] = set()
        self._recent_dedup: dict[tuple[str, str, str], float] = {}
        self._wa_recent_keys: dict[tuple[str, str], float] = {}
        self._wa_recent_snippets: dict[str, float] = {}
        self._last_spoken_at: float | None = None
        self._recent: deque[dict[str, Any]] = deque(maxlen=max(1, int(ring_buffer_size)))
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _prune_whatsapp_locked(self, now: float) -> None:
        cutoff = now - self.wa_dedup_window_sec
        if self._wa_recent_keys:
            self._wa_recent_keys = {
                k: ts for k, ts in self._wa_recent_keys.items() if ts > cutoff
            }
        if self._wa_recent_snippets:
            self._wa_recent_snippets = {
                k: ts for k, ts in self._wa_recent_snippets.items() if ts > cutoff
            }

    def _whatsapp_duplicate_locked(self, sender: str, body: str, now: float) -> bool:
        if self.wa_dedup_window_sec <= 0.0:
            return False
        self._prune_whatsapp_locked(now)
        cutoff = now - self.wa_dedup_window_sec
        for s_norm, b_norm in _whatsapp_snippets(sender, body):
            if b_norm:
                ts = self._wa_recent_snippets.get(b_norm)
                if ts is not None and ts > cutoff:
                    return True
            key = (s_norm, b_norm)
            ts = self._wa_recent_keys.get(key)
            if ts is not None and ts > cutoff:
                return True
        return False

    def _remember_whatsapp_locked(self, sender: str, body: str, now: float) -> None:
        if self.wa_dedup_window_sec <= 0.0:
            return
        self._prune_whatsapp_locked(now)
        for s_norm, b_norm in _whatsapp_snippets(sender, body):
            if b_norm:
                self._wa_recent_snippets[b_norm] = now
            if s_norm or b_norm:
                self._wa_recent_keys[(s_norm, b_norm)] = now

    def recent_notifications(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._recent)

    def last_notification(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._recent[-1]) if self._recent else None

    def format_last_notification(self, lang: str | None = None) -> str:
        item = self.last_notification()
        is_hi = _resolve_language(lang if lang is not None else self.language) != "en"
        if not item:
            return (
                "Startup ke baad se koi naya notification nahi aaya hai."
                if is_hi
                else "No new notifications have arrived since startup."
            )
        summary = str(item.get("summary") or "").strip()
        if summary:
            return summary
        app_name = str(item.get("app_name") or "App")
        sender = str(item.get("sender") or "").strip()
        body = str(item.get("body") or "").strip()
        detail = ": ".join(p for p in (sender, body) if p)
        if is_hi:
            return f"Last notification {app_name} se tha: {detail}" if detail else f"Last notification {app_name} se tha."
        return f"Last notification was from {app_name}: {detail}" if detail else f"Last notification was from {app_name}."

    def _wait_until_clear_to_announce(self, max_wait: float = 8.0) -> bool:
        if self.can_announce_fn is None:
            return True
        deadline = time.monotonic() + max_wait
        while not self._stop_event.is_set():
            try:
                if self.can_announce_fn():
                    return True
            except Exception:
                return True
            if time.monotonic() >= deadline:
                return False
            self._stop_event.wait(0.2)
        return False

    def ingest_notification(
        self,
        app_id: str,
        title: str = "",
        body: str = "",
        notif_id: int | None = None,
        force_bluetooth: bool | None = None,
    ) -> dict[str, Any]:
        """Classify a notification, deduplicate, store in ring buffer, and speak (rate-limited)."""
        now = float(self._clock())
        sender_clean = _short_clean(title, 64)
        body_clean = _short_clean(body, 110)
        app_name = friendly_app_name(app_id)
        dedup_key = (app_name.lower(), sender_clean.lower(), body_clean.lower())

        with self._lock:
            if notif_id is not None:
                if notif_id in self._seen_ids:
                    return {"category": "duplicate", "speak": False, "summary": "", "notch_status": ""}
                self._seen_ids.add(notif_id)
                if len(self._seen_ids) > 500:
                    self._seen_ids = set(list(self._seen_ids)[-200:])

            # Prune expired dedup keys and check 15s window.
            cutoff = now - max(60.0, self.dedup_window_sec * 4.0)
            if len(self._recent_dedup) > 64:
                self._recent_dedup = {k: ts for k, ts in self._recent_dedup.items() if ts >= cutoff}
            prev_ts = self._recent_dedup.get(dedup_key)
            if prev_ts is not None and (now - prev_ts) < self.dedup_window_sec:
                return {"category": "duplicate", "speak": False, "summary": "", "notch_status": ""}

        result = classify_notification(
            app_id,
            title,
            body,
            mute_instagram=self.mute_instagram,
            language=self.language,
        )
        if result.get("category") == "whatsapp":
            with self._lock:
                if self._whatsapp_duplicate_locked(sender_clean, body_clean, now):
                    return {"category": "duplicate", "speak": False, "summary": "", "notch_status": ""}

        bt_ok = (
            force_bluetooth
            if force_bluetooth is not None
            else (True if not self.require_bluetooth else is_bluetooth_audio_connected())
        )
        result["bluetooth_active"] = bt_ok

        rate_limited = False
        with self._lock:
            if result.get("category") == "whatsapp" and (not result["speak"] or bt_ok):
                self._remember_whatsapp_locked(sender_clean, body_clean, now)
            if not result["speak"] or bt_ok:
                self._recent_dedup[dedup_key] = now
            will_speak = bool(result["speak"] and bt_ok and self.speak_fn is not None)
            if will_speak and self.speak_rate_limit_sec > 0.0:
                last_spoken = self._last_spoken_at
                if last_spoken is not None and (now - last_spoken) < self.speak_rate_limit_sec:
                    will_speak = False
                    rate_limited = True
                else:
                    self._last_spoken_at = now
            if result.get("summary") or sender_clean or body_clean:
                self._recent.append({
                    "id": notif_id,
                    "app_id": app_id,
                    "app_name": result.get("app_name") or app_name,
                    "category": result.get("category", "system"),
                    "sender": sender_clean,
                    "body": body_clean,
                    "summary": result.get("summary", ""),
                    "notch_status": result.get("notch_status", ""),
                    "spoken": will_speak,
                    "timestamp": now,
                })

        result["rate_limited"] = rate_limited
        result["spoken"] = will_speak
        if result["speak"] and bt_ok:
            if self.notch_status_fn is not None and result.get("notch_status"):
                try:
                    self.notch_status_fn(str(result["notch_status"])[:12])
                except Exception:
                    pass
            if will_speak and self.speak_fn is not None and self._wait_until_clear_to_announce():
                try:
                    self.speak_fn(result["summary"])
                except Exception:
                    pass
        return result

    def _read_max_id(self) -> int | None:
        conn: sqlite3.Connection | None = None
        try:
            conn = _connect_readonly(self.db_path, timeout=0.5)
            self.sql_query_count += 1
            row = conn.execute("SELECT COALESCE(MAX(Id), 0) FROM Notification").fetchone()
            return int(row[0] or 0) if row else 0
        except (sqlite3.Error, OSError):
            return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def poll_once(self) -> int:
        """Check mtime/size of wpndatabase.db(+wal); run read-only SQL only on change."""
        if not self.db_path or not self.db_path.is_file():
            return 0
        sig = _db_signature(self.db_path)
        if self._last_sig is not None and sig == self._last_sig:
            return 0

        if self._last_sig is None and self._last_id == 0:
            base_id = self._read_max_id()
            if base_id is None:
                return 0
            self._last_id = base_id
            self._last_sig = sig
            return 0

        conn: sqlite3.Connection | None = None
        processed = 0
        try:
            conn = _connect_readonly(self.db_path, timeout=0.5)
            self.sql_query_count += 1
            rows = conn.execute(
                "SELECT n.Id, COALESCE(n.Type, ''), n.Payload, COALESCE(h.PrimaryId, '') "
                "FROM Notification n "
                "LEFT JOIN NotificationHandler h ON n.HandlerId = h.RecordId "
                "WHERE n.Id > ? "
                "ORDER BY n.Id ASC",
                (self._last_id,),
            ).fetchall()
            self._last_sig = sig
        except (sqlite3.Error, OSError):
            return 0
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        for nid_raw, ntype, payload, primary_id in rows:
            nid = int(nid_raw or 0)
            if nid > self._last_id:
                self._last_id = nid
            type_low = str(ntype or "").strip().lower()
            if type_low and type_low != "toast":
                continue
            sender, body = parse_toast_payload(payload)
            if not sender and not body:
                continue
            self.ingest_notification(str(primary_id or ""), sender, body, notif_id=nid)
            processed += 1
        return processed

    def start(self) -> bool:
        """Start monitoring wpndatabase.db in read-only mode (safe no-op if DB missing)."""
        global _ACTIVE_LISTENER
        if not self.db_path or not self.db_path.is_file():
            self.available = False
            self.reason = (
                f"Windows notification DB not found: {self.db_path} (safe no-op). "
                + PLATFORM_BOUNDARY_NOTE
            )
            return False

        if self._thread and self._thread.is_alive():
            return True

        base_id = self._read_max_id()
        if base_id is not None:
            self._last_id = base_id
            self._last_sig = _db_signature(self.db_path)

        with _ACTIVE_LOCK:
            _ACTIVE_LISTENER = self

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop, name="insane-notif-triage", daemon=True
        )
        self._thread.start()
        self.available = True
        self.reason = f"wpndatabase.db watcher running (baseline_id={self._last_id})"
        return True

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            self._stop_event.wait(self.poll_interval)
            if self._stop_event.is_set():
                break
            try:
                self.poll_once()
            except Exception:
                pass

    def stop(self) -> None:
        global _ACTIVE_LISTENER
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        with _ACTIVE_LOCK:
            if _ACTIVE_LISTENER is self:
                _ACTIVE_LISTENER = None


def get_active_listener() -> NotificationTriageListener | None:
    with _ACTIVE_LOCK:
        return _ACTIVE_LISTENER


def get_last_notification() -> dict[str, Any] | None:
    listener = get_active_listener()
    return listener.last_notification() if listener is not None else None


def format_last_notification_reply(lang: str | None = None) -> str:
    listener = get_active_listener()
    if listener is None:
        is_hi = _resolve_language(lang) != "en"
        return (
            "Notification monitoring abhi active nahi hai."
            if is_hi
            else "Notification monitoring is not active right now."
        )
    return listener.format_last_notification(lang=lang)


def _filetime_to_epoch(arrival_time: Any) -> float | None:
    try:
        ft = int(arrival_time or 0)
        if ft <= 116444736000000000:
            return None
        return (ft - 116444736000000000) / 10_000_000.0
    except Exception:
        return None


def scan_recent_wpn_notifications(
    db_path: str | Path | None = None,
    limit: int = 12,
    recent_window_sec: float = 1800.0,
    language: str | None = None,
    now_epoch: float | None = None,
) -> list[dict[str, Any]]:
    """On-demand read-only scan of wpndatabase.db for recent toast notifications."""
    target = Path(db_path) if db_path is not None else Path(os.getenv("WPN_DB_PATH") or DEFAULT_WPN_DB_PATH)
    if not target or not target.is_file():
        return []
    now_ts = time.time() if now_epoch is None else float(now_epoch)
    conn: sqlite3.Connection | None = None
    try:
        conn = _connect_readonly(target, timeout=0.5)
        rows = conn.execute(
            "SELECT n.Id, COALESCE(n.Type, ''), n.Payload, COALESCE(h.PrimaryId, ''), "
            "COALESCE(n.ArrivalTime, 0) "
            "FROM Notification n "
            "LEFT JOIN NotificationHandler h ON n.HandlerId = h.RecordId "
            "ORDER BY n.Id DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    out: list[dict[str, Any]] = []
    for nid_raw, ntype, payload, primary_id, arrival_raw in rows:
        type_low = str(ntype or "").strip().lower()
        if type_low and type_low != "toast":
            continue
        sender, body = parse_toast_payload(payload)
        if not sender and not body:
            continue
        cls = classify_notification(str(primary_id or ""), sender, body, mute_instagram=False, language=language)
        epoch = _filetime_to_epoch(arrival_raw)
        is_recent = bool(epoch is not None and (now_ts - epoch) <= recent_window_sec)
        out.append({
            "id": int(nid_raw or 0),
            "app_id": str(primary_id or ""),
            "app_name": cls.get("app_name") or friendly_app_name(str(primary_id or "")),
            "category": cls.get("category", "system"),
            "sender": sender,
            "body": body,
            "summary": cls.get("summary", ""),
            "arrival_epoch": epoch,
            "is_recent": is_recent,
        })
    return out


def collect_app_notifications(
    listener: NotificationTriageListener | None = None,
    db_path: str | Path | None = None,
    include_muted_instagram: bool = False,
    language: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Merge live ring buffer + on-demand DB scan into whatsapp / instagram / other buckets."""
    active = listener if listener is not None else get_active_listener()
    mute_ig = False if include_muted_instagram else _env_bool("TRIAGE_MUTE_INSTAGRAM", False)
    if active is not None and not include_muted_instagram and active.mute_instagram is not None:
        mute_ig = bool(active.mute_instagram)

    combined: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()

    if active is not None:
        for item in reversed(active.recent_notifications()):
            app_n = str(item.get("app_name") or "")
            snd = str(item.get("sender") or "")
            bdy = str(item.get("body") or "")
            k = (app_n.lower(), snd.lower(), bdy.lower())
            if k not in seen_keys:
                seen_keys.add(k)
                entry = dict(item)
                entry["is_recent"] = True
                combined.append(entry)

    for item in scan_recent_wpn_notifications(db_path=db_path, limit=12, language=language):
        k = (str(item["app_name"]).lower(), str(item["sender"]).lower(), str(item["body"]).lower())
        if k not in seen_keys:
            seen_keys.add(k)
            combined.append(item)

    buckets: dict[str, list[dict[str, Any]]] = {"whatsapp": [], "instagram": [], "other": []}
    for item in combined:
        cat = str(item.get("category") or "system").lower()
        if cat == "whatsapp":
            buckets["whatsapp"].append(item)
        elif cat == "instagram":
            if not mute_ig:
                buckets["instagram"].append(item)
        else:
            buckets["other"].append(item)
    return buckets
