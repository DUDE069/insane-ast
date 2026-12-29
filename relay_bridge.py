"""Structured coder relay: parse [CODER_PROMPT]/[CODER_REPORT] blocks safely.

The relay sits between INSANE Assistant and an external coding window:
- reads `[CODER_PROMPT_START] ... [CODER_PROMPT_END]` blocks and optionally
  pastes them into the coder window via clipboard (clipboard/window relay)
- reads `[CODER_REPORT_START] ... [CODER_REPORT_END]` blocks for status/errors
- enforces a default cap of MAX_RELAY_TURNS = 4 sends per session
- requires explicit confirmation before Send unless RELAY_REQUIRE_CONFIRM=false
- halts immediately on the double-Esc kill switch or when the identical error
  text appears twice

All GUI/clipboard libraries are imported lazily inside ClipboardWindowTransport.
"""
from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Protocol

PROMPT_START = "[CODER_PROMPT_START]"
PROMPT_END = "[CODER_PROMPT_END]"
REPORT_START = "[CODER_REPORT_START]"
REPORT_END = "[CODER_REPORT_END]"

# Default cap; override with the MAX_RELAY_TURNS environment variable.
MAX_RELAY_TURNS = 4

PROMPT_PATTERN = re.compile(
    re.escape(PROMPT_START) + r"(.*?)" + re.escape(PROMPT_END),
    re.DOTALL | re.IGNORECASE,
)
REPORT_PATTERN = re.compile(
    re.escape(REPORT_START) + r"(.*?)" + re.escape(REPORT_END),
    re.DOTALL | re.IGNORECASE,
)
_ERROR_LINE = re.compile(
    r"^[ \t]*(?:\[ERROR\]|ERROR\s*:|FATAL\s*:|FAILED\s*:|EXCEPTION\s*:)(.*)$",
    re.MULTILINE | re.IGNORECASE,
)


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(str(raw).strip())
    except Exception:
        return default
    return value if value > 0 else default


def _extract(pattern: re.Pattern[str], text: str) -> str:
    if not isinstance(text, str) or not text:
        return ""
    matches = pattern.findall(text)
    if not matches:
        return ""
    return matches[-1].strip()


def extract_prompt_block(text: str) -> str:
    """Return the last [CODER_PROMPT_START]...[CODER_PROMPT_END] body, or ''."""
    return _extract(PROMPT_PATTERN, text)


def extract_report_block(text: str) -> str:
    """Return the last [CODER_REPORT_START]...[CODER_REPORT_END] body, or ''."""
    return _extract(REPORT_PATTERN, text)


def parse_coder_message(text: str) -> dict[str, str]:
    """Parse a coder message into {'prompt': ..., 'report': ...}."""
    return {
        "prompt": extract_prompt_block(text),
        "report": extract_report_block(text),
    }


def extract_error_text(text: str) -> str:
    """Extract the first ERROR/FATAL/EXCEPTION line from a block, normalized.

    Used for the 'identical error text twice -> halt' safety rule. Returns ''
    when the text does not advertise an error.
    """
    if not isinstance(text, str):
        return ""
    match = _ERROR_LINE.search(text)
    if not match:
        return ""
    detail = (match.group(1) or "").strip()
    label_match = re.match(r"\s*(\[ERROR\]|ERROR|FATAL|FAILED|EXCEPTION)\s*:?", match.group(0), re.IGNORECASE)
    label = (label_match.group(1) if label_match else "error").strip("[]").lower()
    normalized = re.sub(r"\s+", " ", f"{label}: {detail}").strip().lower()
    return normalized[:300]


class RelayTransport(Protocol):
    def send(self, text: str) -> bool:
        ...


