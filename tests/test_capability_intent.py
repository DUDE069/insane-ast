"""Instant multilingual 'what can you do?' handler gate (zero LLM / <50ms)."""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import capability_intent as ci  # noqa: E402
import ai_assistant  # noqa: E402

EN_PHRASES = [
    "hey what can you do for me",
    "what can you do",
    "what all can you do",
    "what are your features",
    "how can you help me",
    "tell me your capabilities",
    "what are you capable of",
]
HI_ROMAN_PHRASES = [
    "tum mere liye kya kar sakte ho",
    "tum kya kar sakte ho",
    "aap kya kar sakte ho",
    "kya kya kar sakte ho",
    "tumhare features kya hai",
    "kya kaam kar sakte ho",
]
HI_DEVA_PHRASES = [
    "तुम क्या कर सकते हो",
    "आप क्या क्या कर सकते हो",
    "मेरे लिए क्या कर सकते हो",
]


def main() -> int:
    print("=" * 68)
    print(" CAPABILITY INTENT TEST (instant, local, multilingual)")
    print("=" * 68)

    # 1. Pure detector + reply language selection, each well under 50 ms.
    worst = 0.0
    for phrase in EN_PHRASES:
        t0 = time.perf_counter()
        lang = ci.detect_capability_language(phrase)
        reply = ci.get_capability_reply(phrase)
        dt = (time.perf_counter() - t0) * 1000.0
        worst = max(worst, dt)
        assert lang == "en" and reply, phrase
        assert "installed apps" in reply and "windows settings" in reply.lower(), reply
        assert "cloud" in reply.lower() and "coding" in reply.lower(), reply
        assert dt < 50.0, (phrase, dt)
    for phrase in HI_ROMAN_PHRASES:
        t0 = time.perf_counter()
        lang = ci.detect_capability_language(phrase)
        reply = ci.get_capability_reply(phrase)
        dt = (time.perf_counter() - t0) * 1000.0
        worst = max(worst, dt)
        assert lang == "hi" and reply, phrase
        assert "installed apps" in reply and "Windows settings" in reply, reply
        assert "cloud" in reply.lower() and "coding" in reply.lower(), reply
        assert "Main " in reply, reply
        assert dt < 50.0, (phrase, dt)
    for phrase in HI_DEVA_PHRASES:
        t0 = time.perf_counter()
        lang = ci.detect_capability_language(phrase)
        reply = ci.get_capability_reply(phrase)
        dt = (time.perf_counter() - t0) * 1000.0
        worst = max(worst, dt)
        assert lang == "hi" and reply, phrase
        assert "मैं" in reply and "installed apps" in reply, reply
        assert dt < 50.0, (phrase, dt)
    print(f"detector/reply OK: {len(EN_PHRASES)} EN + {len(HI_ROMAN_PHRASES)} Hinglish + "
          f"{len(HI_DEVA_PHRASES)} Devanagari, worst={worst:.4f} ms")

    # 2. Non-capability commands must not be hijacked.
    for other in ("open chrome", "what is the time", "tum kya ho", "play music", ""):
        assert ci.get_capability_reply(other) is None, other

    # 3. Integration: handle_command answers locally BEFORE any LLM call.
    spoken: list[tuple[str, str]] = []
    orig_speak = ai_assistant.speak
    orig_ask = ai_assistant.ask_gemini
    orig_translate = ai_assistant.translate_hindi
    ai_assistant.speak = lambda text, mode="normal": spoken.append((text, mode))
    ai_assistant.ask_gemini = lambda *a, **k: (_ for _ in ()).throw(AssertionError("LLM called!"))
    ai_assistant.translate_hindi = lambda *a, **k: (_ for _ in ()).throw(AssertionError("translate called!"))
    try:
        for phrase, marker in (
            ("hey what can you do for me", "I can open and switch your installed apps"),
            ("tum mere liye kya kar sakte ho", "Main aapke installed apps khol"),
            ("मेरे लिए क्या कर सकते हो", "मैं आपके installed apps"),
        ):
            spoken.clear()
            t0 = time.perf_counter()
            ai_assistant.handle_command(phrase)
            dt = (time.perf_counter() - t0) * 1000.0
            assert dt < 50.0, (phrase, dt)
            assert len(spoken) == 1 and spoken[0][1] == "answer", spoken
            assert marker in spoken[0][0], (phrase, spoken[0][0][:80])
            print(f"handle_command OK [{dt:.2f} ms]: {phrase!r} -> {spoken[0][1]} reply")
    finally:
        ai_assistant.speak = orig_speak
        ai_assistant.ask_gemini = orig_ask
        ai_assistant.translate_hindi = orig_translate

    # 4. Capability questions pass without a wake word.
    for phrase in ("hey what can you do for me", "tum mere liye kya kar sakte ho",
                   "तुम क्या कर सकते हो"):
        assert ai_assistant.is_auto_pass(phrase.lower()) is True, phrase
    assert ai_assistant.is_auto_pass("open chrome") is False

    print("CAPABILITY_INTENT_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
