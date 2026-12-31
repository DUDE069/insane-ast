"""STT engine tests: Gemini Native Audio JSON + Whisper int8 fallback + wake + echo lock."""
from __future__ import annotations

import io
import sys
import threading
import time
import types
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import stt_engine as st


def test_json_parsing_en_hi_hinglish():
    en = st.parse_stt_response(
        '{"raw_text":"open chrome","english_text":"open chrome","language":"en"}'
    )
    assert en == {"raw_text": "open chrome", "english_text": "open chrome",
                  "language": "en"}, en

    hi = st.parse_stt_response(
        '{"raw_text":"\u0915\u094d\u0930\u094b\u092e \u0916\u094b\u0932\u094b",'
        '"english_text":"open chrome","language":"hi"}'
    )
    assert hi["language"] == "hi" and hi["english_text"] == "open chrome", hi

    hinglish = st.parse_stt_response(
        '{"raw_text":"chrome kholo","english_text":"open chrome","language":"hinglish"}'
    )
    assert hinglish["language"] == "hinglish" and hinglish["raw_text"] == "chrome kholo", hinglish

    fenced = st.parse_stt_response(
        '```json\n{"raw_text":"hello","english_text":"hello","language":"en"}\n```'
    )
    assert fenced["raw_text"] == "hello", fenced

    try:
        st.parse_stt_response("not json at all")
    except ValueError:
        pass
    else:
        raise AssertionError("invalid STT payload must raise")


def test_resolve_command_text_uses_raw_language_and_english_command():
    cmd, lang = st.resolve_command_text(
        {"raw_text": "\u0915\u094d\u0930\u094b\u092e \u0916\u094b\u0932\u094b",
         "english_text": "open chrome", "language": "hi"}
    )
    assert cmd == "open chrome" and lang == "hi", (cmd, lang)
    cmd2, lang2 = st.resolve_command_text(
        {"raw_text": "chrome kholo", "english_text": "open chrome", "language": "hinglish"}
    )
    assert cmd2 == "open chrome" and lang2 == "hinglish", (cmd2, lang2)


def test_gemini_stt_in_memory_wav_16k_mono_pcm16():
    captured = {}

    def fake_call(wav_bytes, cancelled=None):
        captured["wav"] = wav_bytes
        return '{"raw_text":"in saying close instagram window",' \
               '"english_text":"close instagram window","language":"hinglish"}'

    audio = np.zeros(1600, dtype=np.float32)
    audio[100:400] = 0.25
    orig = st._call_gemini_stt
    st._call_gemini_stt = fake_call
    try:
        res = st.transcribe_with_gemini(audio, 16000)
    finally:
        st._call_gemini_stt = orig
    assert res["provider"] == "gemini" and res["fallback"] is False, res
    assert res["english_text"] == "close instagram window", res
    wav = captured["wav"]
    with wave.open(io.BytesIO(wav), "rb") as wf:
        assert wf.getnchannels() == 1, wf.getnchannels()
        assert wf.getsampwidth() == 2, wf.getsampwidth()
        assert wf.getframerate() == 16000, wf.getframerate()
        assert wf.getnframes() == 1600, wf.getnframes()


def test_gemini_timeout_is_enforced():
    assert st.GEMINI_STT_TIMEOUT_SECONDS == 6.0
    assert st._MAX_GEMINI_STT_TIMEOUT_SECONDS == 6.0

    def slow_call(wav_bytes, cancelled=None):
        time.sleep(0.9)
        return '{"raw_text":"x","english_text":"x","language":"en"}'

    orig = st._call_gemini_stt
    st._call_gemini_stt = slow_call
    try:
        try:
            st.transcribe_with_gemini(np.zeros(800, dtype=np.float32), 16000, timeout=0.5)
        except TimeoutError:
            pass
        else:
            raise AssertionError("Gemini STT timeout was not enforced")
    finally:
        st._call_gemini_stt = orig


def _install_fake_whisper():
    fake_mod = types.ModuleType("faster_whisper")
    calls = []

    class FakeSegment:
        text = " open chrome "

    class FakeModel:
        def __init__(self, name, **kwargs):
            calls.append({"model": name, "init": kwargs})

        def transcribe(self, audio, **kwargs):
            calls[-1]["transcribe"] = kwargs
            return [FakeSegment()], None

    fake_mod.WhisperModel = FakeModel
    return fake_mod, calls


