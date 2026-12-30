"""Single source of truth for the INSANE Assistant application registry.

Both ai_assistant.py and actions.py consume this module so the rich registry
and the legacy APP_PATHS lookup can never drift apart.

Also owns the multilingual installed-app-first launcher:
  parse_open_command()   -> English / Hinglish / Devanagari open-trigger parser
  resolve_and_open_app() -> strict 3-tier resolver (native EXE -> Start Menu /
                            Store App -> mapped website fallback)
"""
from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import subprocess
import time
import webbrowser

APP_REGISTRY = {
    "chrome":         {"exe": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                       "web": "https://google.com", "process": "chrome.exe", "window": "Chrome"},
    "google chrome":  {"exe": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                       "web": "https://google.com", "process": "chrome.exe", "window": "Chrome"},
    "edge":           {"exe": r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                       "web": "https://bing.com", "process": "msedge.exe", "window": "Microsoft Edge"},
    "microsoft edge": {"exe": r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                       "web": "https://bing.com", "process": "msedge.exe", "window": "Microsoft Edge"},
    "spotify":        {"exe": r"C:\Users\ariya\AppData\Roaming\Spotify\Spotify.exe",
                       "web": "https://open.spotify.com", "process": "Spotify.exe", "window": "Spotify"},
    "whatsapp":       {"exe": r"C:\Users\ariya\AppData\Local\WhatsApp\WhatsApp.exe",
                       "web": "https://web.whatsapp.com", "process": "WhatsApp.exe", "window": "WhatsApp"},
    "discord":        {"exe": r'"C:\Users\ariya\AppData\Local\Discord\Update.exe" --processStart Discord.exe',
                       "web": "https://discord.com/app", "process": "Discord.exe", "window": "Discord"},
    "telegram":       {"exe": r"C:\Users\ariya\AppData\Roaming\Telegram Desktop\Telegram.exe",
                       "web": "https://web.telegram.org", "process": "Telegram.exe", "window": "Telegram"},
    "instagram":      {"pwa": r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge_proxy.exe" --profile-directory="Profile 1" --app-id=akpamiohjfcnimfljfndmaldlcfphjmp --app-url="https://www.instagram.com/?utm_source=pwa_homescreen&__pwa=1" --app-launch-source=4',
                       "web": "https://instagram.com", "process": "msedge_proxy.exe", "window": "Instagram"},
    "facebook":       {"pwa": r'"C:\Program Files\Google\Chrome\Application\chrome_proxy.exe" --profile-directory=Default --app-id=kippjfofjhjlffjecoapiogbkgbpmgej',
                       "web": "https://facebook.com", "process": "chrome.exe", "window": "Facebook"},
    "youtube":        {"pwa": r'"C:\Program Files\Google\Chrome\Application\chrome_proxy.exe" --profile-directory=Default --app-id=agimnkijcaahngcdmfeangaknmldooml',
                       "web": "https://youtube.com", "process": "chrome.exe", "window": "YouTube"},
    "vs code":        {"exe": r"C:\Users\ariya\Downloads\Microsoft VS Code\Code.exe",
                       "process": "Code.exe", "window": "Visual Studio Code"},
    "visual studio code": {"exe": r"C:\Users\ariya\Downloads\Microsoft VS Code\Code.exe",
                           "process": "Code.exe", "window": "Visual Studio Code"},
    "postman":        {"exe": r"C:\Users\ariya\AppData\Local\Postman\Postman.exe",
                       "process": "Postman.exe", "window": "Postman"},
    "github desktop": {"exe": r"C:\Users\ariya\AppData\Local\GitHubDesktop\GitHubDesktop.exe",
                       "process": "GitHubDesktop.exe", "window": "GitHub Desktop"},
    "canva":          {"exe": r"C:\Users\ariya\AppData\Local\Programs\Canva\Canva.exe",
                       "web": "https://canva.com", "process": "Canva.exe", "window": "Canva"},
    "capcut":         {"exe": r"C:\Users\ariya\AppData\Local\CapCut\Apps\CapCut.exe",
                       "web": "https://capcut.com", "process": "CapCut.exe", "window": "CapCut"},
    "perplexity":     {"exe": r"C:\Users\ariya\AppData\Local\Programs\Perplexity\Perplexity.exe",
                       "web": "https://perplexity.ai", "process": "Perplexity.exe", "window": "Perplexity"},
    "bluestacks":     {"exe": r'"C:\Program Files\BlueStacks_nxt\HD-Player.exe" --instance Pie64',
                       "process": "HD-Player.exe", "window": "BlueStacks"},
    "steam":          {"exe": r'"C:\Program Files (x86)\Steam\Steam.exe"',
                       "process": "steam.exe", "window": "Steam"},
    "genshin impact": {"exe": r'"C:\Program Files\HoYoPlay\launcher.exe" --game=hk4e_global',
                       "process": "GenshinImpact.exe", "window": "Genshin Impact"},
    "pubg":           {"web": "steam://rungameid/578080", "process": "TslGame.exe", "window": "PUBG"},
    "pubg pc":        {"web": "steam://rungameid/578080", "process": "TslGame.exe", "window": "PUBG"},
    "cs2":            {"web": "steam://rungameid/730", "process": "cs2.exe", "window": "Counter-Strike 2"},
    "counter strike 2": {"web": "steam://rungameid/730", "process": "cs2.exe", "window": "Counter-Strike 2"},
    "counter strike": {"web": "steam://rungameid/730", "process": "cs2.exe", "window": "Counter-Strike 2"},
    "calculator":     {"cmd": "calc", "window": "Calculator"},
    "notepad":        {"cmd": "notepad", "window": "Notepad"},
    "paint":          {"cmd": "mspaint", "window": "Paint"},
    "file explorer":  {"cmd": "explorer", "window": "File Explorer"},
    "explorer":       {"cmd": "explorer", "window": "File Explorer"},
    "settings":       {"cmd": "ms-settings:", "window": "Settings"},
    "cmd":            {"cmd": "cmd", "window": "Command Prompt"},
    "terminal":       {"cmd": "wt", "window": "Windows Terminal"},
    "word":           {"exe": r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
                       "web": "https://www.office.com/launch/word", "process": "WINWORD.EXE", "window": "Word"},
    "ms word":        {"exe": r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
                       "web": "https://www.office.com/launch/word", "process": "WINWORD.EXE", "window": "Word"},
    "microsoft word": {"exe": r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
                       "web": "https://www.office.com/launch/word", "process": "WINWORD.EXE", "window": "Word"},
    "excel":          {"exe": r"C:\Program Files\Microsoft Office\root\Office16\EXCEL.EXE",
                       "web": "https://www.office.com/launch/excel", "process": "EXCEL.EXE", "window": "Excel"},
    "ms excel":       {"exe": r"C:\Program Files\Microsoft Office\root\Office16\EXCEL.EXE",
                       "web": "https://www.office.com/launch/excel", "process": "EXCEL.EXE", "window": "Excel"},
    "powerpoint":     {"exe": r"C:\Program Files\Microsoft Office\root\Office16\POWERPNT.EXE",
                       "web": "https://www.office.com/launch/powerpoint", "process": "POWERPNT.EXE", "window": "PowerPoint"},
    "ms powerpoint":  {"exe": r"C:\Program Files\Microsoft Office\root\Office16\POWERPNT.EXE",
                       "web": "https://www.office.com/launch/powerpoint", "process": "POWERPNT.EXE", "window": "PowerPoint"},
    "ppt":            {"exe": r"C:\Program Files\Microsoft Office\root\Office16\POWERPNT.EXE",
                       "web": "https://www.office.com/launch/powerpoint", "process": "POWERPNT.EXE", "window": "PowerPoint"},
    "onenote":        {"cmd": "onenote", "web": "https://www.onenote.com", "process": "ONENOTE.EXE", "window": "OneNote"},
    "ms onenote":     {"cmd": "onenote", "web": "https://www.onenote.com", "process": "ONENOTE.EXE", "window": "OneNote"},
    "brave":          {"exe": r"C:\Users\ariya\AppData\Local\BraveSoftware\Brave-Browser\Application\brave.exe",
                       "web": "https://brave.com", "process": "brave.exe", "window": "Brave"},
    "brave browser":  {"exe": r"C:\Users\ariya\AppData\Local\BraveSoftware\Brave-Browser\Application\brave.exe",
                       "web": "https://brave.com", "process": "brave.exe", "window": "Brave"},
    "firefox":        {"exe": r"C:\Program Files\Mozilla Firefox\firefox.exe",
                       "web": "https://firefox.com", "process": "firefox.exe", "window": "Firefox"},
    "mozilla":        {"exe": r"C:\Program Files\Mozilla Firefox\firefox.exe",
                       "web": "https://firefox.com", "process": "firefox.exe", "window": "Firefox"},
    "opera":          {"exe": r"C:\Users\ariya\AppData\Local\Programs\Opera\launcher.exe",
                       "web": "https://opera.com", "process": "opera.exe", "window": "Opera"},
    "vlc":            {"exe": r"C:\Program Files\VideoLAN\VLC\vlc.exe", "process": "vlc.exe", "window": "VLC"},
    "media player":   {"cmd": "wmplayer", "process": "wmplayer.exe", "window": "Windows Media Player"},
    "photos":         {"cmd": "ms-photos:", "process": "Microsoft.Photos.exe", "window": "Photos"},
    "camera":         {"cmd": "microsoft.windows.camera:", "window": "Camera"},
    "xbox":           {"cmd": "xbox:", "process": "XboxApp.exe", "window": "Xbox"},
    "game bar":       {"cmd": "ms-gamebar:", "window": "Game Bar"},
    "task manager":   {"cmd": "taskmgr", "process": "Taskmgr.exe", "window": "Task Manager"},
    "device manager": {"cmd": "devmgmt.msc", "window": "Device Manager"},
    "disk management": {"cmd": "diskmgmt.msc", "window": "Disk Management"},
    "registry":       {"cmd": "regedit", "process": "regedit.exe", "window": "Registry Editor"},
    "control panel":  {"cmd": "control", "window": "Control Panel"},
    "event viewer":   {"cmd": "eventvwr", "window": "Event Viewer"},
    "resource monitor": {"cmd": "resmon", "window": "Resource Monitor"},
    "performance monitor": {"cmd": "perfmon", "window": "Performance Monitor"},
    "snipping tool":  {"cmd": "snippingtool", "window": "Snipping Tool"},
    "magnifier":      {"cmd": "magnify", "window": "Magnifier"},
    "character map":  {"cmd": "charmap", "window": "Character Map"},
    "wordpad":        {"cmd": "wordpad", "process": "wordpad.exe", "window": "WordPad"},
    "sticky notes":   {"cmd": "stikynot", "process": "stikynot.exe", "window": "Sticky Notes"},
    "zoom":           {"exe": r"C:\Users\ariya\AppData\Roaming\Zoom\bin\Zoom.exe",
                       "web": "https://zoom.us", "process": "Zoom.exe", "window": "Zoom"},
    "teams":          {"exe": r"C:\Users\ariya\AppData\Local\Microsoft\Teams\current\Teams.exe",
                       "web": "https://teams.microsoft.com", "process": "Teams.exe", "window": "Microsoft Teams"},
    "microsoft teams": {"exe": r"C:\Users\ariya\AppData\Local\Microsoft\Teams\current\Teams.exe",
                        "web": "https://teams.microsoft.com", "process": "Teams.exe", "window": "Microsoft Teams"},
    "skype":          {"web": "https://web.skype.com", "process": "Skype.exe", "window": "Skype"},
    "android studio": {"exe": r"C:\Program Files\Android\Android Studio\bin\studio64.exe",
                       "process": "studio64.exe", "window": "Android Studio"},
    "pycharm":        {"web": "https://www.jetbrains.com/pycharm/", "process": "pycharm64.exe", "window": "PyCharm"},
    "jupyter":        {"web": "http://localhost:8888", "window": "Jupyter"},
    "powershell":     {"cmd": "powershell", "process": "powershell.exe", "window": "PowerShell"},
    # Legacy entries preserved from actions.APP_PATHS
    "obs":            {"exe": "", "window": "OBS"},
    "movies & tv":    {"exe": "", "window": "Movies & TV"},
    "roblox":         {"exe": r'"C:\Program Files\BlueStacks_nxt\HD-Player.exe" --instance Pie64 --cmd launchApp --package "com.roblox.client" --source desktop_shortcut',
                       "process": "HD-Player.exe", "window": "Roblox"},
    "minecraft":      {"exe": "", "window": "Minecraft"},
    "proton vpn":     {"exe": r'"C:\Program Files\Proton\VPN\ProtonVPN.Launcher.exe"', "window": "Proton VPN"},
    "coc":            {"exe": "", "window": "Clash of Clans"},
    "battery health checker": {"exe": r"D:\INSANE-APPS\INSANE-BTY-CHECKER\desktop-app\dist\BatteryHealthChecker-Updated.exe",
                               "process": "BatteryHealthChecker-Updated.exe", "window": "Battery Health Checker"},
    "insane notes":   {"exe": r"D:\INSANE-APPS\INSANE-NOTES\INSANE-NOTES.exe",
                       "process": "INSANE-NOTES.exe", "window": "INSANE-NOTES"},
}

