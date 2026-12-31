"""Verification tests for insane-ast upgrades:
a) GEMINI_MODEL / GEMINI_STT_MODEL default to gemini-3.5-flash-lite & .env overrides conflicting env vars
b) WHISPER_MODEL defaults to multilingual 'small' (not 'tiny.en')
c) MIC_DEVICE_INDEX defaults to None with fallback on missing/disconnected index
d) Voice routing hits lazy handlers for DesktopEngine, RelayBridge, CloudDispatcher
e) Zero references to nircmd.exe remain and nircmd.exe is deleted
"""
from __future__ import annotations

import os
import sys
import tempfile
import types
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _save_env(keys: tuple[str, ...]) -> dict[str, str | None]:
    return {k: os.environ.get(k) for k in keys}


def _restore_env(saved: dict[str, str | None]) -> None:
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def test_gemini_model_defaults_and_env_override() -> None:
    import llm_brain
    import stt_engine

    keys = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_MODEL", "GEMINI_STT_MODEL")
    saved = _save_env(keys)
    try:
        os.environ.pop("GEMINI_MODEL", None)
        os.environ.pop("GEMINI_STT_MODEL", None)
        assert llm_brain.DEFAULT_GEMINI_MODEL == "gemini-3.5-flash-lite"
        assert stt_engine.DEFAULT_GEMINI_STT_MODEL == "gemini-3.5-flash-lite"
        assert stt_engine.get_gemini_stt_model() == "gemini-3.5-flash-lite"

        # Conflicting OS env vars must be overridden by .env; whitespace/quotes stripped.
        os.environ["GOOGLE_API_KEY"] = "stale_google_key"
        os.environ["GEMINI_API_KEY"] = "stale_gemini_key"
        os.environ["GEMINI_MODEL"] = "gemini-2.0-flash"

        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                'GEMINI_API_KEY="  AIzaTestDotEnvKey123  "\n'
                "GEMINI_MODEL='gemini-3.5-flash-lite'\n",
                encoding="utf-8",
            )
            key, model = llm_brain.resolve_gemini_settings(str(env_file))
            assert key == "AIzaTestDotEnvKey123", key
            assert model == "gemini-3.5-flash-lite", model
            assert stt_engine.get_gemini_api_key(env_file) == "AIzaTestDotEnvKey123"

            brain = llm_brain.LLMBrain(env_path=str(env_file))
            assert brain.available is True
            assert brain.model == "gemini-3.5-flash-lite"
            assert brain.api_key == "AIzaTestDotEnvKey123"
            assert brain.client._api_client.api_key == "AIzaTestDotEnvKey123"

        # Verify no frequency_penalty or presence_penalty appear in LLM/STT calls.
        for src_name in ("llm_brain.py", "stt_engine.py"):
            src = (ROOT / src_name).read_text(encoding="utf-8")
            assert "frequency_penalty" not in src, src_name
            assert "presence_penalty" not in src, src_name
    finally:
        _restore_env(saved)


def test_whisper_model_defaults_to_multilingual_small() -> None:
    import stt_engine as st

    saved = _save_env(("WHISPER_MODEL",))
    try:
        os.environ.pop("WHISPER_MODEL", None)
        assert st.WHISPER_MODEL_NAME == "small"
        assert st.get_whisper_model_name() == "small"

        fake_mod = types.ModuleType("faster_whisper")
        calls = []

        class FakeSeg:
            text = "chrome kholo"

        class FakeModel:
            def __init__(self, name, **kwargs):
                calls.append({"model": name, "init": kwargs})

            def transcribe(self, audio, **kwargs):
                calls[-1]["transcribe"] = kwargs
                return [FakeSeg()], types.SimpleNamespace(language="hi")

        fake_mod.WhisperModel = FakeModel
        orig_mod = sys.modules.get("faster_whisper")
        sys.modules["faster_whisper"] = fake_mod
        st._whisper_model = None
        st._whisper_model_id = None
        try:
            res = st.transcribe_audio(np.zeros(1600, dtype=np.float32), 16000, provider="whisper")
        finally:
            st._whisper_model = None
            st._whisper_model_id = None
            if orig_mod is None:
                sys.modules.pop("faster_whisper", None)
            else:
                sys.modules["faster_whisper"] = orig_mod

        assert calls and calls[0]["model"] == "small", calls
        assert calls[0]["init"]["device"] == "cpu"
        assert calls[0]["init"]["compute_type"] == "int8"
        assert calls[0]["transcribe"].get("language") == "en", calls[0]["transcribe"]
        assert calls[0]["transcribe"].get("condition_on_previous_text") is False, calls[0]["transcribe"]
        assert res["model"] == "small" and res["language"] == "hi", res
    finally:
        _restore_env(saved)


