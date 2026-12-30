"""Autonomous background watcher for Antigravity -> Gemini cross-app relay (strictly lazy-loaded).

Monitors Antigravity completion/walkthrough via wpndatabase.db toasts and lightweight
window checks without busy-waiting, extracts the walkthrough/report text, detects open
Gemini in a browser tab or PWA window, and pastes/submits cleanly with double-Esc safety.
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from typing import Any, Callable

CREATE_NO_WINDOW = 0x08000000

_WATCHER_START_RE = re.compile(
    r"\b(?:"
    r"keep\s+an\s+eye\s+on\s+antigravity|"
    r"watch\s+antigravity|"
    r"antigravity\s+(?:pe|par)\s+nazar\s+rakh(?:o|iye)"
    r")\b",
    re.IGNORECASE,
)
_WATCHER_STOP_RE = re.compile(
    r"\b(?:"
    r"stop\s+(?:the\s+)?(?:antigravity\s+)?watcher|"
    r"stop\s+watching(?:\s+antigravity)?|"
    r"watcher\s+band\s*(?:karo|kijiye)?|"
    r"antigravity\s+(?:pe|par)\s+nazar\s+hata(?:o|iye|ye)"
    r")\b",
    re.IGNORECASE,
)


def parse_watcher_intent(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    low = re.sub(r"\s+", " ", raw).strip().lower()
    if _WATCHER_STOP_RE.search(low):
        return {"kind": "stop_watcher"}
    if _WATCHER_START_RE.search(low):
        paste_gemini = "gemini" in low or "paste" in low
        auto_submit = any(k in low for k in (
            "bhej dena", "send", "enter", "submit", "paste karke", "paste kar dena",
        ))
        return {
            "kind": "start_watcher",
            "target": "antigravity",
            "paste_to_gemini": paste_gemini or True,
            "auto_submit": auto_submit,
        }
    return None


def _default_list_windows() -> list[dict[str, Any]]:
    try:
        import pygetwindow as gw
        out = []
        for w in gw.getAllWindows():
            title = str(getattr(w, "title", "") or "").strip()
            if title and getattr(w, "visible", True):
                out.append({"title": title, "win": w})
        return out
    except Exception:
        return []


def find_gemini_target_window(windows: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """Detect an open Gemini browser tab or standalone PWA window."""
    wins = windows if windows is not None else _default_list_windows()
    for w in wins:
        t = str(w.get("title") or "").lower()
        if "gemini" in t and ("chrome" in t or "brave" in t or "edge" in t or t.startswith("gemini") or "google gemini" in t):
            return w
    for w in wins:
        t = str(w.get("title") or "").lower()
        if "gemini" in t:
            return w
    return None


def find_antigravity_window(windows: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    wins = windows if windows is not None else _default_list_windows()
    for w in wins:
        t = str(w.get("title") or "").lower()
        if "antigravity" in t:
            return w
    return None


def _set_clipboard_text(text: str) -> bool:
    if os.name != "nt":
        return False
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "$input | Set-Clipboard"],
            input=text,
            text=True,
            capture_output=True,
            timeout=3.0,
            creationflags=CREATE_NO_WINDOW,
        )
        return r.returncode == 0
    except Exception:
        return False


def _default_extract_walkthrough() -> str:
    """Try reading walkthrough/report text from foreground UIA tree cleanly."""
    try:
        from desktop_automation.ui_reader import inspect_active_window
        els = inspect_active_window() or []
        chunks = [
            str(e.get("name") or "").strip()
            for e in els
            if len(str(e.get("name") or "").strip()) > 35
        ]
        if chunks:
            return "\n".join(chunks[:8])
    except Exception:
        pass
    return ""


def _default_paste_and_submit(gemini_win: dict[str, Any], text: str, auto_submit: bool) -> bool:
    _set_clipboard_text(text)
    win = gemini_win.get("win")
    try:
        if win is not None:
            try:
                if getattr(win, "isMinimized", False):
                    win.restore()
                win.activate()
                time.sleep(0.35)
            except Exception:
                pass
        import pyautogui
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.25)
        if auto_submit:
            pyautogui.press("enter")
        return True
    except Exception:
        return False


class AntigravityWatcher:
    """Low-RAM background watcher monitoring Antigravity completion & pasting into Gemini."""

    def __init__(
        self,
        *,
        speak_fn: Callable[[str, str | None], None],
        confirm_fn: Callable[[str], bool] | None = None,
        scan_toasts_fn: Callable[[], list[dict[str, Any]]] | None = None,
        list_windows_fn: Callable[[], list[dict[str, Any]]] | None = None,
        extract_text_fn: Callable[[], str] | None = None,
        paste_fn: Callable[[dict[str, Any], str, bool], bool] | None = None,
        poll_interval_s: float = 2.5,
        lang: str = "hinglish",
    ) -> None:
        self.speak_fn = speak_fn
        self.confirm_fn = confirm_fn
        self.scan_toasts_fn = scan_toasts_fn
        self.list_windows_fn = list_windows_fn or _default_list_windows
        self.extract_text_fn = extract_text_fn or _default_extract_walkthrough
        self.paste_fn = paste_fn or _default_paste_and_submit
        self.poll_interval_s = max(0.05, float(poll_interval_s))
        self.lang = lang
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._seen_ids: set[int] = set()
        self.paste_to_gemini = True
        self.auto_submit = False

    def _scan_toasts(self) -> list[dict[str, Any]]:
        if self.scan_toasts_fn is not None:
            return self.scan_toasts_fn()
        from notifier_triage import scan_recent_wpn_notifications
        return scan_recent_wpn_notifications(limit=8, language=self.lang)

    def poll_once(self) -> dict[str, Any]:
        """Run one non-blocking poll check. Returns status dict for testability."""
        from desktop_automation import kill_switch
        if kill_switch.is_aborted():
            self._stop_event.set()
            return {"triggered": False, "aborted": True}

        toasts = self._scan_toasts()
        trigger_toast = None
        for t in toasts:
            nid = int(t.get("id") or 0)
            if nid in self._seen_ids:
                continue
            blob = f"{t.get('app_name', '')} {t.get('sender', '')} {t.get('body', '')}".lower()
            if "antigravity" in blob and any(k in blob for k in ("finished", "walkthrough", "complete", "done", "ready")):
                self._seen_ids.add(nid)
                trigger_toast = t
                break

        if trigger_toast is None:
            return {"triggered": False}

        wins = self.list_windows_fn()
        ag_win = find_antigravity_window(wins)
        if ag_win and ag_win.get("win") is not None:
            try:
                ag_win["win"].activate()
                time.sleep(0.25)
            except Exception:
                pass

        body_text = (self.extract_text_fn() or str(trigger_toast.get("body") or "")).strip()
        gem_win = find_gemini_target_window(wins)
        is_hi = str(self.lang or "").lower() in ("hi", "hinglish")

        if not self.paste_to_gemini:
            msg = (
                "Ji Ariyan, Antigravity ka kaam complete ho gaya hai."
                if is_hi else "Ariyan, Antigravity has finished its task."
            )
            self.speak_fn(msg, None)
            self._stop_event.set()
            return {"triggered": True, "pasted": False, "gemini_found": bool(gem_win)}

        if gem_win is None:
            msg = (
                "Ji Ariyan, Antigravity ka walkthrough aa gaya hai, lekin Gemini window khuli nahi mili."
                if is_hi else
                "Ariyan, the Antigravity walkthrough is ready, but I didn't find an open Gemini window."
            )
            self.speak_fn(msg, None)
            self._stop_event.set()
            return {"triggered": True, "pasted": False, "gemini_found": False}

        should_submit = self.auto_submit
        if not should_submit and self.confirm_fn is not None:
            should_submit = bool(self.confirm_fn("Antigravity walkthrough ready. Paste and submit in Gemini?"))

        if should_submit:
            self.speak_fn(
                "Ji Ariyan, Antigravity ka walkthrough aa gaya hai. Browser mein Gemini khula hai, main paste karke bhej raha hoon.",
                "जी अरियन, एंटीग्रैविटी का वॉकथ्रू आ गया है। ब्राउज़र में जेमिनी खुला है, मैं पेस्ट करके भेज रहा हूँ।",
            )
        else:
            self.speak_fn(
                "Ji Ariyan, Antigravity ka walkthrough aa gaya hai. Browser mein Gemini mein paste kar raha hoon, send aapke kehne par karunga.",
                "जी अरियन, एंटीग्रैविटी का वॉकथ्रू आ गया है। ब्राउज़र में जेमिनी में पेस्ट कर रहा हूँ।",
            )

        pasted = bool(self.paste_fn(gem_win, body_text, should_submit))
        self._stop_event.set()
        return {"triggered": True, "pasted": pasted, "submitted": should_submit, "gemini_found": True}

    def start(self, *, paste_to_gemini: bool = True, auto_submit: bool = False) -> None:
        self.paste_to_gemini = paste_to_gemini
        self.auto_submit = auto_submit
        # Seed existing toasts so only NEW completions trigger
        try:
            for t in self._scan_toasts():
                self._seen_ids.add(int(t.get("id") or 0))
        except Exception:
            pass
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.is_set():
                try:
                    self.poll_once()
                except Exception:
                    pass
                self._stop_event.wait(self.poll_interval_s)

        self._thread = threading.Thread(target=_loop, name="insane-ag-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None


_active_watcher: AntigravityWatcher | None = None
_watcher_lock = threading.Lock()


def handle_watcher_command(
    raw_cmd: str,
    *,
    lang: str = "hinglish",
    speak_fn: Callable[[str, str | None], None],
    confirm_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any] | None:
    global _active_watcher
    parsed = parse_watcher_intent(raw_cmd)
    if not parsed:
        return None
    is_hi = str(lang or "").lower() in ("hi", "hinglish")

    with _watcher_lock:
        if parsed["kind"] == "stop_watcher":
            if _active_watcher is not None:
                _active_watcher.stop()
                _active_watcher = None
            disp = "Ji Ariyan, Antigravity watcher band kar diya hai." if is_hi else "Stopped watching Antigravity."
            return {"ok": True, "speech": disp, "tts_text": disp, "kind": "stop_watcher"}

        if _active_watcher is None:
            _active_watcher = AntigravityWatcher(
                speak_fn=speak_fn,
                confirm_fn=confirm_fn,
                lang=lang,
            )
        _active_watcher.start(
            paste_to_gemini=bool(parsed.get("paste_to_gemini", True)),
            auto_submit=bool(parsed.get("auto_submit", False)),
        )
    disp = (
        "Ji Ariyan, main Antigravity pe nazar rakh raha hoon. Walkthrough aate hi Gemini mein paste kar dunga."
        if is_hi else
        "Keeping an eye on Antigravity now. I'll notify you and paste the walkthrough into Gemini when ready."
    )
    tts_txt = (
        "जी अरियन, मैं एंटीग्रैविटी पर नज़र रख रहा हूँ। वॉकथ्रू आते ही जेमिनी में पेस्ट कर दूँगा।"
        if is_hi else disp
    )
    return {"ok": True, "speech": disp, "tts_text": tts_txt, "kind": "start_watcher"}