PROTECTED = {"cmd.exe", "powershell.exe", "python.exe", "pythonw.exe", "py.exe", "code.exe"}

# Legacy flat mapping kept for callers/tests that expect actions.APP_PATHS.
APP_PATHS = {
    name: (entry.get("exe") or entry.get("pwa") or entry.get("cmd") or "")
    for name, entry in APP_REGISTRY.items()
}

# ============================================================================
# MULTILINGUAL OPEN-APP PARSER (English + Romanized Hinglish + Devanagari)
# ============================================================================

APP_ALIASES = {
    "chrome": ["chrome", "google chrome", "google-chrome", "chrome browser"],
    "brave": ["brave", "brave browser", "brave-browser"],
    "whatsapp": ["whatsapp", "whats app", "whatsapp messenger", "whats",
                 "व्हाट्सएप", "व्हाट्सऐप", "वाट्सएप", "वॉट्सऐप"],
    "instagram": ["instagram", "insta", "इंस्टाग्राम", "इन्स्टाग्राम", "इंस्टा"],
    "vs code": ["vscode", "vs code", "vs-code", "visual studio code", "code"],
    "spotify": ["spotify", "स्पॉटिफाई", "स्पॉटिफाय"],
    "discord": ["discord", "डिस्कॉर्ड"],
    "youtube": ["youtube", "you tube", "यूट्यूब", "यूट्युब"],
    "telegram": ["telegram", "टेलीग्राम"],
    "edge": ["edge", "microsoft edge", "ms edge", "msedge"],
    "notepad": ["notepad", "note pad", "नोटपैड"],
    "calculator": ["calculator", "calc", "कैलकुलेटर"],
    "settings": ["settings", "setting", "windows settings", "सेटिंग्स"],
    "file explorer": ["file explorer", "explorer", "files", "my files", "फाइल एक्सप्लोरर"],
    "terminal": ["terminal", "windows terminal", "wt", "टर्मिनल"],
    "battery health checker": ["battery health checker", "battery checker", "bty checker"],
    "insane notes": ["insane notes", "insane note"],
}

