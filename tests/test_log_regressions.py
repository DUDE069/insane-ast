"""Regression tests for live-log bugfixes (intent hijacking, active window close,
notification routing, 503 retries/sanitization, news topic/India disambiguation,
echo-lock silence, Whisper repetition filter, and monotonic turn_id partials).
"""
from __future__ import annotations

import io
import os
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_close_battery_health_checker_and_active_window_phrases() -> None:
    import ai_assistant as ai
    import intent_repair

    # Must NOT hijack lifecycle close commands to battery_health
    assert intent_repair.fast_repair_command("close the battery health checker window") is None
    assert intent_repair.fast_repair_command("battery health checker ko close karo") is None

    # Active-window close phrases + dummy target guard
    assert ai.is_active_window_close_command("Isko close karo.") is True
    assert ai.is_active_window_close_command("Karan window ko close karo.") is True
    assert ai.is_active_window_close_command("close this") is True
    assert ai.is_active_window_close_command("isko band karo") is True
    assert ai.is_active_window_close_command("close the battery health checker window") is False

    # Complete utterances must NOT trigger continuation wait
    assert intent_repair.needs_continuation("Isko close karo.") is False
    assert intent_repair.needs_continuation("Isme tech related kya hai?") is False
    assert intent_repair.needs_continuation("WhatsApp open karo.") is False
    assert intent_repair.needs_continuation("open...") is True

    calls: list[tuple[str, str]] = []
    orig_close_app = ai.smart_close_app
    orig_close_win = ai._handle_close_active_window
    orig_speak = ai.speak
    ai.speak = lambda text, **kw: calls.append(("speak", str(text)))
    ai.smart_close_app = lambda target: calls.append(("close_app", str(target)))
    ai._handle_close_active_window = lambda: calls.append(("close_active_window", ""))
    try:
        ai.handle_command("close the battery health checker window", detected_lang="en")
        ai.handle_command("Battery health checker ko close karo", detected_lang="hinglish")
        ai.handle_command("Isko close karo.", detected_lang="hinglish")
        ai.handle_command("Karan window ko close karo.", detected_lang="hinglish")
    finally:
        ai.smart_close_app = orig_close_app
        ai._handle_close_active_window = orig_close_win
        ai.speak = orig_speak

    assert ("close_app", "the battery health checker window") in calls, calls
    assert ("close_app", "battery health checker") in calls, calls
    assert calls.count(("close_active_window", "")) == 2, calls

    # Direct smart_close_app("this") must hit _handle_close_active_window(), not APP_REGISTRY lookup
    orig_close_win2 = ai._handle_close_active_window
    orig_speak2 = ai.speak
    win_hits = []
    spoken = []
    ai._handle_close_active_window = lambda: win_hits.append(True)
    ai.speak = lambda text, **kw: spoken.append(str(text))
    try:
        orig_close_app("this")
        orig_close_app("karan window")
    finally:
        ai._handle_close_active_window = orig_close_win2
        ai.speak = orig_speak2

    assert len(win_hits) == 2
    assert spoken == []


def test_generic_notification_checks_route_before_desktop_engine() -> None:
    import ai_assistant as ai
    import command_handlers as ch
    import desktop_automation.engine as da_engine

    vision_called = []
    orig_vision = da_engine.run_vision_task
    orig_speak = ai.speak
    orig_bridge = ai._bridge_set_state
    orig_collect = None

    import notifier_triage as nt
    orig_collect = nt.collect_app_notifications
    nt.collect_app_notifications = lambda **kw: {
        "whatsapp": [{"sender": "Rahul", "body": "Hi bro", "is_recent": True}],
        "instagram": [],
        "other": [],
    }
    da_engine.run_vision_task = lambda **kw: vision_called.append(kw) or {"ok": False}
    spoken: list[str] = []
    ai.speak = lambda text, **kw: spoken.append(str(text))
    ai._bridge_set_state = lambda *a, **kw: None
    try:
        for phrase in (
            "check if there's anything new in the notifications.",
            "naya notification mein kuch aaya hai",
            "any new notification",
        ):
            spoken.clear()
            ai.handle_command(phrase, detected_lang="hinglish")
            assert any("Rahul" in s or "WhatsApp" in s for s in spoken), (phrase, spoken)
        assert vision_called == []
    finally:
        da_engine.run_vision_task = orig_vision
        ai.speak = orig_speak
        ai._bridge_set_state = orig_bridge
        nt.collect_app_notifications = orig_collect
        ch._assistant_mod = None


def test_503_retries_and_clean_spoken_error_sanitization() -> None:
    import desktop_automation.engine as da_engine
    import llm_brain

    attempts = {"vision": 0, "llm": 0}
    orig_sleep_da = da_engine.time.sleep
    orig_sleep_llm = llm_brain.time.sleep
    da_engine.time.sleep = lambda s: None
    llm_brain.time.sleep = lambda s: None

    def failing_planner(*a, **kw):
        attempts["vision"] += 1
        raise RuntimeError("{'error': {'code': 503, 'message': 'This model is currently experiencing high demand.', 'status': 'UNAVAILABLE'}}")

    try:
        res = da_engine.run_vision_task(
            goal="check WhatsApp",
            lang="hinglish",
            plan_fn=failing_planner,
            screen_capture_fn=lambda: None,
            ui_reader_fn=lambda: [],
            app_launch=False,
        )
        assert attempts["vision"] == 3, attempts  # initial + 2 retries
        assert res["ok"] is False
        speech = res["speech"]
        assert "{" not in speech
        assert "error" not in speech.lower()
        assert "unavailable" not in speech.lower()
        assert "503" not in speech

        class FakeModels:
            def generate_content(self, **kwargs):
                attempts["llm"] += 1
                raise RuntimeError("503 UNAVAILABLE overloaded")

        brain = llm_brain.LLMBrain.__new__(llm_brain.LLMBrain)
        brain.api_key = "fake"
        brain.token_format = "AIza"
        brain.model = "gemini-3.5-flash-lite"
        brain._auth_rejected = False
        brain._auth_warned = True
        brain.available = True
        brain.last_speech_text = None
        brain._client = SimpleNamespace(models=FakeModels())

        out = brain.chat("hello", lang="en")
        assert out is None
        assert attempts["llm"] == 3  # initial + 2 retries
    finally:
        da_engine.time.sleep = orig_sleep_da
        llm_brain.time.sleep = orig_sleep_llm


