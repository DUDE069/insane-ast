import os
import re
import sys as _sys
import atexit

import trace_logger
import resource_guard


def _enable_line_buffered_console() -> None:
    """Stream every console log line immediately (guarded for non-TTY/embedded)."""
    for _stream_name in ("stdout", "stderr"):
        try:
            _stream = getattr(_sys, _stream_name, None)
            if _stream is not None and hasattr(_stream, "reconfigure"):
                _stream.reconfigure(line_buffering=True)
        except Exception:
            pass


_enable_line_buffered_console()

if __name__ == "__main__":
    _sys.modules.setdefault("ai_assistant", _sys.modules["__main__"])

from dotenv import load_dotenv

# Fix CTranslate2/Whisper Threading Hang on Windows (Drops load time from 3 mins to 2 seconds)
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["KMP_DUPLICATE_LIB_OK"] = "TRUE"

# Load environment variables (prefer .env over stale OS env)
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"), override=True)
import subprocess
import psutil
import time
_REAL_TIME_SLEEP = time.sleep
import random
import winsound
import sounddevice as sd
import numpy as np
import pygetwindow as gw
import threading
try:
    import keyboard as kb_lib
    KEYBOARD_LIB = True
except Exception:
    KEYBOARD_LIB = False

import math
import queue as _queue
from datetime import datetime
from fuzzywuzzy import fuzz

import actions
from actions import (
    tab_control,
    start_typing_mode,
    close_active_window,
)
from llm_brain import LLMBrain, mask_api_key
from capability_intent import get_capability_reply, is_capability_question
import stt_engine
from app_registry import clean_app_target
from conversation_memory import get_conversation_memory

_last_spoken_text = ""
_last_stt_result: dict = {}
_trace_capture_turn = False
_translation_reference_source = ""
_current_lang = "en"
_startup_initialized = False
_user_speaking = False
_memory = get_conversation_memory()
_recent_turns: list[dict[str, str]] = []


def _sync_recent_turns() -> None:
    global _recent_turns
    _recent_turns = _memory.as_recent_turns(limit=12)


def clear_conversation_memory() -> None:
    global _conversation_history, _recent_turns
    _memory.clear()
    _conversation_history = []
    _recent_turns = []


def _record_turn(
    user_text: str = "",
    assistant_text: str = "",
    *,
    user_en: str = "",
    lang: str | None = None,
    route: str | None = None,
    meta: dict | None = None,
) -> None:
    u = str(user_text or "").strip()
    a = str(assistant_text or "").strip()
    if not u and not a and not route and not meta:
        return
    eff_lang = lang or _current_lang or "en"
    if u:
        _memory.begin_turn(
            user_raw=u,
            user_en=user_en or u,
            lang=eff_lang,
            route=route or "unknown",
            meta=meta,
        )
    else:
        if a:
            _memory.record_turn(assistant_reply=a, route=route or "", meta=meta, lang=eff_lang)
        elif route or meta:
            _memory.update_current_turn(route=route, meta=meta)
    _sync_recent_turns()


def is_hinglish_mode(lang: str | None = None) -> bool:
    return str(lang if lang is not None else _current_lang or "en").lower() in ("hinglish", "hi")


def say_localized(en_text: str, hi_text: str, mode: str = "normal", lang: str | None = None) -> None:
    speak(hi_text if is_hinglish_mode(lang) else en_text, mode=mode)

# =========================================================
# SILENT SUBPROCESS HELPERS (local only - never monkey-patch stdlib)
# =========================================================
CREATE_NO_WINDOW = 0x08000000


def _popen_silent(*args, **kwargs):
    if os.name == "nt":
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | CREATE_NO_WINDOW
    return subprocess.Popen(*args, **kwargs)


def _run_silent(*args, **kwargs):
    if os.name == "nt":
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | CREATE_NO_WINDOW
    return subprocess.run(*args, **kwargs)


