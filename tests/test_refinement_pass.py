"""Comprehensive tests for Phases 1-4:
- Pause-tolerant VAD & dangling-sentence continuation stitching
- Clipped / missing-word local + contextual Gemini intent repair
- web_intel.py (meanings, Google News RSS, search readback, browser-only-when-requested)
- ecosystem_sync.py (INSANE-NOTES, INSANE-BTY-CHECKER formulas, unified daily briefing)
- tts_engine.py (neural voice selection, markdown cleaning, SAPI5 fallback, echo lock)
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_continuation_detection_and_stitching() -> None:
    import ai_assistant as ai
    import intent_repair as ir
    import stt_engine as st

    assert ir.needs_continuation("open") is True
    assert ir.needs_continuation("search for") is True
    assert ir.needs_continuation("whatsapp aur") is True
    assert ir.needs_continuation("google pe") is True
    assert ir.needs_continuation("iska matlab") is True
    assert ir.needs_continuation("open chrome") is False
    assert ir.needs_continuation("time batao") is False
    assert ir.needs_continuation("aaj ki taaza khabar sunao") is False
    assert ir.needs_continuation("battery health batao") is False

    assert ir.stitch_utterances("open", "whatsapp") == "open whatsapp"
    assert ir.stitch_utterances("open", "open whatsapp") == "open whatsapp"
    assert ir.stitch_utterances("search for", "quantum physics") == "search for quantum physics"

    # End-to-end listen_once() two-chunk continuation stitching
    class TwoTurnFakeInputStream:
        call_idx = 0

        def __init__(self, **kwargs):
            self.cb = kwargs.get("callback")

        def __enter__(self):
            TwoTurnFakeInputStream.call_idx += 1
            for _ in range(5):
                self.cb(np.full(640, 0.12, dtype=np.float32), 640, None, None)
            for _ in range(42):
                self.cb(np.zeros(640, dtype=np.float32), 640, None, None)
            return self

        def __exit__(self, *a):
            return False

    st.reset_echo_lock()
    orig_sd = ai.sd
    orig_drain = st.drain_input_buffer
    orig_transcribe = st.transcribe_audio
    TwoTurnFakeInputStream.call_idx = 0
    stt_calls = {"n": 0}

    def fake_transcribe(audio, sr, **kwargs):
        stt_calls["n"] += 1
        if stt_calls["n"] == 1:
            return {"raw_text": "open", "english_text": "open", "language": "en", "provider": "gemini", "fallback": False}
        return {"raw_text": "whatsapp", "english_text": "whatsapp", "language": "en", "provider": "gemini", "fallback": False}

    ai.sd = SimpleNamespace(InputStream=TwoTurnFakeInputStream)
    st.drain_input_buffer = lambda *a, **k: True
    st.transcribe_audio = fake_transcribe
    orig_wake = ai.wake_word_required
    ai.wake_word_required = False  # continuation stitching is not wake-gated here
    try:
        out = ai.listen_once(timeout=4, allow_continuation=True)
    finally:
        ai.wake_word_required = orig_wake
        ai.sd = orig_sd
        st.drain_input_buffer = orig_drain
        st.transcribe_audio = orig_transcribe
        st.reset_echo_lock()

    assert stt_calls["n"] == 2, stt_calls
    assert out == "open whatsapp", out


def test_clipped_intent_repair_local_and_gemini() -> None:
    import ai_assistant as ai
    import intent_repair as ir

    assert ir.fast_repair_command("open what")["repaired_text"] == "open whatsapp"
    assert ir.fast_repair_command("what open")["repaired_text"] == "open whatsapp"
    assert ir.fast_repair_command("open insta")["repaired_text"] == "open instagram"
    assert ir.fast_repair_command("open brav")["repaired_text"] == "open brave"
    assert ir.fast_repair_command("battery hel")["intent"] == "battery_health"
    assert ir.fast_repair_command("bty")["intent"] == "battery_health"
    assert ir.fast_repair_command("khabar")["intent"] == "web_news"
    assert ir.fast_repair_command("notes")["intent"] == "notes_read"

    # Reference resolution from recent turns
    turns = [{"user": "photosynthesis", "assistant": ""}]
    m_fix = ir.fast_repair_command("iska matlab", recent_turns=turns)
    assert m_fix and "photosynthesis" in m_fix["repaired_text"], m_fix

    # Parse Gemini repair JSON & confidence gating
    high = ir.parse_repair_json(
        '{"repaired_text":"open spotify","intent":"open_app","confidence":0.89,"args":{"app":"spotify"},"clarify_speech":""}',
        lang="en",
    )
    assert high and high["confidence"] == 0.89 and high["repaired_text"] == "open spotify"

    low = ir.parse_repair_json(
        '{"repaired_text":"","intent":"unknown","confidence":0.41,"args":{},"clarify_speech":"Kya aap Spotify kholne ko keh rahe ho?"}',
        lang="hinglish",
    )
    assert low and low["confidence"] < 0.72 and "Spotify" in low["clarify_speech"]

    # End-to-end handle_command routing: high confidence executes, low confidence speaks clarify_speech
    spoken: list[str] = []
    opened: list[str] = []
    orig_speak = ai.speak
    orig_resolve = ai.resolve_and_open_app
    orig_beep = ai.beep_working
    orig_bridge = ai._bridge_set_state
    orig_repair = ir.repair_with_gemini

    ai.speak = lambda text, mode="normal": spoken.append(text)
    ai.beep_working = lambda *a, **k: None
    ai._bridge_set_state = lambda *a, **k: None
    ai.resolve_and_open_app = lambda canonical, prefer="auto": opened.append(canonical) or {
        "display_name": canonical.title(), "tier": 1, "kind": "exe", "installed": True, "target": canonical
    }
    try:
        # Local fuzzy repair -> opens whatsapp directly
        opened.clear(); spoken.clear()
        ai.handle_command("open what", detected_lang="en")
        assert opened == ["whatsapp"], (opened, spoken)

        # Gemini repair >= 0.72 -> executes repaired command
        opened.clear(); spoken.clear()
        ir.repair_with_gemini = lambda *a, **k: {
            "repaired_text": "open discord", "intent": "open_app", "confidence": 0.85, "args": {}, "clarify_speech": ""
        }
        ai.handle_command("woh purple wala chat", detected_lang="hinglish")
        assert opened == ["discord"], (opened, spoken)

        # Gemini repair < 0.72 -> speaks natural clarify_speech (NOT robotic fallback)
        opened.clear(); spoken.clear()
        ir.repair_with_gemini = lambda *a, **k: {
            "repaired_text": "", "intent": "unknown", "confidence": 0.35, "args": {},
            "clarify_speech": "Thoda clear nahi hua boss, kaunsa app kholna hai?"
        }
        ai.handle_command("woh wala kuch", detected_lang="hinglish")
        assert opened == []
        assert spoken == ["Thoda clear nahi hua boss, kaunsa app kholna hai?"], spoken
    finally:
        ai.speak = orig_speak
        ai.resolve_and_open_app = orig_resolve
        ai.beep_working = orig_beep
        ai._bridge_set_state = orig_bridge
        ir.repair_with_gemini = orig_repair


def test_web_intel_meaning_news_and_search() -> None:
    import ai_assistant as ai
    import web_intel as wi

    # Intent parsing
    p_m = wi.parse_web_intent("ephemeral ka matlab kya hota hai")
    assert p_m and p_m["kind"] == "meaning" and p_m["query"] == "ephemeral", p_m

    p_ref = wi.parse_web_intent("iska kya matlab hota hai")
    assert p_ref and p_ref["kind"] == "meaning" and p_ref["is_reference"] is True, p_ref

    p_news = wi.parse_web_intent("aaj kya koi naya khabar hai")
    assert p_news and p_news["kind"] == "news", p_news

    p_tech = wi.parse_web_intent("tech news batao")
    assert p_tech and p_tech["kind"] == "news" and p_tech["query"] == "tech", p_tech

    p_search = wi.parse_web_intent("quantum computing ke baare mein batao")
    assert p_search and p_search["kind"] == "search" and p_search["browser"] is None, p_search

    p_search_br = wi.parse_web_intent("search python asyncio in brave")
    assert p_search_br and p_search_br["kind"] == "search" and p_search_br["browser"] == "brave", p_search_br

    # RSS parser
    sample_rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Google News</title>
      <item><title>India launches new AI mission - The Hindu</title><pubDate>Tue, 29 Dec 2026 08:00:00 GMT</pubDate><source>The Hindu</source></item>
      <item><title>Assam tech hub expands - Assam Tribune</title><pubDate>Tue, 29 Dec 2026 07:00:00 GMT</pubDate><source>Assam Tribune</source></item>
      <item><title>Open source models hit new milestone - TechCrunch</title><pubDate>Tue, 29 Dec 2026 06:00:00 GMT</pubDate><source>TechCrunch</source></item>
    </channel></rss>"""
    items = wi.parse_google_news_rss(sample_rss)
    assert len(items) == 3 and items[0]["source"] == "The Hindu", items

    # News briefing (offline never fabricates; online summarizes top 3)
    statuses: list[str] = []
    res_off = wi.answer_news(lang="hinglish", notch_cb=statuses.append, rss_fetcher=lambda **k: [])
    assert res_off["ok"] is False and "offline" in res_off["speech"].lower()
    assert statuses == ["News"]

    res_on = wi.answer_news(lang="en", notch_cb=statuses.append, rss_fetcher=lambda **k: items)
    assert res_on["ok"] is True and len(res_on["headlines"]) == 3

    # Meaning with reference & mocked gatherer
    orig_gather = wi._gather_web_snippets
    orig_synth = wi._synthesize_with_gemini
    wi._gather_web_snippets = lambda q, timeout=4.0: "Serendipity means finding good things by chance."
    wi._synthesize_with_gemini = lambda prompt, **k: "Serendipity ka matlab hota hai achanak koi acchi cheez mil jana, jaise purani book mein favourite note milna."
    try:
        m_res = wi.answer_meaning("iska", lang="hinglish", recent_turns=[{"user": "serendipity", "assistant": ""}])
        assert m_res["ok"] is True and m_res["query"] == "serendipity" and "Serendipity" in m_res["speech"]
    finally:
        wi._gather_web_snippets = orig_gather
        wi._synthesize_with_gemini = orig_synth

    # Browser-only-when-requested rule in handle_command
    browser_calls: list[tuple[str, str]] = []
    spoken: list[str] = []
    orig_sib = ai.search_in_browser
    orig_speak = ai.speak
    orig_bridge = ai._bridge_set_state
    orig_ans_search = wi.answer_search
    ai.search_in_browser = lambda q, b="chrome": browser_calls.append((q, b))
    ai.speak = lambda text, mode="normal": spoken.append(text)
    ai._bridge_set_state = lambda *a, **k: None
    wi.answer_search = lambda q, **k: {"ok": True, "speech": f"Spoken summary for {q}.", "query": q, "snippet": ""}
    try:
        ai.handle_command("search python decorators", detected_lang="en")
        assert browser_calls == [], f"Should NOT launch browser unless requested: {browser_calls}"
        assert spoken == ["Spoken summary for python decorators."], spoken

        spoken.clear()
        ai.handle_command("search python decorators in brave", detected_lang="en")
        assert browser_calls == [("python decorators", "brave")], browser_calls
    finally:
        ai.search_in_browser = orig_sib
        ai.speak = orig_speak
        ai._bridge_set_state = orig_bridge
        wi.answer_search = orig_ans_search


