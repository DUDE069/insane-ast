"""Startup RAM / import smoke gate in a clean child interpreter.

Verifies importing ai_assistant does NOT load tkinter, cv2, pyautogui,
faster_whisper or torch, and reports startup seconds + RSS MB.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CHILD = r"""
import json, os, sys, time
sys.path.insert(0, os.getcwd())
t0 = time.perf_counter()
import ai_assistant
elapsed = time.perf_counter() - t0
forbidden = (
    "tkinter",
    "cv2",
    "PIL",
    "pyautogui",
    "faster_whisper",
    "torch",
    "pyttsx3",
    "mss",
    "desktop_automation.engine",
    "desktop_automation.overlay",
    "relay_bridge",
    "cloud_dispatcher",
    "notifier_triage",
    "comtypes",
    "web_intel",
    "ecosystem_sync",
    "edge_tts",
    "audio_guard",
    "system_admin",
    "system_controls",
    "file_explorer_agent",
    "watcher_workflows",
)
loaded = [m for m in forbidden if m in sys.modules]
try:
    import psutil
    rss = psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024)
except Exception:
    rss = -1.0
# Confirm lazy launcher owns the registry + resolver.
assert hasattr(ai_assistant, "resolve_and_open_app")
assert hasattr(ai_assistant, "parse_open_command")
# Stdlib-only trace logger must be wired at startup without pulling feature modules.
assert "trace_logger" in sys.modules
assert hasattr(ai_assistant, "trace_logger")
print("RESULT_JSON=" + json.dumps({
    "startup_seconds": round(elapsed, 3),
    "rss_mb": round(rss, 1),
    "forbidden_loaded": loaded,
    "sys_modules_count": len(sys.modules),
}))
"""


def main() -> int:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", CHILD],
        cwd=str(ROOT), capture_output=True, text=True, timeout=120, env=env,
    )
    print(proc.stdout.strip())
    if proc.returncode != 0:
        print(proc.stderr, file=sys.stderr)
        return proc.returncode
    line = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT_JSON=")]
    assert line, proc.stdout
    data = json.loads(line[-1].split("=", 1)[1])
    assert data["forbidden_loaded"] == [], data
    assert 0 < data["rss_mb"] <= 60.0, data
    assert data["startup_seconds"] <= 1.2, data
    print(f"STARTUP_SMOKE_PASS: startup={data['startup_seconds']}s "
          f"RSS={data['rss_mb']} MB forbidden_loaded={data['forbidden_loaded']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
