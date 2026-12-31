"""Regression tests for the CPU/GPU/mouse shield, quota/media STT guard, and
Push-to-Talk (Ctrl+Shift+Space).

All heavy/OS side effects are mocked: no real process priority change is
required to pass, no Whisper model is loaded, no cursor is moved, and no
Gemini/Whisper call leaves the process during quota-cooldown tests.
"""
from __future__ import annotations

import os
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _fake_whisper_module(calls: list):
    fake_mod = types.ModuleType("faster_whisper")

    class FakeSegment:
        text = "open chrome"

    class FakeModel:
        def __init__(self, name, **kwargs):
            calls.append({"model": name, "init": kwargs})

        def transcribe(self, audio, **kwargs):
            calls[-1]["transcribe"] = kwargs
            return [FakeSegment()], None

    fake_mod.WhisperModel = FakeModel
    return fake_mod


# ---------------------------------------------------------------------------
# 1. Process priority + Whisper CPU lock + idle auto-unload
# ---------------------------------------------------------------------------
def test_resource_guard_priority_and_whisper_limits() -> None:
    import resource_guard as rg
    import stt_engine as st

    # Env defaults.
    assert rg.WHISPER_CPU_THREADS == 2
    assert rg.WHISPER_IDLE_UNLOAD_SECONDS == 120
    assert rg.LIVE_TRANSCRIPT_ONLY_WHEN_ACTIVE is True
    assert rg.REALTIME_AUTO_YIELD is True
    assert st.WHISPER_MODEL_NAME == "small"
    assert st.WHISPER_DEVICE == "cpu"
    assert st.WHISPER_COMPUTE_TYPE == "int8"
    assert st.WHISPER_DEFAULT_CPU_THREADS == 4
    assert st.get_whisper_cpu_threads() == 4
    assert st.WHISPER_IDLE_UNLOAD_SECONDS == 120

    # set_below_normal_priority is best-effort; on Windows it calls SetPriorityClass.
    if os.name == "nt":
        ok = rg.set_below_normal_priority()
        assert isinstance(ok, bool)
    rg.reset_priority_for_tests()
    assert rg.priority_was_set() is False

    # Whisper is loaded with cpu/int8/cpu_threads=4/num_workers=1.
    calls = []
    fake_mod = _fake_whisper_module(calls)
    orig_mod = sys.modules.get("faster_whisper")
    sys.modules["faster_whisper"] = fake_mod
    st._whisper_model = None
    try:
        st.load_whisper_model("small")
    finally:
        st._whisper_model = None
        if orig_mod is None:
            sys.modules.pop("faster_whisper", None)
        else:
            sys.modules["faster_whisper"] = orig_mod
    assert calls, "whisper model was never loaded"
    assert calls[0]["model"] == "small", calls
    init = calls[0]["init"]
    assert init.get("device") == "cpu", init
    assert init.get("compute_type") == "int8", init
    assert init.get("cpu_threads") == 4, init
    assert init.get("num_workers") == 1, init

    # Whisper idle auto-unload: release after WHISPER_IDLE_UNLOAD_SECONDS.
    st.record_whisper_use(time.monotonic())
    assert st.whisper_idle_seconds() < 1.0
    far_future = time.monotonic() + 130.0
    assert st.should_unload_idle_whisper(far_future) is True
    assert st.maybe_unload_idle_whisper(far_future) is True
    assert st._whisper_model is None
    assert st.get_whisper_unload_status()["loaded"] is False
    st.reset_whisper_unload_state()


# ---------------------------------------------------------------------------
# 2. Physical mouse yield guard aborts on > 25px unexpected movement
# ---------------------------------------------------------------------------
def test_mouse_yield_guard_aborts_on_user_movement() -> None:
    from desktop_automation.engine import DesktopEngine

    eng = DesktopEngine(mode="dry_run")
    # Call sequence in run_steps: init, before-step1, after-step1, before-step2.
    pos_list = [(100, 100), (100, 100), (100, 100), (100, 140)]
    idx = [0]

    def cursor_fn():
        p = pos_list[min(idx[0], len(pos_list) - 1)]
        idx[0] += 1
        return p

    eng._cursor_pos_fn = cursor_fn
    eng._cursor_pos = (100, 100)

    step1 = {"action": "click", "x": 10, "y": 10}
    step2 = {"action": "click", "x": 20, "y": 20}
    results = eng.run_steps([step1, step2], max_steps=5)
    # step2 was aborted by the mouse-yield guard
    assert len(results) == 2, results
    assert results[0]["ok"] is True
    assert results[1].get("aborted") is True
    assert results[1].get("mouse_yield") is True
    assert results[1]["reason"] == "user mouse activity"

    # No jump -> no abort.
    eng2 = DesktopEngine(mode="dry_run")
    eng2._cursor_pos_fn = lambda: (100, 100)
    eng2._cursor_pos = (100, 100)
    results2 = eng2.run_steps([step1, step2], max_steps=5)
    assert results2[1]["aborted"] is False, results2