def test_whisper_fallback_explicit_cpu_int8_and_initial_prompt():
    fake_mod, calls = _install_fake_whisper()
    orig_mod = sys.modules.get("faster_whisper")
    sys.modules["faster_whisper"] = fake_mod
    st._whisper_model = None
    try:
        res = st.transcribe_audio(np.zeros(1600, dtype=np.float32), 16000, provider="whisper")
    finally:
        st._whisper_model = None
        if orig_mod is None:
            sys.modules.pop("faster_whisper", None)
        else:
            sys.modules["faster_whisper"] = orig_mod
    assert calls, "whisper model was never loaded"
    init = calls[0]["init"]
    assert init.get("device") == "cpu", init
    assert init.get("compute_type") == "int8", init
    tr = calls[0]["transcribe"]
    assert st.WHISPER_MODEL_NAME == "small"
    assert tr.get("initial_prompt") == st.WHISPER_INITIAL_PROMPT, tr
    for term in ("Insane", "volume", "WhatsApp", "Chrome", "open", "close"):
        assert term.lower() in tr["initial_prompt"].lower(), (term, tr["initial_prompt"])
    assert tr.get("language") == "en", tr
    assert tr.get("condition_on_previous_text") is False, tr
    assert tr.get("no_speech_threshold") == 0.6, tr
    assert init.get("cpu_threads") == st.get_whisper_cpu_threads(), init
    assert res["provider"] == "whisper" and res["english_text"].strip() == "open chrome", res


def test_gemini_http_options_receives_milliseconds():
    import google.genai as genai_mod

    captured = []
    orig_client_cls = genai_mod.Client
    orig_client = st._gemini_client
    orig_key = st._gemini_key

    class FakeClient:
        def __init__(self, **kwargs):
            captured.append(kwargs)

    genai_mod.Client = FakeClient
    st._gemini_client = None
    st._gemini_key = None
    try:
        assert st._gemini_stt_http_timeout_ms() == 6000
        client = st._get_gemini_client("test-ms-key")
    finally:
        genai_mod.Client = orig_client_cls
        st._gemini_client = orig_client
        st._gemini_key = orig_key
    assert isinstance(client, FakeClient)
    assert len(captured) == 1, captured
    http_options = captured[0].get("http_options")
    assert http_options is not None and http_options.timeout == 6000, captured


def test_voice_over_media_allows_whisper_fallback_under_loud_media():
    fake_mod, calls = _install_fake_whisper()
    orig_mod = sys.modules.get("faster_whisper")
    sys.modules["faster_whisper"] = fake_mod
    orig_gem = st.transcribe_with_gemini
    orig_model = st._whisper_model

    def timeout_gemini(*a, **k):
        raise TimeoutError("gemini stt timeout")

    st.transcribe_with_gemini = timeout_gemini
    st._whisper_model = None
    try:
        res_vom = st.transcribe_audio(
            np.zeros(1600, dtype=np.float32),
            16000,
            provider="gemini",
            max_spk=0.25,
            voice_over_media=True,
        )
        calls_after_vom = len(calls)
        st._whisper_model = None
        res_blocked = st.transcribe_audio(
            np.zeros(1600, dtype=np.float32),
            16000,
            provider="gemini",
            max_spk=0.25,
            voice_over_media=False,
        )
    finally:
        st.transcribe_with_gemini = orig_gem
        st._whisper_model = orig_model
        if orig_mod is None:
            sys.modules.pop("faster_whisper", None)
        else:
            sys.modules["faster_whisper"] = orig_mod
    assert res_vom["provider"] == "whisper" and res_vom["fallback"] is True, res_vom
    assert not res_vom.get("whisper_skipped_loud_media"), res_vom
    assert res_vom["english_text"].strip() == "open chrome", res_vom
    assert calls_after_vom == 1, calls
    assert res_blocked.get("whisper_skipped_loud_media") is True, res_blocked
    assert res_blocked.get("english_text") == "", res_blocked
    assert len(calls) == 1, calls


def test_gemini_error_auto_falls_back_to_whisper():
    fake_mod, calls = _install_fake_whisper()
    orig_mod = sys.modules.get("faster_whisper")
    sys.modules["faster_whisper"] = fake_mod
    orig_gem = st.transcribe_with_gemini

    def boom(*a, **k):
        raise RuntimeError("429 rate limit")

    st.transcribe_with_gemini = boom
    st._whisper_model = None
    try:
        res = st.transcribe_audio(np.zeros(1600, dtype=np.float32), 16000, provider="gemini")
    finally:
        st.transcribe_with_gemini = orig_gem
        st._whisper_model = None
        if orig_mod is None:
            sys.modules.pop("faster_whisper", None)
        else:
            sys.modules["faster_whisper"] = orig_mod
    assert res["provider"] == "whisper" and res["fallback"] is True, res
    assert "429" in res.get("gemini_error", ""), res
    assert calls and calls[0]["init"].get("compute_type") == "int8", calls


