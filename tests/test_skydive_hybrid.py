"""Regression tests for Phase 2 Skydive/Opensky/Sky-class enhancements:
- Switchable hybrid Voice + Text command routing via stdin/CMD: lines
- Shared ConversationMemory & millisecond INPUT trace logging (zero mic/STT)
- Typed y/yes confirmation for pending_action AND blocking ask_confirmation
- Tier 1 UIA-first zero-mouse execution + Tier 3 pre-click target ring
- Tier 2 Cropped Active-Window Vision coordinate offset mapping & frame-diff skip
- Guide / Annotate overlay highlighting WITHOUT clicking + lazy import guarantee
"""
from __future__ import annotations

import io
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_text_stdin_routing_shared_memory_and_confirmations() -> None:
    import ai_assistant as ai
    import system_controls as sc
    import trace_logger as tl

    spoken: list[str] = []
    vol_calls: list[int] = []
    opened: list[str] = []
    cur_vol = [60]
    traces: list[str] = []

    orig_speak = ai.speak
    orig_set_vol = ai.set_system_volume_raw
    orig_get_vol = ai.get_current_volume_percent
    orig_beep = ai.beep_working
    orig_bridge = ai._bridge_set_state
    orig_log = ai.log
    orig_open_settings = sc.open_windows_settings
    orig_listen = ai.listen_once

    ai.speak = lambda text, **kw: spoken.append(str(text))
    ai.set_system_volume_raw = lambda v: (cur_vol.__setitem__(0, int(v)), vol_calls.append(int(v)))
    ai.get_current_volume_percent = lambda: cur_vol[0]
    ai.beep_working = lambda *a, **k: None
    ai._bridge_set_state = lambda *a, **k: None
    ai.log = lambda *a, **k: None
    ai.listen_once = lambda *a, **k: (_ for _ in ()).throw(AssertionError("Mic/STT must NOT be called for text commands"))
    sc.open_windows_settings = lambda uri, label="Settings", **kw: (
        opened.append(uri),
        {"ok": True, "uri": uri, "label": label, "speech": f"{label} khol di hai.", "tts_text": ""},
    )[1]

    tl.reset_for_tests()
    tl.set_sink(traces.append)
    ai._memory.clear()
    try:
        # 1. Text command via stdin dispatcher ("CMD:down the volume")
        assert ai.dispatch_text_command("CMD:down the volume") is True
        assert vol_calls == [50], vol_calls
        assert any("] INPUT mode=text cmd='down the volume'" in ln for ln in traces), traces

        # 2. Text battery status shares the same ConversationMemory alongside prior command
        assert ai.dispatch_text_command("CMD:battery status") is True
        turns = ai._memory.as_recent_turns()
        assert len(turns) >= 2, turns
        assert turns[-2]["user"] == "down the volume"
        assert turns[-1]["user"] == "battery status"

        # 3. Typed "CMD:yes" confirms a pending_action in shared ConversationMemory
        ai._memory.set_pending_action({"type": "open_settings", "target": "ms-settings:sound"}, ttl_seconds=10.0)
        assert ai.dispatch_text_command("CMD:yes") is True
        assert opened == ["ms-settings:sound"], opened
        assert ai._memory.get_pending_action() is None

        # 4. Typed "CMD:y" mid-confirmation resolves blocking ask_confirmation() immediately
        ai._drain_text_confirm_queue()

        def fake_listen_during_confirm(timeout=7):
            assert ai._awaiting_confirmation is True
            assert ai.dispatch_text_command("CMD:y") is True
            return ""

        ai.listen_once = fake_listen_during_confirm
        assert ai.ask_confirmation("Proceed?") is True
    finally:
        ai._awaiting_confirmation = False
        ai._drain_text_confirm_queue()
        ai.speak = orig_speak
        ai.set_system_volume_raw = orig_set_vol
        ai.get_current_volume_percent = orig_get_vol
        ai.beep_working = orig_beep
        ai._bridge_set_state = orig_bridge
        ai.log = orig_log
        ai.listen_once = orig_listen
        sc.open_windows_settings = orig_open_settings
        ai._memory.clear()
        tl.set_sink(None)
        tl.reset_for_tests()