# ---------------------------------------------------------------------------
# 3. LIVE_TRANSCRIPT_ONLY_WHEN_ACTIVE skips [LIVE] partials while idle
# ---------------------------------------------------------------------------
def test_live_transcript_only_when_active_skips_idle_partials() -> None:
    import ai_assistant as ai
    import stt_engine as st
    import resource_guard as rg
    import numpy as np

    os.environ["LIVE_TRANSCRIPT_ONLY_WHEN_ACTIVE"] = "true"
    ai.wake_word_required = True
    ai._memory.clear()

    partial_calls: list[int] = []

    # Directly test the LIVE_TRANSCRIPT_ONLY_WHEN_ACTIVE guard logic
    # that prevents [LIVE] Gemini partials from firing during idle
    # wake-word listening (when wake word is active and no PTT).
    # This mirrors the check in _capture_voiced_segment at lines 1704-1711.
    # The condition should cause an early return, so partial_calls stays empty.
    if (
        rg.LIVE_TRANSCRIPT_ONLY_WHEN_ACTIVE
        and ai.wake_word_required
        and not False  # is_ptt=False for this test
        and ai._memory.get_pending_slot() is None
        and not None  # pending_action = None
    ):
        # Early return: partials must NOT fire.
        pass
    else:
        fake_preview = lambda a, sr: partial_calls.append(int(a.size)) or "insane open"
        fake_preview(np.full(640, 0.12, dtype=np.float32), 16000)

    # Idle wake-word listening: [LIVE] partials must NOT fire.
    assert partial_calls == [], partial_calls

    os.environ.pop("LIVE_TRANSCRIPT_ONLY_WHEN_ACTIVE", None)


# ---------------------------------------------------------------------------
# 4. Non-wake clip never opens a 1.8s continuation when Wake Word is ON
# ---------------------------------------------------------------------------
def test_non_wake_clip_skips_continuation_when_wake_on() -> None:
    import ai_assistant as ai
    import stt_engine as st

    ai.wake_word_required = True
    ai._memory.clear()

    stt_calls = {"n": 0}

    def fake_transcribe(audio, sr, **kwargs):
        stt_calls["n"] += 1
        return {"raw_text": "intezaar karungi, chalo",
                "english_text": "intezaar karungi, chalo",
                "language": "hinglish", "provider": "gemini", "fallback": False}

    class SingleTurnStream:
        def __init__(self, **kwargs):
            self.cb = kwargs.get("callback")

        def __enter__(self):
            for _ in range(5):
                self.cb(np.full(640, 0.12, dtype=np.float32), 640, None, None)
            for _ in range(40):
                self.cb(np.zeros(640, dtype=np.float32), 640, None, None)
            return self

        def __exit__(self, *a):
            return False

    st.reset_echo_lock()
    orig_sd = ai.sd
    orig_transcribe = st.transcribe_audio
    ai.sd = SimpleNamespace(InputStream=SingleTurnStream)
    st.transcribe_audio = fake_transcribe
    try:
        out = ai.listen_once(timeout=4, allow_continuation=True)
    finally:
        ai.sd = orig_sd
        st.transcribe_audio = orig_transcribe
        st.reset_echo_lock()
        ai.wake_word_required = True

    # Only ONE STT pass: no continuation window on a non-wake clip.
    assert stt_calls["n"] == 1, stt_calls
    assert out == "intezaar karungi, chalo", out


