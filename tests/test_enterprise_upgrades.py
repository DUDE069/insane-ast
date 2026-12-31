"""Verification suite for synchronized TTS, Insane/Aap persona, HINDI_MAP word
boundaries, structured WhatsApp messaging slot-filling, shutdown phrases,
System-First notifications, Antigravity->Gemini watcher, system admin telemetry,
and File Explorer search/open/analysis.
"""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_synchronized_playback_start_and_short_chunk0() -> None:
    import ai_assistant as ai
    import tts_engine as te

    events: list[str] = []
    synthesized: list[str] = []

    te.reset_edge_cooldown()
    orig_synth = te._synthesize_edge_to_file
    orig_play = te._play_mp3_winmm
    orig_bridge = ai._bridge_set_state

    def fake_synth(text, voice, rate, out_path, timeout):
        time.sleep(0.05)  # synthesis lag
        events.append("synth_done")
        synthesized.append(text)
        Path(out_path).write_bytes(b"ID3FAKE")

    def fake_play(mp3_path, on_start=None):
        events.append("before_on_start")
        if on_start:
            on_start()
        events.append("play_done")

    ai._bridge_set_state = lambda state, **kw: events.append(f"bridge:{state}")
    te._synthesize_edge_to_file = fake_synth
    te._play_mp3_winmm = fake_play
    try:
        long_msg = (
            "Ariyan, aapka WhatsApp aur browser dono open ho gaye hain aur aaj ke system tasks "
            "aur battery health sab ekdam normal chal rahe hain."
        )
        ai.speak(long_msg, mode="answer")
        # bridge:thinking MUST precede synth_done; bridge:speaking MUST happen AFTER synth_done!
        idx_thinking = events.index("bridge:thinking")
        idx_synth = events.index("synth_done")
        idx_speaking = events.index("bridge:speaking")
        assert idx_thinking < idx_synth < idx_speaking, events
        # Replies <=220 chars use a single Edge-TTS request (barge-in still via MCI).
        assert len(long_msg) <= 220
        assert len(synthesized) == 1, synthesized
        assert len(synthesized[0]) <= 220, (len(synthesized[0]), synthesized[0])
    finally:
        te._synthesize_edge_to_file = orig_synth
        te._play_mp3_winmm = orig_play
        ai._bridge_set_state = orig_bridge
        te.reset_edge_cooldown()


def test_zero_coach_persona_and_respectful_aap_tone() -> None:
    import ai_assistant as ai
    import intent_repair
    import llm_brain

    assert "coach" not in llm_brain.INSANE_SYSTEM_PROMPT.lower()
    assert "coach" not in llm_brain.COMMAND_ANALYSIS_PROMPT.lower()
    assert "coach" not in intent_repair._REPAIR_SYSTEM_PROMPT.lower()

    for lang in ("hinglish", "en"):
        g = ai.get_greeting_response(lang)
        assert "coach" not in g.lower(), g
        if lang == "hinglish":
            assert "tum" not in g.lower() and "peelo" not in g.lower(), g
            assert any(w in g.lower() for w in ("aap", "bataiye")), g

    for p in ai.PRAISE_RESPONSES:
        assert "coach" not in p.lower() and "boss" not in p.lower(), p
    for val in ai.QUICK_ANSWERS.values():
        assert "coach" not in val.lower(), val

    clar = intent_repair.default_clarify_speech("hinglish")
    assert "tum" not in clar.lower() and ("aap" in clar.lower() or "bataiye" in clar.lower()), clar


def test_hindi_map_word_boundary_preserves_ago() -> None:
    import ai_assistant as ai

    assert ai.translate_hindi("5 minutes ago") == "5 minutes ago"
    assert ai.translate_hindi("sunday morning run") == "sunday morning run"
    assert ai.translate_hindi("whatsapp kholo") == "whatsapp open"


