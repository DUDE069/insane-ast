"""Humanized two-tier low-RAM TTS engine with single-voice lock & dual-script speech.

Tier 1 (Primary): edge-tts neural Indian voice (locked by default to
  hi-IN-SwaraNeural via TTS_LOCK_SINGLE_VOICE=true so persona voice never
  jumps between turns), split into short sentence chunks with parallel N+1
  prefetch while chunk N plays via built-in Windows winmm.dll MCI.
Tier 2 (Instant Fallback): dedicated single-thread SAPI5 (pyttsx3) worker
  creating a fresh engine per utterance whenever offline, rate-limited, or
  when Tier 1 synthesis exceeds TTS_EDGE_TIMEOUT (default 8.0s).

Dual-script support:
  - `display` text (Roman Hinglish / English) stays clean in logs & SAPI5.
  - `tts_text` (or automatic Hinglish->Devanagari normalization when speaking
    through a hi-IN-* neural voice) flows smoothly without English-phonics stutter.

All heavy dependencies (edge_tts, aiohttp, pyttsx3) are strictly lazy-loaded.
"""
from __future__ import annotations

import asyncio
import ctypes
import os
import queue as _queue
import re
import socket
import tempfile
import threading
import time
from typing import Callable

import trace_logger

DEFAULT_TTS_PROVIDER = "edge"
DEFAULT_VOICE_HI = "hi-IN-SwaraNeural"
DEFAULT_VOICE_EN = "en-IN-NeerjaNeural"
DEFAULT_TTS_RATE = "+4%"
DEFAULT_EDGE_TIMEOUT_SEC = 8.0
DEFAULT_LOCK_SINGLE_VOICE = True
_EDGE_COOLDOWN_SEC = 20.0
# Replies up to this length are one Edge-TTS request (faster end-to-end;
# barge-in still works because playback stops via winmm MCI).
_SINGLE_TTS_REQUEST_MAX_CHARS = 220

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_HINGLISH_HINT_WORDS = {
    "hai", "hain", "hoon", "hu", "ho", "karo", "kardo", "kar", "raha", "rahi",
    "khol", "kholo", "band", "batao", "bata", "sunao", "abhi", "aaj", "mera",
    "mere", "aap", "aapke", "tum", "kya", "kaise", "kyu", "nahi", "haan",
    "pe", "par", "mein", "se", "aur", "matlab", "boss", "bhai", "chalu",
    "baj", "baare", "khabar", "thoda", "dubara", "samajh", "milte", "phir",
}

# Roman Hinglish -> natural Devanagari pronunciation table (word-boundary safe)
_ROMAN_TO_DEVA_PHRASES: tuple[tuple[str, str], ...] = (
    ("ac bypass power pe hai", "एसी बायपास पावर पर है"),
    ("ac bypass", "एसी बायपास"),
    ("battery health", "बैटरी हेल्थ"),
    ("aaj ki taaza khabar", "आज की ताज़ा खबर"),
    ("aaj ki top 3 khabrein", "आज की टॉप 3 खबरें"),
    ("koi naya message nahi hai", "कोई नया मैसेज नहीं है"),
    ("koi naya notification nahi hai", "कोई नया नोटिफिकेशन नहीं है"),
    ("khol raha hoon", "खोल रहा हूँ"),
    ("band kar raha hoon", "बंद कर रहा हूँ"),
    ("band kar diya hai", "बंद कर दिया है"),
    ("on kar diya hai", "ऑन कर दिया है"),
    ("set ho gaya hai", "सेट हो गया है"),
    ("set kar di hai", "सेट कर दी है"),
    ("check kar raha hoon", "चेक कर रहा हूँ"),
    ("dekh raha hoon", "देख रहा हूँ"),
    ("poora ho gaya hai", "पूरा हो गया है"),
    ("baj rahe hain", "बज रहे हैं"),
    ("baj gaye hain", "बज गए हैं"),
    ("chal rahi hai", "चल रही है"),
    ("chal raha hai", "चल रहा है"),
    ("phir milte hain", "फिर मिलते हैं"),
    ("samajh nahi aaya", "समझ नहीं आया"),
    ("insane notes", "इंसेन नोट्स"),
    ("insane", "इंसेन"),
    ("whatsapp", "व्हाट्सएप"),
    ("instagram", "इंस्टाग्राम"),
    ("chrome", "क्रोम"),
    ("brave", "ब्रेव"),
)