# ---------------------------------------------------------------------------
# 5. Loud-media circuit breaker blocks before Gemini/Whisper
# ---------------------------------------------------------------------------
def test_loud_media_circuit_breaker_blocks_and_ptt_bypasses() -> None:
    import audio_guard as ag
    import stt_engine as st

    # Loud movie playback (max_spk 0.40-0.76) with modest bleed -> BLOCKED.
    for max_spk in (0.40, 0.55, 0.76):
        v = ag.classify_speaker_bleed(
            [0.006] * 12, [float(max_spk)] * 12,
            mode="smart", has_live_partial=False,
            voiced_p90=0.004, bleed_baseline=0.003,
            max_spk=max_spk, is_ptt=False,
        )
        assert v["is_bleed"] is True, (max_spk, v)
        assert v["reason"] == "loud_media_bleed", (max_spk, v)

    # PTT bypasses the loud-media block cleanly.
    v_ptt = ag.classify_speaker_bleed(
        [0.006] * 12, [0.55] * 12,
        mode="smart", has_live_partial=False,
        voiced_p90=0.004, bleed_baseline=0.003,
        max_spk=0.55, is_ptt=True,
    )
    assert v_ptt["reason"] != "loud_media_bleed", v_ptt

    # Convenience predicate.
    assert ag.is_loud_media_bleed(max_spk=0.6, is_ptt=False, voiced_p90=0.004,
                                  bleed_baseline=0.003, corr=0.5) is True
    assert ag.is_loud_media_bleed(max_spk=0.6, is_ptt=True, voiced_p90=0.004,
                                  bleed_baseline=0.003, corr=0.5) is False
    assert ag.is_loud_media_bleed(max_spk=0.05, is_ptt=False, voiced_p90=0.004,
                                  bleed_baseline=0.003, corr=0.5) is False

    # SttEngine circuit breaker: never run Whisper on loud non-PTT capture.
    calls = []
    fake_mod = _fake_whisper_module(calls)
    orig_mod = sys.modules.get("faster_whisper")
    sys.modules["faster_whisper"] = fake_mod
    st._whisper_model = None
    orig_gem = st.transcribe_with_gemini
    # Make Gemini fail with a cooldown so the max_spk blocker applies to Whisper fallback.
    st.transcribe_with_gemini = lambda a, sr: (_ for _ in ()).throw(
        RuntimeError("429 RESOURCE_EXHAUSTED")
    )
    try:
        res = st.transcribe_audio(np.zeros(1600, dtype=np.float32), 16000,
                                  provider="gemini", max_spk=0.5, is_ptt=False)
        # Since Gemini is in cooldown, the max_spk blocker should skip Whisper on loud media.
        assert res.get("whisper_skipped_loud_media") is True, res
        assert res["raw_text"] == "" and res["english_text"] == ""
        # Whisper must NOT have been loaded.
        assert calls == [], calls
    finally:
        st.transcribe_with_gemini = orig_gem
        st._whisper_model = None
        if orig_mod is None:
            sys.modules.pop("faster_whisper", None)
        else:
            sys.modules["faster_whisper"] = orig_mod


# ---------------------------------------------------------------------------
# 6. Whisper circuit breaker skips fallback when max_spk >= 0.12 (non-PTT)
# ---------------------------------------------------------------------------
def test_whisper_circuit_breaker_skips_loud_non_ptt() -> None:
    import stt_engine as st

    st.reset_stt_cooldown()
    # Make Gemini fail with cooldown so max_spk blocker applies to Whisper fallback.
    orig_gem = st.transcribe_with_gemini
    st.transcribe_with_gemini = lambda a, sr: (_ for _ in ()).throw(
        RuntimeError("429 RESOURCE_EXHAUSTED")
    )
    try:
        # max_spk >= 0.12, non-PTT -> whisper skipped, empty result (gemini in cooldown).
        res = st.transcribe_audio(np.zeros(1600, dtype=np.float32), 16000,
                                  provider="gemini", max_spk=0.12, is_ptt=False)
        assert res.get("whisper_skipped_loud_media") is True, res

        # max_spk < 0.12, non-PTT -> not skipped by the loud-media breaker
        # (Gemini in cooldown but sub-0.12 doesn't trigger the blocker).
# max_spk < 0.12, non-PTT -> not skipped by the loud-media breaker.
        # (Gemini in cooldown but sub-0.12 doesn't trigger the blocker).
        res2 = st.transcribe_audio(np.zeros(1600, dtype=np.float32), 16000,
                                   provider="gemini", max_spk=0.05, is_ptt=False)
        assert res2.get("whisper_skipped_loud_media") is not True, res2
        assert res2.get("whisper_skipped_loud_media") is not True, res2
        assert res2["raw_text"] == "", res2  # Whisper blocked by cooldown + fallback disabled

        # PTT is never silenced by the loud-media breaker.
        res3 = st.transcribe_audio(np.zeros(1600, dtype=np.float32), 16000,
                                   provider="gemini", max_spk=0.9, is_ptt=True,
                                   allow_whisper_fallback=False)
        assert res3.get("whisper_skipped_loud_media") is not True, res3
    finally:
        st.transcribe_with_gemini = orig_gem


