"""Lazy-loaded screen capture + settle detection.

Uses mss when installed, otherwise falls back to Pillow's ImageGrab. Neither
dependency is imported until capture_screen()/wait_for_settle() is called.
"""
from __future__ import annotations

import time
from typing import Any, Callable

_VISIBLE_DELTA = 24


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