def test_ecosystem_sync_notes_battery_and_briefing() -> None:
    import ecosystem_sync as es

    # 1. INSANE-NOTES JSON + SQLite reader + lock-safe writer
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        json_path = tmp_dir / "notes_backup.json"
        sample_backup = {
            "notebooks": [{"id": "nb_default", "name": "First Notebook"}],
            "tags": [],
            "notes": [
                {
                    "id": "note_1",
                    "notebook_id": "nb_default",
                    "title": "Today Tasks",
                    "content_markdown": "- [ ] Finish insane-ast tests\n- [x] Old done task\n- [ ] Review battery sync",
                    "tags": ["tasks"],
                    "is_pinned": 1,
                    "is_favorite": 0,
                    "is_archived": 0,
                    "is_deleted": 0,
                    "version": 1,
                    "created_at": 1700000000000,
                    "updated_at": 1700000005000,
                },
                {
                    "id": "note_del",
                    "notebook_id": "nb_default",
                    "title": "Deleted Note",
                    "content_markdown": "- [ ] Should not show",
                    "tags": [],
                    "is_pinned": 0,
                    "is_favorite": 0,
                    "is_archived": 0,
                    "is_deleted": 1,
                    "version": 1,
                    "created_at": 1700000000000,
                    "updated_at": 1700000006000,
                },
            ],
            "attachments": [],
            "revisions": [],
            "syncMeta": {"last_usn": 1},
        }
        json_path.write_text(json.dumps(sample_backup), encoding="utf-8")

        snap = es.read_notes_snapshot(backup_path=json_path, db_path=tmp_dir / "missing.db")
        assert snap["available"] is True and snap["total_active"] == 1
        assert len(snap["pending_tasks"]) == 2
        reply_hi = es.format_notes_reply(snap, lang="hinglish", tasks_focus=True)
        assert "Finish insane-ast tests" in reply_hi, reply_hi

        # Running app -> lock-safe refusal & focus signal (no JSON overwrite)
        res_running = es.add_quick_note(
            "Buy coffee",
            backup_path=json_path,
            is_app_running_fn=lambda: True,
        )
        assert res_running["ok"] is False and res_running["reason"] == "app_running"

        # Closed app -> atomic write succeeds
        res_closed = es.add_quick_note(
            "Buy coffee",
            title="Errands",
            backup_path=json_path,
            is_app_running_fn=lambda: False,
        )
        assert res_closed["ok"] is True
        snap2 = es.read_notes_snapshot(backup_path=json_path, db_path=tmp_dir / "missing.db")
        assert snap2["total_active"] == 2

        # SQLite reader check
        db_path = tmp_dir / "notes.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE notes (id TEXT PRIMARY KEY, notebook_id TEXT, title TEXT, content_markdown TEXT, "
            "is_pinned INTEGER, is_favorite INTEGER, is_archived INTEGER, is_deleted INTEGER, version INTEGER, "
            "created_at INTEGER, updated_at INTEGER)"
        )
        conn.execute(
            "INSERT INTO notes VALUES ('n1','nb_default','SQLite Note','- [ ] Check SQLite',0,0,0,0,1,1,9999999999999)"
        )
        conn.commit()
        conn.close()
        snap_db = es.read_notes_snapshot(backup_path=tmp_dir / "missing.json", db_path=db_path)
        assert snap_db["available"] is True and snap_db["notes"][0]["title"] == "SQLite Note"

    # 2. INSANE-BTY-CHECKER formulas & diagnostics
    h1 = es.compute_health_metrics(70000, 63980)
    assert h1["raw_health_pct"] == 91.4 and h1["status_label"] == "Healthy", h1
    h2 = es.compute_health_metrics(70000, 50000)
    assert h2["status_label"] == "Fair", h2
    h3 = es.compute_health_metrics(70000, 35000)
    assert h3["status_label"] == "Replace Soon", h3
    h4 = es.compute_health_metrics(0, 50000)
    assert h4["raw_health_pct"] is None and h4["status_label"] == "Unknown", h4

    assert es.normalize_cycle_count(0xFFFFFFFF)[1] == "Not reported by firmware"
    assert es.normalize_cycle_count(0, wmi_supported=False)[1] == "Not reported by firmware"
    assert es.normalize_cycle_count(42, wmi_supported=True) == (42, "42")

    diag = es.read_battery_diagnostics(
        psutil_fn=lambda: SimpleNamespace(percent=100.0, power_plugged=True),
        wmi_fn=lambda: {
            "Static": {"DesignedCapacity": 70000},
            "Full": {"FullChargedCapacity": 65100},
            "Cycle": {"CycleCount": 85},
            "Status": {"PowerOnline": True, "Charging": False, "Discharging": False, "Voltage": 12480},
        },
        powercfg_fn=lambda: {},
    )
    assert diag["power_state"] == "ac_bypass" and diag["health_pct"] == 93.0 and diag["cycle_count"] == 85, diag
    bty_hi = es.format_battery_health_reply(diag, lang="hinglish")
    assert "93.0 percent" in bty_hi and "AC bypass" in bty_hi, bty_hi

    # 3. Unified Daily Briefing
    brief = es.build_daily_briefing(
        lang="hinglish",
        gemini_brain=None,
        timers_summary={"timers": 1, "alarms": ["7:30 AM"]},
        notif_summary={"active": True, "count": 2, "latest": {"summary": "New msg"}},
        notes_data=snap,
        battery_data=diag,
    )
    assert "100 percent" in brief and "93.0 percent" in brief and "1 timer" in brief, brief