def test_phonetic_wake_aliases():
    assert st.detect_wake_word("in saying, close instagram window") is True
    assert st.extract_core_command("in saying, close instagram window") == "close instagram window"
    for phrase in [
        "insane, open chrome",
        "in sane open chrome",
        "insain open chrome",
        "ensane open chrome",
        "hey insane open chrome",
        "ok insane open chrome",
        "\u0907\u0902\u0938\u0947\u0928 chrome \u0916\u094b\u0932\u094b",
    ]:
        assert st.detect_wake_word(phrase) is True, phrase
    assert st.detect_wake_word("open chrome for me") is False
    assert st.extract_core_command("insane, shut down yourself") == "shut down yourself"


def test_echo_lock_blocks_capture_during_tts_and_cooldown():
    st.reset_echo_lock()
    try:
        assert st.is_capture_blocked() is False
        st.begin_tts()
        assert st.is_tts_active() is True and st.is_capture_blocked() is True
        done = {}

        def waiter():
            t0 = time.monotonic()
            st.wait_for_capture_clear()
            done["elapsed"] = time.monotonic() - t0

        th = threading.Thread(target=waiter, daemon=True)
        th.start()
        time.sleep(0.15)
        assert th.is_alive(), "capture wait returned while TTS was active"
        st.end_tts()
        assert st.is_capture_blocked() is True, "cooldown must keep capture blocked after TTS"
        th.join(timeout=2.0)
        assert not th.is_alive(), "capture wait did not return after cooldown"
        # 0.15s TTS wait + 0.65s post-TTS cooldown
        assert done["elapsed"] >= 0.72, done
        assert st.is_capture_blocked() is False
    finally:
        st.reset_echo_lock()


def test_listen_once_ignores_capture_when_echo_lock_active():
    import ai_assistant as ai

    calls = []
    orig_wait = st.wait_for_capture_clear
    orig_drain = st.drain_input_buffer
    orig_blocked = st.is_capture_blocked
    orig_transcribe = st.transcribe_audio
    st.wait_for_capture_clear = lambda timeout=None: calls.append("wait") or True
    st.drain_input_buffer = lambda *a, **k: calls.append("drain") or True
    st.is_capture_blocked = lambda: True
    st.transcribe_audio = lambda *a, **k: calls.append("transcribe") or {}
    try:
        out = ai.listen_once(timeout=1)
    finally:
        st.wait_for_capture_clear = orig_wait
        st.drain_input_buffer = orig_drain
        st.is_capture_blocked = orig_blocked
        st.transcribe_audio = orig_transcribe
    assert out == "", out
    assert calls == ["wait"], calls


def test_listen_once_detects_speech_then_routes_gemini_transcript():
    import ai_assistant as ai

    class FakeInputStream:
        def __init__(self, **kwargs):
            self.cb = kwargs.get("callback")
        def __enter__(self):
            for _ in range(5):
                self.cb(np.full(640, 0.1, dtype=np.float32), 640, None, None)
            for _ in range(40):
                self.cb(np.zeros(640, dtype=np.float32), 640, None, None)
            return self
        def __exit__(self, *a):
            return False

    st.reset_echo_lock()
    orig_sd = ai.sd
    orig_drain = st.drain_input_buffer
    orig_transcribe = st.transcribe_audio
    captured = {}

    class FakeSd:
        InputStream = FakeInputStream

    def fake_drain(*a, **k):
        captured["drain"] = (a, k)
        return True

    def fake_transcribe(audio, sr, **kwargs):
        captured["samples"] = int(audio.size)
        return {"raw_text": "in saying close instagram window",
                "english_text": "In saying, close instagram window",
                "language": "en", "provider": "gemini", "fallback": False}

    ai.sd = FakeSd()
    st.drain_input_buffer = fake_drain
    st.transcribe_audio = fake_transcribe
    try:
        out = ai.listen_once(timeout=8)
    finally:
        ai.sd = orig_sd
        st.drain_input_buffer = orig_drain
        st.transcribe_audio = orig_transcribe
        st.reset_echo_lock()
    assert "drain" in captured, captured
    assert 0 < captured.get("samples", 0) <= 16000, captured
    assert out == "in saying, close instagram window", out
    assert ai._last_stt_result.get("provider") == "gemini"


def main() -> int:
    tests = [
        test_json_parsing_en_hi_hinglish,
        test_resolve_command_text_uses_raw_language_and_english_command,
        test_gemini_stt_in_memory_wav_16k_mono_pcm16,
        test_gemini_timeout_is_enforced,
        test_whisper_fallback_explicit_cpu_int8_and_initial_prompt,
        test_gemini_http_options_receives_milliseconds,
        test_voice_over_media_allows_whisper_fallback_under_loud_media,
        test_gemini_error_auto_falls_back_to_whisper,
        test_phonetic_wake_aliases,
        test_echo_lock_blocks_capture_during_tts_and_cooldown,
        test_listen_once_ignores_capture_when_echo_lock_active,
        test_listen_once_detects_speech_then_routes_gemini_transcript,
    ]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("STT_ENGINE_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
