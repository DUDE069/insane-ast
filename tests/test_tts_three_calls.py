"""Real Windows SAPI5 regression test: 3 consecutive speak() calls.

Catches the classic pyttsx3 bug where utterance #2/#3 hangs or goes silent
when a single engine instance is reused across runAndWait() calls.
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ai_assistant  # noqa: E402


def main() -> int:
    timings = []
    for i in range(1, 4):
        t0 = time.monotonic()
        ai_assistant.speak(f"T T S test call {i}.")
        elapsed = time.monotonic() - t0
        timings.append(round(elapsed, 3))
        assert elapsed < 20.0, f"call {i} stalled for {elapsed:.2f}s"
    print("TTS_3_CALL_PASS", timings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