def _start(target: str):
    """
    Silently launch an app, URL, or ms-settings: URI with no window flash.

    Handles three cases:
      1. Plain URI / protocol  (ms-settings:, calc, notepad, http://...)
         → cmd /c start "" <target>
      2. Quoted EXE path with arguments  ("C:\\path\\app.exe" --arg1 --arg2)
         → passed as a shell string so cmd interprets it correctly
      3. Bare EXE path without spaces  (C:\\path\\app.exe)
         → Popen([path]) directly
    """
    target = target.strip()
    if _consume_kill_switch_abort("open"):
        return
    _bridge_set_state("acting", speaker="none", audio_level=0.0, status_text=target[:48])

    # Case 3 — bare path, no spaces, no quotes → Popen directly
    if (not target.startswith('"') and " " not in target and
            not target.startswith("ms-") and "://" not in target):
        try:
            _popen_silent([target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except Exception:
            pass  # fall through to shell method

    # Case 1 & 2 — shell launch (handles quoted paths + args, URIs, protocols)
    _popen_silent(
        f'cmd /c start "" {target}',   # string form → shell=True parses it
        shell=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

# ========= CONFIG =========
BROWSER_PATH     = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
EDGE_PATH        = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
BRAVE_PATH       = r"C:\Users\ariya\AppData\Local\BraveSoftware\Brave-Browser\Application\brave.exe"
WAKE_WORD        = "insane"
MIC_DEVICE_INDEX = None
SAMPLE_RATE      = 16000
VOL_ANSWER       = 65
VOL_WARNING      = 80


def _pick_non_hfp_mic_index() -> int | None:
    """If default input is a Bluetooth Hands-Free mic, prefer a built-in local mic.

    Opening a Bluetooth HFP mic drops Bluetooth speakers/earbuds from A2DP
    stereo (full bass) to mono 8/16 kHz HFP call mode.
    """
    if not _env_bool("AVOID_BLUETOOTH_HFP_MIC", True):
        return None
    try:
        devices = sd.query_devices()
        default_dev = getattr(getattr(sd, "default", None), "device", None)
    except Exception:
        return None
    if not isinstance(default_dev, (list, tuple)) or not default_dev:
        return None
    def_in = default_dev[0]
    if not isinstance(def_in, int) or not (0 <= def_in < len(devices)):
        return None
    def_name = str(devices[def_in].get("name") or "")
    if not actions.is_bluetooth_hfp_device_name(def_name):
        return None

    # Prefer local built-in mic (Realtek / Microphone Array) on same hostapi first
    def_api = devices[def_in].get("hostapi")
    candidates: list[tuple[int, int]] = []
    for idx, dev in enumerate(devices):
        if int(dev.get("max_input_channels", 0)) <= 0:
            continue
        name = str(dev.get("name") or "")
        low = name.lower()
        if actions.is_bluetooth_hfp_device_name(name):
            continue
        if "sound mapper" in low or "primary sound capture" in low or "stereo mix" in low or "pc speaker" in low:
            continue
        score = 0
        if dev.get("hostapi") == def_api:
            score += 4
        if any(k in low for k in ("realtek", "microphone", "mic", "array")):
            score += 3
        candidates.append((score, idx))
    if candidates:
        candidates.sort(key=lambda item: (-item[0], item[1]))
        chosen = candidates[0][1]
        log("INFO", f"Bluetooth HFP mic '{def_name}' avoided -> using local mic [{chosen}] '{devices[chosen].get('name')}' to preserve speaker bass/stereo")
        return chosen
    return None


def get_mic_device_index() -> int | None:
    """Resolve MIC_DEVICE_INDEX from env (default None -> system default input, avoiding BT HFP)."""
    raw = os.getenv("MIC_DEVICE_INDEX", "").strip().strip('"').strip("'")
    if not raw or raw.lower() in ("none", "default", "auto", "-1"):
        return _pick_non_hfp_mic_index()
    try:
        idx = int(raw)
    except ValueError:
        log("WARN", f"Invalid MIC_DEVICE_INDEX={raw!r}; using system default.")
        return None
    if idx < 0:
        return None
    try:
        devices = sd.query_devices()
        if idx >= len(devices) or int(devices[idx].get("max_input_channels", 0)) <= 0:
            log("WARN", f"MIC_DEVICE_INDEX={idx} missing or disconnected; falling back to system default.")
            return None
    except Exception as exc:
        log("WARN", f"Audio device query failed ({exc}); falling back to system default.")
        return None
    return idx

def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")

# INSANE-ISLAND (WebSocket bridge) is the single status renderer.
INSANE_BRIDGE_ENABLED = _env_bool("INSANE_BRIDGE_ENABLED", True)

# Preset YouTube URL — plays when no song name given
YOUTUBE_PRESET_URL = "https://www.youtube.com/watch?v=jIQ0Dx-4peE&list=RDjIQ0Dx-4peE&start_radio=1"

# ========= TERMINAL LOGGER =========
_LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "insane_log.txt")
if os.path.exists(_LOG_FILE) and os.path.getsize(_LOG_FILE) > 2 * 1024 * 1024:
    os.rename(_LOG_FILE, _LOG_FILE + ".old")

_file_logger = open(_LOG_FILE, "a", encoding="utf-8", buffering=1)
_log_lock = threading.Lock()


def _close_log_file():
    global _file_logger
    try:
        with _log_lock:
            if _file_logger and not _file_logger.closed:
                _file_logger.flush()
                _file_logger.close()
    except Exception:
        pass


atexit.register(_close_log_file)


def _bridge():
    try:
        from notch_bridge import get_bridge
        return get_bridge()
    except Exception:
        return None


def _bridge_set_state(state: str, **kwargs):
    try:
        b = _bridge()
        if b is not None:
            return b.set_state(state, **kwargs)
    except Exception:
        pass
    return None


def set_error_state(message: str):
    _bridge_set_state("error", speaker="none", audio_level=0.0,
                      status_text=str(message)[:80])


def _kill_switch():
    """Lazy handle on the stdlib-only emergency kill switch module."""
    try:
        from desktop_automation import kill_switch
        return kill_switch
    except Exception:
        return None


def _consume_kill_switch_abort(source: str = "") -> bool:
    """If double-Esc abort fired, clear it, notify the notch, and block the action."""
    ks = _kill_switch()
    if ks is None:
        return False
    try:
        if not ks.is_aborted():
            return False
        ks.clear_abort()
    except Exception:
        return False
    where = f" during {source}" if source else ""
    log("ABORT", f"Kill switch active{where} - action blocked")
    set_error_state("Aborted: kill switch (double-Esc)")
    return True


_live_line_lock = threading.Lock()
_live_line_active = False
_live_line_width = 0
_live_turn_lock = threading.Lock()
_listen_turn_id = 0
_last_live_preview_by_turn: dict[int, str] = {}
_last_listen_discarded_by_echo = False
_last_capture_meta: dict[str, object] = {"turn_id": 0, "discarded_echo": False}


def _next_listen_turn_id() -> int:
    global _listen_turn_id
    with _live_turn_lock:
        _listen_turn_id += 1
        tid = _listen_turn_id
        for old_tid in list(_last_live_preview_by_turn.keys()):
            if tid - old_tid > 6:
                _last_live_preview_by_turn.pop(old_tid, None)
        return tid


def _invalidate_listen_turn_id(turn_id: int) -> None:
    global _listen_turn_id
    with _live_turn_lock:
        _listen_turn_id = max(_listen_turn_id, turn_id) + 1


def _is_listen_turn_current(turn_id: int) -> bool:
    with _live_turn_lock:
        return turn_id == _listen_turn_id


def render_live_transcript(text: str, stream=None, turn_id: int | None = None) -> None:
    """Update a single terminal line in-place with \\r + padding spaces, dropping stale turns."""
    global _live_line_active, _live_line_width
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if not clean:
        return
    with _live_turn_lock:
        if turn_id is not None and turn_id != _listen_turn_id:
            return
        active_tid = turn_id if turn_id is not None else _listen_turn_id
        _last_live_preview_by_turn[active_tid] = clean
    if len(clean) > 84:
        clean = clean[:81].rstrip() + "..."
    label = f"[LIVE] {clean}"
    out = stream if stream is not None else _sys.stdout
    with _live_line_lock:
        pad = max(0, _live_line_width - len(label))
        _live_line_width = len(label)
        _live_line_active = True
        try:
            out.write("\r" + label + (" " * pad))
            out.flush()
        except Exception:
            pass


def terminate_live_transcript(stream=None) -> None:
    """Terminate any active [LIVE] line cleanly so subsequent log lines don't garble."""
    global _live_line_active, _live_line_width
    out = stream if stream is not None else _sys.stdout
    with _live_line_lock:
        if _live_line_active:
            _live_line_active = False
            _live_line_width = 0
            try:
                out.write("\n")
                out.flush()
            except Exception:
                pass


def _mic_console(msg: str) -> None:
    """Immediate flushed console status line for live voice capture turns."""
    terminate_live_transcript()
    try:
        with _live_line_lock:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)
    except Exception:
        pass


def log(tag: str, msg: str):
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {tag.ljust(8)} {msg}"
    terminate_live_transcript()
    try:
        with _live_line_lock:
            print(line, flush=True)
    except Exception:
        pass
    try:
        with _log_lock:
            if _file_logger and not _file_logger.closed:
                _file_logger.write(line + "\n")
    except Exception:
        pass


# ========= VOLUME HELPERS =========
def get_current_volume_percent() -> int:
    val = actions.get_system_volume_percent()
    if val is not None:
        return val
    try:
        r = _run_silent(
            ["powershell", "-WindowStyle", "Hidden", "-Command",
             "[int][Math]::Round((Get-ItemPropertyValue 'HKCU:\\Software\\Microsoft\\Multimedia\\Audio' 'UserVolume') / 655.35)"],
            capture_output=True, text=True, timeout=3
        )
        v = r.stdout.strip()
        if v.lstrip("-").isdigit():
            return max(0, min(100, int(v)))
    except Exception:
        pass
    return 40

def set_system_volume_raw(percent: int):
    clamped = max(0, min(100, int(percent)))
    if not actions.set_system_volume_percent(clamped):
        log("WARN", "CoreAudio volume adjustment failed")

# ========= TTS (two-tier: edge-tts neural primary + SAPI5 worker fallback in tts_engine.py) =========
_tts_call_lock = threading.Lock()
_tts_state_lock = threading.Lock()
_tts_token = 0
_TTS_PLAY_POLL_S = 0.05
_TTS_BARGE_CHUNK_CHARS = 220


def _current_tts_token() -> int:
    with _tts_state_lock:
        return _tts_token


def _stop_active_mci_playback() -> None:
    """Best-effort stop of any currently playing winmm MCI TTS alias."""
    if os.name != "nt":
        return
    try:
        import ctypes
        import tts_engine as _te
    except Exception:
        return
    try:
        counter = int(getattr(_te, "_mci_counter", 0) or 0)
    except Exception:
        counter = 0
    if counter <= 0:
        return
    try:
        winmm = ctypes.windll.winmm
        buf = ctypes.create_unicode_buffer(256)
    except Exception:
        return
    pid = os.getpid()
    for n in range(max(1, counter - 7), counter + 1):
        try:
            winmm.mciSendStringW(f"stop insane_tts_{pid}_{n}", buf, 256, 0)
        except Exception:
            pass


def _interrupt_active_tts() -> None:
    """Barge-in: stop ongoing TTS immediately and release waiting speakers."""
    global _tts_token
    with _tts_state_lock:
        _tts_token += 1
    _stop_active_mci_playback()


def _speak_chunk_interruptible(
    chunk: str,
    chunk_tts: str | None,
    my_token: int,
    on_playback_start,
    lang: str | None,
) -> bool:
    """Play one <=~220-char TTS chunk on a cancellable worker; False on barge-in."""
    import tts_engine

    done = threading.Event()
    box: dict[str, object] = {}

    def _job() -> None:
        try:
            try:
                box["result"] = tts_engine.speak_chunks(
                    chunk,
                    lang=lang,
                    log_fn=log,
                    tts_text=chunk_tts,
                    on_playback_start=on_playback_start,
                )
            except TypeError:
                on_playback_start()
                box["result"] = tts_engine.speak_chunks(
                    chunk, lang=lang, log_fn=log, tts_text=chunk_tts
                )
        except Exception as exc:
            box["error"] = exc
        finally:
            done.set()

    worker = threading.Thread(target=_job, name="insane-tts-chunk", daemon=True)
    worker.start()
    while not done.wait(_TTS_PLAY_POLL_S):
        if _current_tts_token() != my_token:
            _stop_active_mci_playback()
            return False
    if _current_tts_token() != my_token:
        return False
    if "error" in box:
        raise box["error"]  # type: ignore[misc]
    # Preserve the original guarantee that playback-start UI fires even if
    # a mocked/older engine returns without invoking the callback.
    on_playback_start()
    return True


def _speaking_cadence_loop(stop_event: threading.Event, text: str):
    """Organic ~25Hz speaking audio_level generator (0.25..0.95 + word dips)."""
    seed = sum(ord(c) for c in text[:160]) % 997
    started = time.monotonic()
    word_period = 0.38
    while not stop_event.wait(0.04):
        t = time.monotonic() - started
        phase = (t / word_period) % 1.0
        env = 0.34 + 0.36 * abs(math.sin(t * 6.2 + seed * 0.013))
        env += 0.10 * math.sin(t * 12.7 + seed * 0.031)
        if phase > 0.84:          # brief inter-word dip
            env *= 0.45
        level = max(0.25, min(0.95, round(env, 3)))
        _bridge_set_state("speaking", speaker="assistant", audio_level=level)


def _split_tts_chunks(text: str, max_chars: int = 160) -> list[str]:
    """Split long replies into sentence-sized chunks so TTS never times out."""
    clean = re.sub(r"\s+", " ", str(text or "").replace("...", " ")).strip()
    if not clean:
        return []
    if len(clean) <= max_chars:
        return [clean]
    sentences = [s.strip() for s in re.split(r"(?<=[.!?।])\s+", clean) if s.strip()]
    chunks: list[str] = []
    current = ""
    for sent in sentences:
        if len(sent) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            words = sent.split(" ")
            part = ""
            for w in words:
                cand = f"{part} {w}".strip() if part else w
                if len(cand) <= max_chars:
                    part = cand
                else:
                    if part:
                        chunks.append(part)
                    part = w
            if part:
                chunks.append(part)
            continue
        cand = f"{current} {sent}".strip() if current else sent
        if len(cand) <= max_chars:
            current = cand
        else:
            if current:
                chunks.append(current)
            current = sent
    if current:
        chunks.append(current)
    return chunks or [clean]


def speak(text: str, mode: str = "normal", tts_text: str | None = None):
    """
    Speaks text through tts_engine (Tier 1 edge-tts neural voice with automatic
    Tier 2 SAPI5 worker fallback). Synchronizes [SPEAK] console output & Notch
    'speaking' state cleanly to Chunk 0 playback start.
    """
    global _last_spoken_text
    prefix = ""
    if mode == "warning": prefix = "WARNING "
    elif mode == "answer": prefix = "ANSWER "
    elif mode == "normal": prefix = "SPEAK "
    terminate_live_transcript()

    if not text or not text.strip():
        return
    text = text.strip().replace("...", " ").replace("  ", " ")
    _last_spoken_text = text
    try:
        trace_logger.trace("SPEAK", f"mode={mode} len={len(text)} text={text[:70]}")
    except Exception:
        pass
    _record_turn(assistant_text=text)

    stt_engine.begin_tts()
    try:
        my_token = _current_tts_token()
        with _tts_call_lock:
            if _current_tts_token() != my_token:
                return
            boost = {"answer": VOL_ANSWER, "warning": VOL_WARNING}.get(mode) if _env_bool("TTS_BOOST_VOLUME", False) else None
            original_vol = None
            if boost:
                try:
                    original_vol = get_current_volume_percent()
                    set_system_volume_raw(boost)
                    time.sleep(0.08)
                except Exception:
                    pass

            stop_cadence = threading.Event()
            cadence_thread = threading.Thread(target=_speaking_cadence_loop,
                                              args=(stop_cadence, text),
                                              name="insane-tts-cadence", daemon=True)
            started_ui = {"done": False}
            ui_lock = threading.Lock()

            def _on_playback_start() -> None:
                if _current_tts_token() != my_token:
                    return
                with ui_lock:
                    if started_ui["done"]:
                        return
                    started_ui["done"] = True
                try:
                    with _live_line_lock:
                        print(f"[{datetime.now().strftime('%H:%M:%S')}] {prefix}[SPEAK] {text}", flush=True)
                except Exception:
                    pass
                _bridge_set_state("speaking", speaker="assistant", audio_level=0.35)
                if not cadence_thread.is_alive():
                    cadence_thread.start()

            _bridge_set_state("thinking", speaker="none", audio_level=0.0, status_text="")
            try:
                import tts_engine  # ensure module loaded before chunk loop
                _ = tts_engine
                disp_chunks = _split_tts_chunks(text, max_chars=_TTS_BARGE_CHUNK_CHARS)
                tts_chunks = (
                    _split_tts_chunks(tts_text, max_chars=_TTS_BARGE_CHUNK_CHARS)
                    if tts_text else []
                )
                for idx, chunk in enumerate(disp_chunks):
                    if _current_tts_token() != my_token:
                        break
                    if tts_text and len(disp_chunks) == 1:
                        chunk_tts = tts_text
                    elif tts_chunks and idx < len(tts_chunks):
                        chunk_tts = tts_chunks[idx]
                    else:
                        chunk_tts = None
                    if not _speak_chunk_interruptible(
                        chunk, chunk_tts, my_token, _on_playback_start, _current_lang
                    ):
                        break
            finally:
                stop_cadence.set()
                try:
                    if cadence_thread.is_alive():
                        cadence_thread.join(timeout=0.2)
                except Exception:
                    pass
                _bridge_set_state("idle", speaker="none", audio_level=0.0)
                if original_vol is not None:
                    try:
                        time.sleep(0.15)
                        set_system_volume_raw(original_vol)
                    except Exception:
                        pass
    finally:
        stt_engine.end_tts()

# ========= STT ENGINE =========
# Gemini Native Audio primary + faster-whisper int8 offline fallback now live
# in stt_engine.py (lazy imports; nothing heavy loaded at startup).


# ========= STATE =========
listening_active      = True
pending_action        = None
wake_word_use_count   = 0
free_commands_left    = 0
silent_mode           = False
assistant_enabled     = True
private_mode          = False
waiting_for_reply     = False
last_question_context = ""

# When False, ALL speech passes without needing wake word (Ctrl+Shift+M)
wake_word_required = True

PRIVATE_MODE_BLOCKED = {
    "instagram": ["msedge_proxy.exe", "Instagram"],
    "signal":    ["Signal.exe", "Signal"],
    "pubg":      ["TslGame.exe", "PUBG"],
    "cs2":       ["cs2.exe", "Counter-Strike 2"],
    "csgo":      ["cs2.exe", "Counter-Strike"],
}

BLOCKED_PROCESSES = set()
for app_data in PRIVATE_MODE_BLOCKED.values():
    BLOCKED_PROCESSES.add(app_data[0].lower())

INSTAGRAM_WINDOW_KEYWORDS = ["instagram", "Instagram"]

# ========= HOTKEYS =========
_last_hotkey_state     = False
_last_toggle_time      = 0
_last_wake_toggle_time = 0
_last_priv_toggle_time = 0

# Push-to-Talk (Ctrl+Shift+Space).  One immediate listening turn that bypasses
# wake word, fullscreen auto-yield, and loud-media suppression for a single turn.
_ptt_requested = False
_ptt_active = False
_echo_wait_wake = threading.Event()
_echo_lock_logged = False
_assistant_quitting = False
PTT_HOTKEY = os.getenv("PTT_HOTKEY", "ctrl+shift+space").strip().lower()


def request_ptt():
    """Hotkey callback: flag a single Push-to-Talk turn for the main loop."""
    global _ptt_requested
    _ptt_requested = True
    _echo_wait_wake.set()


def consume_ptt() -> bool:
    """Consume and return the pending PTT request flag (main loop only)."""
    global _ptt_requested
    flag = _ptt_requested
    _ptt_requested = False
    return flag


def is_ptt_active() -> bool:
    return _ptt_active


def set_ptt_active(value: bool) -> None:
    global _ptt_active
    _ptt_active = bool(value)

def toggle_assistant():
    global assistant_enabled, listening_active, _last_toggle_time
    now = time.time()
    if now - _last_toggle_time < 1.0:
        return
    _last_toggle_time = now
    assistant_enabled = not assistant_enabled
    if assistant_enabled:
        listening_active = True
        try: winsound.Beep(1400,120); time.sleep(0.05); winsound.Beep(1600,120)
        except: pass
        log("HOTKEY", "Assistant ENABLED")
        speak("Assistant is on.")
    else:
        listening_active = False
        try: winsound.Beep(700,150); time.sleep(0.05); winsound.Beep(500,200)
        except: pass
        log("HOTKEY", "Assistant PAUSED")

def toggle_wake_word():
    """
    Ctrl+Shift+M — toggle wake word requirement ON/OFF.
    When OFF: every spoken word is processed directly — works in
    normal AND private mode. Press again to re-enable wake word.
    """
    global wake_word_required, _last_wake_toggle_time, silent_mode
    now = time.time()
    if now - _last_wake_toggle_time < 1.0:
        return
    _last_wake_toggle_time = now
    wake_word_required = not wake_word_required
    if not wake_word_required:
        silent_mode = False # Automatically break out of silent mode when wake word is disabled
    if wake_word_required:
        try: winsound.Beep(800,150); time.sleep(0.05); winsound.Beep(600,200)
        except: pass
        log("HOTKEY", "Wake word ENABLED — say insane before commands")
        speak("Wake word enabled. Say insane before commands.")
    else:
        try: winsound.Beep(1200,150); time.sleep(0.05); winsound.Beep(1400,150)
        except: pass
        log("HOTKEY", "Wake word DISABLED — speak freely")
        speak("Wake word disabled. Speak freely, no insane needed.")

def _cleanup_for_exit():
    """Close the Notch WebSocket cleanly, stop listeners and flush logs."""
    global _assistant_quitting
    _assistant_quitting = True
    _echo_wait_wake.set()
    try:
        _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
    except Exception:
        pass
    try:
        from notch_bridge import stop_bridge
        stop_bridge()
    except Exception:
        pass
    try:
        ks = _kill_switch()
        if ks is not None:
            ks.stop_kill_switch_monitor()
    except Exception:
        pass
    try:
        if KEYBOARD_LIB:
            kb_lib.unhook_all()
    except Exception:
        pass
    try:
        _close_log_file()
    except Exception:
        pass


def _exit_process(code: int = 0):
    """Process exit hook (overridable in tests)."""
    os._exit(code)


def shutdown_self(message: str | None = None,
                  exit_after: bool = True):
    """Self-exit intent: clears stale preview, speaks goodbye, exits assistant only."""
    global _assistant_quitting
    _assistant_quitting = True
    _echo_wait_wake.set()
    _invalidate_listen_turn_id(_listen_turn_id)
    _last_live_preview_by_turn.clear()
    terminate_live_transcript()
    log("SYSTEM", "Self-shutdown requested (assistant only)")
    if message is None:
        message = (
            "Ji Ariyan, Insane band kar raha hoon, phir milte hain."
            if is_hinglish_mode() else "Shutting down Insane. See you soon Ariyan."
        )
    try:
        speak(message)
    except Exception:
        pass
    time.sleep(0.1)
    _cleanup_for_exit()
    if exit_after:
        _exit_process(0)


def quit_assistant_hotkey():
    """Ctrl+Shift+Q — quit the assistant without Task Manager."""
    log("HOTKEY", "Quit hotkey — shutting down assistant")
    shutdown_self("Goodbye Ariyan. Shutting down now.")

def check_hotkey():
    global _last_hotkey_state
    if not KEYBOARD_LIB:
        return
    try:
        current = kb_lib.is_pressed("ctrl+shift+i")
        if current and not _last_hotkey_state:
            toggle_assistant()
        _last_hotkey_state = current
    except Exception:
        pass

# ========= PRIVATE MODE =========
def toggle_private_mode():
    global private_mode, _last_priv_toggle_time
    now = time.time()
    if now - _last_priv_toggle_time < 1.0:
        return
    _last_priv_toggle_time = now
    private_mode = not private_mode
    if private_mode:
        try:
            winsound.Beep(800,100); time.sleep(0.05)
            winsound.Beep(800,100); time.sleep(0.05)
            winsound.Beep(800,100)
        except: pass
        log("HOTKEY", "PRIVATE MODE ON")
        speak("Private mode enabled. Restricted apps are now blocked.")
    else:
        try: winsound.Beep(1200,150)
        except: pass
        log("HOTKEY", "PRIVATE MODE OFF")
        speak("Private mode disabled. All apps are accessible.")

_last_private_enforce = 0.0
_PRIVATE_ENFORCE_INTERVAL = 20.0


def enforce_private_mode():
    global _last_private_enforce
    if not private_mode:
        return
    now = time.monotonic()
    if now - _last_private_enforce < _PRIVATE_ENFORCE_INTERVAL:
        return
    _last_private_enforce = now
    for proc in psutil.process_iter(["name","pid"]):
        try:
            pname = proc.info["name"].lower()
            if pname in BLOCKED_PROCESSES:
                proc.kill()
                log("WARN", f"Private mode: killed {proc.info['name']}")
        except Exception:
            pass
    for kw in INSTAGRAM_WINDOW_KEYWORDS:
        try:
            actions.close_windows_by_title(kw, skip_titles=("insane", "python", "cmd", "powershell", "windows terminal"))
        except Exception:
            pass

# Register hotkeys once per process
def _register_hotkeys_once() -> None:
    if KEYBOARD_LIB:
        try:
            kb_lib.add_hotkey("ctrl+shift+i", toggle_assistant)
            kb_lib.add_hotkey("ctrl+shift+p", toggle_private_mode)
            kb_lib.add_hotkey("ctrl+shift+m", toggle_wake_word)
            kb_lib.add_hotkey("ctrl+shift+q", quit_assistant_hotkey)
            kb_lib.add_hotkey(PTT_HOTKEY, request_ptt)
            log(
                "HOTKEY",
                f"I=toggle | P=private | M=wake word | Q=quit | {PTT_HOTKEY}=push-to-talk",
            )
        except Exception as e:
            log("WARN", f"Hotkey registration failed: {e}. Run as administrator.")
    else:
        log("WARN", "keyboard library not found. Run: pip install keyboard")

# ========= CONFIRMATION =========

# ─────────────────────────────────────────────────────────────────
# CONVERSATION CONTEXT SYSTEM
#
# Problem: When the assistant asks a question (confirmation, follow-up,
# or Gemini says "What do you mean?"), the user's reply hits the main
# loop as a brand-new command.  Without a wake word it gets ignored.
#
# Fix: A lightweight context stack.
#   • push_context(tag, callback)  — register that we are waiting for
#     a reply.  The main loop sees this, marks the next input as
#     auto-pass, then calls callback(user_reply).
#   • pop_context()                — called after reply is consumed.
#   • ask_confirmation / ask_and_wait now use the SAME listen_once()
#     call they always did (no change there) but they also set the
#     context so if the user pauses and re-speaks, the loop catches it.
# ─────────────────────────────────────────────────────────────────

import threading as _threading

_context_lock     = _threading.Lock()
_pending_context  = None   # dict: {tag, callback, expires_at}

def push_context(tag: str, callback, timeout_secs: int = 12):
    """
    Register that the assistant is waiting for a reply.
    tag      – short label for logging ("confirm", "followup", etc.)
    callback – function(user_reply: str) called when reply arrives
    """
    global _pending_context
    with _context_lock:
        _pending_context = {
            "tag":        tag,
            "callback":   callback,
            "expires_at": time.time() + timeout_secs,
        }
    log("INFO", f"Context pushed: [{tag}] (expires in {timeout_secs}s)")

def pop_context() -> dict | None:
    """Remove and return the current context, or None if expired/empty."""
    global _pending_context
    with _context_lock:
        ctx = _pending_context
        if ctx and time.time() > ctx["expires_at"]:
            _pending_context = None
            log("INFO", f"Context [{ctx['tag']}] expired — cleared")
            return None
        _pending_context = None
    return ctx

def has_pending_context() -> bool:
    with _context_lock:
        return (_pending_context is not None and
                time.time() <= _pending_context["expires_at"])


import queue as _queue

_awaiting_confirmation = False
_text_confirm_queue: "_queue.Queue[str]" = _queue.Queue(maxsize=8)
_command_exec_lock = _threading.RLock()
_text_dispatch_tls = _threading.local()


def _in_text_dispatch() -> bool:
    """True while executing a typed/Command Bar command (must never wait on mic/VAD)."""
    return int(getattr(_text_dispatch_tls, "depth", 0) or 0) > 0


def _pop_text_confirm_nowait() -> str:
    try:
        return str(_text_confirm_queue.get_nowait() or "").strip().lower()
    except Exception:
        return ""


def _drain_text_confirm_queue() -> None:
    while not _text_confirm_queue.empty():
        try:
            _text_confirm_queue.get_nowait()
        except Exception:
            break


def ask_confirmation(question: str) -> bool:
    """Ask yes/no and accept EITHER voice OR typed y/yes/n/no confirmation cleanly."""
    global _awaiting_confirmation
    _awaiting_confirmation = True
    try:
        if is_hinglish_mode():
            speak(f"{question} Confirm karne ke liye haan ya yes bolo (ya Command box mein y likhein), cancel ke liye no bolo.")
        else:
            speak(f"{question} Say yes to confirm (or type y) or no to cancel.")

        _yes_exact = {"y", "yes", "yeah", "yep", "confirm", "sure", "ok", "okay", "haan", "han", "ji"}
        _yes_tokens = ("yes", "yeah", "yep", "confirm", "sure", "okay",
                       "do it", "go ahead", "haan", "ji haan", "bilkul", "bhej do", "kar do")
        _no_exact = {"n", "no", "nope", "cancel", "stop", "nahi", "na"}
        _no_tokens = ("nope", "cancel", "stop", "nahi", "mat karo", "mat bhejo", "don't")

        def _check_reply(resp: str) -> bool | None:
            r = re.sub(r"[.,!?;:]+", " ", str(resp or "").lower()).strip()
            if not r:
                return None
            if r in _no_exact or any(w in r.split() for w in _no_exact) or any(w in r for w in _no_tokens):
                say_localized("Cancelled.", "Cancel kar diya.", mode="normal")
                return False
            if r in _yes_exact or any(w in r.split() for w in _yes_exact) or any(w in r for w in _yes_tokens):
                return True
            return None

        text_ans = _pop_text_confirm_nowait()
        if text_ans:
            response = text_ans
        elif _in_text_dispatch():
            response = ""
        else:
            response = listen_once(timeout=7).lower().strip()
        if not response:
            response = _pop_text_confirm_nowait()
        log("HEARD", f"Confirmation inline: '{response}'")

        verdict = _check_reply(response)
        if verdict is not None:
            return verdict

        say_localized("Sorry, say yes or no.", "Sorry, haan ya na bolo.")
        text_ans2 = _pop_text_confirm_nowait()
        if text_ans2:
            response2 = text_ans2
        elif _in_text_dispatch():
            response2 = ""
        else:
            response2 = listen_once(timeout=6).lower().strip()
        if not response2:
            response2 = _pop_text_confirm_nowait()
        log("HEARD", f"Confirmation retry: '{response2}'")
        verdict2 = _check_reply(response2)
        if verdict2 is not None:
            return verdict2
        say_localized("Cancelled for safety.", "Safety ke liye cancel kar diya.")
        return False
    finally:
        _awaiting_confirmation = False
        _drain_text_confirm_queue()


def ask_and_wait(question: str, timeout: int = 10) -> str:
    """
    Ask a question and wait for reply.
    Sets waiting_for_reply so the main loop auto-passes the answer,
    AND does an inline listen so callers get the result immediately.
    """
    global waiting_for_reply, last_question_context
    speak(question)
    waiting_for_reply     = True
    last_question_context = question

    response = "" if _in_text_dispatch() else listen_once(timeout=timeout)

    waiting_for_reply     = False
    last_question_context = ""
    if response:
        log("HEARD", f"Reply to '{question[:40]}': '{response}'")
    return response.lower().strip()


def handle_gemini_question_response(reply_text: str):
    """
    Called by the main loop when the assistant got a reply from the user
    to a question Insane asked (e.g. "What do you mean?").
    Sends the reply back to Gemini with the original context attached.
    """
    ctx = _last_ai_question.get("question", "")
    full_input = f"{ctx} — user replied: {reply_text}" if ctx else reply_text
    log("ACTION", f"Gemini follow-up: '{full_input}'")
    answer = ask_gemini(full_input)
    if answer:
        speak(answer, mode="answer")
        # If Gemini STILL asks a question, push context again
        if answer.strip().endswith("?"):
            _last_ai_question["question"] = answer
            push_context("gemini_followup", handle_gemini_question_response, timeout_secs=15)
        else:
            _last_ai_question.clear()
    else:
        speak("Sorry, I could not process that.", mode="warning")
        _last_ai_question.clear()

_last_ai_question: dict = {}   # {"question": "..."} when Insane asked something

# ========= APP REGISTRY (single source of truth: app_registry.py) =========
from app_registry import (APP_REGISTRY, APP_ALIASES, PROTECTED, canonicalize_app_name,
                          parse_open_command, resolve_and_open_app)

# ========= SMART APP OPEN/CLOSE =========
def smart_open_app(name: str, prefer: str = "auto", speak_unresolved: bool = True) -> bool:
    canonical = canonicalize_app_name(name)
    raw_check = f"{name} {canonical}".lower()
    if private_mode:
        for blocked_name in PRIVATE_MODE_BLOCKED:
            if blocked_name in raw_check:
                _memory.update_current_turn(route="error", meta={"error": f"{blocked_name} blocked in private mode", "failed_cmd": f"open {name}"})
                _sync_recent_turns()
                say_localized(
                    f"Sorry, {blocked_name.title()} is blocked in private mode.",
                    f"Sorry, private mode mein {blocked_name.title()} blocked hai.",
                    mode="warning",
                )
                return True
    beep_working(2)
    log("ACTION", f"Opening '{name}' -> '{canonical}' (prefer={prefer})")
    result = resolve_and_open_app(canonical, prefer=("web" if prefer == "web" else "auto"))
    if not result.get("installed") and result.get("kind") == "unresolved" and not speak_unresolved:
        return False
    display = result.get("display_name") or name.title()
    if is_hinglish_mode():
        if result.get("installed"):
            spoken = f"{display} khol raha hoon."
        elif result.get("kind") == "website":
            spoken = f"{display} app nahi mila, website khol raha hoon."
        else:
            spoken = f"{display} installed nahi mila."
    else:
        spoken = result.get("spoken") or f"Could not open {name}."
    if result.get("installed") or result.get("kind") == "website":
        _memory.update_current_turn(route=f"open_app:{canonical}", meta={"app": canonical})
    else:
        _memory.update_current_turn(route="error", meta={"error": spoken, "failed_cmd": f"open {name}"})
    _sync_recent_turns()
    log("ACTION", f"Launcher tier={result.get('tier')} kind={result.get('kind')} "
                  f"installed={result.get('installed')} target={result.get('target')}")
    speak(spoken)
    return True

_FUZZY_OPEN_VERBS = {
    "open", "opn", "opne", "opem", "openu", "openi", "oopen", "oopn",
    "ope", "oop", "launch", "start", "run", "kholo", "khol", "kholdo", "chalu",
}


def _looks_like_fuzzy_open_verb(token: str) -> bool:
    t = re.sub(r"[^a-z]", "", str(token or "").lower())
    if not t:
        return False
    if t in _FUZZY_OPEN_VERBS:
        return True
    if t.startswith("open") and len(t) <= 8:
        return True
    if t.startswith("opn") and len(t) <= 6:
        return True
    return False


def _resolve_known_app_fuzzy(target: str) -> str | None:
    """Resolve a possibly clipped app target to a known registry canonical key."""
    import difflib

    t = re.sub(r"[^\w\s]", " ", str(target or "").lower())
    t = re.sub(r"\s+", " ", t).strip()
    if not t:
        return None
    canon = canonicalize_app_name(t)
    if canon in APP_REGISTRY:
        return canon
    compact = re.sub(r"[^a-z0-9]", "", t)
    if not compact:
        return None
    candidates: list[tuple[str, str]] = []
    for canonical, aliases in APP_ALIASES.items():
        if canonical in APP_REGISTRY:
            key = re.sub(r"[^a-z0-9]", "", canonical.lower())
            if key:
                candidates.append((key, canonical))
        for alias in aliases:
            key = re.sub(r"[^a-z0-9]", "", str(alias).lower())
            if key:
                candidates.append((key, canonical))
    for key, canonical in candidates:
        if compact == key:
            return canonical
    if len(compact) < 4:
        return None
    best_app = None
    best_ratio = 0.0
    for key, canonical in candidates:
        if abs(len(key) - len(compact)) > 5:
            continue
        r = difflib.SequenceMatcher(None, compact, key).ratio()
        if r > best_ratio:
            best_ratio = r
            best_app = canonical
    if best_app and best_ratio >= 0.84:
        return best_app
    return None


def _match_fuzzy_open_app(raw_text: str) -> str | None:
    """Catch garbled open-app commands (e.g. 'o penu whatsapp') offline.

    Runs before Gemini/intent repair so fuzzy launcher phrases route straight
    to the local app opener instead of chat/settings fallback.
    """
    low = re.sub(r"[^\w\s]", " ", str(raw_text or "").lower())
    low = re.sub(r"\bo\s+pen", "open", low)
    low = re.sub(r"\bop\s+en", "open", low)
    tokens = [w for w in low.split() if w]
    if not tokens:
        return None
    if re.search(
        r"(?:^|\b)(?:don'?t|dont|do\s+not|never|mat|nahi|nhi|not)\s+(?:\w+\s+){0,2}"
        r"(?:open|openu|kholo|khol|launch|start|run)\b",
        low,
    ):
        return None
    if any(x in low for x in ("matlab", "meaning", "what does", "kya hota", "ka matlab")):
        return None
    lead_fillers = {"insane", "hey", "ok", "okay", "please", "zara", "bro", "bhai", "boss"}
    while tokens and tokens[0] in lead_fillers:
        tokens.pop(0)
    if len(tokens) < 2:
        return None
    target_tokens: list[str] | None = None
    if _looks_like_fuzzy_open_verb(tokens[0]):
        target_tokens = tokens[1:]
    elif len(tokens) >= 3 and _looks_like_fuzzy_open_verb(tokens[0] + tokens[1]):
        target_tokens = tokens[2:]
    elif _looks_like_fuzzy_open_verb(tokens[-1]):
        target_tokens = tokens[:-1]
    if not target_tokens:
        return None
    target_fillers = {
        "the", "my", "app", "application", "please", "now", "karo", "kar",
        "do", "de", "dena", "kholo", "khol", "open", "launch", "start", "run",
        "u", "window", "tab",
    }
    cleaned = [w for w in target_tokens if w not in target_fillers]
    if not cleaned or len(cleaned) > 4:
        return None
    return _resolve_known_app_fuzzy(" ".join(cleaned))


def _open_url(url: str, browser: str = "chrome"):
    if browser == "brave":   path = BRAVE_PATH
    elif browser == "edge":  path = EDGE_PATH
    else:                    path = BROWSER_PATH
    try:
        if os.path.exists(path): _popen_silent([path, url])
        else: _start(url)
    except: _start(url)

def _handle_close_active_window():
    """Close ONLY the current foreground window, guarding shell/notch windows."""
    log("ACTION", "Active-window close intent")
    res = close_active_window(dry_run=False)
    kind = res.get("kind")
    log("ACTION", f"Active window close -> ok={res.get('ok')} kind={kind} "
                  f"proc={res.get('process')} class={res.get('class')} title={res.get('title')!r}")
    if res.get("ok"):
        _memory.update_current_turn(route="close_active_window")
        _sync_recent_turns()
        say_localized("Closing the current window.", "Current window band kar raha hoon.")
    elif kind == "guarded":
        _memory.update_current_turn(route="error", meta={"error": "Window close guarded"})
        _sync_recent_turns()
        say_localized("I can't close that window.", "Ye window band nahi kar sakta.", mode="warning")
    else:
        _memory.update_current_turn(route="error", meta={"error": "Could not close active window"})
        _sync_recent_turns()
        say_localized("I could not close the current window.", "Current window band nahi ho paya.", mode="warning")


_DUMMY_CLOSE_TARGETS = {
    "this", "it", "that", "isko", "ise", "current", "active", "karan", "ye", "yeh", "window",
}


def smart_close_app(name: str):
    raw_tok = re.sub(r"\s+", " ", str(name or "")).strip().lower()
    if raw_tok in _DUMMY_CLOSE_TARGETS or re.sub(r"\b(the|my|window)\b", "", raw_tok).strip() in _DUMMY_CLOSE_TARGETS:
        _handle_close_active_window()
        return
    name = clean_app_target(name)
    if name in _DUMMY_CLOSE_TARGETS:
        _handle_close_active_window()
        return
    if name:
        name = canonicalize_app_name(name)
    if not name:
        speak("Which app should I close?", mode="warning"); return
    entry = APP_REGISTRY.get(name)
    if not entry:
        best, best_score = None, 0
        for key in APP_REGISTRY:
            s = fuzz.ratio(name, key)
            if s > best_score: best_score = s; best = key
        if best_score >= 65:
            entry = APP_REGISTRY[best]; name = best
        else:
            _memory.update_current_turn(route="error", meta={"error": f"App {name} not found", "failed_cmd": f"close {name}"})
            _sync_recent_turns()
            speak(f"I could not find {name} to close.", mode="warning"); return
    _memory.update_current_turn(route=f"close_app:{name}", meta={"app": name})
    _sync_recent_turns()
    beep_working(2)
    log("ACTION", f"Closing '{name}'")
    closed = False
    if "window" in entry:
        if actions.close_windows_by_title(
            entry["window"],
            skip_titles=("insane", "python", "cmd", "powershell", "windows terminal"),
        ) > 0:
            closed = True
    if "process" in entry and entry["process"].lower() not in PROTECTED:
        proc = entry["process"]
        if actions.terminate_process_by_name(proc, protected=PROTECTED):
            closed = True
        r3 = _run_silent(f'taskkill /F /IM "{proc}" /T', shell=True, capture_output=True, text=True)
        if "SUCCESS" in r3.stdout or "success" in r3.stdout.lower(): closed = True
    if not closed and "window" in entry:
        try:
            for w in gw.getAllWindows():
                if entry["window"].lower() in w.title.lower() and w.visible:
                    w.close(); closed = True
        except Exception as e: log("ERROR", f"pygetwindow: {e}")
    if is_hinglish_mode():
        speak(f"{name.title()} band kar diya hai." if closed else f"{name.title()} band nahi ho paya.",
              mode="normal" if closed else "warning")
    else:
        speak(f"Closed {name.title()}." if closed else f"Could not close {name.title()}.",
              mode="normal" if closed else "warning")

# ========= WINDOW SWITCHER =========
WINDOW_ALIASES = {
    "whats":"whatsapp","wa":"whatsapp","wapp":"whatsapp",
    "gram":"instagram","insta":"instagram","ig":"instagram",
    "disc":"discord","dc":"discord","dsc":"discord",
    "tele":"telegram","tg":"telegram","tel":"telegram",
    "fb":"facebook","face":"facebook","fbook":"facebook",
    "twit":"twitter","tweet":"twitter","tw":"twitter",
    "zoom":"zoom","meet":"google meet",
    "chrome":"chrome","browser":"chrome","goog":"chrome",
    "edge":"edge","msedge":"edge",
    "brave":"brave","brav":"brave","brv":"brave",
    "firefox":"firefox","fox":"firefox","moz":"firefox",
    "opera":"opera","opr":"opera",
    "spot":"spotify","music":"spotify","spt":"spotify",
    "yt":"youtube","tube":"youtube","ytube":"youtube",
    "netflix":"netflix","nflx":"netflix",
    "vlc":"vlc",
    "vs":"visual studio code","code":"visual studio code",
    "vscode":"visual studio code","vsc":"visual studio code",
    "studio":"android studio","pycharm":"pycharm",
    "jupyter":"jupyter","post":"postman","git":"github desktop",
    "word":"word","msword":"word","doc":"word",
    "excel":"excel","sheet":"excel","xls":"excel",
    "ppt":"powerpoint","slides":"powerpoint",
    "one":"onenote","note":"onenote",
    "explorer":"file explorer","files":"file explorer","folder":"file explorer",
    "task":"task manager","tasks":"task manager","taskman":"task manager",
    "paint":"paint","notes":"notepad","txt":"notepad",
    "calc":"calculator","math":"calculator",
    "cmd":"command prompt","terminal":"windows terminal",
    "ps":"powershell","settings":"settings","setting":"settings",
    "control":"control panel",
    "cs":"counter-strike 2","cs2":"counter-strike 2",
    "pubg":"pubg","steam":"steam","roblox":"roblox","xbox":"xbox",
}

def switch_to_window(keyword: str) -> bool:
    kw = keyword.lower().strip()
    kw = WINDOW_ALIASES.get(kw, kw)
    for app_name, entry in APP_REGISTRY.items():
        if fuzz.ratio(kw, app_name) >= 75 and "window" in entry:
            kw = entry["window"].lower(); break
    all_wins = gw.getAllWindows()
    best_win, best_score = None, 0
    for win in all_wins:
        if not win.title: continue
        title = win.title.lower()
        score = 100 if kw in title else fuzz.partial_ratio(kw, title)
        if win.visible: score = min(100, score + 5)
        if score > best_score: best_score = score; best_win = win
    if best_win and best_score >= 55:
        try:
            log("ACTION", f"Switching to: '{best_win.title}' (score={best_score})")
            actions.activate_window(best_win)
            time.sleep(0.15)
            return True
        except Exception as e:
            log("ERROR", f"Switch: {e}")
            try:
                import pyautogui
                pyautogui.hotkey("alt","tab"); time.sleep(0.3); return True
            except: return False
    return False

def switch_previous_window():
    try:
        import pyautogui
        pyautogui.hotkey("alt","tab"); time.sleep(0.2)
        log("ACTION","Switched to previous window"); return True
    except: return False

# ========= SEARCH CLEANER =========
def clean_search_query(raw: str) -> str:
    """
    Two-pass clean:
    Pass 1 — strip browser suffix from END first ("in chrome", "on google" etc.)
    Pass 2 — strip search verb from START ("search for", "can you find" etc.)
    Guarantees "search for wikipedia in chrome" → "wikipedia"
    """
    q = raw.lower().strip()
    for prefix in ("insane, ","insane,","insane "):
        if q.startswith(prefix): q = q[len(prefix):].strip()

    browser_suffixes = sorted([
        "on microsoft edge","on google chrome","on brave browser",
        "on chrome","on google","on edge","on bing","on youtube","on firefox","on opera","on brave",
        "in chrome","in google","in edge","in bing","in youtube","in firefox","in opera","in brave",
        "in microsoft edge","using chrome","using edge","using google","using brave","using firefox",
        "on the browser","in the browser","on browser","in browser",
    ], key=len, reverse=True)
    for suffix in browser_suffixes:
        if q.endswith(" " + suffix) or q == suffix:
            q = q[:-(len(suffix))].strip(); break

    search_prefixes = sorted([
        "can you please search for","can you please search",
        "could you please search for","could you please search",
        "please search for","please search",
        "can you search for","can you search",
        "could you search for","could you search",
        "can you find me","can you find",
        "please find me","please find",
        "i want to search for","i want to find","i need to find",
        "search for","search about","search",
        "find me","find","look up for","look up","look for",
        "google for","google","bing for","bing",
        "show me","tell me about","i want to know about","i want to know",
    ], key=len, reverse=True)
    for phrase in search_prefixes:
        if q.startswith(phrase + " "): q = q[len(phrase):].strip(); break
        if q == phrase: q = ""; break

    return q.strip(".,?!;: ").strip()

def search_in_browser(query: str, browser: str = "chrome", speak_confirmation: bool = True):
    import urllib.parse
    beep_working(1)
    clean = clean_search_query(query) or query
    log("ACTION", f"Search: '{clean}' in {browser}")
    qe = urllib.parse.quote_plus(clean)
    if browser == "edge":   url = f"https://www.bing.com/search?q={qe}";                   path = EDGE_PATH;    name = "Edge"
    elif browser == "brave":url = f"https://www.google.com/search?q={qe}";                 path = BRAVE_PATH;   name = "Brave"
    elif browser == "youtube":url = f"https://www.youtube.com/results?search_query={qe}";  path = BROWSER_PATH; name = "YouTube"
    else:                    url = f"https://www.google.com/search?q={qe}";                path = BROWSER_PATH; name = "Google"
    try:
        if os.path.exists(path): _popen_silent([path, url])
        else: _start(url)
    except: _start(url)
    time.sleep(1.5)
    actions.maximize_active_window()
    if speak_confirmation:
        speak(f"Searching {clean} on {name}.")

# ========= YOUTUBE PLAY =========
def youtube_play_song(query: str):
    """
    Play on YouTube in Brave.

    Named song  → opens YouTube search results in Brave, then uses
                  pyautogui to click the very first video result.
    No name     → opens YOUTUBE_PRESET_URL directly in Brave (auto-plays).

    Auto-click strategy:
      1. Wait for page to load (4s)
      2. Maximize window
      3. Move mouse to the first video thumbnail area (~center-left of page)
         using a known YouTube search results layout coordinate, then click.
         Falls back to Tab x3 + Enter if the coordinate click misses.
    """
    query = clean_search_query(query).strip()

    if query:
        log("ACTION", f"YouTube search Brave: '{query}'")
        speak(f"Playing {query} on YouTube.")
        url = f"https://www.youtube.com/results?search_query={query.replace(' ', '+')}"
        open_search = True
    else:
        log("ACTION", f"YouTube preset: {YOUTUBE_PRESET_URL}")
        speak("Playing your preset song on YouTube.")
        url = YOUTUBE_PRESET_URL
        open_search = False

    try:
        if os.path.exists(BRAVE_PATH):
            _popen_silent([BRAVE_PATH, url])
        else:
            log("WARN", "Brave not found — fallback")
            _start(url)
    except Exception as e:
        log("ERROR", f"youtube_play_song: {e}")
        _start(url)

    # Give the browser time to load
    time.sleep(4.0)
    actions.maximize_active_window()
    time.sleep(0.5)

    if open_search:
        # ── Strategy: click first video result ──────────────────────────
        # YouTube search results: first video thumbnail is always near the
        # top-left of the results column.  We use Tab navigation which is
        # the most reliable across all screen resolutions.
        # Tab 1-2 skips the header bar, Tab 3+ reaches the first result.
        try:
            import pyautogui
            # Click the page body first so keyboard focus is in the browser
            screen_w, screen_h = pyautogui.size()
            # Click center of screen to focus the browser window
            pyautogui.click(screen_w // 2, screen_h // 2)
            time.sleep(0.3)
            # Press Escape to close any popups / cookie banners
            pyautogui.press("escape")
            time.sleep(0.2)
            # Tab through the page until we reach the first video link.
            # YouTube search: first focusable video is typically ~3-4 tabs
            # from page top.  We do 3 tabs then keep trying Enter until
            # something plays (fallback after 7 tries).
            for _ in range(3):
                pyautogui.press("tab")
                time.sleep(0.15)
            pyautogui.press("enter")
            log("ACTION", "Clicked first YouTube result via Tab+Enter")
        except Exception as e:
            log("ERROR", f"YouTube auto-click failed: {e}")

# ========= SYSTEM CONTROL / AUTOMATION / RELAY / CLOUD (command_handlers.py) =========
from command_handlers import (
    adjust_brightness,
    battery_monitor,
    cancel_shutdown,
    control_airplane_mode,
    control_bluetooth,
    control_mute,
    control_wifi,
    device_sleep,
    enable_battery_saver,
    get_battery_percent,
    get_latest_news,
    handle_active_media_toggle,
    handle_cloud_command,
    handle_desktop_automation,
    handle_ecosystem_command,
    handle_file_explorer_command,
    handle_guide_annotate_command,
    handle_messaging_command,
    handle_narrated_message_check,
    handle_notification_recall,
    handle_relay_command,
    handle_system_admin_command,
    handle_system_control_command,
    handle_watcher_command,
    handle_web_intel_command,
    is_desktop_automation_active,
    is_notification_recall_command,
    immediate_restart,
    immediate_shutdown,
    maximize_active_window,
    media_action,
    parse_duration_seconds,
    schedule_restart,
    schedule_shutdown,
    set_alarm,
    set_brightness,
    set_timer,
    set_volume,
    toggle_night_mode,
)

# ========= BEEPS =========
def _allow_assistant_beep() -> bool:
    try:
        import audio_guard
        return audio_guard.should_play_assistant_beep()
    except Exception:
        return True


def beep_wake_confirm():
    if not _allow_assistant_beep():
        return
    try: winsound.Beep(1200,150); time.sleep(0.05); winsound.Beep(1200,150)
    except: pass

def beep_working(times=2):
    if not _allow_assistant_beep():
        return
    try:
        for _ in range(times): winsound.Beep(900,120); time.sleep(0.04)
    except: pass

# ========= HINDI MAP =========
HINDI_MAP = {
    "open":               ["kholo","kholdo","khol do","khol","chalu karo","chala do","start karo","open karo","chalao","dikha"],
    "close":              ["band karo","band kar","bandh karo","hatao","hata do","close karo","exit karo"],
    "turn on wifi":       ["wifi on karo","wifi on","wi-fi on karo","internet on karo","wifi lagao","wifi chalu karo"],
    "turn off wifi":      ["wifi off karo","wifi off","wi-fi off karo","internet off karo","wifi band karo"],
    "turn on bluetooth":  ["bluetooth on karo","bluetooth on","bt on karo","bluetooth chalu karo"],
    "turn off bluetooth": ["bluetooth off karo","bluetooth off","bt off karo","bluetooth band karo"],
    "increase volume":    ["awaaz badha","awaaz badhao","tez karo","volume badha","loud karo"],
    "decrease volume":    ["awaaz kam karo","awaaz dhimi karo","volume kam karo","dhimi karo"],
    "mute":               ["mute karo","chup karo","awaaz band karo","silent karo","khamosh karo"],
    "unmute":             ["unmute karo","awaaz wapas lao","awaaz chalu karo"],
    "play":               ["bajao","baja do","play karo","gaana bajao","resume karo"],
    "pause":              ["roko","rok do","pause karo","gaana roko","ruk ja"],
    "next song":          ["agla gaana","agla song","next karo","skip karo"],
    "previous song":      ["pichla gaana","pichla song","previous karo","back karo"],
    "increase brightness":["brightness badha","screen tez karo","roshan karo","ujala karo"],
    "decrease brightness":["brightness kam karo","screen dim karo","chamak kam karo"],
    "sleep mode":         ["so ja","so jao","neend mode","rest karo","assistant so ja"],
    "wake up":            ["jago","uth jao","uth ja","jaago","sun","wapas aao"],
    "turn off screen":    ["screen band karo","monitor band karo","screen off karo"],
    "hello":              ["kya hal hai","kya haal hai","kaisa hai","kaise ho","namaste","namaskar","adaab","bol bhai","haan bhai"],
    "thank you":          ["shukriya","dhanyawad","bahut shukriya","meherbani"],
    "you are great":      ["bahut accha","bahut badhiya","zabardast","wah bhai","shandar","lajawaab","tu best hai"],
    "search":             ["dhundo","dhoondo","search karo","dekho","pata karo","khojo","find karo"],
    "on youtube":         ["youtube par","youtube mein","youtube pe"],
    "on google":          ["google par","google mein","chrome par"],
    "on edge":            ["edge par","edge mein","microsoft edge par"],
    "switch to":          ["le jao","dikha do","us par jao","wahan jao"],
    "latest news":        ["news sunao","news batao","kya news hai","aaj ki khabar"],
    "what is the time":   ["time batao","kitne baje hain","time kya hai","waqt kya hai"],
    "what is the date":   ["date batao","aaj ki date","aaj kya tarikh hai"],
    "night mode on":      ["night mode on karo","night light on karo","yellowish screen","aankhon ki roshni"],
    "night mode off":     ["night mode off karo","night light off karo","normal screen karo"],
}

FILLER_PHRASES = [
    "can you please","could you please","please","kindly",
    "would you please","will you please","go ahead and","go and",
    "i want you to","i need you to","help me to","tell me to",
]
COMMAND_FILLERS = ["can you","could you","would you","will you"]
COMMAND_VERBS_FOR_FILLER = [
    "open","close","search","find","play","launch","start","turn",
    "set","switch","show","go to","volume","brightness","mute","unmute","shutdown","restart","pause","resume",
]

_ENGLISH_SAFE_WORDS = {
    "ago", "also", "are", "away", "back", "best", "come", "done", "down",
    "each", "even", "file", "find", "from", "good", "have", "here", "just",
    "keep", "last", "late", "like", "look", "make", "more", "most", "much",
    "must", "name", "near", "need", "next", "only", "open", "over", "part",
    "play", "read", "real", "rest", "said", "same", "save", "send", "show",
    "some", "soon", "stop", "sure", "take", "talk", "tell", "than", "that",
    "them", "then", "they", "this", "time", "turn", "very", "wait", "want",
    "well", "were", "what", "when", "will", "with", "work", "year", "your",
}


def translate_hindi(cmd: str) -> str:
    lc = cmd.lower().strip()
    for filler in FILLER_PHRASES:
        if lc.startswith(filler + " "): lc = lc[len(filler):].strip()
        lc = lc.replace(" " + filler + " ", " ")
    for filler in COMMAND_FILLERS:
        if lc.startswith(filler + " "):
            rest = lc[len(filler):].strip()
            if rest.split() and rest.split()[0] in COMMAND_VERBS_FOR_FILLER: lc = rest
    for english, variants in HINDI_MAP.items():
        for v in sorted(variants, key=len, reverse=True):
            pat = r"(?<!\w)" + re.escape(v) + r"(?!\w)"
            if re.search(pat, lc):
                lc = re.sub(pat, english, lc)
    words = lc.split(); new_words = []
    for word in words:
        w_clean = word.strip(".,!?;:\"'")
        best, best_score = word, 0
        if len(w_clean) >= 5 and w_clean not in _ENGLISH_SAFE_WORDS:
            for english, variants in HINDI_MAP.items():
                for v in variants:
                    if " " not in v and len(v) >= 4:
                        s = fuzz.ratio(w_clean, v)
                        if s > best_score and s >= 88:
                            best_score = s
                            best = english.split()[0]
        new_words.append(best)
    result = " ".join(new_words)
    if result != cmd.lower().strip(): log("INFO", f"Hindi: '{cmd}' -> '{result}'")
    return result

# ========= RESPONSES =========
def get_greeting_response(lang: str | None = None) -> str:
    if is_hinglish_mode(lang):
        return random.choice([
            "Main bilkul theek hoon Ariyan, bataiye aaj aapki kya madad karun?",
            "Namaste Ariyan! Insane bilkul ready hai, bataiye kya kaam hai?",
            "Ji Ariyan, main bilkul taiyar hoon! Bataiye kya karna chahiye?",
        ])
    hour = datetime.now().hour
    if hour < 12:
        return random.choice(["Good morning Ariyan! Hope you slept well. Insane is ready to help.",
                               "Good morning Ariyan! What is the first task today?",
                               "Good morning! Let us make today count. How can I help you?"])
    elif hour < 17:
        return random.choice(["Good afternoon Ariyan! How is your day going? Insane is ready.",
                               "Good afternoon Ariyan! Ready whenever you need me.",
                               "Hello Ariyan, good afternoon. Insane is standing by for you."])
    elif hour < 21:
        return random.choice(["Good evening Ariyan! How was your day? Insane is here.",
                               "Good evening Ariyan! Ready and listening. What would you like to do?",
                               "Good evening Ariyan. Hope the day went well. I am at your service."])
    else:
        return random.choice(["Good night Ariyan! Wrapping things up? Insane is still here for you.",
                               "It is getting late, Ariyan. Anything I can help with before you rest?",
                               "Good evening Ariyan! Still here whenever you need anything."])

PRAISE_RESPONSES = [
    "Thank you Ariyan, happy to help anytime.","You are most welcome, Ariyan.",
    "You built me, so full credit goes to you, Ariyan.","Thank you Ariyan, always glad to assist you.",
    "Appreciated Ariyan! Let me know what you would like next.","Always at your service, Ariyan.",
]
FUN_FACTS = [
    "Your brain uses about twenty percent of your body energy even at rest.",
    "Small consistent practice beats random bursts of hard work. Keep coding every day.",
    "You already built a voice assistant in Python. That is something many people never try.",
    "The first computer bug was an actual moth stuck in a relay in 1947.",
    "Python was named after Monty Python, not the snake.",
    "Your smartphone is millions of times more powerful than the Apollo mission computers.",
]
NOT_UNDERSTOOD = [
    "Sorry, I did not understand that.","Could you repeat that more clearly?",
    "I did not catch that. Say it again.","Hmm, not sure what you meant. Try again.",
]

QUICK_ANSWERS = {
    "what is pi":"Pi is approximately 3.14159.",
    "value of pi":"The value of pi is approximately 3.14159.",
    "speed of light":"The speed of light is approximately 3 hundred million meters per second.",
    "what is gravity":"Gravity is the natural force that attracts objects with mass toward each other.",
    "what is electricity":"Electricity is the flow of electric charge through a conductor like a wire.",
    "how many planets":"There are 8 planets: Mercury, Venus, Earth, Mars, Jupiter, Saturn, Uranus, and Neptune.",
    "what is dna":"DNA carries the genetic instructions for all living organisms.",
    "who made you":"You made me, Ariyan. You coded me in Python. I am Insane, your personal assistant.",
    "who built you":"You built me Ariyan. I am Insane, your custom Python voice assistant.",
    "who created you":"You created me, Ariyan. I am Insane, built by your hard work in Python.",
    "what is your name":"My name is Insane. You gave me that name and built me yourself.",
    "who are you":"I am Insane, your personal AI desktop assistant built in Python by you.",
    "what can you do":"I can open apps, search files, monitor system status, check notifications, search the web, and assist you across Windows.",
    "are you an ai":"Yes, I am Insane, your AI assistant built by you.",
    "how are you":"I am doing great, always ready to help.",
    "how are you doing":"I am doing well. What can I do for you?",
    "are you there":"Yes, I am right here.",
    "you there":"Yes, always here.",
    "good night":"Good night Ariyan! Sleep well.",
    "i am bored":"Want to hear a fun fact or should I play something?",
    "i am tired":"Take a rest. I will be here whenever you need me.",
    "i am happy":"That is great to hear. What would you like to do?",
    "i am sad":"I am sorry to hear that. Is there anything I can do?",
    "thank you so much":"You are welcome. Glad I could help.",
    "you are the best":"Thank you, but you built me so you are the real legend.",
    "i love you":"Thank you Ariyan. I am always here for you.",
    "you are amazing":"Thank you. You are the one who made me amazing.",
    "introduce yourself":"I am Insane, your personal desktop AI assistant. I manage your PC, open apps, search files, and answer questions — built by you.",
    "what is python":"Python is a popular programming language. You are using it to build me.",
    "what is ai":"AI stands for Artificial Intelligence — machines that perform tasks requiring human intelligence.",
    "who is einstein":"Albert Einstein was a German physicist who developed the theory of relativity.",
    "who is newton":"Isaac Newton discovered gravity and the laws of motion.",
    "who is elon musk":"Elon Musk is a tech entrepreneur and CEO of Tesla and SpaceX.",
    "capital of india":"The capital of India is New Delhi.",
    "capital of japan":"The capital of Japan is Tokyo.",
    "capital of usa":"The capital of the United States is Washington D.C.",
    "capital of uk":"The capital of the United Kingdom is London.",
    "capital of france":"The capital of France is Paris.",
    "capital of china":"The capital of China is Beijing.",
    "capital of russia":"The capital of Russia is Moscow.",
    "capital of australia":"The capital of Australia is Canberra.",
    "capital of assam":"The capital of Assam is Dispur.",
    "tell me a joke":"Why do programmers prefer dark mode? Because light attracts bugs!",
    "another joke":"Why did the computer go to the doctor? Because it had a virus!",
    "say something funny":"I tried to write a joke about AI but it was too artificial.",
    "what is the meaning of life":"According to the Hitchhiker's Guide to the Galaxy, the answer is 42.",
    "can you rap":"I open your apps, I search the web, I control your PC, I never go to bed.",
    "are you better than siri":"I was built specifically for you by you, Ariyan.",
    "are you better than alexa":"I run right on your Windows PC and know your workflow.",
    "are you better than google assistant":"I run locally on your PC and work across your apps for you.",
}

def get_quick_answer(cmd: str):
    """Returns live time-sensitive or static quick answer. None if no match."""
    now = datetime.now()
    live = {
        "good morning": (
            f"Good morning Ariyan! Today is {now.strftime('%A, %d %B')}. What can I do?"
            if now.hour < 12 else
            f"It is actually {now.strftime('%I:%M %p')} — {'good afternoon' if now.hour < 17 else 'good evening'} Ariyan!"
        ),
        "good afternoon": f"Good afternoon Ariyan! It is {now.strftime('%I:%M %p')}. How can I help?",
        "good evening":   f"Good evening Ariyan! It is {now.strftime('%I:%M %p')}. How was your day?",
        "morning":        f"Good morning Ariyan! It is {now.strftime('%A, %d %B')}. What should we start?",
        "evening":        f"Good evening! It is {now.strftime('%I:%M %p')}. Ready for commands.",
        "night":          f"Good night Ariyan. It is {now.strftime('%I:%M %p')}. Rest well.",
        "what day is today":  f"Today is {now.strftime('%A, %d %B %Y')}.",
        "what is today":      f"Today is {now.strftime('%A, %d %B %Y')}.",
        "what year is it":    f"It is {now.year}.",
        "what month is it":   f"It is {now.strftime('%B %Y')}.",
        "how are you":        f"I am doing great Ariyan. It is {now.strftime('%I:%M %p')}. What do you need?",
        "what's up":          f"All good! It is {now.strftime('%I:%M %p')}. What should I do?",
        "whats up":           f"All good! It is {now.strftime('%I:%M %p')}. What should I do?",
    }
    all_answers = {**live, **QUICK_ANSWERS}
    if cmd in all_answers: return all_answers[cmd]
    for question, answer in all_answers.items():
        if question in cmd: return answer
        if len(cmd.split()) >= 3 and fuzz.ratio(question, cmd) > 87: return answer
    return None

# ========= SLEEP / WAKE =========
def handle_sleep_wake(cmd: str) -> bool:
    global listening_active
    t = cmd.lower()
    if any(w in t for w in ["sleep mode","go to sleep","assistant sleep","so ja","so jao","neend mode"]):
        listening_active = False; winsound.Beep(600,200)
        speak("Going to sleep. Press Ctrl+Shift+I or say insane wake up to resume.")
        log("SYSTEM","SLEEPING"); return True
    if any(w in t for w in ["wake up","wake","start listening","jago","uth jao","uth ja","jaago","wapas aao"]):
        listening_active = True
        speak(random.choice(["I am awake and ready.","Yes, what do you need?","Back and listening."]))
        log("SYSTEM","AWAKE"); return True
    if any(w in t for w in ["turn off screen","screen off","monitor off","screen band karo"]):
        device_sleep(); return True
    return False

def handle_pending(cmd: str) -> bool:
    global pending_action
    if not pending_action: return False
    nums = [int(w) for w in cmd.replace("%"," ").split() if w.isdigit()]
    if not nums: speak("Please say a number like 30 or 50."); return True
    if pending_action == "volume": set_volume(nums[0])
    elif pending_action == "brightness": set_brightness(nums[0])
    pending_action = None; return True

# ========= LISTEN =========
_IAudioCaptureClient = None


def _get_audio_capture_client_interface():
    """Lazily define the WASAPI IAudioCaptureClient COM interface (no startup import)."""
    global _IAudioCaptureClient
    if _IAudioCaptureClient is not None:
        return _IAudioCaptureClient
    import ctypes
    from ctypes import HRESULT, POINTER, c_ubyte, c_uint32, c_uint64
    from ctypes.wintypes import DWORD
    from comtypes import COMMETHOD, GUID, IUnknown

    class IAudioCaptureClient(IUnknown):
        _iid_ = GUID("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
        _methods_ = (
            COMMETHOD(
                [],
                HRESULT,
                "GetBuffer",
                (["out"], POINTER(POINTER(c_ubyte)), "ppData"),
                (["out"], POINTER(c_uint32), "pNumFramesToRead"),
                (["out"], POINTER(DWORD), "pdwFlags"),
                (["out"], POINTER(c_uint64), "pu64DevicePosition"),
                (["out"], POINTER(c_uint64), "pu64QPCPosition"),
            ),
            COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], c_uint32, "NumFramesRead")),
            COMMETHOD(
                [],
                HRESULT,
                "GetNextPacketSize",
                (["out"], POINTER(c_uint32), "pNumFramesInNextPacket"),
            ),
        )

    _IAudioCaptureClient = IAudioCaptureClient
    return _IAudioCaptureClient