def test_tts_engine_voices_cleaning_fallback_and_echolock() -> None:
    import ai_assistant as ai
    import stt_engine as st
    import tts_engine as te

    orig_lock = os.environ.get("TTS_LOCK_SINGLE_VOICE")
    os.environ["TTS_LOCK_SINGLE_VOICE"] = "false"
    try:
        assert te.select_voice("Battery 99 percent pe hai aur charging chal rahi hai", lang="hinglish") == "hi-IN-SwaraNeural"
        assert te.select_voice("Battery is at 99 percent and charging.", lang="en") == "en-IN-NeerjaNeural"
    finally:
        if orig_lock is None:
            os.environ.pop("TTS_LOCK_SINGLE_VOICE", None)
        else:
            os.environ["TTS_LOCK_SINGLE_VOICE"] = orig_lock

    cleaned = te.clean_text_for_tts("**Hello** `Ariyan` — check https://example.com at 85%!")
    assert "**" not in cleaned and "`" not in cleaned and "https://" not in cleaned and "85 percent" in cleaned, cleaned

    # Tier 1 failure triggers Tier 2 SAPI5 fallback cleanly while preserving echo lock
    te.reset_edge_cooldown()
    st.reset_echo_lock()
    sapi_spoken: list[str] = []
    echo_states: list[bool] = []
    orig_edge = te._speak_with_edge
    orig_sapi = te.speak_chunk_sapi
    orig_bridge = ai._bridge_set_state

    def boom_edge(chunk, lang=None):
        raise TimeoutError("simulated >4s timeout")

    def fake_sapi(chunk, log_fn=None):
        echo_states.append(st.is_tts_active())
        sapi_spoken.append(chunk)

    te._speak_with_edge = boom_edge
    te.speak_chunk_sapi = fake_sapi
    ai._bridge_set_state = lambda *a, **k: None
    try:
        ai.speak("**Battery** 99% pe hai.", mode="normal")
        assert len(sapi_spoken) == 1 and "Battery 99 percent pe hai." == sapi_spoken[0], sapi_spoken
        assert echo_states == [True], echo_states
        assert st.is_tts_active() is False
        assert st.is_capture_blocked() is True  # 650ms cooldown active immediately after TTS
    finally:
        te._speak_with_edge = orig_edge
        te.speak_chunk_sapi = orig_sapi
        ai._bridge_set_state = orig_bridge
        te.reset_edge_cooldown()
        st.reset_echo_lock()


