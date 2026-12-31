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


def _rms_np(x: Any) -> float:
    import numpy as np

    if x.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64))))


def suppress_speaker_echo(
    mic: Any,
    spk: Any,
    sample_rate: int = 16000,
) -> tuple[Any, dict[str, Any]]:
    """Fast pure-numpy linear echo cancellation + gentle STFT spectral subtraction.

    Returns ``(cleaned_mic, info)`` where ``info`` has ``applied``,
    ``residual_ratio``, ``voice_over_media`` plus diagnostic fields
    (``residual_rms``, ``noise_floor``, ``reduction_db``, ``alpha``, ``lag_ms``).
    """
    import numpy as np

    empty_info = {"applied": False, "residual_ratio": 1.0, "voice_over_media": False}

    def _to_1d(a: Any) -> Any:
        if a is None:
            return np.zeros(0, dtype=np.float64)
        arr = np.asarray(a, dtype=np.float64)
        if arr.ndim != 1:
            arr = arr.reshape(-1)
        if not np.isfinite(arr).all():
            arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
        return arr

    spk_arr = _to_1d(spk)
    if spk_arr.size == 0 or float(np.max(np.abs(spk_arr))) < 0.01:
        return mic, dict(empty_info)

    mic_arr = _to_1d(mic)
    n = int(mic_arr.size)
    if n == 0:
        return mic, dict(empty_info)

    sr = max(1, int(sample_rate or 16000))

    # Match speaker reference to mic length: trim if longer, linear-resample if shorter.
    if spk_arr.size > n:
        spk_arr = spk_arr[:n]
    elif spk_arr.size < n:
        spk_arr = np.interp(
            np.linspace(0.0, float(spk_arr.size - 1), n, dtype=np.float64),
            np.arange(spk_arr.size, dtype=np.float64),
            spk_arr,
        )

    mic_mean = float(np.mean(mic_arr))
    mic_c = mic_arr - mic_mean
    spk_mean = float(np.mean(spk_arr))
    spk_c = spk_arr - spk_mean

    # FFT cross-correlation, lag search in [-40ms, +260ms].
    max_neg = max(1, int(round(0.040 * sr)))
    max_pos = max(1, int(round(0.260 * sr)))
    dec = 4 if n >= 4096 else 1
    if dec > 1:
        nd = n // dec
        mic_d = mic_c[: nd * dec].reshape(nd, dec).mean(axis=1)
        spk_d = spk_c[: nd * dec].reshape(nd, dec).mean(axis=1)
        neg_d = max(1, max_neg // dec)
        pos_d = max(1, max_pos // dec)
    else:
        nd = n
        mic_d = mic_c
        spk_d = spk_c
        neg_d = max_neg
        pos_d = max_pos
    fft_n = 1 << int(np.ceil(np.log2(max(2, nd + max(neg_d, pos_d) + 1))))
    mic_f = np.fft.rfft(mic_d, fft_n)
    spk_f = np.fft.rfft(spk_d, fft_n)
    xcorr = np.fft.irfft(mic_f * np.conj(spk_f), fft_n)
    lag_vals = np.arange(-neg_d, pos_d + 1, dtype=np.int64)
    lag_idx = np.mod(lag_vals, fft_n)
    coarse_lag = int(lag_vals[int(np.argmax(xcorr[lag_idx]))]) * dec

    # Refine exact lag around the coarse FFT peak via direct dot on a bounded window.
    lo_exact = max(-max_neg, coarse_lag - dec)
    hi_exact = min(max_pos, coarse_lag + dec)
    best_score = -1.0
    best_lag = coarse_lag
    for cand in range(lo_exact, hi_exact + 1):
        if cand >= 0:
            m_end = min(n, cand + 32768)
            score = float(np.dot(mic_c[cand:m_end], spk_c[: m_end - cand]))
        else:
            k = -cand
            m_end = min(n - k, 32768)
            score = float(np.dot(mic_c[:m_end], spk_c[k : k + m_end]))
        if score > best_score:
            best_score = score
            best_lag = cand
    if best_score < 0.0:
        best_lag = max(lo_exact, min(hi_exact, coarse_lag))

    # spk_aligned[t] = spk[t - best_lag]
    spk_aligned = np.zeros(n, dtype=np.float64)
    if best_lag >= 0:
        if best_lag < n:
            spk_aligned[best_lag:] = spk_c[: n - best_lag]
    else:
        shift = -best_lag
        if shift < n:
            spk_aligned[: n - shift] = spk_c[shift:]

    denom = float(np.dot(spk_aligned, spk_aligned)) + 1e-8
    alpha = float(np.dot(mic_c, spk_aligned) / denom)
    alpha = max(0.0, min(2.5, alpha))
    linear_res = mic_c - alpha * spk_aligned

    # Gentle STFT spectral subtraction (512 Hann window, 256 hop) on linear residual.
    fft_n_stft = 512
    hop = 256
    win = np.hanning(fft_n_stft + 1)[:-1].astype(np.float32)
    pad_left = hop
    pad_right = hop + hop
    src = np.pad(linear_res, (pad_left, pad_right), mode="constant")
    rem = (src.size - fft_n_stft) % hop
    if rem:
        src = np.pad(src, (0, hop - rem), mode="constant")
    n_frames = 1 + (src.size - fft_n_stft) // hop
    n_blocks = n_frames + 1
    src_blocks = src.reshape(n_blocks, hop)
    frames = np.concatenate((src_blocks[:-1], src_blocks[1:]), axis=1).astype(np.float32, copy=False)
    spec = np.fft.rfft(frames * win, axis=1)
    mag = np.abs(spec)

    # Stationary per-bin floor plus small speaker-reverb reference (kept gentle).
    if n_frames >= 4:
        k_floor = int(0.15 * (n_frames - 1))
        floor_mag = np.partition(mag, k_floor, axis=0)[k_floor]
    else:
        floor_mag = np.min(mag, axis=0)
    spk_src = np.pad(alpha * spk_aligned, (pad_left, pad_right), mode="constant")
    spilled = src.size - spk_src.size
    if spilled > 0:
        spk_src = np.pad(spk_src, (0, spilled), mode="constant")
    spk_blocks = spk_src[: src.size].reshape(n_blocks, hop)
    spk_frames = np.concatenate((spk_blocks[:-1], spk_blocks[1:]), axis=1).astype(np.float32, copy=False)
    spk_mag = np.abs(np.fft.rfft(spk_frames * win, axis=1))
    reverb_ref = 0.12 * spk_mag
    noise_mag = np.maximum(floor_mag[None, :], reverb_ref)
    gamma = 0.75
    gain = np.maximum(0.35, (mag - gamma * noise_mag) / (mag + 1e-9))
    cleaned_frames = np.fft.irfft(spec * gain, n=fft_n_stft, axis=1) * win

    # Vectorized overlap-add for 50% overlap: each 256-block gets 2 contributions.
    blocks = np.zeros((n_blocks, hop), dtype=np.float32)
    blocks[:n_frames] += cleaned_frames[:, :hop]
    blocks[1:] += cleaned_frames[:, hop:fft_n_stft]
    win_norm = float(np.mean(win[:hop] * win[:hop] + win[hop:] * win[hop:]))
    out = blocks.reshape(-1).astype(np.float64) / max(win_norm, 1e-6)
    cleaned = out[pad_left : pad_left + n] + mic_mean
    cleaned = cleaned.astype(mic_arr.dtype, copy=False)

    mic_rms = _rms_np(mic_c)
    res_rms = _rms_np(cleaned - mic_mean)
    residual_ratio = float(res_rms / (mic_rms + 1e-12))
    if mic_rms > 1e-9 and res_rms > 1e-9:
        reduction_db = float(20.0 * math.log10(mic_rms / res_rms))
    else:
        reduction_db = 0.0

    # Frame RMS stats of cleaned residual to detect surviving near-field speech.
    if n >= fft_n_stft:
        n_fr = 1 + (n - fft_n_stft) // hop
        res_c = cleaned - mic_mean
        cs = np.concatenate((np.zeros(1, dtype=np.float64), np.cumsum(res_c * res_c)))
        starts = np.arange(n_fr, dtype=np.int64) * hop
        frms = np.sqrt(np.maximum(0.0, cs[starts + fft_n_stft] - cs[starts]) / fft_n_stft)
        k_lo = int(0.10 * (n_fr - 1))
        noise_floor = max(1e-6, float(np.partition(frms, k_lo)[k_lo]))
        active_fr = frms[frms > noise_floor * 1.5]
        if active_fr.size == 0:
            residual_p90 = 0.0
        else:
            k_hi = int(0.90 * (active_fr.size - 1))
            residual_p90 = float(np.partition(active_fr, k_hi)[k_hi])
    else:
        noise_floor = max(1e-6, res_rms * 0.1)
        residual_p90 = res_rms

    bleed_ref = 0.06 * alpha * _rms_np(spk_aligned)
    voice_over_media = bool(
        residual_p90 >= max(noise_floor * 2.0, bleed_ref * 1.5)
        and residual_p90 > 1e-4
    )

    info = {
        "applied": True,
        "residual_ratio": residual_ratio,
        "voice_over_media": voice_over_media,
        "residual_rms": res_rms,
        "noise_floor": noise_floor,
        "residual_p90": residual_p90,
        "reduction_db": reduction_db,
        "alpha": alpha,
        "lag_ms": 1000.0 * best_lag / float(sr),
    }
    return cleaned, info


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
    mic_audio: Any = None,
    spk_audio: Any = None,
    sample_rate: int = 16000,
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
    cleaned_audio = mic_audio
    voice_over_media = False
    echo_info: dict[str, Any] | None = None
    echo_gate = False
    if (
        eff_mode != "off"
        and mic_audio is not None
        and spk_audio is not None
    ):
        cleaned_audio, echo_info = suppress_speaker_echo(mic_audio, spk_audio, sample_rate)
        voice_over_media = bool(echo_info.get("voice_over_media"))
        echo_gate = True
    echo_fields = {
        "cleaned_audio": cleaned_audio,
        "voice_over_media": voice_over_media,
        "echo": echo_info,
    }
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
            **echo_fields,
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
            **echo_fields,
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

    # Media-bleed gate evaluates AFTER echo subtraction: when near-field speech
    # survives (voice_over_media=True), PASS and hand back echo-cleaned audio.
    if echo_gate and eff_mode == "smart" and voice_over_media:
        return {
            "is_bleed": False,
            "reason": "voice_over_media",
            "active_fraction": active_fraction,
            "corr": corr,
            "mic_med": mic_med,
            "spk_med": spk_med,
            "voiced_p90": eff_p90,
            "bleed_baseline": eff_baseline,
            **echo_fields,
        }

    # Loud-media circuit breaker (Phase 2): during sustained loud playback
    # (max_spk >= 0.16, smart mode, not Push-to-Talk), only allow a near-field
    # voice burst that is clearly above the bleed baseline AND uncorrelated with
    # the speaker envelope. With echo audio supplied, block ONLY when
    # subtraction cancels the clip down to background noise.
    if effective_max_spk >= 0.16 and not is_ptt and eff_mode == "smart":
        if echo_gate:
            if not voice_over_media:
                return {
                    "is_bleed": True,
                    "reason": "loud_media_bleed",
                    "active_fraction": active_fraction,
                    "corr": corr,
                    "mic_med": mic_med,
                    "spk_med": spk_med,
                    "voiced_p90": eff_p90,
                    "bleed_baseline": eff_baseline,
                    **echo_fields,
                }
        else:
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
                    **echo_fields,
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
                **echo_fields,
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
            **echo_fields,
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
            **echo_fields,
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
            **echo_fields,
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
            **echo_fields,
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
        **echo_fields,
    }


def is_loud_media_bleed(
    *,
    max_spk: float,
    is_ptt: bool = False,
    voiced_p90: float = 0.0,
    bleed_baseline: float = 0.0,
    corr: float = 0.0,
    mode: str | None = None,
    mic_audio: Any = None,
    spk_audio: Any = None,
    sample_rate: int = 16000,
    voice_over_media: bool | None = None,
) -> bool:
    """Convenience predicate for the loud-media circuit breaker.

    Evaluates AFTER echo subtraction when audio is supplied: returns True only
    when subtraction cancels the clip down to background noise
    (``voice_over_media=False``). When ``voice_over_media=True`` the gate passes.
    Falls back to the envelope heuristic when no audio/echo verdict is given.
    """
    eff_mode = (mode or get_speaker_echo_mode()).strip().lower()
    if eff_mode != "smart" or is_ptt:
        return False
    if max_spk < 0.16:
        return False
    if voice_over_media is None and mic_audio is not None and spk_audio is not None:
        _, info = suppress_speaker_echo(mic_audio, spk_audio, sample_rate)
        voice_over_media = bool(info.get("voice_over_media"))
    if voice_over_media is not None:
        return not bool(voice_over_media)
    p90_floor = max(0.012, float(bleed_baseline or 0.0) * 3.5)
    return not (voiced_p90 >= p90_floor and corr < 0.30)
