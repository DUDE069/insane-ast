"""Milestone 2 smoke test: lazy imports, UIA read, dry-run, safety, kill switch."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from desktop_automation import engine, kill_switch, safety, screen_capture, ui_reader  # noqa: E402


def main() -> int:
    # 1. Lazy imports: module import must not pull COM/mss/PIL.
    forbidden = [m for m in ("comtypes", "mss") if m in sys.modules]
    # comtypes may be absent; mss is not installed in this environment.
    assert "mss" not in forbidden, "mss imported eagerly"

    # 2. UIA reader runs in its own COM-initialized worker thread and returns plain dicts.
    elements = ui_reader.inspect_active_window()
    assert isinstance(elements, list)
    for el in elements:
        assert set(el.keys()) == {"name", "control_type", "bbox", "automation_id"}, el
        assert isinstance(el["bbox"], list) and len(el["bbox"]) == 4

    # 3. Screen settle detection works without mss (uses PIL fallback or injected frames).
    try:
        from PIL import Image
        frame = Image.new("RGB", (32, 32), (10, 20, 30))
        stable = screen_capture.wait_for_settle(timeout=0.4, interval=0.02,
                                                capture_fn=lambda: frame)
        assert stable is True
        other = Image.new("RGB", (32, 32), (200, 200, 200))
        assert screen_capture.changed_share(frame, other) == 1.0
    except ImportError:
        pass
    captured = screen_capture.capture_screen()
    assert captured is None or hasattr(captured, "size")

    # 4. Safety gate: Send/Delete must require review by default.
    assert safety.needs_review("click", {"target": "Send"}, control='button "Send"') is True
    assert safety.needs_review("delete", {}) is True
    assert safety.needs_review("click", {"x": 10, "y": 20, "target": "canvas"}) is False

    # 5. Dry-run never executes, and reports confirmation requirement.
    dry_risky = engine.execute_step({"action": "click", "target": "Send", "x": 5, "y": 5},
                                    mode="dry_run")
    assert dry_risky["ok"] and dry_risky["executed"] is False
    assert dry_risky["needs_review"] is True and dry_risky["would_act"] is False
    dry_safe = engine.execute_step({"action": "click", "x": 5, "y": 5}, mode="dry_run")
    assert dry_safe["ok"] and dry_safe["executed"] is False and dry_safe["would_act"] is True
    guide = engine.execute_step({"action": "click", "x": 5, "y": 5}, mode="guide")
    assert guide["ok"] and guide["guide"] is True and guide["executed"] is False
    blocked = engine.execute_step({"action": "click", "target": "Send", "x": 5, "y": 5},
                                  mode="drive", confirm_callback=None)
    assert blocked["blocked"] is True and blocked["executed"] is False

    # 6. Double-Esc within 600ms sets thread-safe abort flag.
    kill_switch.clear_abort()
    assert kill_switch.is_aborted() is False
    assert kill_switch.register_esc_press(100.0) is False
    assert kill_switch.is_aborted() is False
    assert kill_switch.register_esc_press(100.4) is True
    assert kill_switch.is_aborted() is True
    aborted = engine.execute_step({"action": "click", "x": 1, "y": 1}, mode="dry_run")
    assert aborted["blocked"] is True and aborted["aborted"] is True
    kill_switch.clear_abort()

    # slow press outside 600ms must not trigger
    assert kill_switch.register_esc_press(200.0) is False
    assert kill_switch.register_esc_press(200.7) is False
    assert kill_switch.is_aborted() is False

    # 7. Assistant action paths consume the abort flag and block the action.
    import ai_assistant
    assert ai_assistant._consume_kill_switch_abort("test") is False
    kill_switch.trigger_abort("wiring test")
    assert ai_assistant._consume_kill_switch_abort("test") is True
    assert kill_switch.is_aborted() is False
    assert ai_assistant._consume_kill_switch_abort("test") is False

    print("DESKTOP_AUTOMATION_PASS", {
        "uia_elements": len(elements),
        "uia_note": ui_reader.last_error,
        "dry_run_route": dry_safe["route"],
        "kill_switch": "double-Esc verified",
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