DISPLAY_NAMES = {
    "chrome": "Chrome",
    "brave": "Brave",
    "whatsapp": "WhatsApp",
    "instagram": "Instagram",
    "vs code": "VS Code",
    "spotify": "Spotify",
    "discord": "Discord",
    "youtube": "YouTube",
    "telegram": "Telegram",
    "edge": "Microsoft Edge",
    "notepad": "Notepad",
    "calculator": "Calculator",
    "settings": "Settings",
    "file explorer": "File Explorer",
    "terminal": "Terminal",
}

_FILLER_WORDS = {
    "please", "bro", "insane", "zara", "mera", "mere", "liye", "app", "application",
    "hey", "for", "me", "right", "now", "window", "mujhe", "kardo",
}

_TARGET_FILLER_PHRASES = (
    "for me", "mere liye", "right now", "please", "window", "app", "application",
    "quickly", "asap", "bro", "bhai", "zara", "mera", "now",
)


def clean_app_target(text: str) -> str:
    """Strip command filler/trailing phrases from an app target.

    Examples: "instagram for me?" -> "instagram";
              "instagram window" -> "instagram";
              "chrome please right now" -> "chrome".
    """
    t = _clean_spaces(text)
    t = re.sub(r"[.,!?;:\"'()\[\]{}]+", " ", t)
    t = _clean_spaces(t)
    changed = True
    while changed and t:
        changed = False
        for phrase in _TARGET_FILLER_PHRASES:
            if t == phrase:
                t = ""
                changed = True
                break
            if t.startswith(phrase + " "):
                t = t[len(phrase) + 1:].strip()
                changed = True
                break
            if t.endswith(" " + phrase):
                t = t[:-(len(phrase) + 1)].strip()
                changed = True
                break
        if changed:
            continue
        words = t.split()
        while words and words[-1] in ("window", "app", "application", "please",
                                      "now", "right", "for", "me", "the", "a", "an"):
            words.pop()
            changed = True
        while words and words[0] in ("the", "a", "an", "please"):
            words.pop(0)
            changed = True
        t = " ".join(words).strip()
    if not t:
        return ""
    cleaned = _strip_filler_tokens(t)
    return cleaned.strip(" .,!?;:")