class _SpeakerLoopbackRecorder:
    """Lightweight lazy WASAPI loopback recorder for echo subtraction.

    Only instantiated on real SpeakerMonitor playback turns, never at startup.
    Records system-render PCM while the microphone segment is captured, then
    returns mono float32 audio resampled to SAMPLE_RATE. Any COM/audio failure
    returns None so the normal envelope echo guard still applies.
    """

    def __init__(self, target_rate: int = SAMPLE_RATE):
        self._target_rate = max(1, int(target_rate or SAMPLE_RATE))
        self._capture_rate = self._target_rate
        self._stop_evt = threading.Event()
        self._thread = None
        self._chunks = []
        self._lock = threading.Lock()

    def start(self) -> bool:
        try:
            self._thread = threading.Thread(
                target=self._run, name="insane-spk-loopback", daemon=True
            )
            self._thread.start()
            return True
        except Exception:
            return False

    def stop(self, timeout: float = 0.5):
        self._stop_evt.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            try:
                thread.join(timeout)
            except Exception:
                pass
        with self._lock:
            chunks = list(self._chunks)
            self._chunks.clear()
        if not chunks:
            return None
        try:
            raw = np.concatenate(chunks).astype(np.float32, copy=False).reshape(-1)
            raw = np.nan_to_num(raw, nan=0.0, posinf=0.0, neginf=0.0)
            if raw.size == 0:
                return None
            if self._capture_rate != self._target_rate and raw.size > 1:
                n_out = max(1, int(round(raw.size * self._target_rate / float(self._capture_rate))))
                x_old = np.linspace(0.0, 1.0, raw.size, dtype=np.float64)
                x_new = np.linspace(0.0, 1.0, n_out, dtype=np.float64)
                raw = np.interp(x_new, x_old, raw).astype(np.float32, copy=False)
            return raw
        except Exception:
            return None

    def _run(self) -> None:
        comtypes = None
        ctypes = None
        client = None
        initialized = False
        try:
            import ctypes as _ctypes
            import comtypes as _comtypes
            from ctypes import cast, c_void_p
            from pycaw.pycaw import AudioUtilities, IAudioClient

            ctypes = _ctypes
            comtypes = _comtypes
            IAudioCaptureClient = _get_audio_capture_client_interface()
            try:
                comtypes.CoInitialize()
                initialized = True
            except Exception:
                pass
            dev = AudioUtilities.GetSpeakers()._dev
            if dev is None:
                return
            unk = dev.Activate(IAudioClient._iid_, comtypes.CLSCTX_ALL, None)
            client = unk.QueryInterface(IAudioClient)
            fmt_ptr = client.GetMixFormat()
            if not fmt_ptr:
                return
            fmt = fmt_ptr.contents
            channels = max(1, int(fmt.nChannels or 1))
            bits = int(fmt.wBitsPerSample or 32)
            block_align = max(1, int(fmt.nBlockAlign or channels * max(1, bits // 8)))
            self._capture_rate = max(1, int(fmt.nSamplesPerSec or self._target_rate))
            # Shared-mode WASAPI loopback captures the default render endpoint.
            AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
            hr = client.Initialize(
                0,
                AUDCLNT_STREAMFLAGS_LOOPBACK,
                10_000_000,
                0,
                fmt_ptr,
                None,
            )
            try:
                ctypes.windll.ole32.CoTaskMemFree(cast(fmt_ptr, c_void_p))
            except Exception:
                pass
            if hr != 0:
                return
            cap_unk = client.GetService(IAudioCaptureClient._iid_)
            cap = cap_unk.QueryInterface(IAudioCaptureClient)
            client.Start()
            while not self._stop_evt.is_set():
                try:
                    next_size = int(cap.GetNextPacketSize())
                except Exception:
                    break
                if next_size <= 0:
                    self._stop_evt.wait(0.015)
                    continue
                nframes = 0
                try:
                    data_ptr, nframes, flags, _dpos, _qpc = cap.GetBuffer()
                    nframes = int(nframes or 0)
                    if nframes <= 0:
                        continue
                    if (flags & 0x2) or not data_ptr:
                        mono = np.zeros(nframes, dtype=np.float32)
                    else:
                        raw = ctypes.string_at(data_ptr, nframes * block_align)
                        if bits == 32:
                            arr = np.frombuffer(raw, dtype="<f4").astype(np.float32, copy=False)
                        elif bits == 16:
                            arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
                        elif bits == 24:
                            b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
                            vals = (
                                b[:, 0].astype(np.int32)
                                | (b[:, 1].astype(np.int32) << 8)
                                | (b[:, 2].astype(np.int32) << 16)
                            )
                            vals = np.where(vals >= 0x800000, vals - 0x1000000, vals)
                            arr = vals.astype(np.float32) / 8388608.0
                        else:
                            arr = np.frombuffer(raw, dtype=np.uint8).astype(np.float32) / 255.0
                        avail = arr.size // channels
                        if avail <= 0:
                            continue
                        arr = arr[: avail * channels].reshape(avail, channels)
                        mono = (
                            arr.mean(axis=1).astype(np.float32)
                            if channels > 1
                            else arr.reshape(-1).astype(np.float32)
                        )
                    with self._lock:
                        self._chunks.append(mono.copy())
                finally:
                    try:
                        cap.ReleaseBuffer(int(nframes))
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            try:
                if client is not None:
                    client.Stop()
            except Exception:
                pass
            if initialized and comtypes is not None:
                try:
                    comtypes.CoUninitialize()
                except Exception:
                    pass


def _start_speaker_loopback_recorder(monitor):
    """Start a real WASAPI loopback recorder only for the real SpeakerMonitor."""
    if monitor is None:
        return None
    try:
        import audio_guard
        if not isinstance(monitor, audio_guard.SpeakerMonitor):
            return None
    except Exception:
        return None
    try:
        rec = _SpeakerLoopbackRecorder(SAMPLE_RATE)
        return rec if rec.start() else None
    except Exception:
        return None


def _align_loopback_audio_to_mic(spk_audio, mic_len: int):
    """Pad/trim loopback PCM so it lines up with the captured mic segment."""
    if spk_audio is None or mic_len <= 0:
        return None
    try:
        arr = np.asarray(spk_audio, dtype=np.float32).reshape(-1)
    except Exception:
        return None
    if arr.size == 0:
        return None
    arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    if arr.size < mic_len:
        arr = np.pad(arr, (mic_len - arr.size, 0), mode="constant")
    elif arr.size > mic_len:
        arr = arr[-mic_len:]
    return arr.astype(np.float32, copy=False)


def _env_float(name: str, default: float, low: float, high: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(low, min(high, float(raw)))
    except Exception:
        return default


def _capture_voiced_segment(
    timeout: float,
    pause_seconds: float,
    max_utterance_seconds: float,
    mic_idx: int | None,
    log_listening: bool = True,
    live_preview_fn=None,
    speaker_monitor=None,
    is_ptt: bool = False,
):
    """Capture one VAD-gated speech segment with adaptive pause, live preview, & echo guard.

    `is_ptt` marks a single Push-to-Talk turn: it bypasses wake-word gating,
    fullscreen auto-yield, and the loud-media suppression for this capture only.
    """
    global _user_speaking, _last_capture_meta, _ptt_active
    import queue as _q

    try:
        max_utterance_seconds = float(max_utterance_seconds)
    except Exception:
        max_utterance_seconds = 12.0 if is_ptt else 8.0
    max_utterance_seconds = max(
        0.5, min(max_utterance_seconds, 12.0 if is_ptt else 8.0)
    )
    try:
        effective_pause = float(pause_seconds)
    except Exception:
        effective_pause = 1.0
    effective_pause = max(0.25, min(effective_pause, 1.0))

    _ptt_active = is_ptt
    terminate_live_transcript()
    my_turn = _next_listen_turn_id()
    _last_capture_meta = {"turn_id": my_turn, "discarded_echo": False}

    monitor = speaker_monitor
    echo_mode = "off"
    if monitor is not None:
        import audio_guard
        echo_mode = audio_guard.get_speaker_echo_mode()
        if echo_mode == "off":
            echo_mode = "smart"
    elif getattr(sd, "__file__", None):
        import audio_guard
        echo_mode = audio_guard.get_speaker_echo_mode()
        if echo_mode != "off":
            monitor = audio_guard.get_speaker_monitor()

    q = _q.Queue()
    chunk_size = int(SAMPLE_RATE * 0.04)
    silence_chunks = speech_chunks = 0
    chunks = []
    mic_env: list[float] = []
    spk_env: list[float] = []
    voiced_mic_env: list[float] = []
    bleed_samples: list[float] = []
    started = False
    silence_needed = max(8, int(round(effective_pause / 0.04)))
    speech_needed = 3
    idle_max_chunks = max(1, int(round(timeout * 25)))
    utterance_max_chunks = max(1, int(round(max_utterance_seconds * 25)))
    sil_threshold = 0.007
    # Rolling quiet-frame ambient noise floor (fan/room hum) learned while idle.
    ambient_floor = 0.004
    ambient_initialized = False
    capture_floor = ambient_floor

    live_mode = stt_engine.get_live_transcript_mode()
    live_interval = stt_engine.get_live_transcript_interval()
    live_state = {"seq": 0, "inflight": False, "last_ts": 0.0}
    live_lock = threading.Lock()
    preview_fn = live_preview_fn or stt_engine.transcribe_partial_gemini
    loopback_attempted = False
    loopback_rec = None
    spk_loopback_pcm = None

    def _cur_bleed_baseline() -> float:
        if not bleed_samples:
            return 0.0
        s = sorted(bleed_samples[-40:])
        return float(s[len(s) // 2])

    def _maybe_dispatch_partial() -> None:
        if live_mode != "gemini_chunked" or not started or not chunks:
            return
        if not _is_listen_turn_current(my_turn):
            return
        # Phase 2: only fire [LIVE] Gemini partials when the assistant is
        # actually available to act (PTT, open slot, or wake word disabled).
        # During idle wake-word listening, skip partials to avoid burning
        # quota on background movie/music dialogue.
        if (
            resource_guard.LIVE_TRANSCRIPT_ONLY_WHEN_ACTIVE
            and wake_word_required
            and not is_ptt
            and _memory.get_pending_slot() is None
            and not pending_action
        ):
            return
        # Skip wasted partial STT requests only when buffered audio sits flat at ambient bleed floor.
        dyn_floor = max(0.0008, _cur_bleed_baseline() * 1.25)
        if monitor is not None and spk_env and spk_env[-1] >= 0.02:
            if not voiced_mic_env or max(mic_env[-12:]) <= dyn_floor:
                return
        now = time.monotonic()
        with live_lock:
            if live_state["inflight"] or (now - live_state["last_ts"]) < live_interval:
                return
            live_state["inflight"] = True
            live_state["last_ts"] = now
            live_state["seq"] += 1
            my_seq = live_state["seq"]
        snap_src = np.concatenate(chunks[-int(SAMPLE_RATE * 15 // chunk_size) :]).flatten().astype(np.float32)
        snap_bytes = snap_src.tobytes()

        def _worker() -> None:
            try:
                snap_copy = np.frombuffer(snap_bytes, dtype=np.float32).copy()
                trimmed = stt_engine.trim_voiced_audio(snap_copy, SAMPLE_RATE)
                if trimmed.size < int(SAMPLE_RATE * 0.25):
                    return
                partial = preview_fn(trimmed, SAMPLE_RATE)
                if not partial or stt_engine.is_capture_blocked():
                    return
                if not _is_listen_turn_current(my_turn):
                    return
                with live_lock:
                    if my_seq != live_state["seq"] or not _user_speaking:
                        return
                render_live_transcript(partial, turn_id=my_turn)
            except Exception:
                pass
            finally:
                with live_lock:
                    if my_seq == live_state["seq"]:
                        live_state["inflight"] = False

        threading.Thread(target=_worker, name=f"insane-live-preview-{my_turn}", daemon=True).start()

    def _cb(indata, frames, t, s):
        q.put(indata.copy())

    if log_listening:
        log("INFO", "Listening...")

    try:
        stream_ctx = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, device=mic_idx,
                                    blocksize=chunk_size, dtype="float32", callback=_cb)
    except Exception as mic_err:
        if mic_idx is not None:
            log("WARN", f"Mic device {mic_idx} failed ({mic_err}); falling back to system default.")
            stream_ctx = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, device=None,
                                        blocksize=chunk_size, dtype="float32", callback=_cb)
        else:
            raise

    try:
        with stream_ctx:
            idx = 0
            limit = idle_max_chunks
            while idx < limit:
                idx += 1
                if _awaiting_confirmation and not _text_confirm_queue.empty():
                    terminate_live_transcript()
                    _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
                    return None
                if stt_engine.is_capture_blocked():
                    terminate_live_transcript()
                    _last_capture_meta = {"turn_id": my_turn, "discarded_echo": True}
                    log("INFO", "Echo lock: TTS active - discarding microphone capture")
                    _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
                    return None
                try:
                    chunk = q.get(timeout=0.15)
                except Exception:
                    continue
                rms = float(np.sqrt(np.mean(chunk ** 2)))
                spk_level = float(monitor.sample_acoustic_level()) if monitor is not None else 0.0
                if (
                    not loopback_attempted
                    and monitor is not None
                    and echo_mode != "off"
                    and spk_level >= 0.01
                ):
                    loopback_attempted = True
                    loopback_rec = _start_speaker_loopback_recorder(monitor)
                if monitor is not None and echo_mode != "off":
                    import audio_guard
                    eff_threshold = audio_guard.compute_adaptive_threshold(
                        sil_threshold, spk_level, mode=echo_mode
                    )
                    strict_blocked = (echo_mode == "strict" and spk_level >= 0.015)
                else:
                    eff_threshold = sil_threshold
                    strict_blocked = False
                level = min(1.0, max(0.0, rms / 0.12))
                chunks.append(chunk.copy())
                spk_active = monitor is not None and spk_level >= 0.012
                if not started:
                    if not spk_active:
                        if not ambient_initialized:
                            ambient_floor = min(max(rms, 0.0), 0.012)
                            ambient_initialized = True
                        elif rms < ambient_floor:
                            ambient_floor = ambient_floor * 0.7 + rms * 0.3
                        else:
                            ambient_floor = ambient_floor * 0.92 + rms * 0.08
                        ambient_floor = max(0.0, min(0.12, ambient_floor))
                        start_threshold = max(
                            eff_threshold,
                            sil_threshold,
                            ambient_floor * 2.5 + 0.003,
                        )
                    else:
                        start_threshold = eff_threshold
                    is_user_voiced = (not strict_blocked) and (rms > start_threshold)
                    if is_user_voiced:
                        speech_chunks += 1
                        silence_chunks = 0
                        voiced_mic_env.append(rms)
                        if speech_chunks >= speech_needed:
                            started = True
                            capture_floor = ambient_floor
                            _user_speaking = True
                            _mic_console("[MIC] Capturing speech...")
                            mic_env.append(rms)
                            spk_env.append(spk_level)
                            live_state["last_ts"] = time.monotonic() - live_interval * 0.5
                            limit = idx + utterance_max_chunks
                    else:
                        speech_chunks = 0
                        voiced_mic_env.clear()
                        if spk_level >= 0.012:
                            bleed_samples.append(rms)
                            if len(bleed_samples) > 60:
                                bleed_samples = bleed_samples[-60:]
                        if len(chunks) > 75:
                            chunks = chunks[-10:]
                else:
                    mic_env.append(rms)
                    spk_env.append(spk_level)
                    # Let silence advance when mic settles back down to ambient/speaker floor
                    active_floor = max(
                        sil_threshold,
                        capture_floor * 2.0 + 0.002,
                        eff_threshold * 0.72,
                    )
                    if (not strict_blocked) and (rms > active_floor):
                        silence_chunks = 0
                        voiced_mic_env.append(rms)
                        _bridge_set_state("listening", speaker="user", audio_level=level, status_text="")
                        _maybe_dispatch_partial()
                    else:
                        if spk_level >= 0.012:
                            bleed_samples.append(rms)
                            if len(bleed_samples) > 60:
                                bleed_samples = bleed_samples[-60:]
                        _bridge_set_state("listening", speaker="user", audio_level=level, status_text="")
                        silence_chunks += 1
                        if silence_chunks >= silence_needed:
                            break
    finally:
        _user_speaking = False
        with live_lock:
            live_state["seq"] += 1
        if loopback_rec is not None:
            try:
                spk_loopback_pcm = loopback_rec.stop()
            except Exception:
                spk_loopback_pcm = None
        _invalidate_listen_turn_id(my_turn)
        terminate_live_transcript()
        if started:
            _mic_console("[MIC] Speech capture finished.")

    if not started or not chunks:
        return None
    audio_np_raw = np.concatenate(chunks).flatten().astype(np.float32)
    bleed_baseline_val = _cur_bleed_baseline()
    voiced_p90_val = 0.0
    max_spk_val = max(spk_env) if spk_env else 0.0
    echo_applied = False
    voice_over_media = False
    cleaned_audio_arr = None
    if monitor is not None and echo_mode != "off" and mic_env:
        import audio_guard
        voiced_p90_val = audio_guard.compute_voiced_p90(voiced_mic_env or mic_env)
        spk_audio_ref = None
        if max_spk_val >= 0.01 and spk_loopback_pcm is not None:
            spk_audio_ref = _align_loopback_audio_to_mic(
                spk_loopback_pcm, int(audio_np_raw.size)
            )
        verdict = audio_guard.classify_speaker_bleed(
            mic_env,
            spk_env,
            mode=echo_mode,
            base_threshold=sil_threshold,
            has_live_partial=bool(_last_live_preview_by_turn.get(my_turn)),
            voiced_p90=voiced_p90_val,
            bleed_baseline=bleed_baseline_val,
            max_spk=max_spk_val,
            is_ptt=is_ptt,
            mic_audio=audio_np_raw,
            spk_audio=spk_audio_ref,
            sample_rate=SAMPLE_RATE,
        )
        raw_cleaned = None
        if isinstance(verdict, dict):
            if "cleaned_mic" in verdict:
                raw_cleaned = verdict.get("cleaned_mic")
            else:
                raw_cleaned = verdict.get("cleaned_audio")
            echo_info = verdict.get("echo")
            if isinstance(echo_info, dict):
                echo_applied = bool(echo_info.get("applied"))
                voice_over_media = bool(
                    verdict.get("voice_over_media")
                    or echo_info.get("voice_over_media")
                )
            else:
                # Support test/fake verdicts that return cleaned PCM directly.
                voice_over_media = bool(verdict.get("voice_over_media"))
                cleaned_returned = (
                    "cleaned_mic" in verdict
                    or (raw_cleaned is not None and raw_cleaned is not audio_np_raw)
                )
                echo_applied = bool(
                    cleaned_returned
                    or (spk_audio_ref is not None and raw_cleaned is not None)
                )
        else:
            verdict = {}
        should_discard = bool(verdict.get("is_bleed"))
        discard_reason = str(verdict.get("reason") or "echo_guard")
        # Pure media clip: loopback echo subtraction ran but left no near-field
        # speech. Drop before any Gemini/Whisper call.
        if (not should_discard) and echo_applied and not voice_over_media:
            should_discard = True
            discard_reason = "media_only_echo_cancelled"
        if should_discard:
            _last_capture_meta = {
                "turn_id": my_turn,
                "discarded_echo": True,
                "discarded_speaker": True,
                "max_spk": max_spk_val,
                "max_spk_ts": time.monotonic(),
                "voice_over_media": False,
                "echo_applied": bool(echo_applied),
            }
            # Phase 2: loud-media circuit breaker — one clean GATE BLOCKED trace
            # line, zero Gemini call and zero Whisper CPU burn.
            if discard_reason in ("loud_media_bleed", "media_only_echo_cancelled"):
                try:
                    trace_logger.trace(
                        "GATE",
                        f"BLOCKED reason={discard_reason} max_spk={max_spk_val:.3f} "
                        f"p90={voiced_p90_val:.3f} base={bleed_baseline_val:.3f}",
                    )
                except Exception:
                    pass
            try:
                log(
                    "ECHO_GUARD",
                    f"Ignoring speaker playback ({discard_reason} "
                    f"spk={float(verdict.get('spk_med', 0.0) or 0.0):.3f} "
                    f"mic={float(verdict.get('mic_med', 0.0) or 0.0):.3f} "
                    f"p90={float(verdict.get('voiced_p90', 0.0) or 0.0):.3f} "
                    f"base={float(verdict.get('bleed_baseline', 0.0) or 0.0):.3f} "
                    f"corr={float(verdict.get('corr', 0.0) or 0.0):.2f})",
                )
            except Exception:
                pass
            _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
            return None
        if echo_applied and voice_over_media and raw_cleaned is not None:
            try:
                cleaned_np = np.asarray(raw_cleaned, dtype=np.float32).reshape(-1)
                cleaned_np = np.nan_to_num(
                    cleaned_np, nan=0.0, posinf=1.0, neginf=-1.0
                )
                if cleaned_np.size > 0:
                    cleaned_audio_arr = cleaned_np
            except Exception:
                cleaned_audio_arr = None
    _last_capture_meta = {
        "turn_id": my_turn,
        "discarded_echo": False,
        "max_spk": max_spk_val,
        "max_spk_ts": time.monotonic(),
        "voiced_p90": voiced_p90_val,
        "bleed_baseline": bleed_baseline_val,
        "voice_over_media": bool(cleaned_audio_arr is not None),
        "echo_applied": bool(echo_applied),
    }
    if cleaned_audio_arr is not None:
        _last_capture_meta["cleaned_mic"] = cleaned_audio_arr
    audio_source = cleaned_audio_arr if cleaned_audio_arr is not None else audio_np_raw
    audio_np = stt_engine.trim_voiced_audio(audio_source, SAMPLE_RATE)
    if audio_np.size < int(SAMPLE_RATE * 0.15) or np.abs(audio_np).max() < 0.003:
        if cleaned_audio_arr is not None:
            _last_capture_meta["discarded_echo"] = True
            _last_capture_meta["voice_over_media"] = False
            log("ECHO_GUARD", "Echo-cleaned clip left no usable speech; dropping before STT")
        return None
    return audio_np


_audio_ducking_checked = False


def _ensure_audio_ducking_disabled_once() -> None:
    global _audio_ducking_checked
    if _audio_ducking_checked:
        return
    _audio_ducking_checked = True
    if _env_bool("DISABLE_AUDIO_DUCKING", True):
        if actions.ensure_no_audio_ducking():
            log("INFO", "Windows Communications audio ducking set to 'Do nothing' (speaker volume & bass protected)")


_ECHO_LOCK_POLL_S = 0.15


def _echo_wait_poll() -> None:
    """Sleep one poll interval, waking instantly on quit/PTT when possible."""
    if time.sleep is _REAL_TIME_SLEEP:
        _echo_wait_wake.wait(_ECHO_LOCK_POLL_S)
        _echo_wait_wake.clear()
    else:
        # Respect test/embedded sleep hooks while keeping 0.15s poll cadence.
        time.sleep(_ECHO_LOCK_POLL_S)


def _wait_for_echo_clear() -> bool:
    """Wait out TTS echo lock/cooldown with a single log per episode.

    Returns False when interrupted by quit, a new PTT request, or a stuck
    cooldown that should not hold the main loop forever.
    """
    global _echo_lock_logged
    logged_this_episode = False
    cooldown_deadline: float | None = None
    legacy_wait_notified = False
    while stt_engine.is_tts_active() or stt_engine.is_capture_blocked():
        if not logged_this_episode:
            if not _echo_lock_logged:
                log("INFO", "Echo lock: TTS active - waiting for playback to end")
                _echo_lock_logged = True
            logged_this_episode = True
        if _assistant_quitting or _ptt_requested:
            _echo_wait_wake.clear()
            return False
        if not stt_engine.is_tts_active():
            if not legacy_wait_notified:
                try:
                    stt_engine.wait_for_capture_clear(timeout=0.0)
                except TypeError:
                    stt_engine.wait_for_capture_clear(0.0)
                except Exception:
                    pass
                legacy_wait_notified = True
            if cooldown_deadline is None:
                # Real post-TTS cooldown is 0.65s; allow a full 0.15s poll margin.
                cooldown_deadline = time.monotonic() + 0.9
            elif time.monotonic() >= cooldown_deadline:
                _echo_lock_logged = False
                _echo_wait_wake.clear()
                return False
        else:
            cooldown_deadline = None
        _echo_wait_poll()
    _echo_lock_logged = False
    return True


def listen_once(timeout: int = 12, allow_continuation: bool = True,
                is_ptt: bool = False) -> str:
    """Capture voiced speech, drive ~25Hz RMS levels to the notch bridge, then STT.

    Pause-tolerant adaptive VAD:
    - Tracks a rolling ambient noise floor; waits ~1.0s of trailing silence
      relative to that floor once speech starts, capped at 8s normally
      (VAD_MAX_UTTERANCE_SECONDS) and <=12s for Push-to-Talk turns.
    - If the first chunk ends mid-thought (dangling connector/verb), opens one
      brief continuation window (~1.8s) and stitches both chunks together.

    `is_ptt` marks a single Push-to-Talk turn: bypasses wake word, fullscreen
    auto-yield, and loud-media suppression for this capture only.
    """
    global _last_stt_result, _translation_reference_source, _current_lang, _last_listen_discarded_by_echo, _trace_capture_turn
    _last_listen_discarded_by_echo = False
    try:
        if _in_text_dispatch():
            _last_listen_discarded_by_echo = True
            return ""
        _ensure_audio_ducking_disabled_once()
        if not _wait_for_echo_clear():
            _last_listen_discarded_by_echo = True
            _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
            return ""
        mic_idx = get_mic_device_index()
        stt_engine.drain_input_buffer(0.12, SAMPLE_RATE, mic_idx)

        pause_sec = _env_float("VAD_PAUSE_SECONDS", 1.0, 0.6, 1.0)
        if is_ptt:
            max_utt_sec = _env_float("VAD_MAX_UTTERANCE_SECONDS_PTT", 12.0, 5.0, 12.0)
        else:
            max_utt_sec = _env_float("VAD_MAX_UTTERANCE_SECONDS", 8.0, 5.0, 8.0)
        cont_sec = _env_float("VAD_CONTINUATION_SECONDS", 1.8, 0.8, 4.0)

        audio_np = _capture_voiced_segment(
            timeout=float(timeout),
            pause_seconds=pause_sec,
            max_utterance_seconds=max_utt_sec,
            mic_idx=mic_idx,
            log_listening=True,
            is_ptt=is_ptt,
        )
        if audio_np is None:
            if _last_capture_meta.get("discarded_echo"):
                _last_listen_discarded_by_echo = True
            _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
            return ""

        trace_logger.new_turn()
        _trace_capture_turn = True
        trace_logger.trace(
            "CAPTURE",
            f"dur={float(audio_np.size) / float(SAMPLE_RATE or 16000):.2f}s "
            f"max_spk={float(_last_capture_meta.get('max_spk', 0.0) or 0.0):.3f}",
        )

        capture_turn_id = int(_last_capture_meta.get("turn_id") or 0)
        live_preview = _last_live_preview_by_turn.pop(capture_turn_id, "")

        _bridge_set_state("thinking", speaker="none", audio_level=0.0, status_text="")
        capture_voice_over_media = bool(_last_capture_meta.get("voice_over_media"))
        capture_max_spk = float(_last_capture_meta.get("max_spk", 0.0) or 0.0)
        result = stt_engine.transcribe_audio(
            audio_np,
            SAMPLE_RATE,
            max_spk=capture_max_spk,
            is_ptt=is_ptt,
            voice_over_media=capture_voice_over_media,
        )
        command_text, lang = stt_engine.resolve_command_text(result)
        raw_heard = str(result.get("raw_text") or command_text or "").strip()

        dur_s = float(audio_np.size) / float(SAMPLE_RATE or 16000)
        final_words = [w for w in raw_heard.split() if w.strip(",.?!")]
        preview_words = [w for w in live_preview.split() if w.strip(",.?!")]
        if live_preview and len(preview_words) >= 3 and len(final_words) <= 1 and dur_s >= 1.2:
            log(
                "STT_DIAG",
                f"Partial/final mismatch (turn={capture_turn_id} dur={dur_s:.2f}s "
                f"partial={live_preview!r} final={raw_heard!r}); retrying full pass",
            )
            retry_res = stt_engine.transcribe_audio(
                audio_np,
                SAMPLE_RATE,
                max_spk=capture_max_spk,
                is_ptt=is_ptt,
                voice_over_media=capture_voice_over_media,
            )
            retry_cmd, retry_lang = stt_engine.resolve_command_text(retry_res)
            retry_raw = str(retry_res.get("raw_text") or retry_cmd or "").strip()
            if len(retry_raw.split()) >= 2:
                result = retry_res
                command_text, lang = retry_cmd, retry_lang
                raw_heard = retry_raw
            else:
                # Preserve the richer captured preview rather than dropping a full question to 'Insane'
                log("STT_DIAG", f"Preserving richer live preview after short final: {live_preview!r}")
                raw_heard = live_preview
                command_text = live_preview
                result = dict(result)
                result["raw_text"] = live_preview
                result["english_text"] = live_preview

        _current_lang = lang or "en"

        # Semantic continuation grace window if utterance was cut off mid-thought.
        wake_present = bool(
            stt_engine.detect_wake_word(raw_heard)
            or stt_engine.detect_wake_word(command_text)
        )
        continuation_allowed = allow_continuation and (raw_heard or command_text)
        # Phase 2: when wake word is required and no pending slot/PTT is open,
        # drop non-wake clips immediately — never open a 1.8s continuation
        # window on background movie/music dialogue (fixes T019/T024/T031).
        if wake_word_required and not is_ptt:
            if (
                _memory.get_pending_slot() is None
                and not pending_action
                and not wake_present
            ):
                continuation_allowed = False
        if continuation_allowed:
            import intent_repair
            check_target = raw_heard or command_text
            if intent_repair.needs_continuation(check_target) or intent_repair.needs_continuation(command_text):
                log("INFO", f"Incomplete utterance detected ('{check_target}') — opening {cont_sec:.1f}s continuation window")
                cont_audio = _capture_voiced_segment(
                    timeout=cont_sec,
                    pause_seconds=min(pause_sec, 1.2),
                    max_utterance_seconds=max(6.0, max_utt_sec / 2.0),
                    mic_idx=mic_idx,
                    log_listening=False,
                )
                if cont_audio is not None:
                    _bridge_set_state("thinking", speaker="none", audio_level=0.0, status_text="")
                    cont_voice_over_media = bool(_last_capture_meta.get("voice_over_media"))
                    cont_max_spk = float(_last_capture_meta.get("max_spk", 0.0) or 0.0)
                    res2 = stt_engine.transcribe_audio(
                        cont_audio,
                        SAMPLE_RATE,
                        max_spk=cont_max_spk,
                        is_ptt=is_ptt,
                        voice_over_media=cont_voice_over_media,
                    )
                    cmd2, lang2 = stt_engine.resolve_command_text(res2)
                    raw2 = str(res2.get("raw_text") or cmd2 or "").strip()
                    if raw2 or cmd2:
                        raw_heard = intent_repair.stitch_utterances(raw_heard, raw2)
                        command_text = intent_repair.stitch_utterances(command_text, cmd2)
                        if lang2 in ("hi", "hinglish"):
                            _current_lang = lang2
                        lang = _current_lang
                        result = dict(result)
                        result["raw_text"] = raw_heard
                        result["english_text"] = command_text
                        result["stitched"] = True

        raw_norm = " ".join(raw_heard.split()).strip()
        raw_core = stt_engine.split_wake_word(raw_norm)[1].strip() if raw_norm else ""
        raw_tr = parse_translation_request(raw_norm) or parse_translation_request(raw_core)
        if raw_tr:
            command_text = raw_norm
        elif raw_norm and stt_engine.detect_wake_word(raw_norm) and not stt_engine.detect_wake_word(command_text):
            command_text = raw_norm
        if raw_tr and raw_tr.get("reference"):
            prev = ""
            if isinstance(_last_stt_result, dict):
                prev = str(_last_stt_result.get("raw_text") or "").strip()
            _translation_reference_source = prev or _last_spoken_text or ""
        _last_stt_result = result
        transcript = " ".join(str(command_text or "").split()).strip().lower()
        trace_logger.trace(
            "STT",
            f"provider={result.get('provider', '?')} lang={lang or '?'} "
            f"text={str(transcript)[:70]!r}",
        )
        if transcript:
            log("HEARD",
                f"'{raw_heard}' -> '{transcript}' [lang={lang} "
                f"provider={result.get('provider', '?')} "
                f"fallback={result.get('fallback', False)}]")
        else:
            _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
        return transcript
    except Exception as e:
        log("ERROR", f"Mic/STT: {e}")
        set_error_state(f"Mic: {e}")
        return ""

def listen_for_command() -> str:
    speak("Yes, I am listening."); beep_working(1)
    result = listen_once(timeout=10)
    if not result:
        if _last_listen_discarded_by_echo or stt_engine.is_capture_blocked():
            return ""
        speak("Sorry, I did not catch that.")
    return result

# ========= GEMINI AI =========
_gemini_brain = LLMBrain()
_conversation_history = []


def log_startup_diagnostics() -> None:
    """Emit a fast, zero-network startup diagnostic line."""
    tok_fmt = getattr(_gemini_brain, "token_format", "none")
    shown_tok = getattr(_gemini_brain, "api_key", "")
    log(
        "SYSTEM",
        f"Config: key={mask_api_key(shown_tok)} token_format={tok_fmt} "
        f"model={_gemini_brain.model} "
        f"stt_model={stt_engine.get_gemini_stt_model()} "
        f"stt_provider={stt_engine.get_stt_provider()} "
        f"whisper_model={stt_engine.get_whisper_model_name()} "
        f"mic_device={os.getenv('MIC_DEVICE_INDEX', '').strip() or 'default'}",
    )


def _initialize_startup_once() -> None:
    global _startup_initialized
    if _startup_initialized:
        return
    _startup_initialized = True
    # Phase 1: run below normal priority so foreground games/video/mouse always win.
    resource_guard.set_below_normal_priority()
    _register_hotkeys_once()
    log_startup_diagnostics()
    print("=" * 60)
    print("  INSANE ASSISTANT — ready")
    print("  Ctrl+Shift+I  = toggle ON/OFF")
    print("  Ctrl+Shift+P  = private mode")
    print("  Ctrl+Shift+M  = toggle wake word ON/OFF")
    print(f"  {PTT_HOTKEY}   = push-to-talk (one turn, bypasses wake/fullscreen/media shield)")
    print("  Ctrl+Shift+Q  = quit assistant")
    print("  Say 'insane' + command  OR  just ask anything directly")
    print("=" * 60)


_initialize_startup_once()

def ask_gemini(text: str, lang: str | None = None) -> str:
    global _conversation_history
    _bridge_set_state("thinking", speaker="none", audio_level=0.0, status_text="Thinking")
    active_lang = lang or _current_lang
    try:
        # Build chronological prior turns from ConversationMemory (all routes, not only chat)
        mem_contents = _memory.to_gemini_contents(max_turns=10)
        # Drop trailing open turn matching `text` so Gemini gets it once as the current user message
        if (
            mem_contents
            and mem_contents[-1].get("role") == "user"
            and mem_contents[-1].get("parts", [{}])[0].get("text", "").strip().lower() == str(text or "").strip().lower()
        ):
            mem_contents = mem_contents[:-1]
        history = mem_contents if mem_contents else _conversation_history
        mem_ctx = _memory.format_for_llm(max_chars=1400)

        if hasattr(_gemini_brain, "chat_bilingual"):
            bi = _gemini_brain.chat_bilingual(
                text,
                history,
                lang=active_lang,
                memory_context=mem_ctx,
            )
            if bi:
                reply = bi.get("display") or bi.get("speech") or ""
                if not hasattr(_gemini_brain, "last_suggested_action") or bi.get("suggested_action") is not None:
                    try:
                        _gemini_brain.last_suggested_action = bi.get("suggested_action")
                    except Exception:
                        pass
                if reply:
                    _conversation_history = (history + [
                        {"role": "user", "parts": [{"text": text}]},
                        {"role": "model", "parts": [{"text": reply}]},
                    ])[-12:]
                    return reply
        reply = _gemini_brain.chat(
            text,
            history,
            lang=active_lang,
            memory_context=mem_ctx,
        )
        if reply:
            _conversation_history = (history + [
                {"role": "user", "parts": [{"text": text}]},
                {"role": "model", "parts": [{"text": reply}]},
            ])[-12:]
        return reply
    except Exception as e:
        log("ERROR", f"Gemini: {e}")
        set_error_state("Gemini error")
        return None

# ========= STRICT WAKE GATE (narrow auto-pass only) =========
def is_auto_pass(text: str) -> bool:
    """Strict wake gate: only tiny deterministic exceptions pass without the wake word.

    Allowed without wake word:
    - capability questions ("what can you do")
    - notification recall commands ("read my last notification")
    - a fresh pending_slot / pending_action confirmation (10s TTL)

    Everything else (greetings, arbitrary questions, praise, lyrics, noise)
    requires the "insane" wake word (or explicit Ctrl+Shift+M / emergency stop).
    """
    t = str(text or "").strip()
    if not t:
        return False
    if is_capability_question(t):
        return True
    if (
        not _is_compound_app_notification_command(t)
        and is_notification_recall_command(t)
    ):
        return True
    try:
        if _memory.has_recent_pending_reply(10.0):
            return True
    except Exception:
        pass
    return False

# ========= INTENT MATCHERS (live-log routing fixes) =========
def _norm_intent_text(text: str) -> str:
    t = str(text or "").strip().lower()
    t = re.sub(r"[.,!?;:]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


_NOTIFICATION_WORD_RE = re.compile(r"\bnotifications?\b", re.IGNORECASE)
_APP_NOTIFICATION_ACTION_RE = re.compile(
    r"\b(?:instagram|insta|whatsapp|discord|gmail)\b"
    r"|\b(?:open|launch|start|go\s+to)\s+"
    r"(?!(?:the\s+)?(?:notification|notifications)\b)[a-z][\w.-]*",
    re.IGNORECASE,
)


def _is_compound_app_notification_command(text: str) -> bool:
    """True for app/site actions that also mention notifications.

    Example: "open instagram and check notifications" must go to DesktopEngine /
    Skydive Vision instead of being hijacked by the local Windows wpndatabase
    notification summary. Pure system queries ("check notifications",
    "any new notifications") still use the fast local summary.
    """
    t = str(text or "")
    if not _NOTIFICATION_WORD_RE.search(t):
        return False
    return bool(_APP_NOTIFICATION_ACTION_RE.search(t))

_ACTIVE_WINDOW_CLOSE_PATTERNS = (
    r"\bclose(?:d)?\s+(?:the\s+)?(?:(?:current|this|active|foreground|open|selected|karan)\s+)?window\b",
    r"^close\s+(?:this|it)$",
    r"\b(?:isko|ise)\s+(?:close|band|shut)\s*(?:kar(?:o|do)?|kro|do|de|dena)?\b",
    r"\b(?:ye|yeh)\s+window\s+(?:ko\s+)?(?:close|band|shut)\s*(?:kar(?:o|do)?|kro|do|de|dena)?\b",
    r"\b(?:current|this|active|foreground|karan|ye|yeh|is)\s+window\s+(?:ko\s+)?(?:band|close|shut)\s*(?:kar(?:o|do)?|kro|do|de|dena)?\b",
    r"\bwindow\s+(?:ko\s+)?(?:band|close|shut)\s*(?:kar(?:o|do)?|kro|do|de|dena)?\b",
    r"\b(?:band|close|shut)\s*(?:kar(?:o|do)?|kro|do)?\s+(?:ye\s+|yeh\s+|is\s+|current\s+|this\s+|karan\s+)?window\b",
    r"\bwindow\s+(?:ko\s+)?band\s+kar\s+do\b",
)
_ACTIVE_WINDOW_CLOSE_RE = re.compile("|".join(_ACTIVE_WINDOW_CLOSE_PATTERNS), re.IGNORECASE)


def is_active_window_close_command(text: str) -> bool:
    t = _norm_intent_text(text)
    if not t:
        return False
    return bool(_ACTIVE_WINDOW_CLOSE_RE.search(t))


_SELF_SHUTDOWN_PATTERNS = (
    r"\b(?:shut\s*down|shutdown|turn\s+off|power\s+off|quit|exit|close|stop)\s+(?:yourself|yourselves|insane|assistant|coach)\b",
    r"\bturn\s+yourself\s+off\b",
    r"\bshut\s+yourself\s+down\b",
    r"\b(?:insane|assistant)\s+(?:quit|exit|shut\s*down|shutdown|stop|close)\b",
    r"\b(?:shut\s*down|band|close|shut|exit|quit|stop)\s+(?:kar(?:o|do)?|kijiye)?\s*(?:khud(?:\s*ko)?|khudko|apne\s+aap(?:\s*ko)?)\b",
    r"\b(?:khud\s+)?band\s+ho\s+jao\b",
    r"\b(?:khud(?:\s*ko)?|khudko|apne\s+aap(?:\s+ko)?)\s+(?:band|close|shut|off|exit|quit|stop)\b",
    r"\b(?:band|close|shut|exit|quit|stop)\s+(?:khud(?:\s*ko)?|khudko|apne\s+aap(?:\s+ko)?)\b",
    r"(?:खुद|स्वयं)\s*(?:को)?\s*(?:बंद|बन्द|close|shut|exit|quit|stop)",
    r"(?:बंद|बन्द)\s*(?:करो|कर\s*दो|कर)?\s*(?:खुद|स्वयं)",
    r"\bassistant\s+(?:ko\s+)?(?:band|close|stop)\b",
    r"^(?:quit|exit|shutdown|shut\s+down)$",
)
_SELF_SHUTDOWN_RE = re.compile("|".join(_SELF_SHUTDOWN_PATTERNS), re.IGNORECASE)


def is_self_shutdown_command(text: str) -> bool:
    t = _norm_intent_text(text)
    if not t:
        return False
    return bool(_SELF_SHUTDOWN_RE.search(t))


_GREETING_RE = re.compile(
    r"^(?:"
    r"(?:good\s+(?:morning|afternoon|evening|night|day)|morning|afternoon|evening|night)"
    r"|(?:hello|hi|hey|yo|howdy|hiya|greetings|namaste|namaskar|adaab|sat\s+sri\s+akal)"
    r"|(?:what'?s\s+up|whats\s+up|sup)"
    r"|(?:kya\s+hal(?:\s+hai)?|kya\s+haal(?:\s+hai)?|kaisa\s+hai|k[ae]i?se\s+ho)"
    r")"
    r"(?:\s+(?:there|ariyan|insane|coach|boss|bhai|dost|ji))?"
    r"$",
    re.IGNORECASE,
)


def is_greeting_command(text: str) -> bool:
    """True ONLY for actual greetings (never 'thank you' / 'shut down yourself')."""
    t = _norm_intent_text(text)
    if not t:
        return False
    return bool(_GREETING_RE.match(t))


_THANKS_RE = re.compile(
    r"^(?:(?:ok(?:ay)?|hey|hi|insane|coach|ariyan|boss)\s+)*"
    r"(?:thank(?:s|\s+you)?(?:\s+(?:so|very)\s+much)?"
    r"|thanks\s+(?:a\s+lot|a\s+ton|so\s+much)"
    r"|many\s+thanks"
    r"|(?:bahut\s+)?(?:shukriya|dhanyawad|dhanyavad|dhanyawaad))"
    r"(?:\s+(?:boss|ariyan|insane|coach|bhai|yaar|ji))?$",
    re.IGNORECASE,
)


def is_thanks_command(text: str) -> bool:
    t = _norm_intent_text(text)
    if not t:
        return False
    return bool(_THANKS_RE.match(t))


_TRANSLATE_TARGET_WORDS = {
    "english": "english", "eng": "english", "अंग्रेज़ी": "english", "अंग्रेजी": "english",
    "hindi": "hindi", "हिंदी": "hindi", "हिन्दी": "hindi",
    "hinglish": "hinglish", "हिंग्लिश": "hinglish",
}
_TRANSLATE_TARGET_ALT = (
    r"(english|hindi|hinglish|अंग्रेज़ी|अंग्रेजी|हिंदी|हिन्दी|हिंग्लिश|eng)"
)
_TRANSLATE_PRONOUN_REFS = {
    "ise", "isey", "isko", "is", "isak", "ye", "yeh", "this", "it", "that",
    "usko", "use", "us", "wo", "woh",
}


def parse_translation_request(text: str, fallback_text: str = "") -> dict | None:
    """Parse direct translation requests (English / Hinglish / Devanagari)."""
    raw = str(text or "").strip()
    if not raw:
        return None
    norm = _norm_intent_text(raw)
    if not norm:
        return None
    phrase = None
    target = None

    # 1. "translate <phrase> to/in/into <target>" / "say <phrase> in <target>"
    m = re.match(
        rf"^(?:(?:can|could|would)\s+you\s+|please\s+)?(?:translate|say)\s+"
        rf"(?:the\s+phrase\s+|for\s+me\s+)?(.+?)\s+(?:to|into|in|as)\s+{_TRANSLATE_TARGET_ALT}\b",
        norm, re.IGNORECASE,
    )
    if m:
        phrase, target = m.group(1).strip(), m.group(2)

    # 2. "translate to <target>: <phrase>" / "translate <target>: <phrase>"
    if not target:
        m = re.match(
            rf"^(?:(?:can|could|would)\s+you\s+|please\s+)?translate\s+"
            rf"(?:to\s+|into\s+|in\s+)?{_TRANSLATE_TARGET_ALT}\s*[:,\-]\s*(.+)$",
            norm, re.IGNORECASE,
        )
        if m:
            target, phrase = m.group(1), m.group(2).strip()

    # 3. Hinglish/Devanagari: "<phrase> ko <target> mein bolo/translate karo"
    if not target:
        m = re.match(
            rf"^(.+?)\s+(?:ko|ka|ki)?\s*{_TRANSLATE_TARGET_ALT}\s*(?:mein|me|mai|में|मे)\s*"
            rf"(?:translate\s+)?(?:karo|kar\s*do|kardo|badlo|badal\s*do|bolo|bol\s*do|batao|"
            rf"करो|कर\s*दो|बोलो|बदलो|बता(?:ओ|दो))?\s*$",
            norm, re.IGNORECASE,
        )
        if m and (m.group(1) or "").strip():
            phrase, target = m.group(1).strip(), m.group(2)

    if not target:
        return None
    target_key = _TRANSLATE_TARGET_WORDS.get(target.strip().lower(), target.strip().lower())
    if target_key not in ("english", "hindi", "hinglish"):
        return None
    phrase = (phrase or "").strip(" \"'")
    is_reference = (not phrase) or (phrase.lower() in _TRANSLATE_PRONOUN_REFS)
    if is_reference and fallback_text:
        phrase = str(fallback_text).strip()
    return {
        "text": "" if (is_reference and not fallback_text) else phrase,
        "target": target_key,
        "raw": raw,
        "reference": is_reference,
    }


def handle_translation_request(text: str) -> bool:
    """Direct Gemini-backed translation command (English <-> Hindi/Hinglish)."""
    req = parse_translation_request(text)
    if not req:
        return False
    phrase = (req.get("text") or "").strip()
    target = req.get("target") or "english"
    if req.get("reference"):
        phrase = (_translation_reference_source or "").strip()
        if not phrase and isinstance(_last_stt_result, dict):
            phrase = str(_last_stt_result.get("raw_text") or "").strip()
        if not phrase:
            phrase = (_last_spoken_text or "").strip()
    if not phrase:
        speak("What should I translate?", mode="answer")
        return True
    log("ACTION", f"Translate to {target}: '{phrase[:120]}'")
    _bridge_set_state("thinking", speaker="none", audio_level=0.0, status_text="Translating")
    translated = None
    try:
        translated = _gemini_brain.translate(phrase, target)
    except Exception as e:
        log("ERROR", f"Translate: {e}")
    if translated:
        speak(translated, mode="answer")
    else:
        speak("Sorry, I could not translate that right now.", mode="warning")
    return True

_CONTEXT_RESET_RE = re.compile(
    r"\b(?:"
    r"context\s+reset(?:\s+karo|\s+kar\s*do)?|"
    r"reset\s+(?:the\s+)?(?:context|conversation|memory)|"
    r"naya\s+topic|"
    r"forget\s+(?:the\s+)?(?:previous\s+)?(?:conversation|chat|context)|"
    r"clear\s+(?:the\s+)?(?:conversation|chat|memory|context)|"
    r"start\s+fresh"
    r")\b",
    re.IGNORECASE,
)


_NEXT_VIDEO_PHRASES = (
    "change the video", "change video", "next video", "agla video",
    "video change karo", "video badlo", "next vid",
)
_NEXT_MUSIC_PHRASES = (
    "change the music", "change music", "next music", "next song", "next track",
    "skip song", "skip track", "agla gaana", "agla gana", "gaana badlo",
    "gana badlo", "next gaana", "music change karo", "forward track",
    "change mus", "next mus",
)
_PREV_VIDEO_PHRASES = (
    "go to previous video", "previous video", "pichla video", "pehle wala video", "prev vid",
)
_PREV_MUSIC_PHRASES = (
    "go to previous music", "previous music", "previous song", "previous track",
    "last song", "last track", "back song", "pichla gaana", "pichla gana",
    "pehle wala gaana", "pehle wala gana", "prev song", "prev music",
)
_STOP_MEDIA_PHRASES = (
    "stop playing", "stop song", "stop music", "music band karo",
    "gaana band karo", "gana band karo",
)
_PAUSE_MEDIA_EXACT = {
    "pause", "pause it", "pause this", "pause the video", "pause video",
    "pause the music", "pause music", "pause the song", "pause song",
    "pause karo", "video roko", "gaana roko", "gana roko", "roko",
}
_PLAY_MEDIA_EXACT = {
    "play", "resume", "continue", "play it", "play this", "play that",
    "play the video", "play video", "play the music", "play music",
    "play song", "resume music", "resume video", "continue music",
    "video chalao", "chalao", "gaana chalao", "gana chalao", "play karo",
}


def parse_instant_media_volume(text: str) -> dict | None:
    """Parse instant local EN/Hindi/Hinglish media & volume commands (0 LLM latency)."""
    low = _norm_intent_text(text)
    if not low:
        return None
    words = low.split()

    # 1. Media Next / Change
    if any(p in low for p in _NEXT_VIDEO_PHRASES):
        return {"kind": "media", "action": "next", "prefer_video": True}
    if any(p in low for p in _NEXT_MUSIC_PHRASES) or low == "skip":
        return {"kind": "media", "action": "next", "prefer_video": False}

    # 2. Media Previous
    if any(p in low for p in _PREV_VIDEO_PHRASES):
        return {"kind": "media", "action": "previous", "prefer_video": True}
    if any(p in low for p in _PREV_MUSIC_PHRASES):
        return {"kind": "media", "action": "previous", "prefer_video": False}

    # 3. Media Stop / Pause / Play-Resume
    if any(p in low for p in _STOP_MEDIA_PHRASES):
        return {"kind": "media", "action": "stop", "prefer_video": False}
    if low in _PAUSE_MEDIA_EXACT or any(
        low.startswith(p) for p in ("pause music", "pause the music", "pause song", "pause the song", "pause the video", "pause video", "stop music")
    ):
        return {"kind": "media", "action": "pause", "prefer_video": "video" in low}
    if low in _PLAY_MEDIA_EXACT:
        return {"kind": "media", "action": "play", "prefer_video": "video" in low}

    # 4. Volume Mute / Unmute (guard against "notifications mute" etc.)
    if "notification" not in low and "instagram" not in low:
        if any(p in low for p in (
            "unmute", "awaz chalu karo", "awaaz chalu karo", "sound chalu karo", "awaz on karo", "awaaz on karo"
        )):
            return {"kind": "mute", "mute": False}
        if low == "mute" or any(p in low for p in (
            "mute volume", "mute audio", "mute sound", "mute karo",
            "awaz band karo", "awaaz band karo", "sound band karo", "volume band karo", "volume mute",
        )) or re.match(r"^(?:mute\s+|.+\s+mute)$", low):
            return {"kind": "mute", "mute": True}

    # 5. Volume Down / Up / Exact Percent
    nums = [int(w) for w in low.replace("%", " ").split() if w.isdigit()]
    has_vol_noun = bool(re.search(r"\b(?:volume|vol|sound|awaz|awaaz)\b", low))

    if (has_vol_noun and any(w in words or w in low for w in (
        "down", "decrease", "lower", "reduce", "less", "kam", "dhima", "dhimi", "dheemi"
    ))) or low in ("quieter", "dhimi karo", "down vol", "vol down", "down the volume"):
        val = nums[0] if nums else 10
        is_abs = bool(nums and ("to " in low or " at " in low) and "to" in low.split("vol")[-1])
        return {"kind": "volume_down", "value": val, "is_abs": is_abs}

    if (has_vol_noun and any(w in words or w in low for w in (
        "up", "increase", "raise", "higher", "more", "badhao", "badha", "tez"
    ))) or low in ("louder", "tez karo", "up vol", "vol up", "up the volume"):
        val = nums[0] if nums else 10
        is_abs = bool(nums and ("to " in low or " at " in low) and "to" in low.split("vol")[-1])
        return {"kind": "volume_up", "value": val, "is_abs": is_abs}

    if any(p in low for p in (
        "set volume", "change volume", "put volume", "volume to", "volume at", "volume ="
    )) or (re.search(r"\bvolume\b", low) and nums):
        return {"kind": "volume_set", "value": nums[0] if nums else None}

    return None


def handle_instant_media_volume(text: str, detected_lang: str | None = None) -> bool:
    """Execute instant local media & volume commands before generic open/close/tab/chat routing."""
    global pending_action
    parsed = parse_instant_media_volume(text)
    if not parsed:
        return False

    active_lang = detected_lang if detected_lang is not None else _current_lang
    is_hi = is_hinglish_mode(active_lang)
    kind = parsed["kind"]

    if kind == "media":
        action = parsed["action"]
        prefer_video = bool(parsed.get("prefer_video"))
        if action == "play":
            if handle_active_media_toggle("playpause"):
                return True
            log("ACTION", "No active media found — falling back to YouTube preset")
            youtube_play_song("")
            return True
        media_action(action, prefer_video=prefer_video)
        return True

    if kind == "mute":
        control_mute(bool(parsed["mute"]))
        return True

    if kind == "volume_down":
        n = int(parsed.get("value") or 10)
        if parsed.get("is_abs"):
            nv = max(0, min(100, n))
            set_system_volume_raw(nv)
        else:
            cur = get_current_volume_percent()
            nv = max(0, cur - n)
            set_system_volume_raw(nv)
        time.sleep(0.05)
        speak(f"Volume {nv} percent par kar diya hai." if is_hi else f"Volume decreased to {nv} percent.")
        return True

    if kind == "volume_up":
        n = int(parsed.get("value") or 10)
        if parsed.get("is_abs"):
            nv = max(0, min(100, n))
            set_system_volume_raw(nv)
        else:
            cur = get_current_volume_percent()
            nv = min(100, cur + n)
            set_system_volume_raw(nv)
        time.sleep(0.05)
        speak(f"Volume {nv} percent par badha diya hai." if is_hi else f"Volume increased to {nv} percent.")
        return True

    if kind == "volume_set":
        val = parsed.get("value")
        if val is not None:
            set_volume(int(val))
        else:
            speak("Kitna volume percent rakhna hai?" if is_hi else "What volume percentage?")
            pending_action = "volume"
        return True

    return False


def is_local_command_intent(text: str) -> bool:
    """True when `text` expresses a clear local/action command (not passive background chatter)."""
    low = _norm_intent_text(text)
    if not low:
        return False
    if parse_instant_media_volume(low) is not None:
        return True
    if (
        is_capability_question(low)
        or (
            not _is_compound_app_notification_command(low)
            and is_notification_recall_command(low)
        )
        or is_self_shutdown_command(low)
        or is_active_window_close_command(low)
        or is_thanks_command(low)
        or parse_translation_request(low) is not None
        or parse_open_command(low) is not None
    ):
        return True
    # Deterministic verified system controls beat chat/followups too.
    try:
        from system_controls import parse_system_control_intent
        if parse_system_control_intent(low) is not None:
            return True
    except Exception:
        pass
    cmd_starters = (
        "open ", "close ", "exit ", "quit ", "kill ", "launch ", "start ",
        "switch to ", "go to ", "show me ", "bring up ", "focus ", "search ",
        "play ", "set timer", "timer ", "alarm ", "remind ", "take screenshot", "screenshot",
        "check ", "read ", "find ", "delete ", "restart ", "shutdown ",
    )
    if low.startswith(cmd_starters):
        return True
    cmd_keywords = (
        "battery", "bty", "notes", "note ", "tasks", "task ",
        "notification", "messages", "message ", "whatsapp", "instagram",
        "weather", "mausam", "barish", "temperature", "news", "khabar", "samachar",
        "matlab", "meaning", "briefing", "aaj ka status", "system status",
        "disk space", "ram usage", "cpu", "wifi", "bluetooth", "disconnect",
        "brightness", "dim screen", "settings",
        "night mode", "new tab", "close tab", "next tab", "previous tab",
        "kholo", "band karo", "band kar", "batao", "bataiye", "kijiye",
        "file search", "wala file", "is file ko", "keep an eye", "nazar rakho",
        "watch antigravity", "context reset", "naya topic", "forget previous",
        "shut yourself", "apne aap ko", "band ho jao", "what time", "kya time",
        "kitne baje", "samay", "tarikh", "date", "lock screen", "sleep",
        "show me where", "kahan click", "kidhar click", "guide me", "highlight ",
    )
    return any(k in low for k in cmd_keywords)


_SUGGESTED_ACTION_CONFIRM_RE = re.compile(
    r"^(?:y|yes|yeah|yep|yup|haan|han|ha|ji|ji\s+haan|ok|okay|sure|karo|kar\s*do|kholo|khol\s*do|open\s+it|do\s+it|check\s+(?:it|karo)|go\s+ahead)\b",
    re.IGNORECASE,
)
_SUGGESTED_ACTION_CANCEL_RE = re.compile(
    r"^(?:n|no|nah|nope|nahi|mat\s+karo|rehne\s+do|cancel)\b",
    re.IGNORECASE,
)


def _handle_pending_suggested_action(raw_text: str, detected_lang: str | None = None) -> bool:
    """Execute a real suggested_action when user confirms ('Yes'/'Haan') instead of fake-chatting."""
    slot = _memory.get_pending_slot()
    action = {}
    has_action = False
    if isinstance(slot, dict) and slot.get("type") == "suggested_action":
        action = slot.get("action") if isinstance(slot.get("action"), dict) else {}
        has_action = bool(action)
    if not has_action:
        pending = _memory.get_pending_action()
        if isinstance(pending, dict) and pending.get("type"):
            action = pending
            has_action = True
    if not has_action:
        return False
    low = _norm_intent_text(raw_text)
    if _SUGGESTED_ACTION_CANCEL_RE.match(low):
        _memory.clear_pending_slot()
        _memory.clear_pending_action()
        if has_pending_context():
            pop_context()
        say_localized("Okay, I won't do that.", "Theek hai Ariyan, nahi karta.", lang=detected_lang or _current_lang)
        return True
    if not _SUGGESTED_ACTION_CONFIRM_RE.match(low):
        return False

    _memory.clear_pending_slot()
    _memory.clear_pending_action()
    if has_pending_context():
        pop_context()
    _last_ai_question.clear()

    active_lang = detected_lang or _current_lang
    from system_controls import execute_pending_action
    res = execute_pending_action(action, lang=active_lang)
    log("ACTION", f"Executed pending suggested_action={action} ok={res.get('ok')}")
    _memory.update_current_turn(route=f"pending_action:{action.get('type', '')}", meta={"action": action})
    _sync_recent_turns()
    if not res.get("handled_speech") and res.get("speech"):
        tts_txt = res.get("tts_text") if is_hinglish_mode(active_lang) else None
        if tts_txt:
            try:
                speak(res["speech"], mode="answer" if res.get("ok") else "warning", tts_text=tts_txt)
            except TypeError:
                speak(res["speech"], mode="answer" if res.get("ok") else "warning")
        else:
            speak(res["speech"], mode="answer" if res.get("ok") else "warning")
    return True


# ========= MAIN COMMAND HANDLER =========
_BATTERY_STATUS_QUICK_RE = re.compile(
    r"^(?:(?:what(?:'s| is)|check|show|tell me)\s+(?:the\s+)?)?"
    r"battery(?:\s+(?:status|level|percent|percentage|charge))?"
    r"(?:\s+(?:now|please))?[?.!]*$",
    re.IGNORECASE,
)


def _read_battery_status_once() -> tuple[int | None, bool | None, bool]:
    """Return (percent, ac_online, has_battery) quickly without network calls."""
    try:
        bat = psutil.sensors_battery()
    except Exception:
        bat = None
    if bat is not None:
        try:
            pct = int(round(float(bat.percent)))
            return pct, bool(bat.power_plugged), True
        except Exception:
            pass
    try:
        import ecosystem_sync  # lazy: keep startup free of feature imports
        diag = ecosystem_sync.read_battery_diagnostics()
        pct_raw = diag.get("charge_percent")
        has_bat = bool(diag.get("has_battery"))
        ac = bool(diag.get("ac_online")) if diag.get("ac_online") is not None else None
        pct = int(round(float(pct_raw))) if (has_bat and pct_raw is not None) else None
        return pct, ac, has_bat
    except Exception:
        return None, None, False


def _answer_battery_status_concise(lang: str | None) -> None:
    """Single-sentence battery percent + AC power status (never daily briefing)."""
    pct, ac_online, has_battery = _read_battery_status_once()
    if has_battery and pct is not None:
        if is_hinglish_mode(lang):
            ac_phrase = "AC power se connected hai" if ac_online else "AC power se connected nahi hai"
            msg = f"Battery {pct} percent par hai aur {ac_phrase}."
        else:
            ac_phrase = "plugged into AC power" if ac_online else "not plugged into AC power"
            msg = f"Battery is at {pct} percent and {ac_phrase}."
    elif ac_online is True:
        msg = (
            "Is system mein battery detect nahi hui hai aur ye AC power par chal raha hai."
            if is_hinglish_mode(lang)
            else "No battery is detected and the system is running on AC power."
        )
    elif ac_online is False:
        msg = (
            "Battery detect nahi hui hai aur AC power status bhi off dikh raha hai."
            if is_hinglish_mode(lang)
            else "No battery is detected and AC power status is unavailable."
        )
    else:
        msg = (
            "Battery status abhi read nahi ho pa raha hai."
            if is_hinglish_mode(lang)
            else "Battery status could not be read right now."
        )
    try:
        _memory.update_current_turn(
            route="battery_status",
            meta={"percent": pct, "ac_online": ac_online, "has_battery": has_battery},
        )
        _sync_recent_turns()
    except Exception:
        pass
    speak(msg, mode="answer")


# ========= SPOTIFY WEB / PWA COMMAND ROUTING =========
_SPOTIFY_RENDER_WAIT_S = 2.8
_SPOTIFY_GENERIC_QUERIES = {
    "", "song", "songs", "music", "track", "tracks", "playlist", "playlists",
    "spotify", "it", "this", "that", "something", "anything", "now", "please",
}


def _parse_spotify_command(text: str) -> dict | None:
    """Parse Spotify web commands into the system_controls spotify_open shape.

    Supports: "open spotify", "play my liked music/songs", "play <song> on
    spotify", "open spotify and play ...", "resume spotify", "search <q> on
    spotify". Pure non-Spotify media/chat queries return None.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    low = _norm_intent_text(raw)
    if not low:
        return None
    has_spotify = bool(re.search(r"\bspotify\b", low))
    liked_topic = bool(
        re.search(
            r"\b(?:liked|favorite|favourite)\s+(?:music|songs?|tracks?|playlist|likes)\b",
            low,
        )
        or re.search(r"\bmy\s+liked\s+(?:music|songs?|tracks?|playlist)?\b", low)
        or re.search(r"\bmy\s+(?:favorite|favourite)\s+(?:music|songs?|tracks?|playlist)\b", low)
    )
    play_liked = bool(
        re.match(
            r"^(?:(?:can|could|would)\s+you\s+|please\s+|insane[\s,]+)?"
            r"(?:play|start|open|put\s+on|resume|continue)\s+"
            r"(?:my\s+)?(?:liked|favorite|favourite)\b",
            low,
        )
    )
    if not (has_spotify or play_liked or (liked_topic and low.startswith(("play ", "open ", "start ")))):
        return None
    if has_spotify and not play_liked:
        command_like = bool(
            re.match(
                r"^(?:(?:can|could|would)\s+you\s+|please\s+|insane[\s,]+)?"
                r"(?:open|launch|start|play|resume|continue|search|find|look\s+up|put|listen|run|spotify)\b",
                low,
            )
        )
        if not command_like:
            return None

    # A compound non-music action (e.g. "open spotify and check notifications")
    # must stay with DesktopEngine instead of opening Spotify alone.
    has_music_action = bool(
        re.search(
            r"\b(?:play|resume|continue|search|find|look\s+up|liked|favorite|favourite|music|songs?)\b",
            low,
        )
    )

    if liked_topic or play_liked:
        return {
            "kind": "spotify_open",
            "mode": "liked",
            "query": "",
            "vision_play_goal": "click_first_track",
        }

    # Explicit search: "search <q> on spotify", "find <q> on spotify", "search spotify for <q>"
    q = ""
    m = re.search(
        r"\b(?:search|find|look\s+up)\s+(?:for\s+)?spotify(?:\s+for)?\s+(.+)$",
        raw,
        re.IGNORECASE,
    )
    if not m:
        m = re.search(
            r"\b(?:search|find|look\s+up)\s+(?:for\s+)?(.+?)(?:\s+(?:on|in)\s+spotify)?$",
            raw,
            re.IGNORECASE,
        )
    if m:
        q = re.sub(r"\s+", " ", m.group(1)).strip(" .,!?;:")
        q = re.sub(r"\s+(?:on|in)\s+spotify\b.*$", "", q, flags=re.IGNORECASE).strip()
        if q.lower() in _SPOTIFY_GENERIC_QUERIES:
            q = ""
        if q:
            return {
                "kind": "spotify_open",
                "mode": "search",
                "query": q,
                "vision_play_goal": "search_and_play",
            }

    # "play <song/query> on spotify" / "open spotify and play <query>" / "spotify play <query>"
    m = re.search(r"\bplay\s+(.+)$", raw, re.IGNORECASE)
    if m:
        candidate = m.group(1)
        candidate = re.sub(
            r"\s+(?:on|in)\s+spotify\b.*$", "", candidate, flags=re.IGNORECASE
        ).strip()
        candidate = re.sub(r"\bspotify\b", " ", candidate, flags=re.IGNORECASE)
        candidate = re.sub(r"\s+", " ", candidate).strip(" .,!?;:")
        candidate = re.sub(
            r"^(?:my|the|some|a|an)\s+", "", candidate, flags=re.IGNORECASE
        ).strip()
        if candidate.lower() not in _SPOTIFY_GENERIC_QUERIES:
            return {
                "kind": "spotify_open",
                "mode": "search",
                "query": candidate,
                "vision_play_goal": "search_and_play",
            }
        return {
            "kind": "spotify_open",
            "mode": "resume",
            "query": "",
            "vision_play_goal": "resume_playback",
        }

    if re.search(r"\b(?:resume|continue|play)\b", low):
        return {
            "kind": "spotify_open",
            "mode": "resume",
            "query": "",
            "vision_play_goal": "resume_playback",
        }

    if has_spotify:
        if re.search(r"\band\b", low) and not has_music_action:
            return None
        return {
            "kind": "spotify_open",
            "mode": "open",
            "query": "",
            "vision_play_goal": None,
        }
    return None


def _spotify_vision_goal(mode: str, query: str = "") -> str:
    if mode == "liked":
        return (
            "On the open Spotify Web Player page, click the green Play button on the "
            "Liked Songs header to start playing your liked songs."
        )
    if mode == "search":
        target = query or "the song"
        return (
            f"On the open Spotify Web Player search results, click Play on the top "
            f"matching song or playlist result for {target!r} to start playing it."
        )
    return (
        "On the open Spotify Web Player page, click the Play button in the bottom "
        "player bar to resume playback."
    )


def _spotify_wait_cancelled() -> bool:
    if _assistant_quitting:
        return True
    ks = _kill_switch()
    if ks is not None:
        try:
            return bool(ks.is_aborted())
        except Exception:
            pass
    return False


def _wait_spotify_render(seconds: float | None = None) -> bool:
    """Wait for Spotify Web to render; returns False if quit/abort cancelled."""
    total = _SPOTIFY_RENDER_WAIT_S if seconds is None else float(seconds)
    remaining = max(0.0, total)
    while remaining > 0.0:
        if _spotify_wait_cancelled():
            return False
        step = min(0.1, remaining)
        time.sleep(step)
        remaining -= step
    return not _spotify_wait_cancelled()


def _run_spotify_vision_goal(goal: str, lang: str | None = None) -> dict | None:
    """Run a focused Skydive Vision goal for the already-open Spotify Web page."""
    try:
        from desktop_automation import engine as da_engine
        try:
            from desktop_automation import kill_switch
            if kill_switch.is_aborted() or _consume_kill_switch_abort("spotify"):
                return None
        except Exception:
            pass
        _bridge_set_state("acting", speaker="none", audio_level=0.0, status_text="Spotify")
        try:
            res = da_engine.run_vision_task(
                goal=goal,
                lang=lang or _current_lang,
                mode="drive",
                max_steps=5,
                confirm_callback=ask_confirmation,
                status_callback=lambda st, txt: _bridge_set_state(
                    "error" if st == "error" else "acting",
                    speaker="none",
                    audio_level=0.0,
                    status_text=str(txt or "Spotify")[:12],
                ),
            )
        finally:
            _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
        ok = bool(isinstance(res, dict) and res.get("ok"))
        log("ACTION", f"Spotify Skydive Vision goal={goal!r} ok={ok}")
        try:
            _memory.update_current_turn(
                route="spotify_vision" if ok else "error",
                meta={"goal": goal, "ok": ok},
            )
            _sync_recent_turns()
        except Exception:
            pass
        return res if isinstance(res, dict) else None
    except Exception as e:
        log("ERROR", f"Spotify Vision failed: {e}")
        return None


def handle_spotify_command(text: str, detected_lang: str | None = None) -> bool:
    """Route Spotify open/liked/search/resume commands through system_controls."""
    parsed = _parse_spotify_command(text)
    if not parsed:
        return False
    lang = detected_lang if detected_lang is not None else _current_lang
    res: dict = {}
    try:
        # Ensure urllib.parse is loaded for system_controls.build_spotify_web_url search URLs.
        import urllib.parse  # noqa: F401
        from system_controls import execute_system_control
        got = execute_system_control(dict(parsed), lang=lang)
        if isinstance(got, dict):
            res = got
    except Exception as e:
        log("ERROR", f"Spotify web handler failed: {e}")
    mode = str(res.get("mode") or parsed.get("mode") or "open").strip().lower()
    query = str(res.get("query") or parsed.get("query") or "").strip()
    if query.lower() in _SPOTIFY_GENERIC_QUERIES:
        query = ""
    if mode == "open":
        log("ACTION", "Spotify web handler mode=open (no Vision)")
        speak("Opening Spotify.", mode="answer")
        return True
    if mode == "liked":
        status = "Opening your liked songs on Spotify."
    elif mode == "search":
        status = (
            f"Opening Spotify to play {query}."
            if query else "Opening Spotify."
        )
    else:
        mode = "resume"
        status = "Opening Spotify to resume playback."
    speak(status, mode="answer")
    if not _wait_spotify_render():
        log("ACTION", "Spotify Vision cancelled during render wait")
        return True
    _run_spotify_vision_goal(_spotify_vision_goal(mode, query), lang=lang)
    return True


def _handle_command_impl(raw: str, detected_lang: str | None = None, _repaired: bool = False):
    global pending_action, silent_mode, free_commands_left, wake_word_use_count, _current_lang

    if _consume_kill_switch_abort("command"):
        return
    if detected_lang is not None:
        _current_lang = detected_lang
    active_lang = detected_lang if detected_lang is not None else _current_lang

    raw_low = raw.strip().lower()
    if _CONTEXT_RESET_RE.search(raw_low):
        clear_conversation_memory()
        log("ACTION", "Conversation memory cleared by user command")
        say_localized(
            "Got it Ariyan, I cleared our previous conversation. Fresh start!",
            "Theek hai Ariyan, purani baat clear kar di hai. Naye sire se baat karte hain!",
            lang=active_lang,
        )
        return

    if not _repaired:
        _record_turn(user_text=raw, lang=active_lang)
    # Instant local "what can you do?" handler - zero network / zero LLM calls.
    cap_reply = get_capability_reply(raw_low)
    if cap_reply:
        if is_hinglish_mode(active_lang):
            from capability_intent import _HI_ROMAN_REPLY
            cap_reply = _HI_ROMAN_REPLY
        log("ACTION", "Capability question answered locally (instant)")
        speak(cap_reply, mode="answer")
        return

    # Self-shutdown / quit-assistant intent MUST run before greetings and OS
    # shutdown: Windows only powers off when pc/laptop/computer/system is named.
    if is_self_shutdown_command(raw_low):
        log("ACTION", "Assistant self-shutdown intent (Windows stays on)")
        shutdown_self(
            "Insane band kar raha hoon, phir milte hain."
            if is_hinglish_mode(active_lang) else "Shutting down Insane. See you soon."
        )
        return

    # Active-window close MUST run before app-name close (raw before Hinglish rewrite).
    if is_active_window_close_command(raw_low):
        _handle_close_active_window()
        return

    # Structured pending_action confirmation ("Yes." after a chat offer) MUST execute real code first.
    if _handle_pending_suggested_action(raw.strip(), detected_lang=active_lang):
        return

    # Structured WhatsApp/messaging slot-filling & real execution BEFORE translation/repair/chat.
    if handle_messaging_command(raw.strip(), detected_lang=active_lang):
        return

    # Direct translation requests (English / Hinglish / Devanagari) via Gemini.
    if handle_translation_request(raw_low):
        return

    # Spoken inline / follow-up self-correction ("open Word, sorry Chrome", "Word nahi, WhatsApp kholo")
    if not _repaired:
        import intent_repair
        corrected, old_frag, new_frag = intent_repair.apply_self_correction(raw, recent_turns=_recent_turns)
        if old_frag and new_frag and corrected.lower() != raw_low:
            log("CORRECTED", f"'{old_frag}' -> '{new_frag}'")
            raw = corrected
            raw_low = corrected.strip().lower()
            _record_turn(user_text=raw)

    # Direct concise battery + AC status must bypass fast-repair to daily briefing.
    if _BATTERY_STATUS_QUICK_RE.match(raw_low.strip()):
        log("ACTION", "Battery status: concise battery + AC power readout")
        _answer_battery_status_concise(active_lang)
        return

    # Fast 0ms local clipped/fragment repair (e.g. "open what", "open insta", "battery hel", "usko band karo")
    if not _repaired:
        import intent_repair
        local_fix = intent_repair.fast_repair_command(
            raw_low,
            recent_turns=_recent_turns,
            memory_context=_memory.get_recent_context_dict(),
        )
        if local_fix and local_fix.get("repaired_text") and local_fix["repaired_text"].lower() != raw_low:
            log("INFO", f"Fast intent repair: '{raw_low}' -> '{local_fix['repaired_text']}' ({local_fix['intent']})")
            handle_command(local_fix["repaired_text"], detected_lang=active_lang, _repaired=True)
            return

    # Spotify Web/PWA commands (open / liked songs / search / resume) MUST run
    # ahead of fuzzy app-open, generic media, Windows system controls, YouTube
    # and web-search/LLM fallbacks.
    if handle_spotify_command(raw.strip(), detected_lang=active_lang):
        return

    # Offline-safe fuzzy open-app launcher: "o penu whatsapp" -> open whatsapp
    # (never falls through to 503 chat/settings fallback or queues stale open_app).
    if not _repaired:
        fuzzy_app = _match_fuzzy_open_app(raw_low)
        if fuzzy_app:
            log("ACTION", f"Fuzzy open-app route: '{raw_low}' -> open {fuzzy_app}")
            try:
                _memory.clear_pending_slot()
                _memory.clear_pending_action()
            except Exception:
                pass
            smart_open_app(fuzzy_app)
            return

    # Instant local Media & Volume commands (EN / Hindi / Hinglish) BEFORE open/close/tab/chat routing.
    raw_clean = raw.strip()
    if handle_instant_media_volume(raw_clean, detected_lang=active_lang):
        return

    # Verified Windows system controls (brightness, WinRT Bluetooth, BT disconnect, time/date, Settings).
    if handle_system_control_command(raw_clean, detected_lang=active_lang):
        return

    # Lazy-loaded narrated message check, desktop automation,
    # coder relay, cloud job, ecosystem sync, and web intel handlers.
    # Compound app/site commands that mention notifications belong to
    # DesktopEngine / Skydive Vision, not the local wpndatabase summary.
    compound_app_notification = _is_compound_app_notification_command(raw_clean)
    if (
        not compound_app_notification
        and handle_narrated_message_check(raw_clean, detected_lang=active_lang)
    ):
        return
    if handle_watcher_command(raw_clean, detected_lang=active_lang):
        return
    if handle_system_admin_command(raw_clean, detected_lang=active_lang):
        return
    if handle_file_explorer_command(raw_clean, detected_lang=active_lang):
        return
    if handle_guide_annotate_command(raw_clean, detected_lang=active_lang):
        return
    if handle_desktop_automation(raw_clean, detected_lang=active_lang):
        return
    if (
        not compound_app_notification
        and handle_notification_recall(raw_clean, detected_lang=active_lang)
    ):
        return
    if handle_relay_command(raw_clean):
        return
    if handle_cloud_command(raw_clean):
        return
    if handle_ecosystem_command(raw_clean, detected_lang=active_lang):
        return
    if handle_web_intel_command(raw_clean, detected_lang=active_lang, recent_turns=_recent_turns):
        return

    cmd = translate_hindi(raw_low)
    if not cmd: return
    log("ACTION", f"Processing: '{cmd}'")
    if is_self_shutdown_command(cmd):
        log("ACTION", "Assistant self-shutdown intent (translated)")
        shutdown_self(
            "Insane band kar raha hoon, phir milte hain."
            if is_hinglish_mode(active_lang) else "Shutting down Insane. See you soon."
        )
        return
    if is_active_window_close_command(cmd):
        _handle_close_active_window()
        return

    # Multilingual installed-app-first launcher (Hinglish / Devanagari triggers).
    parsed_open = parse_open_command(raw_low)
    if parsed_open and parsed_open["trigger"] not in ("open", "launch", "start", "run"):
        smart_open_app(parsed_open["canonical"])
        return

    # Lazy-loaded desktop automation, coder relay, and cloud job handlers.
    if handle_desktop_automation(cmd, detected_lang=active_lang):
        return
    if handle_relay_command(cmd):
        return
    if handle_cloud_command(cmd):
        return

    # Window switching
    if any(t in cmd for t in ["previous window","last window","go back","switch back",
                               "previous app","last app","alt tab","back window","pichli window"]):
        switch_previous_window(); speak("Switched to previous window."); return

    for trigger in ["switch to","go to","show me","bring up","focus on",
                    "switch window","open window","take me to","navigate to",
                    "switch app","change window","change to","move to",
                    "window switch","le chalo","dikha do","us par jao"]:
        if trigger in cmd:
            target = cmd.replace(trigger,"").strip()
            for noise in ["the","my","app","application","window","tab","please"]:
                target = target.replace(noise,"").strip()
            if not target: switch_previous_window(); speak("Switched."); return
            beep_working(1)
            if switch_to_window(target):
                speak(f"Switched to {target}.")
            else:
                reply = ask_and_wait(f"I could not find {target}. Is it open? Say yes to try again.", timeout=7)
                if any(w in reply for w in ["yes","yeah","yep","it is","open","haan","ji"]):
                    if switch_to_window(target): speak(f"Found it. Switched to {target}.")
                    else: speak(f"{target} is not visible.", mode="warning")
                else: speak("Okay, no problem.")
            return

    # Tab control
    if "next tab" in cmd:     tab_control("next");  speak("Next tab.");  return
    if "previous tab" in cmd or "back tab" in cmd: tab_control("previous"); speak("Previous tab."); return
    if "close tab" in cmd:    tab_control("close"); speak("Closed the tab."); return
    if "new tab" in cmd:
        import pyautogui
        pyautogui.hotkey("ctrl","t"); speak("New tab."); return
    if "reopen tab" in cmd:
        import pyautogui
        pyautogui.hotkey("ctrl","shift","t"); speak("Reopened tab."); return

    # Notes/calendar quick automations
    if any(x in cmd for x in ["write down","write this down","take a note","open notes","create note"]):
        os.system("start notepad")
        speak("I've opened your notes. What would you like to write down?")
        return
        
    if any(x in cmd for x in ["remind me","set a reminder","open calendar"]):
        os.system("start outlookcal:")
        speak("I've opened your calendar for the reminder.")
        return

    # Multi-close
    if "close" in cmd and " and " in cmd:
        for p in [p.strip() for p in cmd.split("and") if p.strip()]:
            handle_command(p if "close" in p else "close " + p)
        return

    # Night mode
    if any(x in cmd for x in ["night mode on","night light on","enable night mode","turn on night mode","yellow screen","warm screen"]):
        toggle_night_mode(True); return
    if any(x in cmd for x in ["night mode off","night light off","disable night mode","turn off night mode","normal screen"]):
        toggle_night_mode(False); return

    # App open
    open_words = ["open","launch","start","run","show"]
    prefer_web  = any(x in cmd for x in ["browser","web","website","on chrome","on edge","on google"])
    prefer_app  = any(x in cmd for x in ["app","application","desktop"])
    prefer_mode = "web" if prefer_web else ("app" if prefer_app else "auto")
    for ow in open_words:
        if cmd.startswith(ow+" ") or f" {ow} " in cmd:
            after = cmd.split(ow,1)[1].strip()
            if " and " in after:
                for part in [p.strip() for p in after.split(" and ") if p.strip()]:
                    for ow2 in open_words: part = part.replace(ow2,"").strip()
                    smart_open_app(part, prefer_mode)
                return
            for noise in ["please","now","quickly","website","browser"]:
                after = after.replace(noise,"").strip()
            if smart_open_app(after, prefer_mode, speak_unresolved=_repaired):
                return
            break

    # App close
    for cw in ["close","exit","quit","kill"]:
        if cmd.startswith(cw+" "):
            after = cmd.split(cw,1)[1].strip()
            if any(x in after for x in ["all","everything","all apps","all windows","every app","all open"]):
                beep_working(3)
                for entry in APP_REGISTRY.values():
                    if "process" in entry and entry["process"].lower() not in PROTECTED:
                        actions.terminate_process_by_name(entry["process"], protected=PROTECTED)
                try:
                    for win in gw.getAllWindows():
                        if not win.title or not win.visible: continue
                        if any(p.lower() in win.title.lower() for p in
                               ["task manager","cmd","command prompt","powershell","insane","python","windows terminal"]): continue
                        try: win.close(); time.sleep(0.05)
                        except: pass
                except: pass
                for proc in ["chrome.exe","msedge.exe","brave.exe","firefox.exe","Spotify.exe","Discord.exe",
                             "WhatsApp.exe","Telegram.exe","Teams.exe","Zoom.exe","steam.exe","notepad.exe",
                             "WINWORD.EXE","EXCEL.EXE","POWERPNT.EXE","vlc.exe"]:
                    _run_silent(f'taskkill /F /IM "{proc}" /T', shell=True, capture_output=True)
                speak("Closed all applications."); return
            smart_close_app(after); return
    m_suffix_close = re.match(
        r"^(.+?)\s+(?:ko\s+)?(?:close|exit|quit|kill|band)(?:\s+(?:kar(?:o|do)?|kro|do|karna))?$",
        cmd,
    )
    if m_suffix_close:
        target = m_suffix_close.group(1).strip()
        if target:
            smart_close_app(target)
            return

    # Direct browser apps
    DIRECT_BROWSER_APPS = {
        "gmail":"https://mail.google.com","google mail":"https://mail.google.com",
        "my mail":"https://mail.google.com","amazon":"https://www.amazon.in",
        "amazon india":"https://www.amazon.in","claude":"https://claude.ai",
        "claude ai":"https://claude.ai","anthropic":"https://claude.ai",
    }
    for app_name, url in DIRECT_BROWSER_APPS.items():
        if app_name in cmd or fuzz.ratio(app_name, cmd) > 80:
            beep_working(2); _open_url(url); speak(f"Opening {app_name.title()} in browser."); return

    # Knowledge questions
    knowledge_starters = [
        "who is","who was","who are","who were","what is","what are","what was","what were",
        "tell me about","explain","define","describe","how does","how did","how do","how was",
        "why is","why was","why does","why did","when was","when is","when did",
        "where is","where was","where are","can you sing","can you dance","can you rap","can you tell",
        "are you","do you","did you",
    ]
    command_verbs = ["open","close","play","search","find","launch","start",
                     "turn","set","switch","show","go to","volume","brightness"]
    if (any(cmd.startswith(k+" ") or cmd.startswith(k+",") or cmd==k for k in knowledge_starters)
            and not any(v in cmd for v in command_verbs)):
        clean_q = cmd.replace("insane","").replace(",","").strip()
        ans = get_quick_answer(clean_q)
        if ans: speak(ans, mode="answer"); return
        reply = ask_gemini(clean_q)
        speak(reply if reply else f"I could not find an answer for {clean_q}.", mode="answer"); return

    # Weather
    if any(w in cmd for w in ["weather","temperature","forecast","climate","rain","sunny","cloudy","humidity"]):
        location = cmd
        for noise in ["what is the","weather of","weather in","weather at","weather","temperature in",
                      "search for","search","condition of","current","today","forecast for"]:
            location = location.replace(noise," ")
        location = " ".join(location.split()).strip()
        speak(f"Searching weather for {location if location else 'today'}.")
        search_in_browser(f"weather {location}" if location and len(location) > 1 else "weather today", "chrome"); return

    # ── YouTube play — catches ALL "play X" variations ──────────────────
    def _extract_song_name(raw: str) -> str:
        """
        Strip 'play' and all platform/filler noise from a play command.
        Returns the clean song/query string, or '' if nothing meaningful left.
        """
        s = raw.lower().strip()
        # Remove platform suffixes first
        for suffix in ["on youtube","in youtube","on brave","in brave",
                       "on spotify","in spotify","on google","on chrome"]:
            if s.endswith(" " + suffix): s = s[: -(len(suffix)+1)].strip()
        # Remove leading 'play' verb
        if s.startswith("play "): s = s[5:].strip()
        elif s == "play":         s = ""
        # Remove generic filler words that add no song info
        filler = {"a","an","the","some","me","for me","something","anything",
                  "song","songs","music","track","video","youtube","brave",
                  "on","in","from","now","please"}
        words = [w for w in s.split() if w not in filler]
        return " ".join(words).strip()

    # ── Active Media First (before YouTube preset) ───────────────────────
    # Generic play/resume/pause phrases control active GSMTC or browser media
    # first; YouTube preset opens ONLY when explicitly asked or no media exists.
    _GENERIC_MEDIA_PLAY = {
        "play", "resume", "continue", "play it", "play this", "play that",
        "play the video", "play video", "play music", "play song",
        "resume music", "continue music", "video chalao", "chalao", "gaana chalao",
    }
    _GENERIC_MEDIA_PAUSE = {
        "pause", "pause it", "pause this", "pause the video", "pause video",
        "pause music", "pause song", "stop music", "video roko", "roko",
    }
    if cmd in _GENERIC_MEDIA_PAUSE or any(
        cmd.startswith(x) for x in ("pause music", "pause song", "stop music", "pause the video", "pause the song")
    ):
        media_action("pause")
        return
    if cmd in _GENERIC_MEDIA_PLAY:
        if handle_active_media_toggle("playpause"):
            return
        log("ACTION", "No active media found — falling back to YouTube preset")
        youtube_play_song("")
        return
    if "youtube preset" in cmd or "my preset" in cmd:
        log("ACTION", "Explicit YouTube preset requested")
        youtube_play_song("")
        return

    if cmd.startswith("play") and not any(cmd.startswith(x) for x in [
        "play pause", "play next", "play previous",
    ]):
        song = _extract_song_name(cmd)
        if not song and handle_active_media_toggle("playpause"):
            return
        log("ACTION", f"Play -> YouTube: '{song if song else '[preset]'}'")
        youtube_play_song(song)
        return

    # YouTube search (no "play" keyword — e.g. "on youtube search something")
    yt_search_triggers = ["on youtube","in youtube","youtube search","youtube par","youtube mein","youtube pe"]
    if any(t in cmd for t in yt_search_triggers):
        query = cmd
        for t in yt_search_triggers + ["search","find","look up"]: query = query.replace(t," ")
        youtube_play_song(" ".join(query.split()).strip()); return

    # Google search
    google_triggers = ["on google","in google","google search","google par","on chrome","chrome par","in chrome"]
    if any(t in cmd for t in google_triggers):
        query = cmd
        for t in google_triggers + ["search","find","look up"]: query = query.replace(t," ")
        search_in_browser(" ".join(query.split()).strip(),"chrome"); return

    # Edge search
    edge_triggers = ["on edge","in edge","edge search","edge par","on microsoft edge"]
    if any(t in cmd for t in edge_triggers):
        query = cmd
        for t in edge_triggers + ["search","find","look up","microsoft"]: query = query.replace(t," ")
        search_in_browser(" ".join(query.split()).strip(),"edge"); return

    # General search — detect browser from suffix BEFORE cleaning
    if cmd.startswith("search ") or "search for " in cmd:
        if "in brave" in cmd or "on brave" in cmd:               tb = "brave"
        elif "in edge" in cmd or "on edge" in cmd or "microsoft edge" in cmd: tb = "edge"
        elif "youtube" in cmd:                                    tb = "youtube"
        else:                                                     tb = "chrome"
        query = clean_search_query(cmd)
        if not query: query = cmd.replace("search for","").replace("search","").strip()
        youtube_play_song(query) if tb == "youtube" else search_in_browser(query, tb); return

    # WiFi
    if any(x in cmd for x in ["turn on wifi","turn on the wifi","wifi on","enable wifi","wifi chalu"]): control_wifi(True); return
    if any(x in cmd for x in ["turn off wifi","turn off the wifi","wifi off","disable wifi","wifi band"]): control_wifi(False); return

    # Bluetooth
    if any(x in cmd for x in ["turn on bluetooth","turn on the bluetooth","bluetooth on","enable bluetooth","bt on"]): control_bluetooth(True); return
    if any(x in cmd for x in ["turn off bluetooth","turn off the bluetooth","bluetooth off","disable bluetooth","bt off"]): control_bluetooth(False); return
    
    # Airplane Mode
    if any(x in cmd for x in ["turn on airplane","airplane mode on","aeroplane mode on","flight mode on","enable airplane"]): control_airplane_mode(True); return
    if any(x in cmd for x in ["turn off airplane","airplane mode off","aeroplane mode off","flight mode off","disable airplane"]): control_airplane_mode(False); return

    # Volume
    nums = [int(w) for w in cmd.replace("%"," ").split() if w.isdigit()]
    
    vol_down_triggers = ["quieter", "awaaz kam", "dhimi karo"]
    if ("volume" in cmd and any(w in cmd for w in ["decrease", "down", "lower", "reduce", "less"])) or any(x in cmd for x in vol_down_triggers):
        if nums:
            n = nums[0]
            is_abs = ("to " in cmd or " at " in cmd) and "to" in cmd.split("volume")[-1]
            if is_abs: set_system_volume_raw(n); time.sleep(0.1); speak(f"Volume set to {n} percent.")
            else:
                cur = get_current_volume_percent(); nv = max(0, cur-n)
                set_system_volume_raw(nv); time.sleep(0.1); speak(f"Volume decreased to {nv} percent.")
        else:
            cur = get_current_volume_percent(); nv = max(0, cur-10)
            set_system_volume_raw(nv); time.sleep(0.1); speak(f"Volume decreased to {nv} percent.")
        return

    vol_up_triggers = ["louder", "awaaz badha", "tez karo"]
    if ("volume" in cmd and any(w in cmd for w in ["increase", "up", "raise", "higher", "more"])) or any(x in cmd for x in vol_up_triggers):
        if nums:
            n = nums[0]
            is_abs = ("to " in cmd or " at " in cmd) and "to" in cmd.split("volume")[-1]
            if is_abs: set_system_volume_raw(n); time.sleep(0.1); speak(f"Volume set to {n} percent.")
            else:
                cur = get_current_volume_percent(); nv = min(100, cur+n)
                set_system_volume_raw(nv); time.sleep(0.1); speak(f"Volume increased to {nv} percent.")
        else:
            cur = get_current_volume_percent(); nv = min(100, cur+10)
            set_system_volume_raw(nv); time.sleep(0.1); speak(f"Volume increased to {nv} percent.")
        return

    if "mute" in cmd and "unmute" not in cmd: control_mute(True); return
    if "unmute" in cmd: control_mute(False); return

    vol_set_triggers = ["set volume","change volume","put volume","volume to","volume at","volume ="]
    if any(x in cmd for x in vol_set_triggers) or ("volume" in cmd and nums):
        if nums: set_volume(nums[0])
        else: speak("What volume percentage?"); pending_action = "volume"
        return

    # Brightness
    if any(x in cmd for x in ["increase brightness","brightness up"]): adjust_brightness(10); return
    if any(x in cmd for x in ["decrease brightness","brightness down"]): adjust_brightness(-10); return
    if any(x in cmd for x in ["set brightness","change brightness","brightness to"]):
        nums = [int(w) for w in cmd.replace("%"," ").split() if w.isdigit()]
        if nums: set_brightness(nums[0])
        else: speak("What brightness percentage?"); pending_action = "brightness"
        return

    # Media (next/previous/stop; play/pause/resume handled above via active-media-first)
    if any(x in cmd for x in ["next song","next track","skip song","forward track","next video"]): media_action("next"); return
    if any(x in cmd for x in ["previous song","previous track","back song","previous video"]): media_action("previous"); return
    if any(x in cmd for x in ["stop playing","stop song"]): media_action("stop"); return

    # System
    if any(x in cmd for x in ["turn off screen","screen off","monitor off"]): device_sleep(); return
    if "battery saver" in cmd or "power saving" in cmd: enable_battery_saver(); return

    # Shutdown / Restart — FIXED with threading.Timer
    shutdown_after = ["shutdown after","shut down after","turn off after","power off after",
                      "shutdown in","shut down in","turn off in","power off in",
                      "shutdown my pc after","turn off pc after","shutdown the pc after",
                      "shutdown my computer after","turn off computer after"]
    restart_after  = ["restart after","reboot after","restart system after",
                      "restart in","reboot in","restart my pc after",
                      "restart the system after","restart the computer after"]
    if any(x in cmd for x in shutdown_after): schedule_shutdown(cmd); return
    if any(x in cmd for x in restart_after):  schedule_restart(cmd);  return
    if any(x in cmd for x in ["shutdown now","shut down now","turn off now","shutdown the system",
                               "shut down the system","turn off the computer","turn off the pc","turn off my pc"]):
        immediate_shutdown(); return
    if any(x in cmd for x in ["restart now","restart the system","reboot now","reboot the system",
                               "restart my pc","restart the computer"]):
        immediate_restart(); return
    if any(x in cmd for x in ["cancel shutdown","abort shutdown","stop shutdown","cancel restart"]): cancel_shutdown(); return

    if any(x in cmd for x in ["full screen","fullscreen","maximize","make it big","big screen"]): maximize_active_window(); speak("Maximized."); return
    if "open settings" in cmd or cmd == "settings": _start("ms-settings:"); speak("Opened settings."); return

    # Timer
    if any(x in cmd for x in ["set timer","start timer","timer for","set a timer","countdown"]):
        secs, label = parse_duration_seconds(cmd)
        if secs:
            say_localized(f"Timer set for {label}.", f"Timer {label} ke liye set ho gaya hai.", lang=active_lang)
            set_timer(secs, "Timer")
        else:
            say_localized("How many minutes or seconds for the timer?", "Timer kitne minutes ya seconds ka lagana hai?", lang=active_lang)
        return

    # Alarm
    if "alarm" in cmd and "timer" not in cmd:
        if not set_alarm(raw.strip()):
            _start("ms-clock:")
            say_localized("Clock app opened. Please set your alarm.", "Clock app khol diya hai, alarm set kar lo.", lang=active_lang)
        return

    # Time / date / battery
    if any(x in cmd for x in ["what is the time","current time","time now","kitne baje","time batao"]):
        now_t = datetime.now().strftime('%I:%M %p')
        say_localized(f"The time is {now_t}.", f"Abhi {now_t} baj rahe hain.", mode="answer", lang=active_lang)
        return
    if any(x in cmd for x in ["what is the date","today's date","tarikh batao","aaj ki date"]):
        now_d = datetime.now().strftime('%A, %d %B %Y')
        say_localized(f"Today is {now_d}.", f"Aaj {now_d} hai.", mode="answer", lang=active_lang)
        return
    if any(x in cmd for x in ["battery","charge kitna","battery kitni"]):
        bp = get_battery_percent()
        if bp:
            say_localized(f"Battery is at {bp} percent.", f"Battery {bp} percent hai.", mode="answer", lang=active_lang)
        else:
            say_localized("Cannot read battery.", "Battery level check nahi ho pa raha.", mode="answer", lang=active_lang)
        return

    # News
    if any(x in cmd for x in ["latest news","news update","today's news","news sunao","khabar"]): get_latest_news(); return

    # Thanks (before greetings so 'thank you very much' never matches a greeting)
    if is_thanks_command(cmd) or is_thanks_command(raw_low):
        _memory.update_current_turn(route="thanks")
        _sync_recent_turns()
        if is_hinglish_mode(active_lang):
            speak(random.choice(["Koi baat nahi Ariyan!", "Aapka hamesha swagat hai Ariyan!"]))
        else:
            speak(random.choice(["You're welcome!", "Anytime!"]))
        return

    # Greetings — strict whole-phrase regex, never substring matching
    if is_greeting_command(cmd) or is_greeting_command(raw_low):
        _memory.update_current_turn(route="greeting")
        _sync_recent_turns()
        if is_hinglish_mode(active_lang):
            speak(get_greeting_response(active_lang))
            return
        ans = get_quick_answer(_norm_intent_text(cmd))
        if ans: speak(ans, mode="answer"); return
        speak(get_greeting_response(active_lang)); return

    # Praise
    if any(w in cmd for w in ["thank you","thanks","great job","well done","good job","you are great","amazing","awesome","legend"]):
        speak(random.choice(PRAISE_RESPONSES)); return
    if any(x in cmd for x in ["say something","tell me something","fun fact"]):
        speak(random.choice(FUN_FACTS), mode="answer"); return
    if any(x in cmd for x in ["silent","be quiet","shut up","stop talking"]):
        silent_mode = True; speak("Going silent."); return

    # Quit assistant (never OS shutdown)
    if any(x in cmd for x in ["quit assistant","exit assistant","stop assistant","kill assistant",
                                "insane quit","insane exit","shutdown assistant","close assistant"]):
        log("ACTION", "Quit phrase matched (assistant only)")
        shutdown_self("Shutting down Insane. See you soon.")
        return

    # Type mode
    if "type" in cmd or "start typing" in cmd:
        start_typing_mode(beep_func=lambda: winsound.Beep(900,120), focus_search=True)
        speak("Speak your text.")
        text_to_type = listen_for_command()
        if text_to_type:
            import pyautogui
            pyautogui.typewrite(text_to_type, interval=0.03)
            speak("Say enter to send.")
            confirm = listen_for_command()
            if confirm and any(x in confirm for x in ["enter","send"]): pyautogui.press("enter"); speak("Done.")
        else: speak("Did not hear any text.")
        return

    # Quick answers
    ans = get_quick_answer(cmd)
    if ans: speak(ans, mode="answer"); return

    def _finish_chat_reply(chat_reply: str | None) -> None:
        _memory.update_current_turn(route="chat")
        _sync_recent_turns()
        tts_txt = getattr(_gemini_brain, "last_speech_text", None) if is_hinglish_mode(active_lang) else None
        sugg_action = getattr(_gemini_brain, "last_suggested_action", None)
        if tts_txt:
            try:
                speak(chat_reply, mode="answer", tts_text=tts_txt)
            except TypeError:
                speak(chat_reply, mode="answer")
        else:
            speak(chat_reply, mode="answer")
        if isinstance(sugg_action, dict) and sugg_action.get("type"):
            _memory.set_pending_slot({"type": "suggested_action", "action": sugg_action})
            _memory.set_pending_action(sugg_action, ttl_seconds=10.0)
            log("INFO", f"Stored pending suggested_action={sugg_action}")
        elif chat_reply and chat_reply.strip().endswith("?"):
            _last_ai_question["question"] = chat_reply
            push_context("gemini_followup", handle_gemini_question_response, timeout_secs=15)
            log("INFO", "Insane asked a question — context pushed for auto-reply")

    # Contextual Gemini intent repair fallback for clipped/mixed/ambiguous commands
    if not _repaired and not raw.strip().endswith("?"):
        import intent_repair
        repair = intent_repair.repair_with_gemini(
            raw.strip(),
            lang=active_lang,
            recent_turns=_recent_turns,
            gemini_brain=_gemini_brain,
            memory_context=_memory.get_recent_context_dict(),
            memory_summary=_memory.format_for_llm(max_chars=800),
        )
        if repair:
            conf = float(repair.get("confidence", 0.0))
            repaired_text = str(repair.get("repaired_text") or "").strip()
            intent = str(repair.get("intent") or "").lower()
            if conf >= 0.72 and repaired_text:
                if intent == "chat":
                    reply = ask_gemini(repaired_text, lang=active_lang)
                    if reply:
                        _finish_chat_reply(reply)
                        return
                elif repaired_text.lower() != raw_low:
                    log("INFO", f"Gemini repair ({conf:.2f}, {intent}): '{raw_low}' -> '{repaired_text}'")
                    handle_command(repaired_text, detected_lang=active_lang, _repaired=True)
                    return
            elif intent != "chat" and conf < 0.72 and repair.get("clarify_speech"):
                _memory.update_current_turn(route="clarify")
                _sync_recent_turns()
                speak(repair["clarify_speech"], mode="warning")
                return

    # Route multi-turn conversational sentences (e.g. "Thand lag rahi hai.", "Aur tum?")
    # to Insane AI with full ConversationMemory instead of dropping them as rambling.
    words = cmd.split()
    valid_starters = ["who","what","how","why","when","where","can","will","do","does","is","are","should","could","would","please","tell","say","explain","search"]
    is_valid_question = any(cmd.startswith(q) for q in valid_starters) or cmd.strip().endswith("?")

    if len(words) <= 1 and not is_valid_question:
        import intent_repair
        speak(intent_repair.default_clarify_speech(active_lang), mode="warning")
        return

    reply = ask_gemini(raw.strip() if is_hinglish_mode(active_lang) else cmd, lang=active_lang)
    if reply:
        _finish_chat_reply(reply)
    else:
        _memory.update_current_turn(route="error", meta={"error": "No Gemini response", "failed_cmd": raw.strip()})
        _sync_recent_turns()
        import intent_repair
        speak(intent_repair.default_clarify_speech(active_lang), mode="warning")

def handle_command(raw: str, detected_lang: str | None = None, _repaired: bool = False):
    """Trace-wrapped command entrypoint (one trace turn per user utterance)."""
    global _trace_capture_turn
    if _repaired:
        return _handle_command_impl(raw, detected_lang=detected_lang, _repaired=True)
    if not _trace_capture_turn:
        trace_logger.new_turn()
    _trace_capture_turn = False
    cmd_preview = re.sub(r"\s+", " ", str(raw or "").strip())[:90]
    trace_logger.trace("ROUTE", f"input={cmd_preview!r} lang={detected_lang or _current_lang}")
    trace_logger.trace("EXEC_START", f"cmd={cmd_preview!r}")
    ok = False
    try:
        result = _handle_command_impl(raw, detected_lang=detected_lang, _repaired=_repaired)
        ok = True
        return result
    finally:
        trace_logger.trace("EXEC_END", f"ok={ok}")
        trace_logger.trace("TURN_DONE", f"lang={detected_lang or _current_lang}")


# ========= WAKE WORD DETECTION =========
# Phonetic aliases live in stt_engine (English / Hinglish / Devanagari):
# insane, in sane, in saying, insain, ensane, hey/ok insane, इंसेन ...
WAKE_WORD_VARIANTS = [
    "insane", "in sane", "in saying", "insaying", "insain", "insaine",
    "ensane", "ensain", "hey insane", "ok insane", "okay insane",
    "इंसेन", "इनसेन", "इन्सेन",
]

def detect_wake_word(text: str) -> bool:
    return stt_engine.detect_wake_word(text)

def extract_core_command(text: str) -> str:
    return stt_engine.split_wake_word(text)[1]

# ========= STARTUP =========
DEFAULT_NOTCH_EXE_PATH = r"D:\INSANE-APPS\INSANE-ISLAND\INSANE-Notch.exe"


def _is_process_running(exe_name: str) -> bool:
    target = exe_name.lower()
    for proc in psutil.process_iter(["name"]):
        try:
            pname = (proc.info.get("name") or "").lower()
            if pname == target:
                return True
        except Exception:
            pass
    return False


def ensure_notch_running(
    notch_path: str | None = None,
    popen_fn=None,
) -> bool:
    """Spawn INSANE-Notch.exe detached if enabled and not already running."""
    if os.getenv("INSANE_LAUNCHER_MANAGED", "").strip() == "1":
        return False
    if not INSANE_BRIDGE_ENABLED or not _env_bool("AUTO_LAUNCH_NOTCH", True):
        return False
    target = (notch_path or os.getenv("NOTCH_EXE_PATH", "") or DEFAULT_NOTCH_EXE_PATH).strip().strip('"')
    if not target:
        return False
    exe_name = os.path.basename(target) or "insane-notch.exe"
    if _is_process_running(exe_name):
        log("SYSTEM", f"{exe_name} already running — skipping auto-launch")
        return False
    if not os.path.exists(target):
        log("WARN", f"Notch exe not found at {target}")
        return False
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
        )
    launcher = popen_fn or subprocess.Popen
    launcher(
        [target],
        cwd=os.path.dirname(target) or None,
        creationflags=flags,
        close_fds=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    log("SYSTEM", f"Auto-launched {exe_name} (detached)")
    return True

def startup_greeting():
    time.sleep(2)
    hour = datetime.now().hour
    greet = ("Good morning" if hour < 12 else
             "Good afternoon" if hour < 17 else
             "Good evening" if hour < 21 else "Good night")
    bat_info = ""
    try:
        import ecosystem_sync
        diag = ecosystem_sync.read_battery_diagnostics()
        if diag.get("has_battery") and diag.get("charge_percent") is not None:
            pct = int(round(float(diag["charge_percent"])))
            pstate = diag.get("power_state")
            if pstate == "critical" or (not diag.get("ac_online") and pct < 30):
                bat_info = f" Battery at {pct} percent, please connect charger."
            elif pstate == "ac_bypass":
                bat_info = f" Battery at {pct} percent on AC bypass power."
            elif pstate == "charging":
                bat_info = f" Battery at {pct} percent and charging."
            else:
                bat_info = f" Battery at {pct} percent."
    except Exception:
        bat = psutil.sensors_battery()
        if bat:
            if not bat.power_plugged and bat.percent < 30:
                bat_info = f" Battery at {int(bat.percent)} percent, please connect charger."
            elif bat.power_plugged:
                bat_info = f" Battery at {int(bat.percent)} percent on AC power."
    speak(f"{greet} Ariyan! Insane is ready and at your service.{bat_info} Say insane plus command, or greet me anytime.")

# startup_greeting is launched from __main__ so importing this module has no audio side effects.

def _execute_text_command(core: str) -> None:
    """Run one text command while marked as mic/VAD-independent."""
    global _trace_capture_turn, _current_lang
    prev_depth = int(getattr(_text_dispatch_tls, "depth", 0) or 0)
    _text_dispatch_tls.depth = prev_depth + 1
    try:
        try:
            detected_lang = stt_engine.detect_text_language(core)
        except Exception:
            detected_lang = _current_lang or "en"
        _current_lang = detected_lang

        tid = trace_logger.new_turn()
        _trace_capture_turn = True
        trace_logger.trace("INPUT", f"mode=text cmd={core[:90]!r}", turn_id=tid)
        log("HEARD", f"[TEXT] Command: '{core}' [lang={detected_lang}]")
        try:
            handle_command(core, detected_lang=detected_lang)
        finally:
            _trace_capture_turn = False
            _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
    finally:
        _text_dispatch_tls.depth = prev_depth


def dispatch_text_command(raw_line: str) -> bool:
    """Route a piped/typed `CMD:<text>` command straight into INSANE without mic/STT."""
    line = str(raw_line or "").strip()
    if not line:
        return False
    if line.upper().startswith("CMD:"):
        text = line[4:].strip()
    else:
        text = line
    if not text:
        return False

    # Barge-in: typed/Command Bar commands immediately silence any active TTS
    # (including long replies) so they never wait 20+ seconds behind speech.
    _interrupt_active_tts()

    # If a blocking confirmation prompt is actively awaiting voice/text reply, satisfy it immediately.
    if _awaiting_confirmation:
        try:
            _text_confirm_queue.put_nowait(text)
            log("HEARD", f"[TEXT] Confirmation input: '{text}'")
            return True
        except Exception:
            pass

    has_wake = detect_wake_word(text)
    core = extract_core_command(text) if has_wake else text
    if not core:
        return False

    # Never block the caller (stdin / Command Bar) on a busy command/mic/VAD turn.
    if not _command_exec_lock.acquire(blocking=False):
        def _deferred() -> None:
            with _command_exec_lock:
                _execute_text_command(core)
        threading.Thread(
            target=_deferred, name="insane-text-cmd-deferred", daemon=True
        ).start()
        return True
    try:
        _execute_text_command(core)
    finally:
        _command_exec_lock.release()
    return True


def start_stdin_command_listener(stream=None) -> threading.Thread:
    """Spawn lightweight daemon stdin reader accepting `CMD:<text>` lines cleanly."""
    src = stream if stream is not None else _sys.stdin

    def _reader() -> None:
        while True:
            try:
                line = src.readline()
            except Exception:
                break
            if not line:
                break
            cleaned = str(line).strip()
            if not cleaned:
                continue
            if cleaned.upper().startswith("CMD:") or _env_bool("INSANE_ACCEPT_RAW_STDIN", False):
                threading.Thread(
                    target=dispatch_text_command,
                    args=(cleaned,),
                    name="insane-text-cmd",
                    daemon=True,
                ).start()

    th = threading.Thread(target=_reader, name="insane-stdin-listener", daemon=True)
    th.start()
    return th


# ========= MAIN LOOP =========
_AUTO_YIELD_LOG_INTERVAL_S = 30.0
_AUTO_YIELD_PTT_POLL_S = 0.1
_AUTO_YIELD_LOG = "[RESOURCE_GUARD] Auto-yield active — use Ctrl+Shift+Space or Command Bar"
_auto_yield_last_log_ts: float | None = None


def _speaker_playback_is_loud(threshold: float = 0.15) -> bool:
    """Live speaker level check so a stale max_spk from an empty STT turn
    during playback cannot pin auto-yield forever after playback stops."""
    meta = _last_capture_meta if isinstance(_last_capture_meta, dict) else {}
    max_spk = float(meta.get("max_spk", 0.0) or 0.0)
    ts = float(meta.get("max_spk_ts", 0.0) or 0.0)
    if max_spk >= threshold and ts <= 0.0:
        # Legacy/external meta without timestamp: give it one bounded grace window.
        ts = time.monotonic()
        try:
            meta["max_spk_ts"] = ts
        except Exception:
            pass
    fresh = bool(ts) and (time.monotonic() - ts) <= 3.0
    try:
        import audio_guard  # lazy: keep startup free of COM/pycaw imports
        live = float(audio_guard.get_speaker_monitor().sample_acoustic_level())
    except Exception:
        live = 0.0
    if live > 0.0:
        return live >= threshold
    return fresh and max_spk >= threshold


def _should_realtime_auto_yield(
    *, ptt_turn: bool, echo_lock_active: bool = False
) -> bool:
    """Return True only when fullscreen apps should pause background listening.

    Active media playback alone (max_spk >= 0.08) must not starve the capture
    loop: audio_guard needs those turns to detect near-field voice-over-media
    (including when speaker echo subtraction is active). Fullscreen games/videos
    still pause cleanly; PTT and Command Bar bypass this path.
    """
    if ptt_turn or not resource_guard.REALTIME_AUTO_YIELD:
        return False
    try:
        return bool(resource_guard.is_fullscreen_foreground())
    except Exception:
        return False


def assistant_main_loop():
    global free_commands_left, wake_word_use_count, silent_mode
    global listening_active, pending_action, assistant_enabled, private_mode
    global waiting_for_reply, last_question_context
    global _auto_yield_last_log_ts

    while True:
        try:
            check_hotkey()
            enforce_private_mode()

            if _consume_kill_switch_abort("idle loop"):
                time.sleep(0.3)
                continue

            if not assistant_enabled:
                time.sleep(0.3); continue

            # Phase 1: fullscreen-only auto-yield.  Keep hotkeys + Notch
            # responsive and pause cleanly for fullscreen games/videos, while
            # non-fullscreen media playback keeps listening so voice-over-media
            # turns are not starved by REALTIME_AUTO_YIELD.  Never yield during
            # a Push-to-Talk turn; Ctrl+Shift+Space / Command Bar stay instant.
            ptt_turn = consume_ptt()
            echo_lock_active = (
                stt_engine.is_tts_active() or stt_engine.is_capture_blocked()
            )
            if _should_realtime_auto_yield(
                ptt_turn=ptt_turn, echo_lock_active=echo_lock_active
            ):
                now = time.monotonic()
                if (
                    _auto_yield_last_log_ts is None
                    or (now - _auto_yield_last_log_ts) >= _AUTO_YIELD_LOG_INTERVAL_S
                ):
                    _auto_yield_last_log_ts = now
                    log("[RESOURCE_GUARD]", "Auto-yield active — use Ctrl+Shift+Space or Command Bar")
                _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
                # Poll PTT well inside 150ms so push-to-talk wakes capture promptly.
                time.sleep(_AUTO_YIELD_PTT_POLL_S)
                continue

            battery_monitor()
            text = listen_once(timeout=8, is_ptt=ptt_turn)
            if not text:
                # Avoid a busy re-listen loop while playback/fullscreen clears.
                time.sleep(0.05)
                continue

            log("HEARD", f"You said: '{text}'")
            has_wake = detect_wake_word(text)
            core = extract_core_command(text) if has_wake else text
            try:
                trace_logger.trace("STT", f"heard={str(text)[:80]!r} wake={has_wake}")
            except Exception:
                pass
            if has_wake:
                _bridge_set_state("ready", speaker="none", audio_level=0.0, status_text="")

            # Post-STT Playback Chatter Guard (active speaker + wake-bypass):
            # execute if wake-addressed or recognized command; silently ignore background lyrics/chatter.
            if (
                _last_capture_meta.get("max_spk", 0.0) >= 0.04
                and not wake_word_required
                and not waiting_for_reply
                and not has_pending_context()
                and _memory.get_pending_slot() is None
            ):
                import audio_guard
                chatter = audio_guard.classify_playback_chatter(
                    core,
                    speaker_active=True,
                    wake_word_required=bool(wake_word_required),
                    has_wake_word=bool(has_wake),
                    is_command_intent=is_local_command_intent(core),
                )
                if chatter.get("ignore"):
                    log("ECHO_GUARD", f"Ignored background media chatter: '{core}'")
                    _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
                    continue

            if not silent_mode and handle_sleep_wake(core):
                time.sleep(1); _bridge_set_state("idle"); continue

            if not listening_active:
                log("INFO","Sleeping - ignoring input"); _bridge_set_state("idle"); continue

            if pending_action and handle_pending(core):
                time.sleep(1.5); _bridge_set_state("idle"); continue

            if silent_mode:
                if has_wake or (core and any(w in core for w in ["wake up","wake","start listening","jago","uth jao","wapas aao"])):
                    silent_mode = False; wake_word_use_count += 1
                    if wake_word_use_count >= 3:
                        free_commands_left = 6; wake_word_use_count = 0; speak("Credits loaded.")
                    if core: handle_command(core)
                    else: speak("Yes? What should I do?")
                    time.sleep(2); _bridge_set_state("idle")
                else: log("INFO","Silent mode - ignored")
                continue

            auto_ok = False
            core_norm = _norm_intent_text(core)
            auto_followup = _env_bool("AUTO_FOLLOWUP_OPEN_MIC", False)
            pending_reply_fresh = False
            try:
                pending_reply_fresh = (
                    _memory.has_recent_pending_reply(10.0)
                    and len(core.split()) <= 10
                ) or bool(pending_action)
            except Exception:
                pending_reply_fresh = bool(pending_action)
            busy_task = bool(is_desktop_automation_active())
            emergency_stop = busy_task and (
                core_norm in {
                    "stop", "stop it", "stop now", "cancel", "abort", "ruko", "ruk jao",
                    "rok do", "ruko ruko", "bas", "band karo", "stop karo", "cancel karo",
                    "roko", "ruko karo",
                }
                or core_norm.startswith("stop ")
                or core_norm.startswith("ruko")
                or core_norm.startswith("cancel")
            )

            if has_wake or ptt_turn:
                auto_ok = True
                ptt_label = " (push-to-talk)" if ptt_turn else ""
                log("INFO", f"Turn accepted{ptt_label}: '{core}'")
                if not core:
                    # Only a bare wake-word (no command) opens a follow-up listen;
                    # a PTT turn always carries its command in `core`.
                    if has_wake:
                        beep_wake_confirm()
                        wake_word_use_count += 1
                        if wake_word_use_count >= 3:
                            free_commands_left = 6; wake_word_use_count = 0
                        full_cmd = listen_for_command()
                        if full_cmd: handle_command(full_cmd)
                        _bridge_set_state("idle")
                        continue
                    # PTT with empty text: nothing to do.
                    _bridge_set_state("idle")
                    continue
                if has_wake:
                    beep_wake_confirm()
                if has_pending_context():
                    pop_context()
            else:
                if not wake_word_required:
                    auto_ok = True
                    log("INFO", f"Wake-bypass (Ctrl+Shift+M): '{core}'")
                elif emergency_stop:
                    auto_ok = True
                    log("INFO", f"Emergency stop while task runs: '{core}'")
                elif pending_reply_fresh:
                    auto_ok = True
                    log("INFO", f"Short-reply bypass (pending 10s TTL): '{core}'")
                elif waiting_for_reply and auto_followup:
                    auto_ok = True
                    log("INFO", f"Auto-pass (waiting_for_reply, AUTO_FOLLOWUP_OPEN_MIC=true): '{core}'")
                elif has_pending_context() and auto_followup and not is_local_command_intent(core):
                    auto_ok = True
                    log("INFO", f"Auto-pass (pending context): '{core}'")
                    ctx = pop_context()
                    if ctx:
                        log("INFO", f"Firing context [{ctx['tag']}]: '{core}'")
                        if _consume_kill_switch_abort("context action"):
                            _bridge_set_state("idle")
                            continue
                        try:
                            ctx["callback"](core)
                        except Exception as ctx_e:
                            log("ERROR", f"Context callback: {ctx_e}")
                            set_error_state(str(ctx_e))
                    time.sleep(1.5); _bridge_set_state("idle")
                    continue
                elif is_auto_pass(core):
                    auto_ok = True
                    log("INFO", f"Auto-pass (narrow): '{core}'")
                else:
                    if len(text.split()) >= 3:
                        log("INFO", f"Ignored (no wake word): '{core}'")
                    try:
                        trace_logger.trace("GATE", f"rejected_no_wake={str(core)[:70]!r}")
                    except Exception:
                        pass
                    time.sleep(0.5); _bridge_set_state("idle")
                    continue

            if not auto_ok:
                continue

            # Explicit local/action command always beats a pending follow-up context.
            if has_pending_context() and is_local_command_intent(core):
                pop_context()

            if has_wake or auto_ok:
                try:
                    trace_logger.trace(
                        "GATE",
                        f"pass wake={has_wake} hotkey={not wake_word_required} "
                        f"pending={pending_reply_fresh} emergency={emergency_stop}",
                    )
                except Exception:
                    pass

            if core: handle_command(core, detected_lang=_current_lang)
            else: say_localized("Yes? What should I do?", "Haan bolo, kya karna hai?")
            time.sleep(1.5)
            _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")

        except KeyboardInterrupt:
            print("\n[Stopped.]"); break
        except Exception as e:
            log("ERROR", str(e))
            set_error_state(str(e))
            time.sleep(1)

# ========= START =========
if __name__ == '__main__':
    if INSANE_BRIDGE_ENABLED:
        try:
            from notch_bridge import start_bridge
            start_bridge()
        except Exception as _be:
            log("WARN", f"Notch bridge failed: {_be}")
        try:
            ensure_notch_running()
        except Exception as _ne:
            log("WARN", f"Auto-launch Notch failed: {_ne}")

    try:
        _ks = _kill_switch()
        if _ks is not None:
            _ks.start_kill_switch_monitor(on_stop=lambda reason: set_error_state(f"Kill switch: {reason}"))
            atexit.register(_ks.stop_kill_switch_monitor)
    except Exception as _ke:
        log("WARN", f"Kill switch monitor failed: {_ke}")

    if _env_bool("TRIAGE_NOTIFICATIONS", False):
        try:
            from notifier_triage import NotificationTriageListener
            _triage = NotificationTriageListener(
                speak_fn=lambda msg: speak(msg, mode="answer"),
                require_bluetooth=_env_bool("TRIAGE_ONLY_ON_BLUETOOTH", False),
                language=os.getenv("TRIAGE_LANGUAGE", "hinglish"),
                notch_status_fn=lambda txt: _bridge_set_state(
                    "acting", speaker="none", audio_level=0.0, status_text=str(txt or "")[:12]
                ),
                can_announce_fn=lambda: not (
                    _user_speaking
                    or stt_engine.is_tts_active()
                    or stt_engine.is_capture_blocked()
                    or is_desktop_automation_active()
                ),
            )
            _triage.start()
            log("SYSTEM", f"Notification triage: available={_triage.available} ({_triage.reason})")
            atexit.register(_triage.stop)
        except Exception as _te:
            log("WARN", f"Notification triage failed: {_te}")

    threading.Thread(target=startup_greeting, daemon=True).start()
    threading.Thread(target=assistant_main_loop, daemon=True).start()
    if (not _sys.stdin.isatty()) or _env_bool("INSANE_STDIN_COMMANDS", False):
        start_stdin_command_listener()

    log("SYSTEM", "Notch bridge is the single status renderer (Tk overlay removed)")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[Stopped.]")
