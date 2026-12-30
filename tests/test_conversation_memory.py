"""Tests for unified multi-turn ConversationMemory, contextual LLM prompts,
pronoun/error follow-ups, TTL expiry, and manual context reset commands.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_conversation_memory_ring_buffer_ttl_and_formatting() -> None:
    from conversation_memory import ConversationMemory

    t_now = [100.0]
    mem = ConversationMemory(
        max_turns=4,
        ttl_minutes=20.0,
        mono_clock=lambda: t_now[0],
        wall_clock=lambda: 1700000000.0 + t_now[0],
    )

    for i in range(6):
        mem.record_turn(
            user_raw=f"turn {i}",
            user_en=f"turn {i}",
            lang="hinglish",
            assistant_reply=f"reply {i}",
            route="open_app:whatsapp" if i == 4 else "chat",
            meta={"app": "whatsapp"} if i == 4 else {},
        )
        t_now[0] += 5.0

    turns = mem.get_turns()
    assert len(turns) == 4
    assert [t["user_raw"] for t in turns] == ["turn 2", "turn 3", "turn 4", "turn 5"]

    ctx = mem.get_recent_context_dict()
    assert ctx["last_app"] == "whatsapp", ctx
    assert ctx["last_user_turns"] == ["turn 2", "turn 3", "turn 4", "turn 5"]

    formatted = mem.format_for_llm(max_chars=1200)
    assert "last_app=whatsapp" in formatted
    assert "turn 5" in formatted
    assert len(formatted) <= 1200

    # TTL expiration after > 20 minutes
    t_now[0] += 21.0 * 60.0
    assert mem.get_turns() == []
    assert mem.format_for_llm() == ""


def test_multi_turn_chat_and_grounding_prompt() -> None:
    import ai_assistant as ai
    import llm_brain

    assert "NEVER pretend to control nonexistent smart-home appliances" in llm_brain.COACH_SYSTEM_PROMPT

    captured_calls: list[dict] = []

    class FakeModels:
        def generate_content(self, **kwargs):
            contents = kwargs.get("contents")
            if isinstance(contents, str):
                # intent_repair JSON path
                return SimpleNamespace(
                    text='{"repaired_text": "Thand lag rahi hai.", "intent": "chat", "confidence": 0.95, "args": {}, "clarify_speech": ""}'
                )
            captured_calls.append(kwargs)
            txt = (
                '{"display": "Sab badhiya Ariyan! Thand mein garam chai lo.", '
                '"speech": "सब बढ़िया अरियन! ठंड में गरम चाय लो।"}'
            )
            return SimpleNamespace(text=txt)

    orig_brain = ai._gemini_brain
    fake_brain = llm_brain.LLMBrain.__new__(llm_brain.LLMBrain)
    fake_brain.api_key = "fake"
    fake_brain.token_format = "AIza"
    fake_brain.model = "gemini-3.5-flash-lite"
    fake_brain._auth_rejected = False
    fake_brain._auth_warned = True
    fake_brain.available = True
    fake_brain.last_speech_text = None
    fake_brain._client = SimpleNamespace(models=FakeModels())

    orig_speak = ai.speak
    spoken: list[str] = []
    ai.speak = lambda text, **kw: (spoken.append(str(text)), ai._record_turn(assistant_text=str(text)))
    ai._gemini_brain = fake_brain
    ai.clear_conversation_memory()
    try:
        # Turn 1: Greeting
        ai.handle_command("Kaise ho?", detected_lang="hinglish")
        # Turn 2: Conversational statement (must NOT be dropped as rambling)
        ai.handle_command("Thand lag rahi hai.", detected_lang="hinglish")
        # Turn 3: Follow-up needing Turns 1 & 2
        ai.handle_command("Aur tum?", detected_lang="hinglish")

        assert len(captured_calls) >= 2, f"Expected Gemini calls for Turns 2 & 3, got {len(captured_calls)}"
        last_call = captured_calls[-1]
        contents_text = " ".join(
            p.get("text", "")
            for msg in last_call["contents"]
            for p in msg.get("parts", [])
        )
        assert "Kaise ho?" in contents_text, contents_text
        assert "Thand lag rahi hai." in contents_text, contents_text
        sys_inst = last_call["config"]["system_instruction"]
        assert "Thand lag rahi hai." in sys_inst, sys_inst
        assert "Aur tum?" in contents_text, contents_text

        # Voice reset command clears memory cleanly
        ai.handle_command("context reset karo", detected_lang="hinglish")
        assert ai._memory.get_turns() == []
        assert ai._conversation_history == []
        assert ai._recent_turns == []
    finally:
        ai.speak = orig_speak
        ai._gemini_brain = orig_brain
        ai.clear_conversation_memory()


def test_action_followups_and_retry_via_memory() -> None:
    import ai_assistant as ai
    import intent_repair

    # 1) open_app:whatsapp -> "usko band karo" resolves to close whatsapp
    mem_ctx_wa = {"last_app": "whatsapp", "last_route": "open_app:whatsapp", "last_topic": ""}
    fix_close = intent_repair.fast_repair_command("usko band karo", memory_context=mem_ctx_wa)
    assert fix_close and fix_close["repaired_text"] == "close whatsapp", fix_close

    # "isko close karo" still stays active-window close
    assert ai.is_active_window_close_command("isko close karo") is True

    # 2) battery_health -> "aur details batao" resolves to detailed battery specs
    mem_ctx_bty = {"last_app": "", "last_route": "battery_health", "last_topic": "battery_health"}
    fix_bty = intent_repair.fast_repair_command("aur details batao", memory_context=mem_ctx_bty)
    assert fix_bty and fix_bty["repaired_text"] == "battery health detailed specs", fix_bty

    # 3) failed command -> "dobara try karo" resolves to last_failed_cmd
    mem_ctx_err = {
        "last_app": "",
        "last_route": "error",
        "last_error": "503 server busy",
        "last_failed_cmd": "open chrome",
    }
    fix_retry = intent_repair.fast_repair_command("dobara try karo", memory_context=mem_ctx_err)
    assert fix_retry and fix_retry["repaired_text"] == "open chrome", fix_retry


def main() -> int:
    tests = [
        test_conversation_memory_ring_buffer_ttl_and_formatting,
        test_multi_turn_chat_and_grounding_prompt,
        test_action_followups_and_retry_via_memory,
    ]
    for fn in tests:
        fn()
        print(f"PASS {fn.__name__}")
    print("CONVERSATION_MEMORY_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