_PREFIX_TRIGGERS = (
    "chalu karo", "chalu kar do", "start karo", "open karo", "open kar do",
    "khol do", "kholo", "chalao", "on kar do", "on karo",
    "launch", "start", "open", "run",
    "खोल दो", "खोलो", "चालू करो", "चलाओ",
)

_SUFFIX_TRIGGERS = (
    "open karo", "open kar do", "open karna", "chalu karo", "chalu kar do",
    "chalu karna", "chala do", "start karo", "launch karo", "run karo",
    "on kar do", "on karo", "on karna", "khol do", "kholna", "kholo", "khol",
    "chalao", "open", "launch", "start", "run",
    "खोल दो", "खोलो", "चालू करो", "चालू कर दो", "चलाओ", "खोल",
)

# Verbs that are followed by non-app objects (timers/media handled elsewhere).
_NON_APP_TARGETS = {
    "timer", "a timer", "the timer", "countdown", "typing", "type mode",
    "listening", "recording", "wake word", "music", "song", "playback",
}

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_START_MENU_INDEX: list[dict] | None = None
_START_APPS_INDEX: list[dict] | None = None
_START_APPS_CACHE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "start_apps_cache.json"
)
_START_APPS_TTL_SECONDS = 6 * 3600


def _norm(text: str) -> str:
    """Normalize a name for exact/substring/fuzzy comparison (Unicode safe)."""
    return re.sub(r"[^\w\u0900-\u097F]+", "", (text or "").lower())


