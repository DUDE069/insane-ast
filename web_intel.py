"""Low-RAM live web search, word/concept meanings, and live news briefing.

Strictly lazy-loaded and built on Python stdlib (urllib + xml.etree + json)
plus optional Gemini Flash-Lite synthesis. Zero Selenium/Playwright/browser bloat.
Launches a browser ONLY when the user explicitly requests opening in browser.
"""
from __future__ import annotations

from datetime import datetime
import html
import json
import os
import re
import time
from typing import Any, Callable
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import trace_logger

_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) InsaneAssistant/1.0"
_PRONOUN_REFS = {"iska", "iski", "iske", "it", "this", "that", "ye", "yeh"}
_last_news_context: dict[str, Any] = {}

_TOPIC_CANONICAL = {
    "tech": "technology",
    "technology": "technology",
    "ai": "AI",
    "artificial intelligence": "AI",
    "startup": "startups",
    "startups": "startups",
    "sports": "sports",
    "cricket": "cricket",
    "business": "business",
    "science": "science",
    "politics": "politics",
    "world": "world",
}

_TOPIC_KEYWORDS: dict[str, tuple[str, ...]] = {
    "technology": ("tech", "technology", "software", "ai", "artificial intelligence", "startup", "cyber", "semiconductor", "chip", "5g", "telecom", "digital", "app", "google", "microsoft", "apple", "it sector"),
    "ai": ("ai", "artificial intelligence", "llm", "gemini", "openai", "machine learning"),
    "startups": ("startup", "startups", "funding", "venture", "founder", "unicorn"),
    "cricket": ("cricket", "ipl", "bcci", "test match", "odi", "t20"),
    "sports": ("sport", "sports", "cricket", "football", "match", "tournament"),
    "business": ("business", "market", "economy", "stock", "sensex", "nifty", "startup"),
    "science": ("science", "space", "isro", "nasa", "research", "discovery"),
}

_US_CONTEXT_MARKERS = ("us ", "u.s.", "usa", "america", "boston", "new york", "new england", "massachusetts", "maine", "storm")


def get_last_news_context() -> dict[str, Any]:
    return dict(_last_news_context) if _last_news_context else {}


def set_last_news_context(headlines: list[dict[str, str]], topic: str = "", filter_topic: str = "") -> None:
    global _last_news_context
    _last_news_context = {
        "headlines": list(headlines or []),
        "topic": str(topic or ""),
        "filter_topic": str(filter_topic or ""),
        "timestamp": time.time(),
    }


def _disambiguate_region_india(text: str) -> str:
    low = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    if not low:
        return ""
    if re.search(r"\bnorth\s*-?\s*east\s+india\b", low):
        return "Northeast India"
    if re.search(r"\bnorth\s*-?\s*east\b", low) and not any(m in low for m in _US_CONTEXT_MARKERS):
        return "Northeast India"
    if "assam" in low:
        return "Assam"
    if "guwahati" in low:
        return "Guwahati"
    if "goalpara" in low:
        return "Goalpara"
    if "india" in low:
        return "India"
    return ""


def _extract_news_topic_and_filter(clean: str) -> tuple[str, str]:
    """Preserve topic modifiers + region (e.g. 'tech related news ... northeast ke upar' -> ('Northeast India technology', 'technology'))."""
    low = re.sub(r"\s+", " ", str(clean or "")).strip().lower()
    filter_topic = ""
    raw_topic = ""
    for raw_k, canon in _TOPIC_CANONICAL.items():
        if re.search(rf"\b{re.escape(raw_k)}\b", low):
            raw_topic = raw_k
            filter_topic = canon
            break

    region = _disambiguate_region_india(low)
    if not region:
        m_rel = re.search(r"\b([a-z][a-z\s]{1,32}?)\s+ke\s+(?:upar|baare|bare)\b", low)
        if m_rel:
            cand = m_rel.group(1).strip()
            for stop in ("kuch", "koi", "naya", "nayi", "related", "news", "batao", "sunao", "about"):
                cand = re.sub(rf"\b{stop}\b", "", cand).strip()
            cand = re.sub(r"\s+", " ", cand).strip()
            if cand and cand not in ("aaj", "is", "us"):
                region = _disambiguate_region_india(cand) or cand.title()
    if not region:
        m_of = re.search(r"\bnews\s+(?:of|about|from|for|in)\s+([a-z][a-z\s]{1,32})$", low)
        if m_of:
            cand = m_of.group(1).strip()
            region = _disambiguate_region_india(cand) or cand

    parts = []
    if region:
        parts.append(region)
    topic_label = filter_topic if region else (raw_topic or filter_topic)
    if topic_label and topic_label.lower() not in (region or "").lower():
        parts.append(topic_label)
    combined = " ".join(p for p in parts if p).strip()
    return combined, filter_topic


_NEWS_FOLLOWUP_RE = re.compile(
    r"\b(?:"
    r"isme\s+(?:koi\s+)?(?:tech|technology|ai|sports|cricket|business|science)(?:\s+related)?\s+kya\s+hai|"
    r"isme\s+(?:tech|technology|ai|sports|cricket|business|science)\s+(?:ka|ki|related)|"
    r"(?:any|anything)\s+(?:tech|technology|ai|sports|cricket|business)\s+(?:related\s+)?(?:in\s+(?:that|this|those|it)|here)|"
    r"what\s+about\s+(?:tech|technology|ai|sports|cricket)\s+in\s+(?:that|this|those)"
    r")\b",
    re.IGNORECASE,
)