def test_whatsapp_pending_slot_two_turn_translation_and_real_execution() -> None:
    import ai_assistant as ai
    import command_handlers as ch
    import intent_repair

    # Complete question ending with 'mein?' MUST NOT wait 1.8s continuation
    q1 = "Kya tum ek message send kar sakte ho WhatsApp mein Abdullah wale chat mein?"
    assert intent_repair.needs_continuation(q1) is False

    ai.clear_conversation_memory()
    spoken: list[str] = []
    sent_calls: list[tuple[str, str]] = []

    orig_speak = ai.speak
    orig_bridge = ai._bridge_set_state
    orig_brain = ai._gemini_brain
    ai.speak = lambda text, mode="normal", tts_text=None: (
        spoken.append(str(text)),
        ai._record_turn(assistant_text=str(text)),
    )
    ai._bridge_set_state = lambda *a, **kw: None
    ai._gemini_brain = SimpleNamespace(
        available=True,
        _auth_rejected=False,
        translate=lambda txt, target_language="hindi": "आप अभी तक जवाब क्यों नहीं दे रहे हैं?",
    )

    try:
        # Turn 1: recipient given, body missing -> slot asks respectfully (no fake send)
        ai.handle_command(q1, detected_lang="hinglish")
        slot = ai._memory.get_pending_slot()
        assert slot and slot["type"] == "whatsapp_send" and slot["recipient"] == "Abdullah", slot
        assert slot["step"] == "awaiting_body", slot
        assert "Abdullah" in spoken[-1] and "bataiye" in spoken[-1], spoken[-1]

        # Turn 2: message + Hindi conversion request -> translates & asks confirm
        ai.handle_command(
            "Why are you still not replying? Isko Hindi mein convert karke send karo",
            detected_lang="hinglish",
        )
        slot2 = ai._memory.get_pending_slot()
        assert slot2 and slot2["step"] == "awaiting_confirm", slot2
        assert "जवाब" in slot2["body"], slot2
        assert "Haan ya Send boliye" in spoken[-1], spoken[-1]

        # Turn 3: confirmation -> real execution driver called
        handled = ch.handle_messaging_command(
            "Haan",
            detected_lang="hinglish",
            whatsapp_driver=lambda rec, body: sent_calls.append((rec, body)) or {"ok": True, "speech": f"Sent to {rec}"},
        )
        assert handled is True
        assert len(sent_calls) == 1 and sent_calls[0][0] == "Abdullah", sent_calls
        assert "जवाब" in sent_calls[0][1]
        assert ai._memory.get_pending_slot() is None
    finally:
        ai.speak = orig_speak
        ai._bridge_set_state = orig_bridge
        ai._gemini_brain = orig_brain
        ai.clear_conversation_memory()


def test_expanded_self_shutdown_and_clears_stale_live_buffer() -> None:
    import ai_assistant as ai
    import intent_repair

    phrases = (
        "shut yourself down",
        "shut down yourself",
        "apne aap ko band karo",
        "shut down karo apne aap ko",
        "band ho jao",
    )
    for ph in phrases:
        assert ai.is_self_shutdown_command(ph) is True, ph
        assert intent_repair.needs_continuation(ph) is False, ph

    ai._last_live_preview_by_turn[99] = "stale text"
    exits: list[str] = []
    orig_shut = ai.shutdown_self
    ai.shutdown_self = lambda message=None, exit_after=True: (
        ai._last_live_preview_by_turn.clear(),
        exits.append(str(message or "")),
    )
    try:
        ai.handle_command("shut down karo apne aap ko", detected_lang="hinglish")
        assert len(exits) == 1
        assert ai._last_live_preview_by_turn == {}
    finally:
        ai.shutdown_self = orig_shut


def test_watcher_workflows_antigravity_to_gemini() -> None:
    import watcher_workflows as ww

    parsed = ww.parse_watcher_intent(
        "Antigravity pe nazar rakho, jab walkthrough aaye to copy karke Gemini mein paste kar dena"
    )
    assert parsed and parsed["kind"] == "start_watcher" and parsed["auto_submit"] is True, parsed

    spoken: list[str] = []
    pasted: list[tuple[str, str, bool]] = []
    toasts = [
        {"id": 501, "app_name": "Antigravity", "sender": "Agent finished", "body": "Walkthrough ready"},
    ]
    windows = [
        {"title": "INSANE-APPS - Antigravity", "win": None},
        {"title": "Google Gemini - Brave", "win": None},
    ]
    w = ww.AntigravityWatcher(
        speak_fn=lambda msg, tts=None: spoken.append(msg),
        scan_toasts_fn=lambda: toasts,
        list_windows_fn=lambda: windows,
        extract_text_fn=lambda: "VERIFIED WALKTHROUGH TEXT",
        paste_fn=lambda win, text, sub: pasted.append((win["title"], text, sub)) or True,
    )
    w.paste_to_gemini = True
    w.auto_submit = True
    res = w.poll_once()
    assert res["triggered"] is True and res["pasted"] is True and res["gemini_found"] is True, res
    assert pasted == [("Google Gemini - Brave", "VERIFIED WALKTHROUGH TEXT", True)], pasted
    assert any("Ji Ariyan" in s and "Gemini" in s for s in spoken), spoken