def _clean_spaces(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _strip_filler_tokens(text: str) -> str:
    base = re.sub(r"[.,!?;:\"'()\[\]{}]+", " ", (text or "").lower())
    tokens = [w for w in base.split() if w not in _FILLER_WORDS]
    return " ".join(tokens).strip()


_ALIAS_TO_CANONICAL = {}
for _canonical, _aliases in APP_ALIASES.items():
    for _alias in list(_aliases) + [_canonical]:
        _key = _norm(_alias)
        if _key:
            _ALIAS_TO_CANONICAL[_key] = _canonical


def canonicalize_app_name(name: str) -> str:
    """Map any alias (English/Hinglish/Devanagari) to its canonical app key."""
    raw = _clean_spaces(name)
    cleaned = _strip_filler_tokens(raw)
    for candidate in (raw, cleaned):
        key = _norm(candidate)
        if key and key in _ALIAS_TO_CANONICAL:
            return _ALIAS_TO_CANONICAL[key]
    if cleaned in APP_REGISTRY:
        return cleaned
    if raw in APP_REGISTRY:
        return raw
    return cleaned or raw


def get_display_name(canonical: str) -> str:
    if canonical in DISPLAY_NAMES:
        return DISPLAY_NAMES[canonical]
    if canonical in APP_REGISTRY:
        return " ".join(w.capitalize() for w in canonical.split())
    return " ".join(w.capitalize() for w in (canonical or "").split())


def parse_open_command(text: str) -> dict | None:
    """Parse English/Hinglish/Devanagari app-open phrases.

    Returns {"app", "canonical", "trigger", "position", "raw"} or None when
    the text is not an app-open command.
    """
    if not text:
        return None
    raw = str(text).strip()
    # Never treat negated ("don't open chrome") or meta ("matlab open kya hota hai")
    # utterances as app-open commands.
    low_raw = raw.lower()
    if re.search(
        r"(?:^|\b)(?:don'?t|dont|do\s+not|never|mat|nahi|nhi|not)\s+(?:\w+\s+){0,3}"
        r"(?:open|launch|start|run|kholo|khol|kholdo|on|band|close)\b",
        low_raw,
    ) or re.search(
        r"\b(?:matlab|meaning|what\s+does|kya\s+hota|kya\s+hai)\b.*\b(?:open|close|band|kholo|khol)\b",
        low_raw,
    ) or re.search(
        r"\b(?:open|close|launch|band|kholo|khol)\b.{0,32}\b(?:kya\s+hota|kya\s+hai|matlab|meaning|means)\b",
        low_raw,
    ) or re.search(
        r"\b(?:what|why|how|kya|kyun|kyu)\b.{0,32}\b(?:open|close|band|kholo|khol)\b.{0,24}\b(?:mean|meaning|matlab|hota|hoti|hua)\b",
        low_raw,
    ):
        return None
    # Keep Devanagari word chars; strip punctuation and filler words globally.
    clean = _strip_filler_tokens(raw)
    if not clean:
        return None

    target = None
    trigger = None
    position = None

    for trig in _PREFIX_TRIGGERS:
        if clean == trig:
            return None
        if clean.startswith(trig + " "):
            target = clean[len(trig) + 1:].strip()
            trigger, position = trig, "prefix"
            break

    if target is None:
        for trig in _SUFFIX_TRIGGERS:
            if clean == trig:
                return None
            if clean.endswith(" " + trig):
                target = clean[:-(len(trig) + 1)].strip()
                trigger, position = trig, "suffix"
                break

    if not target:
        return None
    # Remove any residual filler tokens adjacent to the target.
    target = clean_app_target(target)
    if not target:
        return None
    if target in _NON_APP_TARGETS:
        return None
    if trigger in ("start", "run", "launch") and (
        "timer" in target.split() or "countdown" in target.split()
    ):
        return None

    canonical = canonicalize_app_name(target)
    return {
        "app": target,
        "canonical": canonical,
        "trigger": trigger,
        "position": position,
        "raw": raw,
    }


# ============================================================================
# STRICT 3-TIER INSTALLED-APP-FIRST RESOLVER
# ============================================================================

def _app_match_keys(canonical: str) -> list[str]:
    keys = [canonical]
    keys.extend(APP_ALIASES.get(canonical, []))
    if canonical in DISPLAY_NAMES:
        keys.append(DISPLAY_NAMES[canonical])
    # Preserve order while deduplicating.
    out, seen = [], set()
    for k in keys:
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def _split_command_target(command: str):
    """Return (exe_path, args_str) if command's executable exists on disk."""
    if not command or not str(command).strip():
        return None
    s = str(command).strip()
    # 1. Pure path (possibly quoted) with no arguments.
    pure = s.strip('"')
    if os.path.isfile(pure):
        return pure, ""
    # 2. Quoted executable + arguments.
    if s.startswith('"'):
        end = s.find('"', 1)
        if end != -1:
            exe = s[1:end]
            args = s[end + 1:].strip()
            exe = os.path.expandvars(exe)
            if os.path.isfile(exe):
                return exe, args
    # 3. Unquoted executable path (may contain spaces) + trailing arguments.
    low = s.lower()
    idx = low.find(".exe")
    if idx != -1:
        exe = s[:idx + 4].strip().strip('"')
        args = s[idx + 4:].strip()
        exe = os.path.expandvars(exe)
        if os.path.isfile(exe):
            return exe, args
    return None


def _registry_app_paths_lookup(canonical: str):
    """Tier 1: HKLM + HKCU Software\\...\\App Paths."""
    if os.name != "nt":
        return None
    try:
        import winreg
    except Exception:
        return None

    candidate_keys = set()
    for alias in _app_match_keys(canonical):
        n = _norm(alias)
        if n:
            candidate_keys.add(n)
    if not candidate_keys:
        return None

    subkey = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            key = winreg.OpenKey(root, subkey)
        except OSError:
            continue
        try:
            try:
                count = winreg.QueryInfoKey(key)[0]
            except OSError:
                count = 0
            for i in range(count):
                try:
                    name = winreg.EnumKey(key, i)
                    stem = name[:-4] if name.lower().endswith(".exe") else name
                    if _norm(stem) not in candidate_keys:
                        continue
                    with winreg.OpenKey(key, name) as sk:
                        val, _ = winreg.QueryValueEx(sk, "")
                except OSError:
                    continue
                if not val:
                    continue
                found = _split_command_target(str(val))
                if found:
                    return {"exe": found[0], "args": found[1], "source": "registry_app_paths"}
        finally:
            try:
                key.Close()
            except Exception:
                pass
    return None


def _tier1_resolve(canonical: str) -> dict | None:
    """Tier 1: registry EXE path (only if exists), shutil.which, App Paths."""
    entry = APP_REGISTRY.get(canonical) or {}
    for field in ("exe", "pwa"):
        cmd = entry.get(field)
        if not cmd:
            continue
        found = _split_command_target(cmd)
        if found:
            return {"kind": "exe", "exe": found[0], "args": found[1],
                    "source": f"app_registry:{field}"}

    # Windows protocol / system commands from the registry (ms-settings:, etc.).
    cmd_entry = str(entry.get("cmd") or "").strip()
    if cmd_entry:
        if cmd_entry.endswith(":") or cmd_entry.startswith(("ms-", "shell:")):
            return {"kind": "protocol", "exe": cmd_entry, "args": "",
                    "source": "app_registry:cmd"}
        found = _split_command_target(cmd_entry)
        if found:
            return {"kind": "exe", "exe": found[0], "args": found[1],
                    "source": "app_registry:cmd"}
        resolved = shutil.which(cmd_entry)
        if resolved and os.path.isfile(resolved):
            return {"kind": "exe", "exe": resolved, "args": "",
                    "source": "app_registry:cmd+which"}

    # shutil.which() for CLI/native apps.
    which_candidates = []
    for alias in _app_match_keys(canonical):
        which_candidates.append(alias)
        if " " in alias:
            which_candidates.append(alias.replace(" ", ""))
    seen = set()
    for cand in which_candidates:
        cand = cand.strip()
        if not cand or cand in seen:
            continue
        seen.add(cand)
        found = shutil.which(cand)
        if found and os.path.isfile(found):
            return {"kind": "exe", "exe": found, "args": "", "source": "shutil.which"}

    reg = _registry_app_paths_lookup(canonical)
    if reg:
        return {"kind": "exe", "exe": reg["exe"], "args": reg["args"],
                "source": reg["source"]}
    return None


def _start_menu_index() -> list[dict]:
    global _START_MENU_INDEX
    if _START_MENU_INDEX is not None:
        return _START_MENU_INDEX
    roots = []
    program_data = os.environ.get("ProgramData", r"C:\ProgramData")
    app_data = os.environ.get("APPDATA", "")
    roots.append(os.path.join(program_data, r"Microsoft\Windows\Start Menu\Programs"))
    if app_data:
        roots.append(os.path.join(app_data, r"Microsoft\Windows\Start Menu\Programs"))
    entries = []
    bad_markers = ("uninstall", "uninstaller", "readme", "website", "release notes", "help")
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, _dirs, filenames in os.walk(root):
            for fn in filenames:
                if not fn.lower().endswith(".lnk"):
                    continue
                name = fn[:-4]
                if any(bad in name.lower() for bad in bad_markers):
                    continue
                entries.append({"name": name, "path": os.path.join(dirpath, fn)})
    _START_MENU_INDEX = entries
    return entries


def _persist_start_apps(apps: list[dict]) -> None:
    try:
        os.makedirs(os.path.dirname(_START_APPS_CACHE_PATH), exist_ok=True)
        tmp = _START_APPS_CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"fetched_at": int(time.time()), "apps": apps}, f,
                      ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, _START_APPS_CACHE_PATH)
    except Exception:
        pass