def test_mic_device_index_default_none_and_fallback() -> None:
    import ai_assistant as ai

    saved = _save_env(("MIC_DEVICE_INDEX",))
    orig_sd = ai.sd
    try:
        assert ai.MIC_DEVICE_INDEX is None
        os.environ.pop("MIC_DEVICE_INDEX", None)
        assert ai.get_mic_device_index() is None

        os.environ["MIC_DEVICE_INDEX"] = "not-an-int"
        assert ai.get_mic_device_index() is None

        class FakeSd:
            @staticmethod
            def query_devices():
                return [{"name": "Default Mic", "max_input_channels": 2}]

        ai.sd = FakeSd()
        os.environ["MIC_DEVICE_INDEX"] = "99"
        assert ai.get_mic_device_index() is None

        os.environ["MIC_DEVICE_INDEX"] = "0"
        assert ai.get_mic_device_index() == 0
    finally:
        ai.sd = orig_sd
        _restore_env(saved)


def test_voice_routing_hits_lazy_handlers() -> None:
    import ai_assistant as ai
    import command_handlers as ch
    from desktop_automation import kill_switch

    spoken: list[str] = []
    states: list[tuple[str, str]] = []
    orig_speak = ai.speak
    orig_bridge = ai._bridge_set_state
    orig_confirm = ai.ask_confirmation
    orig_beep = ai.beep_working
    orig_cloud_worker = ch._dispatch_cloud_async

    ai.speak = lambda text, mode="normal": spoken.append(text)
    ai._bridge_set_state = lambda state, **kw: states.append((state, kw.get("status_text", "")))
    ai.ask_confirmation = lambda q: True
    ai.beep_working = lambda *a, **k: None

    cloud_calls = []
    ch._dispatch_cloud_async = lambda jt, pl, flush_only=False, run_async=True: cloud_calls.append(
        {"job_type": jt, "payload": pl, "flush_only": flush_only}
    )

    try:
        kill_switch.clear_abort()
        # 1. Desktop Automation (dry run)
        spoken.clear(); states.clear()
        ai.handle_command("automate dry run click save")
        assert any("dry run" in s.lower() for s in spoken), spoken
        assert any(st == "acting" for st, _ in states), states

        # 2. Coder Relay
        spoken.clear(); states.clear()
        ai.handle_command("start relay")
        assert any("relay ready" in s.lower() for s in spoken), spoken
        assert any(st == "acting" for st, _ in states), states

        spoken.clear()
        ai.handle_command("stop relay")
        assert any("stopped" in s.lower() for s in spoken), spoken

        # 3. Cloud Dispatcher
        spoken.clear(); cloud_calls.clear()
        ai.handle_command("schedule discord hello team")
        ai.handle_command("queue tournament card Sunday Cup")
        ai.handle_command("flush cloud jobs")
        assert len(cloud_calls) == 3, cloud_calls
        assert cloud_calls[0]["job_type"] == "discord_announce"
        assert cloud_calls[0]["payload"] == {"message": "hello team"}
        assert cloud_calls[1]["job_type"] == "admin_tournament_card"
        assert cloud_calls[1]["payload"] == {"title": "Sunday Cup"}
        assert cloud_calls[2]["flush_only"] is True
    finally:
        ai.speak = orig_speak
        ai._bridge_set_state = orig_bridge
        ai.ask_confirmation = orig_confirm
        ai.beep_working = orig_beep
        ch._dispatch_cloud_async = orig_cloud_worker
        kill_switch.clear_abort()