def test_speaker_bass_and_volume_protection() -> None:
    import actions
    import ai_assistant as ai
    import tts_engine as te

    # 1. Speak() never alters master speaker volume by default (TTS_BOOST_VOLUME=false)
    orig_env_boost = os.environ.get("TTS_BOOST_VOLUME")
    os.environ.pop("TTS_BOOST_VOLUME", None)
    vol_calls: list[int] = []
    orig_set_vol = ai.set_system_volume_raw
    orig_speak_chunks = te.speak_chunks
    orig_bridge = ai._bridge_set_state
    ai.set_system_volume_raw = lambda pct: vol_calls.append(pct)
    te.speak_chunks = lambda *a, **k: {"tier": "edge", "voice": "en-IN-NeerjaNeural"}
    ai._bridge_set_state = lambda *a, **k: None
    try:
        ai.speak("Answer test", mode="answer")
        ai.speak("Warning test", mode="warning")
        assert vol_calls == [], f"Speaker volume should not be modified: {vol_calls}"
    finally:
        ai.set_system_volume_raw = orig_set_vol
        te.speak_chunks = orig_speak_chunks
        ai._bridge_set_state = orig_bridge
        if orig_env_boost is not None:
            os.environ["TTS_BOOST_VOLUME"] = orig_env_boost

    # 2. Avoid Bluetooth Hands-Free (HFP) mic to protect A2DP stereo bass
    assert actions.is_bluetooth_hfp_device_name("Headset (boAt Airdopes Hands-Free AG Audio)") is True
    assert actions.is_bluetooth_hfp_device_name("Microphone (Realtek(R) Audio)") is False

    orig_sd = ai.sd
    orig_mic_env = os.environ.get("MIC_DEVICE_INDEX")
    os.environ.pop("MIC_DEVICE_INDEX", None)
    try:
        ai.sd = SimpleNamespace(
            default=SimpleNamespace(device=[1, 2]),
            query_devices=lambda: [
                {"name": "Microphone (Realtek(R) Audio)", "max_input_channels": 2, "max_output_channels": 0, "hostapi": 0},
                {"name": "Headset (JBL Tune Hands-Free AG Audio)", "max_input_channels": 1, "max_output_channels": 0, "hostapi": 0},
                {"name": "Headphones (JBL Tune Stereo)", "max_input_channels": 0, "max_output_channels": 2, "hostapi": 0},
            ],
        )
        assert ai.get_mic_device_index() == 0
    finally:
        ai.sd = orig_sd
        if orig_mic_env is not None:
            os.environ["MIC_DEVICE_INDEX"] = orig_mic_env

    # 3. Windows Communications ducking registry preference can be read & set to 3 (Do nothing)
    if os.name == "nt":
        assert actions.ensure_no_audio_ducking() is True
        assert actions.get_audio_ducking_preference() == 3


def main() -> int:
    tests = [
        test_continuation_detection_and_stitching,
        test_clipped_intent_repair_local_and_gemini,
        test_web_intel_meaning_news_and_search,
        test_ecosystem_sync_notes_battery_and_briefing,
        test_tts_engine_voices_cleaning_fallback_and_echolock,
        test_speaker_bass_and_volume_protection,
    ]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("REFINEMENT_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
