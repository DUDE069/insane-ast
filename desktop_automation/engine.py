"""Execution controller for dry_run / guide / drive + Vision/UIA desktop automation.

Safety-first: kill switch is checked before/after every step, destructive steps
are gated by safety.needs_review(), and all heavy UI/vision/input modules are lazy.
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable

from . import kill_switch
from .safety import describe, needs_review

import trace_logger


def _cursor_pos() -> tuple[int, int] | None:
    """Physical cursor (x, y) via Win32 GetCursorPos (stdlib ctypes).

    None on non-Windows or when the cursor cannot be read.  Purely observational
    — Insane never moves the mouse itself except as part of an explicit
    user-issued GUI command.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes

        class _POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        pt = _POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
    except Exception:
        pass
    return None


VALID_MODES = {"dry_run", "guide", "drive"}
_SIMPLE_FAST_ACTIONS = {"click", "double_click", "right_click", "type", "type_text",
                        "press_key", "press_keys", "hotkey", "press", "scroll"}

_VISION_SYSTEM_PROMPT = """\
You are the Skydive Windows desktop navigation planner for INSANE Assistant.
Given the current desktop screenshot, UI Automation control summary, current date/time,
and the user's goal, choose the SINGLE next step to make progress.

Respond ONLY with strict compact JSON (no markdown, no code fences):
{
  "action": "click|double_click|type|hotkey|press|scroll|wait|answer|done|fail",
  "x": int or null,
  "y": int or null,
  "target_name": string or null,
  "text": string or null,
  "keys": list of strings or null,
  "requires_confirm": boolean,
  "speech": string,
  "reason": string
}

Rules:
- Coordinates (x, y) MUST be in the screenshot image coordinate system (0..image_width, 0..image_height).
- Prefer clicking visible search boxes, chats, tabs, buttons, or UIA controls rather than guessing.
- Set requires_confirm=false for read-only navigation (opening/clicking a chat or tab, scrolling, typing a search query, reading messages/dates).
- Set requires_confirm=true ONLY for irreversible/external actions (clicking Send/Submit/Post/Delete, pressing Enter to send a message, running shell commands).
- NO PREMATURE DONE RULE: If the goal involves checking messages, DMs, inbox, chats, notifications, or unread items (e.g. Instagram or WhatsApp), NEVER return action="done" or "answer" just because the home screen or app window opened! Click into Direct Messages / Inbox / Notifications first, inspect visible unread badges or recent sender names, and ONLY return action="answer" once you actually see the inbox contents (or honestly state login is required or 0 unread messages are shown).
- Keep `speech` short (1-2 natural spoken sentences, no markdown/emojis).
"""


def route_step(step: dict[str, Any]) -> str:
    """Fast-vs-smart routing hook: coordinate-based basic actions -> fast."""
    action = str(step.get("action") or step.get("tool") or "").strip().lower()
    has_point = ("x" in step and "y" in step) or ("bbox" in step and step.get("bbox"))
    if action in _SIMPLE_FAST_ACTIONS and has_point:
        trace_logger.trace("ROUTE", f"desktop_step action={action} route=fast")
        return "fast"
    trace_logger.trace("ROUTE", f"desktop_step action={action or '?'} route=smart")
    return "smart"


def scale_coordinates(
    x: int | float | None,
    y: int | float | None,
    scaled_w: int,
    scaled_h: int,
    screen_w: int,
    screen_h: int,
) -> tuple[int | None, int | None]:
    """Map coordinates from downscaled screenshot space back to actual screen pixels."""
    if x is None or y is None or scaled_w <= 0 or scaled_h <= 0:
        return None, None
    real_x = max(0, min(screen_w - 1, int(round(float(x) * float(screen_w) / float(scaled_w)))))
    real_y = max(0, min(screen_h - 1, int(round(float(y) * float(screen_h) / float(scaled_h)))))
    return real_x, real_y


def map_cropped_to_screen(
    x: int | float | None,
    y: int | float | None,
    scaled_w: int,
    scaled_h: int,
    capture_w: int,
    capture_h: int,
    offset_x: int = 0,
    offset_y: int = 0,
) -> tuple[int | None, int | None]:
    """Map cropped-window image coords cleanly back into global desktop screen coords."""
    rel_x, rel_y = scale_coordinates(x, y, scaled_w, scaled_h, capture_w, capture_h)
    if rel_x is None or rel_y is None:
        return None, None
    return int(offset_x) + int(rel_x), int(offset_y) + int(rel_y)