class ClipboardWindowTransport:
    """Clipboard/window relay that lazily loads GUI dependencies on send().

    Behavior:
    - copies `text` to the Windows clipboard (pyperclip, else tkinter)
    - if RELAY_WINDOW_TITLE is set, activates a window whose title contains it
      and pastes + presses Enter with pyautogui (optional dependency)
    - if RELAY_WINDOW_TITLE is unset, clipboard-only mode is used (the text is
      staged for manual paste and send() reports success)
    """

    def __init__(self, window_title: str | None = None,
                 clipboard_copy: Callable[[str], None] | None = None) -> None:
        self.window_title = (
            os.getenv("RELAY_WINDOW_TITLE", "") if window_title is None else window_title
        ).strip()
        self._clipboard_copy = clipboard_copy

    def _copy_to_clipboard(self, text: str) -> None:
        if self._clipboard_copy is not None:
            self._clipboard_copy(text)
            return
        try:
            import pyperclip  # lazy optional dependency
            pyperclip.copy(text)
            return
        except Exception:
            pass
        # Stdlib fallback: Tk clipboard (imported lazily, hidden root).
        import tkinter as tk
        root = tk.Tk()
        try:
            root.withdraw()
            root.clipboard_clear()
            root.clipboard_append(text)
            root.update()
            root.update_idletasks()
        finally:
            try:
                root.destroy()
            except Exception:
                pass

    def _find_window(self) -> Any:
        if not self.window_title:
            return None
        import pygetwindow as gw  # lazy
        needle = self.window_title.lower()
        candidates = []
        for title in list(gw.getAllTitles() or []):
            if title and needle in title.lower() and title not in ("Program Manager", ""):
                matches = gw.getWindowsWithTitle(title)
                if matches:
                    candidates.append(matches[0])
        return candidates[0] if candidates else None

    def send(self, text: str) -> bool:
        text = str(text or "").strip()
        if not text:
            return False
        self._copy_to_clipboard(text)
        if not self.window_title:
            return True  # clipboard-only relay; user/target window pastes manually
        window = self._find_window()
        if window is None:
            return False
        try:
            window.activate()
            time.sleep(0.12)
            import pyautogui  # lazy
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.05)
            pyautogui.press("enter")
            return True
        except Exception:
            return False