_EXPLICIT_BROWSER_RE = re.compile(
    r"\b(?:"
    r"(?:in|on|via|through|using)\s+(?:the\s+)?(?:browser|chrome|google\s+chrome|brave|edge|microsoft\s+edge)|"
    r"(?:go\s+to|open)\s+(?:the\s+)?(?:chrome|google\s+chrome|brave|edge|microsoft\s+edge)\b|"
    r"(?:browser|chrome|brave|edge)\s+(?:mein|me|pe|par)\s*(?:jaake|jake|kholo|khol\s*do|dikhao|open|search)?|"
    r"open\s+(?:it\s+)?in\s+(?:browser|chrome|brave|edge)"
    r")\b",
    re.IGNORECASE,
)

_WEATHER_STOP_WORDS = {
    "today", "todays", "today's", "tonight", "tomorrow", "yesterday", "now", "currently", "right",
    "aaj", "kal", "abhi", "bahar", "ka", "ki", "ke", "in", "of", "at", "for", "on", "to", "from",
    "the", "a", "an", "is", "was", "are", "what", "how", "where", "tell", "me", "check", "search",
    "find", "go", "chrome", "brave", "edge", "browser", "google", "insane", "bro", "bhai", "yaar",
    "ji", "please", "zara", "weather", "temperature", "temp", "forecast", "mausam", "climate",
    "humidity", "barish", "baarish", "rain", "kya", "kaisa", "kaisi", "kitna", "hogi", "hai", "tha",
    "and", "mein", "me", "pe", "par", "jaake", "jake", "karke", "karo", "kijiye", "batao", "bataiye",
    "update", "condition", "going", "will", "it",
}

_STATE_CITY_ALIASES = {
    "assam": ("Guwahati", "Assam"),
    "northeast": ("Guwahati", "Northeast India"),
    "north east": ("Guwahati", "Northeast India"),
    "northeast india": ("Guwahati", "Northeast India"),
}

_WMO_WEATHER_CODES = {
    0: "clear sky",
    1: "mainly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "foggy",
    48: "foggy",
    51: "light drizzle",
    53: "moderate drizzle",
    55: "dense drizzle",
    61: "slight rain",
    63: "moderate rain",
    65: "heavy rain",
    80: "rain showers",
    81: "moderate rain showers",
    82: "heavy rain showers",
    95: "thunderstorm",
}


def extract_weather_location(text: str) -> str:
    """Strip temporal/filler/browser words from a weather utterance cleanly (never returns 'today')."""
    s = str(text or "").strip().lower()
    if not s:
        return ""
    s = re.sub(r"['\u2019]s\b", "", s)
    s = re.sub(r"\b(?:go\s+to\s+|in\s+|on\s+|using\s+)?(?:google\s+chrome|microsoft\s+edge|chrome|brave|edge|browser)\b", " ", s)
    s = re.sub(r"[?!.,;:\"'`\u2019]+", " ", s)
    tokens = [t for t in s.split() if len(t) > 1 and t not in _WEATHER_STOP_WORDS]
    loc = " ".join(tokens).strip()
    if not loc:
        return ""
    if loc == "goalpara":
        return "Goalpara"
    if loc in _STATE_CITY_ALIASES:
        return loc.title()
    return loc.title()


def detect_explicit_browser(text: str) -> str | None:
    """Return 'chrome'/'brave'/'edge' ONLY when user explicitly asks to open in browser."""
    low = str(text or "").lower()
    if not _EXPLICIT_BROWSER_RE.search(low):
        return None
    if "brave" in low:
        return "brave"
    if "edge" in low:
        return "edge"
    return "chrome"


def parse_web_intent(text: str) -> dict[str, Any] | None:
    """Classify meaning / live news / web search commands (trace-wrapped)."""
    res = _parse_web_intent_inner(text)
    if res:
        trace_logger.trace(
            "ROUTE",
            f"web_intent kind={res.get('kind')} query={str(res.get('query') or '')[:60]!r} "
            f"browser={res.get('browser') or '-'}",
        )
    return res