def _load_start_apps_index() -> list[dict]:
    """Tier 2 Store/UWP/StartApps index, lazy + cached in memory and a JSON file."""
    global _START_APPS_INDEX
    if _START_APPS_INDEX is not None:
        return _START_APPS_INDEX

    # 1. Small on-disk JSON cache (fresh for 6h).
    try:
        if os.path.isfile(_START_APPS_CACHE_PATH):
            with open(_START_APPS_CACHE_PATH, "r", encoding="utf-8") as f:
                cached = json.load(f)
            fetched = int(cached.get("fetched_at", 0))
            apps = cached.get("apps")
            if isinstance(apps, list) and (time.time() - fetched) < _START_APPS_TTL_SECONDS:
                _START_APPS_INDEX = apps
                return apps
    except Exception:
        pass

    # 2. Lazy PowerShell query.
    apps: list[dict] = []
    if os.name == "nt":
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Get-StartApps | ConvertTo-Json"],
                capture_output=True, text=True, timeout=25,
                creationflags=_CREATE_NO_WINDOW, errors="replace",
            )
            if r.returncode == 0 and r.stdout.strip():
                data = json.loads(r.stdout)
                if isinstance(data, dict):
                    data = [data]
                if isinstance(data, list):
                    for item in data:
                        if not isinstance(item, dict):
                            continue
                        name = item.get("Name") or item.get("name") or ""
                        app_id = item.get("AppID") or item.get("AppId") or item.get("appId") or ""
                        if name and app_id:
                            apps.append({"name": str(name), "app_id": str(app_id)})
        except Exception:
            apps = []

    _START_APPS_INDEX = apps
    if apps:
        _persist_start_apps(apps)
    return apps


