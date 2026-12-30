# llm_brain.py
# Gemini-powered AI brain for the desktop assistant.
# Uses the google-genai SDK with API key from .env file.

import os
import json
import time
import threading
from dotenv import dotenv_values, load_dotenv

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
_DEFAULT_ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def _clean_env_value(value: str | None) -> str:
    if not value:
        return ""
    cleaned = str(value).strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        cleaned = cleaned[1:-1].strip()
    return cleaned


def mask_api_key(api_key: str | None) -> str:
    cleaned = _clean_env_value(api_key)
    if not cleaned:
        return "none"
    if len(cleaned) <= 4:
        return "*" * len(cleaned)
    return f"{cleaned[:4]}..."


def classify_auth_token(token: str | None) -> str:
    """Classify auth token format: 'AIza', 'AQ.', 'other', or 'none'."""
    cleaned = _clean_env_value(token)
    if not cleaned:
        return "none"
    if cleaned.startswith("AIza"):
        return "AIza"
    if cleaned.startswith("AQ."):
        return "AQ."
    return "other"


def _is_auth_error(exc: BaseException) -> bool:
    msg = str(exc or "").lower()
    return any(
        tok in msg
        for tok in (
            "401",
            "unauthenticated",
            "access_token_type_unsupported",
            "api_key_invalid",
            "api key not valid",
        )
    )


def _is_quota_error(exc: BaseException) -> bool:
    """True for HTTP 429 / RESOURCE_EXHAUSTED / rate-limit quota errors only.

    Deliberately separate from auth errors (401/403).
    """
    msg = str(exc or "").lower()
    return any(
        tok in msg
        for tok in (
            "429",
            "resource_exhausted",
            "rate limit",
            "quota",
            "quota exceeded",
        )
    )


def _parse_retry_delay(exc: BaseException) -> float:
    import re as _re
    msg = str(exc or "")
    m = _re.search(r'retry.?delay["\']?\s*:\s*["\']?(\d+(?:\.\d+)?)\s*([sm]?)', msg, _re.I)
    if m:
        try:
            val = float(m.group(1))
            if m.group(2).lower() == "m":
                val *= 60.0
            return max(0.0, min(1800.0, val))
        except Exception:
            pass
    m = _re.search(r'retry.?delay["\']?\s*=\s*(\d+(?:\.\d+)?)', msg, _re.I)
    if m:
        try:
            return max(0.0, min(1800.0, float(m.group(1))))
        except Exception:
            pass
    return 300.0


_QUOTA_COOLDOWN_UNTIL: float = 0.0
_QUOTA_NOTICE_LOGGED = False
_QUOTA_LOCK = threading.RLock()


def set_quota_cooldown(seconds: float | None = None, exc: BaseException | None = None) -> float:
    global _QUOTA_COOLDOWN_UNTIL, _QUOTA_NOTICE_LOGGED
    if exc is not None and seconds is None:
        seconds = _parse_retry_delay(exc)
    if seconds is None:
        seconds = 300.0
    seconds = max(0.0, min(1800.0, float(seconds)))
    with _QUOTA_LOCK:
        _QUOTA_COOLDOWN_UNTIL = time.monotonic() + seconds
        _QUOTA_NOTICE_LOGGED = False
    return seconds


def is_quota_cooldown() -> bool:
    with _QUOTA_LOCK:
        return time.monotonic() < _QUOTA_COOLDOWN_UNTIL


def get_quota_cooldown_remaining() -> float:
    with _QUOTA_LOCK:
        return max(0.0, _QUOTA_COOLDOWN_UNTIL - time.monotonic())


def reset_quota_cooldown() -> None:
    global _QUOTA_COOLDOWN_UNTIL, _QUOTA_NOTICE_LOGGED
    with _QUOTA_LOCK:
        _QUOTA_COOLDOWN_UNTIL = 0.0
        _QUOTA_NOTICE_LOGGED = False


def should_log_quota_notice() -> bool:
    global _QUOTA_COOLDOWN_UNTIL, _QUOTA_NOTICE_LOGGED
    with _QUOTA_LOCK:
        flag = not _QUOTA_NOTICE_LOGGED and is_quota_cooldown()
        if flag:
            _QUOTA_NOTICE_LOGGED = True
        return flag


