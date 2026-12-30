"""Comprehensive regression tests for Echo Guard, Verified System Controls,
Pending-Action execution, Weather/Browser routing, and Instagram Direct Inbox automation.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _make_pairs(n: int, spk_med: float, mic_med: float, target_corr: float):
    import math
    xs = [math.sin(i * 0.9) for i in range(n)]
    ys = [math.sin(i * 0.9) for i in range(n)] if target_corr > 0.45 else [
        math.sin(i * 0.9) if target_corr >= 0 else -math.sin(i * 0.9) for i in range(n)
    ]
    zs = [math.cos(i * 0.9) for i in range(n)]
    c = max(-0.99, min(0.99, target_corr))
    mix_s = [spk_med + 0.015 * x for x in xs]
    if abs(target_corr) < 0.45:
        mix_m = [
            max(0.0005, mic_med + (0.004 if mic_med >= 0.01 else 0.0008) * (c * y + math.sqrt(max(0.0, 1 - c * c)) * z))
            for y, z in zip(ys, zs)
        ]
    else:
        mix_m = [max(0.001, mic_med + (mic_med * 0.35) * y) for y in ys]
    return mix_m, mix_s


def test_echo_guard_low_rms_and_chatter_filter() -> None:
    import ai_assistant as ai
    import audio_guard as ag

    # 1. Exact live-log samples MUST PASS:
    v1 = ag.classify_speaker_bleed(
        *_make_pairs(12, 0.125, 0.003, -0.04),
        mode="smart",
        has_live_partial=True,
    )
    assert v1["is_bleed"] is False, v1

    v2 = ag.classify_speaker_bleed(
        *_make_pairs(12, 0.142, 0.002, -0.09),
        mode="smart",
        voiced_p90=0.004,
        bleed_baseline=0.001,
    )
    assert v2["is_bleed"] is False, v2

    # 2. Correlated speaker echo MUST REJECT:
    v3 = ag.classify_speaker_bleed(
        *_make_pairs(12, 0.14, 0.008, 0.65),
        mode="smart",
        has_live_partial=False,
    )
    assert v3["is_bleed"] is True, v3

    # 3. Post-STT playback chatter guard:
    assert ag.classify_playback_chatter(
        "down the volume",
        speaker_active=True,
        wake_word_required=False,
        has_wake_word=False,
        is_command_intent=ai.is_local_command_intent("down the volume"),
        ignore_chatter=True,
    )["ignore"] is False

    assert ag.classify_playback_chatter(
        "baby tonight we dance forever",
        speaker_active=True,
        wake_word_required=False,
        has_wake_word=ai.detect_wake_word("baby tonight we dance forever"),
        is_command_intent=ai.is_local_command_intent("baby tonight we dance forever"),
        ignore_chatter=True,
    )["ignore"] is True


def test_system_controls_brightness_bluetooth_settings_time_battery() -> None:
    import system_controls as sc

    # Brightness parsing
    assert sc.parse_system_control_intent("increase brightness") == {"kind": "brightness_delta", "delta": 15}
    assert sc.parse_system_control_intent("brightness badhao") == {"kind": "brightness_delta", "delta": 15}
    assert sc.parse_system_control_intent("brightness kam karo") == {"kind": "brightness_delta", "delta": -15}
    assert sc.parse_system_control_intent("set brightness to 70") == {"kind": "brightness_set", "value": 70}
    assert sc.parse_system_control_intent("full brightness") == {"kind": "brightness_set", "value": 100}
    assert sc.parse_system_control_intent("dim screen") == {"kind": "brightness_set", "value": 20}

    # Verified brightness execution (mocked WMI state)
    bright_state = {"val": 40}

    def fake_bright_ps(script: str):
        if "WmiSetBrightness" in script:
            import re as _re
            m = _re.search(r"Brightness=(\d+)", script)
            if m:
                bright_state["val"] = int(m.group(1))
            return 0, "SET_OK", ""
        return 0, str(bright_state["val"]), ""

    res_b = sc.set_brightness_verified(delta=15, lang="en", ps_runner=fake_bright_ps)
    assert res_b["ok"] is True and res_b["level"] == 55 and res_b["verified"] is True, res_b

    # WinRT Bluetooth ON/OFF script & output parser + verification
    ps_off = sc.build_winrt_bluetooth_radio_ps("off")
    assert "Windows.Devices.Radios.Radio" in ps_off
    assert "RadioState]::Off" in ps_off

    bt_state = {"state": "On"}

    def fake_bt_ps(script: str):
        if "RadioState]::Off" in script:
            bt_state["state"] = "Off"
            return 0, "SET=Allowed|STATE=Off", ""
        if "RadioState]::On" in script:
            bt_state["state"] = "On"
            return 0, "SET=Allowed|STATE=On", ""
        return 0, f"STATE={bt_state['state']}", ""

    r_off = sc.set_bluetooth_radio(False, lang="hinglish", ps_runner=fake_bt_ps)
    assert r_off["ok"] is True and r_off["state"] == "Off" and r_off["verified"] is True, r_off
    r_on = sc.set_bluetooth_radio(True, lang="en", ps_runner=fake_bt_ps)
    assert r_on["ok"] is True and r_on["state"] == "On" and r_on["verified"] is True, r_on

    # Bluetooth device disconnect (honest reporting when blocked vs succeeded)
    pnp_calls: list[str] = []
    connected_flag = {"on": True}

    def fake_bt_dev_ps(script: str):
        if "Disable-PnpDevice" in script:
            pnp_calls.append("disable")
            return 1, "", "Access is denied"  # Simulate non-elevated Windows
        if connected_flag["on"]:
            return 0, '[{"Name":"OnePlus Buds 3","Id":"BTHENUM\\\\DEV_1","Source":"pnp"}]', ""
        return 0, "[]", ""

    opened_uris: list[str] = []
    r_blocked = sc.disconnect_bluetooth_device(
        "",
        lang="hinglish",
        ps_runner=fake_bt_dev_ps,
        opener=lambda u: opened_uris.append(u),
        uia_disconnect_fn=lambda name: False,
    )
    assert r_blocked["ok"] is False and r_blocked["verified"] is False, r_blocked
    assert "OnePlus Buds 3" in r_blocked["speech"], r_blocked
    assert opened_uris == ["ms-settings:bluetooth"], opened_uris

    # Settings shortcuts & time/date/battery
    assert sc.parse_system_control_intent("audio settings")["uri"] == "ms-settings:sound"
    assert sc.parse_system_control_intent("bluetooth settings")["uri"] == "ms-settings:bluetooth"
    assert sc.parse_system_control_intent("wifi settings")["uri"] == "ms-settings:network-wifi"
    assert sc.parse_system_control_intent("display settings")["uri"] == "ms-settings:display"
    assert sc.parse_system_control_intent("battery settings")["uri"] == "ms-settings:batterysaver"
    assert sc.parse_system_control_intent("notification settings")["uri"] == "ms-settings:notifications"

    assert sc.execute_system_control({"kind": "time"}, lang="hinglish")["ok"] is True
    assert sc.execute_system_control({"kind": "date"}, lang="en")["ok"] is True


def test_pending_suggested_action_yes_executes_real_settings() -> None:
    import ai_assistant as ai
    import intent_repair
    import system_controls as sc

    opened: list[str] = []
    spoken: list[str] = []

    orig_speak = ai.speak
    orig_ask = ai.ask_gemini
    orig_open_settings = sc.open_windows_settings
    orig_repair = intent_repair.repair_with_gemini
    ai.speak = lambda text, **kw: spoken.append(str(text))
    sc.open_windows_settings = lambda uri, label="Settings", **kw: (
        opened.append(uri),
        {"ok": True, "uri": uri, "label": label, "speech": f"{label} khol di hai.", "tts_text": f"{label} खोल दी है।"},
    )[1]
    intent_repair.repair_with_gemini = lambda raw_text, **kw: {
        "repaired_text": raw_text,
        "intent": "chat",
        "confidence": 0.95,
        "args": {},
        "clarify_speech": "",
    }

    def fake_ask_gemini(text: str, lang: str = "en") -> str:
        ai._gemini_brain.last_speech_text = "क्या मैं ऑडियो सेटिंग्स खोल दूँ?"
        ai._gemini_brain.last_suggested_action = {"type": "open_settings", "target": "ms-settings:sound"}
        return "Kya aap chahte hain ki main audio settings khol doon?"

    ai.ask_gemini = fake_ask_gemini
    ai._memory.clear()
    try:
        # Turn 1: Insane offers to open audio settings with real suggested_action
        ai.handle_command("audio mein kuch dikkat lag rahi hai", detected_lang="hinglish")
        slot = ai._memory.get_pending_slot()
        assert slot and slot["type"] == "suggested_action", slot

        # Turn 2: User says "Yes." -> executes ms-settings:sound instead of fake-chatting!
        spoken.clear()
        ai.handle_command("Yes.", detected_lang="hinglish")
        assert opened == ["ms-settings:sound"], opened
        assert ai._memory.get_pending_slot() is None
        assert spoken and ("settings" in spoken[-1].lower() or "sound" in spoken[-1].lower() or "audio" in spoken[-1].lower()), spoken
    finally:
        ai.speak = orig_speak
        ai.ask_gemini = orig_ask
        sc.open_windows_settings = orig_open_settings
        intent_repair.repair_with_gemini = orig_repair
        ai._memory.clear()


def test_weather_location_cleaning_and_explicit_browser() -> None:
    import ai_assistant as ai
    import command_handlers as ch
    import web_intel as wi

    # 1. "what was the temperature of today, insane?" -> NEVER queries "today"
    p1 = wi.parse_web_intent("what was the temperature of today, insane?")
    assert p1 and p1["kind"] == "weather" and p1["query"] == "", p1

    # 2. "go to chrome and search what is the temperature of assam today" -> strips "today", browser='chrome'
    p2 = wi.parse_web_intent("go to chrome and search, what is the temperature of assam today?")
    assert p2 and p2["kind"] == "weather" and p2["query"] == "Assam" and p2["browser"] == "chrome", p2

    # 3. "go to chrome and search today's temperature, bro."
    p3 = wi.parse_web_intent("go to chrome and search today's temperature, bro.")
    assert p3 and p3["kind"] == "weather" and p3["query"] == "" and p3["browser"] == "chrome", p3

    # 4. Verify answer_weather uses WEATHER_CITY=Goalpara (not 'today') + handles 'assam today' -> Guwahati
    seen_cities: list[str] = []
    orig_city = os.environ.get("WEATHER_CITY")
    os.environ["WEATHER_CITY"] = "Goalpara"
    try:
        res_today = wi.answer_weather(
            "today",
            lang="hinglish",
            fetcher=lambda c, timeout=5.0: (
                seen_cities.append(c),
                {"current_condition": [{"temp_C": "22", "FeelsLikeC": "23", "humidity": "68", "weatherDesc": [{"value": "Clear"}]}]},
            )[1],
        )
        assert res_today["ok"] is True and seen_cities[-1] == "Goalpara", (seen_cities, res_today)
        assert "Goalpara" in res_today["speech"], res_today

        seen_cities.clear()
        res_assam = wi.answer_weather(
            "assam today",
            lang="en",
            fetcher=lambda c, timeout=5.0: (
                seen_cities.append(c),
                {"current_condition": [{"temp_C": "24", "FeelsLikeC": "25", "humidity": "60", "weatherDesc": [{"value": "Haze"}]}]},
            )[1],
        )
        assert res_assam["ok"] is True and seen_cities[-1] == "Guwahati", (seen_cities, res_assam)
        assert "Assam" in res_assam["speech"], res_assam
    finally:
        if orig_city is None:
            os.environ.pop("WEATHER_CITY", None)
        else:
            os.environ["WEATHER_CITY"] = orig_city

    # 5. Verify explicit Chrome search actually opens Chrome AND speaks weather summary
    browser_calls: list[tuple[str, str]] = []
    spoken: list[str] = []
    orig_search = ai.search_in_browser
    orig_speak = ai.speak
    orig_wttr = wi._fetch_wttr_json
    ai.search_in_browser = lambda q, b="chrome", speak_confirmation=True: browser_calls.append((q, b))
    ai.speak = lambda text, **kw: spoken.append(str(text))
    wi._fetch_wttr_json = lambda c, timeout=5.0: {
        "current_condition": [{"temp_C": "23", "FeelsLikeC": "24", "humidity": "62", "weatherDesc": [{"value": "Clear"}]}]
    }
    try:
        ch.handle_web_intel_command("go to chrome and search what is the temperature of assam today?", detected_lang="en")
        assert browser_calls == [("temperature of Assam", "chrome")], browser_calls
        assert spoken and "Assam" in spoken[-1], spoken
    finally:
        ai.search_in_browser = orig_search
        ai.speak = orig_speak
        wi._fetch_wttr_json = orig_wttr


def test_instagram_check_messages_routes_to_direct_inbox_and_rule() -> None:
    from desktop_automation import engine as da

    assert "NO PREMATURE DONE RULE" in da._VISION_SYSTEM_PROMPT
    assert "direct/inbox" in da.open_instagram_direct_inbox.__code__.co_consts[1]

    opened: list[str] = []
    orig_open = da.open_instagram_direct_inbox
    da.open_instagram_direct_inbox = lambda opener=None: (opened.append("https://www.instagram.com/direct/inbox/"), True)[1]
    try:
        target = da._focus_or_launch_goal_app("open instagram please and check if there are any new messages")
        assert target == "instagram"
        assert opened == ["https://www.instagram.com/direct/inbox/"], opened
    finally:
        da.open_instagram_direct_inbox = orig_open


def main() -> int:
    tests = [
        test_echo_guard_low_rms_and_chatter_filter,
        test_system_controls_brightness_bluetooth_settings_time_battery,
        test_pending_suggested_action_yes_executes_real_settings,
        test_weather_location_cleaning_and_explicit_browser,
        test_instagram_check_messages_routes_to_direct_inbox_and_rule,
    ]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("OVERHAUL_REGRESSIONS_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