def _match_uia_center(elements: list[dict[str, Any]], target_name: str | None) -> tuple[int, int] | None:
    needle = str(target_name or "").strip().lower()
    if not needle:
        return None
    for el in elements or []:
        name = str(el.get("name") or "").lower()
        auto_id = str(el.get("automation_id") or "").lower()
        if needle in name or (auto_id and needle in auto_id):
            bbox = el.get("bbox")
            if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                return int((bbox[0] + bbox[2]) // 2), int((bbox[1] + bbox[3]) // 2)
    return None


def _encode_jpeg_for_vision(img: Any, max_width: int = 1280) -> tuple[bytes, int, int, int, int]:
    """Downscale PIL Image to max_width and encode compact JPEG in memory."""
    import io
    screen_w, screen_h = img.size
    if screen_w > max_width:
        ratio = max_width / float(screen_w)
        scaled_w = max_width
        scaled_h = max(1, int(round(screen_h * ratio)))
        from PIL import Image
        resized = img.resize((scaled_w, scaled_h), Image.Resampling.LANCZOS)
    else:
        scaled_w, scaled_h = screen_w, screen_h
        resized = img
    if resized.mode != "RGB":
        resized = resized.convert("RGB")
    buf = io.BytesIO()
    resized.save(buf, format="JPEG", quality=70, optimize=True)
    return buf.getvalue(), scaled_w, scaled_h, screen_w, screen_h


def open_instagram_direct_inbox(opener: Callable[[str], None] | None = None) -> bool:
    """Open Instagram Direct Inbox directly instead of stopping on the Home feed."""
    url = "https://www.instagram.com/direct/inbox/"
    trace_logger.trace("ROUTE", "desktop_auto instagram_direct_inbox")
    if opener is not None:
        opener(url)
        return True
    try:
        os.startfile(url)  # type: ignore[attr-defined]
        return True
    except Exception:
        return False


def _focus_or_launch_goal_app(goal: str) -> str | None:
    """If goal names a known app, focus or launch it first via app_registry (Direct Inbox for Instagram DMs)."""
    low = str(goal or "").lower()
    if ("instagram" in low or "insta" in low) and any(
        w in low for w in ("message", "messages", "inbox", "dm", "dms", "chat", "chats", "unread")
    ):
        if open_instagram_direct_inbox():
            time.sleep(1.8)
            try:
                import actions
                actions.focus_app(["instagram", "direct"])
            except Exception:
                pass
            return "instagram"

    try:
        import actions
        import app_registry as ar
    except Exception:
        return None

    candidates = []
    for canonical, aliases in ar.APP_ALIASES.items():
        for alias in [canonical] + list(aliases):
            if alias and alias.isascii() and len(alias) >= 3 and alias in low:
                candidates.append((len(alias), canonical))
    for app_name in ar.APP_REGISTRY:
        if app_name and len(app_name) >= 3 and app_name in low:
            candidates.append((len(app_name), app_name))
    if not candidates:
        return None

    candidates.sort(reverse=True)
    target_app = candidates[0][1]
    entry = ar.APP_REGISTRY.get(target_app) or {}
    kw = (entry.get("window") or target_app).lower()
    if actions.focus_app([kw, target_app]):
        time.sleep(0.45)
        return target_app
    res = ar.resolve_and_open_app(target_app, dry_run=False)
    if res.get("launched"):
        time.sleep(1.2)
        actions.focus_app([kw, target_app])
        return target_app
    return None


def _is_transient_api_error(exc: BaseException) -> bool:
    msg = str(exc or "").lower()
    return any(
        tok in msg
        for tok in ("503", "unavailable", "429", "resource_exhausted", "overloaded", "rate limit", "timed out", "timeout")
    )


def sanitize_api_error_speech(exc: BaseException | str, lang: str = "en") -> str:
    """Never speak raw JSON/dicts/503 error payloads through TTS."""
    is_hi = str(lang or "").lower() in ("hinglish", "hi")
    msg = str(exc or "").lower()
    if any(tok in msg for tok in ("503", "unavailable", "429", "resource_exhausted", "overloaded", "rate limit")):
        return (
            "Abhi server busy hai, thodi der baad try karte hain."
            if is_hi else "The server is busy right now, please try again in a moment."
        )
    return (
        "Abhi screen check karne mein issue aa raha hai, thodi der baad try karte hain."
        if is_hi else "I ran into a temporary issue checking the screen, please try again shortly."
    )


def _default_vision_plan(prompt_text: str, jpeg_bytes: bytes | None) -> dict[str, Any]:
    """Call gemini-3.5-flash-lite with strict JSON output + 2 transient backoff retries."""
    import json
    import llm_brain
    from google import genai
    from google.genai import types

    api_key, model_id = llm_brain.resolve_gemini_settings()
    if not api_key:
        return {
            "action": "fail",
            "speech": "Gemini API key is missing for vision navigation.",
            "reason": "missing api key",
        }
    client = genai.Client(api_key=api_key)
    parts: list[Any] = []
    if jpeg_bytes:
        parts.append(types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"))
    parts.append(types.Part.from_text(text=prompt_text))

    response = None
    last_exc: BaseException | None = None
    for delay in (0.0, 0.8, 1.8):
        if delay > 0:
            time.sleep(delay)
        try:
            response = client.models.generate_content(
                model=model_id,
                contents=parts,
                config={
                    "system_instruction": _VISION_SYSTEM_PROMPT,
                    "temperature": 0.1,
                    "max_output_tokens": 320,
                    "response_mime_type": "application/json",
                },
            )
            last_exc = None
            break
        except BaseException as exc:
            last_exc = exc
            if not _is_transient_api_error(exc):
                raise
    if last_exc is not None:
        raise last_exc
    raw = (getattr(response, "text", None) or "").strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end < start:
        return {"action": "fail", "speech": "Could not read screen plan.", "reason": "non-json response"}
    return json.loads(raw[start:end + 1])


class DesktopEngine:
    def __init__(self, mode: str = "dry_run",
                 confirm_callback: Callable[[str], bool] | None = None,
                 status_callback: Callable[[str, str], None] | None = None,
                 require_confirmation: bool = True,
                 settle_timeout: float = 2.0,
                 use_uia_first: bool = True,
                 use_cropped_vision: bool = True,
                 show_preclick_ring: bool = True) -> None:
        if mode not in VALID_MODES:
            raise ValueError(f"mode must be one of {sorted(VALID_MODES)}")
        self.mode = mode
        self.confirm_callback = confirm_callback
        self.status_callback = status_callback
        self.require_confirmation = require_confirmation
        self.settle_timeout = settle_timeout
        self.use_uia_first = bool(use_uia_first)
        self.use_cropped_vision = bool(use_cropped_vision)
        self.show_preclick_ring = bool(show_preclick_ring)
        self.last_route = "smart"
        self.last_tier = "uia"
        self.uia_invoke_fn: Callable[..., dict[str, Any]] | None = None
        self.cropped_capture_fn: Callable[[], tuple[Any, tuple[int, int, int, int] | None]] | None = None
        self.overlay_flash_fn: Callable[[int, int, str], Any] | None = None
        # Physical mouse yield guard: abort a multi-step GUI action if the user
        # moves the cursor more than threshold pixels unexpectedly.
        self._cursor_pos: tuple[int, int] | None = None
        self._mouse_yield_threshold = 25
        self._cursor_pos_fn = _cursor_pos

    def _set_status(self, state: str, text: str = "") -> None:
        if self.status_callback is not None:
            try:
                self.status_callback(state, text)
            except Exception:
                pass

    def inspect_active_window(self) -> list[dict[str, Any]]:
        from .ui_reader import inspect_active_window
        return inspect_active_window()

    def wait_for_settle(self, timeout: float | None = None) -> bool:
        from .screen_capture import wait_for_settle
        return wait_for_settle(self.settle_timeout if timeout is None else timeout)

    def execute_step(self, step: dict[str, Any], mode: str | None = None) -> dict[str, Any]:
        active_mode = mode or self.mode
        if active_mode not in VALID_MODES:
            return {"ok": False, "executed": False, "blocked": True,
                    "reason": f"invalid mode: {active_mode}", "step": step}
        if not isinstance(step, dict):
            return {"ok": False, "executed": False, "blocked": True,
                    "reason": "step must be a dict", "step": step}

        action = str(step.get("action") or step.get("tool") or "").strip().lower()
        control = str(step.get("control") or step.get("target") or step.get("name") or "")
        review = needs_review(
            action, step,
            confirm_all=self.require_confirmation and bool(step.get("confirm_all")),
            control=control or None,
        )
        if step.get("requires_confirm"):
            review = True
        if action in {"delete", "submit", "send", "purchase"}:
            review = True
        route = route_step(step)
        self.last_route = route
        result: dict[str, Any] = {
            "ok": False,
            "action": action,
            "mode": active_mode,
            "route": route,
            "needs_review": review,
            "executed": False,
            "blocked": False,
            "aborted": kill_switch.is_aborted(),
            "reason": "",
            "step": step,
        }
        if kill_switch.is_aborted():
            result.update(blocked=True, reason="kill switch active")
            return result
        if not action:
            result.update(blocked=True, reason="missing action")
            return result

        if active_mode == "dry_run":
            result.update(ok=True, simulated=True,
                          reason="dry-run: no input sent",
                          would_act=not review)
            return result

        if active_mode == "guide":
            result.update(ok=True, executed=False, guide=True,
                          reason=f"guide: {describe(action, step, control or None)}")
            self._set_status("acting", f"Guide: {action}"[:12])
            return result

        if review:
            if self.confirm_callback is None:
                result.update(blocked=True, reason="confirmation required")
                return result
            confirm_prompt = str(step.get("confirm_prompt") or describe(action, step, control or None))
            try:
                approved = bool(self.confirm_callback(confirm_prompt))
            except Exception as exc:
                result.update(blocked=True, reason=f"confirmation error: {exc}")
                return result
            if not approved:
                result.update(blocked=True, reason="denied by user")
                return result

        self._set_status("acting", (control or action)[:12])
        try:
            self._drive(action, step)
            if kill_switch.is_aborted():
                result.update(ok=False, blocked=True, aborted=True, reason="aborted during step")
            else:
                result.update(ok=True, executed=True, reason="executed")
        except Exception as exc:
            result.update(ok=False, reason=f"execution error: {exc}")
            self._set_status("error", str(exc)[:80])
            return result
        finally:
            if self.settle_timeout > 0:
                try:
                    self.wait_for_settle(min(self.settle_timeout, 0.6))
                except Exception:
                    pass
        self._set_status("done", "")
        return result

    def _flash_ring_if_enabled(self, x: int, y: int, label: str = "") -> None:
        if not self.show_preclick_ring:
            return
        if self.overlay_flash_fn is not None:
            try:
                self.overlay_flash_fn(int(x), int(y), label)
            except Exception:
                pass
            return
        try:
            from . import overlay
            overlay.flash_pre_click_ring(int(x), int(y), label=label, duration=0.25)
        except Exception:
            pass

    def _try_tier1_uia(self, action: str, step: dict[str, Any]) -> bool:
        if not self.use_uia_first or step.get("force_mouse"):
            return False
        if action not in {"click", "type", "type_text"}:
            return False
        target = str(step.get("target") or step.get("control") or step.get("name") or "").strip()
        if not target:
            return False
        invoker = self.uia_invoke_fn
        if invoker is None:
            try:
                from .ui_reader import invoke_uia_control
                invoker = invoke_uia_control
            except Exception:
                return False
        try:
            uia_act = "type" if action in {"type", "type_text"} else "invoke"
            res = invoker(target, action=uia_act, text=str(step.get("text", "")))
            if res and res.get("ok"):
                self.last_tier = f"tier1:{res.get('method', 'uia')}"
                return True
        except Exception:
            pass
        return False

    def _drive(self, action: str, step: dict[str, Any]) -> None:
        """Lazy import input libraries only when actually driving."""
        if kill_switch.is_aborted():
            return
        if action in {"wait", "sleep"}:
            time.sleep(max(0.0, min(float(step.get("seconds", 0.5)), 10.0)))
            return
        if action in {"inspect", "inspect_window"}:
            self.inspect_active_window()
            return
        if action in {"open", "launch"}:
            target = str(step.get("target") or step.get("path") or "").strip()
            if not target:
                raise ValueError("open requires target")
            if not os.path.exists(target):
                raise FileNotFoundError(target)
            os.startfile(target)  # type: ignore[attr-defined]
            return
        # Tier 1: Zero-mouse native UIA control invocation / value setting.
        if self._try_tier1_uia(action, step):
            return
        self.last_tier = "tier3:mouse"
        import pyautogui
        if action == "click":
            if step.get("x") is not None and step.get("y") is not None:
                cx, cy = int(step["x"]), int(step["y"])
                self._flash_ring_if_enabled(cx, cy, str(step.get("target") or ""))
                if kill_switch.is_aborted():
                    return
                pyautogui.click(cx, cy)
            else:
                raise ValueError("click requires x and y coordinates")
        elif action == "double_click":
            if step.get("x") is not None and step.get("y") is not None:
                cx, cy = int(step["x"]), int(step["y"])
                self._flash_ring_if_enabled(cx, cy, str(step.get("target") or ""))
                if kill_switch.is_aborted():
                    return
                pyautogui.doubleClick(cx, cy)
            else:
                raise ValueError("double_click requires x and y coordinates")
        elif action == "right_click":
            pyautogui.rightClick(step.get("x"), step.get("y"))
        elif action in {"type", "type_text"}:
            text = str(step.get("text", ""))
            if not text:
                return
            if text.isascii() and "\n" not in text:
                pyautogui.typewrite(text, interval=float(step.get("interval", 0.02)))
            else:
                import tkinter as tk
                r = tk.Tk()
                try:
                    r.withdraw()
                    r.clipboard_clear()
                    r.clipboard_append(text)
                    r.update()
                finally:
                    r.destroy()
                pyautogui.hotkey("ctrl", "v")
        elif action in {"press", "press_key", "press_keys", "hotkey"}:
            keys = step.get("keys", step.get("key"))
            if isinstance(keys, str):
                keys = [k.strip() for k in keys.replace("+", " ").split() if k.strip()]
            if not keys:
                raise ValueError("press requires keys")
            if len(keys) == 1:
                pyautogui.press(keys[0])
            else:
                pyautogui.hotkey(*keys)
        elif action == "scroll":
            if step.get("x") is not None and step.get("y") is not None:
                pyautogui.moveTo(int(step["x"]), int(step["y"]))
            pyautogui.scroll(int(step.get("amount", -300)))
        elif action in {"delete", "submit", "send", "purchase"}:
            if step.get("x") is not None and step.get("y") is not None:
                pyautogui.click(int(step["x"]), int(step["y"]))
            else:
                for key in ("enter", "tab"):
                    if step.get("confirm_key") == key:
                        pyautogui.press(key)
                        return
                pyautogui.press("enter")
        else:
            raise ValueError(f"unsupported drive action: {action}")

    def run_steps(self, steps: list[dict[str, Any]], max_steps: int = 20) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        self._cursor_pos = self._cursor_pos_fn()
        mouse_yield = False
        for step in steps[:max(0, max_steps)]:
            if kill_switch.is_aborted():
                results.append({"ok": False, "blocked": True, "reason": "kill switch active",
                                "aborted": True})
                break
            # Physical Mouse Yield Guard: if the user moves the cursor more than
            # the threshold unexpectedly, abort remaining steps and yield control.
            pos = self._cursor_pos_fn()
            if (
                not mouse_yield
                and self._cursor_pos is not None
                and pos is not None
            ):
                dx = pos[0] - self._cursor_pos[0]
                dy = pos[1] - self._cursor_pos[1]
                if dx * dx + dy * dy > self._mouse_yield_threshold ** 2:
                    print("[RESOURCE_GUARD] User mouse activity detected — yielding control")
                    mouse_yield = True
                    results.append({
                        "ok": False, "blocked": True, "reason": "user mouse activity",
                        "aborted": True, "mouse_yield": True,
                    })
                    break
            self._cursor_pos = pos
            results.append(self.execute_step(step))
            # Refresh baseline to our own (commanded) cursor position so a
            # legitimate Insane-initiated move does not trigger a false abort.
            self._cursor_pos = self._cursor_pos_fn()
        return results

    def run_vision_task(
        self,
        goal: str,
        lang: str = "en",
        max_steps: int = 8,
        plan_fn: Callable[[str, bytes | None], dict[str, Any]] | None = None,
        screen_capture_fn: Callable[[], Any] | None = None,
        ui_reader_fn: Callable[[], list[dict[str, Any]]] | None = None,
        app_launch: bool = True,
    ) -> dict[str, Any]:
        """Skydive Observe -> Plan -> Safety Gate -> Act -> Report loop."""
        from datetime import datetime
        import json

        goal_clean = str(goal or "").strip()
        is_hi = str(lang or "").lower() in ("hinglish", "hi")
        if not goal_clean:
            return {
                "ok": False,
                "action": "fail",
                "aborted": False,
                "speech": "Batao screen par kya karna hai." if is_hi else "Tell me what to do on screen.",
                "steps": [],
            }

        if kill_switch.is_aborted():
            return {
                "ok": False,
                "action": "aborted",
                "aborted": True,
                "speech": "Desktop agent abort ho gaya." if is_hi else "Desktop automation aborted.",
                "steps": [],
            }

        self._set_status("acting", "Navigating")
        if app_launch:
            try:
                _focus_or_launch_goal_app(goal_clean)
            except Exception:
                pass

        cap_fn = screen_capture_fn
        crop_cap_fn = self.cropped_capture_fn
        if cap_fn is None and crop_cap_fn is None and self.use_cropped_vision:
            from .screen_capture import capture_cropped_active_window
            crop_cap_fn = capture_cropped_active_window
        elif cap_fn is None:
            from .screen_capture import capture_screen
            cap_fn = capture_screen

        uia_fn = ui_reader_fn
        if uia_fn is None:
            from .ui_reader import inspect_active_window
            uia_fn = inspect_active_window
        planner = plan_fn or _default_vision_plan

        steps_limit = max(1, min(int(max_steps), 10))
        history: list[dict[str, Any]] = []
        reply_lang = "Roman Hinglish (ASCII script only)" if is_hi else "English"
        self._cursor_pos = self._cursor_pos_fn()
        prev_img = None
        prev_uia_sig = None
        skipped_unchanged = False

        for step_idx in range(1, steps_limit + 1):
            if kill_switch.is_aborted():
                return {
                    "ok": False,
                    "action": "aborted",
                    "aborted": True,
                    "speech": "Kill switch se task rok diya." if is_hi else "Task aborted by kill switch.",
                    "steps": history,
                }

            # Physical Mouse Yield Guard
            pos = self._cursor_pos_fn()
            if (
                self._cursor_pos is not None
                and pos is not None
                and (pos[0] - self._cursor_pos[0]) ** 2
                + (pos[1] - self._cursor_pos[1]) ** 2
                > self._mouse_yield_threshold ** 2
            ):
                print("[RESOURCE_GUARD] User mouse activity detected — yielding control")
                return {
                    "ok": False,
                    "action": "aborted",
                    "aborted": True,
                    "mouse_yield": True,
                    "speech": (
                        "Desktop automation rok diya — mouse hila."
                        if is_hi
                        else "Task aborted — mouse moved."
                    ),
                    "steps": history,
                }
            self._cursor_pos = pos

            self._set_status("acting", "Checking...")
            ui_elements: list[dict[str, Any]] = []
            try:
                ui_elements = uia_fn() or []
            except Exception:
                ui_elements = []

            ui_summary = []
            for el in ui_elements[:45]:
                bbox = el.get("bbox")
                if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                    cx = int((bbox[0] + bbox[2]) // 2)
                    cy = int((bbox[1] + bbox[3]) // 2)
                    ui_summary.append({
                        "name": el.get("name", ""),
                        "type": el.get("control_type", ""),
                        "center": [cx, cy],
                    })

            offset_x, offset_y = 0, 0
            if crop_cap_fn is not None and screen_capture_fn is None:
                img, crop_meta = crop_cap_fn()
                if crop_meta is not None:
                    offset_x, offset_y = int(crop_meta[0]), int(crop_meta[1])
            else:
                img = cap_fn() if cap_fn is not None else None

            uia_sig = tuple((s.get("name", ""), tuple(s.get("center", []))) for s in ui_summary[:25])
            if (
                prev_img is not None
                and img is not None
                and not skipped_unchanged
                and step_idx < steps_limit
            ):
                from .screen_capture import is_frame_unchanged
                if is_frame_unchanged(prev_img, img) and uia_sig == prev_uia_sig:
                    skipped_unchanged = True
                    history.append({"step": step_idx, "action": "skip_unchanged_frame", "ok": True})
                    time.sleep(0.35)
                    continue
            skipped_unchanged = False
            prev_img = img
            prev_uia_sig = uia_sig

            if img is not None:
                jpeg_bytes, scaled_w, scaled_h, screen_w, screen_h = _encode_jpeg_for_vision(img)
            else:
                jpeg_bytes, scaled_w, scaled_h, screen_w, screen_h = None, 1920, 1080, 1920, 1080

            now_str = datetime.now().strftime("%A, %d %B %Y %I:%M %p")
            prompt_text = (
                f"Current local date & time: {now_str}\n"
                f"Reply language for `speech`: {reply_lang}\n"
                f"Screenshot size: {scaled_w}x{scaled_h} (actual screen: {screen_w}x{screen_h})\n"
                f"User goal: {goal_clean}\n"
                f"Step {step_idx}/{steps_limit}\n"
                f"Recent steps: {json.dumps(history[-5:], ensure_ascii=False)}\n"
                f"Foreground UIA controls: {json.dumps(ui_summary, ensure_ascii=False)}"
            )

            plan = None
            last_plan_exc: BaseException | None = None
            for delay in (0.0, 0.8, 1.8):
                if delay > 0:
                    time.sleep(delay)
                try:
                    plan = planner(prompt_text, jpeg_bytes) or {}
                    last_plan_exc = None
                    break
                except Exception as exc:
                    last_plan_exc = exc
                    if not _is_transient_api_error(exc):
                        break
            if last_plan_exc is not None or plan is None:
                try:
                    print(f"[DesktopEngine] Vision planner error: {last_plan_exc}")
                except Exception:
                    pass
                return {
                    "ok": False,
                    "action": "fail",
                    "aborted": False,
                    "speech": sanitize_api_error_speech(last_plan_exc or "", lang=lang),
                    "reason": str(last_plan_exc or ""),
                    "steps": history,
                }

            action = str(plan.get("action") or "fail").strip().lower()
            speech = str(plan.get("speech") or "").strip()
            target_name = plan.get("target_name")
            reason = str(plan.get("reason") or "")

            if action in ("answer", "done", "fail"):
                default_msg = (
                    ("Kaam ho gaya." if is_hi else "Done.")
                    if action != "fail"
                    else ("Ye task complete nahi ho paya." if is_hi else "Could not complete that task.")
                )
                return {
                    "ok": action != "fail",
                    "action": action,
                    "aborted": False,
                    "speech": speech or default_msg,
                    "reason": reason,
                    "steps": history,
                }

            raw_x = plan.get("x")
            raw_y = plan.get("y")
            real_x, real_y = map_cropped_to_screen(
                raw_x, raw_y, scaled_w, scaled_h, screen_w, screen_h, offset_x=offset_x, offset_y=offset_y
            )
            if (real_x is None or real_y is None) and target_name:
                uia_coords = _match_uia_center(ui_elements, target_name)
                if uia_coords is not None:
                    real_x, real_y = uia_coords

            step_dict: dict[str, Any] = {
                "action": action,
                "target": target_name or "",
                "control": target_name or "",
                "requires_confirm": bool(plan.get("requires_confirm")),
                "confirm_prompt": speech or f"{action} {target_name or ''}".strip(),
            }
            if real_x is not None and real_y is not None:
                step_dict["x"], step_dict["y"] = real_x, real_y
            if plan.get("text") is not None:
                step_dict["text"] = str(plan["text"])
            if plan.get("keys") is not None:
                step_dict["keys"] = plan["keys"]
            if action == "scroll" and "amount" not in step_dict:
                step_dict["amount"] = -350

            self._set_status("acting", (target_name or action or "Acting")[:12])
            exec_res = self.execute_step(step_dict)
            self._cursor_pos = self._cursor_pos_fn()
            history.append({
                "step": step_idx,
                "action": action,
                "target": target_name,
                "x": real_x,
                "y": real_y,
                "ok": exec_res.get("ok"),
                "blocked": exec_res.get("blocked"),
                "reason": exec_res.get("reason") or reason,
            })

            if exec_res.get("aborted") or kill_switch.is_aborted():
                return {
                    "ok": False,
                    "action": "aborted",
                    "aborted": True,
                    "speech": "Task abort ho gaya." if is_hi else "Task aborted.",
                    "steps": history,
                }
            if exec_res.get("blocked"):
                return {
                    "ok": False,
                    "action": "blocked",
                    "aborted": False,
                    "speech": (
                        speech or exec_res.get("reason")
                        or ("Confirmation cancel ho gaya." if is_hi else "Action cancelled.")
                    ),
                    "steps": history,
                }
            time.sleep(0.35)

        return {
            "ok": False,
            "action": "max_steps",
            "aborted": False,
            "speech": (
                "Max steps complete ho gaye, task poora nahi hua."
                if is_hi else "Reached maximum steps before finishing."
            ),
            "steps": history,
        }


def execute_step(step: dict[str, Any], mode: str = "dry_run",
                 confirm_callback: Callable[[str], bool] | None = None,
                 status_callback: Callable[[str, str], None] | None = None,
                 require_confirmation: bool = True) -> dict[str, Any]:
    engine = DesktopEngine(mode=mode, confirm_callback=confirm_callback,
                           status_callback=status_callback,
                           require_confirmation=require_confirmation)
    return engine.execute_step(step)


def run_vision_task(
    goal: str,
    lang: str = "en",
    mode: str = "drive",
    max_steps: int = 8,
    confirm_callback: Callable[[str], bool] | None = None,
    status_callback: Callable[[str, str], None] | None = None,
    plan_fn: Callable[[str, bytes | None], dict[str, Any]] | None = None,
    screen_capture_fn: Callable[[], Any] | None = None,
    ui_reader_fn: Callable[[], list[dict[str, Any]]] | None = None,
    app_launch: bool = True,
) -> dict[str, Any]:
    trace_logger.trace("EXEC_START", f"desktop_vision goal={str(goal or '')[:60]!r} mode={mode}")
    engine = DesktopEngine(
        mode=mode,
        confirm_callback=confirm_callback,
        status_callback=status_callback,
        require_confirmation=True,
    )
    try:
        res = engine.run_vision_task(
            goal=goal,
            lang=lang,
            max_steps=max_steps,
            plan_fn=plan_fn,
            screen_capture_fn=screen_capture_fn,
            ui_reader_fn=ui_reader_fn,
            app_launch=app_launch,
        )
        trace_logger.trace(
            "EXEC_END",
            f"desktop_vision ok={bool(isinstance(res, dict) and res.get('ok'))} "
            f"action={res.get('action') if isinstance(res, dict) else '?'}",
        )
        return res
    except Exception:
        trace_logger.trace("EXEC_END", "desktop_vision ok=False exception")
        raise


def execute_whatsapp_send(
    recipient: str,
    message_text: str,
    *,
    lang: str = "hinglish",
    driver: Callable[[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Focus/launch WhatsApp, search recipient chat, type exact message_text, and send."""
    rec = str(recipient or "").strip()
    body = str(message_text or "").strip()
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    if not rec or not body:
        return {"ok": False, "reason": "missing_recipient_or_body"}
    if kill_switch.is_aborted():
        return {"ok": False, "aborted": True, "reason": "kill_switch"}

    if driver is not None:
        return driver(rec, body)

    try:
        focused = _focus_or_launch_goal_app("whatsapp")
        if not focused:
            return {"ok": False, "reason": "whatsapp_not_found"}
        time.sleep(1.0)
        if kill_switch.is_aborted():
            return {"ok": False, "aborted": True, "reason": "kill_switch"}

        import pyautogui
        # Open search inside WhatsApp Desktop, search recipient, enter chat, type message, send.
        pyautogui.hotkey("ctrl", "f")
        time.sleep(0.3)
        pyautogui.hotkey("ctrl", "a")
        time.sleep(0.1)
        _paste_unicode_text(rec)
        time.sleep(0.8)
        pyautogui.press("down")
        time.sleep(0.15)
        pyautogui.press("enter")
        time.sleep(0.45)

        if kill_switch.is_aborted():
            return {"ok": False, "aborted": True, "reason": "kill_switch"}

        _paste_unicode_text(body)
        time.sleep(0.2)
        pyautogui.press("enter")
        return {
            "ok": True,
            "recipient": rec,
            "body": body,
            "speech": (
                f"Ji Ariyan, {rec} ko WhatsApp message send kar diya hai."
                if is_hi else f"Sent the WhatsApp message to {rec}."
            ),
        }
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}


def guide_target_on_screen(
    target_query: str,
    *,
    lang: str = "en",
    duration: float = 4.0,
    ui_reader_fn: Callable[[], list[dict[str, Any]]] | None = None,
    highlight_fn: Callable[..., dict[str, Any]] | None = None,
    cropped_capture_fn: Callable[[], tuple[Any, tuple[int, int, int, int] | None]] | None = None,
    plan_fn: Callable[[str, bytes | None], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Guide / Annotate mode: highlight target on screen with a click-through box WITHOUT clicking."""
    needle = str(target_query or "").strip()
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    if not needle:
        msg = "Bataiye screen par kaunsa button ya option dikhana hai?" if is_hi else "Tell me which control you want me to highlight."
        return {"ok": False, "clicked": False, "speech": msg, "tts_text": msg}

    uia_fn = ui_reader_fn
    if uia_fn is None:
        from .ui_reader import inspect_active_window
        uia_fn = inspect_active_window
    hl_fn = highlight_fn
    if hl_fn is None:
        from .overlay import highlight_target
        hl_fn = highlight_target

    elements = uia_fn() or []
    matched_bbox = None
    matched_name = needle
    n_low = needle.lower()
    for el in elements:
        ename = str(el.get("name") or "").strip()
        aid = str(el.get("automation_id") or "").strip()
        if n_low in ename.lower() or (aid and n_low in aid.lower()):
            bbox = el.get("bbox")
            if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                matched_bbox = list(bbox)
                matched_name = ename or aid
                if n_low == ename.lower() or n_low == aid.lower():
                    break

    # Tier 2 fallback: Cropped Vision locate-only (never clicks)
    if matched_bbox is None:
        cap_crop = cropped_capture_fn
        if cap_crop is None:
            from .screen_capture import capture_cropped_active_window
            cap_crop = capture_cropped_active_window
        planner = plan_fn or _default_vision_plan
        try:
            img, crop_meta = cap_crop()
            if img is not None:
                ox = int(crop_meta[0]) if crop_meta else 0
                oy = int(crop_meta[1]) if crop_meta else 0
                jpeg_bytes, sw, sh, cw, ch = _encode_jpeg_for_vision(img)
                prompt = (
                    f"LOCATE ONLY (do NOT execute any action): find the UI element '{needle}' "
                    "and return its center in JSON keys x, y, target_name."
                )
                plan = planner(prompt, jpeg_bytes) or {}
                rx, ry = map_cropped_to_screen(plan.get("x"), plan.get("y"), sw, sh, cw, ch, offset_x=ox, offset_y=oy)
                if rx is not None and ry is not None:
                    matched_bbox = [rx - 22, ry - 22, rx + 22, ry + 22]
                    matched_name = str(plan.get("target_name") or needle)
        except Exception:
            pass

    if matched_bbox is None:
        disp = (
            f"Abhi screen par '{needle}' clear dikh nahi raha hai Ariyan."
            if is_hi else f"I couldn't find '{needle}' on the active window right now."
        )
        tts_txt = f"अभी स्क्रीन पर {needle} साफ दिख नहीं रहा है।" if is_hi else disp
        return {"ok": False, "clicked": False, "speech": disp, "tts_text": tts_txt}

    hl_res = hl_fn(matched_bbox, caption=f"Click: {matched_name}"[:42], duration=duration, blocking=False)
    disp = (
        f"Woh raha '{matched_name}', maine screen par highlight kar diya hai."
        if is_hi else f"There is {matched_name} — I highlighted it on your screen."
    )
    tts_txt = f"वह रहा {matched_name}, मैंने स्क्रीन पर हाईलाइट कर दिया है।" if is_hi else disp
    return {
        "ok": True,
        "clicked": False,
        "target": matched_name,
        "bbox": matched_bbox,
        "overlay": hl_res,
        "speech": disp,
        "tts_text": tts_txt,
    }
