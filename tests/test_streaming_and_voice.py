"""Verification tests for live transcript preview, self-correction, unified Hindi voice,
dual-script speech, chunk prefetching, weather, narrated message checks, and log bug fixes.
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_live_transcript_single_line_and_termination() -> None:
    import ai_assistant as ai

    buf = io.StringIO()
    ai._live_line_active = False
    ai._live_line_width = 0

    ai.render_live_transcript("Insane open Word", stream=buf)
    ai.render_live_transcript("Insane open", stream=buf)  # shorter -> must pad with spaces
    ai.terminate_live_transcript(stream=buf)

    out = buf.getvalue()
    assert out.startswith("\r[LIVE] Insane open Word"), repr(out)
    assert "\r[LIVE] Insane open     " in out, repr(out)
    assert out.endswith("\n"), repr(out)
    assert ai._live_line_active is False

    # Exercise _capture_voiced_segment live preview dispatch & stale-partial termination
    import numpy as np
    import stt_engine as st

    class SlowStream:
        def __init__(self, **kwargs):
            self.cb = kwargs.get("callback")

        def __enter__(self):
            for _ in range(8):
                self.cb(np.full(640, 0.1, dtype=np.float32), 640, None, None)
                time.sleep(0.015)
            for _ in range(40):
                self.cb(np.zeros(640, dtype=np.float32), 640, None, None)
            return self

        def __exit__(self, *a):
            return False

    st.reset_echo_lock()
    orig_sd = ai.sd
    orig_int = os.environ.get("LIVE_TRANSCRIPT_INTERVAL")
    orig_mode = os.environ.get("LIVE_TRANSCRIPT_MODE")
    os.environ["LIVE_TRANSCRIPT_MODE"] = "gemini_chunked"
    os.environ["LIVE_TRANSCRIPT_INTERVAL"] = "0.4"
    partials_called: list[int] = []

    def fake_preview(audio, sr):
        partials_called.append(int(audio.size))
        time.sleep(0.15)  # slower than capture end -> must be discarded cleanly
        return "Insane open"

    ai.sd = SimpleNamespace(InputStream=SlowStream)
    try:
        seg = ai._capture_voiced_segment(
            timeout=2.0,
            pause_seconds=1.55,
            max_utterance_seconds=5.0,
            mic_idx=None,
            log_listening=False,
            live_preview_fn=fake_preview,
        )
        assert seg is not None and seg.size > 0
        time.sleep(0.2)
        assert ai._live_line_active is False
    finally:
        ai.sd = orig_sd
        st.reset_echo_lock()
        if orig_int is None:
            os.environ.pop("LIVE_TRANSCRIPT_INTERVAL", None)
        else:
            os.environ["LIVE_TRANSCRIPT_INTERVAL"] = orig_int
        if orig_mode is None:
            os.environ.pop("LIVE_TRANSCRIPT_MODE", None)
        else:
            os.environ["LIVE_TRANSCRIPT_MODE"] = orig_mode


def test_spoken_self_correction_inline_and_followup() -> None:
    import ai_assistant as ai
    import intent_repair as ir

    c1, o1, n1 = ir.apply_self_correction("open Word, sorry Chrome")
    assert c1 == "open Chrome" and o1 == "Word" and n1 == "Chrome", (c1, o1, n1)

    c2, o2, n2 = ir.apply_self_correction("Word nahi, WhatsApp kholo")
    assert c2 == "WhatsApp kholo" and o2 == "Word" and "WhatsApp" in (n2 or ""), (c2, o2, n2)

    c3, o3, n3 = ir.apply_self_correction("change Word to Chrome", recent_turns=[{"user": "open Word", "assistant": ""}])
    assert c3 == "open Chrome" and o3 == "Word" and n3 == "Chrome", (c3, o3, n3)

    c4, o4, n4 = ir.apply_self_correction("nahi nahi Instagram", recent_turns=[{"user": "open Word", "assistant": ""}])
    assert c4 == "open Instagram" and n4 == "Instagram", (c4, o4, n4)

    # End-to-end handle_command routing
    opened: list[str] = []
    spoken: list[str] = []
    orig_speak = ai.speak
    orig_resolve = ai.resolve_and_open_app
    orig_beep = ai.beep_working
    orig_bridge = ai._bridge_set_state
    ai.speak = lambda text, mode="normal", tts_text=None: spoken.append(text)
    ai.beep_working = lambda *a, **k: None
    ai._bridge_set_state = lambda *a, **k: None
    ai.resolve_and_open_app = lambda canonical, prefer="auto": opened.append(canonical) or {
        "display_name": canonical.title(), "tier": 1, "kind": "exe", "installed": True, "target": canonical
    }
    try:
        ai.handle_command("open Word, sorry Chrome", detected_lang="en")
        ai.handle_command("Word nahi, WhatsApp kholo", detected_lang="hinglish")
        assert opened == ["chrome", "whatsapp"], opened
    finally:
        ai.speak = orig_speak
        ai.resolve_and_open_app = orig_resolve
        ai.beep_working = orig_beep
        ai._bridge_set_state = orig_bridge


def test_compound_status_and_battery_routes_to_briefing() -> None:
    import ai_assistant as ai
    import command_handlers as ch
    import ecosystem_sync as es
    import intent_repair as ir

    fix = ir.fast_repair_command("Aaj ka status aur battery health batao toh?")
    assert fix and fix["intent"] == "daily_briefing" and fix["repaired_text"] == "daily briefing", fix

    spoken: list[tuple[str, str | None]] = []
    orig_speak = ai.speak
    orig_bridge = ai._bridge_set_state
    orig_brief = es.build_daily_briefing_dual
    ai.speak = lambda text, mode="normal", tts_text=None: spoken.append((text, tts_text))
    ai._bridge_set_state = lambda *a, **k: None
    es.build_daily_briefing_dual = lambda **k: (
        "Aaj status sab badhiya hai aur battery 99 percent pe hai.",
        "आज स्टेटस सब बढ़िया है और बैटरी 99 परसेंट पर है।",
    )
    try:
        ai.handle_command("Aaj ka status aur battery health batao toh?", detected_lang="hinglish")
        assert len(spoken) == 1 and "99 percent" in spoken[0][0] and "बैटरी" in (spoken[0][1] or ""), spoken
    finally:
        ai.speak = orig_speak
        ai._bridge_set_state = orig_bridge
        es.build_daily_briefing_dual = orig_brief


def test_single_voice_lock_dual_script_and_prefetch_chunking() -> None:
    import tts_engine as te

    orig_lock = os.environ.get("TTS_LOCK_SINGLE_VOICE")
    os.environ["TTS_LOCK_SINGLE_VOICE"] = "true"
    try:
        assert te.select_voice("Hello Ariyan, everything is ready.", lang="en") == "hi-IN-SwaraNeural"
        assert te.select_voice("Sab badhiya hai.", lang="hinglish") == "hi-IN-SwaraNeural"
    finally:
        if orig_lock is None:
            os.environ.pop("TTS_LOCK_SINGLE_VOICE", None)
        else:
            os.environ["TTS_LOCK_SINGLE_VOICE"] = orig_lock

    disp, speech = te.prepare_speech_text("Battery 99 percent pe hai.", tts_text=None, lang="hinglish")
    assert disp == "Battery 99 percent pe hai."
    assert "बैटरी" in speech and "परसेंट" in speech, speech

    # Long 300-char news summary: splits into <=135 char chunks, prefetches N+1, zero SAPI fallback
    long_news = (
        "आज की बड़ी खबरें। भारत में नए एआई मिशन की शुरुआत हुई है, जिससे तकनीकी विकास को गति मिलेगी। "
        "असम में नए टेक हब के विस्तार की घोषणा की गई है, जो युवाओं के लिए नए अवसर लाएगा। "
        "मौसम विभाग के अनुसार आज शाम को हल्की बारिश होने की संभावना है।"
    )
    chunks = te.split_tts_chunks(long_news, max_chars=135)
    assert len(chunks) >= 2 and all(len(c) <= 135 for c in chunks), chunks

    synthesized: list[str] = []
    played: list[str] = []
    te.reset_edge_cooldown()
    orig_synth = te._synthesize_edge_to_file
    orig_play = te._play_mp3_winmm

    def fake_synth(text, voice, rate, out_path, timeout):
        synthesized.append(text)
        Path(out_path).write_bytes(b"ID3FAKE")

    def fake_play(mp3_path):
        assert os.path.exists(mp3_path)
        played.append(mp3_path)

    te._synthesize_edge_to_file = fake_synth
    te._play_mp3_winmm = fake_play
    try:
        res = te.speak_chunks("Aaj ki badi khabrein.", lang="hinglish", tts_text=long_news)
        assert res["tier"] == "edge" and res["voice"] == "hi-IN-SwaraNeural", res
        assert len(synthesized) == len(chunks) and len(played) == len(chunks)
        assert all(not os.path.exists(p) for p in played)
    finally:
        te._synthesize_edge_to_file = orig_synth
        te._play_mp3_winmm = orig_play
        te.reset_edge_cooldown()


def test_note_title_word_boundary_trimming() -> None:
    import ecosystem_sync as es

    trimmed = es._trim_words("Practise questions For mathematics examination First quest", max_len=48)
    assert not trimmed.endswith("F.") and not trimmed.endswith(" F"), trimmed
    assert trimmed == "Practise questions For mathematics examination", trimmed


def test_weather_and_narrated_message_checks() -> None:
    import ai_assistant as ai
    import command_handlers as ch
    import notifier_triage as nt
    import web_intel as wi

    # 1. Weather parsing + Devanagari speech
    w_intent = wi.parse_web_intent("aaj ka mausam kaisa hai")
    assert w_intent and w_intent["kind"] == "weather", w_intent

    mock_wttr = {
        "nearest_area": [{"areaName": [{"value": "Goalpara"}]}],
        "current_condition": [{"temp_C": "22", "FeelsLikeC": "23", "humidity": "72", "weatherDesc": [{"value": "Partly cloudy"}]}],
        "weather": [{"hourly": [{"chanceofrain": "40"}]}],
    }
    w_res = wi.answer_weather(lang="hinglish", fetcher=lambda *a, **k: mock_wttr)
    assert w_res["ok"] is True and "Goalpara" in w_res["speech"] and "22" in w_res["speech"], w_res
    assert "डिग्री" in w_res["tts_text"] and "बारिश" in w_res["tts_text"], w_res

    # 2. Narrated multi-app message check with temporary wpndatabase.db
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "wpndatabase.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE NotificationHandler (RecordId INTEGER PRIMARY KEY, PrimaryId TEXT)")
        conn.execute("CREATE TABLE Notification (Id INTEGER PRIMARY KEY, HandlerId INTEGER, Type TEXT, Payload BLOB, ArrivalTime INTEGER)")
        conn.execute("INSERT INTO NotificationHandler VALUES (1, 'WhatsApp!App')")
        conn.execute("INSERT INTO NotificationHandler VALUES (2, 'Chrome!App')")
        now_ft = int((time.time() + 11644473600) * 10_000_000)
        conn.execute(
            "INSERT INTO Notification VALUES (10, 1, 'toast', ?, ?)",
            (b"<toast><visual><binding><text>Rohan</text><text>Class 5 baje hai</text></binding></visual></toast>", now_ft),
        )
        conn.execute(
            "INSERT INTO Notification VALUES (11, 2, 'toast', ?, ?)",
            (b"<toast><visual><binding><text>GitHub</text><text>CI build passed</text></binding></visual></toast>", now_ft),
        )
        conn.commit()
        conn.close()

        spoken_steps: list[tuple[str, str | None]] = []
        orig_speak = ai.speak
        orig_bridge = ai._bridge_set_state
        ai.speak = lambda text, mode="normal", tts_text=None: spoken_steps.append((text, tts_text))
        ai._bridge_set_state = lambda *a, **k: None
        try:
            handled = ch.handle_narrated_message_check(
                "check my messages",
                detected_lang="hinglish",
                listener=None,
                db_path=db,
            )
            assert handled is True
            # System-First flow: ONE complete summary listing BOTH distinct unread items
            assert len(spoken_steps) == 1, spoken_steps
            joined = spoken_steps[0][0]
            assert "2 naye updates" in joined, joined
            assert "Rohan" in joined and "GitHub" in joined, joined
        finally:
            ai.speak = orig_speak
            ai._bridge_set_state = orig_bridge


def main() -> int:
    tests = [
        test_live_transcript_single_line_and_termination,
        test_spoken_self_correction_inline_and_followup,
        test_compound_status_and_battery_routes_to_briefing,
        test_single_voice_lock_dual_script_and_prefetch_chunking,
        test_note_title_word_boundary_trimming,
        test_weather_and_narrated_message_checks,
    ]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("STREAMING_AND_VOICE_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