@dataclass
class RelayResult:
    ok: bool = False
    sent: bool = False
    blocked: bool = False
    halted: bool = False
    kind: str = ""
    reason: str = ""
    text: str = ""
    turns_used: int = 0
    turns_max: int = MAX_RELAY_TURNS

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class RelayBridge:
    """Guarded prompt relay with turn cap, confirmation gate and halt rules."""

    def __init__(
        self,
        max_turns: int | None = None,
        require_confirm: bool | None = None,
        confirm_callback: Callable[[str], bool] | None = None,
        transport: RelayTransport | None = None,
        max_turns_env: bool = True,
        kill_switch_check: Callable[[], bool] | None = None,
    ) -> None:
        if max_turns is None:
            max_turns = _env_int("MAX_RELAY_TURNS", MAX_RELAY_TURNS) if max_turns_env else MAX_RELAY_TURNS
        self.max_turns = max(1, int(max_turns))
        if require_confirm is None:
            require_confirm = _env_flag("RELAY_REQUIRE_CONFIRM", True)
        self.require_confirm = bool(require_confirm)
        self.confirm_callback = confirm_callback
        self.transport = transport
        self._kill_switch_check = kill_switch_check
        self._lock = threading.RLock()
        self._turns_used = 0
        self._halted = False
        self._halt_reason = ""
        self._seen_errors: set[str] = set()
        self._last_error = ""
        self.history: list[dict[str, Any]] = []

    # ---------- state ----------
    @property
    def turns_used(self) -> int:
        return self._turns_used

    @property
    def turns_remaining(self) -> int:
        return max(0, self.max_turns - self._turns_used)

    @property
    def halted(self) -> bool:
        return self._halted

    @property
    def halt_reason(self) -> str:
        return self._halt_reason

    def halt(self, reason: str) -> RelayResult:
        with self._lock:
            self._halted = True
            self._halt_reason = str(reason or "relay halted")[:200]
            return self._result(blocked=True, halted=True, reason=self._halt_reason)

    def reset(self) -> None:
        """Clear halt/turn/error state for a fresh relay session."""
        with self._lock:
            self._turns_used = 0
            self._halted = False
            self._halt_reason = ""
            self._seen_errors.clear()
            self._last_error = ""
            self.history.clear()

    def _result(self, **kwargs: Any) -> RelayResult:
        base = {
            "ok": False, "sent": False, "blocked": False, "halted": False,
            "kind": "", "reason": "", "text": "",
            "turns_used": self._turns_used, "turns_max": self.max_turns,
        }
        base.update(kwargs)
        if not base["ok"] and not base["reason"]:
            base["reason"] = "blocked"
        return RelayResult(**base)

    def _aborted(self) -> bool:
        try:
            if self._kill_switch_check is not None:
                return bool(self._kill_switch_check())
            from desktop_automation.kill_switch import is_aborted
            return bool(is_aborted())
        except Exception:
            return False

    def record_error(self, error_text: str) -> bool:
        """Record observed error text. Returns True (and halts) on the 2nd identical error."""
        normalized = re.sub(r"\s+", " ", str(error_text or "").strip()).lower()[:300]
        if not normalized:
            return False
        with self._lock:
            if normalized in self._seen_errors:
                self._halted = True
                self._halt_reason = f"identical error repeated twice: {normalized[:120]}"
                return True
            self._seen_errors.add(normalized)
            self._last_error = normalized
            return False

    # ---------- relay ----------
    def send_prompt(self, prompt: str, confirm: Callable[[str], bool] | None = None) -> RelayResult:
        """Relay one prompt to the coder after guards/confirmation."""
        prompt = str(prompt or "").strip()
        with self._lock:
            if not prompt:
                return self._result(kind="prompt", blocked=True, reason="empty prompt")
            if self._halted:
                return self._result(kind="prompt", blocked=True, halted=True, reason=self._halt_reason)
            if self._aborted():
                self._halted = True
                self._halt_reason = "kill switch abort"
                return self._result(kind="prompt", blocked=True, halted=True, reason=self._halt_reason)
            if self._turns_used >= self.max_turns:
                return self._result(
                    kind="prompt", blocked=True,
                    reason=f"max relay turns reached ({self.max_turns})",
                )

            if self.require_confirm:
                callback = confirm or self.confirm_callback
                if callback is None:
                    return self._result(
                        kind="prompt", blocked=True,
                        reason="confirmation required before Send",
                    )
                preview = prompt if len(prompt) <= 600 else prompt[:600] + " ...[truncated]"
                try:
                    approved = bool(callback(preview))
                except Exception as exc:
                    return self._result(
                        kind="prompt", blocked=True,
                        reason=f"confirmation callback error: {exc}"[:200],
                    )
                if not approved:
                    return self._result(kind="prompt", blocked=True, reason="denied by user")

            transport = self.transport or ClipboardWindowTransport()
            try:
                sent = bool(transport.send(prompt))
            except Exception as exc:
                return self._result(
                    kind="prompt", blocked=True,
                    reason=f"transport error: {exc}"[:200],
                )
            if not sent:
                return self._result(kind="prompt", blocked=True, reason="transport refused send")

            self._turns_used += 1
            self.history.append({
                "at": time.time(), "kind": "prompt",
                "chars": len(prompt), "turn": self._turns_used,
            })
            if len(self.history) > 50:
                self.history = self.history[-50:]
            return self._result(
                ok=True, sent=True, kind="prompt", text=prompt,
                reason=f"sent turn {self._turns_used}/{self.max_turns}",
            )

    def relay(self, text: str, confirm: Callable[[str], bool] | None = None) -> RelayResult:
        """Process a coder message containing prompt and/or report blocks."""
        prompt = extract_prompt_block(text)
        report = extract_report_block(text)

        if not prompt and not report:
            return self._result(
                blocked=True,
                reason="no [CODER_PROMPT_START]/[CODER_REPORT_START] block found",
            )

        if report:
            error_text = extract_error_text(report)
            if error_text and self.record_error(error_text):
                with self._lock:
                    return self._result(
                        kind="report", blocked=True, halted=True,
                        reason=self._halt_reason, text=report,
                    )

        if prompt:
            result = self.send_prompt(prompt, confirm=confirm)
            result.kind = "prompt"
            return result

        return self._result(ok=True, kind="report", text=report, reason="report parsed")

    # Alias: coder output is what the relay consumes.
    handle_coder_output = relay

    def feed(self, text: str, confirm: Callable[[str], bool] | None = None) -> RelayResult:
        return self.relay(text, confirm=confirm)


def _cli() -> int:
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(description="INSANE structured coder relay")
    parser.add_argument("--text", default="", help="coder output text to parse/relay")
    parser.add_argument("--text-file", default="", help="file containing coder output")
    parser.add_argument("--no-confirm", action="store_true", help="skip confirmation gate (not recommended)")
    parser.add_argument("--window-title", default=None, help="target window title substring")
    args = parser.parse_args()

    text = args.text
    if args.text_file:
        try:
            with open(args.text_file, "r", encoding="utf-8") as fh:
                text = fh.read()
        except OSError as exc:
            print(json.dumps({"ok": False, "reason": f"cannot read file: {exc}"}))
            return 2

    def console_confirm(preview: str) -> bool:
        print("----- RELAY PREVIEW -----")
        print(preview)
        print("-------------------------")
        try:
            return input("Send this prompt? [y/N]: ").strip().lower() in ("y", "yes")
        except (EOFError, KeyboardInterrupt):
            return False

    bridge = RelayBridge(
        require_confirm=not args.no_confirm,
        confirm_callback=None if args.no_confirm else console_confirm,
        transport=ClipboardWindowTransport(window_title=args.window_title),
    )
    result = bridge.relay(text or sys.stdin.read())
    print(json.dumps(result.to_dict(), ensure_ascii=False))
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