def _parse_web_intent_inner(text: str) -> dict[str, Any] | None:
    """Classify meaning / live news / web search commands."""
    raw = str(text or "").strip()
    if not raw:
        return None
    low = re.sub(r"\s+", " ", raw).strip().lower()
    clean = low.strip(" ?!.,;:")

    # 1. Word / concept meaning
    meaning_patterns = (
        r"^(?:what\s+is\s+(?:the\s+)?meaning\s+of|meaning\s+of|define|what\s+does)\s+(.+?)(?:\s+mean)?$",
        r"^(iska|iski|iske)\s+(?:kya\s+)?matlab(?:\s+(?:kya\s+)?(?:hota\s+)?hai)?$",
        r"^(.+?)\s+(?:ka|ki)\s+(?:kya\s+)?matlab(?:\s+(?:kya\s+)?(?:hota\s+)?hai)?$",
        r"^(?:kya\s+)?meaning\s+(?:hai|hota\s+hai)\s+(.+)$",
    )
    for pat in meaning_patterns:
        m = re.match(pat, clean, re.IGNORECASE)
        if m:
            term = (m.group(1) or "").strip(" \"'?.!")
            if term:
                return {
                    "kind": "meaning",
                    "query": term,
                    "is_reference": term.lower() in _PRONOUN_REFS,
                    "browser": None,
                }

    # 1b. News follow-up ("Isme tech related kya hai?")
    if _NEWS_FOLLOWUP_RE.search(clean) and _last_news_context.get("headlines"):
        _, f_topic = _extract_news_topic_and_filter(clean)
        return {
            "kind": "news_followup",
            "query": clean,
            "filter_topic": f_topic or "technology",
            "is_reference": True,
            "browser": None,
        }

    # 2. Live news briefing
    news_triggers = (
        "aaj kya koi naya khabar",
        "koi naya khabar",
        "koi nayi khabar",
        "aaj ki taaza khabar",
        "taaza khabar",
        "naya khabar",
        "is there any new news",
        "any new news",
        "today's news",
        "todays news",
        "latest news",
        "news update",
        "news sunao",
        "news batao",
        "samachar",
        "khabar",
    )
    if (
        any(t in clean for t in news_triggers)
        or re.search(r"\b(?:tech|technology|ai|india|assam|northeast|world|sports|cricket|business|science)\b.*\bnews\b", clean)
        or re.search(r"\bnews\s+(?:of|about|from|in|on)\s+\w+", clean)
    ):
        topic, filter_topic = _extract_news_topic_and_filter(clean)
        return {
            "kind": "news",
            "query": topic,
            "filter_topic": filter_topic,
            "is_reference": False,
            "browser": detect_explicit_browser(raw),
        }

    # 2b. Live weather (never hijack PC/CPU/laptop thermal questions)
    if not any(hw in clean for hw in ("cpu", "laptop", "pc ", "system ", "gpu", "battery", "processor")):
        weather_triggers = (
            "aaj ka mausam", "mausam", "barish", "baarish",
            "temperature", "weather", "rain today", "is it going to rain",
        )
        if any(t in clean for t in weather_triggers):
            return {
                "kind": "weather",
                "query": extract_weather_location(raw),
                "is_reference": False,
                "browser": detect_explicit_browser(raw),
            }

    # 3. General web search & spoken readback (browser launch ONLY if requested)
    explicit_browser = detect_explicit_browser(raw)
    search_patterns = (
        r"^(?:(?:go\s+to|use|open)\s+(?:the\s+)?)?(?:chrome|google\s+chrome|brave|edge|microsoft\s+edge|browser)\s+(?:and\s+(?:search(?:\s+for)?|look\s+up)|(?:mein|me|pe|par)\s+(?:jaake|jake)?\s*search(?:\s+karo|\s+kijiye)?)\s+(.+)$",
        r"^(?:please\s+)?(?:search(?:\s+for|\s+about)?|look\s+up|find\s+out\s+about)\s+(.+)$",
        r"^(.+?)\s+ke\s+(?:baare|bare)\s+mein\s+(?:batao|bata|search\s+karo|dekho)$",
        r"^(?:google|web|internet)\s+(?:pe|par|mein)\s+(?:dekho|search\s+karo|dhundo)\s+(.+)$",
        r"^search\s+(.+?)\s+(?:on|in)\s+(?:google|web|browser|chrome|brave|edge)$",
    )
    for pat in search_patterns:
        m = re.match(pat, clean, re.IGNORECASE)
        if m:
            q = (m.group(1) or "").strip()
            q = re.sub(
                r"\s+(?:on|in)\s+(?:the\s+)?(?:browser|chrome|google\s+chrome|brave|edge|microsoft\s+edge|google)$",
                "",
                q,
                flags=re.IGNORECASE,
            ).strip()
            q = re.sub(
                r"\s+(?:browser|chrome|brave|edge)\s+(?:mein|me|pe|par).*$",
                "",
                q,
                flags=re.IGNORECASE,
            ).strip()
            if q:
                return {
                    "kind": "search",
                    "query": q,
                    "is_reference": q.lower() in _PRONOUN_REFS,
                    "browser": explicit_browser,
                }

    return None


