"""Live-log command routing regression tests (mocked side effects, no mic/network/GUI)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ai_assistant as ai


class _Proc:
    def __init__(self, returncode=0, stdout="SUCCESS", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def route(text: str):
    """Mirror assistant_main_loop wake detection -> core command -> handle_command."""
    if ai.detect_wake_word(text):
        core = ai.extract_core_command(text)
    else:
        core = text
    ai.handle_command(core)
    return core


def test_active_window_close_phrases():
    for phrase, expected_core in [
        ("insane closed the window", "closed the window"),
        ("insane close the current window", "close the current window"),
    ]:
        spoken.clear(); calls.clear()
        core = route(phrase)
        assert core == expected_core, (phrase, core)
        assert calls.get("close_active_window") == 1, (phrase, calls)
        assert calls.get("resolve_open") is None, calls
        assert spoken == ["Closing the current window."], (phrase, spoken)

    # Hinglish order variants are routed to active-window close as well.
    for phrase in ["ye window band karo", "band karo window", "current window band kar do"]:
        spoken.clear(); calls.clear()
        route(phrase)
        assert calls.get("close_active_window") == 1, (phrase, calls)
        assert spoken == ["Closing the current window."], (phrase, spoken)


def test_in_saying_close_instagram_window_routes_to_app_close():
    spoken.clear(); calls.clear()
    core = route("in saying, close instagram window")
    assert core == "close instagram window", core
    assert calls.get("close_active_window") is None, calls
    assert spoken and spoken[-1] == "Closed Instagram.", spoken


def test_can_you_open_instagram_for_me_strips_fillers():
    spoken.clear(); calls.clear()
    route("can you open instagram for me?")
    assert calls.get("resolve_open") == [{"canonical": "instagram", "prefer": "auto"}], calls
    assert spoken == ["Opening Instagram."], spoken


def test_thank_you_very_much_is_thanks_not_greeting():
    assert ai.is_greeting_command("thank you very much") is False
    assert ai.is_thanks_command("thank you very much") is True
    spoken.clear(); calls.clear()
    route("thank you very much")
    assert spoken in (["You're welcome!"], ["Anytime!"]), spoken


def test_good_morning_is_still_greeting():
    assert ai.is_greeting_command("good morning") is True
    spoken.clear(); calls.clear()
    route("good morning")
    assert spoken and any(w in spoken[0].lower() for w in ("morning", "afternoon", "evening", "night")), spoken


def test_shut_down_yourself_is_self_exit_not_greeting_or_os_shutdown():
    assert ai.is_greeting_command("shut down yourself") is False
    assert ai.is_self_shutdown_command("shut down yourself") is True
    assert ai.is_self_shutdown_command("shutdown now") is False
    assert ai.is_self_shutdown_command("shut down the system") is False
    spoken.clear(); calls.clear()
    core = route("insane, shut down yourself")
    assert core == "shut down yourself", core
    assert spoken == ["Shutting down Insane. See you soon."], spoken
    assert calls.get("cleanup") == 1, calls
    assert calls.get("exit_process") == 0, calls
    assert calls.get("os_shutdown") is None, calls


def test_hinglish_khud_ko_band_karo_is_self_exit():
    spoken.clear(); calls.clear()
    route("khud ko band karo")
    assert spoken == ["Shutting down Insane. See you soon."], spoken
    assert calls.get("exit_process") == 0, calls
    assert calls.get("os_shutdown") is None, calls


def test_translate_command_english_to_hindi():
    spoken.clear(); calls.clear()
    route("translate good morning to hindi")
    assert calls.get("translate") == {"text": "good morning", "target": "hindi"}, calls
    assert spoken == ["\u0938\u0941\u092a\u094d\u0930\u092d\u093e\u0924"], spoken


def test_translate_reference_command_uses_previous_utterance():
    req = ai.parse_translation_request("ise english mein bolo")
    assert req and req["reference"] is True and req["target"] == "english", req
    spoken.clear(); calls.clear()
    ai._translation_reference_source = "mujhe kal market jana hai"
    try:
        route("ise english mein bolo")
    finally:
        ai._translation_reference_source = ""
    assert calls.get("translate") == {"text": "mujhe kal market jana hai",
                                      "target": "english"}, calls
    assert spoken == ["I have to go to the market tomorrow."], spoken


spoken = []
calls = {}


def _patch():
    ai.speak = lambda text, mode="normal": spoken.append(text)
    ai.beep_working = lambda *a, **k: None
    ai._bridge_set_state = lambda *a, **k: None
    ai.private_mode = False
    ai._run_silent = lambda *a, **k: _Proc()

    def fake_close_active_window(dry_run=False):
        calls["close_active_window"] = calls.get("close_active_window", 0) + 1
        return {"ok": True, "kind": "wm_close", "title": "Instagram",
                "process": "chrome.exe", "class": "Chrome_WidgetWin_1"}

    def fake_resolve(canonical, prefer="auto"):
        calls.setdefault("resolve_open", []).append({"canonical": canonical, "prefer": prefer})
        return {"spoken": f"Opening {canonical.title()}.", "tier": 1, "kind": "app",
                "installed": True, "target": canonical}

    def fake_translate(text, target="english"):
        calls["translate"] = {"text": text, "target": target}
        if target == "hindi":
            return "\u0938\u0941\u092a\u094d\u0930\u092d\u093e\u0924"
        return "I have to go to the market tomorrow."

    ai.close_active_window = fake_close_active_window
    ai.resolve_and_open_app = fake_resolve
    ai.immediate_shutdown = lambda: calls.setdefault("os_shutdown", 1)
    ai.immediate_restart = lambda: calls.setdefault("os_restart", 1)
    ai._exit_process = lambda code=0: calls.__setitem__("exit_process", code)

    def cleanup():
        calls["cleanup"] = calls.get("cleanup", 0) + 1

    ai._cleanup_for_exit = cleanup
    ai._gemini_brain.translate = fake_translate


def test_instant_media_and_volume_routing():
    import intent_repair

    media_calls: list[tuple[str, bool]] = []
    vol_calls: list[int] = []
    cur_vol = [60]

    orig_media = ai.media_action
    orig_set_vol = ai.set_system_volume_raw
    orig_get_vol = ai.get_current_volume_percent
    ai.media_action = lambda action, prefer_video=False: media_calls.append((action, bool(prefer_video)))
    ai.set_system_volume_raw = lambda v: (cur_vol.__setitem__(0, int(v)), vol_calls.append(int(v)))
    ai.get_current_volume_percent = lambda: cur_vol[0]
    try:
        # Must NOT be rewritten by fast_repair_command
        for protected in ("change the music", "go to previous music", "change the video", "down the volume"):
            assert intent_repair.fast_repair_command(protected) is None, protected

        # Next / change music & video
        for phrase, exp_video in [
            ("change the music", False),
            ("agla gaana", False),
            ("change the video", True),
        ]:
            media_calls.clear(); spoken.clear()
            route(phrase)
            assert media_calls == [("next", exp_video)], (phrase, media_calls)

        # Previous music ("go to previous music" must NOT trigger switch_to_window)
        for phrase in ("go to previous music", "pichla gaana"):
            media_calls.clear(); spoken.clear()
            route(phrase)
            assert media_calls == [("previous", False)], (phrase, media_calls)

        # Volume down in EN & Hinglish ("down the volume", "awaz kam karo")
        for phrase in ("down the volume", "awaz kam karo"):
            vol_calls.clear(); cur_vol[0] = 60; spoken.clear()
            route(phrase)
            assert vol_calls == [50], (phrase, vol_calls)
            assert spoken, phrase
    finally:
        ai.media_action = orig_media
        ai.set_system_volume_raw = orig_set_vol
        ai.get_current_volume_percent = orig_get_vol


def test_spotify_open_no_vision() -> None:
    # Minimal patch: only what we need for Spotify routing
    spoken.clear(); calls.clear()
    ai.speak = lambda text, mode="normal": spoken.append(text)
    ai.beep_working = lambda *a, **k: None
    ai._bridge_set_state = lambda *a, **k: None
    ai.close_active_window = lambda dry_run=False: calls.setdefault("close_active_window", 0) + 1 or {"ok": True, "kind": "wm_close", "title": "X", "process": "", "class": ""}
    ai.resolve_and_open_app = lambda canonical, prefer="auto": calls.setdefault("resolve_open", []).append({"canonical": canonical, "prefer": prefer}) or {"spoken": f"Opening {canonical.title()}.", "tier": 1, "kind": "app", "installed": True, "target": canonical}
    ai.immediate_shutdown = lambda: None
    ai.immediate_restart = lambda: None
    ai._exit_process = lambda code=0: None
    ai._cleanup_for_exit = lambda: None
    # Monkey-patch execute_system_control to capture url/mode instead of opening browser
    import system_controls as sc
    orig_exe = sc.execute_system_control
    captured: dict = {}
    sc.execute_system_control = lambda parsed, lang=None: captured.update(
        {"ok": True, "url": sc.build_spotify_web_url(str(parsed.get("mode") or "open"), str(parsed.get("query") or "")), "mode": str(parsed.get("mode") or "open"), "query": str(parsed.get("query") or "")}
    ) or {"ok": True, "url": sc.build_spotify_web_url(str(parsed.get("mode") or "open"), str(parsed.get("query") or "")), "mode": str(parsed.get("mode") or "open"), "query": str(parsed.get("query") or "")}
    try:
        route("open spotify")
    finally:
        sc.execute_system_control = orig_exe
    # Should have opened the base Spotify Web URL (no Vision goal)
    assert len(calls.get("resolve_open", [])) == 0, calls
    assert "open.spotify.com" in captured.get("url", "") and "collection" not in captured.get("url", "") and "search" not in captured.get("url", ""), (captured.get("url", ""), captured)


def test_spotify_liked_songs() -> None:
    spoken.clear(); calls.clear()
    ai.speak = lambda text, mode="normal": spoken.append(text)
    ai.beep_working = lambda *a, **k: None
    ai._bridge_set_state = lambda *a, **k: None
    ai.close_active_window = lambda dry_run=False: {"ok": True, "kind": "wm_close", "title": "X", "process": "", "class": ""}
    ai.resolve_and_open_app = lambda canonical, prefer="auto": {"spoken": f"Opening {canonical.title()}.", "tier": 1, "kind": "app", "installed": True, "target": canonical}
    ai.immediate_shutdown = lambda: None
    ai.immediate_restart = lambda: None
    ai._exit_process = lambda code=0: None
    ai._cleanup_for_exit = lambda: None
    import system_controls as sc
    orig_exe = sc.execute_system_control
    captured: dict = {}
    sc.execute_system_control = lambda parsed, lang=None: captured.update(
        {"ok": True, "url": sc.build_spotify_web_url(str(parsed.get("mode") or "liked"), str(parsed.get("query") or "")), "mode": str(parsed.get("mode") or "liked"), "query": str(parsed.get("query") or "")}
    ) or {"ok": True, "url": sc.build_spotify_web_url(str(parsed.get("mode") or "liked"), str(parsed.get("query") or "")), "mode": str(parsed.get("mode") or "liked"), "query": str(parsed.get("query") or "")}
    try:
        route("open spotify and play my liked music")
    finally:
        sc.execute_system_control = orig_exe
    liked_urls = [u for u in [captured.get("url", "")] if "collection/tracks" in u]
    assert len(liked_urls) >= 1, (captured, "expected liked URL")


def test_spotify_search_and_play() -> None:
    spoken.clear(); calls.clear()
    ai.speak = lambda text, mode="normal": spoken.append(text)
    ai.beep_working = lambda *a, **k: None
    ai._bridge_set_state = lambda *a, **k: None
    ai.close_active_window = lambda dry_run=False: {"ok": True, "kind": "wm_close", "title": "X", "process": "", "class": ""}
    ai.resolve_and_open_app = lambda canonical, prefer="auto": {"spoken": f"Opening {canonical.title()}.", "tier": 1, "kind": "app", "installed": True, "target": canonical}
    ai.immediate_shutdown = lambda: None
    ai.immediate_restart = lambda: None
    ai._exit_process = lambda code=0: None
    ai._cleanup_for_exit = lambda: None
    import system_controls as sc
    orig_exe = sc.execute_system_control
    captured: dict = {}
    sc.execute_system_control = lambda parsed, lang=None: captured.update(
        {"ok": True, "url": sc.build_spotify_web_url(str(parsed.get("mode") or "search"), str(parsed.get("query") or "")), "mode": str(parsed.get("mode") or "search"), "query": str(parsed.get("query") or "")}
    ) or {"ok": True, "url": sc.build_spotify_web_url(str(parsed.get("mode") or "search"), str(parsed.get("query") or "")), "mode": str(parsed.get("mode") or "search"), "query": str(parsed.get("query") or "")}
    try:
        route("open spotify and play blinding lights")
    finally:
        sc.execute_system_control = orig_exe
    search_urls = [u for u in [captured.get("url", "")] if "search/" in u]
    assert len(search_urls) >= 1, (captured, "expected search URL")


def test_spotify_play_song_on_spotify() -> None:
    spoken.clear(); calls.clear()
    ai.speak = lambda text, mode="normal": spoken.append(text)
    ai.beep_working = lambda *a, **k: None
    ai._bridge_set_state = lambda *a, **k: None
    ai.close_active_window = lambda dry_run=False: {"ok": True, "kind": "wm_close", "title": "X", "process": "", "class": ""}
    ai.resolve_and_open_app = lambda canonical, prefer="auto": {"spoken": f"Opening {canonical.title()}.", "tier": 1, "kind": "app", "installed": True, "target": canonical}
    ai.immediate_shutdown = lambda: None
    ai.immediate_restart = lambda: None
    ai._exit_process = lambda code=0: None
    ai._cleanup_for_exit = lambda: None
    import system_controls as sc
    orig_exe = sc.execute_system_control
    captured: dict = {}
    sc.execute_system_control = lambda parsed, lang=None: captured.update(
        {"ok": True, "url": sc.build_spotify_web_url(str(parsed.get("mode") or "search"), str(parsed.get("query") or "")), "mode": str(parsed.get("mode") or "search"), "query": str(parsed.get("query") or "")}
    ) or {"ok": True, "url": sc.build_spotify_web_url(str(parsed.get("mode") or "search"), str(parsed.get("query") or "")), "mode": str(parsed.get("mode") or "search"), "query": str(parsed.get("query") or "")}
    try:
        route("play kesariya on spotify")
    finally:
        sc.execute_system_control = orig_exe
    search_urls = [u for u in [captured.get("url", "")] if "search/" in u]
    assert len(search_urls) >= 1, (captured, "expected search URL")


def main() -> int:
    _patch()
    tests = [
        test_active_window_close_phrases,
        test_in_saying_close_instagram_window_routes_to_app_close,
        test_can_you_open_instagram_for_me_strips_fillers,
        test_thank_you_very_much_is_thanks_not_greeting,
        test_good_morning_is_still_greeting,
        test_shut_down_yourself_is_self_exit_not_greeting_or_os_shutdown,
        test_hinglish_khud_ko_band_karo_is_self_exit,
        test_translate_command_english_to_hindi,
        test_translate_reference_command_uses_previous_utterance,
        test_instant_media_and_volume_routing,
        test_spotify_open_no_vision,
        test_spotify_liked_songs,
        test_spotify_search_and_play,
        test_spotify_play_song_on_spotify,
    ]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("COMMAND_ROUTING_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
