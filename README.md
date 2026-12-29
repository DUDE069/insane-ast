# INSANE Assistant (`insane-ast`)

A Windows voice-and-command desktop AI assistant with Gemini-powered reasoning, bilingual English/Hinglish speech recognition (with offline `faster-whisper` fallback), safe desktop GUI automation, smart Windows notification triage, and a live WebSocket bridge to the `INSANE-ISLAND` notch UI.

## Features

- **Hybrid Speech-to-Text (`stt_engine.py`):** Streams speech segments detected via local RMS/VAD to Gemini (`STT_PROVIDER=gemini`) with automatic offline fallback to `faster-whisper`, plus half-duplex TTS echo-locking and phonetic wake-word splitting.
- **Gemini AI Brain (`llm_brain.py`):** Structured intent/chat engine via `google-genai` with API key diagnostics and auth failure protection.
- **Windows App Launcher & Actions (`app_registry.py`, `actions.py`, `command_handlers.py`):** Silent app/URI launching, window/tab management, typing mode, and command dispatch.
- **Safe Desktop Automation (`desktop_automation/`):** Screen capture, UI reader, safety guards, and a global double-`Esc` kill switch (`kill_switch.py`).
- **Smart Notification Triage (`notifier_triage.py`):** Read-only Windows Notification Center (`wpndatabase.db`) watcher with Hinglish/English spoken summaries and Bluetooth headset filtering.
- **Live Notch Bridge & Coder Relay (`notch_bridge.py`, `relay_bridge.py`, `cloud_dispatcher.py`):** Local `ws://127.0.0.1:8765/insane-face` telemetry feed for `INSANE-ISLAND`, bounded `[CODER_PROMPT]`/`[CODER_REPORT]` relay, and persistent local retry queue for cloud jobs.

## Quick Setup

1. **Clone & create a virtual environment:**
   ```powershell
   git clone https://github.com/DUDE069/insane-ast.git
   cd insane-ast
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r Requirements.txt
   ```
2. **Configure environment variables:**
   ```powershell
   Copy-Item .env.example .env
   ```
   Edit `.env` to set `GEMINI_API_KEY` (and optional `WHISPER_MODEL`, `INSANE_BRIDGE_PORT`, or `CLOUD_WORKER_URL`).
3. **Run the assistant or test suite:**
   ```powershell
   python ai_assistant.py
   python -m unittest discover -s tests
   ```

## Tech Stack

- **Language:** Python 3
- **AI & STT:** `google-genai`, `faster-whisper` (optional offline fallback), `sounddevice`, `numpy`, `pyttsx3`
- **Windows Automation & UI Bridge:** `psutil`, `pygetwindow`, `pyautogui`, `keyboard`, `comtypes`, `websockets`, `fuzzywuzzy`