def _match_named(candidates: list[dict], query_names: list[str]):
    """Exact normalized match -> high-confidence substring -> high-confidence fuzzy."""
    qkeys = []
    seen = set()
    for q in query_names:
        k = _norm(q)
        if k and k not in seen:
            seen.add(k)
            qkeys.append((q, k))
    if not qkeys or not candidates:
        return None

    # 1. Exact normalized name match.
    for cand in candidates:
        ck = _norm(cand.get("name", ""))
        if ck and ck in seen:
            return cand, "exact"

    # 2. High-confidence substring match (avoid short/generic false positives).
    best_sub = None
    best_sub_ratio = 0.0
    for cand in candidates:
        ck = _norm(cand.get("name", ""))
        if len(ck) < 4:
            continue
        for _q, k in qkeys:
            if len(k) < 4:
                continue
            if k in ck or ck in k:
                ratio = min(len(k), len(ck)) / max(len(k), len(ck))
                if ratio >= 0.6 and ratio > best_sub_ratio:
                    best_sub_ratio = ratio
                    best_sub = cand
    if best_sub is not None:
        return best_sub, "substring"

    # 3. High-confidence fuzzy match only.
    best_fuzzy = None
    best_score = 0.0
    for cand in candidates:
        ck = _norm(cand.get("name", ""))
        if len(ck) < 4:
            continue
        for _q, k in qkeys:
            if len(k) < 4:
                continue
            score = difflib.SequenceMatcher(None, k, ck).ratio()
            if score > best_score:
                best_score = score
                best_fuzzy = cand
    if best_fuzzy is not None and best_score >= 0.88:
        return best_fuzzy, "fuzzy"
    return None


def _tier2_resolve(canonical: str) -> dict | None:
    """Tier 2: Start Menu .lnk shortcuts, then cached Get-StartApps Store/UWP apps."""
    keys = _app_match_keys(canonical)

    lnk_match = _match_named(_start_menu_index(), keys)
    if lnk_match:
        cand, how = lnk_match
        return {"kind": "start_menu_lnk", "name": cand["name"],
                "path": cand["path"], "match": how, "source": "start_menu"}

    start_match = _match_named(_load_start_apps_index(), keys)
    if start_match:
        cand, how = start_match
        return {"kind": "start_app", "name": cand["name"],
                "app_id": cand["app_id"], "match": how, "source": "get_startapps"}
    return None


