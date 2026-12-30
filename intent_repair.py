"""Pause-continuation checks and clipped/fragment intent repair.

Designed to stay ultra-lightweight: stdlib only at import time; app_registry
and Gemini are only accessed lazily when local/contextual repair is invoked.
"""
from __future__ import annotations

import difflib
import json
import os
import re
from typing import Any

# Trailing tokens that clearly indicate the speaker was cut off mid-thought.
_DANGLING_CONNECTORS = {
    "and", "or", "to", "for", "of", "in", "on", "at", "with", "about", "from",
    "into", "onto", "using", "via", "the", "a", "an", "my", "this", "that",
    "aur", "ya", "pe", "par", "mein", "me", "mai", "ko", "ka", "ki", "ke",
    "se", "liye", "wala", "wali", "wale", "matlab", "bare", "baare",
}

_DANGLING_SINGLE_VERBS = {
    "open", "close", "launch", "start", "run", "search", "find", "play",
    "switch", "translate", "define", "explain", "meaning", "check", "read",
    "add", "write", "create", "set", "show", "tell",
    "kholo", "kholdo", "band", "batao", "dikhao", "sunao", "likho", "karo",
    "dhundo", "khojo", "bajao", "chalao", "matlab",
}

_DANGLING_TWO_WORD_TAILS = {
    "search for", "look up", "look for", "meaning of", "switch to", "go to",
    "open the", "close the", "play the", "tell me", "what is", "who is",
    "how to", "how is", "ke baare", "ke bare", "baare mein", "bare mein",
    "ka matlab", "ki meaning", "note add", "add karo", "ek note", "google pe",
    "google par", "youtube pe", "youtube par", "chrome pe", "chrome mein",
    "brave mein", "browser mein",
}

# Clipped / partial tokens -> canonical app names in app_registry.APP_REGISTRY
_CLIPPED_APP_ALIASES: dict[str, str] = {
    "what": "whatsapp",
    "wht": "whatsapp",
    "wapp": "whatsapp",
    "wa": "whatsapp",
    "whatsa": "whatsapp",
    "whatsap": "whatsapp",
    "watsapp": "whatsapp",
    "insta": "instagram",
    "inst": "instagram",
    "instag": "instagram",
    "ig": "instagram",
    "brav": "brave",
    "brv": "brave",
    "chro": "chrome",
    "chrom": "chrome",
    "goog": "chrome",
    "disc": "discord",
    "dc": "discord",
    "tele": "telegram",
    "tg": "telegram",
    "spot": "spotify",
    "spotif": "spotify",
    "yout": "youtube",
    "yt": "youtube",
    "ytube": "youtube",
    "vsc": "vs code",
    "vscode": "vs code",
    "code": "vs code",
    "calc": "calculator",
    "cal": "calculator",
    "term": "terminal",
    "sett": "settings",
    "setting": "settings",
    "expl": "file explorer",
    "explor": "file explorer",
    "notep": "notepad",
    "msedge": "edge",
    "canv": "canva",
    "capc": "capcut",
    "post": "postman",
    "gith": "github desktop",
}

_KNOWN_APP_TARGETS = (
    "whatsapp", "instagram", "brave", "chrome", "discord", "telegram",
    "spotify", "youtube", "vs code", "edge", "notepad", "calculator",
    "settings", "terminal", "file explorer", "word", "excel", "powerpoint",
    "vlc", "steam", "postman", "canva", "capcut", "zoom", "teams",
    "firefox", "opera", "perplexity", "github desktop", "android studio",
)

_ACTION_VERBS_OPEN = {"open", "launch", "start", "run", "kholo", "kholdo"}
_ACTION_VERBS_CLOSE = {"close", "exit", "quit", "kill", "band"}
_ACTION_VERBS_SWITCH = {"switch", "focus"}

_REFERENCE_WORDS = {"iska", "iski", "iske", "is", "it", "this", "that", "ye", "yeh"}


def _clean_text(text: str) -> str:
    t = str(text or "").strip()
    t = re.sub(r"\s+", " ", t)
    return t.strip(" .,!?;:\"'…")


_LIFECYCLE_VERBS_RE = re.compile(
    r"\b(?:close|closed|band|quit|exit|kill|open|kholo|kholdo|khol|launch|start|focus|switch)\b",
    re.IGNORECASE,
)