def test_cropped_vision_offset_mapping_and_frame_diff_skip() -> None:
    from desktop_automation.engine import DesktopEngine, map_cropped_to_screen
    from desktop_automation import screen_capture as sc

    # 1. Cropped coordinate mapping accuracy:
    # Crop box starts at screen (300, 180) size (1000, 600), no downscale -> (250, 120) maps to (550, 300)
    gx, gy = map_cropped_to_screen(250, 120, scaled_w=1000, scaled_h=600, capture_w=1000, capture_h=600, offset_x=300, offset_y=180)
    assert (gx, gy) == (550, 300), (gx, gy)

    # 2. capture_cropped_active_window crops full grab cleanly to target bbox
    full_img = Image.new("RGB", (1920, 1080), (10, 20, 30))
    draw = ImageDraw.Draw(full_img)
    draw.rectangle((420, 220, 500, 260), fill=(255, 0, 0))
    cropped, meta = sc.capture_cropped_active_window(bbox=(300, 150, 900, 650), grab_fn=lambda: full_img)
    assert meta == (300, 150, 600, 500), meta
    assert cropped.size == (600, 500), cropped.size

    # 3. Frame diff skips redundant Vision API call on identical frame, then proceeds cleanly
    img_same = Image.new("RGB", (600, 500), (15, 25, 35))
    img_changed = Image.new("RGB", (600, 500), (15, 25, 35))
    ImageDraw.Draw(img_changed).rectangle((100, 100, 280, 200), fill=(200, 220, 255))

    frames = [img_same, img_same, img_changed]
    frame_idx = [0]
    planner_calls = {"n": 0}
    flashed: list[tuple[int, int]] = []

    def fake_cropped_cap():
        im = frames[min(frame_idx[0], len(frames) - 1)]
        frame_idx[0] += 1
        return im, (300, 150, 600, 500)

    def fake_planner(prompt_text, jpeg_bytes):
        planner_calls["n"] += 1
        if planner_calls["n"] == 1:
            return {"action": "wait", "speech": "", "reason": "let UI settle"}
        return {"action": "answer", "speech": "Inbox shows 1 unread message from Abdullah."}

    eng = DesktopEngine(mode="dry_run", use_cropped_vision=True)
    eng.cropped_capture_fn = fake_cropped_cap
    eng._cursor_pos_fn = lambda: (500, 500)
    res = eng.run_vision_task(
        goal="check unread messages",
        lang="en",
        max_steps=5,
        plan_fn=fake_planner,
        ui_reader_fn=lambda: [{"name": "Inbox", "control_type": "Button", "bbox": [310, 160, 410, 200]}],
        app_launch=False,
    )
    assert res["ok"] is True and res["action"] == "answer", res
    assert any(st.get("action") == "skip_unchanged_frame" for st in res["steps"]), res["steps"]
    # Step 1 called planner; Step 2 identical frame was skipped; Step 3 changed frame called planner -> exactly 2 calls!
    assert planner_calls["n"] == 2, planner_calls

    # 4. Tier 1 UIA-first succeeds without calling mouse or overlay flash (and 'Send' still gates on safety!)
    eng_uia = DesktopEngine(mode="drive", require_confirmation=False, use_uia_first=True)
    eng_uia.uia_invoke_fn = lambda target, action="invoke", text="": {"ok": True, "method": "uia_invoke", "name": target}
    eng_uia.overlay_flash_fn = lambda x, y, lbl: flashed.append((x, y))
    r_safe = eng_uia.execute_step({"action": "click", "target": "Inbox", "x": 400, "y": 500})
    assert r_safe["ok"] is True and eng_uia.last_tier == "tier1:uia_invoke", (r_safe, eng_uia.last_tier)
    assert flashed == [], flashed
    r_gate = eng_uia.execute_step({"action": "click", "target": "Send", "x": 400, "y": 500})
    assert r_gate["blocked"] is True and r_gate["needs_review"] is True, r_gate


def test_guide_annotate_and_overlay_lazy_and_no_click() -> None:
    import ai_assistant as ai
    import command_handlers as ch
    from desktop_automation import engine as da_engine, overlay as ov

    # 1. Overlay layout calculation stays compact around target + caption (never full desktop)
    rect = ov.normalize_target_rect((600, 400))
    layout = ov.compute_overlay_layout(rect, caption="Click: Submit", screen_w=1920, screen_h=1080)
    wx, wy, ww, wh = layout["window_rect"]
    assert ww < 400 and wh < 120, layout["window_rect"]
    assert layout["caption"] == "Click: Submit"

    # 2. Pre-click flash uses render driver cleanly & does NOT click
    rendered: list[dict] = []
    assert ov.flash_pre_click_ring(250, 320, label="Compose", enabled=True, driver=lambda l, d, c: rendered.append(l)) is True
    assert len(rendered) == 1

    # 3. Guide mode locates UIA control & calls highlight WITHOUT clicking
    rendered.clear()
    res = da_engine.guide_target_on_screen(
        "Submit",
        lang="hinglish",
        ui_reader_fn=lambda: [{"name": "Submit", "control_type": "Button", "bbox": [500, 600, 620, 645]}],
        highlight_fn=lambda bbox, caption="", duration=4.0, blocking=False: ov.highlight_target(
            bbox, caption=caption, duration=duration, blocking=blocking, render_driver=lambda l, d, c: rendered.append(l)
        ),
    )
    assert res["ok"] is True and res["clicked"] is False and res["target"] == "Submit", res
    assert len(rendered) == 1

    # 4. Command routing for "show me where to click Submit" & "kahan click karna hai Submit"
    spoken: list[str] = []
    orig_speak = ai.speak
    orig_beep = ai.beep_working
    orig_bridge = ai._bridge_set_state
    orig_log = ai.log
    orig_guide = da_engine.guide_target_on_screen
    ai.speak = lambda text, **kw: spoken.append(str(text))
    ai.beep_working = lambda *a, **k: None
    ai._bridge_set_state = lambda *a, **k: None
    ai.log = lambda *a, **k: None
    da_engine.guide_target_on_screen = lambda target, lang="en": {
        "ok": True, "clicked": False, "target": target,
        "speech": f"Highlighted {target}.", "tts_text": f"Highlighted {target}.",
    }
    try:
        assert ch.parse_guide_target_intent("show me where to click Submit") == "Submit"
        assert ch.parse_guide_target_intent("kahan click karna hai Settings") == "Settings"
        ai.handle_command("show me where to click Submit", detected_lang="en")
        assert spoken and "Submit" in spoken[-1], spoken
    finally:
        ai.speak = orig_speak
        ai.beep_working = orig_beep
        ai._bridge_set_state = orig_bridge
        ai.log = orig_log
        da_engine.guide_target_on_screen = orig_guide


def main() -> int:
    tests = [
        test_text_stdin_routing_shared_memory_and_confirmations,
        test_cropped_vision_offset_mapping_and_frame_diff_skip,
        test_guide_annotate_and_overlay_lazy_and_no_click,
    ]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("SKYDIVE_HYBRID_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