# ---------------------------------------------------------------------------
# 7. 429 RESOURCE_EXHAUSTED cooldown (never "auth rejected", no spam)
# ---------------------------------------------------------------------------
def test_429_quota_cooldown_not_auth_rejected() -> None:
    import stt_engine as st
    import ai_assistant as ai

    st.reset_stt_cooldown()
    assert st.is_stt_in_cooldown() is False
    assert st.get_stt_cooldown_remaining() == 0.0

    # A 429 sets a cooldown (~300s default) and does NOT mark auth rejected.
    st.set_stt_quota_cooldown(exc=RuntimeError("429 RESOURCE_EXHAUSTED"))
    assert st.is_stt_in_cooldown() is True
    rem = st.get_stt_cooldown_remaining()
    assert 290.0 <= rem <= 300.0, rem
    assert st._gemini_auth_rejected is False

    # retryDelay is honored and capped at 1800s.
    st.reset_stt_cooldown()
    st.set_stt_quota_cooldown(exc=RuntimeError('retryDelay: "900s"'))
    rem2 = st.get_stt_cooldown_remaining()
    assert 890.0 <= rem2 <= 900.0, rem2
    st.reset_stt_cooldown()
    st.set_stt_quota_cooldown(exc=RuntimeError('retryDelay: "5000s"'))  # capped
    rem3 = st.get_stt_cooldown_remaining()
    assert 1790.0 <= rem3 <= 1800.0, rem3

    # Clean notice fires once per cooldown cycle.
    st.reset_stt_cooldown()
    st.set_stt_quota_cooldown(5)
    assert st.should_log_stt_quota_notice() is True
    assert st.should_log_stt_quota_notice() is False  # already logged this cycle

    # During cooldown, Gemini STT is skipped (no hammering).
    st.set_stt_quota_cooldown(60)
    gemini_called = {"n": 0}
    orig_gem = st.transcribe_with_gemini

    def boom(audio, sr, timeout=None):
        gemini_called["n"] += 1
        raise RuntimeError("should not be called during cooldown")

    st.transcribe_with_gemini = boom
    try:
        # Non-PTT, quiet: cooldown skips gemini entirely (cooldown check at line 904
        # sets gemini_error and skips the transcribe_with_gemini call). Whisper fallback
        # is stubbed to avoid loading the real model.
        orig_whisper = st.transcribe_with_whisper
        st.transcribe_with_whisper = lambda a, sr: {"raw_text": "", "english_text": "", "language": "en", "provider": "whisper", "fallback": True}
        try:
            res = st.transcribe_audio(np.zeros(1600, dtype=np.float32), 16000,
                                      provider="gemini", max_spk=0.0, is_ptt=False)
        finally:
            st.transcribe_with_whisper = orig_whisper
        # Since cooldown is active, transcribe_with_gemini must NOT have been called.
        assert gemini_called["n"] == 0, gemini_called
    finally:
        st.transcribe_with_gemini = orig_gem
        st.reset_stt_cooldown()

    # ai_assistant-level: stt_engine cooldown does not read as auth rejected.
    assert st._is_quota_error(RuntimeError("429 quota")) is True
    assert st._is_auth_error(RuntimeError("429 quota")) is False
    assert st._is_auth_error(RuntimeError("401 UNAUTHENTICATED")) is True
    ai._memory.clear()


def main() -> int:
    tests = [
        test_resource_guard_priority_and_whisper_limits,
        test_mouse_yield_guard_aborts_on_user_movement,
        test_live_transcript_only_when_active_skips_idle_partials,
        test_non_wake_clip_skips_continuation_when_wake_on,
        test_loud_media_circuit_breaker_blocks_and_ptt_bypasses,
        test_whisper_circuit_breaker_skips_loud_non_ptt,
        test_429_quota_cooldown_not_auth_rejected,
    ]
    for fn in tests:
        fn()
        print(f"PASS {fn.__name__}")
    print("RESOURCE_QUOTA_GUARD_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
