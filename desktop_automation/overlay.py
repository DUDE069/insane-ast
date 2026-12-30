"""Lazy-loaded Win32/GDI click-through on-screen highlight & caption overlay.

Strictly lazy: never imported at startup. Uses pure stdlib `ctypes` GDI+User32
layered color-key windows with WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_TOPMOST
| WS_EX_NOACTIVATE so every pixel is 100% click-through and never steals focus.
Destroys windows and GDI handles immediately after each annotation (0 idle RAM).
"""
from __future__ import annotations

import ctypes
import os
import threading
import time
from typing import Any, Callable

from . import kill_switch

_WS_POPUP = 0x80000000
_WS_VISIBLE = 0x10000000
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_LAYERED = 0x00080000
_WS_EX_NOACTIVATE = 0x08000000
_LWA_COLORKEY = 0x00000001
_SW_SHOWNOACTIVATE = 4
_VK_ESCAPE = 0x1B
_PS_SOLID = 0
_TRANSPARENT_MODE = 1
_NULL_BRUSH = 5

# Chroma color-key (near-black sentinel never used by the ring or dark caption pill).
_COLORKEY_RGB = (1, 2, 3)


def _rgb(r: int, g: int, b: int) -> int:
    return (int(r) & 0xFF) | ((int(g) & 0xFF) << 8) | ((int(b) & 0xFF) << 16)


