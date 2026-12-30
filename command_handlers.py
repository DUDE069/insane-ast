"""Extracted system-control, automation, relay, and cloud command handlers.

All heavy or optional dependencies (DesktopEngine, RelayBridge, CloudDispatcher,
pyautogui, requests, comtypes) are imported lazily inside functions so importing
this module or ai_assistant.py keeps startup RAM minimal.
"""
from __future__ import annotations

import os
import re
import sys
import threading
import time
from typing import Any

import psutil
import pygetwindow as gw

import actions
import trace_logger

_active_timers: list[threading.Thread] = []
_active_timer_labels: dict[int, dict[str, Any]] = {}
_timer_meta_lock = threading.Lock()
_scheduled_shutdown_timer: threading.Timer | None = None
_scheduled_restart_timer: threading.Timer | None = None
_volume_widget_timer: threading.Timer | None = None
_volume_widget_lock = threading.Lock()
_thermal_alert_active = False

_last_battery_warn = 0.0
_last_boost_warn = 0.0
_last_gaming_warn = 0.0
_last_battery_check = 0.0
_BATTERY_CHECK_INTERVAL = 30.0

GAMING_PROCESSES = [
    "cs2.exe", "tslgame.exe", "genshinimpact.exe", "valorant.exe",
    "fortnite.exe", "minecraft.exe", "robloxplayerbeta.exe",
    "hd-player.exe", "steam.exe", "epicgameslauncher.exe",
    "leagueclient.exe", "r5apex.exe", "cod.exe", "modernwarfare.exe", "warzone.exe",
]

_relay_bridge: Any = None
_relay_lock = threading.Lock()
_desktop_automation_active = False


def is_desktop_automation_active() -> bool:
    return bool(_desktop_automation_active)


def _ai():
    """Late reference to ai_assistant (or __main__ if invoked directly) without double-importing."""
    mod = sys.modules.get("ai_assistant")
    if mod is not None:
        return mod
    main_mod = sys.modules.get("__main__")
    if main_mod is not None and str(getattr(main_mod, "__file__", "")).lower().endswith("ai_assistant.py"):
        sys.modules["ai_assistant"] = main_mod
        return main_mod
    import ai_assistant
    return ai_assistant


# ========= SYSTEM CONTROL =========

