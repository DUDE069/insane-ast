"""Instant local (zero-network) 'what can you do?' intent handler.

The assistant checks this module before any speech-to-text/Gemini call so
capability questions in English, Hinglish (Roman) or Devanagari are answered
immediately in the user's own language. Pure stdlib regex, no heavy imports.
"""
from __future__ import annotations

import re

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")

# English capability questions (natural variations, fillers allowed around them).
_EN_PATTERNS = (
    re.compile(r"\bwhat(?:\s+all)?(?:\s+kind\s+of\s+things?)?\s+(?:can|do|could)\s+you\s+do\b"),
    re.compile(r"\bwhat\s+are\s+your\s+(?:features?|capabilities|skills|abilities|functions?)\b"),
    re.compile(r"\bhow\s+(?:can|do|could)\s+you\s+help(?:\s+me)?(?:\s+(?:today|now|please))?\s*[?.!]*$"),
    re.compile(r"\b(?:tell|list|show|explain)(?:\s+me)?\s+(?:about\s+)?your\s+(?:features?|capabilities|skills|abilities|functions?)\b"),
    re.compile(r"\bwhat\s+are\s+you\s+capable\s+of\b"),
    re.compile(r"\bwhat\s+can\s+i\s+(?:ask|tell|command|use)\s+you\b"),
    re.compile(r"\bwhat\s+all\s+(?:things\s+)?can\s+you\s+do\b"),
)

# Romanized Hindi / Hinglish capability questions.
_HI_ROMAN_PATTERNS = (
    re.compile(r"\bkya(?:\s+kya)?\s+(?:(?:kaam|kaaj)\s+)?kar\s+(?:sakte|sakti|sakta)\s+(?:ho|hain|hu|hun)\b"),
    re.compile(r"\b(?:tumhare|tumhara|aapke|aapka|tere|teri)\s+(?:features?|capabilities|skills)\b"),
    re.compile(r"\b(?:tumhare|aapke|tere)\s+kaam\s+(?:kya\s+)?(?:hai|hain|he)\b"),
    re.compile(r"\b(?:features?|capabilities)\s+(?:kya\s+)?(?:hai|hain|he|batao)\b"),
    re.compile(r"\btum\s+(?:kya|kaun|kaise)\b.*\b(?:kar|help)\s+(?:sakte|sakti)\s+(?:ho|hain)\b"),
    re.compile(r"\baap\s+(?:kya|kaun|kaise)\b.*\b(?:kar|help)\s+(?:sakte|sakti)\s+(?:ho|hain)\b"),
)

# Devanagari Hindi capability questions.
_HI_DEVA_PATTERNS = (
    re.compile(r"क्या(?:\s+क्या)?\s+(?:काम\s+)?कर\s+(?:सकते|सकती|सकता)\s+(?:हो|हैं|हूँ|हूं)"),
    re.compile(r"(?:तुम्हारे|तुम्हारा|आपके|आपका|तेरे|तेरी)\s+(?:features?|फीचर|फीचर्स|क्षमताएं|क्षमताएँ|काम)\b"),
    re.compile(r"(?:features?|फीचर|फीचर्स|क्षमताएं|क्षमताएँ)\s+(?:क्या|बताओ|बताइए)"),
    re.compile(r"तुम\s+(?:मेरे\s+लिए\s+)?क्या\s+कर\s+सकते\s+हो"),
    re.compile(r"आप\s+(?:मेरे\s+लिए\s+)?(?:क्या\s+क्या\s+)?कर\s+सकते\s+हो"),
    re.compile(r"मेरे\s+लिए\s+क्या(?:\s+क्या)?\s+कर\s+सकते\s+हो"),
)

_EN_REPLY = (
    "I can open and switch your installed apps, like Chrome, Brave, WhatsApp, Instagram and VS Code, "
    "and I can control Windows settings such as volume, brightness, WiFi and timers. "
    "I can also automate desktop tasks like typing, clicking, resizing windows and running coding workflows, "
    "with safety checks and confirmation before risky actions. "
    "I can help with coding questions, schedule or dispatch cloud tasks, and answer your voice questions quickly. "
    "Just tell me what you want to do in English, Hindi or Hinglish."
)

_HI_ROMAN_REPLY = (
    "Main aapke installed apps khol aur switch kar sakta hoon, jaise Chrome, Brave, WhatsApp, Instagram aur VS Code, "
    "aur Windows settings jaise volume, brightness, WiFi aur timers control kar sakta hoon. "
    "Main desktop automation bhi kar sakta hoon — typing, clicking, windows resize aur coding workflows — "
    "safety checks aur risky actions se pehle confirmation ke saath. "
    "Main coding questions me help kar sakta hoon, scheduled ya cloud tasks bhej sakta hoon, aur voice sawalon ka jawab de sakta hoon. "
    "Bas English, Hindi ya Hinglish me bataiye aapko kya karna hai."
)

_HI_DEVA_REPLY = (
    "मैं आपके installed apps खोल और switch कर सकता हूँ, जैसे Chrome, Brave, WhatsApp, Instagram और VS Code, "
    "और Windows settings जैसे volume, brightness, WiFi और timers control कर सकता हूँ। "
    "मैं desktop automation भी कर सकता हूँ — typing, clicking, windows resize और coding workflows — "
    "safety checks और risky actions से पहले confirmation के साथ। "
    "मैं coding questions में help कर सकता हूँ, scheduled या cloud tasks भेज सकता हूँ, और voice सवालों का जवाब दे सकता हूँ। "
    "बस English, Hindi या Hinglish में बताइए आपको क्या करना है।"
)


def _normalize(text: str) -> str:
    if not text:
        return ""
    t = str(text).strip().lower()
    t = re.sub(r"[?!.,;:]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _matches_hi_deva(text: str) -> bool:
    return any(p.search(text) for p in _HI_DEVA_PATTERNS)


def _matches_hi_roman(text: str) -> bool:
    return any(p.search(text) for p in _HI_ROMAN_PATTERNS)


def _matches_en(text: str) -> bool:
    return any(p.search(text) for p in _EN_PATTERNS)


def detect_capability_language(text: str) -> str | None:
    """Return 'en' or 'hi' when text asks what the assistant can do, else None."""
    t = _normalize(text)
    if not t:
        return None
    if _DEVANAGARI_RE.search(t):
        return "hi" if _matches_hi_deva(t) else None
    if _matches_hi_roman(t):
        return "hi"
    if _matches_en(t):
        return "en"
    return None


def is_capability_question(text: str) -> bool:
    return detect_capability_language(text) is not None


def get_capability_reply(text: str) -> str | None:
    """Instant local reply in the user's language (None if not a capability question)."""
    lang = detect_capability_language(text)
    if lang is None:
        return None
    if lang == "hi":
        # Mirror the script the user typed: Devanagari -> Devanagari, Hinglish -> Roman.
        if _DEVANAGARI_RE.search(text or ""):
            return _HI_DEVA_REPLY
        return _HI_ROMAN_REPLY
    return _EN_REPLY