def test_zero_nircmd_references_and_brightness_fallback() -> None:
    import actions

    assert not (ROOT / "nircmd.exe").exists(), "nircmd.exe still exists"
    this_file = Path(__file__).resolve()
    for p in ROOT.rglob("*"):
        if not p.is_file() or p.resolve() == this_file:
            continue
        if "__pycache__" in p.parts or ".agent" in p.parts:
            continue
        if p.suffix.lower() in (".py", ".txt", ".bat", ".ps1", ".json", ".example"):
            content = p.read_text(encoding="utf-8", errors="ignore")
            assert "nircmd" not in content.lower(), f"nircmd found in {p}"

    # Brightness helper handles unsupported display cleanly.
    orig_get = actions._get_wmi_brightness
    orig_set = actions._set_wmi_brightness
    actions._get_wmi_brightness = lambda: None
    actions._set_wmi_brightness = lambda pct: False
    try:
        res = actions.change_brightness(10)
        assert res["ok"] is False and "not supported" in res["reason"].lower(), res
        level_state = [50]
        actions._get_wmi_brightness = lambda: level_state[0]
        actions._set_wmi_brightness = lambda pct: (
            level_state.__setitem__(0, int(pct)),
            pct == 60,
        )[1]
        res2 = actions.change_brightness(10)
        assert res2["ok"] is True and res2["level"] == 60, res2
    finally:
        actions._get_wmi_brightness = orig_get
        actions._set_wmi_brightness = orig_set


def test_aq_token_resilience_and_single_shot_fallback() -> None:
    import llm_brain
    import stt_engine as st

    keys = ("GEMINI_API_KEY",)
    saved = _save_env(keys)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "GEMINI_API_KEY=AQ.Ab8TestDirectToken999\n",
                encoding="utf-8",
            )
            diag = llm_brain.resolve_auth_diagnostics(str(env_file))
            assert diag["token_format"] == "AQ.", diag
            assert diag["api_key"] == "AQ.Ab8TestDirectToken999", diag

            brain = llm_brain.LLMBrain(env_path=str(env_file))
            assert brain.available is True
            assert brain.token_format == "AQ."
            assert brain.api_key == "AQ.Ab8TestDirectToken999"
            assert brain.client._api_client.api_key == "AQ.Ab8TestDirectToken999"

            tok_info = st.get_auth_token_info(env_file)
            assert tok_info["token_format"] == "AQ."
            assert tok_info["api_key"] == "AQ.Ab8TestDirectToken999"

            # Single-shot auth breaker on LLMBrain if a request ever returns 401.
            brain._handle_gemini_error("test", RuntimeError("401 UNAUTHENTICATED"))
            assert brain._auth_rejected is True and brain.available is False
            assert brain.chat("hello") is None

        # STT single-shot auth breaker: 401/UNAUTHENTICATED trips once and falls back.
        st.reset_auth_breaker()
        os.environ["GEMINI_API_KEY"] = "AQ.FakeKeyForAuthBreakerTest"
        calls = {"gemini": 0, "whisper": 0}
        orig_gem = st.transcribe_with_gemini
        orig_whisp = st.transcribe_with_whisper

        def fake_gem(*_a, **_k):
            calls["gemini"] += 1
            raise RuntimeError("401 UNAUTHENTICATED ACCESS_TOKEN_TYPE_UNSUPPORTED")

        def fake_whisp(*_a, **_k):
            calls["whisper"] += 1
            return {
                "raw_text": "chrome kholo",
                "english_text": "chrome kholo",
                "language": "hinglish",
                "provider": "whisper",
                "model": "small",
                "fallback": False,
            }

        st.transcribe_with_gemini = fake_gem
        st.transcribe_with_whisper = fake_whisp
        try:
            r1 = st.transcribe_audio(np.zeros(1600, dtype=np.float32), 16000, provider="gemini")
            r2 = st.transcribe_audio(np.zeros(1600, dtype=np.float32), 16000, provider="gemini")
        finally:
            st.transcribe_with_gemini = orig_gem
            st.transcribe_with_whisper = orig_whisp
            st.reset_auth_breaker()

        assert r1["fallback"] is True and r2["fallback"] is True
        assert calls["gemini"] == 1 and calls["whisper"] == 2, calls
    finally:
        _restore_env(saved)