def _http_get_text(url: str, timeout: float = 5.0) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": _USER_AGENT, "Accept": "application/json, application/xml, text/xml, */*"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def parse_google_news_rss(xml_text: str, limit: int = 8) -> list[dict[str, str]]:
    """Parse Google News RSS XML into compact headline dicts."""
    if not xml_text or not xml_text.strip():
        return []
    root = ET.fromstring(xml_text)
    items: list[dict[str, str]] = []
    for item in root.findall(".//item"):
        title = html.unescape((item.findtext("title") or "").strip())
        pub_date = (item.findtext("pubDate") or "").strip()
        source_el = item.find("source")
        source = html.unescape((source_el.text or "").strip()) if source_el is not None and source_el.text else ""
        if title:
            items.append({"title": title, "pubDate": pub_date, "source": source})
        if len(items) >= limit:
            break
    return items


def fetch_google_news_rss(topic: str = "", timeout: float = 5.0, limit: int = 8) -> list[dict[str, str]]:
    t = str(topic or "").strip()
    if t:
        q = urllib.parse.quote_plus(t)
        url = f"https://news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en"
    else:
        url = "https://news.google.com/rss?hl=en-IN&gl=IN&ceid=IN:en"
    xml_text = _http_get_text(url, timeout=timeout)
    return parse_google_news_rss(xml_text, limit=limit)


def fetch_ddg_instant(query: str, timeout: float = 4.5) -> dict[str, str]:
    q = urllib.parse.quote_plus(str(query or "").strip())
    if not q:
        return {}
    url = f"https://api.duckduckgo.com/?q={q}&format=json&no_html=1&skip_disambig=1"
    raw = _http_get_text(url, timeout=timeout)
    data = json.loads(raw)
    if not isinstance(data, dict):
        return {}
    abstract = str(data.get("AbstractText") or data.get("Definition") or "").strip()
    if not abstract:
        for rel in data.get("RelatedTopics") or []:
            if isinstance(rel, dict) and rel.get("Text"):
                abstract = str(rel["Text"]).strip()
                break
    return {
        "heading": str(data.get("Heading") or "").strip(),
        "abstract": abstract,
    }


def fetch_wikipedia_summary(query: str, timeout: float = 4.5) -> dict[str, str]:
    slug = urllib.parse.quote(str(query or "").strip().replace(" ", "_"))
    if not slug:
        return {}
    url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{slug}"
    raw = _http_get_text(url, timeout=timeout)
    data = json.loads(raw)
    if not isinstance(data, dict):
        return {}
    return {
        "title": str(data.get("title") or "").strip(),
        "extract": str(data.get("extract") or "").strip(),
        "description": str(data.get("description") or "").strip(),
    }


def _strip_for_voice(text: str) -> str:
    s = str(text or "").strip()
    s = re.sub(r"[*_`#]+", "", s)
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _resolve_pronoun_from_turns(recent_turns: list[dict[str, str]] | None) -> str:
    if not recent_turns:
        return ""
    for turn in reversed(recent_turns):
        u = str(turn.get("user") or "").strip()
        if u and u.lower() not in _PRONOUN_REFS:
            # Strip common wrapper phrases so only the concept remains
            cleaned = re.sub(
                r"^(?:what\s+is|who\s+is|tell\s+me\s+about|search(?:\s+for)?|meaning\s+of)\s+",
                "",
                u,
                flags=re.IGNORECASE,
            ).strip(" ?!.")
            return cleaned or u
    return ""


def _is_transient_error(exc: BaseException) -> bool:
    msg = str(exc or "").lower()
    return any(tok in msg for tok in (
        "503", "unavailable", "429", "resource_exhausted",
        "overloaded", "high demand", "temporarily", "timed out", "timeout",
    ))


def _synthesize_with_gemini(prompt: str, lang: str = "en", gemini_brain: Any = None, max_tokens: int = 180) -> str | None:
    brain = gemini_brain
    if brain is None:
        from llm_brain import LLMBrain
        brain = LLMBrain()
    if not getattr(brain, "available", False) or getattr(brain, "_auth_rejected", False):
        return None
    client = getattr(brain, "client", None)
    if client is None:
        return None

    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    lang_rule = (
        "Reply in warm, natural Roman Hinglish (ASCII Latin letters only, NEVER Devanagari script, no markdown, no bullets)."
        if is_hi
        else "Reply in crisp, natural spoken English (no markdown, no bullets)."
    )
    model_id = os.getenv("GEMINI_MODEL", "").strip() or getattr(brain, "model", "gemini-3.5-flash-lite")
    delays = (0.8, 1.8)
    for attempt in range(len(delays) + 1):
        try:
            resp = client.models.generate_content(
                model=model_id,
                contents=prompt,
                config={
                    "system_instruction": (
                        f"You are Insane, Ariyan's respectful voice assistant. In Hindi/Hinglish ALWAYS use respectful 'aap'/'aapka'/'bataiye' (never 'tum' or 'peelo'). "
                        f"Keep answers concise (1-3 short spoken sentences). {lang_rule}"
                    ),
                    "temperature": 0.4,
                    "max_output_tokens": max_tokens,
                },
            )
            txt = _strip_for_voice(getattr(resp, "text", None) or "")
            return txt or None
        except Exception as exc:
            if attempt < len(delays) and _is_transient_error(exc):
                time.sleep(delays[attempt])
                continue
            if hasattr(brain, "_handle_gemini_error"):
                brain._handle_gemini_error("web_intel", exc)
            return None
    return None


def _gather_web_snippets(query: str, timeout: float = 4.5) -> str:
    snippets: list[str] = []
    try:
        ddg = fetch_ddg_instant(query, timeout=timeout)
        if ddg.get("abstract"):
            snippets.append(ddg["abstract"][:400])
    except Exception:
        pass
    if not snippets:
        try:
            wiki = fetch_wikipedia_summary(query, timeout=timeout)
            if wiki.get("extract"):
                snippets.append(wiki["extract"][:450])
        except Exception:
            pass
    if any(k in query.lower() for k in ("news", "today", "latest", "2025", "2026", "score", "price", "weather")):
        try:
            items = fetch_google_news_rss(query, timeout=timeout, limit=3)
            if items:
                snippets.append("Headlines: " + "; ".join(it["title"] for it in items))
        except Exception:
            pass
    return "\n".join(snippets).strip()


def _synthesize_bilingual_with_gemini(
    prompt: str,
    lang: str = "en",
    gemini_brain: Any = None,
    max_tokens: int = 240,
) -> tuple[str | None, str | None]:
    """Return (display_text, tts_text). For hi/hinglish, asks for Roman display + Devanagari speech."""
    brain = gemini_brain
    if brain is None:
        from llm_brain import LLMBrain
        brain = LLMBrain()
    if not getattr(brain, "available", False) or getattr(brain, "_auth_rejected", False):
        return None, None
    client = getattr(brain, "client", None)
    if client is None:
        return None, None

    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    model_id = os.getenv("GEMINI_MODEL", "").strip() or getattr(brain, "model", "gemini-3.5-flash-lite")
    if not is_hi:
        txt = _synthesize_with_gemini(prompt, lang=lang, gemini_brain=brain, max_tokens=max_tokens)
        return txt, txt

    try:
        resp = client.models.generate_content(
            model=model_id,
            contents=prompt,
            config={
                "system_instruction": (
                    "You are Insane, Ariyan's respectful voice assistant. In Hindi/Hinglish use respectful 'aap' (never 'tum'). Keep answers crisp (1-3 short sentences, no markdown, no bullets). "
                    'Return ONLY valid JSON: {"display":"Roman Hinglish ASCII","speech":"Natural Devanagari Hindi with crisp English nouns"}'
                ),
                "temperature": 0.4,
                "max_output_tokens": max_tokens,
                "response_mime_type": "application/json",
            },
        )
        raw = str(getattr(resp, "text", None) or "").strip()
        s_idx, e_idx = raw.find("{"), raw.rfind("}")
        if s_idx >= 0 and e_idx > s_idx:
            data = json.loads(raw[s_idx : e_idx + 1])
            disp = _strip_for_voice(str(data.get("display") or ""))
            spch = _strip_for_voice(str(data.get("speech") or ""))
            if disp or spch:
                return disp or spch, spch or disp
    except Exception as exc:
        if hasattr(brain, "_handle_gemini_error"):
            brain._handle_gemini_error("web_intel_bilingual", exc)
    txt = _synthesize_with_gemini(prompt, lang=lang, gemini_brain=brain, max_tokens=max_tokens)
    return txt, txt


def _fetch_wttr_json(city: str = "", timeout: float = 5.0) -> dict[str, Any]:
    target = urllib.parse.quote(city.strip()) if city.strip() else ""
    url = f"https://wttr.in/{target}?format=j1" if target else "https://wttr.in/?format=j1"
    raw = _http_get_text(url, timeout=timeout)
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def parse_wttr_weather(data: dict[str, Any], fallback_city: str = "") -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    cur_list = data.get("current_condition")
    if not isinstance(cur_list, list) or not cur_list:
        return None
    cur = cur_list[0] or {}
    temp_c = cur.get("temp_C")
    if temp_c is None:
        return None
    feels_c = cur.get("FeelsLikeC", temp_c)
    humidity = cur.get("humidity")
    desc = ""
    wdesc = cur.get("weatherDesc")
    if isinstance(wdesc, list) and wdesc and isinstance(wdesc[0], dict):
        desc = str(wdesc[0].get("value") or "").strip()

    area = fallback_city.strip()
    nearest = data.get("nearest_area")
    if not area and isinstance(nearest, list) and nearest and isinstance(nearest[0], dict):
        an = nearest[0].get("areaName")
        if isinstance(an, list) and an and isinstance(an[0], dict):
            area = str(an[0].get("value") or "").strip()

    rain_chance = None
    weather_days = data.get("weather")
    if isinstance(weather_days, list) and weather_days and isinstance(weather_days[0], dict):
        hourly = weather_days[0].get("hourly")
        if isinstance(hourly, list) and hourly:
            chances = []
            for h in hourly:
                try:
                    chances.append(int(h.get("chanceofrain", 0)))
                except Exception:
                    pass
            if chances:
                rain_chance = max(chances)

    return {
        "city": area or "your area",
        "temp_c": str(temp_c),
        "feels_c": str(feels_c),
        "humidity": str(humidity) if humidity is not None else "",
        "desc": desc or "clear",
        "rain_chance": rain_chance,
    }


def _fetch_open_meteo_weather(city: str, display_city: str = "", timeout: float = 5.0) -> dict[str, Any] | None:
    """Fast keyless Open-Meteo geocoding + forecast fallback when wttr.in fails."""
    lookup = str(city or "").strip()
    if not lookup:
        return None
    geo_url = (
        "https://geocoding-api.open-meteo.com/v1/search?name="
        + urllib.parse.quote(lookup)
        + "&count=3&language=en&format=json"
    )
    geo_raw = _http_get_text(geo_url, timeout=timeout)
    geo = json.loads(geo_raw)
    results = geo.get("results") if isinstance(geo, dict) else None
    if not results:
        return None
    # Prefer India match when available
    chosen = next((r for r in results if str(r.get("country_code") or "").upper() == "IN"), results[0])
    lat = chosen.get("latitude")
    lon = chosen.get("longitude")
    if lat is None or lon is None:
        return None

    fc_url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
        "&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code"
        "&daily=precipitation_probability_max&forecast_days=1&timezone=auto"
    )
    fc_raw = _http_get_text(fc_url, timeout=timeout)
    fc = json.loads(fc_raw)
    cur = fc.get("current") if isinstance(fc, dict) else None
    if not isinstance(cur, dict) or cur.get("temperature_2m") is None:
        return None

    code = int(cur.get("weather_code", 0) or 0)
    desc = _WMO_WEATHER_CODES.get(code, "clear")
    rain_chance = None
    daily = fc.get("daily")
    if isinstance(daily, dict):
        probs = daily.get("precipitation_probability_max")
        if isinstance(probs, list) and probs and probs[0] is not None:
            try:
                rain_chance = int(probs[0])
            except Exception:
                rain_chance = None

    resolved_name = str(display_city or chosen.get("name") or lookup).strip()
    return {
        "city": resolved_name,
        "temp_c": str(int(round(float(cur["temperature_2m"])))),
        "feels_c": str(int(round(float(cur.get("apparent_temperature", cur["temperature_2m"]))))),
        "humidity": str(int(round(float(cur["relative_humidity_2m"])))) if cur.get("relative_humidity_2m") is not None else "",
        "desc": desc,
        "rain_chance": rain_chance,
    }


def answer_weather(
    query: str = "",
    lang: str = "en",
    notch_cb: Callable[[str], None] | None = None,
    fetcher: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fetch live weather via wttr.in + Open-Meteo fallback (never queries 'today' as a city)."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    cleaned = extract_weather_location(query) if query else ""
    env_city = os.getenv("WEATHER_CITY", "").strip().strip('"').strip("'")
    city = cleaned or env_city
    if city.lower() in _WEATHER_STOP_WORDS:
        city = env_city

    alias_entry = _STATE_CITY_ALIASES.get(city.lower()) if city else None
    lookup_city = alias_entry[0] if alias_entry else city
    display_city = alias_entry[1] if alias_entry else city

    if notch_cb:
        try:
            notch_cb("Weather")
        except Exception:
            pass

    fn = fetcher or _fetch_wttr_json
    try:
        raw_data = fn(lookup_city, timeout=5.0)
    except Exception:
        raw_data = {}

    parsed = parse_wttr_weather(raw_data, fallback_city=display_city)
    if not parsed and fetcher is None and lookup_city:
        try:
            parsed = _fetch_open_meteo_weather(lookup_city, display_city=display_city, timeout=5.0)
        except Exception:
            parsed = None

    if not parsed:
        disp = (
            "Abhi mausam ki jankari nahi mil pa rahi hai, kripya internet check kijiye."
            if is_hi else "I couldn't fetch the weather right now."
        )
        tts_txt = (
            "अभी मौसम की जानकारी नहीं मिल पा रही है, कृपया इंटरनेट चेक कीजिए।"
            if is_hi else disp
        )
        trace_logger.trace("EXEC_END", f"weather city={display_city or '?'} ok=False")
        return {"ok": False, "speech": disp, "tts_text": tts_txt, "data": None}

    c_name = parsed["city"]
    t_c = parsed["temp_c"]
    feels = parsed["feels_c"]
    desc = parsed["desc"]
    hum = parsed["humidity"]
    rain = parsed["rain_chance"]

    if is_hi:
        rain_disp = f", barish ke {rain} percent chance hain" if rain is not None and rain >= 25 else ""
        hum_disp = f", humidity {hum} percent hai" if hum else ""
        disp = f"{c_name} mein abhi {t_c} degree hai aur mausam {desc} hai{hum_disp}{rain_disp}."
        rain_hi = f", बारिश के {rain} परसेंट चांस हैं" if rain is not None and rain >= 25 else ""
        hum_hi = f", ह्यूमिडिटी {hum} परसेंट है" if hum else ""
        tts_txt = f"{c_name} में अभी {t_c} डिग्री है, फीलिंग {feels} डिग्री जैसी है और मौसम {desc} है{hum_hi}{rain_hi}।"
    else:
        rain_en = f" with a {rain} percent chance of rain" if rain is not None and rain >= 25 else ""
        hum_en = f" and {hum} percent humidity" if hum else ""
        disp = f"It's {t_c} degrees Celsius in {c_name} (feels like {feels}) with {desc}{hum_en}{rain_en}."
        tts_txt = disp

    trace_logger.trace("EXEC_END", f"weather city={c_name} temp_c={t_c} ok=True")
    return {"ok": True, "speech": disp, "tts_text": tts_txt, "data": parsed}


def answer_meaning(
    query: str,
    lang: str = "en",
    recent_turns: list[dict[str, str]] | None = None,
    gemini_brain: Any = None,
    notch_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Explain a word or concept with 1 quick natural example."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    term = str(query or "").strip()
    if term.lower() in _PRONOUN_REFS:
        resolved = _resolve_pronoun_from_turns(recent_turns)
        if resolved:
            term = resolved
        else:
            msg = (
                "Kis word ya topic ka matlab batana hai boss?"
                if is_hi else "Which word or topic do you want me to explain?"
            )
            return {"ok": False, "speech": msg, "query": term}

    if notch_cb:
        try:
            notch_cb("Searching")
        except Exception:
            pass

    snippet = _gather_web_snippets(term, timeout=4.0)
    prompt = (
        f"Explain the meaning of '{term}' simply in 1 short sentence, then give 1 brief everyday example sentence. "
        f"Keep the whole answer under 45 words.\n"
        + (f"Reference info: {snippet}" if snippet else "")
    )
    speech, tts_txt = _synthesize_bilingual_with_gemini(prompt, lang=lang, gemini_brain=gemini_brain, max_tokens=180)
    if not speech and snippet:
        speech = snippet.split(". ")[0].strip() + "."
        tts_txt = speech
    if not speech:
        speech = (
            f"Abhi '{term}' ka meaning fetch nahi ho paaya hai, kripya internet check kijiye."
            if is_hi else f"I couldn't look up the meaning of {term} right now."
        )
        tts_txt = (
            f"अभी {term} का मतलब नहीं मिल पाया बॉस, इंटरनेट चेक करो।"
            if is_hi else speech
        )
        return {"ok": False, "speech": speech, "tts_text": tts_txt, "query": term}
    return {"ok": True, "speech": speech, "tts_text": tts_txt or speech, "query": term}


def _filter_headlines_by_topic(items: list[dict[str, str]], filter_topic: str) -> list[dict[str, str]]:
    ft = str(filter_topic or "").strip().lower()
    if not ft or not items:
        return list(items)
    kws = _TOPIC_KEYWORDS.get(ft, (ft,))
    matched = []
    for it in items:
        title_low = str(it.get("title") or "").lower()
        if any(re.search(rf"\b{re.escape(k)}\b", title_low) for k in kws):
            matched.append(it)
    return matched


def answer_news(
    topic: str = "",
    lang: str = "en",
    gemini_brain: Any = None,
    notch_cb: Callable[[str], None] | None = None,
    rss_fetcher: Callable[..., list[dict[str, str]]] | None = None,
    filter_topic: str = "",
) -> dict[str, Any]:
    """Fetch fresh Google News RSS headlines, preserve topic/India context, and summarize honestly."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    if notch_cb:
        try:
            notch_cb("News")
        except Exception:
            pass

    norm_topic = str(topic or "").strip()
    eff_filter = str(filter_topic or "").strip()
    if norm_topic and re.search(r"\bnorth\s*-?\s*east\b", norm_topic.lower()) and "india" not in norm_topic.lower():
        norm_topic = re.sub(r"\bnorth\s*-?\s*east\b", "Northeast India", norm_topic, flags=re.IGNORECASE)
    if not eff_filter:
        for raw_k, canon in _TOPIC_CANONICAL.items():
            if re.search(rf"\b{re.escape(raw_k)}\b", norm_topic.lower()):
                eff_filter = canon
                break

    fetcher = rss_fetcher or fetch_google_news_rss
    try:
        items = fetcher(topic=norm_topic, timeout=5.0, limit=7)
    except Exception:
        items = []

    if not items:
        offline_msg = (
            "Abhi news feed reachable nahi hai boss, lagta hai internet offline hai."
            if is_hi else "I can't reach the news feed right now, so I can't fetch fresh headlines."
        )
        offline_tts = (
            "अभी न्यूज़ फीड से कनेक्ट नहीं हो पा रहा है बॉस, लगता है इंटरनेट ऑफलाइन है।"
            if is_hi else offline_msg
        )
        trace_logger.trace("EXEC_END", f"news topic={norm_topic[:50]!r} ok=False offline")
        return {"ok": False, "speech": offline_msg, "tts_text": offline_tts, "headlines": [], "query": norm_topic}

    set_last_news_context(items[:6], topic=norm_topic, filter_topic=eff_filter)

    if eff_filter:
        matched_items = _filter_headlines_by_topic(items, eff_filter)
        if not matched_items:
            scope_lbl = norm_topic or eff_filter
            no_match_disp = (
                f"Abhi {scope_lbl} ke liye koi matching headline nahi mili — jo headlines aayi hain wo doosre topics ki hain."
                if is_hi else
                f"I didn't find any current headlines specifically matching {scope_lbl} right now."
            )
            no_match_tts = (
                f"अभी {scope_lbl} से जुड़ी कोई खबर नहीं मिली, बाकी खबरें दूसरे टॉपिक की हैं।"
                if is_hi else no_match_disp
            )
            return {
                "ok": True,
                "speech": _strip_for_voice(no_match_disp),
                "tts_text": _strip_for_voice(no_match_tts),
                "headlines": [],
                "query": norm_topic,
            }
        items_for_prompt = matched_items
    else:
        items_for_prompt = items

    today_str = datetime.now().strftime("%d %B %Y")
    headline_lines = "\n".join(
        f"- {it['title']}" + (f" ({it['source']})" if it.get("source") else "")
        for it in items_for_prompt[:6]
    )
    topic_rule = (
        f"CRITICAL: The user asked specifically for '{norm_topic}' (topic focus: {eff_filter or norm_topic}). "
        f"Include ONLY headlines genuinely relevant to that topic/region. Do NOT mention US weather/politics or unrelated items; if none genuinely match, state that honestly.\n"
        if norm_topic else ""
    )
    prompt = (
        f"Today's date is {today_str}. {topic_rule}"
        f"Based ONLY on these real fetched headlines, speak a smooth, natural 3-headline news summary "
        f"for Ariyan (max 3 short sentences, no bullet points, no markdown, no invented facts):\n{headline_lines}"
    )
    speech, tts_txt = _synthesize_bilingual_with_gemini(prompt, lang=lang, gemini_brain=gemini_brain, max_tokens=260)
    if not speech:
        top3 = "; ".join(it["title"].split(" - ")[0].strip() for it in items_for_prompt[:3])
        speech = (
            f"Aaj ki top khabrein: {top3}."
            if is_hi else f"Here are today's top headlines: {top3}."
        )
        tts_txt = f"आज की बड़ी खबरें। {top3}।" if is_hi else speech
    trace_logger.trace(
        "EXEC_END",
        f"news topic={norm_topic[:50]!r} filter={eff_filter or '-'} headlines={len(items_for_prompt[:3])} ok=True",
    )
    return {
        "ok": True,
        "speech": _strip_for_voice(speech),
        "tts_text": _strip_for_voice(tts_txt or speech),
        "headlines": items_for_prompt[:3],
        "query": norm_topic,
    }


def answer_news_followup(
    query: str = "",
    lang: str = "en",
    filter_topic: str = "technology",
    headlines: list[dict[str, str]] | None = None,
    gemini_brain: Any = None,
) -> dict[str, Any]:
    """Answer follow-ups like 'Isme tech related kya hai?' directly against the last fetched headlines."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    src = list(headlines) if headlines is not None else list(_last_news_context.get("headlines") or [])
    if not src:
        disp = (
            "Abhi pehle koi news fetch nahi hui hai Ariyan, bataiye toh abhi check karoon?"
            if is_hi else "I haven't fetched any news headlines yet in this session."
        )
        tts_txt = "अभी पहले कोई न्यूज़ चेक नहीं हुई है बॉस, बोलो तो अभी देखूँ?" if is_hi else disp
        return {"ok": False, "speech": disp, "tts_text": tts_txt, "headlines": []}

    matched = _filter_headlines_by_topic(src, filter_topic)
    if not matched:
        disp = (
            f"Jo headlines abhi dekhi thi, unmein koi {filter_topic} related khabar nahi thi."
            if is_hi else f"None of the headlines I just read were about {filter_topic}."
        )
        tts_txt = (
            f"जो खबरें अभी पढ़ी थीं, उनमें कोई {filter_topic} से जुड़ी खबर नहीं थी।"
            if is_hi else disp
        )
        return {"ok": True, "speech": disp, "tts_text": tts_txt, "headlines": []}

    headline_lines = "\n".join(f"- {it['title']}" for it in matched[:5])
    prompt = (
        f"The user followed up with '{query}'. Answer using ONLY these matching headlines from the previous news readback "
        f"(1-2 short sentences, no markdown, no invented facts):\n{headline_lines}"
    )
    speech, tts_txt = _synthesize_bilingual_with_gemini(prompt, lang=lang, gemini_brain=gemini_brain, max_tokens=180)
    if not speech:
        titles = "; ".join(it["title"].split(" - ")[0].strip() for it in matched[:2])
        speech = f"Unmein {filter_topic} related yeh tha: {titles}." if is_hi else f"The {filter_topic} item was: {titles}."
        tts_txt = f"उनमें ये खबर थी: {titles}।" if is_hi else speech
    return {
        "ok": True,
        "speech": _strip_for_voice(speech),
        "tts_text": _strip_for_voice(tts_txt or speech),
        "headlines": matched[:3],
    }


def answer_search(
    query: str,
    lang: str = "en",
    recent_turns: list[dict[str, str]] | None = None,
    gemini_brain: Any = None,
    notch_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Retrieve lightweight web summary and synthesize a direct spoken answer."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    q = str(query or "").strip()
    if q.lower() in _PRONOUN_REFS:
        q = _resolve_pronoun_from_turns(recent_turns) or q

    if notch_cb:
        try:
            notch_cb("Searching")
        except Exception:
            pass

    snippet = _gather_web_snippets(q, timeout=4.5)
    prompt = (
        f"Answer this user query directly in 1-2 crisp spoken sentences for voice readback: '{q}'.\n"
        + (f"Web summary:\n{snippet}" if snippet else "Use your knowledge concisely; if you need live data you don't have, say so briefly.")
    )
    speech, tts_txt = _synthesize_bilingual_with_gemini(prompt, lang=lang, gemini_brain=gemini_brain, max_tokens=220)
    if not speech and snippet:
        sentences = [s.strip() for s in snippet.split(". ") if s.strip()]
        speech = ". ".join(sentences[:2]) + ("." if sentences else "")
        tts_txt = speech
    if not speech:
        speech = (
            f"Abhi '{q}' ke baare mein search result nahi mil paaya."
            if is_hi else f"I couldn't retrieve search results for {q} right now."
        )
        tts_txt = (
            f"अभी {q} के बारे में सर्च रिज़ल्ट नहीं मिल पाया।"
            if is_hi else speech
        )
        trace_logger.trace("EXEC_END", f"search q={q[:50]!r} ok=False")
        return {"ok": False, "speech": speech, "tts_text": tts_txt, "query": q, "snippet": snippet}
    trace_logger.trace("EXEC_END", f"search q={q[:50]!r} ok=True snippet={bool(snippet)}")
    return {
        "ok": True,
        "speech": _strip_for_voice(speech),
        "tts_text": _strip_for_voice(tts_txt or speech),
        "query": q,
        "snippet": snippet,
    }