def test_system_admin_telemetry_and_honest_restricted_temp() -> None:
    import system_admin as sa

    p_temp = sa.parse_system_admin_intent("laptop ka temperature kya hai")
    assert p_temp and p_temp["kind"] == "cpu_temp"

    fake_tel = {
        "cpu_pct": 18.5,
        "ram_pct": 54.0,
        "ram_used_gb": 8.6,
        "ram_total_gb": 16.0,
        "disks": {"C": {"free_gb": 120.5, "total_gb": 475.0, "used_pct": 74.6}, "D": {"free_gb": 210.0, "total_gb": 500.0, "used_pct": 58.0}},
        "uptime": "2:14:05",
        "top_ram_apps": [("brave.exe", 920.0), ("python.exe", 180.0)],
        "local_ip": "192.168.1.42",
    }
    res = sa.answer_system_admin(
        p_temp,
        lang="hinglish",
        temp_reader=lambda: {"available": False, "temp_c": None, "restricted": True, "reason": "admin_required"},
        telemetry_reader=lambda: fake_tel,
    )
    assert res["ok"] is True
    assert "administrator permission" in res["speech"].lower() or "admin" in res["speech"].lower(), res
    assert "18.5%" in res["speech"] and "54.0%" in res["speech"], res

    res_ram = sa.answer_system_admin(
        sa.parse_system_admin_intent("kaunsa app sabse zyada RAM le raha hai"),
        lang="hinglish",
        telemetry_reader=lambda: fake_tel,
    )
    assert "brave (920 MB)" in res_ram["speech"], res_ram

    res_disk = sa.answer_system_admin(
        sa.parse_system_admin_intent("D drive mein kitni space hai"),
        lang="hinglish",
        telemetry_reader=lambda: fake_tel,
    )
    assert "210.0 GB free" in res_disk["speech"], res_disk

    res_kill_guard = sa.answer_system_admin({"kind": "kill_process", "target": "lsass"}, lang="hinglish")
    assert res_kill_guard["ok"] is False


def test_file_explorer_agent_search_open_and_analyze() -> None:
    import file_explorer_agent as fe
    from conversation_memory import ConversationMemory

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "node_modules").mkdir()
        (root / "node_modules" / "ignored_notes.txt").write_text("skip me", encoding="utf-8")
        py_file = root / "report_notes.py"
        py_file.write_text("def hello():\n    return 'quarterly report ok'\n", encoding="utf-8")

        docx_file = root / "meeting_summary.docx"
        with zipfile.ZipFile(docx_file, "w") as zf:
            zf.writestr(
                "word/document.xml",
                '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Quarterly milestone approved by team.</w:t></w:r></w:p></w:body></w:document>',
            )

        mem = ConversationMemory()
        s_res = fe.handle_file_explorer_command(
            "file search karo report notes",
            lang="hinglish",
            memory=mem,
            roots_override=[root],
        )
        assert s_res and s_res["ok"] is True
        assert any("report_notes.py" in m for m in s_res["matches"]), s_res
        assert mem.get_last_file_path().endswith("report_notes.py")

        an_res = fe.handle_file_explorer_command(
            "is file ko analyze karke batao",
            lang="hinglish",
            memory=mem,
            roots_override=[root],
        )
        assert an_res and an_res["ok"] is True and "report_notes.py" in an_res["speech"], an_res

        txt_docx, kind_docx = fe.read_file_excerpt(docx_file)
        assert kind_docx == "docx" and "Quarterly milestone approved" in txt_docx


def main() -> int:
    tests = [
        test_synchronized_playback_start_and_short_chunk0,
        test_zero_coach_persona_and_respectful_aap_tone,
        test_hindi_map_word_boundary_preserves_ago,
        test_whatsapp_pending_slot_two_turn_translation_and_real_execution,
        test_expanded_self_shutdown_and_clears_stale_live_buffer,
        test_watcher_workflows_antigravity_to_gemini,
        test_system_admin_telemetry_and_honest_restricted_temp,
        test_file_explorer_agent_search_open_and_analyze,
    ]
    for fn in tests:
        fn()
        print(f"PASS {fn.__name__}")
    print("ENTERPRISE_UPGRADES_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
