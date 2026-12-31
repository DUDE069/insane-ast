"""Verified Windows system controls (strictly lazy-loaded).

Provides:
- Real WMI brightness control (+/-15% step or exact %, readback-verified).
- WinRT Radio Bluetooth ON/OFF toggle without requiring admin elevation + state verification.
- Connected Bluetooth device listing & honest single-device disconnect (PnP / UIA on ms-settings:bluetooth).
- Instant local time/date & ecosystem-synced battery status.
- Windows Settings deep-links (ms-settings:sound, bluetooth, network-wifi, display, batterysaver, notifications).
"""
from __future__ import annotations

import base64
from datetime import datetime
import json
import os
import re
import subprocess
import time
import webbrowser
from typing import Any, Callable

import trace_logger

try:
    import psutil
except Exception:  # pragma: no cover - psutil is a core startup dependency
    psutil = None  # type: ignore[assignment]

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_PROTECTED_KILL_NAMES = {
    "system", "idle", "registry", "smss.exe", "csrss.exe", "wininit.exe",
    "services.exe", "lsass.exe", "svchost.exe", "dwm.exe", "explorer.exe",
    "audiodg.exe", "python.exe", "pythonw.exe", "powershell.exe", "pwsh.exe",
    "windowsterminal.exe", "cmd.exe", "taskmgr.exe", "insane-notch.exe",
}

_SETTINGS_URIS: dict[str, tuple[str, str]] = {
    "sound": ("ms-settings:sound", "Sound settings"),
    "audio": ("ms-settings:sound", "Audio settings"),
    "bluetooth": ("ms-settings:bluetooth", "Bluetooth settings"),
    "wifi": ("ms-settings:network-wifi", "Wi-Fi settings"),
    "network": ("ms-settings:network-wifi", "Wi-Fi settings"),
    "display": ("ms-settings:display", "Display settings"),
    "screen": ("ms-settings:display", "Display settings"),
    "battery": ("ms-settings:batterysaver", "Battery settings"),
    "power": ("ms-settings:batterysaver", "Battery settings"),
    "notification": ("ms-settings:notifications", "Notification settings"),
    "notifications": ("ms-settings:notifications", "Notification settings"),
}

_BT_NOISE_RE = re.compile(
    r"(?:^|\b)(?:radio|enumerator|adapter|protocol|service|transport|rfcomm|avrcp|a2dp|hands-free|ag audio|le device|generic attribute|system firmware|microsoft bluetooth)\b",
    re.IGNORECASE,
)

# ========= SPOTIFY WEB / PWA URLS =========
SPOTIFY_WEB_URL = "https://open.spotify.com/?utm_source=pwa_install"
SPOTIFY_LIKED_URL = "https://open.spotify.com/collection/tracks?utm_source=pwa_install"


def build_spotify_web_url(mode: str, query: str = "") -> str:
    """Build Spotify Web/PWA URL for the given mode and optional query."""
    mode = str(mode or "").strip().lower()
    query = str(query or "").strip()
    if mode in ("open", "resume"):
        return SPOTIFY_WEB_URL
    if mode == "liked":
        return SPOTIFY_LIKED_URL
    if mode == "search":
        if query:
            return f"https://open.spotify.com/search/{__import__('urllib').parse.quote(query)}?utm_source=pwa_install"
        return SPOTIFY_WEB_URL
    return SPOTIFY_WEB_URL


def _run_powershell(ps_script: str, timeout: float = 8.0) -> tuple[int, str, str]:
    """Execute a hidden PowerShell UTF-16LE EncodedCommand safely."""
    if os.name != "nt":
        return 1, "", "Non-Windows OS"
    enc = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
    kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": timeout}
    if os.name == "nt":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-NonInteractive", "-EncodedCommand", enc],
        **kwargs,
    )
    return int(proc.returncode), (proc.stdout or "").strip(), (proc.stderr or "").strip()


# ========= WMI BRIGHTNESS (VERIFIED) =========

def get_brightness(ps_runner: Callable[[str], tuple[int, str, str]] | None = None) -> int | None:
    """Read current WMI monitor brightness (0..100)."""
    runner = ps_runner or _run_powershell
    ps = (
        "$ProgressPreference='SilentlyContinue'; "
        "$b = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop | "
        "Select-Object -First 1 -ExpandProperty CurrentBrightness; "
        "if ($null -ne $b) { Write-Output $b }"
    )
    try:
        rc, out, _ = runner(ps)
        if rc == 0:
            for ln in out.splitlines():
                s = ln.strip()
                if s.lstrip("-").isdigit():
                    return max(0, min(100, int(s)))
    except Exception:
        pass
    return None


