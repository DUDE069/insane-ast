import os
import re
import sys as _sys
import atexit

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

_last_spoken_text = ""
_last_stt_result: dict = {}
_translation_reference_source = ""
_current_lang = "en"
_startup_initialized = False
_user_speaking = False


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


def get_mic_device_index() -> int | None:
    """Resolve MIC_DEVICE_INDEX from env (default None -> system default input)."""
    raw = os.getenv("MIC_DEVICE_INDEX", "").strip().strip('"').strip("'")
    if not raw or raw.lower() in ("none", "default", "auto", "-1"):
        return None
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


def log(tag: str, msg: str):
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {tag.ljust(8)} {msg}"
    try:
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

# ========= TTS (single-thread worker queue, per-utterance SAPI engine) =========
_tts_queue = _queue.Queue()
_tts_worker_thread = None
_tts_worker_lock = threading.Lock()
_tts_call_lock = threading.Lock()


def _speak_with_sapi(text: str):
    """Runs ONLY inside the dedicated TTS worker thread.

    On Windows SAPI5 a reused pyttsx3 engine can hang/silence from utterance #2.
    We intentionally create and cleanly tear down a fresh engine per utterance.
    """
    import pyttsx3
    engine = None
    try:
        engine = pyttsx3.init()
        voices = engine.getProperty("voices") or []
        if voices:
            chosen = voices[2] if len(voices) > 2 else voices[0]
            try:
                engine.setProperty("voice", chosen.id)
            except Exception:
                pass
        engine.setProperty("rate", 170)
        engine.setProperty("volume", 1.0)
        engine.say(text)
        engine.runAndWait()
    finally:
        if engine is not None:
            try:
                engine.stop()
            except Exception:
                pass
            del engine


def _tts_worker_loop():
    while True:
        item = _tts_queue.get()
        try:
            if item is None:
                return
            text, done = item
            try:
                _speak_with_sapi(text)
            except Exception as e:
                log("ERROR", f"TTS: {e}")
                set_error_state(f"TTS: {e}")
            finally:
                done.set()
        finally:
            _tts_queue.task_done()


def _ensure_tts_worker():
    global _tts_worker_thread
    with _tts_worker_lock:
        if _tts_worker_thread is None or not _tts_worker_thread.is_alive():
            _tts_worker_thread = threading.Thread(
                target=_tts_worker_loop, name="insane-tts", daemon=True)
            _tts_worker_thread.start()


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
    """Split long replies into sentence-sized chunks so SAPI5 never times out."""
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


