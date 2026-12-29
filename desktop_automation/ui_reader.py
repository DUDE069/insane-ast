"""Windows UI Automation reader with strict COM apartment ownership.

All COM / UIA calls happen inside a dedicated short-lived worker thread that
calls CoInitialize() on entry and CoUninitialize() on exit. Only plain Python
dicts cross the thread boundary (never COM interface pointers).
"""
from __future__ import annotations

import queue
import threading
from typing import Any

MAX_NODES = 1200
MAX_DEPTH = 24

# UIA_*PropertyId values
_BOUNDING_RECTANGLE = 30001
_CONTROL_TYPE = 30003
_NAME = 30005
_IS_ENABLED = 30010
_AUTOMATION_ID = 30011
_IS_PASSWORD = 30019

_CONTROL_TYPES = {
    50000: "Button", 50001: "Calendar", 50002: "CheckBox", 50003: "ComboBox",
    50004: "Edit", 50005: "Hyperlink", 50006: "Image", 50007: "ListItem",
    50008: "List", 50009: "Menu", 50010: "MenuBar", 50011: "MenuItem",
    50012: "ProgressBar", 50013: "RadioButton", 50014: "ScrollBar",
    50015: "Slider", 50016: "Spinner", 50017: "StatusBar", 50018: "Tab",
    50019: "TabItem", 50020: "Text", 50021: "ToolBar", 50022: "ToolTip",
    50023: "Tree", 50024: "TreeItem", 50025: "Custom", 50026: "Group",
    50027: "Thumb", 50028: "DataGrid", 50029: "DataItem", 50030: "Document",
    50031: "SplitButton", 50032: "Window", 50033: "Pane", 50034: "Header",
    50035: "HeaderItem", 50036: "Table", 50037: "TitleBar",
    50038: "Separator", 50039: "SemanticZoom", 50040: "AppBar",
}

last_error: str = ""


def _read_worker(hwnd: int | None, out: "queue.Queue[tuple[list[dict[str, Any]], str]]") -> None:
    """Runs on its own thread. Owns COM init/uninit and returns only dicts."""
    import comtypes
    elements: list[dict[str, Any]] = []
    err = ""
    com_initialized = False
    try:
        try:
            comtypes.CoInitialize()
            com_initialized = True
        except OSError:
            # Thread already initialized COM in another mode; still usable.
            com_initialized = False

        import ctypes
        from comtypes.client import CreateObject, GetModule

        mod = GetModule("UIAutomationCore.dll")
        uia = CreateObject(mod.CUIAutomation, interface=mod.IUIAutomation)
        target = int(hwnd) if hwnd else int(ctypes.windll.user32.GetForegroundWindow())
        if not target:
            out.put((elements, "no foreground window"))
            return

        cache = uia.CreateCacheRequest()
        for prop in (_BOUNDING_RECTANGLE, _CONTROL_TYPE, _NAME, _IS_ENABLED,
                     _AUTOMATION_ID, _IS_PASSWORD):
            cache.AddProperty(prop)
        cache.TreeScope = mod.TreeScope_Subtree
        cache.TreeFilter = uia.ControlViewCondition

        root = uia.ElementFromHandleBuildCache(target, cache)
        if root is None:
            out.put((elements, "ElementFromHandleBuildCache returned None"))
            return

        budget = MAX_NODES
        stack: list[tuple[Any, int]] = [(root, 0)]
        while stack and budget > 0:
            element, depth = stack.pop()
            budget -= 1
            try:
                if bool(element.CachedIsPassword):
                    continue
                r = element.CachedBoundingRectangle
                left, top, right, bottom = int(r.left), int(r.top), int(r.right), int(r.bottom)
                name = str(element.CachedName or "").strip()
                auto_id = str(element.CachedAutomationId or "").strip()
                control_type = _CONTROL_TYPES.get(int(element.CachedControlType), "Custom")
                if (right > left and bottom > top) and (name or auto_id):
                    elements.append({
                        "name": name[:120],
                        "control_type": control_type,
                        "bbox": [left, top, right, bottom],
                        "automation_id": auto_id[:120],
                    })
                if depth < MAX_DEPTH:
                    kids = element.GetCachedChildren()
                    if kids is not None:
                        count = int(kids.Length)
                        for i in range(count - 1, -1, -1):
                            stack.append((kids.GetElement(i), depth + 1))
            except Exception as item_err:
                err = f"item read error: {item_err}"
                continue
        out.put((elements, "" if elements else err))
    except Exception as exc:
        out.put((elements, f"UIA unavailable: {exc}"))
    finally:
        if com_initialized:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


def inspect_window(hwnd: int | None = None, timeout: float = 6.0) -> list[dict[str, Any]]:
    """Return plain dict controls for hwnd / foreground window; [] on failure."""
    global last_error
    out: "queue.Queue[tuple[list[dict[str, Any]], str]]" = queue.Queue(maxsize=1)
    worker = threading.Thread(target=_read_worker, args=(hwnd, out),
                              name="insane-uia-reader", daemon=True)
    worker.start()
    worker.join(timeout=timeout)
    if worker.is_alive():
        last_error = "UIA worker timed out"
        return []
    try:
        elements, err = out.get_nowait()
    except queue.Empty:
        last_error = "UIA worker returned no result"
        return []
    last_error = err
    return elements


def inspect_active_window() -> list[dict[str, Any]]:
    """Convenience wrapper for the foreground window."""
    return inspect_window(None)