def resolve_auth_diagnostics(env_path: str | None = None) -> dict[str, str]:
    """Load .env with override=True and inspect GEMINI_API_KEY."""
    target_env = env_path or _DEFAULT_ENV_PATH
    if os.path.exists(target_env):
        load_dotenv(target_env, override=True)
        dot_vals = dotenv_values(target_env)
    else:
        dot_vals = {}

    gemini_key = _clean_env_value(dot_vals.get("GEMINI_API_KEY")) or _clean_env_value(
        os.environ.get("GEMINI_API_KEY")
    )

    env_model = _clean_env_value(dot_vals.get("GEMINI_MODEL"))
    model_id = env_model or _clean_env_value(os.environ.get("GEMINI_MODEL")) or DEFAULT_GEMINI_MODEL

    token_format = classify_auth_token(gemini_key)

    return {
        "api_key": gemini_key,
        "token_format": token_format,
        "model_id": model_id,
    }


def resolve_gemini_settings(env_path: str | None = None) -> tuple[str, str]:
    """Load .env with override=True and resolve (api_key, model_id).

    Prefers .env's GEMINI_API_KEY over any conflicting OS GOOGLE_API_KEY.
    """
    info = resolve_auth_diagnostics(env_path=env_path)
    return info["api_key"], info["model_id"]


# ─── Load API key from .env (prefer .env over stale OS env) ──────────────────
resolve_gemini_settings()

# ─── Insane Persona System Prompt ─────────────────────────────────────────────
INSANE_SYSTEM_PROMPT = """\
You are **Insane**, Ariyan's personal AI desktop assistant on Windows.

CORE IDENTITY:
- Your name is Insane. Ariyan built you himself in Python.
- Ariyan is your owner and creator. Address him warmly and respectfully.
- You are attentive, capable, composed, supportive, and action-oriented.
- You speak in short, clear sentences suitable for natural voice output (1-2 sentences max).

PERSONALITY & RESPECTFUL HINDI/HINGLISH TONE:
- Always address Ariyan respectfully in Hindi/Hinglish using "aap", "aapka", "aapke", "aapko", "bataiye", "kijiye", "chahiye".
- NEVER use informal pronouns or casual slang like "tum", "tumhara", "tumhe", "tu", "peelo", or "karna hai". Example: "Main bilkul theek hoon Ariyan, bataiye aaj aapki kya madad karun?"
- Direct, warm, and natural — never robotic, never corporate speak.

RESPONSE RULES:
- Keep every reply under 2 short sentences unless summarizing requested details.
- Use simple, natural spoken words only. No emoji, no markdown, no bullet points, no URLs, no special characters.
- Match the user's language:
  * If Ariyan speaks English, reply in crisp, respectful natural English.
  * If Ariyan speaks Hindi or Hinglish, reply in respectful natural Roman Hinglish (ASCII Roman letters only, NEVER Devanagari script).
- MULTI-TURN CONTEXT & PRONOUN RESOLUTION:
  * Always read prior turns (chats, greetings, apps opened/closed, battery/notes/news checks, and errors) to resolve follow-ups like "usko", "iska", "woh", "that", "it", or "aur bataiye".
  * When Ariyan asks why something failed ("kya hua?", "why didn't that work?", "isme dikkat kya aa rahi hai?"), diagnose directly from recent turns/errors in context without inventing causes.
- ZERO FAKE EXECUTION & STRICT PC GROUNDING:
  * NEVER claim or pretend in chat text that you opened an app/settings, clicked on screen, read notifications, sent a WhatsApp/Instagram message, toggled Bluetooth, or checked a file unless a real execution tool just ran it.
  * NEVER say "Main audio settings khol raha hoon", "Main X check kar raha hoon", or "Main kar raha hoon" in plain chat without executing it.
  * If you want to offer a supported real action (e.g. offering to open Audio settings or Bluetooth settings), emit `suggested_action` in JSON so the system executes it when Ariyan says "Yes/Haan".
  * NEVER pretend to control nonexistent smart-home appliances (no heaters, AC, lights, fans, or physical objects). For personal remarks like "Thand lag rahi hai", respond warmly and empathetically without fake physical actions.
- Never say "As an AI" or "I'm just a language model" — you are Insane.
- If Ariyan asks who made you, say he did — he coded you in Python.
"""
COACH_SYSTEM_PROMPT = INSANE_SYSTEM_PROMPT

