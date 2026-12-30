"""Lazy Windows speaker playback monitor & acoustic bleed/echo guard.

Zero heavy/COM imports at module import time: `comtypes` and `pycaw` are imported
only inside `SpeakerMonitor._ensure_initialized()` when first sampled.

Protects both sides:
1. System never bothers speakers: keeps Communications ducking disabled, never
   touches master speaker volume, and mutes distracting assistant beeps when
   media is actively playing through speakers.
2. Assistant does not listen to speakers: tracks real-time Windows speaker output
   peak * volume curve (`IAudioMeterInformation` + `EndpointVolume`) so room
   acoustic bleed from music/videos is rejected before STT.
"""
from __future__ import annotations

import math
import os
import threading
import time
from typing import Any, Callable


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return max(low, min(high, float(raw)))
    except Exception:
        return default


def get_speaker_echo_mode() -> str:
    """Return 'smart' (default), 'strict', or 'off'."""
    mode = (os.getenv("SPEAKER_ECHO_MODE") or "smart").strip().lower()
    return mode if mode in ("smart", "strict", "off") else "smart"


class SpeakerMonitor:
    """Low-overhead reader for Windows default speaker peak + mute/volume state."""

    def __init__(self, refresh_interval_s: float = 6.0, poll_cache_s: float = 0.035) -> None:
        self._lock = threading.Lock()
        self._meter = None
        self._vol = None
        self._init_attempted_at = 0.0
        self._endpoint_bound_at = 0.0
        self._last_poll_at = 0.0
        self._last_level = 0.0
        self._last_raw_peak = 0.0
        self._last_volume = 0.0
        self._last_muted = False
        self._refresh_interval_s = max(1.0, float(refresh_interval_s))
        self._poll_cache_s = max(0.0, float(poll_cache_s))

    def _ensure_initialized(self, now: float) -> bool:
        if os.name != "nt":
            return False
        if (
            self._meter is not None
            and (now - self._endpoint_bound_at) < self._refresh_interval_s
        ):
            return True
        if (now - self._init_attempted_at) < 2.0 and self._meter is None:
            return False
        self._init_attempted_at = now
        try:
            import comtypes
            from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

            try:
                comtypes.CoInitialize()
            except Exception:
                pass

            dev = AudioUtilities.GetSpeakers()
            if dev is None:
                return False
            ep = getattr(dev, "_dev", dev)
            unk = ep.Activate(IAudioMeterInformation._iid_, comtypes.CLSCTX_ALL, None)
            meter = unk.QueryInterface(IAudioMeterInformation)
            vol = getattr(dev, "EndpointVolume", None)
            self._meter = meter
            self._vol = vol
            self._endpoint_bound_at = now
            return True
        except Exception:
            return self._meter is not None

    def sample(self) -> dict[str, Any]:
        """Return {'level': float, 'peak': float, 'volume': float, 'muted': bool}."""
        now = time.monotonic()
        with self._lock:
            if (now - self._last_poll_at) < self._poll_cache_s:
                return {
                    "level": self._last_level,
                    "peak": self._last_raw_peak,
                    "volume": self._last_volume,
                    "muted": self._last_muted,
                }
            if not self._ensure_initialized(now):
                return {"level": 0.0, "peak": 0.0, "volume": 0.0, "muted": False}
            try:
                peak = float(self._meter.GetPeakValue() or 0.0)
                peak = max(0.0, min(1.0, peak))
                muted = False
                vol_scalar = 1.0
                if self._vol is not None:
                    muted = bool(self._vol.GetMute())
                    vol_scalar = max(0.0, min(1.0, float(self._vol.GetMasterVolumeLevelScalar())))
                if muted or vol_scalar <= 0.005:
                    level = 0.0
                else:
                    # Scale pre-fader Windows sample peak by perceptual volume curve.
                    level = max(0.0, min(1.0, peak * (vol_scalar ** 0.55)))
                self._last_poll_at = now
                self._last_raw_peak = peak
                self._last_volume = vol_scalar
                self._last_muted = muted
                self._last_level = level
                return {
                    "level": level,
                    "peak": peak,
                    "volume": vol_scalar,
                    "muted": muted,
                }
            except Exception:
                # Re-bind cleanly next call if Windows switched default audio endpoint.
                self._meter = None
                self._vol = None
                self._last_poll_at = now
                self._last_level = 0.0
                return {"level": 0.0, "peak": 0.0, "volume": 0.0, "muted": False}

    def sample_acoustic_level(self) -> float:
        return float(self.sample().get("level") or 0.0)

    def is_speaker_playing(self, threshold: float = 0.015) -> bool:
        return self.sample_acoustic_level() >= threshold


_default_monitor: SpeakerMonitor | None = None
_monitor_lock = threading.Lock()


def get_speaker_monitor() -> SpeakerMonitor:
    global _default_monitor
    with _monitor_lock:
        if _default_monitor is None:
            _default_monitor = SpeakerMonitor()
        return _default_monitor