def test_active_media_first_tts_chunking_widgets_and_triage() -> None:
    import ai_assistant as ai
    import capability_intent as ci
    import command_handlers as ch
    import notch_bridge as nb
    import notifier_triage as nt

    # 1. TTS chunking on long capability reply; <=220-char replies stay single-request.
    long_reply = ci.get_capability_reply("what can you do")
    assert long_reply and len(long_reply) > 160
    chunks = ai._split_tts_chunks(long_reply, max_chars=160)
    assert len(chunks) >= 2 and all(len(c) <= 160 for c in chunks), chunks
    assert ai._TTS_BARGE_CHUNK_CHARS == 220
    short_reply = "Short reply under the single-request threshold."
    assert len(short_reply) <= 220
    assert ai._split_tts_chunks(short_reply, max_chars=ai._TTS_BARGE_CHUNK_CHARS) == [short_reply]

    # 2. Active media first before YouTube preset
    spoken: list[str] = []
    yt_calls: list[str] = []
    orig_speak = ai.speak
    orig_yt = ai.youtube_play_song
    orig_toggle = ai.handle_active_media_toggle
    ai.speak = lambda text, mode="normal": spoken.append(text)
    ai.youtube_play_song = lambda q: yt_calls.append(q)
    try:
        ai.handle_active_media_toggle = lambda action="playpause": True
        ai.handle_command("play")
        ai.handle_command("play the video")
        assert yt_calls == [], yt_calls

        ai.handle_active_media_toggle = lambda action="playpause": False
        ai.handle_command("play")
        assert yt_calls == [""], yt_calls

        yt_calls.clear()
        ai.handle_command("play thunderstruck")
        assert yt_calls == ["thunderstruck"], yt_calls
    finally:
        ai.speak = orig_speak
        ai.youtube_play_song = orig_yt
        ai.handle_active_media_toggle = orig_toggle

    # 3. Alarm parsing + Notch widget payload compatibility
    secs, target_str, label = ch.parse_alarm_time("set an alarm for 7:30 am")
    assert secs is not None and secs > 0 and target_str == "7:30 AM" and label == "Alarm"

    bridge = nb.NotchBridge(port=0)
    assert set(bridge.payload().keys()) == {"state", "speaker", "audio_level", "status_text"}
    bridge.update_widget("timer", {"remaining_sec": 125, "label": "Timer"})
    p_with = bridge.payload()
    assert p_with["widgets"]["timer"] == {"remaining_sec": 125, "label": "Timer"}
    bridge.update_widget("timer", None)
    assert "widgets" not in bridge.payload()

    # 4. Smart notification triage classification & safe WinRT no-op
    c1 = nt.classify_notification("com.anthropic.claude", "Task done", "Build completed")
    assert c1["category"] == "coder" and c1["speak"] is True
    c2 = nt.classify_notification("WhatsApp", "Rohan", "Reach in 10 mins")
    assert c2["category"] == "whatsapp" and "Rohan" in c2["summary"]
    c3 = nt.classify_notification("Instagram", "alex", "liked your reel", mute_instagram=False)
    assert c3["category"] == "instagram" and c3["speak"] is True
    c3_muted = nt.classify_notification("Instagram", "alex", "liked your reel", mute_instagram=True)
    assert c3_muted["speak"] is False

    heard: list[str] = []
    listener = nt.NotificationTriageListener(speak_fn=heard.append)
    listener.ingest_notification("WhatsApp", "Mom", "Call me", notif_id=101, force_bluetooth=False)
    assert heard == []  # gated when Bluetooth headset disconnected
    listener.ingest_notification("WhatsApp", "Mom", "Call me", notif_id=102, force_bluetooth=True)
    listener.ingest_notification("WhatsApp", "Mom", "Call me", notif_id=102, force_bluetooth=True)
    assert len(heard) == 1 and "Mom" in heard[0], heard
    # Safe no-op when notification DB path is missing
    missing_listener = nt.NotificationTriageListener(
        speak_fn=heard.append,
        db_path=r"D:\__nonexistent_wpndatabase_test__.db",
    )
    assert missing_listener.start() is False
    assert "not found" in missing_listener.reason.lower()