# Never extract open/close/launch actions from negated or meta-linguistic sentences:
#   "don't open chrome", "mat kholo", "open kya hota hai", "matlab open kya hota hai",
#   "what does open mean", "why did you open chrome", "band mat karo".
_NEGATION_META_RE = re.compile(
    r"(?:\b(?:don'?t|dont|do\s+not|never|avoid|stop|mat|na|nahi|nhi|not)\b\s+"
    r"(?:[\w']+\s+){0,3}"
    r"(?:open|close|launch|start|run|kill|band|quit|exit|kholo|khol|kholdo|chalu)\b)"
    r"|(?:\b(?:band|khol|kholo|open|close)\s+(?:mat|na|nahi|nhi)\b)"
    r"|(?:\b(?:matlab|meaning|matlb|matalab)\b.{0,32}\b(?:open|close|launch|band|kholo|khol)\b)"
    r"|(?:\b(?:open|close|launch|band|kholo|khol)\b.{0,32}\b(?:kya\s+hota|kya\s+hai|matlab|meaning|means|ka\s+matlab)\b)"
    r"|(?:\b(?:what|why|how|kya|kyun|kyu)\b.{0,32}\b(?:open|close|band|kholo|khol)\b.{0,24}\b(?:mean|meaning|matlab|hota|hoti|hua|hota\s+hai)\b)",
    re.IGNORECASE,
)


def is_negated_or_meta_command(text: str) -> bool:
    """True for negated ('don't open…') or meta ('matlab open kya hota hai') utterances."""
    low = _clean_text(text).lower()
    if not low:
        return False
    return bool(_NEGATION_META_RE.search(low))


def needs_continuation(text: str) -> bool:
    """True ONLY when an utterance ends mid-thought and merits a brief grace listen."""
    raw_str = str(text or "").rstrip()
    if raw_str.endswith("...") or raw_str.endswith("…"):
        return True
    cleaned = _clean_text(text).lower()
    if not cleaned:
        return False
    words = cleaned.split()
    if not words:
        return False

    # Complete reflexive phrases ("apne aap ko", "khud ko") are complete targets, not dangling!
    if cleaned.endswith(("apne aap ko", "khud ko", "yourself")):
        return False

    # Negated/meta sentences are complete thoughts — never wait for a continuation.
    if is_negated_or_meta_command(cleaned):
        return False

    # Complete full questions ending in '?' (e.g. "Kya tum ek message send kar sakte ho ...?")
    if raw_str.endswith("?") and len(words) >= 3:
        if any(w in words for w in ("hai", "hain", "ho", "sakte", "karo", "kijiye", "batao", "bataiye", "hoga", "hogi", "send", "kya", "kaun", "kab", "kahan")):
            return False

    # Completed command endings ("... karo", "... batao", "... khol do", "... sunao") never wait.
    if any(cleaned.endswith(sfx) for sfx in (
        " karo", " kar do", " kardo", " batao", " bataiye", " kholo", " khol do",
        " chalao", " sunao", " dikhao", " roko", " band karo", " band do", " kar dena",
    )):
        return False

    # Single word like "open", "search", "aur", "matlab"
    if len(words) == 1:
        return words[0] in _DANGLING_CONNECTORS or words[0] in _DANGLING_SINGLE_VERBS

    last = words[-1]
    if last in _DANGLING_CONNECTORS:
        return True

    if len(words) >= 2:
        tail2 = f"{words[-2]} {words[-1]}"
        if tail2 in _DANGLING_TWO_WORD_TAILS:
            return True

    # Transitive verb at the end ONLY with wake/polite/pronoun lead-ins (NOT complete "Isko close karo." / "WhatsApp open karo.")
    if last in _ACTION_VERBS_OPEN | _ACTION_VERBS_CLOSE | {"search", "find", "play", "define"}:
        lead = set(words[:-1])
        filler_only = {
            "insane", "hey", "ok", "okay", "please", "can", "could", "would",
            "you", "zara", "mera", "mere", "liye", "bro", "bhai", "boss",
        }
        if lead.issubset(filler_only):
            return True

    return False