_ROMAN_TO_DEVA_WORDS: dict[str, str] = {
    "aaj": "आज", "abhi": "अभी", "ab": "अब", "aap": "आप", "aapke": "आपके",
    "aur": "और", "accha": "अच्छा", "acha": "अच्छा", "agla": "अगला",
    "baj": "बज", "band": "बंद", "barish": "बारिश", "bata": "बता", "batao": "बताओ",
    "battery": "बैटरी", "bhai": "भाई", "bhi": "भी", "bilkul": "बिल्कुल",
    "boss": "बॉस", "baaki": "बाकी", "baare": "बारे", "badi": "बड़ी",
    "chal": "चल", "chalu": "चालू", "chalao": "चलाओ", "check": "चेक",
    "dekh": "देख", "dikhao": "दिखाओ", "diya": "दिया", "dubara": "दुबारा",
    "ek": "एक", "ekdam": "एकदम",
    "gaya": "गया", "gaye": "गए", "gayi": "गई",
    "haan": "हाँ", "hai": "है", "hain": "हैं", "health": "हेल्थ",
    "ho": "हो", "hoga": "होगा", "hogi": "होगी", "hoon": "हूँ", "hu": "हूँ", "hua": "हुआ",
    "iska": "इसका", "isliye": "इसलिए",
    "jisme": "जिसमें",
    "ka": "का", "kar": "कर", "kardo": "कर दो", "karna": "करना", "karo": "करो",
    "khabar": "खबर", "khabrein": "खबरें", "khol": "खोल", "kholo": "खोलो",
    "ki": "की", "ke": "के", "ko": "को", "koi": "कोई", "kuch": "कुछ", "kya": "क्या",
    "lagta": "लगता", "liye": "लिए",
    "main": "मैं", "mausam": "मौसम", "matlab": "मतलब", "mein": "में",
    "mera": "मेरा", "mere": "मेरे", "milte": "मिलते", "mujhe": "मुझे",
    "nahi": "नहीं", "namaste": "नमस्ते", "naya": "नया", "naye": "नए", "nayi": "नई",
    "notes": "नोट्स", "note": "नोट",
    "padho": "पढ़ो", "par": "पर", "pe": "पर", "pehle": "पहले", "percent": "परसेंट",
    "phir": "फिर", "poora": "पूरा",
    "raha": "रहा", "rahe": "रहे", "rahi": "रही", "ready": "रेडी",
    "sab": "सब", "samajh": "समझ", "se": "से", "set": "सेट", "shayad": "शायद",
    "shukriya": "शुक्रिया", "sunao": "सुनाओ", "suna": "सुना",
    "taaza": "ताज़ा", "tasks": "टास्क्स", "thoda": "थोड़ा", "theek": "ठीक", "toh": "तो",
    "tum": "तुम",
    "wala": "वाला", "wali": "वाली",
    "ya": "या", "yaar": "यार", "ye": "यह", "yeh": "यह",
    "zara": "ज़रा",
}

_tts_queue: _queue.Queue = _queue.Queue()
_tts_worker_thread: threading.Thread | None = None
_tts_worker_lock = threading.Lock()
_mci_counter = 0
_mci_lock = threading.Lock()
_edge_cooldown_until = 0.0


def get_tts_provider() -> str:
    raw = os.getenv("TTS_PROVIDER", DEFAULT_TTS_PROVIDER).strip().strip('"').strip("'").lower()
    if raw in ("edge", "auto", "sapi5", "sapi"):
        return "sapi5" if raw == "sapi" else raw
    return DEFAULT_TTS_PROVIDER


def get_tts_rate() -> str:
    raw = os.getenv("TTS_RATE", DEFAULT_TTS_RATE).strip().strip('"').strip("'")
    return raw or DEFAULT_TTS_RATE


def is_single_voice_locked() -> bool:
    raw = os.getenv("TTS_LOCK_SINGLE_VOICE", "true" if DEFAULT_LOCK_SINGLE_VOICE else "false").strip().lower()
    return raw in ("1", "true", "yes", "on")


def get_edge_timeout_seconds() -> float:
    raw = (
        os.getenv("TTS_EDGE_TIMEOUT", "").strip()
        or os.getenv("TTS_EDGE_TIMEOUT_SEC", "").strip()
        or str(DEFAULT_EDGE_TIMEOUT_SEC)
    )
    try:
        return max(1.0, min(20.0, float(raw)))
    except Exception:
        return DEFAULT_EDGE_TIMEOUT_SEC


def reset_edge_cooldown() -> None:
    global _edge_cooldown_until
    _edge_cooldown_until = 0.0


