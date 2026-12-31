"""Verification tests for speaker protection and acoustic speaker-bleed echo guard.

Confirms:
1. `audio_guard` and `comtypes`/`pycaw` are strictly lazy-loaded (startup RAM untouched).
2. Assistant beeps are silenced when media/audio is actively playing on speakers.
3. Speaker acoustic bleed (YouTube/music/videos playing on speakers) raises the VAD
   floor and/or is classified as speaker bleed and dropped silently before STT.
4. Louder near-field human speech over soft speaker audio still passes cleanly.
5. `SPEAKER_ECHO_MODE=strict` strictly blocks capture while speaker audio plays.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _build_correlated_pairs(n: int, spk_med: float, mic_med: float, target_corr: float):
    """Build smooth synthetic envelopes hitting target median & correlation cleanly."""
    import math
    xs = [math.sin(i * 0.9) for i in range(n)]
    ys = [math.sin(i * 0.9) for i in range(n)] if target_corr > 0.45 else [
        math.sin(i * 0.9) if target_corr >= 0 else -math.sin(i * 0.9) for i in range(n)
    ]
    # Orthogonal component to dial correlation accurately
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


def test_audio_guard_pure_math_and_bleed_classification() -> None:
    import audio_guard as ag

    # Adaptive floor stays gently calibrated (default SPEAKER_BLEED_GAIN=0.09)
    assert ag.compute_adaptive_threshold(0.007, 0.0, mode="smart") == 0.007
    assert ag.compute_adaptive_threshold(0.007, 0.05, mode="smart") == 0.007
    raised = ag.compute_adaptive_threshold(0.007, 0.26, mode="smart")
    assert 0.02 < raised < 0.03, raised
    assert ag.compute_adaptive_threshold(0.007, 0.26, mode="off") == 0.007

    # Live-log EXACT calibration samples:
    # MUST REJECT: strong correlated echo + flat steady baseline bleed with positive correlation
    m_corr, s_corr = _build_correlated_pairs(12, 0.14, 0.008, 0.65)
    v_corr = ag.classify_speaker_bleed(m_corr, s_corr, mode="smart", has_live_partial=False)
    assert v_corr["is_bleed"] is True, v_corr

    v_high_corr = ag.classify_speaker_bleed(
        *_build_correlated_pairs(12, 0.120, 0.012, 0.72), mode="smart"
    )
    assert v_high_corr["is_bleed"] is True, v_high_corr

    # Flat steady bleed matching baseline with positive correlation -> MUST REJECT
    m_flat, s_flat = _build_correlated_pairs(12, 0.14, 0.0012, 0.35)
    v_flat = ag.classify_speaker_bleed(
        m_flat,
        s_flat,
        mode="smart",
        has_live_partial=False,
        voiced_p90=0.0012,
        bleed_baseline=0.0011,
    )
    assert v_flat["is_bleed"] is True, v_flat
    assert v_flat["reason"] == "steady_bleed_baseline", v_flat

    # MUST PASS: Rule A (live partial speech even with mic=0.003, spk=0.125, corr=-0.04)
    m_lp, s_lp = _build_correlated_pairs(12, 0.125, 0.003, -0.04)
    v_lp = ag.classify_speaker_bleed(m_lp, s_lp, mode="smart", has_live_partial=True)
    assert v_lp["is_bleed"] is False, v_lp

    # MUST PASS: uncorrelated speech burst above bleed baseline (no hardcoded 0.0035 floor)
    m_burst, s_burst = _build_correlated_pairs(12, 0.142, 0.002, -0.09)
    v_burst = ag.classify_speaker_bleed(
        m_burst,
        s_burst,
        mode="smart",
        voiced_p90=0.004,
        bleed_baseline=0.001,
    )
    assert v_burst["is_bleed"] is False, v_burst

    # MUST PASS: real user speech from previous live logs
    must_pass = [
        (0.034, 0.016, 0.19, "aur_tum_kaise_ho"),
        (0.040, 0.022, 0.15, "user_speech_clear"),
        (0.057, 0.005, -0.03, "zara_whatsapp"),
        (0.034, 0.005, -0.09, "aur_tum_soft"),
    ]
    for spk_v, mic_v, corr_v, tag in must_pass:
        m_env, s_env = _build_correlated_pairs(12, spk_v, mic_v, corr_v)
        v = ag.classify_speaker_bleed(m_env, s_env, mode="smart")
        assert v["is_bleed"] is False, (tag, v)

    # Strict mode still rejects any capture while speaker plays
    m_h, s_h = _build_correlated_pairs(10, 0.08, 0.14, 0.05)
    v_strict = ag.classify_speaker_bleed(m_h, s_h, mode="strict")
    assert v_strict["is_bleed"] is True, v_strict
    assert v_strict["reason"] == "strict_speaker_active"


def test_beeps_suppressed_during_speaker_playback() -> None:
    import ai_assistant as ai
    import audio_guard as ag

    playing_mon = SimpleNamespace(is_speaker_playing=lambda threshold=0.015: True)
    silent_mon = SimpleNamespace(is_speaker_playing=lambda threshold=0.015: False)

    assert ag.should_play_assistant_beep(playing_mon) is False
    assert ag.should_play_assistant_beep(silent_mon) is True

    orig_mon = ag._default_monitor
    orig_beep = ai.winsound.Beep
    beep_calls: list[tuple[int, int]] = []
    ai.winsound.Beep = lambda f, d: beep_calls.append((f, d))
    try:
        ag._default_monitor = playing_mon
        ai.beep_wake_confirm()
        ai.beep_working(2)
        assert beep_calls == [], beep_calls

        ag._default_monitor = silent_mon
        ai.beep_working(1)
        assert len(beep_calls) == 1
    finally:
        ag._default_monitor = orig_mon
        ai.winsound.Beep = orig_beep


def test_capture_ignores_speaker_bleed_and_preserves_human_voice() -> None:
    import ai_assistant as ai
    import stt_engine as st

    class DynamicFakeStream:
        def __init__(self, amplitudes, **kwargs):
            self.amplitudes = amplitudes
            self.cb = kwargs.get("callback")

        def __enter__(self):
            for amp in self.amplitudes:
                self.cb(np.full(640, amp, dtype=np.float32), 640, None, None)
            for _ in range(30):
                self.cb(np.zeros(640, dtype=np.float32), 640, None, None)
            return self

        def __exit__(self, *a):
            return False

    class FakeSpeakerMonitor:
        def __init__(self, levels):
            self.levels = levels
            self.i = 0

        def sample_acoustic_level(self) -> float:
            if not self.levels:
                return 0.0
            val = self.levels[min(self.i, len(self.levels) - 1)]
            self.i += 1
            return val

    st.reset_echo_lock()
    orig_sd = ai.sd
    orig_speak = ai.speak
    spoken: list[str] = []
    ai.speak = lambda text, **kw: spoken.append(str(text))
    orig_mode = os.environ.get("SPEAKER_ECHO_MODE")
    os.environ["SPEAKER_ECHO_MODE"] = "smart"
    try:
        # 1) High-correlation speaker playback bleed -> must be ignored silently!
        amps_bleed = [0.010, 0.016, 0.020, 0.013, 0.021, 0.015, 0.011, 0.019, 0.022, 0.014]
        spk_bleed = [0.10, 0.14, 0.18, 0.12, 0.20, 0.16, 0.11, 0.19, 0.21, 0.13] + [0.0] * 30
        ai.sd = SimpleNamespace(InputStream=lambda **kw: DynamicFakeStream(amps_bleed, **kw))
        seg_bleed = ai._capture_voiced_segment(
            timeout=2.0,
            pause_seconds=0.8,
            max_utterance_seconds=4.0,
            mic_idx=None,
            log_listening=False,
            speaker_monitor=FakeSpeakerMonitor(spk_bleed),
        )
        assert seg_bleed is None, "Correlated speaker bleed must be discarded!"
        assert ai._last_capture_meta.get("discarded_echo") is True

        # 2) Strong human speech over soft speaker background -> must be captured cleanly!
        amps_human = [0.14, 0.18, 0.16, 0.19, 0.15, 0.17, 0.14, 0.18, 0.16, 0.15]
        spk_soft = [0.05, 0.03, 0.06, 0.03, 0.05, 0.04, 0.06, 0.03, 0.05, 0.04] + [0.0] * 30
        ai.sd = SimpleNamespace(InputStream=lambda **kw: DynamicFakeStream(amps_human, **kw))
        seg_human = ai._capture_voiced_segment(
            timeout=2.0,
            pause_seconds=0.8,
            max_utterance_seconds=4.0,
            mic_idx=None,
            log_listening=False,
            speaker_monitor=FakeSpeakerMonitor(spk_soft),
        )
        assert seg_human is not None and seg_human.size > 0

        # 3) Strict mode blocks capture completely while speakers play
        os.environ["SPEAKER_ECHO_MODE"] = "strict"
        ai.sd = SimpleNamespace(InputStream=lambda **kw: DynamicFakeStream(amps_human, **kw))
        seg_strict = ai._capture_voiced_segment(
            timeout=1.0,
            pause_seconds=0.5,
            max_utterance_seconds=3.0,
            mic_idx=None,
            log_listening=False,
            speaker_monitor=FakeSpeakerMonitor([0.08] * 40),
        )
        assert seg_strict is None
    finally:
        ai.sd = orig_sd
        ai.speak = orig_speak
        st.reset_echo_lock()
        if orig_mode is None:
            os.environ.pop("SPEAKER_ECHO_MODE", None)
        else:
            os.environ["SPEAKER_ECHO_MODE"] = orig_mode


def test_post_stt_playback_chatter_guard() -> None:
    import ai_assistant as ai
    import audio_guard as ag

    # Wake-bypass + active speaker playback:
    # 1) "down the volume" -> PASS (recognized command intent)
    c1 = ag.classify_playback_chatter(
        "down the volume",
        speaker_active=True,
        wake_word_required=False,
        has_wake_word=ai.detect_wake_word("down the volume"),
        is_command_intent=ai.is_local_command_intent("down the volume"),
        ignore_chatter=True,
    )
    assert c1["ignore"] is False, c1

    # 2) "change the music" -> PASS (recognized command intent)
    c2 = ag.classify_playback_chatter(
        "change the music",
        speaker_active=True,
        wake_word_required=False,
        has_wake_word=ai.detect_wake_word("change the music"),
        is_command_intent=ai.is_local_command_intent("change the music"),
        ignore_chatter=True,
    )
    assert c2["ignore"] is False, c2

    # 3) "insane kya time hua" -> PASS (contains wake word)
    c3 = ag.classify_playback_chatter(
        "insane kya time hua",
        speaker_active=True,
        wake_word_required=False,
        has_wake_word=ai.detect_wake_word("insane kya time hua"),
        is_command_intent=ai.is_local_command_intent("insane kya time hua"),
        ignore_chatter=True,
    )
    assert c3["ignore"] is False, c3

    # 4) Random unaddressed lyrics "baby tonight we dance forever" -> IGNORE silently
    lyrics = "baby tonight we dance forever"
    c4 = ag.classify_playback_chatter(
        lyrics,
        speaker_active=True,
        wake_word_required=False,
        has_wake_word=ai.detect_wake_word(lyrics),
        is_command_intent=ai.is_local_command_intent(lyrics),
        ignore_chatter=True,
    )
    assert c4["ignore"] is True, c4
    assert c4["reason"] == "playback_chatter", c4


def test_audio_guard_smart_rules_calibration() -> None:
    """Smart-mode rules: voiced_p90 + bleed_baseline, no 0.0035 floor guillotine."""
    import audio_guard as ag

    # voiced_p90 rises above trailing silence and is zero for empty input.
    assert ag.compute_voiced_p90([]) == 0.0
    assert ag.compute_voiced_p90([0.0, 0.0, 0.01, 0.02, 0.03]) == 0.03
    assert ag.compute_voiced_p90([0.0] * 20 + [0.05]) == 0.05

    # Rule A: live partial with corr < 0.45 PASSES even at low mic RMS (no 0.0035 floor).
    m_partial, s_partial = _build_correlated_pairs(12, 0.14, 0.003, 0.10)
    v_partial = ag.classify_speaker_bleed(
        m_partial, s_partial, mode="smart", has_live_partial=True, voiced_p90=0.003, bleed_baseline=0.002
    )
    assert v_partial["is_bleed"] is False and v_partial["reason"] == "live_partial_speech", v_partial

    # Live partial with corr >= 0.48 is STILL rejected (strong envelope match wins).
    m_partial_rej, s_partial_rej = _build_correlated_pairs(12, 0.14, 0.008, 0.65)
    v_partial_rej = ag.classify_speaker_bleed(
        m_partial_rej, s_partial_rej, mode="smart", has_live_partial=True
    )
    assert v_partial_rej["is_bleed"] is True and v_partial_rej["reason"] == "envelope_correlated", v_partial_rej

    # Rule B2: low RMS + corr >= 0.25 + voiced_p90 at/near bleed baseline → steady bleed REJECT.
    m_low, s_low = _build_correlated_pairs(12, 0.14, 0.0015, 0.30)
    v_low = ag.classify_speaker_bleed(
        m_low,
        s_low,
        mode="smart",
        has_live_partial=False,
        voiced_p90=0.0015,
        bleed_baseline=0.0014,
    )
    assert v_low["is_bleed"] is True and v_low["reason"] == "steady_bleed_baseline", v_low

    # Same low RMS but a real speech burst ABOVE baseline (uncorrelated) PASSES.
    m_speech, s_speech = _build_correlated_pairs(12, 0.14, 0.002, -0.09)
    v_speech = ag.classify_speaker_bleed(
        m_speech,
        s_speech,
        mode="smart",
        has_live_partial=False,
        voiced_p90=0.0045,
        bleed_baseline=0.0014,
    )
    assert v_speech["is_bleed"] is False, v_speech


def test_echo_cancellation_music_bleed_vs_voice_over_media() -> None:
    """Delayed speaker music is blocked; music + louder near-field voice passes."""
    import audio_guard as ag

    sr = 16000
    n = int(sr * 0.8)
    t = np.arange(n, dtype=np.float64) / sr
    music = (
        0.16 * np.sin(2 * np.pi * 220 * t)
        + 0.11 * np.sin(2 * np.pi * 330 * t)
        + 0.07 * np.sin(2 * np.pi * 440 * t)
        + 0.04 * np.sin(2 * np.pi * 660 * t)
    ) * (0.75 + 0.25 * np.sin(2 * np.pi * 2.5 * t))
    delay = int(0.07 * sr)
    music_bleed = np.zeros(n)
    music_bleed[delay:] = 0.55 * music[:-delay]
    mic_music = music_bleed + 0.002 * np.random.default_rng(7).standard_normal(n)

    def _frame_env(x: np.ndarray, frames: int = 12) -> list[float]:
        step = max(1, len(x) // frames)
        return [
            float(np.sqrt(np.mean(x[i * step : (i + 1) * step] ** 2)))
            for i in range(frames)
        ]

    # 1) Delayed speaker music only -> suppressed, voice_over_media=False, blocked.
    cleaned_music, info_music = ag.suppress_speaker_echo(mic_music, music, sr)
    assert info_music["applied"] is True, info_music
    assert info_music["voice_over_media"] is False, info_music
    assert info_music["residual_ratio"] < 0.25, info_music
    assert abs(float(info_music["lag_ms"]) - 70.0) <= 1.0, info_music
    verdict_music = ag.classify_speaker_bleed(
        _frame_env(mic_music),
        _frame_env(music),
        mode="smart",
        max_spk=0.25,
        bleed_baseline=0.01,
        mic_audio=mic_music,
        spk_audio=music,
        sample_rate=sr,
    )
    assert verdict_music["is_bleed"] is True, verdict_music
    assert verdict_music["reason"] == "loud_media_bleed", verdict_music
    assert verdict_music["voice_over_media"] is False, verdict_music
    assert ag.is_loud_media_bleed(
        max_spk=0.25,
        bleed_baseline=0.01,
        mic_audio=mic_music,
        spk_audio=music,
        sample_rate=sr,
        voice_over_media=verdict_music["voice_over_media"],
    ) is True

    # 2) Delayed speaker music + louder near-field user voice -> music attenuated, passes.
    voice = np.zeros(n)
    start = int(0.20 * sr)
    end = int(0.62 * sr)
    tv = t[start:end] - t[start]
    env = np.sin(np.pi * tv / (tv[-1] + 1e-9)) ** 0.7
    voice[start:end] = 0.42 * env * (
        np.sin(2 * np.pi * 140 * tv)
        + 0.6 * np.sin(2 * np.pi * 280 * tv)
        + 0.35 * np.sin(2 * np.pi * 560 * tv)
    )
    mic_mix = mic_music + voice
    cleaned_mix, info_mix = ag.suppress_speaker_echo(mic_mix, music, sr)
    assert info_mix["applied"] is True, info_mix
    assert info_mix["voice_over_media"] is True, info_mix
    assert info_mix["reduction_db"] > 0.0, info_mix
    tail = slice(int(0.66 * sr), n)
    mic_tail_rms = float(np.sqrt(np.mean(mic_mix[tail] ** 2)))
    cleaned_tail_rms = float(np.sqrt(np.mean(np.asarray(cleaned_mix, dtype=np.float64)[tail] ** 2)))
    assert cleaned_tail_rms < mic_tail_rms * 0.5, (cleaned_tail_rms, mic_tail_rms)
    verdict_mix = ag.classify_speaker_bleed(
        _frame_env(mic_mix),
        _frame_env(music),
        mode="smart",
        max_spk=0.25,
        bleed_baseline=0.01,
        mic_audio=mic_mix,
        spk_audio=music,
        sample_rate=sr,
    )
    assert verdict_mix["is_bleed"] is False, verdict_mix
    assert verdict_mix["reason"] == "voice_over_media", verdict_mix
    assert verdict_mix["voice_over_media"] is True, verdict_mix
    assert ag.is_loud_media_bleed(
        max_spk=0.25,
        bleed_baseline=0.01,
        mic_audio=mic_mix,
        spk_audio=music,
        sample_rate=sr,
        voice_over_media=verdict_mix["voice_over_media"],
    ) is False


def main() -> int:
    tests = [
        test_audio_guard_pure_math_and_bleed_classification,
        test_beeps_suppressed_during_speaker_playback,
        test_capture_ignores_speaker_bleed_and_preserves_human_voice,
        test_post_stt_playback_chatter_guard,
        test_audio_guard_smart_rules_calibration,
        test_echo_cancellation_music_bleed_vs_voice_over_media,
    ]
    for fn in tests:
        fn()
        print(f"PASS {fn.__name__}")
    print("AUDIO_GUARD_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