def is_preclick_overlay_enabled() -> bool:
    raw = os.getenv("INSANE_PRECLICK_OVERLAY", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def normalize_target_rect(bbox_or_point: Any) -> tuple[int, int, int, int]:
    """Convert `(x, y)` or `[left, top, right, bottom]` into `(left, top, right, bottom)`."""
    if isinstance(bbox_or_point, (list, tuple)):
        if len(bbox_or_point) == 4:
            l, t, r, b = (int(bbox_or_point[0]), int(bbox_or_point[1]), int(bbox_or_point[2]), int(bbox_or_point[3]))
            if r < l:
                l, r = r, l
            if b < t:
                t, b = b, t
            if (r - l) < 16:
                cx = (l + r) // 2
                l, r = cx - 18, cx + 18
            if (b - t) < 16:
                cy = (t + b) // 2
                t, b = cy - 18, cy + 18
            return (l - 4, t - 4, r + 4, b + 4)
        if len(bbox_or_point) == 2:
            cx, cy = int(bbox_or_point[0]), int(bbox_or_point[1])
            return (cx - 22, cy - 22, cx + 22, cy + 22)
    raise ValueError("bbox_or_point must be a 2-tuple (x, y) or 4-tuple [left, top, right, bottom]")


def compute_overlay_layout(
    target_rect: tuple[int, int, int, int],
    caption: str = "",
    screen_w: int = 1920,
    screen_h: int = 1080,
) -> dict[str, Any]:
    """Compute a tight, non-fullscreen Win32 window rectangle around target + caption."""
    tl, tt, tr, tb = target_rect
    pad = 8
    cap = str(caption or "").strip()[:48]
    cap_h = 28 if cap else 0
    cap_w = max(tr - tl, min(320, len(cap) * 8 + 26)) if cap else (tr - tl)

    win_w = max((tr - tl) + pad * 2, cap_w + pad * 2)
    place_above = tt >= (cap_h + pad + 14)
    if cap_h > 0 and place_above:
        win_top = tt - cap_h - pad - 4
        win_bottom = tb + pad
    elif cap_h > 0:
        win_top = tt - pad
        win_bottom = tb + cap_h + pad + 4
    else:
        win_top = tt - pad
        win_bottom = tb + pad

    win_left = max(0, min(max(0, screen_w - win_w), tl - pad))
    win_top = max(0, min(max(0, screen_h - (win_bottom - win_top)), win_top))
    win_h = max(44, win_bottom - win_top)

    rel_target = (tl - win_left, tt - win_top, tr - win_left, tb - win_top)
    rel_cap = None
    if cap_h > 0:
        if place_above:
            rel_cap = (pad, 2, min(win_w - pad, pad + cap_w), 2 + cap_h)
        else:
            rel_cap = (pad, rel_target[3] + 6, min(win_w - pad, pad + cap_w), rel_target[3] + 6 + cap_h)
    return {
        "window_rect": (int(win_left), int(win_top), int(win_w), int(win_h)),
        "target_rect_local": rel_target,
        "caption_rect_local": rel_cap,
        "caption": cap,
    }


def _render_win32_overlay(
    layout: dict[str, Any],
    duration: float,
    ring_color: tuple[int, int, int],
    stop_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Create, paint, pump until timeout/ESC/abort, and destroy Win32 overlay safely."""
    if os.name != "nt":
        return {"ok": False, "shown": False, "reason": "non_windows"}

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    kernel32 = ctypes.windll.kernel32
    hinst = kernel32.GetModuleHandleW(None)
    cls_name = f"INSANE_SKYDIVE_OVERLAY_{threading.get_ident()}"

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_uint),
            ("style", ctypes.c_uint),
            ("lpfnWndProc", ctypes.WINFUNCTYPE(ctypes.c_longlong, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint64, ctypes.c_int64)),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", ctypes.c_void_p),
            ("hIcon", ctypes.c_void_p),
            ("hCursor", ctypes.c_void_p),
            ("hbrBackground", ctypes.c_void_p),
            ("lpszMenuName", ctypes.c_wchar_p),
            ("lpszClassName", ctypes.c_wchar_p),
            ("hIconSm", ctypes.c_void_p),
        ]

    class _RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class _PAINTSTRUCT(ctypes.Structure):
        _fields_ = [
            ("hdc", ctypes.c_void_p),
            ("fErase", ctypes.c_int),
            ("rcPaint", _RECT),
            ("fRestore", ctypes.c_int),
            ("fIncUpdate", ctypes.c_int),
            ("rgbReserved", ctypes.c_byte * 32),
        ]

    class _MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", ctypes.c_void_p),
            ("message", ctypes.c_uint),
            ("wParam", ctypes.c_uint64),
            ("lParam", ctypes.c_int64),
            ("time", ctypes.c_uint),
            ("pt_x", ctypes.c_long),
            ("pt_y", ctypes.c_long),
        ]

    def _paint(hdc: int) -> None:
        wx, wy, ww, wh = layout["window_rect"]
        key_brush = gdi32.CreateSolidBrush(_rgb(*_COLORKEY_RGB))
        rc_full = _RECT(0, 0, ww, wh)
        user32.FillRect(hdc, ctypes.byref(rc_full), key_brush)
        gdi32.DeleteObject(key_brush)

        # Glowing outer + crisp inner target box
        tl, tt, tr, tb = layout["target_rect_local"]
        outer_pen = gdi32.CreatePen(_PS_SOLID, 4, _rgb(*ring_color))
        inner_pen = gdi32.CreatePen(_PS_SOLID, 2, _rgb(255, 255, 255))
        null_brush = gdi32.GetStockObject(_NULL_BRUSH)
        old_b = gdi32.SelectObject(hdc, null_brush)
        old_p = gdi32.SelectObject(hdc, outer_pen)
        gdi32.RoundRect(hdc, tl, tt, tr, tb, 10, 10)
        gdi32.SelectObject(hdc, inner_pen)
        gdi32.RoundRect(hdc, tl + 2, tt + 2, tr - 2, tb - 2, 8, 8)
        gdi32.SelectObject(hdc, old_p)
        gdi32.SelectObject(hdc, old_b)
        gdi32.DeleteObject(outer_pen)
        gdi32.DeleteObject(inner_pen)

        cap_rect = layout.get("caption_rect_local")
        cap_text = layout.get("caption") or ""
        if cap_rect and cap_text:
            cl, ct, cr, cb = cap_rect
            pill_brush = gdi32.CreateSolidBrush(_rgb(18, 24, 38))
            pill_pen = gdi32.CreatePen(_PS_SOLID, 1, _rgb(*ring_color))
            ob = gdi32.SelectObject(hdc, pill_brush)
            op = gdi32.SelectObject(hdc, pill_pen)
            gdi32.RoundRect(hdc, cl, ct, cr, cb, 8, 8)
            gdi32.SelectObject(hdc, op)
            gdi32.SelectObject(hdc, ob)
            gdi32.DeleteObject(pill_brush)
            gdi32.DeleteObject(pill_pen)

            hfont = gdi32.CreateFontW(-13, 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")
            of = gdi32.SelectObject(hdc, hfont)
            gdi32.SetBkMode(hdc, _TRANSPARENT_MODE)
            gdi32.SetTextColor(hdc, _rgb(241, 245, 249))
            trc = _RECT(cl + 6, ct, cr - 6, cb)
            user32.DrawTextW(hdc, cap_text, -1, ctypes.byref(trc), 0x25)  # DT_CENTER | DT_VCENTER | DT_SINGLELINE
            gdi32.SelectObject(hdc, of)
            gdi32.DeleteObject(hfont)

    user32.DefWindowProcW.restype = ctypes.c_longlong
    user32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint64, ctypes.c_int64]

    @ctypes.WINFUNCTYPE(ctypes.c_longlong, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint64, ctypes.c_int64)
    def _wnd_proc(hwnd, msg, wparam, lparam):
        if msg == 15:  # WM_PAINT
            ps = _PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            if hdc:
                _paint(hdc)
                user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    bg_brush = gdi32.CreateSolidBrush(_rgb(*_COLORKEY_RGB))
    wc = _WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
    wc.lpfnWndProc = _wnd_proc
    wc.hInstance = hinst
    wc.hbrBackground = bg_brush
    wc.lpszClassName = cls_name

    hwnd = None
    atom = user32.RegisterClassExW(ctypes.byref(wc))
    try:
        if not atom:
            return {"ok": False, "shown": False, "reason": "register_class_failed"}
        wx, wy, ww, wh = layout["window_rect"]
        ex_style = _WS_EX_TOPMOST | _WS_EX_TRANSPARENT | _WS_EX_TOOLWINDOW | _WS_EX_LAYERED | _WS_EX_NOACTIVATE
        hwnd = user32.CreateWindowExW(
            ex_style, cls_name, "", _WS_POPUP | _WS_VISIBLE,
            wx, wy, ww, wh, None, None, hinst, None,
        )
        if not hwnd:
            return {"ok": False, "shown": False, "reason": "create_window_failed"}

        user32.SetLayeredWindowAttributes(hwnd, _rgb(*_COLORKEY_RGB), 0, _LWA_COLORKEY)
        user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)
        user32.UpdateWindow(hwnd)

        deadline = time.monotonic() + max(0.05, float(duration))
        msg_obj = _MSG()
        while time.monotonic() < deadline:
            if kill_switch.is_aborted() or (stop_check is not None and stop_check()):
                break
            if user32.GetAsyncKeyState(_VK_ESCAPE) & 0x8000:
                break
            while user32.PeekMessageW(ctypes.byref(msg_obj), hwnd, 0, 0, 1):
                user32.TranslateMessage(ctypes.byref(msg_obj))
                user32.DispatchMessageW(ctypes.byref(msg_obj))
            time.sleep(0.02)
        return {"ok": True, "shown": True, "window_rect": layout["window_rect"], "caption": layout["caption"]}
    finally:
        if hwnd:
            try:
                user32.DestroyWindow(hwnd)
            except Exception:
                pass
        try:
            user32.UnregisterClassW(cls_name, hinst)
        except Exception:
            pass
        try:
            gdi32.DeleteObject(bg_brush)
        except Exception:
            pass


def highlight_target(
    bbox_or_point: Any,
    caption: str = "",
    duration: float = 4.0,
    *,
    ring_color: tuple[int, int, int] = (34, 211, 238),
    blocking: bool = False,
    stop_check: Callable[[], bool] | None = None,
    render_driver: Callable[[dict[str, Any], float, tuple[int, int, int]], Any] | None = None,
) -> dict[str, Any]:
    """Draw a temporary click-through highlight box + caption around bbox_or_point (zero click)."""
    target_rect = normalize_target_rect(bbox_or_point)
    try:
        if os.name == "nt":
            sw = int(ctypes.windll.user32.GetSystemMetrics(0) or 1920)
            sh = int(ctypes.windll.user32.GetSystemMetrics(1) or 1080)
        else:
            sw, sh = 1920, 1080
    except Exception:
        sw, sh = 1920, 1080

    layout = compute_overlay_layout(target_rect, caption=caption, screen_w=sw, screen_h=sh)

    if render_driver is not None:
        render_driver(layout, float(duration), ring_color)
        return {
            "ok": True,
            "shown": True,
            "clicked": False,
            "target_rect": target_rect,
            "layout": layout,
            "duration": float(duration),
        }

    if blocking:
        res = _render_win32_overlay(layout, duration=duration, ring_color=ring_color, stop_check=stop_check)
        return {**res, "clicked": False, "target_rect": target_rect, "layout": layout, "duration": float(duration)}

    th = threading.Thread(
        target=_render_win32_overlay,
        args=(layout, duration, ring_color, stop_check),
        name="insane-skydive-overlay",
        daemon=True,
    )
    th.start()
    return {
        "ok": True,
        "shown": True,
        "async": True,
        "clicked": False,
        "target_rect": target_rect,
        "layout": layout,
        "duration": float(duration),
    }


def flash_pre_click_ring(
    x: int,
    y: int,
    label: str = "",
    duration: float = 0.25,
    *,
    enabled: bool | None = None,
    driver: Callable[[dict[str, Any], float, tuple[int, int, int]], Any] | None = None,
) -> bool:
    """Briefly highlight (x, y) before an automated mouse click (~250ms, ESC-cancellable)."""
    if enabled is None:
        enabled = is_preclick_overlay_enabled()
    if not enabled:
        return False
    if kill_switch.is_aborted():
        return False
    res = highlight_target(
        (int(x), int(y)),
        caption=label,
        duration=min(0.45, max(0.05, float(duration))),
        ring_color=(56, 189, 248),
        blocking=True,
        render_driver=driver,
    )
    return bool(res.get("ok"))
