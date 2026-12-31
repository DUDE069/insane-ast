"""Regression tests for strict wake gating, verified system controls, pending
actions with 10s TTL, and the stdlib millisecond trace logger.

All hardware/OS side effects are mocked — no real process is killed, no real
screenshot is taken, no clipboard/network/hardware call leaves the process.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ---------------------------------------------------------------------------
# 1. Strict wake gate + negation/meta guards + STT prompt
# ---------------------------------------------------------------------------
def test_strict_wake_gate_and_negation_guards() -> None:
    import ai_assistant as ai
    import app_registry as ar
    import intent_repair as ir
    import stt_engine as st

    ai._memory.clear()

    # Narrow auto-pass only: capability questions + notification recall.
    assert ai.is_auto_pass("hey what can you do for me") is True
    assert ai.is_auto_pass("tum mere liye kya kar sakte ho") is True
    assert ai.is_auto_pass("read my last notification") is True
    assert ai.is_auto_pass("last notification padho") is True
    assert ai.is_auto_pass("koi naya notification hai") is True
    for noise in (
        "hello",
        "good morning",
        "what is the weather",
        "open chrome",
        "thanks",
        "tell me a joke",
        "play despacito",
        "aur tum kaise ho?",
        "baby tonight we dance forever",
    ):
        assert ai.is_auto_pass(noise) is False, noise

    # Strict wake word: only at the start (or after a greeting prefix).
    assert st.split_wake_word("insane open chrome") == (True, "open chrome")
    assert st.split_wake_word("hey insane, kya time hua") == (True, "kya time hua")
    assert st.detect_wake_word("in saying, close instagram window") is True
    assert st.detect_wake_word("open chrome for me") is False
    assert st.detect_wake_word("i think insane is a cool song") is False
    assert st.split_wake_word("baby tonight we dance insane forever")[0] is False

    # STT prompt: vocabulary bias only (no few-shot command examples), explicit empty JSON for silence.
    assert st.WHISPER_INITIAL_PROMPT.startswith("Insane, hey Insane")
    for vocab in ("volume", "brightness", "WhatsApp", "Chrome", "YouTube", "open", "close"):
        assert vocab.lower() in st.WHISPER_INITIAL_PROMPT.lower(), vocab
    assert '"raw_text":"","english_text":"","language":"en"' in st.STT_SYSTEM_PROMPT
    low_prompt = st.STT_SYSTEM_PROMPT.lower()
    for banned in ("open chrome", "open whatsapp", "what time is it", "close instagram"):
        assert banned not in low_prompt, banned

    # Negated / meta sentences never extract open/close commands.
    for txt in (
        "don't open chrome",
        "dont open chrome",
        "do not launch whatsapp",
        "chrome band mat karo",
        "what does open mean",
        "open ka matlab kya hota hai",
    ):
        assert ir.is_negated_or_meta_command(txt) is True, txt
    assert ir.is_negated_or_meta_command("open chrome") is False
    assert ir.is_negated_or_meta_command("Word nahi, WhatsApp kholo") is False

    assert ar.parse_open_command("don't open chrome") is None
    assert ar.parse_open_command("what is the meaning of open") is None
    assert ar.parse_open_command("open ka matlab kya hota hai") is None
    assert ar.parse_open_command("open chrome") is not None
    assert ar.parse_open_command("whatsapp kholo") is not None

    assert ir.needs_continuation("open") is True
    assert ir.needs_continuation("open chrome") is False
    assert ir.needs_continuation("don't open") is False
    assert ir.needs_continuation("iska matlab kya hai") is False

    # Self-correction still resolves "X nahi, Y kholo".
    corrected, old, new = ir.apply_self_correction("Word nahi, WhatsApp kholo")
    assert corrected == "WhatsApp kholo" and old == "Word" and "WhatsApp" in (new or "")


# ---------------------------------------------------------------------------
# 2. Main loop wake gate: strict default, hotkey, emergency stop, 10s bypass
# ---------------------------------------------------------------------------
def test_main_loop_wake_gating_and_bypasses() -> None:
    import ai_assistant as ai
    import trace_logger as tl

    ai._memory.clear()
    calls: list[str] = []
    script: list[tuple[str, object]] = []

    def add(text: str, setup=None) -> None:
        script.append((text, setup))

    def _set_busy() -> None:
        ai.is_desktop_automation_active = lambda: True

    def _set_pending() -> None:
        ai.is_desktop_automation_active = lambda: False
        ai._memory.set_pending_action(
            {"type": "open_settings", "target": "ms-settings:sound"}, ttl_seconds=10.0
        )

    def _set_waiting() -> None:
        ai._memory.clear()
        ai.waiting_for_reply = True

    def _enable_auto_followup() -> None:
        os.environ["AUTO_FOLLOWUP_OPEN_MIC"] = "true"

    def _wake_ready() -> None:
        ai._memory.clear()
        ai.waiting_for_reply = False
        os.environ.pop("AUTO_FOLLOWUP_OPEN_MIC", None)

    add("please play some background song")          # rejected: no wake word
    add("stop", _set_busy)                            # allowed: emergency stop while busy
    add("yes", _set_pending)                          # allowed: pending action 10s TTL bypass
    add("blue", _set_waiting)                         # rejected: AUTO_FOLLOWUP_OPEN_MIC defaults false
    add("blue", _enable_auto_followup)                # allowed only when flag explicitly true
    add("insane time batao", _wake_ready)             # allowed: wake word

    state = {"i": 0}

    def fake_listen_once(timeout: int = 8, **kwargs):
        idx = state["i"]
        if idx >= len(script):
            raise SystemExit
        text, setup = script[idx]
        state["i"] += 1
        if callable(setup):
            setup()
        return text

    orig_env = os.environ.pop("AUTO_FOLLOWUP_OPEN_MIC", None)
    orig_sink = None
    orig_sleep = time.sleep
    patched_names = (
        "listen_once", "handle_command", "check_hotkey", "enforce_private_mode",
        "battery_monitor", "_consume_kill_switch_abort", "handle_sleep_wake",
        "_bridge_set_state", "beep_wake_confirm", "log", "is_desktop_automation_active",
    )
    saved = {name: getattr(ai, name) for name in patched_names}
    saved_state = {
        "assistant_enabled": ai.assistant_enabled,
        "listening_active": ai.listening_active,
        "silent_mode": ai.silent_mode,
        "wake_word_required": ai.wake_word_required,
        "waiting_for_reply": ai.waiting_for_reply,
        "pending_action": ai.pending_action,
        "free_commands_left": ai.free_commands_left,
        "_trace_capture_turn": ai._trace_capture_turn,
    }
    try:
        tl.reset_for_tests()
        tl.set_sink(lambda line: None)
        ai.listen_once = fake_listen_once
        ai.handle_command = lambda cmd, detected_lang=None, **kw: calls.append(str(cmd)) or None
        ai.check_hotkey = lambda: None
        ai.enforce_private_mode = lambda: None
        ai.battery_monitor = lambda: None
        ai._consume_kill_switch_abort = lambda *a, **k: False
        ai.handle_sleep_wake = lambda c: False
        ai._bridge_set_state = lambda *a, **k: None
        ai.beep_wake_confirm = lambda: None
        ai.log = lambda *a, **k: None
        ai.is_desktop_automation_active = lambda: False
        ai.assistant_enabled = True
        ai.listening_active = True
        ai.silent_mode = False
        ai.wake_word_required = True
        ai.waiting_for_reply = False
        ai.pending_action = None
        ai.free_commands_left = 0
        ai._trace_capture_turn = False
        time.sleep = lambda s: None
        try:
            ai.assistant_main_loop()
        except SystemExit:
            pass
        assert calls == ["stop", "yes", "blue", "time batao"], calls
    finally:
        time.sleep = orig_sleep
        for name, value in saved.items():
            setattr(ai, name, value)
        for name, value in saved_state.items():
            setattr(ai, name, value)
        for name, value in (("AUTO_FOLLOWUP_OPEN_MIC", orig_env),):
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        ai._memory.clear()
        tl.set_sink(None)
        tl.reset_for_tests()
        _ = orig_sink


# ---------------------------------------------------------------------------
# 3. Pending action 10s TTL + real confirmation flow
# ---------------------------------------------------------------------------
def test_pending_action_ttl_and_confirm_flow() -> None:
    from conversation_memory import ConversationMemory
    import ai_assistant as ai
    import system_controls as sc

    t = [100.0]
    mem = ConversationMemory(
        mono_clock=lambda: t[0],
        wall_clock=lambda: 1700000000.0 + t[0],
    )
    mem.set_pending_action({"type": "open_settings", "target": "ms-settings:sound"}, ttl_seconds=10.0)
    assert mem.get_pending_action() == {"type": "open_settings", "target": "ms-settings:sound"}
    assert mem.has_recent_pending_reply(10.0) is True
    t[0] += 10.5
    assert mem.get_pending_action() is None
    assert mem.has_recent_pending_reply(10.0) is False

    mem.set_pending_slot({"type": "whatsapp_recipient"})
    assert mem.has_recent_pending_reply(10.0) is True
    t[0] += 10.5
    assert mem.has_recent_pending_reply(10.0) is False
    mem.clear()

    # _handle_pending_suggested_action executes via pending_action (not only slot).
    executed: list[dict] = []
    spoken: list[str] = []
    orig_exec = sc.execute_pending_action
    orig_speak = ai.speak
    orig_say = ai.say_localized
    ai._memory.clear()
    sc.execute_pending_action = lambda action, lang="en": (
        executed.append(dict(action)) or {"ok": True, "speech": "Opened.", "handled_speech": True}
    )
    ai.speak = lambda text, **kw: spoken.append(str(text))
    ai.say_localized = lambda en, hi, **kw: spoken.append(str(en))
    try:
        action = {"type": "open_settings", "target": "ms-settings:sound"}
        ai._memory.set_pending_action(action, ttl_seconds=10.0)
        assert ai._handle_pending_suggested_action("haan", detected_lang="en") is True
        assert executed == [action]
        assert ai._memory.get_pending_action() is None

        ai._memory.set_pending_action(action, ttl_seconds=10.0)
        assert ai._handle_pending_suggested_action("ji", detected_lang="en") is True
        assert len(executed) == 2

        ai._memory.set_pending_action(action, ttl_seconds=10.0)
        assert ai._handle_pending_suggested_action("nahi", detected_lang="en") is True
        assert len(executed) == 2
        assert ai._memory.get_pending_action() is None

        assert ai._handle_pending_suggested_action("yes", detected_lang="en") is False
        assert len(executed) == 2
    finally:
        sc.execute_pending_action = orig_exec
        ai.speak = orig_speak
        ai.say_localized = orig_say
        ai._memory.clear()

    # English branch of chat_bilingual returns optional suggested_action + speech text.
    import llm_brain

    class _FakeModels:
        def __init__(self, text: str):
            self._text = text

        def generate_content(self, **kwargs):
            return SimpleNamespace(text=self._text)

    def _make_brain(text: str):
        b = llm_brain.LLMBrain.__new__(llm_brain.LLMBrain)
        b.api_key = "fake"
        b.token_format = "AIza"
        b.model = "gemini-3.5-flash-lite"
        b._auth_rejected = False
        b._auth_warned = True
        b.available = True
        b.last_speech_text = None
        b.last_suggested_action = None
        b._client = SimpleNamespace(models=_FakeModels(text))
        return b

    action = {"type": "open_settings", "target": "ms-settings:sound"}
    brain = _make_brain(
        '{"display": "Audio is muted. Want me to open sound settings?", '
        '"speech": "Audio is muted. Want me to open sound settings?", '
        '"suggested_action": {"type": "open_settings", "target": "ms-settings:sound"}}'
    )
    res = brain.chat_bilingual("my audio is muted", lang="en")
    assert res and res["suggested_action"] == action, res
    assert brain.last_suggested_action == action
    assert brain.last_speech_text == "Audio is muted. Want me to open sound settings?"

    plain = _make_brain("All good Ariyan, how can I help?")
    res2 = plain.chat_bilingual("hello", lang="en")
    assert res2 and res2["display"] == "All good Ariyan, how can I help?" and res2["suggested_action"] is None
    assert plain.last_suggested_action is None


# ---------------------------------------------------------------------------
# 4. New verified system controls: parse + mocked execution
# ---------------------------------------------------------------------------
def test_new_system_controls_parse_and_execute_mocked() -> None:
    import actions
    import system_controls as sc

    # ---- Parse coverage ----
    assert sc.parse_system_control_intent("screenshot lo") == {"kind": "screenshot"}
    assert sc.parse_system_control_intent("lock screen") == {"kind": "lock_screen"}
    assert sc.parse_system_control_intent("open task manager") == {"kind": "open_tool", "tool": "taskmgr"}
    assert sc.parse_system_control_intent("open control panel") == {"kind": "open_tool", "tool": "control"}
    assert sc.parse_system_control_intent("clipboard padho") == {"kind": "clipboard_get"}
    assert sc.parse_system_control_intent("clear clipboard") == {"kind": "clipboard_clear"}
    assert sc.parse_system_control_intent("clipboard mein daalo hello world") == {
        "kind": "clipboard_set", "text": "hello world"
    }
    assert sc.parse_system_control_intent("wifi status") == {"kind": "wifi_status"}
    assert sc.parse_system_control_intent("am i running as administrator") == {"kind": "admin_check"}
    assert sc.parse_system_control_intent("volume kitna hai") == {"kind": "volume_status"}
    assert sc.parse_system_control_intent("next track") == {"kind": "media_key", "key": "next"}
    assert sc.parse_system_control_intent("previous song") == {"kind": "media_key", "key": "previous"}
    assert sc.parse_system_control_intent("play pause") == {"kind": "media_key", "key": "playpause"}
    assert sc.parse_system_control_intent("stop music") == {"kind": "media_key", "key": "stop"}
    assert sc.parse_system_control_intent("kill notepad") == {"kind": "kill_app", "target": "notepad"}
    assert sc.parse_system_control_intent("notepad ko kill karo") == {"kind": "kill_app", "target": "notepad"}
    assert sc.parse_system_control_intent("empty recycle bin") == {"kind": "empty_recycle_bin"}
    assert sc.parse_system_control_intent("recycle bin khaali karo") == {"kind": "empty_recycle_bin"}

    # Existing controls must not be hijacked by the new early block.
    assert sc.parse_system_control_intent("increase brightness") == {"kind": "brightness_delta", "delta": 15}
    assert sc.parse_system_control_intent("brightness kam karo") == {"kind": "brightness_delta", "delta": -15}
    assert sc.parse_system_control_intent("set brightness to 70") == {"kind": "brightness_set", "value": 70}
    assert sc.parse_system_control_intent("full brightness") == {"kind": "brightness_set", "value": 100}
    assert sc.parse_system_control_intent("dim screen") == {"kind": "brightness_set", "value": 20}
    assert sc.parse_system_control_intent("time batao") == {"kind": "time"}
    assert sc.parse_system_control_intent("open sound settings")["uri"] == "ms-settings:sound"
    assert sc.parse_system_control_intent("bluetooth off karo") == {"kind": "bluetooth_radio", "turn_on": False}

    # ---- Screenshot: real temp file write via injected grabber, verified ----
    class _FakeImg:
        def save(self, path, format="PNG"):
            with open(path, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\nfake-png-bytes")

    with tempfile.TemporaryDirectory() as td:
        res = sc.capture_screenshot(lang="en", save_dir=td, grabber=lambda: _FakeImg())
        assert res["ok"] is True and res["verified"] is True, res
        assert os.path.isfile(res["path"]) and os.path.getsize(res["path"]) > 0
        assert os.path.dirname(res["path"]) == td

    def _boom_grabber():
        raise RuntimeError("no screen")

    # Force the fallback PowerShell capture to fail quickly by mocking runner.
    orig_run_ps = sc._run_powershell
    sc._run_powershell = lambda *a, **k: (1, "", "mock fail")
    try:
        res_fail = sc.capture_screenshot(lang="en", grabber=_boom_grabber)
        assert res_fail["ok"] is False and res_fail["verified"] is False
    finally:
        sc._run_powershell = orig_run_ps

    # ---- Lock screen ----
    assert sc.lock_workstation(lang="en", locker=lambda: True)["ok"] is True
    assert sc.lock_workstation(lang="en", locker=lambda: False)["ok"] is False

    # ---- Open Windows tools ----
    launched: list[str] = []
    assert sc.open_windows_tool("taskmgr", lang="en", launcher=lambda t: launched.append(t))["ok"] is True
    assert sc.open_windows_tool("control", lang="en", launcher=lambda t: launched.append(t))["ok"] is True
    assert launched == ["taskmgr", "control"]

    # ---- Clipboard with mocked PowerShell ----
    seen_cmds: list[str] = []

    def fake_ps(cmd: str):
        seen_cmds.append(cmd)
        if "Get-Clipboard" in cmd:
            return 0, "hello from clipboard", ""
        if "Set-Clipboard" in cmd:
            return 0, "", ""
        return 1, "", "unexpected"

    r_get = sc.clipboard_action("get", lang="en", ps_runner=fake_ps)
    assert r_get["ok"] is True and r_get["text"] == "hello from clipboard", r_get
    r_set = sc.clipboard_action("set", text="Secret क्लिप", lang="en", ps_runner=fake_ps)
    assert r_set["ok"] is True
    r_clear = sc.clipboard_action("clear", lang="en", ps_runner=fake_ps)
    assert r_clear["ok"] is True
    r_empty = sc.clipboard_action("get", lang="en", ps_runner=lambda cmd: (0, "", ""))
    assert r_empty["ok"] is True and r_empty["text"] == ""

    # ---- Wi-Fi / admin status ----
    r_wifi = sc.get_wifi_status(lang="en", ps_runner=lambda cmd: (0, "CONNECTED|HomeWiFi|Wi-Fi", ""))
    assert r_wifi["ok"] is True and r_wifi["connected"] is True and r_wifi["ssid"] == "HomeWiFi", r_wifi
    r_wifi_off = sc.get_wifi_status(lang="en", ps_runner=lambda cmd: (0, "DISCONNECTED", ""))
    assert r_wifi_off["ok"] is True and r_wifi_off["connected"] is False
    assert sc.get_admin_status(lang="en", ps_runner=lambda cmd: (0, "ADMIN", ""))["is_admin"] is True
    assert sc.get_admin_status(lang="en", ps_runner=lambda cmd: (0, "STANDARD", ""))["is_admin"] is False

    # ---- Volume / media keys with mocked actions ----
    orig_vol = actions.get_system_volume_percent
    orig_key = actions.send_media_key
    keys_sent: list[str] = []
    actions.get_system_volume_percent = lambda: 42
    actions.send_media_key = lambda key: keys_sent.append(str(key)) or True
    try:
        r_vol = sc.get_volume_status("en")
        assert r_vol["ok"] is True and r_vol["level"] == 42, r_vol
        r_key = sc.send_media_key_verified("next", lang="en")
        assert r_key["ok"] is True and keys_sent == ["next"], (r_key, keys_sent)
        actions.send_media_key = lambda key: False
        assert sc.send_media_key_verified("playpause", lang="en")["ok"] is False
    finally:
        actions.get_system_volume_percent = orig_vol
        actions.send_media_key = orig_key

    # ---- execute_system_control dispatch ----
    assert sc.execute_system_control({"kind": "lock_screen"}, lang="en", locker=lambda: True)["ok"] is True
    tool_calls: list[str] = []
    assert sc.execute_system_control(
        {"kind": "open_tool", "tool": "control"}, lang="en", launcher=lambda t: tool_calls.append(t)
    )["ok"] is True
    assert tool_calls == ["control"]
    assert sc.execute_system_control(
        {"kind": "clipboard_get"}, lang="en", ps_runner=fake_ps
    )["text"] == "hello from clipboard"
    assert sc.execute_system_control(
        {"kind": "kill_app", "target": "notepad"}, lang="en", confirm_fn=lambda q: False
    )["cancelled"] is True
    assert sc.execute_system_control(
        {"kind": "empty_recycle_bin"}, lang="en", confirm_fn=lambda q: False
    )["cancelled"] is True


# ---------------------------------------------------------------------------
# 5. Kill app + recycle bin confirmation gating & verification
# ---------------------------------------------------------------------------
def test_kill_and_recycle_bin_confirmation_gating() -> None:
    import system_controls as sc

    # Protected process: never confirms, never touches processes.
    asked: list[str] = []
    res = sc.kill_app_verified("explorer", lang="en", confirm_fn=lambda q: asked.append(q) or True)
    assert res["ok"] is False and res["protected"] is True, res
    assert asked == [], asked

    # Cancel path: confirmation asked once, nothing killed.
    asked.clear()
    res = sc.kill_app_verified("notepad", lang="en", confirm_fn=lambda q: asked.append(q) or False)
    assert res["ok"] is False and res["cancelled"] is True, res
    assert len(asked) == 1 and "notepad" in asked[0].lower() and "yes" in asked[0].lower()

    # Confirm path with fake psutil: terminated process disappears and verifies.
    class _FakeProc:
        def __init__(self, name: str):
            self.info = {"pid": 4321, "name": name}
            self.terminated = False

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.terminated = True

    class _FakePsutil:
        def __init__(self, procs):
            self.procs = procs

        def process_iter(self, attrs=None):
            return [p for p in self.procs if not p.terminated]

    procs = [_FakeProc("notepad.exe"), _FakeProc("explorer.exe")]
    orig_psutil = sc.psutil
    sc.psutil = _FakePsutil(procs)
    try:
        res = sc.kill_app_verified("notepad", lang="en", confirm_fn=lambda q: True)
        assert res["ok"] is True and res["verified"] is True and res["killed"] == ["notepad.exe"], res
        assert procs[0].terminated is True and procs[1].terminated is False
        # Unknown app → honest not-found.
        res_nf = sc.kill_app_verified("doesnotexist", lang="en", confirm_fn=lambda q: True)
        assert res_nf["ok"] is False and res_nf.get("not_found") is True, res_nf
    finally:
        sc.psutil = orig_psutil

    # Recycle bin: cancel asks once and never queries/calls emptier.
    asked.clear()
    res_cancel = sc.empty_recycle_bin_verified(
        lang="en",
        confirm_fn=lambda q: asked.append(q) or False,
        ps_runner=lambda cmd: (_ for _ in ()).throw(AssertionError("must not query on cancel")),
        emptier=lambda: (_ for _ in ()).throw(AssertionError("must not empty on cancel")),
    )
    assert res_cancel["ok"] is False and res_cancel["cancelled"] is True, res_cancel
    assert len(asked) == 1 and "recycle bin" in asked[0].lower()

    # Confirm path: item count before/after + emptier call verified.
    counts = iter([(0, "4\n", ""), (0, "0\n", "")])
    emptied = {"called": 0}

    def fake_runner(cmd: str):
        return next(counts)

    def fake_emptier() -> int:
        emptied["called"] += 1
        return 0

    res = sc.empty_recycle_bin_verified(
        lang="en", confirm_fn=lambda q: True, ps_runner=fake_runner, emptier=fake_emptier
    )
    assert res["ok"] is True and res["verified"] is True, res
    assert res["items_before"] == 4 and emptied["called"] == 1

    # Already empty short-circuit: no emptier call.
    res_already = sc.empty_recycle_bin_verified(
        lang="en",
        confirm_fn=lambda q: True,
        ps_runner=lambda cmd: (0, "0", ""),
        emptier=lambda: (_ for _ in ()).throw(AssertionError("must not empty when already empty")),
    )
    assert res_already["ok"] is True and res_already["items_before"] == 0

    # Handler-level confirmation passes ai.ask_confirmation and speaks cancellation.
    import command_handlers as ch
    import ai_assistant as ai

    asked_ai: list[str] = []
    spoken: list[str] = []
    orig_ask = ai.ask_confirmation
    orig_speak = ai.speak
    orig_beep = ai.beep_working
    orig_bridge = ai._bridge_set_state
    orig_log = ai.log
    ai.ask_confirmation = lambda q: asked_ai.append(str(q)) or False
    ai.speak = lambda text, **kw: spoken.append(str(text))
    ai.beep_working = lambda *a, **k: None
    ai._bridge_set_state = lambda *a, **k: None
    ai.log = lambda *a, **k: None
    try:
        assert ch.handle_system_control_command("kill notepad", detected_lang="en") is True
        assert len(asked_ai) == 1 and "notepad" in asked_ai[0].lower()
        assert spoken and "cancel" in spoken[-1].lower()
        assert ch.handle_system_control_command("empty recycle bin", detected_lang="en") is True
        assert len(asked_ai) == 2 and "recycle bin" in asked_ai[1].lower()
        assert spoken and "recycle bin" in spoken[-1].lower()
    finally:
        ai.ask_confirmation = orig_ask
        ai.speak = orig_speak
        ai.beep_working = orig_beep
        ai._bridge_set_state = orig_bridge
        ai.log = orig_log


# ---------------------------------------------------------------------------
# 6. Trace logger: format, redaction, disabled flag, and module wiring
# ---------------------------------------------------------------------------
def test_trace_logger_format_redaction_and_wiring() -> None:
    import trace_logger as tl

    lines: list[str] = []
    tl.reset_for_tests()
    tl.set_sink(lines.append)
    try:
        tid = tl.new_turn()
        assert tl.current_turn_id() == tid
        line = tl.trace("CAPTURE", "dur=1.00s max_spk=0.123")
        expected_prefix = f"[T{tid:03d}]"
        assert re.match(
            r"^\[\d{2}:\d{2}:\d{2}\.\d{3}\] \[T\d{3}\] CAPTURE dur=1\.00s max_spk=0\.123$",
            line,
        ), line
        assert expected_prefix in line
        assert lines == [line]
        assert tl.get_recent_traces()[-1] == line
        assert tl.turn_label(tid) == f"T{tid:03d}"

        # Sanitization: single-line, redacts keys, flattens braces, truncates.
        dirty = (
            "line1\nline2 api_key=supersecret AIzaSyA1234567890abcdef "
            "sk-abcdef1234567890 {\"giant\": \"json\"}"
        )
        clean = tl.sanitize_detail(dirty)
        assert "\n" not in clean and "{" not in clean and "}" not in clean
        for secret in ("supersecret", "AIzaSy", "sk-abcdef"):
            assert secret not in clean, (secret, clean)
        assert "api_key" not in clean and "[REDACTED]" in clean, clean
        long_clean = tl.sanitize_detail("x" * 500)
        assert len(long_clean) <= tl._MAX_DETAIL and long_clean.endswith("...")

        # Unknown events are coerced to ROUTE; secrets never hit sink.
        before = len(lines)
        tl.trace("NOT_A_REAL_EVENT", "token=topsecret123")
        assert len(lines) == before + 1
        assert "] ROUTE " in lines[-1] and "topsecret123" not in lines[-1]

        # Disabled via env: returns empty and emits nothing.
        os.environ["INSANE_TRACE_LOG"] = "0"
        assert tl.trace("ROUTE", "hidden") == ""
        assert len(lines) == before + 1
        os.environ.pop("INSANE_TRACE_LOG", None)

        # Wiring in system_controls (EXEC_START/EXEC_END)
        import system_controls as sc

        r = sc.execute_system_control({"kind": "time"}, lang="en")
        assert r["ok"] is True
        assert any("] EXEC_START system_control:time" in ln for ln in lines), lines[-4:]

        # Wiring in web_intel parse
        import web_intel as wi

        assert wi.parse_web_intent("what is the meaning of gravity")["kind"] == "meaning"
        assert any("] ROUTE web_intent kind=meaning" in ln for ln in lines)

        # Wiring in desktop_automation engine
        import desktop_automation.engine as da_engine

        assert da_engine.route_step({"action": "click", "x": 10, "y": 20}) == "fast"
        assert any("] ROUTE desktop_step action=click route=fast" in ln for ln in lines)

        # Wiring in tts_engine (empty text → tier=none, no real TTS)
        import tts_engine

        assert tts_engine.speak_chunks("", lang="en")["tier"] == "none"
        assert any("] SPEAK tts tier=none empty" in ln for ln in lines)

        # Wiring in system_admin (protected process → no side effect)
        import system_admin

        r_sa = system_admin.answer_system_admin(
            {"kind": "kill_process", "target": "explorer"}, lang="en", confirm_fn=lambda q: False
        )
        assert r_sa["ok"] is False
        assert any("] EXEC_START system_admin:kill_process" in ln for ln in lines)

        # End-to-end ai_assistant.handle_command turn: ROUTE → EXEC_START → EXEC_END → SPEAK → TURN_DONE
        import ai_assistant as ai

        orig_speak = ai.speak
        orig_beep = ai.beep_working
        orig_bridge = ai._bridge_set_state
        orig_log = ai.log
        ai.speak = lambda text, **kw: lines.append(f"MOCK_SPEAK {text}")
        ai.beep_working = lambda *a, **k: None
        ai._bridge_set_state = lambda *a, **k: None
        ai.log = lambda *a, **k: None
        ai._trace_capture_turn = False
        ai._memory.clear()
        try:
            ai.handle_command("time batao", detected_lang="en")
        finally:
            ai.speak = orig_speak
            ai.beep_working = orig_beep
            ai._bridge_set_state = orig_bridge
            ai.log = orig_log
            ai._memory.clear()
        trace_lines = [ln for ln in lines if ln.startswith("[")]
        assert any("] ROUTE input='time batao'" in ln for ln in trace_lines), trace_lines[-6:]
        assert any("] EXEC_START cmd='time batao'" in ln for ln in trace_lines)
        assert any("] EXEC_START system_control:time" in ln for ln in trace_lines)
        assert any("] EXEC_END system_control:time ok=True" in ln for ln in trace_lines)
        assert any("] EXEC_END ok=True" in ln for ln in trace_lines)
        assert any("] TURN_DONE" in ln for ln in trace_lines)

        # Every emitted trace line conforms to the millisecond single-line format.
        line_re = re.compile(
            r"^\[\d{2}:\d{2}:\d{2}\.\d{3}\] \[T\d{3}\] "
            r"(?:CAPTURE|STT|GATE|ROUTE|EXEC_START|EXEC_END|SPEAK|TURN_DONE)(?: .*)?$"
        )
        for ln in trace_lines:
            assert line_re.match(ln), ln
    finally:
        tl.set_sink(None)
        tl.reset_for_tests()


def main() -> int:
    tests = [
        test_strict_wake_gate_and_negation_guards,
        test_main_loop_wake_gating_and_bypasses,
        test_pending_action_ttl_and_confirm_flow,
        test_new_system_controls_parse_and_execute_mocked,
        test_kill_and_recycle_bin_confirmation_gating,
        test_trace_logger_format_redaction_and_wiring,
    ]
    for fn in tests:
        fn()
        print(f"PASS {fn.__name__}")
    print("WAKE_CONTROLS_TRACE_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