def stitch_utterances(part1: str, part2: str) -> str:
    """Stitch an initial incomplete chunk with its continuation cleanly."""
    p1 = str(part1 or "").strip()
    p2 = str(part2 or "").strip()
    if not p1:
        return p2
    if not p2:
        return p1
    w1 = p1.split()
    w2 = p2.split()
    # Deduplicate single-word overlap at boundary (e.g., "... open" + "open whatsapp")
    if w1 and w2 and w1[-1].lower().strip(".,!?") == w2[0].lower().strip(".,!?"):
        w2 = w2[1:]
    return " ".join(w1 + w2).strip()


def _resolve_app_token(token: str) -> str | None:
    tok = re.sub(r"[^a-z0-9\s\-]", "", str(token or "").lower()).strip()
    if not tok:
        return None
    if tok in _CLIPPED_APP_ALIASES:
        return _CLIPPED_APP_ALIASES[tok]
    if tok in _KNOWN_APP_TARGETS:
        return tok
    if len(tok) >= 3:
        prefix_matches = [app for app in _KNOWN_APP_TARGETS if app.startswith(tok)]
        if len(prefix_matches) == 1:
            return prefix_matches[0]
        if prefix_matches:
            return prefix_matches[0]
    best_app = None
    best_ratio = 0.0
    for app in _KNOWN_APP_TARGETS:
        r = difflib.SequenceMatcher(None, tok, app).ratio()
        if r > best_ratio:
            best_ratio = r
            best_app = app
    if best_app and best_ratio >= 0.78:
        return best_app
    return None


def _resolve_reference_topic(recent_turns: list[dict[str, str]] | None) -> str:
    if not recent_turns:
        return ""
    for turn in reversed(recent_turns):
        user_txt = str(turn.get("user") or "").strip()
        if user_txt:
            return user_txt
    return ""


def apply_self_correction(
    text: str,
    recent_turns: list[dict[str, str]] | None = None,
) -> tuple[str, str | None, str | None]:
    """Detect and resolve inline/follow-up self-corrections.

    Examples:
      "open Word, sorry Chrome" -> ("open Chrome", "Word", "Chrome")
      "Word nahi, WhatsApp kholo" -> ("WhatsApp kholo", "Word", "WhatsApp")
      "nahi nahi Instagram" (after "open word") -> ("open Instagram", "open word", "Instagram")
      "change Word to Chrome" (after "open word") -> ("open Chrome", "Word", "Chrome")
    """
    raw = re.sub(r"\s+", " ", str(text or "").strip())
    if not raw:
        return raw, None, None
    if is_negated_or_meta_command(raw):
        return raw, None, None

    # 1. Explicit "change X to Y" (either inline or follow-up against previous turn)
    m_chg = re.search(
        r"^(?P<pre>.*?)\bchange\s+(?P<old>[a-zA-Z0-9\s._-]{1,32}?)\s+to\s+(?P<new>[a-zA-Z0-9\s._-]{1,32}?)\s*$",
        raw,
        re.IGNORECASE,
    )
    if m_chg:
        pre = (m_chg.group("pre") or "").strip(" ,.")
        old_tok = (m_chg.group("old") or "").strip(" ,.")
        new_tok = (m_chg.group("new") or "").strip(" ,.")
        if old_tok and new_tok:
            if pre:
                replaced = re.sub(re.escape(old_tok), new_tok, pre, count=1, flags=re.IGNORECASE)
                if replaced == pre:
                    replaced = f"{pre} {new_tok}".strip()
                return replaced, old_tok, new_tok
            prev = _resolve_reference_topic(recent_turns)
            if prev and old_tok.lower() in prev.lower():
                replaced = re.sub(re.escape(old_tok), new_tok, prev, count=1, flags=re.IGNORECASE)
                return replaced, old_tok, new_tok
            return f"open {new_tok}", old_tok, new_tok

    # 2. Inline "<prefix> <old>, sorry/actually/i mean/wait/scratch that/oops <new>"
    m_sorry = re.match(
        r"^(?P<left>.+?)(?:,\s*|\s+)(?:sorry|actually|i\s+mean|wait|oops|scratch\s+that|instead)\b[,:\s]+(?P<right>.+)$",
        raw,
        re.IGNORECASE,
    )
    if m_sorry:
        left = (m_sorry.group("left") or "").strip(" ,.")
        right = (m_sorry.group("right") or "").strip(" ,.")
        if right:
            left_words = left.split()
            right_words = right.split()
            if len(left_words) >= 2 and len(right_words) <= 2 and left_words[0].lower() in (
                _ACTION_VERBS_OPEN | _ACTION_VERBS_CLOSE | _ACTION_VERBS_SWITCH | {"search", "play"}
            ) and right_words[0].lower() not in (
                _ACTION_VERBS_OPEN | _ACTION_VERBS_CLOSE | _ACTION_VERBS_SWITCH | {"search", "play"}
            ):
                rebuilt = f"{left_words[0]} {right}".strip()
                return rebuilt, " ".join(left_words[1:]), right
            return right, left, right

    # 3. Standalone follow-up correction: "nahi nahi <new>" / "sorry <new>" / "i mean <new>"
    m_follow = re.match(
        r"^(?:nahi\s+nahi|nahi|sorry|i\s+mean|actually)\b[,:\s]+(?P<right>.+)$",
        raw,
        re.IGNORECASE,
    )
    if m_follow:
        right = (m_follow.group("right") or "").strip(" ,.")
        right_words = right.split()
        prev = _resolve_reference_topic(recent_turns)
        if right and prev and len(right_words) <= 2:
            prev_words = prev.split()
            if prev_words and prev_words[0].lower() in (
                _ACTION_VERBS_OPEN | _ACTION_VERBS_CLOSE | _ACTION_VERBS_SWITCH
            ) and right_words[0].lower() not in (
                _ACTION_VERBS_OPEN | _ACTION_VERBS_CLOSE | _ACTION_VERBS_SWITCH
            ):
                return f"{prev_words[0]} {right}".strip(), prev, right
        if right:
            return right, prev or raw, right

    # 4. Hinglish retraction: "<old> nahi[,] <new>"
    m_nahi_inline = re.match(
        r"^(?P<left>.+?)\s+nahi(?:\s+nahi)?(?:,\s*|\s+)(?P<right>.+)$",
        raw,
        re.IGNORECASE,
    )
    if m_nahi_inline:
        left = (m_nahi_inline.group("left") or "").strip(" ,.")
        right = (m_nahi_inline.group("right") or "").strip(" ,.")
        right_low = right.lower()
        if (
            left.lower() != "nahi"
            and right
            and not any(right_low.startswith(g) for g in ("hai", "hain", "hua", "aaya", "mila", "ho ", "tha", "kar"))
        ):
            left_words = left.split()
            right_words = right.split()
            if len(left_words) >= 2 and left_words[0].lower() in (
                _ACTION_VERBS_OPEN | _ACTION_VERBS_CLOSE | _ACTION_VERBS_SWITCH
            ) and right_words[0].lower() not in (
                _ACTION_VERBS_OPEN | _ACTION_VERBS_CLOSE | _ACTION_VERBS_SWITCH
            ):
                return f"{left_words[0]} {right}".strip(), " ".join(left_words[1:]), right
            return right, left, right

    return raw, None, None