def test_news_topic_preservation_india_disambiguation_and_followup() -> None:
    import web_intel as wi

    parsed = wi.parse_web_intent("Kuch tech related news batao northeast ke upar")
    assert parsed is not None
    assert parsed["kind"] == "news"
    assert parsed["query"] == "Northeast India technology", parsed
    assert parsed["filter_topic"] == "technology", parsed

    # Zero matching tech headlines -> honest statement, never read US storms
    us_weather = [
        {"title": "Bomb cyclone hits Northeast US cities - Weather Channel", "source": "Weather"},
        {"title": "Assam floods impact highways - Local Daily", "source": "Local"},
    ]
    res = wi.answer_news(
        topic=parsed["query"],
        filter_topic=parsed["filter_topic"],
        lang="hinglish",
        gemini_brain=SimpleNamespace(available=False, _auth_rejected=True),
        rss_fetcher=lambda **kw: us_weather,
    )
    assert res["ok"] is True
    assert res["headlines"] == []
    assert "bomb cyclone" not in res["speech"].lower()
    assert "nahi" in res["speech"].lower()

    # Follow-up against stored headlines ("Isme tech related kya hai?")
    parsed_fu = wi.parse_web_intent("Isme tech related kya hai?")
    assert parsed_fu is not None and parsed_fu["kind"] == "news_followup"
    res_fu = wi.answer_news_followup("Isme tech related kya hai?", lang="hinglish", filter_topic="technology")
    assert res_fu["ok"] is True
    assert "nahi" in res_fu["speech"].lower()


def test_echo_lock_discard_is_silent() -> None:
    import ai_assistant as ai
    import stt_engine as st

    spoken: list[str] = []
    orig_speak = ai.speak
    orig_listen = ai.listen_once
    orig_beep = ai.beep_working
    ai.speak = lambda text, **kw: spoken.append(str(text))
    ai.beep_working = lambda *a, **kw: None
    ai._last_listen_discarded_by_echo = True
    ai.listen_once = lambda timeout=10: ""
    try:
        out = ai.listen_for_command()
        assert out == ""
        assert not any("did not catch" in s.lower() for s in spoken), spoken
    finally:
        ai.speak = orig_speak
        ai.listen_once = orig_listen
        ai.beep_working = orig_beep
        ai._last_listen_discarded_by_echo = False
        st.reset_echo_lock()


def test_whisper_repetition_loop_filtered() -> None:
    import numpy as np
    import stt_engine as st

    assert st.is_hallucinated_transcript("I am notification, I am here, I am here, I am") is True
    assert st.is_hallucinated_transcript("Thank you for watching!") is True
    assert st.is_hallucinated_transcript("open chrome please") is False

    class FakeSeg:
        def __init__(self, text):
            self.text = text

    class FakeWhisperModel:
        def transcribe(self, *a, **kw):
            return [FakeSeg("I am here, I am here, I am here, I am")], SimpleNamespace(language="en")

    orig_loader = st.load_whisper_model
    st.load_whisper_model = lambda *a, **kw: FakeWhisperModel()
    try:
        audio = np.full(16000, 0.05, dtype=np.float32)
        res = st.transcribe_with_whisper(audio, 16000)
        assert res["raw_text"] == ""
        assert res["filtered_hallucination"] is True
    finally:
        st.load_whisper_model = orig_loader


def test_monotonic_turn_id_drops_stale_live_partial() -> None:
    import ai_assistant as ai

    buf = io.StringIO()
    ai._live_line_active = False
    ai._live_line_width = 0

    t1 = ai._next_listen_turn_id()
    t2 = ai._next_listen_turn_id()
    assert t2 > t1

    # Stale partial from turn 1 must be dropped once turn 2 is active
    ai.render_live_transcript("Insane, WhatsApp open karo.", stream=buf, turn_id=t1)
    assert buf.getvalue() == ""

    ai.render_live_transcript("Battery health kaisi hai", stream=buf, turn_id=t2)
    assert "Battery health kaisi hai" in buf.getvalue()
    ai.terminate_live_transcript(stream=buf)


def main() -> int:
    tests = [
        test_close_battery_health_checker_and_active_window_phrases,
        test_generic_notification_checks_route_before_desktop_engine,
        test_503_retries_and_clean_spoken_error_sanitization,
        test_news_topic_preservation_india_disambiguation_and_followup,
        test_echo_lock_discard_is_silent,
        test_whisper_repetition_loop_filtered,
        test_monotonic_turn_id_drops_stale_live_partial,
    ]
    for fn in tests:
        fn()
        print(f"PASS {fn.__name__}")
    print("LOG_REGRESSIONS_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