def should_play_assistant_beep(monitor: SpeakerMonitor | None = None) -> bool:
    """Suppress system winsound beeps when music/video is actively playing on speakers."""
    if not _env_bool("SYSTEM_BEEPS_ENABLED", True):
        return False
    if not _env_bool("DISABLE_BEEPS_ON_SPEAKER_MEDIA", True):
        return True
    mon = monitor or get_speaker_monitor()
    try:
        return not mon.is_speaker_playing(threshold=0.015)
    except Exception:
        return True


def compute_adaptive_threshold(
    base_threshold: float,
    speaker_level: float,
    mode: str | None = None,
) -> float:
    """Raise VAD start threshold gently above quiet laptop bleed during loud playback."""
    eff_mode = (mode or get_speaker_echo_mode()).strip().lower()
    spk = max(0.0, float(speaker_level or 0.0))
    if eff_mode == "off" or spk <= 0.06:
        return float(base_threshold)
    gain = _env_float("SPEAKER_BLEED_GAIN", 0.09, 0.01, 1.0)
    return min(0.25, float(base_threshold) + (spk - 0.06) * gain)


def pearson_correlation(xs: list[float], ys: list[float]) -> float:
    n = min(len(xs), len(ys))
    if n < 6:
        return 0.0
    x = xs[:n]
    y = ys[:n]
    mx = sum(x) / n
    my = sum(y) / n
    vx = sum((a - mx) ** 2 for a in x)
    vy = sum((b - my) ** 2 for b in y)
    if vx <= 1e-12 or vy <= 1e-12:
        return 0.0
    cov = sum((a - mx) * (b - my) for a, b in zip(x, y))
    return max(-1.0, min(1.0, cov / math.sqrt(vx * vy)))


