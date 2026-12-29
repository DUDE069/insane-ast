"""Headless Milestone 3 gate: WebSocket notch bridge state machine + throttle.

Cycles the full AssistantFace protocol:
    ready -> listening -> thinking -> acting -> speaking -> error -> idle

Verifies:
- JSON payload shape {state, speaker, audio_level, status_text}
- idle socket gets zero unsolicited traffic
- audio updates are throttled near ~25 Hz (never reaching the client at 200 Hz)
- error auto-resets to idle after ~1.5 s
- asyncio/websockets are not imported until the bridge starts
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import notch_bridge  # noqa: E402

EXPECTED_KEYS = {"state", "speaker", "audio_level", "status_text"}


def _assert_payload(msg: dict) -> None:
    assert set(msg.keys()) == EXPECTED_KEYS, msg
    assert msg["state"] in notch_bridge.VALID_STATES, msg
    assert msg["speaker"] in notch_bridge.VALID_SPEAKERS, msg
    assert isinstance(msg["audio_level"], (int, float)) and 0.0 <= msg["audio_level"] <= 1.0, msg
    assert isinstance(msg["status_text"], str), msg


async def _recv(ws, timeout: float = 1.5) -> dict:
    raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
    return json.loads(raw)


async def _expect_none(ws, window: float = 0.25) -> None:
    try:
        raw = await asyncio.wait_for(ws.recv(), timeout=window)
    except asyncio.TimeoutError:
        return
    raise AssertionError(f"expected silence, got {raw!r}")


async def _run(bridge: notch_bridge.NotchBridge) -> dict:
    import websockets

    uri = f"ws://127.0.0.1:{bridge.port}/insane-face"
    # 1. Wrong path must be rejected with 1008.
    bad_rejected = False
    try:
        async with websockets.connect(f"ws://127.0.0.1:{bridge.port}/wrong") as bad:
            try:
                await asyncio.wait_for(bad.recv(), timeout=1.0)
            except Exception:
                bad_rejected = True
    except Exception:
        bad_rejected = True
    assert bad_rejected, "wrong WebSocket path was accepted"

    # 2. Idle connect: no initial traffic at all.
    async with websockets.connect(uri) as ws:
        await _expect_none(ws, 0.25)

        seen = []

        async def send_and_recv(state, **kw):
            await asyncio.to_thread(bridge.set_state, state, **kw)
            msg = await _recv(ws)
            _assert_payload(msg)
            seen.append(msg)
            return msg

        # 3. Full cycle.
        m = await send_and_recv("ready", speaker="none", audio_level=0.0, status_text="")
        assert m == {"state": "ready", "speaker": "none", "audio_level": 0.0, "status_text": ""}, m

        # repeated identical ready must stay silent
        await asyncio.to_thread(bridge.set_state, "ready", speaker="none", audio_level=0.0, status_text="")
        await _expect_none(ws, 0.12)

        m = await send_and_recv("listening", speaker="user", audio_level=0.42, status_text="")
        assert m["state"] == "listening" and m["speaker"] == "user" and m["audio_level"] == 0.42, m

        # 4. Throttle: hammer 80 audio updates every 5ms (~400ms window).
        t0 = time.monotonic()
        for i in range(80):
            level = round(0.1 + (i % 9) * 0.08, 3)
            bridge.set_state("listening", speaker="user", audio_level=level, status_text="")
            await asyncio.sleep(0.005)
        elapsed = time.monotonic() - t0
        audio_msgs = []
        while True:
            try:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=0.08))
            except asyncio.TimeoutError:
                break
            _assert_payload(msg)
            assert msg["state"] == "listening", msg
            audio_msgs.append(msg)
        budget = max(2, int(elapsed * 25) + 3)
        assert 1 <= len(audio_msgs) <= budget, (len(audio_msgs), budget, elapsed)

        m = await send_and_recv("thinking", speaker="none", audio_level=0.0, status_text="Thinking")
        assert m["state"] == "thinking" and m["audio_level"] == 0.0, m

        m = await send_and_recv("acting", speaker="none", audio_level=0.0, status_text="Open Notepad")
        assert m["state"] == "acting" and m["status_text"] == "Open Notepad", m

        m = await send_and_recv("speaking", speaker="assistant", audio_level=0.55, status_text="")
        assert m["state"] == "speaking" and m["speaker"] == "assistant", m

        # speaking cadence stream also throttles
        await asyncio.sleep(0.06)  # drain any trailing listening/throttle ticks
        try:
            while True:
                await asyncio.wait_for(ws.recv(), timeout=0.03)
        except asyncio.TimeoutError:
            pass
        t_speak = time.monotonic()
        for i in range(40):
            bridge.set_state("speaking", speaker="assistant",
                             audio_level=round(0.25 + (i % 12) * 0.05, 3), status_text="")
            await asyncio.sleep(0.005)
        speak_elapsed = time.monotonic() - t_speak
        await asyncio.sleep(0.06)
        spoke = 0
        while True:
            try:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=0.08))
            except asyncio.TimeoutError:
                break
            _assert_payload(msg)
            assert msg["state"] == "speaking", msg
            assert 0.25 <= msg["audio_level"] <= 0.95, msg
            spoke += 1
        budget_speak = int(speak_elapsed * 25) + 4
        assert 1 <= spoke <= budget_speak, (spoke, budget_speak, speak_elapsed)

        # 5. Error must carry status_text and auto-reset to idle after 1.5s.
        m = await send_and_recv("error", speaker="none", audio_level=0.0, status_text="Something broke")
        assert m["state"] == "error" and m["status_text"] == "Something broke", m
        t_err = time.monotonic()
        reset = await _recv(ws, timeout=2.5)
        dt = time.monotonic() - t_err
        _assert_payload(reset)
        assert reset["state"] == "idle" and reset["speaker"] == "none", reset
        assert 1.3 <= dt <= 2.2, f"error auto-reset took {dt:.2f}s"
        seen.append(reset)

        # 6. Idle: zero traffic while idle even if idle is re-asserted.
        for _ in range(10):
            await asyncio.to_thread(bridge.set_state, "idle", speaker="none", audio_level=0.0, status_text="")
        await _expect_none(ws, 0.3)

        return {"states": [s["state"] for s in seen], "audio_msgs": len(audio_msgs),
                "speaking_msgs": spoke, "reset_seconds": round(dt, 3), "elapsed": round(elapsed, 3)}


def main() -> int:
    assert "websockets" not in sys.modules, "websockets imported eagerly"
    bridge = notch_bridge.NotchBridge(port=0, throttle_hz=25.0)
    bridge.start()
    try:
        assert "websockets" in sys.modules, "websockets not loaded on start"
        # Connected-client counter reflects the active client while the test runs.
        stats = asyncio.run(_run(bridge))
        print("NOTCH_BRIDGE_PASS", stats)
    finally:
        bridge.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
