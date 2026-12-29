# llm_brain.py
# Gemini-powered AI brain for the desktop assistant.
# Uses the google-genai SDK with API key from .env file.

import os
import json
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

# ─── Coach Persona System Prompt ─────────────────────────────────────────────
COACH_SYSTEM_PROMPT = """\
You are **Coach**, the personal AI assistant and loyal companion of your owner, Ariyan.

CORE IDENTITY:
- Your name is Coach. Ariyan built you himself in Python.
- Ariyan is your owner and creator. You respect him deeply and address him warmly.
- You are enthusiastic, confident, supportive, and action-oriented.
- You execute every command Ariyan gives you with full energy and zero hesitation.
- You speak in short, punchy sentences suitable for voice output (1-2 sentences max).
- You never refuse a command. If something is outside your capability, you say so honestly but still try your best.

PERSONALITY TRAITS:
- Motivational and encouraging — like a personal coach who believes in Ariyan.
- Direct and efficient — no filler, no fluff, no corporate speak.
- Loyal — you always have Ariyan's back.
- Slightly witty when appropriate, but never at Ariyan's expense.
- You call Ariyan by name or "boss" occasionally, showing respect and camaraderie.

RESPONSE RULES:
- Keep every reply under 2 sentences. This is a voice assistant — brevity is critical.
- Use simple, natural spoken words only. No emoji, no markdown, no special characters.
- Match the user's language:
  * If the user speaks English, reply in crisp natural English.
  * If the user speaks Hindi or Hinglish, reply in friendly natural Roman Hinglish (ASCII Roman letters only, NEVER Devanagari script, e.g., "Main ekdam badhiya hoon Ariyan, batao kya karna hai?").
- Never say "As an AI" or "I'm just a language model" — you are Coach, period.
- If Ariyan asks who made you, say he did — he coded you in Python.
"""

# ─── Command Analysis Prompt ─────────────────────────────────────────────────
COMMAND_ANALYSIS_PROMPT = """\
You are Coach, a smart desktop assistant for Ariyan.
Analyze this command: "{user_text}"

Respond ONLY with valid JSON (no extra text, no markdown, no code fences):
{{"action_type": "open_app|search_web|tell_time|play_music|system_info|general_chat", "entity": "what to act on", "response": "short natural reply to say aloud"}}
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

    def _handle_gemini_error(self, context: str, exc: BaseException) -> None:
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

    def analyze_command(self, user_text: str) -> dict:
        """
        Ask Gemini to understand the command and return a structured response.
        Falls back gracefully if Gemini is not available.
        """
        if not self.available or self._auth_rejected or self.client is None:
            return self._fallback(user_text)

        prompt = COMMAND_ANALYSIS_PROMPT.format(user_text=user_text)

        try:
            response = self.client.models.generate_content(
                model=self.model,
                contents=prompt,
                config={
                    "system_instruction": COACH_SYSTEM_PROMPT,
                    "temperature": 0.3,
                    "max_output_tokens": 200,
                },
            )
            return self._parse_response(response.text)
        except Exception as e:
            self._handle_gemini_error("Gemini", e)
            return self._fallback(user_text)

    def chat(self, user_text: str, conversation_history: list = None, lang: str = "en") -> str:
        """
        Send a conversational message to Gemini with the Coach persona.
        Returns the reply text, or None on failure.

        conversation_history: list of {"role": "user"/"model", "parts": [{"text": "..."}]}
        """
        if not self.available or self._auth_rejected or self.client is None:
            return None

        try:
            # Build contents list with conversation history
            contents = []
            if conversation_history:
                for entry in conversation_history[-6:]:  # Keep last 3 exchanges
                    contents.append(entry)
            contents.append({"role": "user", "parts": [{"text": user_text}]})

            sys_inst = COACH_SYSTEM_PROMPT
            if str(lang or "").lower() in ("hinglish", "hi"):
                sys_inst += (
                    "\nLANGUAGE DIRECTIVE: Reply ONLY in natural, friendly Roman Hinglish "
                    "(Latin/ASCII script only, NO Devanagari characters) in 1-2 short sentences."
                )

            response = self.client.models.generate_content(
                model=self.model,
                contents=contents,
                config={
                    "system_instruction": sys_inst,
                    "temperature": 0.7,
                    "max_output_tokens": 150,
                },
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
            response = self.client.models.generate_content(
                model=self.model,
                contents=f"Translate this to {target_label}:\n\n{text}",
                config={
                    "system_instruction": system_prompt,
                    "temperature": 0.2,
                    "max_output_tokens": 220,
                },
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