def _median(vals: list[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    mid = len(s) // 2
    if len(s) % 2 == 1:
        return float(s[mid])
    return 0.5 * (s[mid - 1] + s[mid])


def compute_voiced_p90(samples: list[float]) -> float:
    """Return 90th-percentile voiced energy so trailing pauses never dilute speech RMS."""
    clean = sorted(
        max(0.0, float(v)) for v in samples if v is not None and float(v) > 1e-6
    )
    if not clean:
        return 0.0
    idx = min(len(clean) - 1, max(0, int(round(0.90 * (len(clean) - 1)))))
    return float(clean[idx])


def is_ignore_playback_chatter_enabled() -> bool:
    """Whether unaddressed background lyrics/chatter during speaker playback are ignored."""
    return _env_bool("SPEAKER_IGNORE_PLAYBACK_CHATTER", True)


def classify_playback_chatter(
    text: str,
    *,
    speaker_active: bool,
    wake_word_required: bool,
    has_wake_word: bool,
    is_command_intent: bool,
    ignore_chatter: bool | None = None,
) -> dict[str, Any]:
    """Post-STT filter: execute wake-addressed or command utterances; ignore background lyrics."""
    eff_ignore = is_ignore_playback_chatter_enabled() if ignore_chatter is None else bool(ignore_chatter)
    if not eff_ignore or not speaker_active or wake_word_required:
        return {"ignore": False, "reason": "not_applicable"}
    if has_wake_word or is_command_intent or not str(text or "").strip():
        return {"ignore": False, "reason": "wake_or_command"}
    return {"ignore": True, "reason": "playback_chatter"}


def classify_speaker_bleed(
    mic_env: list[float],
    spk_env: list[float],
    *,
    mode: str | None = None,
    base_threshold: float = 0.007,
    has_live_partial: bool = False,
    voiced_p90: float | None = None,
    bleed_baseline: float = 0.0,
    max_spk: float | None = None,
    is_ptt: bool = False,
) -> dict[str, Any]:
    """Classify whether captured mic envelope is speaker bleed vs real near-field speech.

    Loud-media circuit breaker (Phase 2): during sustained loud playback
    (max_spk >= 0.16, smart mode, not Push-to-Talk), only allow a near-field
    voice burst that is clearly above the bleed baseline AND uncorrelated with
    the speaker envelope. Everything else is blocked before STT/Whisper with
    reason ``loud_media_bleed``.
    """
    eff_mode = (mode or get_speaker_echo_mode()).strip().lower()
    n = min(len(mic_env), len(spk_env))
    if eff_mode == "off" or n == 0:
        return {
            "is_bleed": False,
            "reason": "off",
            "active_fraction": 0.0,
            "corr": 0.0,
            "mic_med": 0.0,
            "spk_med": 0.0,
            "voiced_p90": 0.0,
            "bleed_baseline": max(0.0, float(bleed_baseline or 0.0)),
        }

    pairs = [
        (float(m), float(s))
        for m, s in zip(mic_env[:n], spk_env[:n])
        if float(m) >= (base_threshold * 0.25) or float(s) >= 0.012
    ]
    if not pairs:
        return {
            "is_bleed": False,
            "reason": "empty",
            "active_fraction": 0.0,
            "corr": 0.0,
            "mic_med": 0.0,
            "spk_med": 0.0,
            "voiced_p90": 0.0,
            "bleed_baseline": max(0.0, float(bleed_baseline or 0.0)),
        }

    m_act = [p[0] for p in pairs]
    s_act = [p[1] for p in pairs]
    spk_on = [s for s in s_act if s >= 0.012]
    active_fraction = len(spk_on) / float(len(s_act))
    max_spk_env = max(s_act)
    corr = pearson_correlation(m_act, s_act)
    mic_med = _median(m_act)
    spk_med = _median(spk_on) if spk_on else 0.0
    eff_p90 = float(voiced_p90) if voiced_p90 is not None else compute_voiced_p90(m_act)
    eff_baseline = max(0.0, float(bleed_baseline or 0.0))

    effective_max_spk = (
        float(max_spk) if max_spk is not None else float(max_spk_env)
    )

    # Loud-media circuit breaker (Phase 2): during sustained loud playback
    # (max_spk >= 0.16, smart mode, not Push-to-Talk), only allow a near-field
    # voice burst that is clearly above the bleed baseline AND uncorrelated with
    # the speaker envelope. Everything else is blocked before STT/Whisper.
    if effective_max_spk >= 0.16 and not is_ptt and eff_mode == "smart":
        p90_floor = max(0.012, eff_baseline * 3.5)
        if not (eff_p90 >= p90_floor and corr < 0.30):
            return {
                "is_bleed": True,
                "reason": "loud_media_bleed",
                "active_fraction": active_fraction,
                "corr": corr,
                "mic_med": mic_med,
                "spk_med": spk_med,
                "voiced_p90": eff_p90,
                "bleed_baseline": eff_baseline,
            }

    if eff_mode == "strict":
        if active_fraction >= 0.40 and max_spk_env >= 0.018:
            return {
                "is_bleed": True,
                "reason": "strict_speaker_active",
                "active_fraction": active_fraction,
                "corr": corr,
                "mic_med": mic_med,
                "spk_med": spk_med,
                "voiced_p90": eff_p90,
                "bleed_baseline": eff_baseline,
            }
        return {
            "is_bleed": False,
            "reason": "clear",
            "active_fraction": active_fraction,
            "corr": corr,
            "mic_med": mic_med,
            "spk_med": spk_med,
            "voiced_p90": eff_p90,
            "bleed_baseline": eff_baseline,
        }

    # 'smart' mode:
    # Rule A: Live partial override -- never drop audio that already produced real speech
    # unless envelope correlation strongly matches speaker output.
    if has_live_partial and corr < 0.45:
        return {
            "is_bleed": False,
            "reason": "live_partial_speech",
            "active_fraction": active_fraction,
            "corr": corr,
            "mic_med": mic_med,
            "spk_med": spk_med,
            "voiced_p90": eff_p90,
            "bleed_baseline": eff_baseline,
        }

    # Rule B: True acoustic bleed only (no hardcoded 0.0035 floor guillotine):
    # 1. Strong positive correlation with speaker playback envelope.
    if active_fraction >= 0.40 and corr >= 0.48:
        return {
            "is_bleed": True,
            "reason": "envelope_correlated",
            "active_fraction": active_fraction,
            "corr": corr,
            "mic_med": mic_med,
            "spk_med": spk_med,
            "voiced_p90": eff_p90,
            "bleed_baseline": eff_baseline,
        }

    # 2. Flat, steady speaker bleed with zero speech burst above ambient bleed baseline.
    if active_fraction >= 0.40 and corr >= 0.25 and eff_p90 <= max(0.0006, eff_baseline * 1.35):
        return {
            "is_bleed": True,
            "reason": "steady_bleed_baseline",
            "active_fraction": active_fraction,
            "corr": corr,
            "mic_med": mic_med,
            "spk_med": spk_med,
            "voiced_p90": eff_p90,
            "bleed_baseline": eff_baseline,
        }

    return {
        "is_bleed": False,
        "reason": "near_field_speech",
        "active_fraction": active_fraction,
        "corr": corr,
        "mic_med": mic_med,
        "spk_med": spk_med,
        "voiced_p90": eff_p90,
        "bleed_baseline": eff_baseline,
    }


def is_loud_media_bleed(
    *,
    max_spk: float,
    is_ptt: bool = False,
    voiced_p90: float = 0.0,
    bleed_baseline: float = 0.0,
    corr: float = 0.0,
    mode: str | None = None,
) -> bool:
    """Convenience predicate for the loud-media circuit breaker.

    Returns True when the capture should be blocked as ``loud_media_bleed``:
    max_spk >= 0.16, smart mode, not Push-to-Talk, and the near-field voice
    burst is NOT clearly above the bleed baseline AND uncorrelated with the
    speaker envelope.
    """
    eff_mode = (mode or get_speaker_echo_mode()).strip().lower()
    if eff_mode != "smart" or is_ptt:
        return False
    if max_spk < 0.16:
        return False
    p90_floor = max(0.012, float(bleed_baseline or 0.0) * 3.5)
    return not (voiced_p90 >= p90_floor and corr < 0.30)