def test_single_startup_init_no_duplicate() -> None:
    import subprocess

    code = (
        "import sys; sys.path.insert(0, r'" + str(ROOT) + "'); "
        "import ai_assistant, command_handlers; "
        "assert command_handlers._ai() is ai_assistant; "
        "ai_assistant._initialize_startup_once()"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", code],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    banner_count = proc.stdout.count("INSANE ASSISTANT — ready")
    hotkey_count = proc.stdout.count("I=toggle | P=private")
    assert banner_count == 1, (banner_count, proc.stdout)
    assert hotkey_count == 1, (hotkey_count, proc.stdout)


def test_hinglish_spoken_responses_and_phrases() -> None:
    import ai_assistant as ai
    import app_registry as ar

    p1 = ar.parse_open_command("mere liye Instagram on kar do")
    assert p1 and p1["canonical"] == "instagram", p1
    p2 = ar.parse_open_command("WhatsApp open karna")
    assert p2 and p2["canonical"] == "whatsapp", p2

    spoken: list[str] = []
    orig_speak = ai.speak
    orig_resolve = ai.resolve_and_open_app
    orig_close = ai.close_active_window
    orig_timer = ai.set_timer
    orig_beep = ai.beep_working
    orig_bridge = ai._bridge_set_state
    orig_lang = ai._current_lang

    ai.speak = lambda text, mode="normal": spoken.append(text)
    ai.beep_working = lambda *a, **k: None
    ai._bridge_set_state = lambda *a, **k: None
    ai.resolve_and_open_app = lambda canonical, prefer="auto": {
        "display_name": canonical.title(), "tier": 1, "kind": "exe", "installed": True, "target": canonical
    }
    ai.close_active_window = lambda dry_run=False: {"ok": True, "kind": "wm_close", "title": "Win", "process": "notepad.exe", "class": "Notepad"}
    ai.set_timer = lambda secs, label="Timer": None
    try:
        spoken.clear()
        ai.handle_command("Kese ho?", detected_lang="hinglish")
        assert spoken and spoken[-1].isascii(), spoken

        spoken.clear()
        ai.handle_command("WhatsApp open karo", detected_lang="hinglish")
        assert spoken and "khol raha hoon" in spoken[-1].lower(), spoken

        spoken.clear()
        ai.handle_command("Insane, close the current window", detected_lang="hinglish")
        assert spoken and spoken[-1] == "Current window band kar raha hoon.", spoken

        spoken.clear()
        ai.handle_command("Insane, set a timer for 1 minute", detected_lang="hinglish")
        assert spoken and "set ho gaya hai" in spoken[-1].lower(), spoken
    finally:
        ai.speak = orig_speak
        ai.resolve_and_open_app = orig_resolve
        ai.close_active_window = orig_close
        ai.set_timer = orig_timer
        ai.beep_working = orig_beep
        ai._bridge_set_state = orig_bridge
        ai._current_lang = orig_lang


def test_skydive_multistep_vision_agent_routing_and_safety() -> None:
    import ai_assistant as ai
    import command_handlers as ch
    from desktop_automation import engine as da_engine, kill_switch
    from PIL import Image

    assert ch.is_multistep_desktop_intent(
        "go to WhatsApp, open KV Goalpara chat and see if there is any new message"
    ) is True
    assert ch.is_multistep_desktop_intent(
        "WhatsApp pe jao, KV Goalpara chat kholo aur dekho last message kis date ka hai"
    ) is True
    assert ch.is_multistep_desktop_intent(
        "open Antigravity, go to insane-ast project and type hello"
    ) is True
    assert ch.is_multistep_desktop_intent("open chrome") is False
    assert ch.is_multistep_desktop_intent("open chrome and spotify") is False

    # Verify Vision + UIA coordinate scaling, read-only pass-through, and Send confirmation gate.
    kill_switch.clear_abort()
    fake_screen = Image.new("RGB", (1920, 1080), (15, 15, 20))
    fake_uia = [{"name": "KV Goalpara", "control_type": "ListItem", "bbox": [100, 200, 300, 240], "automation_id": ""}]
    driven_steps: list[tuple[str, dict]] = []

    orig_drive = da_engine.DesktopEngine._drive
    da_engine.DesktopEngine._drive = lambda self, action, step: driven_steps.append((action, dict(step)))
    try:
        turn = {"i": 0}

        def plan_readonly(prompt_text, jpeg_bytes):
            assert "1280x720" in prompt_text and "1920x1080" in prompt_text
            assert jpeg_bytes and len(jpeg_bytes) > 100
            turn["i"] += 1
            if turn["i"] == 1:
                return {
                    "action": "click",
                    "x": 640,
                    "y": 360,
                    "target_name": "KV Goalpara",
                    "requires_confirm": False,
                    "speech": "",
                    "reason": "Open chat",
                }
            return {
                "action": "answer",
                "x": None,
                "y": None,
                "target_name": None,
                "requires_confirm": False,
                "speech": "KV Goalpara mein last message 27 December ka hai, aaj koi naya message nahi hai.",
                "reason": "Read last message date",
            }

        confirms: list[str] = []
        res = da_engine.run_vision_task(
            goal="WhatsApp pe jao, KV Goalpara chat kholo aur dekho last message kis date ka hai",
            lang="hinglish",
            confirm_callback=lambda q: confirms.append(q) or True,
            plan_fn=plan_readonly,
            screen_capture_fn=lambda: fake_screen,
            ui_reader_fn=lambda: fake_uia,
            app_launch=False,
        )
        assert res["ok"] is True and res["action"] == "answer", res
        assert "27 december" in res["speech"].lower(), res
        assert confirms == [], f"Read-only step should not confirm: {confirms}"
        assert driven_steps and driven_steps[0][1]["x"] == 960 and driven_steps[0][1]["y"] == 540, driven_steps

        # Risky Send action must invoke confirmation gate and block when denied.
        driven_steps.clear()
        denied_prompts: list[str] = []
        res_send = da_engine.run_vision_task(
            goal="send message hello",
            lang="en",
            confirm_callback=lambda q: denied_prompts.append(q) or False,
            plan_fn=lambda _p, _j: {
                "action": "click",
                "x": 1000,
                "y": 650,
                "target_name": "Send",
                "requires_confirm": True,
                "speech": "Send the message hello?",
                "reason": "Click Send button",
            },
            screen_capture_fn=lambda: fake_screen,
            ui_reader_fn=lambda: fake_uia,
            app_launch=False,
        )
        assert res_send["action"] == "blocked" and res_send["ok"] is False, res_send
        assert len(denied_prompts) == 1 and driven_steps == [], (denied_prompts, driven_steps)
    finally:
        da_engine.DesktopEngine._drive = orig_drive
        kill_switch.clear_abort()

    # Verify handle_command routes multi-step prompt into command_handlers -> DesktopEngine
    orig_vision = da_engine.run_vision_task
    orig_speak = ai.speak
    orig_beep = ai.beep_working
    orig_bridge = ai._bridge_set_state
    routed_goals: list[str] = []
    spoken: list[str] = []
    da_engine.run_vision_task = lambda **kw: routed_goals.append(kw["goal"]) or {
        "ok": True, "action": "answer", "aborted": False, "speech": "No new message today."
    }
    ai.speak = lambda text, mode="normal": spoken.append(text)
    ai.beep_working = lambda *a, **k: None
    ai._bridge_set_state = lambda *a, **k: None
    try:
        ai.handle_command("go to WhatsApp, open KV Goalpara chat and see if there is any new message", detected_lang="en")
        assert len(routed_goals) == 1 and "KV Goalpara" in routed_goals[0], routed_goals
        assert spoken == ["No new message today."], spoken
    finally:
        da_engine.run_vision_task = orig_vision
        ai.speak = orig_speak
        ai.beep_working = orig_beep
        ai._bridge_set_state = orig_bridge


def test_auto_launch_notch_helper() -> None:
    import ai_assistant as ai

    saved = _save_env(("AUTO_LAUNCH_NOTCH", "NOTCH_EXE_PATH"))
    orig_running = ai._is_process_running
    try:
        os.environ["AUTO_LAUNCH_NOTCH"] = "true"
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "INSANE-Notch.exe"
            fake_exe.write_bytes(b"MZ")

            spawned = []
            ai._is_process_running = lambda name: True
            assert ai.ensure_notch_running(str(fake_exe), popen_fn=lambda *a, **k: spawned.append((a, k))) is False
            assert spawned == []

            ai._is_process_running = lambda name: False
            assert ai.ensure_notch_running(str(fake_exe), popen_fn=lambda *a, **k: spawned.append((a, k))) is True
            assert len(spawned) == 1
            assert spawned[0][0][0] == [str(fake_exe)]
            assert spawned[0][1]["close_fds"] is True
    finally:
        ai._is_process_running = orig_running
        _restore_env(saved)


def main() -> int:
    tests = [
        test_gemini_model_defaults_and_env_override,
        test_whisper_model_defaults_to_multilingual_small,
        test_mic_device_index_default_none_and_fallback,
        test_voice_routing_hits_lazy_handlers,
        test_zero_nircmd_references_and_brightness_fallback,
        test_aq_token_resilience_and_single_shot_fallback,
        test_active_media_first_tts_chunking_widgets_and_triage,
        test_single_startup_init_no_duplicate,
        test_hinglish_spoken_responses_and_phrases,
        test_skydive_multistep_vision_agent_routing_and_safety,
        test_auto_launch_notch_helper,
    ]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("UPGRADES_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