def fast_repair_command(
    text: str,
    recent_turns: list[dict[str, str]] | None = None,
    memory_context: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Zero-latency local fuzzy/prefix repair & follow-up resolution."""
    raw = _clean_text(text)
    if not raw:
        return None
    low = raw.lower()
    words = low.split()
    mem = memory_context if isinstance(memory_context, dict) else {}

    # Never rewrite negated or meta-linguistic sentences into open/close commands.
    if is_negated_or_meta_command(low):
        return None

    # -1. Context-aware follow-up pronouns/retries using ConversationMemory:
    #     e.g., "usko band karo" (after opening WhatsApp), "aur details batao" (after battery_health),
    #     "dobara try karo" (after a failed command). Note: "isko close karo" stays active-window close.
    last_app = str(mem.get("last_app") or "").strip()
    if last_app and (
        re.search(r"\b(?:usko|use|woh\s+app|that\s+app)\s+(?:band|close|quit|exit|kill)\b", low)
        or re.search(r"\b(?:close|band)\s+(?:usko|use|that\s+app)\b", low)
    ):
        return {
            "repaired_text": f"close {last_app}",
            "intent": "close_app",
            "confidence": 0.92,
            "args": {"app": last_app},
            "clarify_speech": "",
            "source": "memory_followup",
        }

    last_route = str(mem.get("last_route") or "").strip()
    last_topic = str(mem.get("last_topic") or "").strip()
    if any(p in low for p in (
        "aur details", "full details", "detailed specs", "poori detail",
        "more details", "detail mein batao",
    )):
        if last_route == "battery_health" or last_topic == "battery_health":
            return {
                "repaired_text": "battery health detailed specs",
                "intent": "battery_health",
                "confidence": 0.92,
                "args": {"detailed": True},
                "clarify_speech": "",
                "source": "memory_followup",
            }
        if last_route == "notes_read" or last_topic == "notes_read":
            return {
                "repaired_text": "read my notes",
                "intent": "notes_read",
                "confidence": 0.90,
                "args": {},
                "clarify_speech": "",
                "source": "memory_followup",
            }

    last_failed = str(mem.get("last_failed_cmd") or "").strip()
    if last_failed and re.match(
        r"^(?:(?:dobara|dubara|phir\s+se|ek\s+baar\s+aur|again|please)\s+)?(?:try\s+again|retry(?:\s+karo)?|try\s+karo|karo)$",
        low,
    ):
        return {
            "repaired_text": last_failed,
            "intent": "retry",
            "confidence": 0.88,
            "args": {},
            "clarify_speech": "",
            "source": "memory_followup",
        }

    # -0. Clipped media/volume repair + protect explicit media/volume phrases from mis-rewrites
    clipped_map = {
        "down vol": ("down the volume", "volume_down"),
        "vol down": ("volume down", "volume_down"),
        "up vol": ("up the volume", "volume_up"),
        "vol up": ("volume up", "volume_up"),
        "prev song": ("previous song", "media_previous"),
        "prev music": ("previous music", "media_previous"),
        "prev vid": ("previous video", "media_previous"),
        "next vid": ("next video", "media_next"),
        "change mus": ("change the music", "media_next"),
        "next mus": ("next music", "media_next"),
    }
    if low in clipped_map:
        rep, intent_name = clipped_map[low]
        return {
            "repaired_text": rep,
            "intent": intent_name,
            "confidence": 0.94,
            "args": {},
            "clarify_speech": "",
            "source": "local_fuzzy",
        }

    _PROTECTED_MEDIA_VOL_RE = re.compile(
        r"\b(?:"
        r"(?:change|next|skip|agla|badlo)\s+(?:the\s+)?(?:music|song|track|video|gaana|gana)|"
        r"(?:go\s+to\s+|play\s+)?(?:previous|prev|last|pichla|pehle\s+wala)\s+(?:the\s+)?(?:music|song|track|video|gaana|gana)|"
        r"(?:down|up|lower|raise|increase|decrease|reduce|mute|unmute)\s+(?:the\s+)?(?:volume|vol|sound|awaz|awaaz)|"
        r"(?:volume|vol|sound|awaz|awaaz)\s+(?:down|up|kam|badhao|badha|band|mute|unmute|\d{1,3})|"
        r"(?:gaana|gana|video|music)\s+(?:badlo|change\s*karo|roko|chalao|band\s*karo)"
        r")\b",
        re.IGNORECASE,
    )
    if _PROTECTED_MEDIA_VOL_RE.search(low):
        return None

    # 0. Compound status + battery/notes queries MUST stay unified daily briefing
    if any(k in low for k in ("status", "briefing", "overview", "kya chal raha")) and any(
        k in low for k in ("battery", "bty", "notes", "tasks", "timer", "alarm", "aaj ka")
    ):
        return {
            "repaired_text": "daily briefing",
            "intent": "daily_briefing",
            "confidence": 0.94,
            "args": {},
            "clarify_speech": "",
            "source": "local_fuzzy",
        }

    # Never hijack explicit app/window lifecycle commands ("close the battery health checker window")
    # into battery_health / notes / news / weather telemetry lookups.
    has_lifecycle = bool(_LIFECYCLE_VERBS_RE.search(low))

    # 1. Clipped battery health fragments: "battery hel", "bty", "bat health", "bty hel"
    if not has_lifecycle and (
        (
            re.search(r"\b(?:bty|bat(?:tery)?)\s*(?:hel|heal|health|hea|check|stat|status)?\b", low)
            and any(tok in low for tok in ("bty", "hel", "heal", "health", "hea", "check"))
        )
        or low in ("bty", "battery hel", "bat hel")
    ):
        return {
            "repaired_text": "battery health",
            "intent": "battery_health",
            "confidence": 0.92,
            "args": {},
            "clarify_speech": "",
            "source": "local_fuzzy",
        }

    # 2. Clipped notes / tasks fragments
    if not has_lifecycle and low in ("note", "notes", "task", "tasks", "mere notes", "mere tasks", "pending", "pending tasks"):
        return {
            "repaired_text": "read my notes",
            "intent": "notes_read",
            "confidence": 0.88,
            "args": {},
            "clarify_speech": "",
            "source": "local_fuzzy",
        }

    # 3. Clipped news fragments
    if not has_lifecycle and low in ("khabar", "samachar", "taaza khabar", "naya khabar", "new news", "news"):
        return {
            "repaired_text": "latest news",
            "intent": "web_news",
            "confidence": 0.90,
            "args": {},
            "clarify_speech": "",
            "source": "local_fuzzy",
        }

    # 4. Clipped daily briefing fragments
    if not has_lifecycle and low in ("briefing", "status", "aaj ka status", "status batao", "kya chal raha hai"):
        return {
            "repaired_text": "daily briefing",
            "intent": "daily_briefing",
            "confidence": 0.90,
            "args": {},
            "clarify_speech": "",
            "source": "local_fuzzy",
        }

    # 5. Clipped meaning fragments ("X matlab", "matlab X", "iska matlab")
    m_mat = re.match(r"^(?:(.+?)\s+(?:ka\s+)?matlab|matlab\s+(.+))$", low)
    if m_mat:
        term = (m_mat.group(1) or m_mat.group(2) or "").strip()
        if term in _REFERENCE_WORDS:
            ref = _resolve_reference_topic(recent_turns)
            if ref:
                term = ref
        if term and term not in _REFERENCE_WORDS:
            return {
                "repaired_text": f"what is the meaning of {term}",
                "intent": "web_meaning",
                "confidence": 0.88,
                "args": {"query": term},
                "clarify_speech": "",
                "source": "local_fuzzy",
            }

    # 6. Clipped / reversed app open/close/switch:
    #    "open what", "what open", "open insta", "open brav", "close chro", "insta kholo"
    if len(words) == 2:
        w0, w1 = words
        if w0 in _ACTION_VERBS_OPEN:
            app = _resolve_app_token(w1)
            if app:
                return {
                    "repaired_text": f"open {app}",
                    "intent": "open_app",
                    "confidence": 0.91,
                    "args": {"app": app},
                    "clarify_speech": "",
                    "source": "local_fuzzy",
                }
        if w1 in _ACTION_VERBS_OPEN:
            app = _resolve_app_token(w0)
            if app:
                return {
                    "repaired_text": f"open {app}",
                    "intent": "open_app",
                    "confidence": 0.90,
                    "args": {"app": app},
                    "clarify_speech": "",
                    "source": "local_fuzzy",
                }
        if w0 in _ACTION_VERBS_CLOSE:
            app = _resolve_app_token(w1)
            if app:
                return {
                    "repaired_text": f"close {app}",
                    "intent": "close_app",
                    "confidence": 0.89,
                    "args": {"app": app},
                    "clarify_speech": "",
                    "source": "local_fuzzy",
                }
        if w0 in _ACTION_VERBS_SWITCH:
            app = _resolve_app_token(w1)
            if app:
                return {
                    "repaired_text": f"switch to {app}",
                    "intent": "switch_window",
                    "confidence": 0.86,
                    "args": {"app": app},
                    "clarify_speech": "",
                    "source": "local_fuzzy",
                }

    # 7. Single clipped open+app? e.g., "open whatsapp" with polite fillers -> "please open insta"
    for verb in _ACTION_VERBS_OPEN:
        if verb in words:
            idx = words.index(verb)
            tail = [w for w in words[idx + 1:] if w not in ("the", "my", "please", "app", "karo", "do")]
            if len(tail) == 1:
                app = _resolve_app_token(tail[0])
                if app:
                    return {
                        "repaired_text": f"open {app}",
                        "intent": "open_app",
                        "confidence": 0.88,
                        "args": {"app": app},
                        "clarify_speech": "",
                        "source": "local_fuzzy",
                    }

    return None


def default_clarify_speech(lang: str = "en") -> str:
    if str(lang or "").lower() in ("hi", "hinglish"):
        return "Maaf kijiye, thoda saaf nahi sun paaya. Kripya dubara bataiye aapko kya kholna ya check karna hai?"
    return "I didn't catch the full request — what should I open or check for you?"


_REPAIR_SYSTEM_PROMPT = """\
You repair clipped, mumbled, or mixed Hindi/Hinglish/English voice commands for a Windows desktop assistant named Insane.
Given the raw utterance, language, installed app names, capabilities, and last turns, infer what the user meant.

Return ONLY valid JSON with these exact keys:
{"repaired_text": str, "intent": str, "confidence": float, "args": dict, "clarify_speech": str}

Rules:
- confidence must be between 0.0 and 1.0.
- If the utterance is a conversational message, feeling, question, or follow-up (e.g. "Aur bataiye?", "Thand lag rahi hai", "Isme dikkat kya aa rahi hai?", "Why did that fail?"), return intent="chat", confidence=0.95, repaired_text=<utterance>.
- If confidence >= 0.72, repaired_text must be a clean executable English or Hinglish command matching one of the capabilities.
- If confidence < 0.72, set clarify_speech to a respectful, short 1-sentence question addressing the user as "aap" in Hindi/Hinglish (Roman Hinglish if lang is hi/hinglish, crisp English if lang is en). Never use Devanagari or "tum".
- Never invent private actions; if truly ambiguous fragment (like "woh wala kuch"), keep confidence < 0.72.
"""


def parse_repair_json(raw_text: str, lang: str = "en") -> dict[str, Any] | None:
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None
    s = raw_text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\s*```$", "", s)
    start = s.find("{")
    end = s.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(s[start : end + 1])
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        conf = float(data.get("confidence", 0.0))
    except Exception:
        conf = 0.0
    conf = max(0.0, min(1.0, conf))
    repaired = str(data.get("repaired_text") or "").strip()
    intent = str(data.get("intent") or "unknown").strip()
    args = data.get("args")
    if not isinstance(args, dict):
        args = {}
    clarify = str(data.get("clarify_speech") or "").strip()
    if not clarify:
        clarify = default_clarify_speech(lang)
    return {
        "repaired_text": repaired,
        "intent": intent,
        "confidence": conf,
        "args": args,
        "clarify_speech": clarify,
        "source": "gemini_repair",
    }


def repair_with_gemini(
    utterance: str,
    lang: str = "en",
    recent_turns: list[dict[str, str]] | None = None,
    installed_apps: list[str] | None = None,
    gemini_brain: Any = None,
    memory_context: dict[str, Any] | None = None,
    memory_summary: str = "",
) -> dict[str, Any] | None:
    """Contextual Gemini repair fallback for ambiguous/clipped utterances."""
    text = str(utterance or "").strip()
    if not text:
        return None

    brain = gemini_brain
    if brain is None:
        from llm_brain import LLMBrain
        brain = LLMBrain()
    if not getattr(brain, "available", False) or getattr(brain, "_auth_rejected", False):
        return None
    client = getattr(brain, "client", None)
    if client is None:
        return None

    if installed_apps is None:
        try:
            from app_registry import APP_REGISTRY
            installed_apps = sorted(APP_REGISTRY.keys())[:30]
        except Exception:
            installed_apps = list(_KNOWN_APP_TARGETS)

    capabilities = [
        "open_app", "close_app", "switch_window", "web_meaning", "web_news",
        "web_search", "notes_read", "notes_add", "battery_health",
        "daily_briefing", "volume", "brightness", "wifi", "bluetooth",
        "timer", "alarm", "media", "chat",
    ]
    payload: dict[str, Any] = {
        "utterance": text,
        "language": str(lang or "en"),
        "installed_apps": installed_apps[:30],
        "capabilities": capabilities,
        "last_turns": (recent_turns or [])[-4:],
    }
    if memory_context:
        payload["active_pc_context"] = memory_context
    if memory_summary:
        payload["memory_summary"] = memory_summary[:800]
    model_id = os.getenv("GEMINI_MODEL", "").strip() or getattr(brain, "model", "gemini-3.5-flash-lite")
    try:
        response = client.models.generate_content(
            model=model_id,
            contents=json.dumps(payload, ensure_ascii=False),
            config={
                "system_instruction": _REPAIR_SYSTEM_PROMPT,
                "temperature": 0.1,
                "max_output_tokens": 220,
                "response_mime_type": "application/json",
            },
        )
        raw_reply = getattr(response, "text", None) or ""
        return parse_repair_json(raw_reply, lang=lang)
    except Exception as exc:
        if hasattr(brain, "_handle_gemini_error"):
            brain._handle_gemini_error("intent_repair", exc)
        return None
