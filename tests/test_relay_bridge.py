"""Milestone 4 gate: structured coder relay parsing, gates, cap, kill switch."""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from relay_bridge import (  # noqa: E402
    ClipboardWindowTransport,
    RelayBridge,
    extract_error_text,
    extract_prompt_block,
    extract_report_block,
    parse_coder_message,
)


class FakeTransport:
    def __init__(self, result: bool = True):
        self.result = result
        self.sent: list[str] = []

    def send(self, text: str) -> bool:
        self.sent.append(text)
        return self.result


def _with_env(**updates):
    saved = {k: os.environ.get(k) for k in updates}
    for k, v in updates.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    return saved


def _restore_env(saved):
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def main() -> int:
    # 1. Parsing: blocks, multiline, last match, no match.
    text = (
        "chatter [CODER_PROMPT_START] first prompt [CODER_PROMPT_END]\n"
        "[CODER_PROMPT_START]\nFix the build\nstep 2\n[CODER_PROMPT_END]\n"
        "[CODER_REPORT_START]\nAll done\n[CODER_REPORT_END]\n"
    )
    assert extract_prompt_block(text) == "Fix the build\nstep 2"
    assert extract_report_block(text) == "All done"
    parsed = parse_coder_message(text)
    assert parsed == {"prompt": "Fix the build\nstep 2", "report": "All done"}
    assert parse_coder_message("no blocks here") == {"prompt": "", "report": ""}
    assert extract_error_text("STATUS: ok\nERROR: disk full\nmore") == "error: disk full"
    assert extract_error_text("all good") == ""

    # Heavy GUI libraries must stay lazy.
    assert "pyautogui" not in sys.modules and "pyperclip" not in sys.modules
    assert "pyautogui" not in sys.modules and "pyperclip" not in sys.modules
    transport = ClipboardWindowTransport(window_title="", clipboard_copy=lambda t: None)
    assert transport.window_title == ""

    # 2. Defaults: max turns = 4, confirmation required by default.
    saved = _with_env(MAX_RELAY_TURNS=None, RELAY_REQUIRE_CONFIRM=None)
    try:
        default_bridge = RelayBridge(transport=FakeTransport())
        assert default_bridge.max_turns == 4, default_bridge.max_turns
        assert default_bridge.require_confirm is True
    finally:
        _restore_env(saved)

    # 3. Confirmation gate.
    guard = RelayBridge(transport=FakeTransport(), require_confirm=True)
    blocked = guard.send_prompt("do the thing")
    assert blocked.blocked and not blocked.sent and "confirmation required" in blocked.reason
    assert guard.turns_used == 0
    denied = guard.send_prompt("do the thing", confirm=lambda preview: False)
    assert denied.blocked and not denied.sent and denied.reason == "denied by user"
    seen_previews = []

    def approve(preview: str) -> bool:
        seen_previews.append(preview)
        return True

    ok = guard.send_prompt("do the thing", confirm=approve)
    assert ok.ok and ok.sent and guard.turns_used == 1, ok
    assert seen_previews == ["do the thing"]
    # Callback error is blocked safely.
    def explode(_p: str) -> bool:
        raise RuntimeError("boom in confirm")

    err = guard.send_prompt("second", confirm=explode)
    assert err.blocked and "confirmation callback error" in err.reason
    assert guard.turns_used == 1

    # 4. Turn cap of 4 and configurable env override.
    fake = FakeTransport()
    capped = RelayBridge(max_turns_env=False, transport=fake, require_confirm=False)
    messages = [f"[CODER_PROMPT_START]prompt {i}[CODER_PROMPT_END]" for i in range(1, 6)]
    results = [capped.relay(m) for m in messages]
    assert [r.ok for r in results] == [True, True, True, True, False], [r.to_dict() for r in results]
    assert results[4].blocked and "max relay turns reached (4)" in results[4].reason
    assert capped.turns_used == 4 and len(fake.sent) == 4
    assert fake.sent[0] == "prompt 1" and fake.sent[3] == "prompt 4"

    saved = _with_env(MAX_RELAY_TURNS="2", RELAY_REQUIRE_CONFIRM="false")
    try:
        env_bridge = RelayBridge(transport=FakeTransport())
        assert env_bridge.max_turns == 2 and env_bridge.require_confirm is False
        assert env_bridge.send_prompt("env prompt").sent is True
        assert env_bridge.send_prompt("env prompt 2").sent is True
        third = env_bridge.send_prompt("env prompt 3")
        assert third.blocked and "max relay turns reached (2)" in third.reason
    finally:
        _restore_env(saved)

    # Confirmation can be injected at construction time.
    fake_confirm = FakeTransport()
    cb_bridge = RelayBridge(transport=fake_confirm, confirm_callback=lambda preview: "allow" in preview)
    assert cb_bridge.send_prompt("allow this").sent is True
    assert cb_bridge.send_prompt("deny this").blocked is True
    assert len(fake_confirm.sent) == 1

    # Transport failure / exception never increments turns.
    failing = RelayBridge(transport=FakeTransport(result=False), require_confirm=False)
    res = failing.send_prompt("nope")
    assert res.blocked and not res.ok and failing.turns_used == 0

    class BoomTransport:
        def send(self, text: str) -> bool:
            raise RuntimeError("clipboard busy")

    boom = RelayBridge(transport=BoomTransport(), require_confirm=False).send_prompt("x")
    assert boom.blocked and "transport error" in boom.reason

    # 5. Kill switch abort blocks and halts; clearing restores a fresh session.
    from desktop_automation import kill_switch
    kill_switch.clear_abort()
    kill_bridge = RelayBridge(transport=FakeTransport(), require_confirm=False)
    try:
        kill_switch.trigger_abort("test abort")
        assert kill_switch.is_aborted() is True
        aborted = kill_bridge.send_prompt("must not send")
        assert aborted.blocked and aborted.halted and "kill switch abort" in aborted.reason
        assert kill_bridge.turns_used == 0 and not kill_bridge.transport.sent
        after = kill_bridge.send_prompt("still halted")
        assert after.blocked and after.halted
    finally:
        kill_switch.clear_abort()
    kill_bridge.reset()
    assert kill_bridge.halted is False
    assert kill_bridge.send_prompt("now safe").sent is True

    # 6. Halt when identical error text appears twice.
    err_bridge = RelayBridge(transport=FakeTransport(), require_confirm=False)
    first_err = err_bridge.relay("[CODER_REPORT_START]\nSTATUS: fine\nERROR: Widget exploded\n[CODER_REPORT_END]")
    assert first_err.ok and first_err.kind == "report" and not err_bridge.halted
    other_err = err_bridge.relay("[CODER_REPORT_START]\nERROR: Different problem\n[CODER_REPORT_END]")
    assert other_err.ok and not err_bridge.halted
    # whitespace/case variation counts as identical
    second_same = err_bridge.relay("[CODER_REPORT_START]\nerror:   widget   EXPLODED\n[CODER_REPORT_END]")
    assert second_same.blocked and second_same.halted
    assert "identical error repeated twice" in err_bridge.halt_reason
    after_halt = err_bridge.relay("[CODER_PROMPT_START]should not send[CODER_PROMPT_END]")
    assert after_halt.blocked and after_halt.halted and not err_bridge.transport.sent

    # 7. Neither block present -> blocked, nothing sent.
    none_bridge = RelayBridge(transport=FakeTransport(), require_confirm=False)
    none_res = none_bridge.relay("just regular chatter")
    assert none_res.blocked and not none_res.sent

    # 8. Structured prompt inside a report-only message: report parsed but nothing sent.
    status_bridge = RelayBridge(transport=FakeTransport(), require_confirm=False)
    rep = status_bridge.relay("[CODER_REPORT_START]\nAll green\n[CODER_REPORT_END]")
    assert rep.ok and rep.kind == "report" and not rep.sent

    print("RELAY_BRIDGE_PASS", {
        "default_max_turns": 4,
        "cap_enforced": True,
        "confirm_gate": True,
        "kill_switch_halt": True,
        "duplicate_error_halt": True,
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