def clean_text_for_tts(text: str, lang: str | None = None) -> str:
    """Strip markdown, URLs, and robotic symbols for smooth spoken delivery."""
    s = str(text or "").strip()
    if not s:
        return ""
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"```[\s\S]*?```", " ", s)
    s = re.sub(r"`([^`]*)`", r"\1", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"__([^_]+)__", r"\1", s)
    s = re.sub(r"(?m)^\s*[-*•]+\s+", "", s)
    s = s.replace("...", " ")
    s = re.sub(r"[*_#~>|]+", " ", s)
    s = re.sub(r"(\d)\s*%", r"\1 percent", s)
    s = re.sub(r"°\s*C\b", " degree celsius", s, flags=re.IGNORECASE)
    s = re.sub(r"\bmWh\b", " milliwatt hour", s)
    s = re.sub(r"\s+:\s+", ", ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _looks_hindi_or_hinglish(text: str) -> bool:
    if _DEVANAGARI_RE.search(text):
        return True
    tokens = re.findall(r"[a-zA-Z']+", text.lower())
    if not tokens:
        return False
    hits = sum(1 for tok in tokens if tok in _HINGLISH_HINT_WORDS)
    return hits >= 2 or (hits >= 1 and len(tokens) <= 5)


def roman_hinglish_to_devanagari(text: str) -> str:
    """Convert common Roman Hinglish phrases/words into Devanagari for smooth Hindi neural TTS."""
    s = str(text or "").strip()
    if not s or _DEVANAGARI_RE.search(s):
        return s
    if not _looks_hindi_or_hinglish(s):
        return s

    out = s
    for roman_phrase, deva_phrase in _ROMAN_TO_DEVA_PHRASES:
        out = re.sub(r"\b" + re.escape(roman_phrase) + r"\b", deva_phrase, out, flags=re.IGNORECASE)

    def _repl_word(match: re.Match[str]) -> str:
        w = match.group(0)
        return _ROMAN_TO_DEVA_WORDS.get(w.lower(), w)

    out = re.sub(r"\b[a-zA-Z]+\b", _repl_word, out)
    return out


def select_voice(text: str, lang: str | None = None) -> str:
    """Pick neural voice; locked to TTS_VOICE_HI when TTS_LOCK_SINGLE_VOICE=true."""
    voice_hi = os.getenv("TTS_VOICE_HI", DEFAULT_VOICE_HI).strip().strip('"').strip("'") or DEFAULT_VOICE_HI
    voice_en = os.getenv("TTS_VOICE_EN", DEFAULT_VOICE_EN).strip().strip('"').strip("'") or DEFAULT_VOICE_EN
    if is_single_voice_locked():
        return voice_hi
    lang_norm = str(lang or "").strip().lower()
    if lang_norm in ("hi", "hindi", "hinglish") or _looks_hindi_or_hinglish(text):
        return voice_hi
    return voice_en


def split_tts_chunks(
    text: str,
    max_chars: int = 135,
    first_max_chars: int | None = 75,
) -> list[str]:
    """Split long replies into short sentence-sized chunks (fast <=75 char Chunk 0)."""
    clean = re.sub(r"\s+", " ", str(text or "").replace("...", " ")).strip()
    if not clean:
        return []
    first_lim = int(first_max_chars) if first_max_chars else max_chars
    if len(clean) <= min(max_chars, first_lim):
        return [clean]
    sentences = [s.strip() for s in re.split(r"(?<=[.!?।])\s+", clean) if s.strip()]
    chunks: list[str] = []
    current = ""
    for sent in sentences:
        lim = first_lim if not chunks else max_chars
        if len(sent) > lim:
            if current:
                chunks.append(current)
                current = ""
                lim = max_chars
            words = sent.split(" ")
            part = ""
            for w in words:
                cur_lim = first_lim if not chunks else max_chars
                cand = f"{part} {w}".strip() if part else w
                if len(cand) <= cur_lim:
                    part = cand
                else:
                    if part:
                        chunks.append(part)
                    part = w
            if part:
                chunks.append(part)
            continue
        cand = f"{current} {sent}".strip() if current else sent
        if len(cand) <= lim:
            current = cand
        else:
            if current:
                chunks.append(current)
            current = sent
    if current:
        chunks.append(current)
    return chunks or [clean]


# ---------------------------------------------------------------------------
# Tier 1: edge-tts + Windows winmm.dll MCI playback (with N+1 prefetch)
# ---------------------------------------------------------------------------

def _synthesize_edge_to_file(text: str, voice: str, rate: str, out_path: str, timeout: float) -> None:
    import aiohttp  # lazy
    import edge_tts  # lazy

    async def _run() -> None:
        connector = aiohttp.TCPConnector(family=socket.AF_INET)
        try:
            comm = edge_tts.Communicate(
                text,
                voice,
                rate=rate,
                connector=connector,
                connect_timeout=min(4, int(max(1, timeout))),
                receive_timeout=max(3, int(round(timeout))),
                max_retries=1,
                retry_delay=0.15,
            )
            await asyncio.wait_for(comm.save(out_path), timeout=timeout)
        finally:
            await connector.close()

    asyncio.run(_run())
    if not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        raise RuntimeError("edge-tts produced empty audio")


def _play_mp3_winmm(mp3_path: str, on_start: Callable[[], None] | None = None) -> None:
    """Play MP3 synchronously via Windows built-in winmm.dll MCI (zero extra deps)."""
    if os.name != "nt":
        raise RuntimeError("winmm MCI requires Windows")
    global _mci_counter
    with _mci_lock:
        _mci_counter += 1
        alias = f"insane_tts_{os.getpid()}_{_mci_counter}"

    winmm = ctypes.windll.winmm
    buf = ctypes.create_unicode_buffer(256)

    def _mci(cmd: str) -> int:
        return int(winmm.mciSendStringW(cmd, buf, 256, 0))

    rc_open = _mci(f'open "{mp3_path}" type mpegvideo alias {alias}')
    if rc_open != 0:
        raise RuntimeError(f"winmm open failed rc={rc_open}")
    try:
        if on_start is not None:
            try:
                on_start()
            except Exception:
                pass
        rc_play = _mci(f"play {alias} wait")
        if rc_play != 0:
            raise RuntimeError(f"winmm play failed rc={rc_play}")
    finally:
        try:
            _mci(f"close {alias}")
        except Exception:
            pass


def _make_temp_mp3() -> str:
    fd, tmp_path = tempfile.mkstemp(prefix="insane_tts_", suffix=".mp3")
    os.close(fd)
    return tmp_path


def _remove_file_quiet(path: str | None) -> None:
    if path:
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass


def _speak_with_edge(
    text: str,
    lang: str | None = None,
    on_start: Callable[[], None] | None = None,
) -> str:
    """Synthesize and play one chunk with edge-tts + winmm MCI. Returns voice ID."""
    voice = select_voice(text, lang=lang)
    rate = get_tts_rate()
    timeout = get_edge_timeout_seconds()
    tmp_path = _make_temp_mp3()
    try:
        _synthesize_edge_to_file(text, voice, rate, tmp_path, timeout=timeout)
        try:
            _play_mp3_winmm(tmp_path, on_start=on_start)
        except TypeError:
            if on_start is not None:
                try:
                    on_start()
                except Exception:
                    pass
            _play_mp3_winmm(tmp_path)
        return voice
    finally:
        _remove_file_quiet(tmp_path)


def _start_prefetch_edge(chunk: str, voice: str, rate: str, timeout: float) -> dict[str, object]:
    """Synthesize chunk N+1 in a background thread while chunk N plays."""
    state: dict[str, object] = {
        "path": _make_temp_mp3(),
        "done": threading.Event(),
        "error": None,
    }

    def _job() -> None:
        try:
            _synthesize_edge_to_file(chunk, voice, rate, str(state["path"]), timeout=timeout)
        except BaseException as exc:
            state["error"] = exc
        finally:
            done_ev = state["done"]
            if isinstance(done_ev, threading.Event):
                done_ev.set()

    th = threading.Thread(target=_job, name="insane-tts-prefetch", daemon=True)
    th.start()
    return state


# ---------------------------------------------------------------------------
# Tier 2: Chunked SAPI5 (pyttsx3) worker queue
# ---------------------------------------------------------------------------

def _speak_with_sapi(text: str, on_start: Callable[[], None] | None = None) -> None:
    """Runs ONLY inside the dedicated TTS worker thread with fresh per-utterance engine."""
    import pyttsx3  # lazy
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
        if on_start is not None:
            try:
                on_start()
            except Exception:
                pass
        engine.say(text)
        engine.runAndWait()
    finally:
        if engine is not None:
            try:
                engine.stop()
            except Exception:
                pass
            del engine


def _tts_worker_loop() -> None:
    while True:
        item = _tts_queue.get()
        try:
            if item is None:
                return
            if len(item) == 4:
                text, done, err_box, on_start = item
            else:
                text, done, err_box = item
                on_start = None
            try:
                _speak_with_sapi(text, on_start=on_start)
            except Exception as exc:
                err_box["error"] = exc
            finally:
                done.set()
        finally:
            _tts_queue.task_done()


def _ensure_tts_worker() -> None:
    global _tts_worker_thread
    with _tts_worker_lock:
        if _tts_worker_thread is None or not _tts_worker_thread.is_alive():
            _tts_worker_thread = threading.Thread(
                target=_tts_worker_loop, name="insane-tts", daemon=True
            )
            _tts_worker_thread.start()


def speak_chunk_sapi(
    chunk: str,
    log_fn: Callable[[str, str], None] | None = None,
    on_start: Callable[[], None] | None = None,
) -> None:
    _ensure_tts_worker()
    done = threading.Event()
    err_box: dict[str, BaseException] = {}
    _tts_queue.put((chunk, done, err_box, on_start))
    chunk_timeout = max(12.0, min(25.0, len(chunk) * 0.18 + 6.0))
    if not done.wait(timeout=chunk_timeout):
        if log_fn:
            log_fn("WARN", f"TTS SAPI worker timed out on chunk ({len(chunk)} chars)")
    elif "error" in err_box and log_fn:
        log_fn("ERROR", f"TTS SAPI: {err_box['error']}")


def prepare_speech_text(display_text: str, tts_text: str | None = None, lang: str | None = None) -> tuple[str, str]:
    """Return (sapi_display_clean, edge_speech_clean) supporting dual-script output."""
    clean_disp = clean_text_for_tts(display_text, lang=lang)
    raw_edge = tts_text if (tts_text and str(tts_text).strip()) else clean_disp
    clean_edge = clean_text_for_tts(raw_edge, lang=lang)
    if clean_edge and not _DEVANAGARI_RE.search(clean_edge):
        voice = select_voice(clean_edge, lang=lang)
        if voice.lower().startswith("hi-in"):
            clean_edge = roman_hinglish_to_devanagari(clean_edge)
    return clean_disp, clean_edge or clean_disp


def _call_speak_edge(chunk: str, lang: str | None, on_start: Callable[[], None]) -> str:
    try:
        return _speak_with_edge(chunk, lang=lang, on_start=on_start)
    except TypeError as exc:
        if "on_start" not in str(exc) and "unexpected keyword" not in str(exc):
            raise
        on_start()
        return _speak_with_edge(chunk, lang=lang)


def _call_speak_sapi(chunk: str, log_fn: Callable[[str, str], None] | None, on_start: Callable[[], None]) -> None:
    try:
        speak_chunk_sapi(chunk, log_fn=log_fn, on_start=on_start)
    except TypeError as exc:
        if "on_start" not in str(exc) and "unexpected keyword" not in str(exc):
            raise
        on_start()
        speak_chunk_sapi(chunk, log_fn=log_fn)


def speak_chunks(
    text: str,
    lang: str | None = None,
    log_fn: Callable[[str, str], None] | None = None,
    tts_text: str | None = None,
    on_playback_start: Callable[[], None] | None = None,
) -> dict[str, str]:
    """Speak cleaned text via Tier 1 (single <=220-char request or chunked prefetch) with SAPI5 fallback.

    Fires `on_playback_start()` right when Chunk 0 audio playback begins.
    """
    global _edge_cooldown_until
    clean_disp, clean_edge = prepare_speech_text(text, tts_text=tts_text, lang=lang)
    if not clean_disp and not clean_edge:
        trace_logger.trace("SPEAK", "tts tier=none empty")
        return {"tier": "none", "voice": ""}

    start_state = {"fired": False}

    def _fire_start_once() -> None:
        if start_state["fired"]:
            return
        start_state["fired"] = True
        if on_playback_start is not None:
            try:
                on_playback_start()
            except Exception:
                pass

    single_short = (
        len(clean_edge) <= _SINGLE_TTS_REQUEST_MAX_CHARS
        and len(clean_disp) <= _SINGLE_TTS_REQUEST_MAX_CHARS
    )
    provider = get_tts_provider()
    use_edge = provider in ("edge", "auto") and time.monotonic() >= _edge_cooldown_until

    if not use_edge:
        sapi_chunks = (
            ([clean_disp] if clean_disp else [])
            if single_short
            else split_tts_chunks(clean_disp, max_chars=160, first_max_chars=75)
        )
        for chunk in sapi_chunks:
            _call_speak_sapi(chunk, log_fn=log_fn, on_start=_fire_start_once)
        trace_logger.trace("SPEAK", f"tts tier=sapi5 voice=sapi5 chars={len(clean_disp)}")
        return {"tier": "sapi5", "voice": "sapi5"}

    if single_short:
        edge_chunks = [clean_edge]
        disp_chunks = [clean_disp] if clean_disp else []
    else:
        edge_chunks = split_tts_chunks(clean_edge, max_chars=135, first_max_chars=75)
        disp_chunks = split_tts_chunks(clean_disp, max_chars=160, first_max_chars=75)
    voice = select_voice(clean_edge, lang=lang)
    rate = get_tts_rate()
    timeout = get_edge_timeout_seconds()

    used_tier = "edge"
    used_voice = voice
    prefetch: dict[str, object] | None = None

    try:
        for idx, chunk in enumerate(edge_chunks):
            if time.monotonic() < _edge_cooldown_until:
                if prefetch is not None:
                    done_ev = prefetch.get("done")
                    if isinstance(done_ev, threading.Event):
                        done_ev.wait(1.0)
                    _remove_file_quiet(str(prefetch.get("path") or ""))
                    prefetch = None
                fallback_chunk = disp_chunks[idx] if idx < len(disp_chunks) else chunk
                _call_speak_sapi(fallback_chunk, log_fn=log_fn, on_start=_fire_start_once)
                used_tier = "sapi5"
                used_voice = "sapi5"
                continue

            next_prefetch: dict[str, object] | None = None
            if prefetch is not None:
                cur_prefetch = prefetch
                cur_path = str(cur_prefetch.get("path") or "")
                done_ev = cur_prefetch["done"]
                if isinstance(done_ev, threading.Event):
                    done_ev.wait(timeout + 1.0)
                if cur_prefetch["error"] is None and idx + 1 < len(edge_chunks):
                    next_prefetch = _start_prefetch_edge(edge_chunks[idx + 1], voice, rate, timeout)
                try:
                    if cur_prefetch["error"] is not None:
                        raise cur_prefetch["error"]  # type: ignore[misc]
                    try:
                        _play_mp3_winmm(cur_path, on_start=_fire_start_once)
                    except TypeError:
                        _fire_start_once()
                        _play_mp3_winmm(cur_path)
                    used_tier = "edge"
                    used_voice = voice
                except Exception as exc:
                    _edge_cooldown_until = time.monotonic() + _EDGE_COOLDOWN_SEC
                    if log_fn:
                        err_desc = str(exc) or repr(exc)
                        log_fn("WARN", f"Edge TTS fallback to SAPI5: {type(exc).__name__}: {err_desc} (len={len(chunk)})")
                    fallback_chunk = disp_chunks[idx] if idx < len(disp_chunks) else chunk
                    _call_speak_sapi(fallback_chunk, log_fn=log_fn, on_start=_fire_start_once)
                    used_tier = "sapi5"
                    used_voice = "sapi5"
                finally:
                    _remove_file_quiet(cur_path)
                prefetch = next_prefetch
                continue
            else:
                if idx + 1 < len(edge_chunks):
                    next_prefetch = _start_prefetch_edge(edge_chunks[idx + 1], voice, rate, timeout)
                try:
                    used_voice = _call_speak_edge(chunk, lang=lang, on_start=_fire_start_once)
                    used_tier = "edge"
                except Exception as exc:
                    _edge_cooldown_until = time.monotonic() + _EDGE_COOLDOWN_SEC
                    if log_fn:
                        err_desc = str(exc) or repr(exc)
                        log_fn("WARN", f"Edge TTS fallback to SAPI5: {type(exc).__name__}: {err_desc} (len={len(chunk)})")
                    fallback_chunk = disp_chunks[idx] if idx < len(disp_chunks) else chunk
                    _call_speak_sapi(fallback_chunk, log_fn=log_fn, on_start=_fire_start_once)
                    used_tier = "sapi5"
                    used_voice = "sapi5"
                prefetch = next_prefetch
    finally:
        if prefetch is not None:
            done_ev = prefetch.get("done")
            if isinstance(done_ev, threading.Event):
                done_ev.wait(1.0)
            _remove_file_quiet(str(prefetch.get("path") or ""))

    trace_logger.trace("SPEAK", f"tts tier={used_tier} voice={used_voice} chars={len(clean_disp)}")
    return {"tier": used_tier, "voice": used_voice}
