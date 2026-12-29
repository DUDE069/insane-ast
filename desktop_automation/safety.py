"""Explicit confirmation gate for destructive / irreversible desktop actions."""
from __future__ import annotations

import re

_RISKY_CONTROL = re.compile(
    r"\b(?:send|submit|delete|remove|erase|discard|pay|buy|purchase|order|checkout|"
    r"post|publish|transfer|uninstall|reset|format|shutdown|sign\s*out|log\s*out|confirm)\b",
    re.I,
)
_RISKY_WORDS = (
    "rm -rf", "del /", "format ", "drop table", "shutdown", "mkfs",
    "remove-item", "rmdir ", "erase ", "factory reset",
)
_RISKY_COMBOS = (
    {"shift", "delete"},
    {"alt", "f4"},
    {"command", "q"},
    {"cmd", "q"},
    {"ctrl", "shift", "delete"},
    {"delete"},
)
_RISKY_OPEN_SUFFIXES = (".exe", ".msi", ".bat", ".cmd", ".ps1", ".sh", ".vbs", ".scr")
_ACTION_TOOLS = {
    "click", "double_click", "right_click", "press", "press_key", "press_keys",
    "hotkey", "drag", "type_text", "type", "scroll", "open", "launch", "run",
    "delete", "submit", "send", "purchase",
}


def _normalize_keys(keys) -> set[str]:
    if isinstance(keys, str):
        keys = re.split(r"[+\s,]+", keys.strip())
    out = set()
    for k in keys or []:
        k = str(k).strip().lower()
        if k in ("ctrl", "control"):
            k = "ctrl"
        elif k in ("cmd", "win", "windows", "super"):
            k = "cmd"
        elif k in ("option", "opt"):
            k = "alt"
        out.add(k)
    return out


def needs_review(name: str, args: dict | None = None, confirm_all: bool = False,
                 control: str | None = None) -> bool:
    """True when a step should require explicit user confirmation.

    `name` is the action/tool name, `args` its dict payload, `control` an
    optional human-readable control label (e.g. button "Send").
    """
    args = args or {}
    action = str(name or "").strip().lower()
    if confirm_all or args.get("sensitive"):
        return True
    if action in {"delete", "submit", "send", "purchase"}:
        return True
    if action not in _ACTION_TOOLS and action not in {"click", "press"}:
        return False

    target = " ".join(str(x) for x in (
        control or "", args.get("control", ""), args.get("target", ""),
        args.get("name", ""), args.get("selector", ""),
    ) if x)
    # Clicking/pressing a named risky control (Send/Submit/Delete/Purchase...).
    if _RISKY_CONTROL.search(target):
        return True
    if action in {"press_keys", "press_key", "press", "hotkey"}:
        keys = args.get("keys", args.get("key", ""))
        if keys:
            normalized = _normalize_keys(keys)
            if normalized in _normalize_keys(f for f in ("delete",)):
                # A bare Delete key press is gated too.
                return True
            for combo in _RISKY_COMBOS:
                if set(combo) <= normalized:
                    return True
            if "delete" in normalized or "backspace" in normalized:
                return True
    if action in {"type_text", "type", "run"}:
        text = str(args.get("text", args.get("command", ""))).lower()
        if any(w in text for w in _RISKY_WORDS):
            return True
    if action in {"open", "launch"}:
        target_l = target.lower()
        if target_l.endswith(_RISKY_OPEN_SUFFIXES):
            return True
    return False


def describe(name: str, args: dict | None = None, control: str | None = None) -> str:
    args = args or {}
    shown = {k: v for k, v in args.items() if k not in ("sensitive", "reason")}
    text = f"{name}({', '.join(f'{k}={v!r}' for k, v in shown.items())})"
    if control:
        text += f" on {control}"
    return text