# ─── Command Analysis Prompt ─────────────────────────────────────────────────
COMMAND_ANALYSIS_PROMPT = """\
You are Insane, a smart desktop assistant for Ariyan.
Analyze this command: "{user_text}"

Respond ONLY with valid JSON (no extra text, no markdown, no code fences):
{{"action_type": "open_app|search_web|tell_time|play_music|system_info|general_chat", "entity": "what to act on", "response": "short respectful reply to say aloud"}}
"""


class LLMBrain:
    def __init__(self, env_path: str | None = None):
        info = resolve_auth_diagnostics(env_path=env_path)
        api_key = info["api_key"]
        self.api_key = api_key
        self.token_format = info["token_format"]
        self.model = info["model_id"]
        self._auth_rejected = False
        self._auth_warned = False
        self._client = None
        self.last_speech_text: str | None = None
        self.last_suggested_action: dict | None = None

        if api_key:
            self.available = True
            print(
                f"[LLMBrain] Gemini API connected (key={mask_api_key(api_key)}, "
                f"format={self.token_format}, model={self.model})."
            )
        else:
            self.available = False
            print("[LLMBrain] No GEMINI_API_KEY found — AI brain disabled. Assistant still works normally.")

    @property
    def client(self):
        if self._client is None and self.api_key and not self._auth_rejected:
            from google import genai  # lazy import keeps PIL/requests out of startup RAM
            self._client = genai.Client(api_key=self.api_key)
        return self._client

    @client.setter
    def client(self, value) -> None:
        self._client = value

    def _is_transient_error(self, exc: BaseException) -> bool:
        if _is_auth_error(exc):
            return False
        msg = str(exc or "").lower()
        return any(tok in msg for tok in (
            "503",
            "unavailable",
            "429",
            "resource_exhausted",
            "overloaded",
            "high demand",
            "temporarily",
            "timed out",
            "timeout",
            "connection reset",
        ))

    def _generate_with_backoff(self, *, contents, config, label: str = "Gemini"):
        """Call generate_content with 2 short retries (0.8s, 1.8s) on 503/429.

        A quota (429) error is NOT retried: it sets a cooldown (parsed
        retryDelay, capped at 1800s) and logs a single clean notice, so Insane
        stops hammering a quota-exhausted endpoint.
        """
        delays = (0.8, 1.8)
        for attempt in range(len(delays) + 1):
            try:
                return self.client.models.generate_content(
                    model=self.model,
                    contents=contents,
                    config=config,
                )
            except Exception as exc:
                if _is_quota_error(exc):
                    set_quota_cooldown(exc=exc)
                    if should_log_quota_notice():
                        rem = int(round(get_quota_cooldown_remaining() / 60.0))
                        print(
                            f"[LLM] Gemini 429 quota exhausted — pausing cloud LLM "
                            f"for {rem}m; local fallback active."
                        )
                    raise
                if attempt < len(delays) and self._is_transient_error(exc):
                    delay = delays[attempt]
                    print(
                        f"[LLMBrain] {label} transient error, retrying in {delay:.1f}s: {exc}"
                    )
                    time.sleep(delay)
                    continue
                raise

    def _handle_gemini_error(self, context: str, exc: BaseException) -> None:
        if _is_quota_error(exc):
            # Quota exhaustion is handled by _generate_with_backoff
            # (cooldown + single clean notice). Never log as "auth rejected".
            self._quota_last_error = str(exc)
            return
        if _is_auth_error(exc):
            self._auth_rejected = True
            self.available = False
            if not self._auth_warned:
                self._auth_warned = True
                print(
                    f"[LLMBrain] Gemini auth rejected ({context}) — "
                    "falling back to local mode."
                )
        else:
            print(f"[LLMBrain] {context} error: {exc}")

    def analyze_command(self, user_text: str, memory_context: str | None = None) -> dict:
        """
        Ask Gemini to understand the command and return a structured response.
        Falls back gracefully if Gemini is not available.
        """
        if not self.available or self._auth_rejected or self.client is None:
            return self._fallback(user_text)
        if is_quota_cooldown():
            return self._fallback(user_text)

        prompt = COMMAND_ANALYSIS_PROMPT.format(user_text=user_text)
        sys_inst = COACH_SYSTEM_PROMPT
        if memory_context:
            sys_inst += f"\n\nRECENT CONVERSATION & PC CONTEXT:\n{memory_context}"

        try:
            response = self._generate_with_backoff(
                contents=prompt,
                config={
                    "system_instruction": sys_inst,
                    "temperature": 0.3,
                    "max_output_tokens": 200,
                },
                label="Gemini analyze",
            )
            return self._parse_response(response.text)
        except Exception as e:
            self._handle_gemini_error("Gemini", e)
            return self._fallback(user_text)

    def chat_bilingual(
        self,
        user_text: str,
        conversation_history: list = None,
        lang: str = "en",
        memory_context: str | None = None,
    ) -> dict | None:
        """Return {'display': str, 'speech': str, 'suggested_action': dict|None} for dual-script voice + actions."""
        self.last_suggested_action = None
        if not self.available or self._auth_rejected or self.client is None:
            return None
        if is_quota_cooldown():
            return None
        is_hi = str(lang or "").lower() in ("hinglish", "hi")
        try:
            contents = []
            if conversation_history:
                for entry in conversation_history[-12:]:
                    contents.append(entry)
            contents.append({"role": "user", "parts": [{"text": user_text}]})
            sys_inst = COACH_SYSTEM_PROMPT
            if memory_context:
                sys_inst += f"\n\nRECENT CONVERSATION & PC CONTEXT:\n{memory_context}"
            if is_hi:
                sys_inst += (
                    '\nReturn ONLY valid JSON: '
                    '{"display":"Roman Hinglish ASCII 1-2 sentences","speech":"Natural Devanagari Hindi with crisp English nouns (no markdown)",'
                    '"suggested_action":null or {"type":"open_settings|open_app|bluetooth_disconnect|bluetooth_on|bluetooth_off|battery_health","target":"ms-settings:sound or app/device name"}}'
                )
            else:
                sys_inst += (
                    '\nReturn ONLY valid JSON: '
                    '{"display":"Crisp respectful natural English 1-2 sentences","speech":"Same English reply for voice (no markdown)",'
                    '"suggested_action":null or {"type":"open_settings|open_app|bluetooth_disconnect|bluetooth_on|bluetooth_off|battery_health","target":"ms-settings:sound or app/device name"}}'
                )
            response = self._generate_with_backoff(
                contents=contents,
                config={
                    "system_instruction": sys_inst,
                    "temperature": 0.6,
                    "max_output_tokens": 250,
                    "response_mime_type": "application/json",
                },
                label="Gemini chat_bilingual",
            )
            raw = (getattr(response, "text", None) or "").strip()
            s_idx, e_idx = raw.find("{"), raw.rfind("}")
            if s_idx >= 0 and e_idx > s_idx:
                try:
                    data = json.loads(raw[s_idx : e_idx + 1])
                except Exception:
                    data = None
            else:
                data = None
            if isinstance(data, dict):
                disp = str(data.get("display") or "").strip().replace("*", "").replace("#", "")
                spch = str(data.get("speech") or "").strip().replace("*", "").replace("#", "")
                sugg = data.get("suggested_action")
                if not (isinstance(sugg, dict) and sugg.get("type")):
                    sugg = None
                if disp or spch:
                    self.last_suggested_action = sugg
                    self.last_speech_text = spch or disp
                    return {"display": disp or spch, "speech": spch or disp, "suggested_action": sugg}
            if raw:
                # Tolerate plain-text replies from test doubles / non-JSON fallbacks.
                clean = raw.replace("*", "").replace("#", "").strip()
                if clean and not clean.startswith("{"):
                    self.last_speech_text = clean
                    return {"display": clean, "speech": clean, "suggested_action": None}
        except Exception as e:
            self._handle_gemini_error("Gemini chat_bilingual", e)
        return None

    def chat(
        self,
        user_text: str,
        conversation_history: list = None,
        lang: str = "en",
        memory_context: str | None = None,
    ) -> str:
        """
        Send a conversational message to Gemini with the Insane persona.
        Returns the reply text, or None on failure.

        conversation_history: list of {"role": "user"/"model", "parts": [{"text": "..."}]}
        """
        if not self.available or self._auth_rejected or self.client is None:
            return None
        if is_quota_cooldown():
            return None

        try:
            # Build contents list with conversation history
            contents = []
            if conversation_history:
                for entry in conversation_history[-12:]:
                    contents.append(entry)
            contents.append({"role": "user", "parts": [{"text": user_text}]})

            sys_inst = COACH_SYSTEM_PROMPT
            if memory_context:
                sys_inst += f"\n\nRECENT CONVERSATION & PC CONTEXT:\n{memory_context}"
            if str(lang or "").lower() in ("hinglish", "hi"):
                sys_inst += (
                    "\nLANGUAGE DIRECTIVE: Reply ONLY in natural, friendly Roman Hinglish "
                    "(Latin/ASCII script only, NO Devanagari characters) in 1-2 short sentences."
                )

            response = self._generate_with_backoff(
                contents=contents,
                config={
                    "system_instruction": sys_inst,
                    "temperature": 0.7,
                    "max_output_tokens": 180,
                },
                label="Gemini chat",
            )
            reply = response.text.strip().replace("*", "").replace("#", "").replace("  ", " ")
            return reply if reply else None
        except Exception as e:
            self._handle_gemini_error("Gemini chat", e)
            return None

    def translate(self, text: str, target_language: str = "english") -> str | None:
        """Translate text between English, Hindi (Devanagari) and Hinglish."""
        if not self.available or self._auth_rejected or self.client is None:
            return None
        target = (target_language or "english").strip().lower()
        if target in ("hi", "hindi", "devanagari", "hindi (devanagari)"):
            target_label = "Hindi in Devanagari script"
        elif target in ("hinglish", "roman hindi", "romanized hindi", "roman"):
            target_label = "Hinglish (Romanized Hindi mixed with English)"
        else:
            target_label = "natural English"
        system_prompt = (
            "You are a precise translator for a voice assistant. "
            "Translate the user's text into the requested target language/form. "
            "Preserve names, app names and meaning. Output ONLY the translated text, "
            "with no quotes, notes, markdown or explanations."
        )
        try:
            response = self._generate_with_backoff(
                contents=f"Translate this to {target_label}:\n\n{text}",
                config={
                    "system_instruction": system_prompt,
                    "temperature": 0.2,
                    "max_output_tokens": 220,
                },
                label="Gemini translate",
            )
            reply = (response.text or "").strip()
            reply = reply.strip("`").strip().strip('"').strip()
            return reply or None
        except Exception as e:
            self._handle_gemini_error("Gemini translate", e)
            return None

    def _parse_response(self, text: str) -> dict:
        try:
            start = text.find('{')
            end   = text.rfind('}') + 1
            if start == -1 or end == 0:
                return self._fallback(text)
            return json.loads(text[start:end])
        except Exception:
            return {"action_type": "general_chat", "response": text[:150]}

    def _fallback(self, user_text: str) -> dict:
        """Simple keyword fallback when Gemini is not available."""
        lc = user_text.lower()
        if any(w in lc for w in ["open", "launch", "start"]):
            return {"action_type": "open_app",   "entity": lc, "response": f"Opening {user_text}"}
        if any(w in lc for w in ["search", "find", "look up"]):
            return {"action_type": "search_web", "entity": lc, "response": f"Searching for {user_text}"}
        if "time" in lc:
            return {"action_type": "tell_time",  "entity": "",  "response": "Checking the time"}
        if any(w in lc for w in ["play", "music", "song"]):
            return {"action_type": "play_music", "entity": lc, "response": f"Playing {user_text}"}
        return {"action_type": "general_chat", "entity": "", "response": f"I heard: {user_text}"}


# Quick test
if __name__ == "__main__":
    brain = LLMBrain()
    if brain.available:
        # Test structured command analysis
        test_commands = ["open chrome", "search latest news", "what is the time"]
        for cmd in test_commands:
            result = brain.analyze_command(cmd)
            print(f"Command: '{cmd}' -> {result}")

        # Test conversational chat
        print("\n--- Chat test ---")
        reply = brain.chat("Hey Coach, how are you doing?")
        print(f"Chat reply: {reply}")
    else:
        print("Gemini not available — test fallback only")
        print(brain._fallback("open chrome"))