def _website_for(canonical: str) -> str | None:
    entry = APP_REGISTRY.get(canonical) or {}
    web = entry.get("web")
    if web and isinstance(web, str) and web.startswith(("http://", "https://")):
        return web
    return None


def _launch_executable(exe: str, args: str = "") -> bool:
    try:
        lower = exe.lower()
        if lower.endswith((".cmd", ".bat")):
            cmd = f'"{exe}"' + (f" {args}" if args else "")
            subprocess.Popen(["cmd", "/c", cmd], close_fds=True,
                             creationflags=_CREATE_NO_WINDOW)
        elif args:
            subprocess.Popen(f'"{exe}" {args}', close_fds=True)
        else:
            subprocess.Popen([exe], close_fds=True)
        return True
    except Exception:
        return False


def _launch_protocol(uri: str) -> bool:
    try:
        os.startfile(uri)
        return True
    except Exception:
        return False


def _launch_lnk(path: str) -> bool:
    try:
        os.startfile(path)  # launches .lnk through ShellExecute
        return True
    except Exception:
        return False


def _launch_start_app(app_id: str) -> bool:
    try:
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app_id}"], close_fds=True)
        return True
    except Exception:
        return False


def _open_website(url: str) -> bool:
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:
        return False


def resolve_and_open_app(app_query: str, dry_run: bool = False,
                         prefer: str = "auto") -> dict:
    """Resolve an app name/command through strict tiers and launch it.

    Tier 1: native EXE (registry paths only if they exist, shutil.which,
            HKLM/HKCU App Paths)
    Tier 2: Start Menu .lnk, then installed Store/UWP apps (Get-StartApps)
    Tier 3: mapped website fallback ONLY when no installed app was found
    """
    raw = str(app_query or "").strip()
    parsed = parse_open_command(raw)
    if parsed:
        canonical = parsed["canonical"]
    else:
        canonical = canonicalize_app_name(raw)
    if not canonical:
        return {"query": raw, "app": raw, "display_name": raw, "tier": 3,
                "kind": "unresolved", "installed": False, "launched": False,
                "target": "", "spoken": "Please tell me which app to open."}

    display = get_display_name(canonical)
    base = {"query": raw, "app": canonical, "display_name": display,
            "dry_run": bool(dry_run)}

    # Explicit browser/website preference: jump straight to the mapped website.
    if prefer == "web":
        web = _website_for(canonical)
        if web:
            launched = False if dry_run else _open_website(web)
            return {**base, "tier": 3, "kind": "website", "installed": False,
                    "launched": launched, "target": web,
                    "spoken": f"Opening {display} website" if launched or dry_run
                              else f"Could not open {display} website"}

    # Tier 1 - native installed executable.
    t1 = _tier1_resolve(canonical)
    if t1:
        target = t1["exe"]
        if dry_run:
            launched = False
            spoken = f"Opening {display}"
        elif t1["kind"] == "protocol":
            launched = _launch_protocol(t1["exe"])
            spoken = f"Opening {display}" if launched else f"Could not open {display}"
        else:
            launched = _launch_executable(t1["exe"], t1.get("args", ""))
            spoken = f"Opening {display}" if launched else f"Could not open {display}"
        return {**base, "tier": 1, "kind": t1["kind"], "installed": True,
                "launched": launched, "target": target,
                "source": t1["source"], "spoken": spoken}

    # Tier 2 - Start Menu shortcut or installed Store/UWP app.
    t2 = _tier2_resolve(canonical)
    if t2:
        if t2["kind"] == "start_menu_lnk":
            display = t2.get("name") or display
            target = t2["path"]
            launched = False if dry_run else _launch_lnk(target)
            how = t2.get("match", "")
            source = "start_menu"
        else:
            display = t2.get("name") or display
            target = t2["app_id"]
            launched = False if dry_run else _launch_start_app(target)
            how = t2.get("match", "")
            source = "get_startapps"
        spoken = f"Opening {display}" if (launched or dry_run) else f"Could not open {display}"
        return {**base, "display_name": display, "tier": 2, "kind": t2["kind"],
                "installed": True, "launched": launched, "target": target,
                "match": how, "source": source, "spoken": spoken}

    # Tier 3 - website fallback only when nothing is installed.
    web = _website_for(canonical)
    if web:
        launched = False if dry_run else _open_website(web)
        return {**base, "tier": 3, "kind": "website", "installed": False,
                "launched": launched, "target": web,
                "spoken": f"{display} app isn't installed, opening the website"
                          if (launched or dry_run)
                          else f"{display} app isn't installed, could not open the website"}

    return {**base, "tier": 3, "kind": "unresolved", "installed": False,
            "launched": False, "target": "",
            "spoken": f"I couldn't find {display} installed, and I don't have a website for it"}

