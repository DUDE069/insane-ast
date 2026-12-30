"""Lazy-loaded screen capture + settle detection.

Uses mss when installed, otherwise falls back to Pillow's ImageGrab. Neither
dependency is imported until capture_screen()/wait_for_settle() is called.
"""
from __future__ import annotations

import ctypes
import os
import time
from typing import Any, Callable

_VISIBLE_DELTA = 24


def get_foreground_window_rect() -> tuple[int, int, int, int] | None:
    """Return (left, top, right, bottom) of active window, or None if invalid/desktop."""
    if os.name != "nt":
        return None
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        cls = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls, 128)
        if cls.value.lower() in ("progman", "workerw", "shell_traywnd"):
            return None

        class _RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        rc = _RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return None
        left, top, right, bottom = int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)
        if (right - left) < 80 or (bottom - top) < 80:
            return None
        # Clamp within primary screen bounds cleanly
        sw = int(user32.GetSystemMetrics(0) or 1920)
        sh = int(user32.GetSystemMetrics(1) or 1080)
        left = max(0, min(sw - 1, left))
        top = max(0, min(sh - 1, top))
        right = max(left + 1, min(sw, right))
        bottom = max(top + 1, min(sh, bottom))
        return (left, top, right, bottom)
    except Exception:
        return None


def capture_cropped_active_window(
    bbox: tuple[int, int, int, int] | None = None,
    grab_fn: Callable[[], Any] | None = None,
) -> tuple[Any, tuple[int, int, int, int] | None]:
    """Capture ONLY the active target window bbox and return (img, (ox, oy, w, h) | None)."""
    box = bbox if bbox is not None else get_foreground_window_rect()
    if box is None or len(box) != 4:
        full = grab_fn() if grab_fn is not None else capture_screen()
        return full, None

    left, top, right, bottom = (int(box[0]), int(box[1]), int(box[2]), int(box[3]))
    w, h = right - left, bottom - top
    if w <= 0 or h <= 0:
        full = grab_fn() if grab_fn is not None else capture_screen()
        return full, None

    if grab_fn is None:
        try:
            import mss  # lazy heavy dependency
            from PIL import Image
            factory = getattr(mss, "MSS", None) or getattr(mss, "mss", None)
            if factory is not None:
                with factory() as sct:
                    raw = sct.grab({"left": left, "top": top, "width": w, "height": h})
                    return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX"), (left, top, w, h)
        except Exception:
            pass

    full_or_img = grab_fn() if grab_fn is not None else capture_screen()
    if full_or_img is None:
        return None, None
    try:
        fw, fh = full_or_img.size
        if fw > w or fh > h:
            return full_or_img.crop((left, top, right, bottom)), (left, top, w, h)
        return full_or_img, (left, top, w, h)
    except Exception:
        return full_or_img, None


def is_frame_unchanged(prev_img: Any, cur_img: Any, threshold: float = 0.002) -> bool:
    """Fast perceptual check to skip duplicate Vision calls when active window has not changed."""
    if prev_img is None or cur_img is None:
        return False
    return changed_share(prev_img, cur_img) <= float(threshold)


def _capture_with_mss():
    import mss  # lazy heavy dependency
    from PIL import Image
    factory = getattr(mss, "MSS", None) or getattr(mss, "mss", None)
    if factory is None:
        raise RuntimeError("mss has no MSS/mss class")
    with factory() as sct:
        monitors = sct.monitors or []
        mon = monitors[1] if len(monitors) > 1 else monitors[0]
        raw = sct.grab(mon)
    return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def _capture_with_pil():
    from PIL import ImageGrab  # lazy fallback already installed with Pillow
    return ImageGrab.grab()


def capture_screen():
    """Return a PIL Image of the primary screen, or None if capture fails."""
    try:
        return _capture_with_mss()
    except Exception:
        try:
            return _capture_with_pil()
        except Exception:
            return None


def changed_share(a: Any, b: Any) -> float:
    """Share of pixels (0..1) visibly different between two PIL images."""
    if a is None or b is None:
        return 1.0
    try:
        if a.size != b.size:
            return 1.0
        from PIL import ImageChops
        diff = ImageChops.difference(a.convert("L"), b.convert("L"))
        mask = diff.point(lambda v: 255 if v > _VISIBLE_DELTA else 0)
        pixels = mask.histogram()[255]
        total = a.width * a.height
        return float(pixels) / float(total) if total else 0.0
    except Exception:
        return 1.0


def wait_for_settle(timeout: float = 3.0, interval: float = 0.12,
                    threshold: float = 0.002,
                    capture_fn: Callable[[], Any] | None = None) -> bool:
    """Wait briefly until consecutive captures stop changing (animations done)."""
    cap = capture_fn or capture_screen
    deadline = time.monotonic() + max(0.0, timeout)
    prev = None
    while True:
        current = cap()
        if current is None:
            return False
        if prev is not None and changed_share(prev, current) <= threshold:
            return True
        prev = current
        if time.monotonic() >= deadline:
            return False
        time.sleep(max(0.01, interval))