def set_brightness_verified(
    target: int | None = None,
    *,
    delta: int | None = None,
    lang: str = "en",
    ps_runner: Callable[[str], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Set screen brightness via root/WMI and verify actual level readback."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    runner = ps_runner or _run_powershell
    prev = get_brightness(ps_runner=runner)

    if target is None:
        if prev is None:
            msg = (
                "Display brightness read nahi ho pa rahi hai, shayad external monitor par WMI supported nahi hai."
                if is_hi else "I couldn't read brightness from this display."
            )
            return {"ok": False, "level": None, "previous": None, "verified": False, "speech": msg, "tts_text": msg}
        step = int(delta if delta is not None else 15)
        desired = max(0, min(100, prev + step))
    else:
        desired = max(0, min(100, int(target)))

    ps_set = (
        f"$ProgressPreference='SilentlyContinue'; "
        f"$m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop | "
        f"Select-Object -First 1; if ($null -eq $m) {{ exit 1 }}; "
        f"Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness -Arguments @{{Timeout=1; Brightness={desired}}} | Out-Null; "
        f"Write-Output 'SET_OK'"
    )
    try:
        rc, out, err = runner(ps_set)
    except Exception as exc:
        rc, out, err = 1, "", str(exc)

    if rc != 0:
        msg = (
            "Brightness change nahi ho paayi, Windows ne access block kiya."
            if is_hi else "I couldn't change screen brightness on this display."
        )
        return {"ok": False, "level": prev, "previous": prev, "verified": False, "speech": msg, "tts_text": msg, "error": err}

    time.sleep(0.15)
    after = get_brightness(ps_runner=runner)
    verified = after is not None and abs(after - desired) <= 2
    final_level = after if after is not None else desired

    if after is not None and not verified and delta is not None and prev is not None and after == prev and desired != prev:
        msg = (
            f"Brightness abhi bhi {after} percent par hi hai, system ne change apply nahi kiya."
            if is_hi else f"Brightness is still at {after} percent; Windows did not apply the change."
        )
        return {"ok": False, "level": after, "previous": prev, "verified": False, "speech": msg, "tts_text": msg}

    if is_hi:
        disp = f"Brightness {final_level} percent par set kar di hai."
        tts_txt = f"ब्राइटनेस {final_level} परसेंट पर सेट कर दी है।"
    else:
        disp = f"Brightness set to {final_level} percent."
        tts_txt = disp
    return {
        "ok": True,
        "level": final_level,
        "previous": prev,
        "verified": verified,
        "speech": disp,
        "tts_text": tts_txt,
    }


# ========= WINRT BLUETOOTH RADIO & DEVICE DISCONNECT =========

def build_winrt_bluetooth_radio_ps(action: str) -> str:
    """Build PowerShell WinRT script (no admin needed) for Bluetooth status/On/Off."""
    act = str(action or "status").strip().lower()
    if act == "on":
        set_block = (
            "$res = Await-WinRT ($bt.SetStateAsync([Windows.Devices.Radios.RadioState]::On)) "
            "([Windows.Devices.Radios.RadioAccessStatus]); "
            "Start-Sleep -Milliseconds 350; "
            "Write-Output ('SET=' + $res + '|STATE=' + $bt.State)"
        )
    elif act == "off":
        set_block = (
            "$res = Await-WinRT ($bt.SetStateAsync([Windows.Devices.Radios.RadioState]::Off)) "
            "([Windows.Devices.Radios.RadioAccessStatus]); "
            "Start-Sleep -Milliseconds 350; "
            "Write-Output ('SET=' + $res + '|STATE=' + $bt.State)"
        )
    else:
        set_block = "Write-Output ('STATE=' + $bt.State)"

    return (
        "$ProgressPreference='SilentlyContinue'; "
        "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
        "[Windows.Devices.Radios.Radio, Windows.System.Devices, ContentType=WindowsRuntime] | Out-Null; "
        "[Windows.Devices.Radios.RadioAccessStatus, Windows.System.Devices, ContentType=WindowsRuntime] | Out-Null; "
        "[Windows.Devices.Radios.RadioState, Windows.System.Devices, ContentType=WindowsRuntime] | Out-Null; "
        "$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { "
        "$_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and "
        "$_.GetParameters()[0].ParameterType.Name -eq ('IAsyncOperation' + [char]96 + '1') })[0]; "
        "function Await-WinRT($op, $t) { $tk = $asTask.MakeGenericMethod(@($t)).Invoke($null, @($op)); $tk.Wait(-1) | Out-Null; return $tk.Result }; "
        "$acc = Await-WinRT ([Windows.Devices.Radios.Radio]::RequestAccessAsync()) ([Windows.Devices.Radios.RadioAccessStatus]); "
        "if ($acc -ne 'Allowed') { Write-Output ('DENIED=' + $acc); exit 2 }; "
        "$radios = Await-WinRT ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]]); "
        "$bt = $radios | Where-Object { $_.Kind -eq 'Bluetooth' } | Select-Object -First 1; "
        "if ($null -eq $bt) { Write-Output 'NOBT'; exit 3 }; "
        + set_block
    )


def parse_bt_radio_output(stdout: str) -> dict[str, Any]:
    out = str(stdout or "").strip()
    state = ""
    set_status = ""
    denied = ""
    for tok in re.split(r"[\r\n|]+", out):
        t = tok.strip()
        if t.startswith("STATE="):
            state = t.split("=", 1)[1].strip()
        elif t.startswith("SET="):
            set_status = t.split("=", 1)[1].strip()
        elif t.startswith("DENIED="):
            denied = t.split("=", 1)[1].strip()
    return {
        "state": state,
        "set_status": set_status,
        "denied": denied,
        "no_adapter": "NOBT" in out,
    }


def get_bluetooth_radio_state(ps_runner: Callable[[str], tuple[int, str, str]] | None = None) -> str | None:
    runner = ps_runner or _run_powershell
    try:
        rc, out, _ = runner(build_winrt_bluetooth_radio_ps("status"))
        info = parse_bt_radio_output(out)
        if rc == 0 and info["state"]:
            return info["state"]
    except Exception:
        pass
    return None


def set_bluetooth_radio(
    turn_on: bool,
    *,
    lang: str = "en",
    ps_runner: Callable[[str], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Toggle Bluetooth radio ON/OFF via Windows WinRT Radio API and verify final state."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    runner = ps_runner or _run_powershell
    desired = "On" if turn_on else "Off"
    try:
        rc, out, err = runner(build_winrt_bluetooth_radio_ps("on" if turn_on else "off"))
    except Exception as exc:
        rc, out, err = 1, "", str(exc)

    parsed = parse_bt_radio_output(out)
    final_state = parsed.get("state") or get_bluetooth_radio_state(ps_runner=runner) or ""

    if rc == 0 and final_state.lower() == desired.lower():
        if is_hi:
            disp = f"Bluetooth {'on' if turn_on else 'off'} kar diya hai."
            tts_txt = f"ब्लूटूथ {'ऑन' if turn_on else 'ऑफ'} कर दिया है।"
        else:
            disp = f"Bluetooth turned {'on' if turn_on else 'off'}."
            tts_txt = disp
        return {"ok": True, "state": final_state, "verified": True, "speech": disp, "tts_text": tts_txt}

    msg = (
        f"Bluetooth toggle nahi ho paaya (abhi state: {final_state or 'unknown'})."
        if is_hi else f"Could not turn Bluetooth {'on' if turn_on else 'off'} (current state: {final_state or 'unknown'})."
    )
    return {"ok": False, "state": final_state, "verified": False, "speech": msg, "tts_text": msg, "error": err or out}


def list_connected_bluetooth_devices(
    ps_runner: Callable[[str], tuple[int, str, str]] | None = None,
) -> list[dict[str, str]]:
    """Query currently connected Bluetooth devices without turning off the radio."""
    runner = ps_runner or _run_powershell
    ps = (
        "$ProgressPreference='SilentlyContinue'; "
        "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
        "[Windows.Devices.Enumeration.DeviceInformation, Windows.Devices.Enumeration, ContentType=WindowsRuntime] | Out-Null; "
        "[Windows.Devices.Bluetooth.BluetoothDevice, Windows.Devices.Bluetooth, ContentType=WindowsRuntime] | Out-Null; "
        "$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { "
        "$_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and "
        "$_.GetParameters()[0].ParameterType.Name -eq ('IAsyncOperation' + [char]96 + '1') })[0]; "
        "$items = @(); "
        "try { "
        "$aqs = [Windows.Devices.Bluetooth.BluetoothDevice]::GetDeviceSelectorFromConnectionStatus([Windows.Devices.Bluetooth.BluetoothConnectionStatus]::Connected); "
        "$tk = $asTask.MakeGenericMethod(@([Windows.Devices.Enumeration.DeviceInformationCollection])).Invoke($null, @([Windows.Devices.Enumeration.DeviceInformation]::FindAllAsync($aqs))); "
        "$tk.Wait(-1) | Out-Null; "
        "foreach ($d in $tk.Result) { $items += [pscustomobject]@{Name=$d.Name; Id=$d.Id; Source='winrt'} } "
        "} catch {}; "
        "try { "
        "$pnp = Get-PnpDevice -Class Bluetooth -Status OK -ErrorAction SilentlyContinue; "
        "foreach ($d in $pnp) { "
        "$prop = Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName '{83DA6326-97A6-4088-9453-A1923F573B29} 15' -ErrorAction SilentlyContinue; "
        "if ($prop -and $prop.Data -eq $true) { $items += [pscustomobject]@{Name=$d.FriendlyName; Id=$d.InstanceId; Source='pnp'} } "
        "} "
        "} catch {}; "
        "$items | ConvertTo-Json -Compress"
    )
    try:
        rc, out, _ = runner(ps)
    except Exception:
        return []
    if rc != 0 or not out:
        return []
    try:
        parsed = json.loads(out)
    except Exception:
        return []
    if isinstance(parsed, dict):
        parsed = [parsed]
    if not isinstance(parsed, list):
        return []

    seen: set[str] = set()
    devices: list[dict[str, str]] = []
    for row in parsed:
        if not isinstance(row, dict):
            continue
        name = str(row.get("Name") or "").strip()
        dev_id = str(row.get("Id") or "").strip()
        if not name or _BT_NOISE_RE.search(name):
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        devices.append({"name": name, "id": dev_id, "source": str(row.get("Source") or "")})
    return devices


def _try_disconnect_via_settings_uia(target_name: str) -> bool:
    """Open Bluetooth Settings and attempt clicking the matching Disconnect button via UIA."""
    try:
        from desktop_automation.ui_reader import inspect_active_window
        import pyautogui
    except Exception:
        return False

    try:
        os.startfile("ms-settings:bluetooth")  # type: ignore[attr-defined]
    except Exception:
        return False

    time.sleep(1.5)
    elements = inspect_active_window() or []
    t_low = target_name.lower()

    # Locate target device row Y coordinate first if multiple devices exist, then nearest Disconnect button
    target_y: int | None = None
    disconnect_buttons: list[tuple[int, int]] = []
    for el in elements:
        name = str(el.get("name") or "").strip()
        n_low = name.lower()
        bbox = el.get("bbox")
        if not (isinstance(bbox, (list, tuple)) and len(bbox) == 4):
            continue
        cx = int((bbox[0] + bbox[2]) // 2)
        cy = int((bbox[1] + bbox[3]) // 2)
        if t_low and t_low in n_low and target_y is None:
            target_y = cy
        if n_low == "disconnect" or n_low.startswith("disconnect "):
            disconnect_buttons.append((cx, cy))

    if not disconnect_buttons:
        return False

    if target_y is not None:
        disconnect_buttons.sort(key=lambda pt: abs(pt[1] - target_y))
    cx, cy = disconnect_buttons[0]
    try:
        pyautogui.click(cx, cy)
        time.sleep(1.2)
        return True
    except Exception:
        return False


def disconnect_bluetooth_device(
    target_name: str = "",
    *,
    lang: str = "en",
    ps_runner: Callable[[str], tuple[int, str, str]] | None = None,
    opener: Callable[[str], None] | None = None,
    uia_disconnect_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Disconnect a specific connected Bluetooth device without disabling the whole BT radio."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    runner = ps_runner or _run_powershell
    connected = list_connected_bluetooth_devices(ps_runner=runner)

    if not connected:
        msg = (
            "Abhi koi bhi Bluetooth device connected nahi hai."
            if is_hi else "There are no Bluetooth devices connected right now."
        )
        tts_txt = "अभी कोई भी ब्लूटूथ डिवाइस कनेक्टेड नहीं है।" if is_hi else msg
        return {"ok": False, "reason": "none_connected", "device": "", "error": "No Bluetooth devices are currently connected.", "speech": msg, "tts_text": tts_txt}

    needle = str(target_name or "").strip().lower()
    chosen = connected[0]
    if needle:
        for dev in connected:
            if needle in dev["name"].lower():
                chosen = dev
                break
        else:
            msg = (
                f"'{target_name}' abhi connected Bluetooth devices mein nahi mila."
                if is_hi else f"I couldn't find '{target_name}' among connected Bluetooth devices."
            )
            return {"ok": False, "reason": "not_found", "device": target_name, "error": f"Bluetooth device '{target_name}' not found among connected devices.", "speech": msg, "tts_text": msg}

    dev_name = chosen["name"]
    uia_fn = uia_disconnect_fn or _try_disconnect_via_settings_uia

    # Attempt 1: Single-device PnP disable/re-enable if OS permits
    pnp_id = chosen.get("id") or ""
    if pnp_id and chosen.get("source") == "pnp":
        safe_id = pnp_id.replace("'", "''")
        ps_disc = (
            f"Disable-PnpDevice -InstanceId '{safe_id}' -Confirm:$false -ErrorAction Stop; "
            f"Start-Sleep -Milliseconds 300; "
            f"Enable-PnpDevice -InstanceId '{safe_id}' -Confirm:$false -ErrorAction SilentlyContinue"
        )
        try:
            rc, _, _ = runner(ps_disc)
            if rc == 0:
                time.sleep(0.8)
                still = [d for d in list_connected_bluetooth_devices(ps_runner=runner) if d["name"].lower() == dev_name.lower()]
                if not still:
                    disp = f"{dev_name} disconnect kar diya hai." if is_hi else f"Disconnected {dev_name}."
                    tts_txt = f"{dev_name} डिस्कनेक्ट कर दिया है।" if is_hi else disp
                    return {"ok": True, "device": dev_name, "verified": True, "method": "pnp", "speech": disp, "tts_text": tts_txt}
        except Exception:
            pass

    # Attempt 2: Bluetooth Settings UIA Disconnect click + re-verify
    clicked = False
    try:
        clicked = bool(uia_fn(dev_name))
    except Exception:
        clicked = False

    if clicked:
        still = [d for d in list_connected_bluetooth_devices(ps_runner=runner) if d["name"].lower() == dev_name.lower()]
        if not still:
            disp = f"{dev_name} disconnect kar diya hai." if is_hi else f"Disconnected {dev_name}."
            tts_txt = f"{dev_name} डिस्कनेक्ट कर दिया है।" if is_hi else disp
            return {"ok": True, "device": dev_name, "verified": True, "method": "settings_uia", "speech": disp, "tts_text": tts_txt}

    # Honest fallback: never fake disconnection if device remains connected
    try:
        if opener is not None:
            opener("ms-settings:bluetooth")
        elif not clicked and os.name == "nt":
            os.startfile("ms-settings:bluetooth")  # type: ignore[attr-defined]
    except Exception:
        pass

    msg = (
        f"Windows ne {dev_name} ko background se disconnect karne ki permission nahi di, isliye maine Bluetooth settings khol di hai."
        if is_hi else
        f"Windows blocked automatic disconnect for {dev_name}, so I opened Bluetooth settings for you."
    )
    tts_txt = (
        f"विंडोज़ ने {dev_name} को बैकग्राउंड से डिस्कनेक्ट करने की परमिशन नहीं दी, इसलिए मैंने ब्लूटूथ सेटिंग्स खोल दी है।"
        if is_hi else msg
    )
    return {"ok": False, "reason": "opened_settings", "device": dev_name, "error": f"Windows blocked automatic disconnect for {dev_name}; Bluetooth settings opened for manual disconnect.", "verified": False, "speech": msg, "tts_text": tts_txt}


# ========= SETTINGS SHORTCUTS & INSTANT TIME/DATE/BATTERY =========

def open_windows_settings(
    uri: str,
    label: str = "Settings",
    *,
    lang: str = "en",
    opener: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    try:
        if opener is not None:
            opener(uri)
        else:
            os.startfile(uri)  # type: ignore[attr-defined]
        disp = f"{label} khol di hai." if is_hi else f"Opened {label}."
        tts_txt = f"{label} खोल दी है।" if is_hi else disp
        return {"ok": True, "uri": uri, "label": label, "speech": disp, "tts_text": tts_txt}
    except Exception as exc:
        msg = f"{label} open nahi ho paayi." if is_hi else f"Could not open {label}."
        return {"ok": False, "uri": uri, "error": str(exc), "speech": msg, "tts_text": msg}


# ========= VOLUME / MEDIA / LOCK / SCREENSHOT / TOOLS / CLIPBOARD / KILL / RECYCLE BIN =========

def get_volume_status(lang: str = "en") -> dict[str, Any]:
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    try:
        import actions
        pct = actions.get_system_volume_percent()
    except Exception:
        pct = None
    if pct is None:
        msg = (
            "Volume level read nahi ho pa raha hai."
            if is_hi else "I couldn't read the current volume level."
        )
        return {"ok": False, "speech": msg, "tts_text": msg}
    disp = f"Abhi volume {pct} percent par hai." if is_hi else f"The volume is currently at {pct} percent."
    tts = f"अभी वॉल्यूम {pct} परसेंट पर है।" if is_hi else disp
    return {"ok": True, "level": pct, "speech": disp, "tts_text": tts}


def send_media_key_verified(key: str, *, lang: str = "en") -> dict[str, Any]:
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    label_map = {
        "playpause": ("play/pause", "play pause"),
        "next": ("next track", "next track"),
        "previous": ("previous track", "previous track"),
        "stop": ("stop", "stop"),
        "mute": ("mute toggle", "mute"),
    }
    key_norm = str(key or "").strip().lower()
    try:
        import actions
        ok = bool(actions.send_media_key(key_norm))
    except Exception:
        ok = False
    if ok:
        en_lbl, hi_lbl = label_map.get(key_norm, (key_norm, key_norm))
        disp = f"Media {hi_lbl} bhej diya hai." if is_hi else f"Sent media {en_lbl}."
        return {"ok": True, "key": key_norm, "speech": disp, "tts_text": disp}
    msg = (
        "Media key kaam nahi kar payi."
        if is_hi else "I couldn't send the media key."
    )
    return {"ok": False, "key": key_norm, "speech": msg, "tts_text": msg}


def lock_workstation(*, lang: str = "en", locker: Callable[[], bool] | None = None) -> dict[str, Any]:
    """Lock the Windows workstation immediately."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    ok = False
    try:
        if locker is not None:
            ok = bool(locker())
        elif os.name == "nt":
            import ctypes
            ok = bool(ctypes.windll.user32.LockWorkStation())
    except Exception:
        ok = False
    if ok:
        disp = "Screen lock kar diya hai." if is_hi else "Locked the screen."
        tts = "स्क्रीन लॉक कर दी है।" if is_hi else disp
        return {"ok": True, "speech": disp, "tts_text": tts}
    msg = (
        "Screen lock nahi ho paaya."
        if is_hi else "I couldn't lock the screen."
    )
    return {"ok": False, "speech": msg, "tts_text": msg}


def capture_screenshot(
    *,
    lang: str = "en",
    save_dir: str | None = None,
    grabber: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Take a real screenshot and verify the PNG file exists with non-zero bytes."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    out_dir = save_dir or os.path.join(os.path.expanduser("~"), "Pictures", "InsaneScreenshots")
    try:
        os.makedirs(out_dir, exist_ok=True)
    except Exception:
        pass
    fname = f"screenshot_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
    path = os.path.join(out_dir, fname)
    ok_write = False
    try:
        if grabber is not None:
            img = grabber()
            img.save(path, format="PNG")
            ok_write = True
        else:
            try:
                from PIL import ImageGrab  # lazy heavy import
                img = ImageGrab.grab()
                img.save(path, format="PNG")
                ok_write = True
            except Exception:
                # PowerShell/.NET System.Drawing fallback (no PIL required)
                safe_path = path.replace("'", "''")
                ps = (
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "Add-Type -AssemblyName System.Drawing; "
                    "$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
                    "$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height; "
                    "$g = [System.Drawing.Graphics]::FromImage($bmp); "
                    "$g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size); "
                    f"$bmp.Save('{safe_path}', [System.Drawing.Imaging.ImageFormat]::Png); "
                    "$g.Dispose(); $bmp.Dispose(); Write-Output 'OK'"
                )
                rc, out, _ = _run_powershell(ps, timeout=8.0)
                ok_write = rc == 0 and "OK" in (out or "")
    except Exception:
        ok_write = False

    exists = os.path.isfile(path)
    size = os.path.getsize(path) if exists else 0
    if ok_write and exists and size > 0:
        disp = f"Screenshot le liya hai: {fname}" if is_hi else f"Screenshot saved: {fname}"
        tts = f"स्क्रीनशॉट ले लिया है: {fname}" if is_hi else disp
        return {"ok": True, "verified": True, "path": path, "size": size, "speech": disp, "tts_text": tts}
    msg = (
        "Screenshot save nahi ho paaya."
        if is_hi else "I couldn't save the screenshot."
    )
    return {"ok": False, "verified": False, "path": path, "speech": msg, "tts_text": msg}


def open_windows_tool(tool: str, *, lang: str = "en", launcher: Callable[[str], Any] | None = None) -> dict[str, Any]:
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    t = str(tool or "").strip().lower()
    mapping = {
        "taskmgr": ("Task Manager", ["taskmgr.exe"], "task manager"),
        "control": ("Control Panel", ["control.exe"], "control panel"),
        "services": ("Services", ["services.msc"], "services"),
    }
    label, cmds, _ = mapping.get(t, (t or "Tool", [], t))
    ok = False
    try:
        if launcher is not None:
            launcher(t)
            ok = True
        elif os.name == "nt":
            if cmds:
                if cmds[0].lower().endswith(".msc"):
                    os.startfile(cmds[0])  # type: ignore[attr-defined]
                else:
                    subprocess.Popen(cmds, creationflags=_CREATE_NO_WINDOW)
                ok = True
    except Exception:
        ok = False
    if ok:
        disp = f"{label} khol diya hai." if is_hi else f"Opened {label}."
        tts = f"{label} खोल दिया है।" if is_hi else disp
        return {"ok": True, "tool": t, "speech": disp, "tts_text": tts}
    msg = f"{label} open nahi ho paaya." if is_hi else f"I couldn't open {label}."
    return {"ok": False, "tool": t, "speech": msg, "tts_text": msg}


def clipboard_action(
    action: str,
    *,
    text: str = "",
    lang: str = "en",
    ps_runner: Callable[[str], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    runner = ps_runner or _run_powershell
    act = str(action or "").strip().lower()

    if act == "get":
        try:
            rc, out, _ = runner("$v = Get-Clipboard -Raw -ErrorAction SilentlyContinue; if ($null -ne $v) { $v }")
        except Exception as exc:
            rc, out = 1, ""
            _ = exc
        if rc != 0:
            msg = "Clipboard read nahi ho paaya." if is_hi else "I couldn't read the clipboard."
            return {"ok": False, "speech": msg, "tts_text": msg}
        val = (out or "").strip()
        if not val:
            msg = "Clipboard abhi khaali hai." if is_hi else "The clipboard is empty."
            return {"ok": True, "text": "", "speech": msg, "tts_text": msg}
        snippet = re.sub(r"\s+", " ", val)
        if len(snippet) > 180:
            snippet = snippet[:177].rstrip() + "..."
        disp = f"Clipboard mein yeh hai: {snippet}" if is_hi else f"The clipboard contains: {snippet}"
        return {"ok": True, "text": val, "speech": disp, "tts_text": disp}

    if act == "clear":
        try:
            rc, _, _ = runner("Set-Clipboard -Value '' -ErrorAction Stop")
        except Exception:
            rc = 1
        ok = rc == 0
        disp = ("Clipboard clear kar diya hai." if is_hi else "Cleared the clipboard.") if ok else (
            "Clipboard clear nahi ho paaya." if is_hi else "I couldn't clear the clipboard."
        )
        return {"ok": ok, "speech": disp, "tts_text": disp}

    if act == "set":
        payload = base64.b64encode(str(text or "").encode("utf-8")).decode("ascii")
        try:
            rc, _, _ = runner(
                f"$t = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{payload}')); "
                "Set-Clipboard -Value $t -ErrorAction Stop"
            )
        except Exception:
            rc = 1
        ok = rc == 0
        disp = ("Clipboard mein copy kar diya hai." if is_hi else "Copied to the clipboard.") if ok else (
            "Clipboard mein copy nahi ho paaya." if is_hi else "I couldn't copy that to the clipboard."
        )
        return {"ok": ok, "speech": disp, "tts_text": disp}

    msg = "Clipboard action samajh nahi aaya." if is_hi else "Unsupported clipboard action."
    return {"ok": False, "speech": msg, "tts_text": msg}


def get_wifi_status(
    *,
    lang: str = "en",
    ps_runner: Callable[[str], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    runner = ps_runner or _run_powershell
    ps = (
        "$ProgressPreference='SilentlyContinue'; "
        "$p = Get-NetConnectionProfile -ErrorAction SilentlyContinue | "
        "Where-Object { $_.IPv4Connectivity -ne 'Disconnected' } | Select-Object -First 1; "
        "if ($p) { Write-Output ('CONNECTED|' + $p.Name + '|' + $p.InterfaceAlias); exit 0 }; "
        "$w = (netsh wlan show interfaces 2>$null | Select-String -Pattern '^\\s*(SSID|State)\\s*:' | "
        "ForEach-Object { $_.Line.Trim() }); "
        "if ($w) { Write-Output ('WLAN|' + ($w -join '|')); exit 0 }; "
        "Write-Output 'DISCONNECTED'"
    )
    try:
        rc, out, _ = runner(ps)
    except Exception:
        rc, out = 1, ""
    line = (out or "").strip().splitlines()[0] if (out or "").strip() else ""
    if rc != 0 or not line:
        msg = "Wi-Fi status read nahi ho paaya." if is_hi else "I couldn't read the Wi-Fi status."
        return {"ok": False, "speech": msg, "tts_text": msg}
    if line.startswith("CONNECTED|"):
        parts = line.split("|")
        name = parts[1] if len(parts) > 1 else ""
        iface = parts[2] if len(parts) > 2 else ""
        disp = (
            f"Wi-Fi connected hai: {name}" + (f" ({iface})" if iface else "") + "."
            if is_hi else f"Wi-Fi is connected to {name}" + (f" via {iface}" if iface else "") + "."
        )
        return {"ok": True, "connected": True, "ssid": name, "interface": iface, "speech": disp, "tts_text": disp}
    if line.startswith("WLAN|"):
        detail = line[5:].replace("|", ", ")
        disp = f"Wi-Fi details: {detail}." if is_hi else f"Wi-Fi details: {detail}."
        return {"ok": True, "connected": "State : connected" in line.lower(), "detail": detail, "speech": disp, "tts_text": disp}
    msg = "Wi-Fi abhi connected nahi hai." if is_hi else "Wi-Fi is not connected right now."
    return {"ok": True, "connected": False, "speech": msg, "tts_text": msg}


def get_admin_status(
    *,
    lang: str = "en",
    ps_runner: Callable[[str], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    runner = ps_runner or _run_powershell
    ps = (
        "$id=[Security.Principal.WindowsIdentity]::GetCurrent(); "
        "$p=New-Object Security.Principal.WindowsPrincipal($id); "
        "if ($p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { 'ADMIN' } else { 'STANDARD' }"
    )
    try:
        rc, out, _ = runner(ps)
    except Exception:
        rc, out = 1, ""
    state = (out or "").strip().upper()
    if rc != 0 or not state:
        msg = "Admin status check nahi ho paaya." if is_hi else "I couldn't check the admin status."
        return {"ok": False, "speech": msg, "tts_text": msg}
    is_admin = "ADMIN" in state and "STANDARD" not in state
    disp = (
        "Haan, Insane abhi administrator privileges ke saath chal raha hai."
        if is_admin else "Nahi, Insane abhi normal user privileges par chal raha hai, admin nahi."
    ) if is_hi else (
        "Yes, Insane is running with administrator privileges."
        if is_admin else "No, Insane is running with standard user privileges, not as administrator."
    )
    return {"ok": True, "is_admin": is_admin, "speech": disp, "tts_text": disp}


def _process_matches(name: str, target: str) -> bool:
    n = str(name or "").strip().lower()
    t = str(target or "").strip().lower()
    if not n or not t:
        return False
    if t.endswith(".exe"):
        return n == t
    base_n = n[:-4] if n.endswith(".exe") else n
    base_t = t[:-4] if t.endswith(".exe") else t
    return base_n == base_t or n == t


def kill_app_verified(
    target: str,
    *,
    lang: str = "en",
    confirm_fn: Callable[[str], bool] | None = None,
    ps_runner: Callable[[str], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Confirm-gated, protected-list-aware process termination with verification."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    tgt = re.sub(r"\s+", " ", str(target or "").strip().lower())
    if not tgt:
        msg = "Kaunsa app kill karna hai? App ka naam boliye." if is_hi else "Which app should I kill? Please say the app name."
        return {"ok": False, "needs_target": True, "speech": msg, "tts_text": msg}
    tokens = {tgt, tgt + ".exe"}
    if any(tok in _PROTECTED_KILL_NAMES for tok in tokens):
        msg = (
            f"{tgt} ek protected system process hai, main ise kill nahi kar sakta."
            if is_hi else f"{tgt} is a protected system process, so I won't kill it."
        )
        return {"ok": False, "protected": True, "speech": msg, "tts_text": msg}

    if confirm_fn is not None:
        q = (
            f"Kya aap sach mein {tgt} ko kill karna chahte hain? Haan ya na boliye."
            if is_hi else f"Are you sure you want to kill {tgt}? Say yes or no."
        )
        try:
            confirmed = bool(confirm_fn(q))
        except Exception:
            confirmed = False
        if not confirmed:
            msg = "Theek hai, kill cancel kar diya." if is_hi else "Okay, cancelled the kill."
            return {"ok": False, "cancelled": True, "speech": msg, "tts_text": msg}

    killed: list[str] = []
    if psutil is not None:
        try:
            for proc in psutil.process_iter(["pid", "name"]):
                try:
                    pname = str(proc.info.get("name") or "")
                    if pname.lower() in _PROTECTED_KILL_NAMES:
                        continue
                    if _process_matches(pname, tgt):
                        proc.terminate()
                        try:
                            proc.wait(timeout=1.5)
                        except Exception:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                        killed.append(pname)
                except Exception:
                    continue
        except Exception:
            killed = []

    if killed:
        time.sleep(0.25)
        still: list[str] = []
        if psutil is not None:
            try:
                still = [
                    str(p.info.get("name") or "")
                    for p in psutil.process_iter(["name"])
                    if _process_matches(str(p.info.get("name") or ""), tgt)
                    and str(p.info.get("name") or "").lower() not in _PROTECTED_KILL_NAMES
                ]
            except Exception:
                still = []
        if not still:
            disp = f"{tgt} ko kill kar diya hai." if is_hi else f"Killed {tgt}."
            return {"ok": True, "verified": True, "target": tgt, "killed": killed, "speech": disp, "tts_text": disp}
        msg = (
            f"{tgt} abhi bhi chal raha hai, kill verify nahi hua."
            if is_hi else f"{tgt} is still running; the kill could not be verified."
        )
        return {"ok": False, "verified": False, "target": tgt, "killed": killed, "speech": msg, "tts_text": msg}

    msg = (
        f"{tgt} naam ka koi running app nahi mila."
        if is_hi else f"I couldn't find any running app named {tgt}."
    )
    return {"ok": False, "verified": False, "target": tgt, "not_found": True, "speech": msg, "tts_text": msg}


def _recycle_bin_item_count(ps_runner: Callable[[str], tuple[int, str, str]] | None = None) -> int | None:
    runner = ps_runner or _run_powershell
    ps = (
        "$shell = New-Object -ComObject Shell.Application; "
        "$bin = $shell.Namespace(10); "
        "if ($null -eq $bin) { Write-Output '0' } else { Write-Output $bin.Items().Count }"
    )
    try:
        rc, out, _ = runner(ps)
        if rc == 0 and (out or "").strip().isdigit():
            return int(out.strip())
    except Exception:
        pass
    return None


def empty_recycle_bin_verified(
    *,
    lang: str = "en",
    confirm_fn: Callable[[str], bool] | None = None,
    ps_runner: Callable[[str], tuple[int, str, str]] | None = None,
    emptier: Callable[[], int] | None = None,
) -> dict[str, Any]:
    """Confirm-gated Recycle Bin empty with post-action verification."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    if confirm_fn is not None:
        q = (
            "Kya aap sach mein Recycle Bin khaali karna chahte hain? Haan ya na boliye."
            if is_hi else "Are you sure you want to empty the Recycle Bin? Say yes or no."
        )
        try:
            confirmed = bool(confirm_fn(q))
        except Exception:
            confirmed = False
        if not confirmed:
            msg = "Theek hai, Recycle Bin khaali nahi kiya." if is_hi else "Okay, I didn't empty the Recycle Bin."
            return {"ok": False, "cancelled": True, "speech": msg, "tts_text": msg}

    before = _recycle_bin_item_count(ps_runner)
    if before == 0:
        msg = "Recycle Bin pehle se hi khaali hai." if is_hi else "The Recycle Bin is already empty."
        return {"ok": True, "verified": True, "items_before": 0, "items_after": 0, "speech": msg, "tts_text": msg}

    rc_val: int | None = None
    try:
        if emptier is not None:
            rc_val = int(emptier())
        elif os.name == "nt":
            import ctypes
            # SHERB_NOCONFIRMATION (1) | SHERB_NOPROGRESSUI (2) | SHERB_NOSOUND (4)
            rc_val = int(ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, 7))
    except Exception:
        rc_val = None

    time.sleep(0.4)
    after = _recycle_bin_item_count(ps_runner)
    verified = (after == 0) if after is not None else (rc_val in (0, 0x8000FFFF))
    if rc_val in (0, 0x8000FFFF, None) and verified:
        disp = "Recycle Bin khaali kar diya hai." if is_hi else "Emptied the Recycle Bin."
        return {"ok": True, "verified": True, "items_before": before, "items_after": 0, "speech": disp, "tts_text": disp}
    msg = (
        "Recycle Bin khaali nahi ho paaya."
        if is_hi else "I couldn't empty the Recycle Bin."
    )
    return {"ok": False, "verified": False, "items_before": before, "items_after": after, "speech": msg, "tts_text": msg}


def parse_system_control_intent(text: str) -> dict[str, Any] | None:
    """Zero-latency parser for brightness, Bluetooth, time/date, battery status, & Settings deep-links."""
    raw = str(text or "").strip()
    if not raw:
        return None
    low = re.sub(r"[.,!?;:]+", " ", raw.lower())
    low = re.sub(r"\s+", " ", low).strip()
    if not low:
        return None

    # 0. Confirmation-gated destructive actions & local tools (parsed early so
    #    generic words like "open" don't steal them later).
    if re.search(r"\b(?:empty|clear|khali|khaali|saaf)\s+(?:the\s+)?(?:recycle\s+bin|recycle|bin)\b", low) or re.search(
        r"\brecycle\s+bin\s+(?:khali|khaali|clear|empty)\b", low
    ):
        return {"kind": "empty_recycle_bin"}

    m_kill = re.match(
        r"^(?:kill|terminate|force\s+close|force\s+kill)\s+(?:the\s+|my\s+)?(?:app\s+)?(.+?)(?:\s+(?:app|application|process))?$",
        low,
    )
    if m_kill:
        target = m_kill.group(1).strip()
        if target and target not in ("app", "application", "process") and not any(
            w in target for w in ("yourself", "insane", "assistant", "recycle")
        ):
            return {"kind": "kill_app", "target": target}
    m_kill_hi = re.match(
        r"^(.+?)\s+(?:ko|app\s+ko|app\s+ko\s+zabardasti)\s+(?:kill|terminate|force\s+close|zabardasti\s+band)(?:\s+kar\s+do|\s+karo)?$",
        low,
    )
    if m_kill_hi:
        target = m_kill_hi.group(1).strip()
        if target and target not in ("app", "application", "window", "system", "insane", "assistant"):
            return {"kind": "kill_app", "target": target}
    if low in ("kill app", "task kill", "kill running app"):
        return {"kind": "kill_app", "target": ""}

    if any(p in low for p in (
        "screenshot", "screen shot", "screen capture", "screen ka photo",
        "screen photo", "screenshot lo", "screenshot le", "capture screen",
        "capture the screen", "take a screenshot", "take screenshot",
    )):
        return {"kind": "screenshot"}

    if any(p in low for p in (
        "lock screen", "lock the screen", "lock my pc", "lock my computer",
        "lock pc", "lock computer", "lock laptop", "screen lock", "computer lock",
        "lock this pc", "screen lock karo", "pc lock karo", "laptop lock karo",
    )):
        return {"kind": "lock_screen"}

    if re.search(r"\b(?:task\s+manager|taskmgr)\b", low) and re.search(
        r"\b(?:open|launch|show|start|kholo|khol|khol\s+do|kholiye)\b", low
    ) or low in ("task manager", "taskmgr"):
        return {"kind": "open_tool", "tool": "taskmgr"}
    if re.search(r"\b(?:control\s+panel)\b", low) and re.search(
        r"\b(?:open|launch|show|start|kholo|khol|khol\s+do|kholiye)\b", low
    ) or low in ("control panel", "control panel kholo"):
        return {"kind": "open_tool", "tool": "control"}

    # Clipboard read / clear / copy
    if re.search(r"\b(?:clipboard|clip\s*board)\b", low):
        if re.search(r"\b(?:clear|empty|khali|khaali|saaf|delete)\b", low):
            return {"kind": "clipboard_clear"}
        if re.search(r"\b(?:read|show|kya\s+hai|kya\s+copy|what(?:'s|\s+is)\s+(?:in|on)|batao|bataiye|dikhao|padho|sunao|paste)\b", low):
            return {"kind": "clipboard_get"}
        m_copy = re.match(r"^(?:copy|put)\s+(.+?)\s+(?:to|in|into|on)\s+(?:the\s+)?clipboard$", low)
        if not m_copy:
            m_copy = re.match(r"^clipboard\s+(?:mein|me|par)\s+(.+?)\s+(?:copy|daal(?:o)?|rakh(?:o)?)\s*(?:karo|do)?$", low)
        if not m_copy:
            m_copy = re.match(r"^clipboard\s+(?:mein|me|par)\s+(?:daal(?:o)?|rakh(?:o)?|copy)\s*(?:karo|do)?\s+(.+)$", low)
        if m_copy and m_copy.group(1).strip():
            return {"kind": "clipboard_set", "text": m_copy.group(1).strip()}
    if low in ("clear clipboard", "clipboard clear karo"):
        return {"kind": "clipboard_clear"}

    # Wi-Fi status / admin check (read-only)
    if re.search(r"\b(?:wifi|wi-fi|wireless)\b", low) and not re.search(
        r"\b(?:turn\s+on|turn\s+off|on|off|enable|disable|chalu|band|settings|connect\s+to|switch\s+to)\b", low
    ):
        if re.search(r"\b(?:status|connected|kya\s+hai|kaunsa|kaun\s+sa|kitna|signal|network\s+name|ssid|batao|bataiye|check|hai\s+kya)\b", low) or low in ("wifi", "wi-fi"):
            return {"kind": "wifi_status"}
    if re.search(
        r"\b(?:am\s+i\s+(?:running\s+)?(?:as\s+)?(?:an?\s+)?admin(?:istrator)?|running\s+as\s+(?:an?\s+)?admin(?:istrator)?"
        r"|admin(?:istrator)?\s+(?:status|privileges?|hai\s+kya|ha\s+kya|ke\s+saath|ke\s+sath|mode|mein)|admin\s+se\s+chal)\b",
        low,
    ):
        return {"kind": "admin_check"}

    # Volume / media explicit status/control (instant handler in ai_assistant
    # already handles fine-grained phrases; these cover status + media keys).
    if re.search(r"\b(?:down the volume|volume down|decrease volume)\b", low):
        return {"kind": "volume_down"}
    if re.search(r"\b(?:volume|vol|awaz|awaaz)\b", low) and re.search(
        r"\b(?:status|kitna|kitne|how\s+much|level|current|what\s+is|batao|bataiye)\b", low
    ):
        return {"kind": "volume_status"}
    if (
        re.search(r"\b(?:media|playback)\s+(?:play|pause|resume|stop|next|previous|mute)\b", low)
        or re.search(r"\b(?:next|previous|prev)\s+(?:track|song|media)\b", low)
        or re.search(r"\b(?:pause|resume|play|stop)\s+(?:music|song|media|playback)\b", low)
        or re.search(r"\bplay\s*pause\b", low)
        or low in ("pause", "resume", "mute", "unmute", "next", "previous", "stop music", "mute music")
    ):
        if low.startswith("unmute"):
            return {"kind": "media_key", "key": "mute"}
        if re.search(r"\b(?:pause|roko)\b", low):
            return {"kind": "media_key", "key": "playpause"}
        if re.search(r"\b(?:play|resume)\b", low):
            return {"kind": "media_key", "key": "playpause"}
        if re.search(r"\b(?:next|agla|skip)\b", low):
            return {"kind": "media_key", "key": "next"}
        if re.search(r"\b(?:previous|prev|pichla)\b", low):
            return {"kind": "media_key", "key": "previous"}
        if re.search(r"\b(?:stop|band)\b", low):
            return {"kind": "media_key", "key": "stop"}
        if re.search(r"\bmute\b", low):
            return {"kind": "media_key", "key": "mute"}
    if any(p in low for p in ("change the music", "change music", "next music", "skip song", "skip track")):
        return {"kind": "media_key", "key": "next"}
    # 5. Spotify voice/text phrases
    if any(p in low for p in ("open spotify", "spotify play", "play spotify", "spotify")):
        # Determine intent from surrounding context
        if any(w in low for w in ("liked", "like", "favourite", "favorite", "my playlist", "my songs")):
            return {"kind": "spotify_open", "mode": "liked", "query": "", "vision_play_goal": "click_first_track"}
        if any(w in low for w in ("search", "find", "look up")):
            # extract query after "search" / "find" / "look up"
            m = re.search(r"(?:search|find|look up)\s+(.+?)(?:\s+on\s+spotify|$)", low)
            q = m.group(1).strip() if m else ""
            return {"kind": "spotify_open", "mode": "search", "query": q, "vision_play_goal": "search_and_play"}
        if any(w in low for w in ("resume", "continue", "play")):
            return {"kind": "spotify_open", "mode": "resume", "query": "", "vision_play_goal": "resume_playback"}
        return {"kind": "spotify_open", "mode": "open", "query": "", "vision_play_goal": None}

    # 1. Settings deep-links
    if re.search(r"\bsettings\b", low):
        for kw, (uri, label) in _SETTINGS_URIS.items():
            if re.search(rf"\b{re.escape(kw)}\b", low):
                return {"kind": "open_settings", "uri": uri, "label": label}
        if low in ("settings", "open settings", "windows settings", "settings kholo"):
            return {"kind": "open_settings", "uri": "ms-settings:", "label": "Windows settings"}

    # 2. Brightness
    if "brightness" in low or low in ("dim screen", "dim the screen", "full brightness", "max brightness"):
        if low in ("full brightness", "max brightness"):
            return {"kind": "brightness_set", "value": 100}
        if low in ("dim screen", "dim the screen"):
            return {"kind": "brightness_set", "value": 20}
        nums = [int(w) for w in low.replace("%", " ").split() if w.isdigit()]
        if any(w in low for w in ("increase", "up", "badhao", "badha", "raise", "higher", "tez")):
            return {"kind": "brightness_delta", "delta": nums[0] if nums else 15}
        if any(w in low for w in ("decrease", "down", "kam", "lower", "reduce", "dim")):
            return {"kind": "brightness_delta", "delta": -(nums[0] if nums else 15)}
        if nums:
            return {"kind": "brightness_set", "value": max(0, min(100, nums[0]))}
        return {"kind": "brightness_get"}

    # 3. Bluetooth Disconnect vs Radio ON/OFF (check disconnect BEFORE general toggle!)
    if any(w in low for w in ("disconnect", "unpair", "hatao")) and not any(
        w in low for w in ("wifi", "wi-fi", "internet", "network", "vpn", "charger", "power")
    ):
        # Extract explicit target if user named one: "disconnect <device>"
        m_dev = re.search(
            r"\b(?:disconnect|unpair)\s+(?:my\s+|the\s+)?(?!bluetooth\s+device\b|device\b)([a-zA-Z0-9\s._-]{2,32})",
            low,
        )
        dev_name = ""
        if m_dev:
            cand = m_dev.group(1).strip()
            for stop in ("bluetooth", "device", "ko", "from", "karo"):
                cand = re.sub(rf"\b{stop}\b", "", cand).strip()
            dev_name = cand
        if "bluetooth" in low or dev_name or "device" in low:
            return {"kind": "bluetooth_disconnect", "device": dev_name}

    if any(p in low for p in (
        "turn off bluetooth", "bluetooth band", "disable bluetooth", "bluetooth off", "bt off",
    )):
        return {"kind": "bluetooth_radio", "turn_on": False}
    if any(p in low for p in (
        "turn on bluetooth", "bluetooth on", "enable bluetooth", "bluetooth chalu", "bt on",
    )):
        return {"kind": "bluetooth_radio", "turn_on": True}

    # 4. Instant Time & Date
    if any(p in low for p in (
        "what is the time", "what time is it", "current time", "time now",
        "time kya hua", "kitne baje", "samay kya", "time batao", "time bataiye",
    )):
        return {"kind": "time"}
    if any(p in low for p in (
        "what is the date", "today s date", "todays date", "today date",
        "aaj ki date", "aaj kya date", "tarikh batao", "aaj kaunsi tarikh", "date kya hai",
    )):
        return {"kind": "date"}

    # 5. Instant Battery Status (uses ecosystem_sync.read_battery_diagnostics)
    if re.search(r"\b(?:battery\s+(?:status|kitna|kitni|percent|percentage|charge)|charging\s+hai\s+kya|charge\s+kitna)\b", low):
        return {"kind": "battery_status"}

    return None


def execute_system_control(
    parsed: dict[str, Any],
    *,
    lang: str = "en",
    ps_runner: Callable[[str], tuple[int, str, str]] | None = None,
    opener: Callable[[str], None] | None = None,
    confirm_fn: Callable[[str], bool] | None = None,
    locker: Callable[[], bool] | None = None,
    grabber: Callable[[], Any] | None = None,
    save_dir: str | None = None,
    launcher: Callable[[str], Any] | None = None,
    emptier: Callable[[], int] | None = None,
    text: str = "",
) -> dict[str, Any]:
    """Execute parsed system_controls intent synchronously with verification."""
    kind = str(parsed.get("kind") or "")
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    trace_logger.trace("EXEC_START", f"system_control:{kind}")

    def _done(result: dict[str, Any]) -> dict[str, Any]:
        trace_logger.trace(
            "EXEC_END",
            f"system_control:{kind} ok={bool(result.get('ok'))} verified={result.get('verified', 'n/a')}",
        )
        return result

    if kind == "open_settings":
        return _done(open_windows_settings(parsed["uri"], parsed.get("label") or "Settings", lang=lang, opener=opener))

    if kind == "brightness_set":
        return _done(set_brightness_verified(target=int(parsed["value"]), lang=lang, ps_runner=ps_runner))

    if kind == "brightness_delta":
        return _done(set_brightness_verified(delta=int(parsed["delta"]), lang=lang, ps_runner=ps_runner))

    if kind == "brightness_get":
        lvl = get_brightness(ps_runner=ps_runner)
        if lvl is None:
            msg = "Display brightness read nahi ho pa rahi hai." if is_hi else "I couldn't read the display brightness."
            return _done({"ok": False, "speech": msg, "tts_text": msg})
        disp = f"Screen brightness abhi {lvl} percent par hai." if is_hi else f"Screen brightness is currently at {lvl} percent."
        tts = f"स्क्रीन ब्राइटनेस अभी {lvl} परसेंट पर है।" if is_hi else disp
        return _done({"ok": True, "level": lvl, "speech": disp, "tts_text": tts})

    if kind == "bluetooth_radio":
        return _done(set_bluetooth_radio(bool(parsed.get("turn_on")), lang=lang, ps_runner=ps_runner))

    if kind == "bluetooth_disconnect":
        return _done(
            disconnect_bluetooth_device(str(parsed.get("device") or ""), lang=lang, ps_runner=ps_runner, opener=opener)
        )

    if kind == "time":
        now_t = datetime.now().strftime("%I:%M %p").lstrip("0")
        disp = f"Abhi {now_t} baj rahe hain." if is_hi else f"The current time is {now_t}."
        tts = f"अभी {now_t} बज रहे हैं।" if is_hi else disp
        return _done({"ok": True, "speech": disp, "tts_text": tts})

    if kind == "date":
        now_d = datetime.now().strftime("%A, %d %B %Y")
        disp = f"Aaj {now_d} hai." if is_hi else f"Today is {now_d}."
        tts = f"आज {now_d} है।" if is_hi else disp
        return _done({"ok": True, "speech": disp, "tts_text": tts})

    if kind == "battery_status":
        from ecosystem_sync import format_battery_health_dual, push_battery_notch_telemetry, read_battery_diagnostics
        diag = read_battery_diagnostics()
        push_battery_notch_telemetry(diag)
        disp, tts = format_battery_health_dual(diag, lang=lang, detailed=False)
        return _done({"ok": True, "data": diag, "speech": disp, "tts_text": tts})

    if kind == "volume_status":
        return _done(get_volume_status(lang=lang))
    if kind == "volume_down":
        import actions as _actions
        try:
            _actions.change_volume(-10)
            lvl = _actions.get_system_volume_percent()
            disp = f"Volume decreased." if str(lang or "").lower() not in ("hi", "hinglish") else "Volume ghatayi ki."
            tts = f"Volume decreased." if str(lang or "").lower() not in ("hi", "hinglish") else "Volume ghatayi ki."
            return _done({"ok": True, "speech": disp, "tts_text": tts})
        except Exception:
            return _done({"ok": False, "speech": "Volume decrease failed.", "tts_text": "Volume decrease failed."})

    if kind == "spotify_open":
        mode = str(parsed.get("mode") or "open")
        query = str(parsed.get("query") or "")
        url = build_spotify_web_url(mode, query)
        webbrowser.open(url)
        # Return structured result for ai_assistant to trigger short play handoff
        vision_play_goal = parsed.get("vision_play_goal")
        return _done({
            "ok": True,
            "url": url,
            "mode": mode,
            "query": query,
            "vision_play_goal": vision_play_goal,
            "speech": f"Opened Spotify {mode}.",
            "tts_text": f"Opened Spotify {mode}.",
        })

    if kind == "media_key":
        return _done(send_media_key_verified(str(parsed.get("key") or "playpause"), lang=lang))

    if kind == "lock_screen":
        return _done(lock_workstation(lang=lang, locker=locker))

    if kind == "screenshot":
        return _done(capture_screenshot(lang=lang, save_dir=save_dir, grabber=grabber))

    if kind == "open_tool":
        return _done(open_windows_tool(str(parsed.get("tool") or ""), lang=lang, launcher=launcher))

    if kind == "clipboard_get":
        return _done(clipboard_action("get", lang=lang, ps_runner=ps_runner))

    if kind == "clipboard_set":
        payload = text or str(parsed.get("text") or "")
        return _done(clipboard_action("set", text=payload, lang=lang, ps_runner=ps_runner))

    if kind == "clipboard_clear":
        return _done(clipboard_action("clear", lang=lang, ps_runner=ps_runner))

    if kind == "wifi_status":
        return _done(get_wifi_status(lang=lang, ps_runner=ps_runner))

    if kind == "admin_check":
        return _done(get_admin_status(lang=lang, ps_runner=ps_runner))

    if kind == "kill_app":
        return _done(
            kill_app_verified(
                str(parsed.get("target") or ""),
                lang=lang,
                confirm_fn=confirm_fn,
                ps_runner=ps_runner,
            )
        )

    if kind == "empty_recycle_bin":
        return _done(
            empty_recycle_bin_verified(
                lang=lang,
                confirm_fn=confirm_fn,
                ps_runner=ps_runner,
                emptier=emptier,
            )
        )

    return _done({"ok": False, "speech": "Unsupported control.", "tts_text": "Unsupported control."})


def execute_pending_action(action: dict[str, Any], *, lang: str = "en") -> dict[str, Any]:
    """Execute a structured suggested_action after user replies Yes/Haan."""
    if not isinstance(action, dict):
        return {"ok": False, "speech": ""}
    atype = str(action.get("type") or "").strip().lower()
    target = str(action.get("target") or "").strip()

    if atype == "open_settings":
        uri = target if target.startswith("ms-settings:") else f"ms-settings:{target}"
        label = next((lbl for u, lbl in _SETTINGS_URIS.values() if u == uri), "Settings")
        return open_windows_settings(uri, label=label, lang=lang)

    if atype == "bluetooth_disconnect":
        return disconnect_bluetooth_device(target, lang=lang)

    if atype in ("bluetooth_on", "bluetooth_off"):
        return set_bluetooth_radio(atype == "bluetooth_on", lang=lang)

    if atype == "open_app" and target:
        import ai_assistant as ai
        ok = ai.smart_open_app(target, prefer="auto")
        return {"ok": bool(ok), "handled_speech": True, "speech": ""}

    if atype == "battery_health":
        return execute_system_control({"kind": "battery_status"}, lang=lang)

    if atype == "lock_screen":
        return lock_workstation(lang=lang)

    if atype == "screenshot":
        return capture_screenshot(lang=lang)

    return {"ok": False, "speech": ""}