def control_wifi(turn_on: bool) -> None:
    ai = _ai()
    ai.beep_working(1)
    action = "enable" if turn_on else "disable"
    ai.log("ACTION", f"WiFi {action}")
    r = ai._run_silent(
        f'netsh interface set interface "Wi-Fi" {action}',
        shell=True, capture_output=True, text=True,
    )
    if r.returncode == 0:
        if getattr(ai, "is_hinglish_mode", lambda: False)():
            ai.speak("WiFi on kar diya hai." if turn_on else "WiFi band kar diya hai.")
        else:
            ai.speak(f"WiFi turned {'on' if turn_on else 'off'}.")
        return
    ps_cmd = (
        "Enable-NetAdapter -Name 'Wi-Fi' -Confirm:$false" if turn_on
        else "Disable-NetAdapter -Name 'Wi-Fi' -Confirm:$false"
    )
    result = ai._run_silent(
        ["powershell", "-WindowStyle", "Hidden", "-NonInteractive",
         "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
        capture_output=True, text=True,
    )
    if result.returncode == 0:
        if getattr(ai, "is_hinglish_mode", lambda: False)():
            ai.speak("WiFi on kar diya hai." if turn_on else "WiFi band kar diya hai.")
        else:
            ai.speak(f"WiFi turned {'on' if turn_on else 'off'}.")
    else:
        if getattr(ai, "is_hinglish_mode", lambda: False)():
            ai.speak("WiFi change nahi ho paaya, shayad admin permission chahiye.", mode="warning")
        else:
            ai.speak("Could not change WiFi. Make sure you are running as administrator.", mode="warning")
        ai.log("WARN", f"WiFi error: {(result.stderr or '').strip()}")


def control_bluetooth(turn_on: bool) -> None:
    ai = _ai()
    ai.beep_working(1)
    lang = getattr(ai, "_current_lang", "en")
    ai.log("ACTION", f"Bluetooth {'on' if turn_on else 'off'} (WinRT)")
    from system_controls import set_bluetooth_radio
    res = set_bluetooth_radio(turn_on, lang=lang)
    _speak_dual(ai, res["speech"], mode="normal" if res.get("ok") else "warning", tts_text=res.get("tts_text"))


def control_airplane_mode(turn_on: bool) -> None:
    ai = _ai()
    ai.beep_working(1)
    state = "on" if turn_on else "off"
    ai.log("ACTION", f"Airplane Mode {state}")
    try:
        import pyautogui
        pyautogui.hotkey("win", "a")
        time.sleep(1.0)
        pyautogui.typewrite("airplane", interval=0.05)
        time.sleep(0.2)
        pyautogui.press("enter")
        time.sleep(0.5)
        pyautogui.press("esc")
        ai.speak(f"Airplane mode turned {state}.")
    except Exception as e:
        ai.log("ERROR", f"Failed to toggle airplane mode: {e}")
        ai.speak("Could not toggle Airplane Mode.", mode="warning")


def _set_widget(key: str, value: Any | None) -> None:
    try:
        from notch_bridge import set_assistant_widget
        set_assistant_widget(key, value)
    except Exception:
        pass


def _push_volume_widget(percent: int) -> None:
    global _volume_widget_timer
    clamped = max(0, min(100, int(percent)))
    _set_widget("volume_pct", clamped)
    with _volume_widget_lock:
        if _volume_widget_timer is not None:
            _volume_widget_timer.cancel()
        _volume_widget_timer = threading.Timer(2.5, lambda: _set_widget("volume_pct", None))
        _volume_widget_timer.daemon = True
        _volume_widget_timer.start()


def _read_cpu_temp_c() -> float | None:
    try:
        fn = getattr(psutil, "sensors_temperatures", None)
        if fn is None:
            return None
        temps = fn() or {}
        for entries in temps.values():
            for entry in entries or []:
                cur = getattr(entry, "current", None)
                if cur is not None and 0 < float(cur) < 130:
                    return round(float(cur), 1)
    except Exception:
        pass
    return None


def set_volume(percent: int) -> None:
    ai = _ai()
    ai.beep_working(1)
    clamped = max(0, min(100, int(percent)))
    ai.log("ACTION", f"Volume -> {clamped}%")
    ai.set_system_volume_raw(clamped)
    _push_volume_widget(clamped)
    time.sleep(0.2)
    if getattr(ai, "is_hinglish_mode", lambda: False)():
        ai.speak(f"Volume {clamped} percent kar diya hai.", mode="normal")
    else:
        ai.speak(f"Volume set to {clamped} percent.", mode="normal")


def set_brightness(percent: int) -> None:
    ai = _ai()
    ai.beep_working(1)
    clamped = max(0, min(100, int(percent)))
    ai.log("ACTION", f"Brightness -> {clamped}%")
    res = actions.set_brightness_level(clamped)
    if res.get("ok"):
        if getattr(ai, "is_hinglish_mode", lambda: False)():
            ai.speak(f"Brightness {res['level']} percent pe set kar di hai.")
        else:
            ai.speak(f"Brightness set to {res['level']} percent.")
    else:
        ai.speak(res.get("reason") or "Brightness control is not supported on this display.", mode="warning")


def adjust_brightness(delta: int) -> None:
    ai = _ai()
    ai.beep_working(1)
    res = actions.change_brightness(delta)
    if res.get("ok"):
        if getattr(ai, "is_hinglish_mode", lambda: False)():
            word = "badha kar" if delta >= 0 else "kam karke"
            ai.speak(f"Brightness {word} {res['level']} percent kar di hai.")
        else:
            direction = "increased" if delta >= 0 else "decreased"
            ai.speak(f"Brightness {direction} to {res['level']} percent.")
    else:
        ai.speak(res.get("reason") or "Brightness control is not supported on this display.", mode="warning")


def control_mute(mute: bool) -> None:
    ai = _ai()
    ai.beep_working(1)
    if not actions.set_system_mute(mute):
        ai.log("WARN", "CoreAudio mute failed")
    _push_volume_widget(0 if mute else ai.get_current_volume_percent())
    if getattr(ai, "is_hinglish_mode", lambda: False)():
        ai.speak("Speaker mute kar diya hai." if mute else "Speaker unmute kar diya hai.")
    else:
        ai.speak(f"{'Muted' if mute else 'Unmuted'} the speakers.")


def enable_battery_saver() -> None:
    ai = _ai()
    ai.set_system_volume_raw(20)
    actions.set_brightness_level(20)
    ai._start("ms-settings:batterysaver")
    ai.speak("Battery saver enabled. Volume and brightness reduced.", mode="warning")


def get_battery_percent() -> int | None:
    try:
        bat = psutil.sensors_battery()
        return int(bat.percent) if bat else None
    except Exception:
        return None


def is_gaming_running() -> bool:
    try:
        running = [p.info["name"].lower() for p in psutil.process_iter(["name"]) if p.info.get("name")]
        return any(g in running for g in GAMING_PROCESSES)
    except Exception:
        return False


def is_boost_mode_on() -> bool:
    ai = _ai()
    try:
        r = ai._run_silent(
            ["powershell", "-WindowStyle", "Hidden", "-Command",
             "(Get-WmiObject -Namespace root/cimv2/power -Class Win32_PowerPlan | Where-Object { $_.IsActive -eq $true }).ElementName"],
            capture_output=True, text=True, timeout=4,
        )
        return any(x in (r.stdout or "").strip().lower()
                   for x in ["high performance", "ultimate", "boost", "turbo", "gaming"])
    except Exception:
        return False


def battery_monitor() -> None:
    global _last_battery_warn, _last_boost_warn, _last_gaming_warn, _last_battery_check
    global _thermal_alert_active
    now_mono = time.monotonic()
    if now_mono - _last_battery_check < _BATTERY_CHECK_INTERVAL:
        return
    _last_battery_check = now_mono
    ai = _ai()
    try:
        bat = psutil.sensors_battery()
        if not bat:
            return
        now = time.time()
        plugged = bat.power_plugged
        percent = bat.percent
        cpu_c = _read_cpu_temp_c()
        is_alert = (percent <= 20 and not plugged) or (cpu_c is not None and cpu_c >= 85.0)
        if is_alert:
            _thermal_alert_active = True
            _set_widget("thermal", {
                "cpu_c": cpu_c,
                "battery_pct": int(percent),
                "alert": True,
            })
        elif _thermal_alert_active:
            _thermal_alert_active = False
            _set_widget("thermal", None)

        if percent <= 15 and not plugged:
            ai.speak(f"Battery critically low at {int(percent)} percent. Shutting down.", mode="warning")
            ai._run_silent("shutdown -s -t 10", shell=True)
            return
        if percent <= 30 and not plugged and now - _last_battery_warn > 300:
            _last_battery_warn = now
            enable_battery_saver()
            return
        if not plugged and now - _last_boost_warn > 600 and is_boost_mode_on():
            _last_boost_warn = now
            ai.speak("Warning! Charger not connected but boost mode is on. Please connect charger.", mode="warning")
            return
        if not plugged and percent < 50 and now - _last_gaming_warn > 600 and is_gaming_running():
            _last_gaming_warn = now
            ai.speak(f"Ariyan, charger not connected, gaming at {int(percent)} percent. Please plug in.", mode="warning")
    except Exception:
        pass


def device_sleep() -> None:
    ai = _ai()
    try:
        import winsound
        winsound.Beep(600, 200)
    except Exception:
        pass
    actions.turn_monitor_off()
    ai.speak("Screen turned off.")


def maximize_active_window() -> None:
    actions.maximize_active_window()


def media_action(action: str, *, prefer_video: bool = False) -> None:
    ai = _ai()
    ai.log("ACTION", f"Media: {action} (prefer_video={prefer_video})")
    ai.beep_working(1)
    is_hi = getattr(ai, "is_hinglish_mode", lambda: False)()
    msgs_en = {
        "play": "Playing.",
        "pause": "Paused.",
        "next": "Next track." if not prefer_video else "Next video.",
        "previous": "Previous track." if not prefer_video else "Previous video.",
        "stop": "Stopped.",
    }
    msgs_hi = {
        "play": "Media chala diya hai.",
        "pause": "Media pause kar diya hai.",
        "next": "Agla gaana chala raha hoon." if not prefer_video else "Agla video chala raha hoon.",
        "previous": "Pichla gaana chala raha hoon." if not prefer_video else "Pichla video chala raha hoon.",
        "stop": "Media band kar diya hai.",
    }
    if action in ("play", "pause", "playpause", "next", "previous"):
        res = actions.toggle_active_media(action, prefer_video=prefer_video)
        if not res.get("ok"):
            actions.send_media_key(action)
    else:
        actions.send_media_key(action)
    msg = (msgs_hi if is_hi else msgs_en).get(action, "Done.")
    ai.speak(msg)


def handle_active_media_toggle(action: str = "playpause") -> bool:
    """Toggle existing GSMTC/browser media first; return False when no session exists."""
    ai = _ai()
    ai.beep_working(1)
    res = actions.toggle_active_media(action)
    if res.get("ok"):
        ai.log("ACTION", f"Active media ({res.get('method')}): {res.get('app')}")
        if getattr(ai, "is_hinglish_mode", lambda: False)():
            ai.speak("Media pause kar diya hai." if action == "pause" else "Media chala diya hai.")
        else:
            ai.speak("Paused." if action == "pause" else "Playing.")
        return True
    return False


# ========= TIMER, ALARM & DURATION =========

def set_timer(seconds: int, label: str = "Timer") -> None:
    ai = _ai()
    is_hi = getattr(ai, "is_hinglish_mode", lambda: False)()
    tid_key = int(time.monotonic_ns())

    def _countdown():
        remaining = int(seconds)
        ai.log("ACTION", f"Timer: {label} {seconds}s")
        try:
            while remaining > 0:
                with _timer_meta_lock:
                    _active_timer_labels[tid_key] = {"kind": "timer", "label": label, "remaining_sec": remaining}
                _set_widget("timer", {"remaining_sec": remaining, "label": label})
                time.sleep(1)
                remaining -= 1
        finally:
            with _timer_meta_lock:
                _active_timer_labels.pop(tid_key, None)
            _set_widget("timer", None)
        ai.log("ACTION", f"Timer done: {label}")
        ai.speak(f"{label} poora ho gaya hai!" if is_hi else f"{label} is done!", mode="warning")
        try:
            import winsound
            winsound.Beep(1200, 200)
            time.sleep(0.1)
            winsound.Beep(1200, 200)
            time.sleep(0.1)
            winsound.Beep(1500, 400)
        except Exception:
            pass

    _active_timers[:] = [t for t in _active_timers if t.is_alive()]
    t = threading.Thread(target=_countdown, daemon=True)
    t.start()
    _active_timers.append(t)


def get_active_timers_alarms_summary() -> dict[str, Any]:
    """Return active timers count and scheduled alarm target times."""
    with _timer_meta_lock:
        timers = [v for v in _active_timer_labels.values() if v.get("kind") == "timer"]
        alarms = [v.get("target_time") for v in _active_timer_labels.values() if v.get("kind") == "alarm" and v.get("target_time")]
    return {"timers": len(timers), "alarms": alarms}


def parse_alarm_time(text: str):
    """Parse clock time ('7:30 am', '19:45', '7 pm') or relative ('in 10 minutes').

    Returns (seconds_until, formatted_target_time, label) or (None, None, None).
    """
    from datetime import datetime, timedelta

    low = str(text or "").strip().lower()
    if not low:
        return None, None, None

    if " in " in low or " after " in low:
        secs, _ = parse_duration_seconds(low)
        if secs:
            target_dt = datetime.now() + timedelta(seconds=secs)
            return secs, target_dt.strftime("%I:%M %p").lstrip("0"), "Alarm"

    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?\b", low)
    if not m:
        return None, None, None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    ampm = (m.group(3) or "").replace(".", "").lower()
    if minute > 59 or hour > 23:
        return None, None, None
    if ampm:
        if hour < 1 or hour > 12:
            return None, None, None
        if ampm == "pm" and hour != 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
    elif m.group(2) is None:
        return None, None, None

    now_dt = datetime.now()
    target_dt = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target_dt <= now_dt:
        target_dt += timedelta(days=1)
    secs = max(1, int((target_dt - now_dt).total_seconds()))
    return secs, target_dt.strftime("%I:%M %p").lstrip("0"), "Alarm"


def set_alarm(cmd: str) -> bool:
    """Schedule an alarm with live Notch widget; returns False if no time parsed."""
    ai = _ai()
    secs, target_str, label = parse_alarm_time(cmd)
    if not secs or not target_str:
        return False

    alarm_key = int(time.monotonic_ns())

    def _alarm_worker():
        remaining = int(secs)
        ai.log("ACTION", f"Alarm set for {target_str} ({remaining}s)")
        with _timer_meta_lock:
            _active_timer_labels[alarm_key] = {"kind": "alarm", "label": label, "target_time": target_str}
        _set_widget("alarm", {"target_time": target_str, "label": label})
        try:
            while remaining > 0:
                step = min(1, remaining)
                time.sleep(step)
                remaining -= step
        finally:
            with _timer_meta_lock:
                _active_timer_labels.pop(alarm_key, None)
            _set_widget("alarm", None)
        ai.log("ACTION", f"Alarm triggered: {target_str}")
        if getattr(ai, "is_hinglish_mode", lambda: False)():
            ai.speak(f"Alarm! Abhi {target_str} baj gaye hain.", mode="warning")
        else:
            ai.speak(f"Alarm! It is {target_str}.", mode="warning")
        try:
            import winsound
            for _ in range(3):
                winsound.Beep(1400, 250)
                time.sleep(0.1)
        except Exception:
            pass

    _active_timers[:] = [t for t in _active_timers if t.is_alive()]
    t = threading.Thread(target=_alarm_worker, daemon=True)
    t.start()
    _active_timers.append(t)
    if getattr(ai, "is_hinglish_mode", lambda: False)():
        ai.speak(f"{target_str} ka alarm set ho gaya hai.")
    else:
        ai.speak(f"Alarm set for {target_str}.")
    return True


def parse_duration_seconds(text: str):
    lc = (text.lower()
          .replace("hours", "hour").replace("hrs", "hour").replace("hr", "hour")
          .replace("minutes", "minute").replace("mins", "minute").replace("min", "minute")
          .replace("seconds", "second").replace("secs", "second").replace("sec", "second"))

    h = int(m[1]) if (m := re.search(r"(\d+)\s*hour", lc)) else 0
    mi = int(m[1]) if (m := re.search(r"(\d+)\s*minute", lc)) else 0
    s = int(m[1]) if (m := re.search(r"(\d+)\s*second", lc)) else 0
    total = h * 3600 + mi * 60 + s

    if total == 0:
        nums = re.findall(r"\d+", lc)
        if nums:
            n = int(nums[0])
            if "hour" in lc:
                total = n * 3600
            elif "minute" in lc:
                total = n * 60
            else:
                total = n

    if total == 0:
        return None, None

    parts = []
    if h:
        parts.append(f"{h} hour{'s' if h > 1 else ''}")
    if mi:
        parts.append(f"{mi} minute{'s' if mi > 1 else ''}")
    if s:
        parts.append(f"{s} second{'s' if s > 1 else ''}")
    label = " and ".join(parts) if parts else f"{total} seconds"
    return total, label


# ========= SHUTDOWN / RESTART =========

def _cancel_existing_shutdown() -> None:
    global _scheduled_shutdown_timer, _scheduled_restart_timer
    ai = _ai()
    if _scheduled_shutdown_timer and _scheduled_shutdown_timer.is_alive():
        _scheduled_shutdown_timer.cancel()
        _scheduled_shutdown_timer = None
        ai.log("ACTION", "Cancelled scheduled shutdown")
    if _scheduled_restart_timer and _scheduled_restart_timer.is_alive():
        _scheduled_restart_timer.cancel()
        _scheduled_restart_timer = None
        ai.log("ACTION", "Cancelled scheduled restart")
    ai._run_silent("shutdown -a", shell=True, capture_output=True)


def _run_shutdown_countdown(total_secs: int, label: str) -> None:
    remaining = total_secs
    while remaining > 0:
        time.sleep(1)
        remaining -= 1


def _do_shutdown() -> None:
    global _scheduled_shutdown_timer
    _scheduled_shutdown_timer = None
    ai = _ai()
    ai.log("SYSTEM", "Scheduled shutdown firing")
    ai.speak("Shutting down now as scheduled.", mode="warning")
    time.sleep(2)
    ai._run_silent("shutdown -s -t 3", shell=True)


def _do_restart() -> None:
    global _scheduled_restart_timer
    _scheduled_restart_timer = None
    ai = _ai()
    ai.log("SYSTEM", "Scheduled restart firing")
    ai.speak("Restarting now as scheduled.", mode="warning")
    time.sleep(2)
    ai._run_silent("shutdown -r -t 3", shell=True)


def schedule_shutdown(cmd: str) -> None:
    global _scheduled_shutdown_timer
    ai = _ai()
    secs, time_str = parse_duration_seconds(cmd)
    if not secs:
        ai.speak("Please say: shutdown after 10 minutes, shutdown after 1 hour 30 minutes, etc.")
        return
    if not ai.ask_confirmation(f"Shut down after {time_str}?"):
        return
    _cancel_existing_shutdown()
    ai.log("ACTION", f"Shutdown in {time_str} ({secs}s)")
    ai.speak(f"Shutdown scheduled in {time_str}. Say cancel shutdown to abort.")
    threading.Thread(target=_run_shutdown_countdown, args=(secs, "Shutdown"), daemon=True).start()
    _scheduled_shutdown_timer = threading.Timer(secs, _do_shutdown)
    _scheduled_shutdown_timer.daemon = True
    _scheduled_shutdown_timer.start()


def schedule_restart(cmd: str) -> None:
    global _scheduled_restart_timer
    ai = _ai()
    secs, time_str = parse_duration_seconds(cmd)
    if not secs:
        ai.speak("Please say: restart after 5 minutes, etc.")
        return
    if not ai.ask_confirmation(f"Restart after {time_str}?"):
        return
    _cancel_existing_shutdown()
    ai.log("ACTION", f"Restart in {time_str} ({secs}s)")
    ai.speak(f"Restart scheduled in {time_str}. Say cancel shutdown to abort.")
    threading.Thread(target=_run_shutdown_countdown, args=(secs, "Restart"), daemon=True).start()
    _scheduled_restart_timer = threading.Timer(secs, _do_restart)
    _scheduled_restart_timer.daemon = True
    _scheduled_restart_timer.start()


def immediate_shutdown() -> None:
    ai = _ai()
    if not ai.ask_confirmation("Shut down the system now?"):
        return
    _cancel_existing_shutdown()
    ai._run_silent("shutdown -s -t 3", shell=True)
    ai.speak("Shutting down in 3 seconds.")


def immediate_restart() -> None:
    ai = _ai()
    if not ai.ask_confirmation("Restart the system now?"):
        return
    _cancel_existing_shutdown()
    ai._run_silent("shutdown -r -t 3", shell=True)
    ai.speak("Restarting in 3 seconds.")


def cancel_shutdown() -> None:
    _cancel_existing_shutdown()
    _ai().speak("Shutdown cancelled.")


# ========= NIGHT MODE & NEWS =========

def toggle_night_mode(turn_on: bool) -> None:
    ai = _ai()
    ai.log("ACTION", f"Night light {'ON' if turn_on else 'OFF'}")
    ai.beep_working(1)
    byte_val = "0x13" if turn_on else "0x12"
    ps = f"""
$path = 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\CloudStore\\Store\\DefaultAccount\\Current\\default`$windows.data.bluelightreduction.bluelightreductionstate\\windows.data.bluelightreduction.bluelightreductionstate'
if (Test-Path $path) {{
    $data = (Get-ItemProperty -Path $path -Name Data -ErrorAction SilentlyContinue).Data
    if ($data -and $data.Length -ge 18) {{
        $data[18] = {byte_val}
        Set-ItemProperty -Path $path -Name Data -Value $data
        Write-Output 'ok'
    }} else {{ Write-Output 'badblob' }}
}} else {{ Write-Output 'notfound' }}
"""
    try:
        r = ai._run_silent(
            ["powershell", "-WindowStyle", "Hidden", "-NonInteractive",
             "-ExecutionPolicy", "Bypass", "-Command", ps],
            capture_output=True, text=True, timeout=8,
        )
        out = (r.stdout or "").lower().strip()
        ai.log("INFO", f"Night mode registry result: {out}")
        if "ok" in out:
            ai.speak(f"Night light turned {'on — screen will be warmer' if turn_on else 'off'}.")
            return
    except Exception as e:
        ai.log("WARN", f"Night mode registry failed: {e}")

    ai.log("ACTION", "Night mode: trying Action Center automation")
    try:
        import pyautogui
        pyautogui.hotkey("win", "a")
        time.sleep(1.2)
        for _ in range(3):
            pyautogui.press("tab")
            time.sleep(0.15)
        pyautogui.press("enter")
        time.sleep(0.3)
        pyautogui.press("escape")
        ai.speak(f"Night light {'turned on' if turn_on else 'turned off'} via Action Center.")
    except Exception as e:
        ai.log("ERROR", f"Night mode Action Center failed: {e}")
        ai.speak("Could not toggle night light. Open Display Settings and toggle it manually.", mode="warning")


def _speak_dual(ai_mod: Any, text: str, mode: str = "normal", tts_text: str | None = None) -> None:
    if tts_text is not None:
        try:
            ai_mod.speak(text, mode=mode, tts_text=tts_text)
            return
        except TypeError:
            pass
    ai_mod.speak(text, mode=mode)


def get_latest_news(topic: str = "", detected_lang: str | None = None) -> None:
    ai = _ai()
    lang = detected_lang or getattr(ai, "_current_lang", "en")
    from web_intel import answer_news

    def _notch(status: str) -> None:
        ai._bridge_set_state("thinking", speaker="none", audio_level=0.0, status_text=status[:24])

    res = answer_news(
        topic=topic,
        lang=lang,
        gemini_brain=getattr(ai, "_gemini_brain", None),
        notch_cb=_notch,
    )
    _speak_dual(
        ai,
        res.get("speech") or "Could not fetch news.",
        mode="answer" if res.get("ok") else "warning",
        tts_text=res.get("tts_text"),
    )


# ========= LAZY WEB INTEL & ECOSYSTEM SYNC HANDLERS =========

def _update_mem(ai: Any, *, route: str, meta: dict[str, Any] | None = None) -> None:
    mem = getattr(ai, "_memory", None)
    if mem is not None and hasattr(mem, "update_current_turn"):
        try:
            mem.update_current_turn(route=route, meta=meta)
        except Exception:
            pass


def handle_web_intel_command(
    raw_cmd: str,
    detected_lang: str | None = None,
    recent_turns: list[dict[str, str]] | None = None,
) -> bool:
    """Lazy-wired handler for meanings, live Google News RSS, weather, and spoken search."""
    from web_intel import (
        answer_meaning,
        answer_news,
        answer_news_followup,
        answer_search,
        answer_weather,
        parse_web_intent,
    )

    parsed = parse_web_intent(raw_cmd)
    if not parsed:
        return False

    ai = _ai()
    lang = detected_lang or getattr(ai, "_current_lang", "en")
    brain = getattr(ai, "_gemini_brain", None)
    kind = parsed["kind"]
    query = parsed.get("query") or ""
    explicit_browser = parsed.get("browser")
    trace_logger.trace(
        "ROUTE",
        f"web_intel:{kind} query={str(query)[:60]!r} browser={explicit_browser or '-'}",
    )

    if explicit_browser:
        if kind == "weather":
            env_city = os.getenv("WEATHER_CITY", "").strip().strip('"').strip("'")
            target_loc = query or env_city or "today"
            browser_q = f"temperature of {target_loc}"
        elif kind == "meaning":
            browser_q = f"meaning of {query}"
        elif kind == "news":
            browser_q = f"{query} news".strip() or "latest news"
        else:
            browser_q = query
        try:
            ai.search_in_browser(browser_q, explicit_browser, speak_confirmation=(kind == "news"))
        except TypeError:
            ai.search_in_browser(browser_q, explicit_browser)
        if kind == "news":
            _update_mem(ai, route="web_news_browser", meta={"query": browser_q, "browser": explicit_browser})
            return True

    def _notch(status: str) -> None:
        ai._bridge_set_state("thinking", speaker="none", audio_level=0.0, status_text=status[:24])

    try:
        if kind == "meaning":
            res = answer_meaning(query, lang=lang, recent_turns=recent_turns, gemini_brain=brain, notch_cb=_notch)
        elif kind == "news_followup":
            res = answer_news_followup(
                query=query,
                lang=lang,
                filter_topic=parsed.get("filter_topic") or "technology",
                gemini_brain=brain,
            )
        elif kind == "news":
            res = answer_news(
                topic=query,
                lang=lang,
                gemini_brain=brain,
                notch_cb=_notch,
                filter_topic=parsed.get("filter_topic") or "",
            )
        elif kind == "weather":
            res = answer_weather(query=query, lang=lang, notch_cb=_notch)
        else:
            res = answer_search(query, lang=lang, recent_turns=recent_turns, gemini_brain=brain, notch_cb=_notch)
    finally:
        ai._bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")

    ai.log("ACTION", f"web_intel[{kind}] query={query!r} ok={res.get('ok')}")
    hl_titles = [
        it.get("title", "")
        for it in (res.get("headlines") or [])
        if isinstance(it, dict) and it.get("title")
    ]
    _update_mem(
        ai,
        route=kind,
        meta={"query": query, **({"headlines": hl_titles} if hl_titles else {})},
    )
    if kind == "news" and hl_titles and hasattr(ai, "_record_turn"):
        try:
            ai._record_turn(assistant_text=f"Headlines ({query or 'top'}): {'; '.join(hl_titles)}")
        except Exception:
            pass
    _speak_dual(ai, res["speech"], mode="answer" if res.get("ok") else "warning", tts_text=res.get("tts_text"))
    return True


_NOTES_READ_RE = re.compile(
    r"\b(?:"
    r"aaj\s+ke\s+tasks?|mere\s+tasks?|kya\s+pending\s+hai|pending\s+tasks?|"
    r"mere\s+notes\s*(?:padho|batao|sunao|dikhao)?|notes\s+(?:padho|batao|sunao)|"
    r"read\s+(?:my\s+)?notes|what(?:'s|\s+is)\s+pending|today(?:'s)?\s+tasks?|"
    r"my\s+notes|my\s+tasks"
    r")\b",
    re.IGNORECASE,
)
_NOTES_ADD_RE = re.compile(
    r"^(?:(?:please|insane)\s+)?(?:note\s+add\s+karo|add\s+(?:a\s+)?note|ek\s+note\s+likho|likho\s+ek\s+note|save\s+(?:a\s+)?note)\s*[:,\-]?\s*(.*)$",
    re.IGNORECASE,
)
_BATTERY_HEALTH_RE = re.compile(
    r"\b(?:"
    r"battery\s+health(?:\s+(?:kaisi\s+hai|batao|check|kya\s+hai|status))?|"
    r"battery\s+kitni\s+healthy\s+hai|"
    r"battery\s+(?:status|diagnostics|wear|cycle\s*count|cycles)|"
    r"bty\s*(?:health|status)?"
    r")\b",
    re.IGNORECASE,
)
_BRIEFING_RE = re.compile(
    r"\b(?:"
    r"aaj\s+ka\s+status(?:\s+aur\s+[\w\s]+)?|daily\s+briefing|morning\s+briefing|"
    r"briefing\s*(?:do|batao|sunao)?|kya\s+chal\s+raha\s+hai|"
    r"today(?:'s)?\s+briefing|full\s+status|date\s+time\s+battery\s+notes"
    r")\b",
    re.IGNORECASE,
)


_ECOSYSTEM_LIFECYCLE_GUARD_RE = re.compile(
    r"\b(?:close|exit|quit|kill|band|open|launch|start|run|kholo|khol|chalu|focus|switch|minimize|maximize|checker)\b",
    re.IGNORECASE,
)


def handle_ecosystem_command(raw_cmd: str, detected_lang: str | None = None) -> bool:
    """Lazy-wired handler for INSANE-NOTES, INSANE-BTY-CHECKER, and daily briefing."""
    text = str(raw_cmd or "").strip()
    if not text:
        return False
    low = text.lower()
    if _ECOSYSTEM_LIFECYCLE_GUARD_RE.search(low):
        return False
    ai = _ai()
    lang = detected_lang or getattr(ai, "_current_lang", "en")
    is_hi = str(lang or "").lower() in ("hi", "hinglish")

    # 1. Unified daily briefing
    if _BRIEFING_RE.search(low) or (
        any(k in low for k in ("status", "briefing", "overview"))
        and any(k in low for k in ("battery", "notes", "tasks", "aaj"))
    ):
        from ecosystem_sync import build_daily_briefing_dual
        ai._bridge_set_state("thinking", speaker="none", audio_level=0.0, status_text="Briefing")
        try:
            disp, tts_txt = build_daily_briefing_dual(
                lang=lang,
                gemini_brain=getattr(ai, "_gemini_brain", None),
                timers_summary=get_active_timers_alarms_summary(),
            )
        finally:
            ai._bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
        ai.log("ACTION", "Ecosystem daily briefing delivered")
        _update_mem(ai, route="daily_briefing")
        _speak_dual(ai, disp, mode="answer", tts_text=tts_txt)
        return True

    # 2. INSANE-BTY-CHECKER battery health & diagnostics
    if _BATTERY_HEALTH_RE.search(low):
        from ecosystem_sync import format_battery_health_dual, push_battery_notch_telemetry, read_battery_diagnostics
        detailed = any(k in low for k in ("detail", "detailed", "full", "capacity", "cycle", "mwh", "wear"))
        ai._bridge_set_state("thinking", speaker="none", audio_level=0.0, status_text="Battery")
        try:
            diag = read_battery_diagnostics()
            push_battery_notch_telemetry(diag)
            disp, tts_txt = format_battery_health_dual(diag, lang=lang, detailed=detailed)
        finally:
            ai._bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
        ai.log("ACTION", f"Battery health query -> {diag.get('health_pct')}% ({diag.get('power_state')})")
        _update_mem(
            ai,
            route="battery_health",
            meta={"detailed": detailed, "health_pct": diag.get("health_pct"), "power_state": diag.get("power_state")},
        )
        _speak_dual(ai, disp, mode="answer", tts_text=tts_txt)
        return True

    # 3. INSANE-NOTES quick-add spoken note
    m_add = _NOTES_ADD_RE.match(text)
    if m_add:
        content = (m_add.group(1) or "").strip()
        if not content:
            ai.speak("Note mein kya likhna hai, bolo." if is_hi else "What should I write in the note?")
            return True
        from ecosystem_sync import DEFAULT_NOTES_EXE, add_quick_note
        res = add_quick_note(content, launch_fn=lambda p: ai._start(f'"{p}"'))
        if res.get("ok"):
            ai.log("ACTION", f"Added note to INSANE-NOTES: {res['note']['title']!r}")
            _update_mem(ai, route="notes_add", meta={"note": res["note"]["title"]})
            _speak_dual(
                ai,
                "Note save kar diya hai INSANE Notes mein." if is_hi else "Saved that note to INSANE Notes.",
                tts_text="इंसेन नोट्स में नोट सेव कर दिया है।" if is_hi else None,
            )
        elif res.get("reason") == "app_running":
            if DEFAULT_NOTES_EXE.is_file():
                ai._start(f'"{DEFAULT_NOTES_EXE}"')
            _update_mem(ai, route="notes_add", meta={"status": "focused_app"})
            _speak_dual(
                ai,
                "INSANE Notes abhi khula hai, isliye data safe rakhne ke liye maine app focus kar diya hai."
                if is_hi else "INSANE Notes is currently open, so I focused the app to avoid any sync conflict.",
                tts_text="इंसेन नोट्स अभी खुला है, इसलिए डेटा सेफ रखने के लिए मैंने ऐप ओपन कर दिया है।" if is_hi else None,
            )
        else:
            _update_mem(ai, route="error", meta={"error": str(res.get("reason") or "note save failed"), "failed_cmd": text})
            ai.speak("Note save nahi ho paaya." if is_hi else "Could not save the note.", mode="warning")
        return True

    # 4. INSANE-NOTES read tasks / recent notes
    if _NOTES_READ_RE.search(low) or low in ("notes", "tasks", "read my notes"):
        from ecosystem_sync import format_notes_dual, read_notes_snapshot
        snap = read_notes_snapshot(limit=5)
        tasks_focus = any(w in low for w in ("task", "tasks", "pending"))
        disp, tts_txt = format_notes_dual(snap, lang=lang, tasks_focus=tasks_focus)
        ai.log("ACTION", f"INSANE-NOTES read (total={snap.get('total_active')}, tasks={len(snap.get('pending_tasks', []))})")
        _update_mem(ai, route="notes_read", meta={"total_active": snap.get("total_active")})
        _speak_dual(ai, disp, mode="answer", tts_text=tts_txt)
        return True

    return False


# ========= LAZY DESKTOP AUTOMATION HANDLER =========

_DESKTOP_AUTO_PREFIXES = (
    "automate ", "screen pe ", "screen par ", "screen mein ",
    "desktop task ", "desktop automation ",
)

_MULTISTEP_UI_HINT_RE = re.compile(
    r"\b(?:chat|message|messages|notification|notifications|inbox|unread|"
    r"check|see\s+if|read|reply|type|click|double\s*click|press|scroll|"
    r"kis\s+date|date\s+ka|dekho|bhejo|likho|project|folder|tab|menu|"
    r"submit|delete|form|go\s+there|pe\s+jao|par\s+jao|kholo\s+aur)\b",
    re.IGNORECASE,
)


def is_multistep_desktop_intent(text: str) -> bool:
    """Detect natural multi-step / screen-inspection / UI-navigation desktop requests."""
    raw = str(text or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if any(low.startswith(p) for p in _DESKTOP_AUTO_PREFIXES) or low in (
        "automate", "desktop task", "desktop automation"
    ):
        return True
    if any(low.startswith(p) for p in ("click on ", "double click ", "go there and ")):
        return True
    has_ui_hint = bool(_MULTISTEP_UI_HINT_RE.search(low))
    if not has_ui_hint:
        return False
    if any(p in low for p in (
        "go to ", "open ", "pe jao", "par jao", "kholo aur", "check ", "see if ",
        "type ", "click ", "notifications", "new message", "last message",
    )):
        return True
    return False


def _is_simple_single_step_automation(body: str) -> bool:
    low = (body or "").strip().lower()
    return (
        low.startswith("dry run ")
        or " dry run" in low
        or low.startswith("guide ")
        or " guide mode" in low
        or any(w in low for w in ("inspect", "read screen", "scan window", "scan screen", "ui elements"))
        or (low.startswith(("type ", "press ", "click ", "scroll ", "delete ", "submit ", "send ", "purchase "))
            and " and " not in low and " aur " not in low)
    )


def _parse_desktop_step(instruction: str) -> tuple[str, dict[str, Any]]:
    text = (instruction or "").strip()
    low = text.lower()
    mode = "drive"
    if low.startswith("dry run ") or " dry run" in low:
        mode = "dry_run"
        text = re.sub(r"\bdry[\s\-]?run\b", "", text, flags=re.IGNORECASE).strip()
        low = text.lower()
    elif low.startswith("guide ") or " guide mode" in low:
        mode = "guide"
        text = re.sub(r"\bguide(?:\s+mode)?\b", "", text, flags=re.IGNORECASE).strip()
        low = text.lower()

    if any(w in low for w in ("inspect", "read screen", "scan window", "scan screen", "ui elements")):
        return mode, {"action": "inspect", "target": text or "active window"}
    if low.startswith("type "):
        payload = text[5:].strip()
        return mode, {"action": "type", "text": payload, "target": payload}
    if low.startswith("press "):
        keys = text[6:].strip()
        return mode, {"action": "press_keys", "keys": keys, "target": keys}
    if "scroll down" in low:
        return mode, {"action": "scroll", "amount": -300, "target": "down"}
    if "scroll up" in low:
        return mode, {"action": "scroll", "amount": 300, "target": "up"}
    if low.startswith("click "):
        target = text[6:].strip()
        return mode, {"action": "click", "target": target, "control": target, "sensitive": True}
    for verb in ("delete", "submit", "send", "purchase"):
        if low.startswith(verb + " "):
            target = text[len(verb) + 1:].strip()
            return mode, {"action": verb, "target": target, "control": target, "sensitive": True}
    return ("guide" if mode == "drive" else mode), {
        "action": "click",
        "target": text,
        "control": text,
        "sensitive": True,
    }


def _find_control_center(elements: list[dict[str, Any]], target: str) -> tuple[int, int] | None:
    needle = (target or "").strip().lower()
    if not needle:
        return None
    for el in elements:
        name = str(el.get("name") or "").lower()
        auto_id = str(el.get("automation_id") or "").lower()
        if needle in name or (auto_id and needle in auto_id):
            bbox = el.get("bbox")
            if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                return (int((bbox[0] + bbox[2]) // 2), int((bbox[1] + bbox[3]) // 2))
    return None


_GUIDE_TARGET_RE = re.compile(
    r"^(?:please\s+)?(?:"
    r"show\s+me\s+where\s+(?:to\s+click\s+)?(?:the\s+|on\s+)?(?P<t1>.+)|"
    r"where\s+(?:is|do\s+i\s+click)\s+(?:the\s+)?(?P<t2>.+)|"
    r"(?:kahan|kidhar)\s+click\s+karna\s+hai(?:\s+(?P<t3>.+))?|"
    r"(?:(?P<t4>.+?)\s+)?(?:kahan|kidhar)\s+click\s+karna\s+hai|"
    r"guide\s+me(?:\s+(?:to|on|where\s+to\s+click|for))?\s+(?P<t5>.+)|"
    r"highlight\s+(?:the\s+)?(?P<t6>.+)"
    r")$",
    re.IGNORECASE,
)


def parse_guide_target_intent(cmd: str) -> str | None:
    """Parse 'show me where to click <target>' / 'kahan click karna hai' without clicking."""
    raw = re.sub(r"[?!.,;]+", " ", str(cmd or "").strip())
    raw = re.sub(r"\s+", " ", raw).strip()
    if not raw:
        return None
    m = _GUIDE_TARGET_RE.match(raw)
    if not m:
        return None
    for k in ("t1", "t2", "t3", "t4", "t5", "t6"):
        val = (m.group(k) or "").strip()
        if val:
            val = re.sub(r"\b(?:button|icon|option|link|please|par|pe)\b$", "", val, flags=re.IGNORECASE).strip()
            return val or raw
    return ""


def handle_guide_annotate_command(
    cmd: str,
    detected_lang: str | None = None,
    *,
    guide_fn: Any = None,
) -> bool:
    """Handle Guide / Annotate commands by drawing a click-through overlay (zero mouse click)."""
    target = parse_guide_target_intent(cmd)
    if target is None:
        return False

    ai = _ai()
    lang = detected_lang or getattr(ai, "_current_lang", "en")
    ai._bridge_set_state("acting", speaker="none", audio_level=0.0, status_text="Guide")
    try:
        if guide_fn is not None:
            res = guide_fn(target, lang=lang)
        else:
            from desktop_automation.engine import guide_target_on_screen
            res = guide_target_on_screen(target, lang=lang)
    finally:
        ai._bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")

    ai.log("ACTION", f"guide_annotate target={target!r} ok={res.get('ok')} clicked={res.get('clicked')}")
    _update_mem(ai, route="guide_annotate", meta={"target": target, "ok": bool(res.get("ok"))})
    _speak_dual(ai, res["speech"], mode="answer" if res.get("ok") else "warning", tts_text=res.get("tts_text"))
    return True


def handle_desktop_automation(cmd: str, detected_lang: str | None = None) -> bool:
    """Lazy-wired handler for DesktopEngine (single-step + Skydive Vision/UIA multi-step)."""
    low = (cmd or "").strip().lower()
    matched_prefix = next((p for p in _DESKTOP_AUTO_PREFIXES if low.startswith(p)), None)
    if matched_prefix is None and not is_multistep_desktop_intent(cmd):
        return False

    ai = _ai()
    lang = detected_lang or getattr(ai, "_current_lang", "en")
    is_hi = str(lang or "").lower() in ("hinglish", "hi")
    body = cmd.strip()[len(matched_prefix):].strip() if matched_prefix else cmd.strip()
    trace_logger.trace("ROUTE", f"desktop_automation goal={body[:60]!r}")
    if not body:
        ai.speak("Batao screen par kya automate karna hai." if is_hi else "Tell me what desktop task to automate.")
        return True

    from desktop_automation import engine as da_engine, kill_switch, safety

    if kill_switch.is_aborted() or ai._consume_kill_switch_abort("desktop automation"):
        ai.speak("Desktop automation abort ho gaya." if is_hi else "Desktop automation aborted by kill switch.", mode="warning")
        return True

    # Multi-step Vision + UIA Skydive agent path
    if matched_prefix is None or not _is_simple_single_step_automation(body):
        global _desktop_automation_active
        ai._bridge_set_state("acting", speaker="none", audio_level=0.0, status_text="Checking...")
        ai.log("ACTION", f"DesktopEngine Skydive Vision goal={body!r} lang={lang}")
        _desktop_automation_active = True
        try:
            res = da_engine.run_vision_task(
                goal=body,
                lang=lang,
                mode="drive",
                max_steps=8,
                confirm_callback=ai.ask_confirmation,
                status_callback=lambda st, txt: ai._bridge_set_state(
                    "error" if st == "error" else "acting",
                    speaker="none", audio_level=0.0, status_text=str(txt or "Acting")[:12],
                ),
            )
        finally:
            _desktop_automation_active = False
        if kill_switch.is_aborted() or res.get("aborted"):
            ai.set_error_state("Aborted: kill switch (double-Esc)")
            ai.speak("Desktop task abort kar diya." if is_hi else "Desktop automation aborted.", mode="warning")
            return True
        speech = str(res.get("speech") or "").strip()
        if speech:
            if any(tok in speech.lower() for tok in ("{'error'", '{"error"', "503", "unavailable", "429", "traceback")):
                speech = da_engine.sanitize_api_error_speech(speech, lang=lang)
            _update_mem(
                ai,
                route="desktop_vision" if res.get("ok") else "error",
                meta={"task": body, **({"error": str(res.get("reason") or speech), "failed_cmd": cmd} if not res.get("ok") else {})},
            )
            ai.speak(speech, mode="answer" if res.get("ok") else "warning")
        else:
            _update_mem(ai, route="desktop_vision", meta={"task": body})
            ai.speak("Kaam ho gaya." if is_hi else "Done.")
        return True

    mode, step = _parse_desktop_step(body)
    if step.get("action") == "click" and "x" not in step and step.get("target"):
        try:
            from desktop_automation.ui_reader import inspect_active_window
            coords = _find_control_center(inspect_active_window(), step["target"])
            if coords is not None:
                step["x"], step["y"] = coords
        except Exception:
            pass

    if step.get("action") == "click" and mode == "drive" and ("x" not in step or "y" not in step):
        mode = "guide"

    ai._bridge_set_state("acting", speaker="none", audio_level=0.0,
                         status_text=f"Auto: {body}"[:12])
    eng = da_engine.DesktopEngine(
        mode=mode,
        confirm_callback=ai.ask_confirmation,
        status_callback=lambda st, txt: ai._bridge_set_state(
            "error" if st == "error" else "acting",
            speaker="none", audio_level=0.0, status_text=str(txt or "Acting")[:12],
        ),
        require_confirmation=True,
    )
    needs_rev = safety.needs_review(step.get("action", ""), step, control=step.get("control"))
    ai.log("ACTION", f"DesktopEngine mode={mode} needs_review={needs_rev} step={step}")
    _desktop_automation_active = True
    try:
        res = eng.execute_step(step)
    finally:
        _desktop_automation_active = False
    if kill_switch.is_aborted() or res.get("aborted"):
        ai.set_error_state("Aborted: kill switch (double-Esc)")
        ai.speak("Desktop automation aborted.", mode="warning")
        return True
    if res.get("ok"):
        if res.get("guide"):
            ai.speak(f"Guide mode: ready to {body}, confirmation required before driving.")
        elif res.get("simulated"):
            ai.speak(f"Dry run checked for {body}.")
        else:
            ai.speak(f"Completed desktop task: {body}.")
    else:
        ai.speak(res.get("reason") or "Desktop automation was blocked.", mode="warning")
    return True


# ========= LAZY CODER RELAY HANDLER =========

def _get_relay_bridge():
    global _relay_bridge
    ai = _ai()
    with _relay_lock:
        if _relay_bridge is None:
            from relay_bridge import ClipboardWindowTransport, RelayBridge
            _relay_bridge = RelayBridge(
                confirm_callback=ai.ask_confirmation,
                transport=ClipboardWindowTransport(),
            )
        return _relay_bridge


def handle_relay_command(cmd: str) -> bool:
    """Lazy-wired handler for RelayBridge ('start relay', 'relay prompt', 'relay report', 'stop relay')."""
    low = (cmd or "").strip().lower()
    is_start = low == "start relay" or low.startswith("start relay ")
    is_stop = low == "stop relay" or low.startswith("stop relay ")
    is_prompt = low == "relay prompt" or low.startswith("relay prompt ")
    is_report = low == "relay report" or low.startswith("relay report ")
    if not (is_start or is_stop or is_prompt or is_report):
        return False

    ai = _ai()
    from desktop_automation import kill_switch
    from relay_bridge import PROMPT_END, PROMPT_START, REPORT_END, REPORT_START

    if kill_switch.is_aborted() or ai._consume_kill_switch_abort("coder relay"):
        with _relay_lock:
            if _relay_bridge is not None:
                _relay_bridge.halt("kill switch abort")
        ai.speak("Coder relay aborted by kill switch.", mode="warning")
        return True

    if is_stop:
        with _relay_lock:
            if _relay_bridge is not None:
                _relay_bridge.reset()
        ai._bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
        ai.log("ACTION", "Coder relay stopped")
        ai.speak("Coder relay stopped.")
        return True

    bridge = _get_relay_bridge()
    if is_start:
        bridge.reset()
        ai._bridge_set_state("acting", speaker="none", audio_level=0.0, status_text="Relay ready")
        ai.log("ACTION", f"Coder relay started (max_turns={bridge.max_turns}, confirm={bridge.require_confirm})")
        ai.speak(f"Coder relay ready. Max {bridge.max_turns} turns with confirmation enabled.")
        return True

    if is_prompt:
        body = cmd.strip()[len("relay prompt"):].strip()
        if not body:
            body = ai.listen_for_command()
        if not body:
            return True
        ai._bridge_set_state("acting", speaker="none", audio_level=0.0, status_text="Relay prompt")
        payload = body if PROMPT_START in body else f"{PROMPT_START}\n{body}\n{PROMPT_END}"
        res = bridge.relay(payload, confirm=ai.ask_confirmation)
        if res.halted:
            ai.set_error_state(res.reason or "Relay halted")
            ai.speak(f"Relay halted: {res.reason}", mode="warning")
        elif res.ok and res.sent:
            ai.speak(f"Relay prompt sent, turn {res.turns_used} of {res.turns_max}.")
        else:
            ai.speak(res.reason or "Relay prompt was blocked.", mode="warning")
        return True

    # relay report
    body = cmd.strip()[len("relay report"):].strip()
    if not body:
        body = ai.listen_for_command()
    if not body:
        return True
    ai._bridge_set_state("acting", speaker="none", audio_level=0.0, status_text="Relay report")
    payload = body if REPORT_START in body else f"{REPORT_START}\n{body}\n{REPORT_END}"
    res = bridge.relay(payload, confirm=ai.ask_confirmation)
    if res.halted:
        ai.set_error_state(res.reason or "Relay halted")
        ai.speak(f"Relay halted: {res.reason}", mode="warning")
    elif res.ok:
        ai.speak("Coder report processed.")
    else:
        ai.speak(res.reason or "Could not parse coder report.", mode="warning")
    return True


# ========= LAZY CLOUD DISPATCHER HANDLER =========

def _dispatch_cloud_async(job_type: str | None, payload: dict[str, Any] | None,
                          flush_only: bool = False,
                          run_async: bool = True) -> threading.Thread | None:
    ai = _ai()

    def _worker():
        try:
            from cloud_dispatcher import CloudDispatcher
            dispatcher = CloudDispatcher()
            if flush_only:
                res = dispatcher.flush()
                ai.log("ACTION", f"Cloud flush result: {res}")
                if res.get("attempted", 0) == 0:
                    ai.speak("No pending cloud jobs to flush.")
                elif res.get("ok"):
                    ai.speak(f"Flushed {res.get('sent', 0)} cloud jobs.")
                else:
                    ai.speak(
                        f"Sent {res.get('sent', 0)} jobs, {res.get('remaining', 0)} still queued.",
                        mode="warning",
                    )
                return

            res = dispatcher.dispatch(job_type or "custom_event", payload or {})
            ai.log("ACTION", f"Cloud dispatch ({job_type}) result: {res}")
            if res.get("sent"):
                ai.speak("Cloud job sent.")
            elif res.get("queued"):
                ai.speak("Worker offline or unconfigured. Job saved to retry queue.")
            else:
                ai.speak(res.get("reason") or "Cloud job failed.", mode="warning")
        except Exception as exc:
            ai.log("ERROR", f"Cloud worker error: {exc}")
            ai.speak("Cloud job failed.", mode="warning")

    if not run_async:
        _worker()
        return None
    t = threading.Thread(target=_worker, name="insane-cloud-job", daemon=True)
    t.start()
    return t


def handle_cloud_command(cmd: str, run_async: bool = True) -> bool:
    """Lazy-wired handler for CloudDispatcher ('schedule discord ...', 'queue tournament card ...', 'flush cloud jobs')."""
    low = (cmd or "").strip().lower()
    ai = _ai()

    if low.startswith("schedule discord"):
        message = cmd.strip()[len("schedule discord"):].strip()
        if not message:
            ai.speak("What message should I schedule for Discord?")
            return True
        from cloud_dispatcher import discord_announce
        payload = discord_announce(message)
        ai._bridge_set_state("acting", speaker="none", audio_level=0.0, status_text="Cloud: Discord")
        ai.speak("Dispatching Discord announcement.")
        _dispatch_cloud_async("discord_announce", payload, run_async=run_async)
        return True

    if low.startswith("queue tournament card"):
        title = cmd.strip()[len("queue tournament card"):].strip()
        if not title:
            ai.speak("What is the tournament card title?")
            return True
        from cloud_dispatcher import admin_tournament_card
        payload = admin_tournament_card(title)
        ai._bridge_set_state("acting", speaker="none", audio_level=0.0, status_text="Cloud: Card")
        ai.speak("Queueing tournament card.")
        _dispatch_cloud_async("admin_tournament_card", payload, run_async=run_async)
        return True

    if low in ("flush cloud jobs", "flush cloud job") or low.startswith("flush cloud jobs "):
        ai._bridge_set_state("acting", speaker="none", audio_level=0.0, status_text="Cloud: Flush")
        ai.speak("Flushing pending cloud jobs.")
        _dispatch_cloud_async(None, None, flush_only=True, run_async=run_async)
        return True

    return False


# ========= LAZY NOTIFICATION RECALL HANDLER =========

_NOTIF_RECALL_RE = re.compile(
    r"\b(?:"
    r"read\s+(?:my\s+)?last\s+notification|"
    r"last\s+notification\s+(?:padho|batao|sunao|kya\s+hai|kya\s+tha|read)|"
    r"pichla\s+notification\s*(?:padho|batao|sunao)?|"
    r"koi\s+(?:naya\s+)?notification\s+(?:hai|aaya)|"
    r"any\s+new\s+notifications?|"
    r"check\s+(?:my\s+)?last\s+notification"
    r")\b",
    re.IGNORECASE,
)


def is_notification_recall_command(cmd: str) -> bool:
    low = (cmd or "").strip().lower()
    if not low:
        return False
    if low in ("last notification", "read last notification", "read my last notification"):
        return True
    return bool(_NOTIF_RECALL_RE.search(low))


def handle_notification_recall(
    cmd: str,
    detected_lang: str | None = None,
    listener: Any = None,
) -> bool:
    """Lazy-wired handler for reading the latest notification from the ring buffer."""
    if not is_notification_recall_command(cmd):
        return False
    ai = _ai()
    lang = detected_lang or getattr(ai, "_current_lang", None)
    if listener is not None:
        reply = listener.format_last_notification(lang=lang)
    else:
        from notifier_triage import format_last_notification_reply
        reply = format_last_notification_reply(lang=lang)
    ai.log("ACTION", f"Notification recall: {reply}")
    ai.speak(reply, mode="answer")
    return True


_NARRATED_MSG_CHECK_RE = re.compile(
    r"\b(?:"
    r"check\s+(?:my\s+)?messages?|messages?\s+check\s*(?:karo|kar\s*do)?|"
    r"koi\s+(?:naya|naye)\s+(?:message|messages)\s*(?:aaya|aaye)?|"
    r"check\s+whatsapp(?:\s+and\s+instagram)?|"
    r"check\s+instagram|"
    r"(?:naya|naye)\s+messages?\s+(?:dekho|batao|check)|"
    r"check\s+(?:if\s+(?:there(?:'s|\s+is)\s+)?anything\s+new\s+in\s+(?:the\s+)?notifications?|notifications?)|"
    r"anything\s+new\s+in\s+(?:the\s+)?notifications?|"
    r"(?:naya|naye)\s+notifications?\s+(?:mein|me)\s+(?:kuch\s+)?(?:aaya|hai)|"
    r"notifications?\s+check\s*(?:karo|kar\s*do)?|"
    r"any\s+new\s+notifications?"
    r")\b",
    re.IGNORECASE,
)


def _summarize_all_notifications(
    buckets: dict[str, list[dict[str, Any]]],
    is_hi: bool,
    *,
    explicit_wa: bool = False,
    explicit_ig: bool = False,
) -> tuple[str, str]:
    """System-First single concise summary listing EVERY distinct unread item cleanly."""
    ordered: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    keys_order = (
        ["whatsapp"] if (explicit_wa and not explicit_ig)
        else ["instagram"] if (explicit_ig and not explicit_wa)
        else ["whatsapp", "instagram", "other"]
    )
    for k in keys_order:
        for it in buckets.get(k) or []:
            app_lbl = str(it.get("app_name") or k.title()).strip()
            snd = str(it.get("sender") or "").strip()
            bdy = str(it.get("body") or "").strip()
            dedup_k = (app_lbl.lower(), snd.lower(), bdy.lower())
            if dedup_k not in seen and (snd or bdy):
                seen.add(dedup_k)
                ordered.append({"app": app_lbl, "sender": snd, "body": bdy})

    if not ordered:
        if is_hi:
            return (
                "Aapke system notifications mein abhi koi naya message ya notification nahi hai.",
                "आपके सिस्टम नोटिफिकेशन में अभी कोई नया मैसेज या नोटिफिकेशन नहीं है।",
            )
        return (
            "You have no new messages or system notifications right now.",
            "You have no new messages or system notifications right now.",
        )

    parts_disp: list[str] = []
    parts_hi: list[str] = []
    for item in ordered[:6]:
        app = item["app"]
        snd = item["sender"]
        bdy = item["body"][:55]
        if snd and bdy:
            parts_disp.append(f"{app} pe {snd} ne bheja: {bdy}")
            parts_hi.append(f"{app} पर {snd} का मैसेज: {bdy}")
        elif snd or bdy:
            txt = snd or bdy
            parts_disp.append(f"{app} pe {txt}")
            parts_hi.append(f"{app} पर {txt}")

    if is_hi:
        disp = f"Aapke system notifications mein {len(ordered)} naye updates hain: " + "; ".join(parts_disp) + "."
        tts_txt = f"आपके सिस्टम नोटिफिकेशन में {len(ordered)} नए अपडेट हैं। " + "। ".join(parts_hi) + "।"
        return disp, tts_txt

    parts_en = [
        f"on {it['app']}, {it['sender']}: {it['body'][:55]}" if (it["sender"] and it["body"])
        else f"on {it['app']}: {(it['sender'] or it['body'])[:55]}"
        for it in ordered[:6]
    ]
    disp_en = f"You have {len(ordered)} system notification updates: " + "; ".join(parts_en) + "."
    return disp_en, disp_en


def handle_narrated_message_check(
    cmd: str,
    detected_lang: str | None = None,
    listener: Any = None,
    db_path: Any = None,
) -> bool:
    """Fast System-First -> App-Second notification check reporting all distinct items."""
    text = str(cmd or "").strip()
    low = text.lower()
    if not text or not _NARRATED_MSG_CHECK_RE.search(low):
        return False

    ai = _ai()
    lang = detected_lang or getattr(ai, "_current_lang", "en")
    is_hi = str(lang or "").lower() in ("hi", "hinglish")

    # App-Second: Only inspect inside a third-party app window when explicitly requested.
    if any(k in low for k in ("inside ", "khol ke", "kholo aur", "go to ", "pe jao", "ke andar", "chat ")):
        _speak_dual(
            ai,
            "Ji Ariyan, WhatsApp khol kar chats check kar raha hoon."
            if is_hi else "Opening the app to check your chats.",
            tts_text="जी अरियन, व्हाट्सएप खोलकर चैट्स चेक कर रहा हूँ।" if is_hi else None,
        )
        return False  # fall through to handle_desktop_automation

    explicit_ig = "instagram" in low or "insta" in low
    explicit_wa = "whatsapp" in low

    from notifier_triage import collect_app_notifications

    _update_mem(ai, route="notifications")
    ai._bridge_set_state("acting", speaker="none", audio_level=0.0, status_text="Notifications")
    try:
        buckets = collect_app_notifications(
            listener=listener,
            db_path=db_path,
            include_muted_instagram=explicit_ig,
            language=lang,
        )
        disp, tts_txt = _summarize_all_notifications(
            buckets,
            is_hi,
            explicit_wa=explicit_wa,
            explicit_ig=explicit_ig,
        )
        _speak_dual(ai, disp, mode="answer", tts_text=tts_txt)
    finally:
        ai._bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
    return True


# ========= STRUCTURED MESSAGING SLOT-FILLING & REAL EXECUTION =========

_CONFIRM_SEND_RE = re.compile(
    r"^(?:y|haan|han|ha|ji|ji\s+haan|yes|yeah|yep|yup|send|send\s+it|bhej\s*do|bhejo|kar\s*do|ok|okay|sure|proceed)\b",
    re.IGNORECASE,
)
_CANCEL_SEND_RE = re.compile(
    r"^(?:n|nahi|na|no|cancel|mat\s+bhejo|chhodo|rehne\s+do|stop|abort)\b",
    re.IGNORECASE,
)
_MSG_SEND_INTENT_RE = re.compile(
    r"\b(?:whatsapp|message|msg)\b.*\b(?:send|bhej(?:o|na| sakte| do)?|likho|drop)\b"
    r"|\b(?:send|bhej(?:o|na)?)\b.*\b(?:whatsapp|message|msg)\b",
    re.IGNORECASE,
)


def _extract_recipient_and_body(text: str) -> tuple[str, str]:
    raw = str(text or "").strip()
    low = raw.lower()
    # Pattern 1: "WhatsApp mein <Name> ko / wale chat mein ... message ..."
    m_rec = re.search(
        r"\b(?:whatsapp\s+(?:mein|me|par|pe)\s+)?([a-zA-Z][a-zA-Z\s]{1,24}?)\s+(?:ko|wale\s+chat\s+mein)\b",
        raw,
        re.IGNORECASE,
    )
    recipient = ""
    if m_rec:
        cand = m_rec.group(1).strip()
        for noise in ("kya tum ek message send kar sakte ho whatsapp mein", "whatsapp mein", "ek", "message", "to", "send a message to"):
            cand = re.sub(rf"\b{re.escape(noise)}\b", "", cand, flags=re.IGNORECASE).strip()
        # Keep tail name if lead-in words survived
        parts = [p for p in cand.split() if p.lower() not in ("kya", "tum", "aap", "ek", "message", "send", "kar", "sakte", "ho", "whatsapp", "mein", "me", "to", "on")]
        if parts:
            recipient = " ".join(parts[-2:]).strip().title()
    if not recipient:
        m_to = re.search(r"\b(?:to|for)\s+([a-zA-Z][a-zA-Z\s]{1,20}?)(?:\s+(?:on\s+whatsapp|that|saying|:)|$)", raw, re.IGNORECASE)
        if m_to:
            recipient = m_to.group(1).strip().title()

    body = ""
    for pat in (
        r"\b(?:saying|that|likho|ki)\s+[:\-]?\s*(.+)$",
        r"\bmessage\s*[:\-]\s*(.+)$",
    ):
        m_b = re.search(pat, raw, re.IGNORECASE)
        if m_b and len(m_b.group(1).strip()) >= 2:
            cand_b = m_b.group(1).strip()
            if not re.search(r"\b(?:whatsapp|send\s+kar|bhej\s*do|wale\s+chat)\b", cand_b, re.IGNORECASE):
                body = cand_b
                break
    return recipient, body


def handle_messaging_command(
    raw_cmd: str,
    detected_lang: str | None = None,
    *,
    whatsapp_driver: Any = None,
) -> bool:
    """Two-turn WhatsApp messaging workflow with translation, readback, confirmation, and real execution."""
    text = str(raw_cmd or "").strip()
    if not text:
        return False
    ai = _ai()
    mem = getattr(ai, "_memory", None)
    slot = mem.get_pending_slot() if (mem is not None and hasattr(mem, "get_pending_slot")) else None
    lang = detected_lang or getattr(ai, "_current_lang", "en")
    is_hi = str(lang or "").lower() in ("hi", "hinglish")

    # Stage 2 / Stage 3: Active pending WhatsApp slot
    if isinstance(slot, dict) and slot.get("type") == "whatsapp_send":
        low = text.lower()
        recipient = str(slot.get("recipient") or "").strip()
        if _CANCEL_SEND_RE.match(low):
            mem.clear_pending_slot()
            _speak_dual(
                ai,
                f"Theek hai Ariyan, {recipient} ko message bhejna cancel kar diya hai."
                if is_hi else f"Cancelled sending the message to {recipient}.",
            )
            return True

        step = str(slot.get("step") or "awaiting_body")
        if step == "awaiting_confirm":
            if _CONFIRM_SEND_RE.match(low):
                body = str(slot.get("body") or "").strip()
                mem.clear_pending_slot()
                from desktop_automation import engine as da_engine
                ai._bridge_set_state("acting", speaker="none", audio_level=0.0, status_text="WhatsApp Send")
                try:
                    res = da_engine.execute_whatsapp_send(
                        recipient,
                        body,
                        lang=lang,
                        driver=whatsapp_driver,
                    )
                finally:
                    ai._bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
                if res.get("ok"):
                    _update_mem(ai, route="whatsapp_send", meta={"recipient": recipient, "body": body})
                    msg = res.get("speech") or (
                        f"Ji Ariyan, {recipient} ko WhatsApp message send kar diya hai."
                        if is_hi else f"Sent your WhatsApp message to {recipient}."
                    )
                    _speak_dual(ai, msg, mode="answer")
                else:
                    reason = str(res.get("reason") or "execution failed")
                    _update_mem(ai, route="error", meta={"error": reason, "failed_cmd": f"send whatsapp to {recipient}"})
                    _speak_dual(
                        ai,
                        f"Maaf kijiye Ariyan, {recipient} ko message nahi bhej paaya ({reason})."
                        if is_hi else f"Sorry Ariyan, could not send the message to {recipient} ({reason}).",
                        mode="warning",
                    )
                return True
            # Treat non-confirm text while awaiting_confirm as a revised message body!
            step = "awaiting_body"

        if step == "awaiting_body":
            wants_hindi = bool(re.search(r"\b(?:hindi|hinglish)\s+(?:mein|me)\s+(?:convert|translate|badal|likh)", low))
            # Strip trailing instruction like "Isko Hindi mein convert karke send karo"
            msg_src = re.sub(
                r"\s*\b(?:isko|ise|is\s+message\s+ko)?\s*(?:hindi|hinglish|english)\s+(?:mein|me)\s+(?:convert|translate|badal)\s*(?:karke|kar\s+ke)?\s*(?:send|bhej(?:o|na| do)?)\s*(?:karo|kijiye)?[.!?]*$",
                "",
                text,
                flags=re.IGNORECASE,
            ).strip()
            msg_src = re.sub(r"\s*\b(?:send|bhej\s*do)\s*(?:karo|kijiye)?[.!?]*$", "", msg_src, flags=re.IGNORECASE).strip()
            if not msg_src:
                msg_src = text

            final_body = msg_src
            if wants_hindi:
                brain = getattr(ai, "_gemini_brain", None)
                if brain is not None and hasattr(brain, "translate"):
                    tr = brain.translate(msg_src, target_language="hindi")
                    if tr:
                        final_body = tr.strip()

            mem.set_pending_slot({
                "type": "whatsapp_send",
                "recipient": recipient,
                "body": final_body,
                "step": "awaiting_confirm",
            })
            _update_mem(ai, route="whatsapp_confirm", meta={"recipient": recipient, "body": final_body})
            if is_hi:
                _speak_dual(
                    ai,
                    f"Ji Ariyan, {recipient} ko yeh message bhejna hai: {final_body}. Kya main send kar doon? Bhejne ke liye Haan ya Send boliye.",
                )
            else:
                _speak_dual(
                    ai,
                    f"Ready to send to {recipient}: {final_body}. Should I send it? Say Yes or Send to confirm.",
                )
            return True

    # Stage 1: New structured WhatsApp send request
    if not _MSG_SEND_INTENT_RE.search(text):
        return False

    recipient, body = _extract_recipient_and_body(text)
    if not recipient:
        if is_hi:
            _speak_dual(ai, "Ji Ariyan, bataiye WhatsApp par kisko message bhejna hai?")
        else:
            _speak_dual(ai, "Sure Ariyan, who should I send the WhatsApp message to?")
        return True

    if body:
        if mem is not None and hasattr(mem, "set_pending_slot"):
            mem.set_pending_slot({
                "type": "whatsapp_send",
                "recipient": recipient,
                "body": body,
                "step": "awaiting_confirm",
            })
        _update_mem(ai, route="whatsapp_confirm", meta={"recipient": recipient, "body": body})
        _speak_dual(
            ai,
            f"Ji Ariyan, {recipient} ko yeh message bhejna hai: {body}. Kya main send kar doon? Haan ya Send boliye."
            if is_hi else f"Send to {recipient}: {body}. Confirm with Yes or Send?",
        )
        return True

    if mem is not None and hasattr(mem, "set_pending_slot"):
        mem.set_pending_slot({
            "type": "whatsapp_send",
            "recipient": recipient,
            "body": "",
            "step": "awaiting_body",
        })
    _update_mem(ai, route="whatsapp_slot", meta={"recipient": recipient})
    _speak_dual(
        ai,
        f"Ji Ariyan, bataiye {recipient} ko kya message bhejna hai?"
        if is_hi else f"Sure Ariyan, what message should I send to {recipient}?",
        tts_text=f"जी अरियन, बताइए {recipient} को क्या मैसेज भेजना है?" if is_hi else None,
    )
    return True


# ========= LAZY SYSTEM ADMIN, FILE EXPLORER & WATCHER HANDLERS =========

def handle_system_control_command(raw_cmd: str, detected_lang: str | None = None) -> bool:
    """Lazy-wired handler for verified WMI brightness, WinRT Bluetooth, time/date, & Settings."""
    from system_controls import execute_system_control, parse_system_control_intent

    parsed = parse_system_control_intent(raw_cmd)
    if not parsed:
        return False

    ai = _ai()
    lang = detected_lang or getattr(ai, "_current_lang", "en")
    ai.beep_working(1)
    ai._bridge_set_state("acting", speaker="none", audio_level=0.0, status_text=parsed["kind"][:12])
    try:
        res = execute_system_control(parsed, lang=lang, confirm_fn=ai.ask_confirmation)
    finally:
        ai._bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")

    ai.log("ACTION", f"system_controls[{parsed['kind']}] ok={res.get('ok')}")
    try:
        import trace_logger
        trace_logger.trace("ROUTE", f"system_control:{parsed['kind']} ok={bool(res.get('ok'))}")
    except Exception:
        pass
    _update_mem(
        ai,
        route=f"system_control:{parsed['kind']}",
        meta={"ok": bool(res.get("ok")), **({"device": res["device"]} if res.get("device") else {})},
    )
    _speak_dual(ai, res["speech"], mode="answer" if res.get("ok") else "warning", tts_text=res.get("tts_text"))
    return True


def handle_system_admin_command(raw_cmd: str, detected_lang: str | None = None) -> bool:
    from system_admin import answer_system_admin, parse_system_admin_intent
    parsed = parse_system_admin_intent(raw_cmd)
    if not parsed:
        return False
    ai = _ai()
    lang = detected_lang or getattr(ai, "_current_lang", "en")
    trace_logger.trace("ROUTE", f"system_admin:{parsed['kind']}")
    ai._bridge_set_state("thinking", speaker="none", audio_level=0.0, status_text="System Info")
    try:
        res = answer_system_admin(parsed, lang=lang, confirm_fn=ai.ask_confirmation)
    finally:
        ai._bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
    trace_logger.trace("EXEC_END", f"system_admin:{parsed['kind']} ok={bool(res.get('ok'))}")
    _update_mem(ai, route=f"system_admin:{parsed['kind']}")
    _speak_dual(ai, res["speech"], mode="answer" if res.get("ok") else "warning", tts_text=res.get("tts_text"))
    return True


def handle_file_explorer_command(raw_cmd: str, detected_lang: str | None = None) -> bool:
    from file_explorer_agent import handle_file_explorer_command as _run_fe
    ai = _ai()
    lang = detected_lang or getattr(ai, "_current_lang", "en")
    ai._bridge_set_state("thinking", speaker="none", audio_level=0.0, status_text="Files")
    try:
        res = _run_fe(
            raw_cmd,
            lang=lang,
            memory=getattr(ai, "_memory", None),
            gemini_brain=getattr(ai, "_gemini_brain", None),
        )
    finally:
        ai._bridge_set_state("idle", speaker="none", audio_level=0.0, status_text="")
    if res is None:
        return False
    _update_mem(ai, route="file_explorer", meta={"path": res.get("path", "")})
    _speak_dual(ai, res["speech"], mode="answer" if res.get("ok") else "warning", tts_text=res.get("tts_text"))
    return True


def handle_watcher_command(raw_cmd: str, detected_lang: str | None = None) -> bool:
    from watcher_workflows import handle_watcher_command as _run_w
    ai = _ai()
    lang = detected_lang or getattr(ai, "_current_lang", "en")
    res = _run_w(
        raw_cmd,
        lang=lang,
        speak_fn=lambda msg, tts=None: _speak_dual(ai, msg, mode="answer", tts_text=tts),
        confirm_fn=ai.ask_confirmation,
    )
    if res is None:
        return False
    _update_mem(ai, route=f"watcher:{res.get('kind')}")
    _speak_dual(ai, res["speech"], mode="answer", tts_text=res.get("tts_text"))
    return True
