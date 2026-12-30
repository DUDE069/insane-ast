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
                 settle_timeout: float = 2.0) -> None:
        if mode not in VALID_MODES:
            raise ValueError(f"mode must be one of {sorted(VALID_MODES)}")
        self.mode = mode
        self.confirm_callback = confirm_callback
        self.status_callback = status_callback
        self.require_confirmation = require_confirmation
        self.settle_timeout = settle_timeout
        self.last_route = "smart"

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
        import pyautogui
        if action == "click":
            if step.get("x") is not None and step.get("y") is not None:
                pyautogui.click(int(step["x"]), int(step["y"]))
            else:
                raise ValueError("click requires x and y coordinates")
        elif action == "double_click":
            if step.get("x") is not None and step.get("y") is not None:
                pyautogui.doubleClick(int(step["x"]), int(step["y"]))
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
        for step in steps[:max(0, max_steps)]:
            if kill_switch.is_aborted():
                results.append({"ok": False, "blocked": True, "reason": "kill switch active",
                                "aborted": True})
                break
            results.append(self.execute_step(step))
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
        if cap_fn is None:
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

        for step_idx in range(1, steps_limit + 1):
            if kill_switch.is_aborted():
                return {
                    "ok": False,
                    "action": "aborted",
                    "aborted": True,
                    "speech": "Kill switch se task rok diya." if is_hi else "Task aborted by kill switch.",
                    "steps": history,
                }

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

            img = cap_fn()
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
            real_x, real_y = scale_coordinates(raw_x, raw_y, scaled_w, scaled_h, screen_w, screen_h)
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