def speak(text: str, mode: str = "normal"):
    """
    Speaks text through a dedicated single-thread queue in sentence chunks.
    Holds the half-duplex echo lock for all chunks (+650ms cooldown after
    end_tts) so the microphone never hears or replies to its own voice.
    """
    global _last_spoken_text
    prefix = ""
    if mode == "warning": prefix = "WARNING "
    elif mode == "answer": prefix = "ANSWER "
    elif mode == "normal": prefix = "SPEAK "
    try:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {prefix}[SPEAK] {text}", flush=True)
    except Exception:
        pass

    if not text or not text.strip():
        return
    text = text.strip().replace("...", " ").replace("  ", " ")
    _last_spoken_text = text
    chunks = _split_tts_chunks(text)

    stt_engine.begin_tts()
    try:
        with _tts_call_lock:
            boost = {"answer": VOL_ANSWER, "warning": VOL_WARNING}.get(mode)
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
            _bridge_set_state("speaking", speaker="assistant", audio_level=0.35)
            cadence_thread.start()
            try:
                _ensure_tts_worker()
                for chunk in chunks:
                    done = threading.Event()
                    _tts_queue.put((chunk, done))
                    chunk_timeout = max(12.0, min(25.0, len(chunk) * 0.18 + 6.0))
                    if not done.wait(timeout=chunk_timeout):
                        log("WARN", f"TTS worker timed out on chunk ({len(chunk)} chars)")
            finally:
                stop_cadence.set()
                try:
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
    """Self-exit intent: speaks goodbye, closes Notch bridge, exits assistant only."""
    log("SYSTEM", "Self-shutdown requested (assistant only)")
    if message is None:
        message = (
            "Insane band kar raha hoon, phir milte hain."
            if is_hinglish_mode() else "Shutting down Insane. See you soon."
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
            log("HOTKEY", "I=toggle | P=private | M=wake word | Q=quit")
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


def ask_confirmation(question: str) -> bool:
    """
    Ask a yes/no question and wait for reply.
    Listens inline (same call stack) so shutdown/restart/agent flows work cleanly.
    """
    if is_hinglish_mode():
        speak(f"{question} Confirm karne ke liye haan ya yes bolo, ya cancel karne ke liye no bolo.")
    else:
        speak(f"{question} Say yes to confirm or no to cancel.")

    _yes_tokens = ("yes", "yeah", "yep", "confirm", "sure", "ok", "okay",
                   "do it", "go ahead", "haan", "ji haan", "bilkul", "bhej do", "kar do")
    _no_tokens = ("no", "nope", "cancel", "stop", "nahi", "mat karo", "mat bhejo", "don't")

    response = listen_once(timeout=7).lower().strip()
    log("HEARD", f"Confirmation inline: '{response}'")

    if any(w in response for w in _no_tokens):
        say_localized("Cancelled.", "Cancel kar diya.", mode="normal")
        return False
    if any(w in response for w in _yes_tokens):
        return True

    say_localized("Sorry, say yes or no.", "Sorry, haan ya na bolo.")
    response2 = listen_once(timeout=6).lower().strip()
    log("HEARD", f"Confirmation retry: '{response2}'")
    if any(w in response2 for w in _no_tokens):
        say_localized("Cancelled.", "Cancel kar diya.")
        return False
    if any(w in response2 for w in _yes_tokens):
        return True
    say_localized("Cancelled for safety.", "Safety ke liye cancel kar diya.")
    return False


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

    response = listen_once(timeout=timeout)

    waiting_for_reply     = False
    last_question_context = ""
    if response:
        log("HEARD", f"Reply to '{question[:40]}': '{response}'")
    return response.lower().strip()


def handle_gemini_question_response(reply_text: str):
    """
    Called by the main loop when the assistant got a reply from the user
    to a question the Coach AI asked (e.g. "What do you mean?").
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

_last_ai_question: dict = {}   # {"question": "..."} when Coach AI asked something

# ========= APP REGISTRY (single source of truth: app_registry.py) =========
from app_registry import (APP_REGISTRY, PROTECTED, canonicalize_app_name,
                          parse_open_command, resolve_and_open_app)

# ========= SMART APP OPEN/CLOSE =========
def smart_open_app(name: str, prefer: str = "auto"):
    canonical = canonicalize_app_name(name)
    raw_check = f"{name} {canonical}".lower()
    if private_mode:
        for blocked_name in PRIVATE_MODE_BLOCKED:
            if blocked_name in raw_check:
                say_localized(
                    f"Sorry, {blocked_name.title()} is blocked in private mode.",
                    f"Sorry, private mode mein {blocked_name.title()} blocked hai.",
                    mode="warning",
                )
                return
    beep_working(2)
    log("ACTION", f"Opening '{name}' -> '{canonical}' (prefer={prefer})")
    result = resolve_and_open_app(canonical, prefer=("web" if prefer == "web" else "auto"))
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
    log("ACTION", f"Launcher tier={result.get('tier')} kind={result.get('kind')} "
                  f"installed={result.get('installed')} target={result.get('target')}")
    speak(spoken)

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
        say_localized("Closing the current window.", "Current window band kar raha hoon.")
    elif kind == "guarded":
        say_localized("I can't close that window.", "Ye window band nahi kar sakta.", mode="warning")
    else:
        say_localized("I could not close the current window.", "Current window band nahi ho paya.", mode="warning")


def smart_close_app(name: str):
    name = clean_app_target(name)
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
            speak(f"I could not find {name} to close.", mode="warning"); return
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

def search_in_browser(query: str, browser: str = "chrome"):
    beep_working(1)
    clean = clean_search_query(query) or query
    log("ACTION", f"Search: '{clean}' in {browser}")
    qe = clean.replace(" ","+")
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
    handle_notification_recall,
    handle_relay_command,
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
def beep_wake_confirm():
    try: winsound.Beep(1200,150); time.sleep(0.05); winsound.Beep(1200,150)
    except: pass

def beep_working(times=2):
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
        for v in variants:
            if v in lc: lc = lc.replace(v, english)
    words = lc.split(); new_words = []
    for word in words:
        best, best_score = word, 0
        for english, variants in HINDI_MAP.items():
            for v in variants:
                if " " not in v:
                    s = fuzz.ratio(word, v)
                    if s > best_score and s >= 78: best_score = s; best = english.split()[0]
        new_words.append(best)
    result = " ".join(new_words)
    if result != cmd.lower().strip(): log("INFO", f"Hindi: '{cmd}' -> '{result}'")
    return result

# ========= RESPONSES =========
def get_greeting_response(lang: str | None = None) -> str:
    if is_hinglish_mode(lang):
        return random.choice([
            "Main ekdam badhiya hoon Ariyan, batao aaj kya karna hai?",
            "Namaste Ariyan! Coach ready hai, batao kya kaam karna hai?",
            "Haan boss, bilkul ready hoon! Kya command hai?",
        ])
    hour = datetime.now().hour
    if hour < 12:
        return random.choice(["Good morning Ariyan! Hope you slept well. Your Coach is ready.",
                               "Morning boss! What is the first task today?",
                               "Good morning! Let us make today count. What should we start with?"])
    elif hour < 17:
        return random.choice(["Good afternoon Ariyan! How is the day going? Coach is ready.",
                               "Afternoon boss! Ready for commands. What can I help with?",
                               "Hey Ariyan, good afternoon. Your Coach is standing by."])
    elif hour < 21:
        return random.choice(["Good evening Ariyan! How was your day? Coach is here.",
                               "Evening boss! Ready and listening. What do you need?",
                               "Good evening Ariyan. Hope the day went well. I am at your service."])
    else:
        return random.choice(["Good night Ariyan! Wrapping things up? Coach is still here.",
                               "It is late, boss. What can I do before you rest?",
                               "Good night! Still here if you need anything."])

PRAISE_RESPONSES = [
    "Thank you boss, that means a lot to your Coach.","Thanks Ariyan, happy to serve anytime.",
    "You built me, so you are the real legend here.","Thank you Ariyan, I will keep doing my best for you.",
    "Appreciated boss! Tell me the next thing to do.","That is what a good Coach does. What is next?",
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
    "who made you":"You made me, Ariyan. You coded me in Python. I am your Coach.",
    "who built you":"You built me Ariyan. I am Coach, your custom Python voice assistant.",
    "who created you":"You created me, Ariyan. I am Coach, a product of your hard work in Python.",
    "what is your name":"My name is Coach. You gave me that name and built me yourself.",
    "who are you":"I am Coach, your personal AI desktop assistant built in Python by you.",
    "what can you do":"I can open apps, search the web, control volume and brightness, switch windows, play YouTube, toggle WiFi, and much more boss.",
    "are you an ai":"Yes, I am Coach, your AI assistant built by you.",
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
    "introduce yourself":"I am Coach, your personal desktop assistant. I control your PC, open apps, search the web, and answer questions. Built by you, for you.",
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
    "are you better than siri":"I was built specifically for you by you. So absolutely yes, boss.",
    "are you better than alexa":"I am more personal than Alexa. You built me yourself. Coach beats them all.",
    "are you better than google assistant":"I run locally on your PC and know you personally. Coach wins.",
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
def listen_once(timeout: int = 12) -> str:
    """Capture voiced speech, drive ~25Hz RMS levels to the notch bridge, then STT.

    Half-duplex echo lock: never records while TTS is speaking and waits out
    the 650ms post-TTS cooldown + drains stale mic frames before listening.
    Speech is only sent to STT when local RMS/VAD detects real voice activity.
    """
    global _last_stt_result, _translation_reference_source, _current_lang, _user_speaking
    try:
        import queue as _q

        if stt_engine.is_tts_active() or stt_engine.is_capture_blocked():
            log("INFO", "Echo lock: waiting for TTS + cooldown before listening...")
            stt_engine.wait_for_capture_clear()
            if stt_engine.is_capture_blocked():
                return ""
        mic_idx = get_mic_device_index()
        # Flush any residual echo / stale input frames after TTS.
        stt_engine.drain_input_buffer(0.12, SAMPLE_RATE, mic_idx)

        q = _q.Queue()
        # 40ms frames => up to 25Hz level updates (throttled again by bridge).
        chunk_size = int(SAMPLE_RATE * 0.04)
        silence_chunks = speech_chunks = 0
        chunks = []; started = False
        silence_needed = 38   # ~1.5s trailing silence
        speech_needed = 3     # ~120ms voiced to trigger recording
        max_chunks = timeout * 25
        sil_threshold = 0.007

        def _cb(indata, frames, t, s):
            q.put(indata.copy())

        # Ambient listening stays idle (zero bridge traffic) until speech is detected.
        log("INFO","Listening...")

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
                for _ in range(max_chunks):
                    # Abort capture immediately if TTS starts (never record our own voice).
                    if stt_engine.is_capture_blocked():
                        log("INFO", "Echo lock: TTS active - discarding microphone capture")
                        _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
                        return ""
                    try: chunk = q.get(timeout=0.15)
                    except Exception: continue
                    rms = float(np.sqrt(np.mean(chunk ** 2)))
                    level = min(1.0, max(0.0, rms / 0.12))
                    chunks.append(chunk.copy())
                    if rms > sil_threshold:
                        speech_chunks += 1; silence_chunks = 0
                        if speech_chunks >= speech_needed and not started:
                            started = True
                            _user_speaking = True
                        if started:
                            _bridge_set_state("listening", speaker="user", audio_level=level, status_text="")
                    else:
                        if started:
                            _bridge_set_state("listening", speaker="user", audio_level=level, status_text="")
                            silence_chunks += 1
                            if silence_chunks >= silence_needed: break
                        elif len(chunks) > 75:
                            chunks = chunks[-10:]
        finally:
            _user_speaking = False

        if not started or not chunks:
            _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
            return ""
        audio_np = np.concatenate(chunks).flatten().astype(np.float32)
        # Only send RMS-voiced speech (trim pre-roll/trailing silence & hum).
        audio_np = stt_engine.trim_voiced_audio(audio_np, SAMPLE_RATE)
        if audio_np.size < int(SAMPLE_RATE * 0.15) or np.abs(audio_np).max() < 0.005:
            _bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
            return ""
        _bridge_set_state("thinking", speaker="none", audio_level=0.0, status_text="")
        result = stt_engine.transcribe_audio(audio_np, SAMPLE_RATE)
        command_text, lang = stt_engine.resolve_command_text(result)
        _current_lang = lang or "en"
        raw_heard = str(result.get("raw_text") or command_text or "").strip()
        raw_norm = " ".join(raw_heard.split()).strip()
        raw_core = stt_engine.split_wake_word(raw_norm)[1].strip() if raw_norm else ""
        raw_tr = parse_translation_request(raw_norm) or parse_translation_request(raw_core)
        # Keep raw Hinglish text for direct translation requests (so the phrase
        # and target survive STT translation) and for phonetic wake aliases.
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
    if not result: speak("Sorry, I did not catch that.")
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
    _register_hotkeys_once()
    log_startup_diagnostics()
    print("=" * 60)
    print("  INSANE ASSISTANT — ready")
    print("  Ctrl+Shift+I  = toggle ON/OFF")
    print("  Ctrl+Shift+P  = private mode")
    print("  Ctrl+Shift+M  = toggle wake word ON/OFF")
    print("  Ctrl+Shift+Q  = quit assistant")
    print("  Say 'insane' + command  OR  just ask anything directly")
    print("=" * 60)


_initialize_startup_once()

def ask_gemini(text: str, lang: str | None = None) -> str:
    global _conversation_history
    _bridge_set_state("thinking", speaker="none", audio_level=0.0, status_text="Thinking")
    active_lang = lang or _current_lang
    try:
        reply = _gemini_brain.chat(text, _conversation_history, lang=active_lang)
        if reply:
            _conversation_history.append({"role": "user", "parts": [{"text": text}]})
            _conversation_history.append({"role": "model", "parts": [{"text": reply}]})
            if len(_conversation_history) > 10:
                _conversation_history = _conversation_history[-10:]
        return reply
    except Exception as e:
        log("ERROR", f"Gemini: {e}")
        set_error_state("Gemini error")
        return None

# ========= AUTO-PASS =========
def is_auto_pass(text: str) -> bool:
    """
    Greetings, questions, and praise always pass without wake word.
    FIX: This works in both normal AND private mode — greetings need
    no wake word regardless of mode.
    """
    t = text.lower().strip(); words = t.split()
    if not words: return False
    # Capability questions pass without a wake word in English / Hinglish / Hindi.
    if is_capability_question(text): return True
    if is_notification_recall_command(text): return True
    greet_starters = [
        "hello","hi","hey","yo","sup","howdy","hiya","greetings",
        "good morning","good afternoon","good evening","good night","good day",
        "what's up","whats up","how are you","how r you","how are u",
        "good to see","nice to meet","are you there","you there",
        "namaste","namaskar","adaab","sat sri akal",
        "kya hal","kya haal","kaisa hai","kaise ho","kya scene",
    ]
    for g in greet_starters:
        if t == g or t.startswith(g+" ") or t.startswith(g+",") or t.startswith(g+"."):
            return True
    if words[0] in ["hello","hi","hey","yo","sup","hiya","howdy","namaste","adaab"]: return True
    q_words = ["what","who","how","why","when","where","which","whose",
               "is","are","do","does","did","can","could","will","would",
               "should","tell","explain","define","describe","show","list"]
    if words[0] in q_words: return True
    if t.endswith("?"): return True
    for c in ["thank","thanks","great job","well done","nice work","awesome",
              "amazing","fantastic","you are","you're","legend",
              "shukriya","dhanyawad","zabardast","wah bhai","shandar"]:
        if t.startswith(c) or f" {c} " in t: return True
    for g in ["i think","i believe","i feel","tell me something","say something",
              "fun fact","introduce yourself","what can you do","i have a question"]:
        if t.startswith(g): return True
    if parse_translation_request(text): return True
    return False

# ========= INTENT MATCHERS (live-log routing fixes) =========
def _norm_intent_text(text: str) -> str:
    t = str(text or "").strip().lower()
    t = re.sub(r"[.,!?;:]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()

_ACTIVE_WINDOW_CLOSE_PATTERNS = (
    r"\bclose(?:d)?\s+(?:the\s+)?(?:(?:current|this|active|foreground|open|selected)\s+)?window\b",
    r"\b(?:current|this|active|foreground|ye|yeh|is)\s+window\s+(?:ko\s+)?(?:band|close|shut)\s*(?:kar(?:o|do)?|kro|do|de|dena)?\b",
    r"\bwindow\s+(?:ko\s+)?(?:band|close|shut)\s*(?:kar(?:o|do)?|kro|do|de|dena)?\b",
    r"\b(?:band|close|shut)\s*(?:kar(?:o|do)?|kro|do)?\s+(?:ye\s+|yeh\s+|is\s+|current\s+|this\s+)?window\b",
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
    r"\b(?:insane|assistant|coach)\s+(?:quit|exit|shut\s*down|shutdown|stop|close)\b",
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
    r"|(?:kya\s+hal(?:\s+hai)?|kya\s+haal(?:\s+hai)?|kaisa\s+hai|kaise\s+ho)"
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

# ========= MAIN COMMAND HANDLER =========
def handle_command(raw: str, detected_lang: str | None = None):
    global pending_action, silent_mode, free_commands_left, wake_word_use_count, _current_lang

    if _consume_kill_switch_abort("command"):
        return
    if detected_lang is not None:
        _current_lang = detected_lang
    active_lang = detected_lang if detected_lang is not None else _current_lang

    raw_low = raw.strip().lower()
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

    # Direct translation requests (English / Hinglish / Devanagari) via Gemini.
    if handle_translation_request(raw_low):
        return

    # Lazy-loaded desktop automation (including Skydive Vision/UIA multi-step),
    # coder relay, and cloud job handlers run before Hindi substring rewriting.
    raw_clean = raw.strip()
    if handle_desktop_automation(raw_clean, detected_lang=active_lang):
        return
    if handle_notification_recall(raw_clean, detected_lang=active_lang):
        return
    if handle_relay_command(raw_clean):
        return
    if handle_cloud_command(raw_clean):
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
            smart_open_app(after, prefer_mode); return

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
        if is_hinglish_mode(active_lang):
            speak(random.choice(["Koi baat nahi boss!", "Always welcome Ariyan!"]))
        else:
            speak(random.choice(["You're welcome!", "Anytime!"]))
        return

    # Greetings — strict whole-phrase regex, never substring matching
    if is_greeting_command(cmd) or is_greeting_command(raw_low):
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

    # If the text falls through all commands above, route to Gemini or Skydive
    words = cmd.split()
    valid_starters = ["who","what","how","why","when","where","can","will","do","does","is","are","should","could","would","please","tell","say","explain","search"]
    is_valid_question = any(cmd.startswith(q) for q in valid_starters)
    
    if len(words) <= 2 and not is_valid_question:
        say_localized("I didn't quite catch that.", "Mujhe theek se samajh nahi aaya, dubara bolo.", mode="warning", lang=active_lang)
        return
        
    if not is_valid_question and not any(w in cmd for w in ["insane","coach","assistant","help"]):
        log("INFO", f"Filtered rambling text from Gemini: {cmd}")
        return

    reply = ask_gemini(cmd, lang=active_lang)
    if reply:
        speak(reply, mode="answer")
        # Detect if Coach AI asked a follow-up question
        if reply.strip().endswith("?"):
            _last_ai_question["question"] = reply
            push_context("gemini_followup", handle_gemini_question_response, timeout_secs=15)
            log("INFO", "Coach AI asked a question — context pushed for auto-reply")
    else:
        speak(random.choice(NOT_UNDERSTOOD))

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
    bat = psutil.sensors_battery()
    bat_info = ""
    if bat:
        if not bat.power_plugged and bat.percent < 30:
            bat_info = f" Battery at {int(bat.percent)} percent. Please connect charger."
        elif bat.power_plugged:
            bat_info = f" Battery at {int(bat.percent)} percent and charging."
    speak(f"{greet} Ariyan! Your Coach is ready and at your service.{bat_info} Say insane plus command, or greet me anytime.")

# startup_greeting is launched from __main__ so importing this module has no audio side effects.

# ========= MAIN LOOP =========
def assistant_main_loop():
    global free_commands_left, wake_word_use_count, silent_mode
    global listening_active, pending_action, assistant_enabled, private_mode
    global waiting_for_reply, last_question_context

    while True:
        try:
            check_hotkey()
            enforce_private_mode()

            if _consume_kill_switch_abort("idle loop"):
                time.sleep(0.3)
                continue

            if not assistant_enabled:
                time.sleep(0.3); continue

            battery_monitor()
            text = listen_once(timeout=8)
            if not text: continue

            log("HEARD", f"You said: '{text}'")
            has_wake = detect_wake_word(text)
            core = extract_core_command(text) if has_wake else text
            if has_wake:
                _bridge_set_state("ready", speaker="none", audio_level=0.0, status_text="")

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

            if has_wake:
                auto_ok = True
                if not core:
                    beep_wake_confirm()
                    wake_word_use_count += 1
                    if wake_word_use_count >= 3:
                        free_commands_left = 6; wake_word_use_count = 0
                        speak("Credits loaded. Six commands without saying insane.")
                    full_cmd = listen_for_command()
                    if full_cmd: handle_command(full_cmd)
                    _bridge_set_state("idle")
                    continue
                beep_wake_confirm()
            else:
                if not wake_word_required:
                    auto_ok = True
                    log("INFO", f"Wake-bypass (Ctrl+Shift+M): '{core}'")
                elif waiting_for_reply:
                    auto_ok = True
                    log("INFO", f"Auto-pass (waiting_for_reply): '{core}'")
                elif has_pending_context():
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
                else:
                    auto_ok = is_auto_pass(core)
                    if auto_ok:
                        log("INFO", f"Auto-pass: '{core}'")
                    elif free_commands_left > 0:
                        free_commands_left -= 1
                        auto_ok = True
                        log("INFO", f"Free command used ({free_commands_left} left): '{core}'")
                    else:
                        if len(text.split()) >= 3:
                            log("INFO", f"Ignored (no wake word): '{core}'")
                        time.sleep(0.5); _bridge_set_state("idle")
                        continue

            if not auto_ok:
                continue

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

    log("SYSTEM", "Notch bridge is the single status renderer (Tk overlay removed)")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[Stopped.]")
