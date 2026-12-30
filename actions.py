# actions.py
"""Windows desktop, window, media, brightness, and audio actions."""
from __future__ import annotations

import os
import subprocess
import time
import pygetwindow as gw

_CREATE_NO_WINDOW = 0x08000000
_WM_CLOSE = 0x0010
_SW_MAXIMIZE = 3
_SW_RESTORE = 9
_HWND_BROADCAST = 0xFFFF
_WM_SYSCOMMAND = 0x0112
_SC_MONITORPOWER = 0xF170

_MEDIA_VK = {
    "play": 0xB3,
    "pause": 0xB3,
    "playpause": 0xB3,
    "next": 0xB0,
    "forward": 0xB0,
    "previous": 0xB1,
    "back": 0xB1,
    "backward": 0xB1,
    "stop": 0xB2,
}


def _run_ps_hidden(command: str, timeout: float = 6.0) -> subprocess.CompletedProcess:
    kwargs: dict = {"capture_output": True, "text": True, "timeout": timeout}
    if os.name == "nt":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    return subprocess.run(
        ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-NonInteractive", "-Command", command],
        **kwargs,
    )


# ========== BASIC HELPERS ==========

def _press(*keys, interval=0.05):
    import pyautogui
    pyautogui.hotkey(*keys, interval=interval)


def _type(text):
    import pyautogui
    pyautogui.typewrite(text, interval=0.02)


def _find_window(app_keywords):
    titles = gw.getAllTitles()
    for t in titles:
        t_low = t.lower()
        for key in app_keywords:
            if key and key in t_low:
                wins = gw.getWindowsWithTitle(t)
                if wins:
                    return wins[0]
    return None


def activate_window(win) -> bool:
    """Bring a pygetwindow window to the foreground using native Win32."""
    if win is None:
        return False
    ok = False
    try:
        if getattr(win, "isMinimized", False):
            win.restore()
            time.sleep(0.15)
        win.activate()
        ok = True
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes
            hwnd = getattr(win, "_hWnd", None)
            if hwnd:
                user32 = ctypes.windll.user32
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, _SW_RESTORE)
                user32.SetForegroundWindow(hwnd)
                ok = True
        except Exception:
            pass
    return ok


def maximize_active_window() -> bool:
    """Maximize the current foreground window via Win32 ShowWindow."""
    if os.name == "nt":
        try:
            import ctypes
            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            if hwnd:
                user32.ShowWindow(hwnd, _SW_MAXIMIZE)
                return True
        except Exception:
            pass
    try:
        win = gw.getActiveWindow()
        if win is not None:
            win.maximize()
            return True
    except Exception:
        pass
    return False


def focus_app(app_keywords):
    win = _find_window(app_keywords)
    if win:
        if activate_window(win):
            time.sleep(0.2)
            return True
    return False


def minimize_app(app_keywords):
    win = _find_window(app_keywords)
    if win:
        try:
            win.minimize()
            return True
        except Exception:
            return False
    return False


def close_app(app_keywords):
    win = _find_window(app_keywords)
    if win:
        try:
            win.close()
            return True
        except Exception:
            return False
    return False


def close_windows_by_title(keyword: str, skip_titles: tuple[str, ...] = ()) -> int:
    """Send WM_CLOSE (or win.close) to visible windows matching `keyword`."""
    needle = str(keyword or "").strip().lower()
    if not needle:
        return 0
    closed = 0
    skip_low = tuple(s.lower() for s in skip_titles)
    try:
        wins = gw.getAllWindows()
    except Exception:
        return 0
    for win in wins:
        title = getattr(win, "title", "") or ""
        t_low = title.lower()
        if not title or needle not in t_low:
            continue
        if any(s in t_low for s in skip_low):
            continue
        if os.name == "nt":
            try:
                import ctypes
                hwnd = getattr(win, "_hWnd", None)
                if hwnd and ctypes.windll.user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0):
                    closed += 1
                    continue
            except Exception:
                pass
        try:
            win.close()
            closed += 1
        except Exception:
            pass
    return closed


def terminate_process_by_name(process_name: str, protected: set[str] | None = None) -> bool:
    """Terminate matching processes via psutil (respects protected list)."""
    target = str(process_name or "").strip().lower()
    if not target:
        return False
    if protected and target in {p.lower() for p in protected}:
        return False
    import psutil
    terminated = False
    for proc in psutil.process_iter(["name", "pid"]):
        try:
            pname = (proc.info.get("name") or "").lower()
            if pname == target:
                proc.terminate()
                terminated = True
        except Exception:
            pass
    return terminated


def close_all_windows(max_count=10):
    for _ in range(max_count):
        _press("alt", "f4")
        time.sleep(0.3)


def close_active_window(dry_run=False):
    """Close the current foreground window safely.

    Uses Win32 WM_CLOSE on the foreground HWND, falling back to a lazy
    pyautogui Alt+F4. Guards the desktop shell (Progman/WorkerW/Shell_TrayWnd)
    and INSANE-Notch.exe so the notch or desktop can never be closed.
    """
    info = {"ok": False, "kind": "failed", "title": "", "process": "", "class": ""}
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            user32.PostMessageW.argtypes = [wintypes.HWND, ctypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.PostMessageW.restype = wintypes.BOOL
            hwnd = user32.GetForegroundWindow()
            if hwnd:
                title_buf = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(hwnd, title_buf, 512)
                cls_buf = ctypes.create_unicode_buffer(256)
                user32.GetClassNameW(hwnd, cls_buf, 256)
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                proc_name = ""
                try:
                    import psutil
                    proc_name = psutil.Process(pid.value).name()
                except Exception:
                    pass
                info.update({
                    "title": title_buf.value,
                    "process": proc_name,
                    "class": cls_buf.value,
                })
                lower_proc = proc_name.lower()
                lower_cls = cls_buf.value.lower()
                guarded = (
                    lower_proc == "insane-notch.exe"
                    or lower_cls in ("progman", "workerw", "shell_traywnd")
                    or (lower_proc == "explorer.exe" and lower_cls in ("progman", "workerw"))
                )
                if guarded:
                    return {**info, "ok": False, "kind": "guarded"}
                if dry_run:
                    return {**info, "ok": True, "kind": "dry_run"}
                if user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0):
                    return {**info, "ok": True, "kind": "wm_close"}
        except Exception:
            pass
    if dry_run:
        return {**info, "ok": True, "kind": "dry_run"}
    try:
        import pyautogui  # lazy only when actually sending input
        pyautogui.hotkey("alt", "f4")
        return {**info, "ok": True, "kind": "alt_f4"}
    except Exception:
        return info


def turn_monitor_off() -> bool:
    """Turn off the display via Win32 WM_SYSCOMMAND SC_MONITORPOWER."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        ctypes.windll.user32.SendMessageW(_HWND_BROADCAST, _WM_SYSCOMMAND, _SC_MONITORPOWER, 2)
        return True
    except Exception:
        return False


# ========== APP PATHS ==========
from app_registry import APP_PATHS, APP_REGISTRY, parse_open_command, resolve_and_open_app  # noqa: F401


def open_app_by_name(command_text, dry_run=False):
    """Installed-app-first multilingual launcher (delegates to app_registry)."""
    parsed = parse_open_command(command_text)
    query = parsed["canonical"] if parsed else command_text
    result = resolve_and_open_app(query, dry_run=dry_run)
    if result.get("installed") or result.get("tier") == 2:
        return result.get("app")
    return None


# ========== MEDIA & TABS ==========

def send_media_key(action: str) -> bool:
    """Send a hardware media virtual-key event natively via Win32 keybd_event."""
    vk = _MEDIA_VK.get(str(action or "").strip().lower())
    if vk is None:
        return False
    if os.name == "nt":
        try:
            import ctypes
            user32 = ctypes.windll.user32
            user32.keybd_event(vk, 0, 0x0001, 0)
            user32.keybd_event(vk, 0, 0x0001 | 0x0002, 0)
            return True
        except Exception:
            pass
    try:
        import pyautogui
        name_map = {0xB3: "playpause", 0xB0: "nexttrack", 0xB1: "prevtrack", 0xB2: "stop"}
        pyautogui.press(name_map[vk])
        return True
    except Exception:
        return False


def media_control(action):
    send_media_key(action)


_MEDIA_WINDOW_HINTS = (
    "youtube", "spotify", "vlc", "netflix", "prime video",
    "media player", "movies & tv", "chrome", "brave", "edge", "firefox",
)


def _gsmtc_control(action: str = "playpause") -> dict | None:
    """Try Windows GlobalSystemMediaTransportControlsSessionManager (lazy WinRT/PS)."""
    if os.name != "nt":
        return None
    act = str(action or "playpause").strip().lower()
    method_name = {
        "play": "TryPlayAsync",
        "pause": "TryPauseAsync",
        "next": "TrySkipNextAsync",
        "previous": "TrySkipPreviousAsync",
        "stop": "TryStopAsync",
    }.get(act, "TryTogglePlayPauseAsync")

    try:
        import asyncio
        from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as GSMTC  # type: ignore

        async def _run():
            mgr = await GSMTC.request_async()
            sess = mgr.get_current_session()
            if sess is None:
                return None
            fn = getattr(sess, {
                "TryPlayAsync": "try_play_async",
                "TryPauseAsync": "try_pause_async",
                "TrySkipNextAsync": "try_skip_next_async",
                "TrySkipPreviousAsync": "try_skip_previous_async",
                "TryStopAsync": "try_stop_async",
            }.get(method_name, "try_toggle_play_pause_async"))
            ok = bool(await fn())
            return {"ok": ok, "method": "gsmtc_winrt", "app": str(sess.source_app_user_model_id or "")}

        res = asyncio.run(_run())
        if res is not None:
            return res
    except Exception:
        pass

    # PowerShell WinRT fallback when Python winrt package is not installed.
    try:
        import base64
        ps = f"""
try {{
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $asTask1 = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' }})[0]
    [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager, Windows.Media.Control, ContentType=WindowsRuntime] | Out-Null
    $op = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()
    $mgr = $asTask1.MakeGenericMethod([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]).Invoke($null, @($op)).GetAwaiter().GetResult()
    $sess = $mgr.GetCurrentSession()
    if ($null -eq $sess) {{ Write-Output 'NONE'; exit 0 }}
    $op2 = $sess.{method_name}()
    $ok = $asTask1.MakeGenericMethod([bool]).Invoke($null, @($op2)).GetAwaiter().GetResult()
    Write-Output ('OK|' + $ok + '|' + $sess.SourceAppUserModelId)
}} catch {{
    Write-Output 'ERR'
}}
"""
        enc = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
        kwargs: dict = {"capture_output": True, "text": True, "timeout": 3.0}
        if os.name == "nt":
            kwargs["creationflags"] = _CREATE_NO_WINDOW
        r = subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-NonInteractive", "-EncodedCommand", enc],
            **kwargs,
        )
        out = (r.stdout or "").strip()
        if out.startswith("OK|"):
            parts = out.split("|", 2)
            if parts[1].strip().lower() == "true":
                return {"ok": True, "method": "gsmtc_ps", "app": parts[2] if len(parts) > 2 else ""}
    except Exception:
        pass
    return None


def _youtube_browser_shortcut(action: str, active_title: str) -> bool:
    """Send YouTube playlist/autoplay next (Shift+N) or previous (Shift+P) if YouTube browser tab is focused."""
    if action not in ("next", "previous"):
        return False
    low = (active_title or "").lower()
    if "youtube" not in low:
        return False
    if not any(b in low for b in ("chrome", "brave", "edge", "firefox", "youtube")):
        return False
    key = "n" if action == "next" else "p"
    try:
        import pyautogui
        pyautogui.hotkey("shift", key)
        return True
    except Exception:
        return False


def toggle_active_media(action: str = "playpause", prefer_video: bool = False) -> dict:
    """Toggle/control active system or browser media BEFORE opening any YouTube preset."""
    act = str(action or "playpause").strip().lower()
    try:
        active = gw.getActiveWindow()
        active_title = (getattr(active, "title", "") or "").lower()
        all_titles = [(getattr(w, "title", "") or "") for w in (gw.getAllWindows() or []) if getattr(w, "title", "")]
    except Exception:
        active = None
        active_title = ""
        all_titles = []

    is_youtube_focused = "youtube" in active_title and any(
        b in active_title for b in ("chrome", "brave", "edge", "firefox", "youtube")
    )

    if act in ("next", "previous") and prefer_video and is_youtube_focused:
        if _youtube_browser_shortcut(act, active_title):
            return {"ok": True, "method": "youtube_shortcut", "app": active_title[:48]}

    gsmtc = _gsmtc_control(act)
    if gsmtc and gsmtc.get("ok"):
        return gsmtc

    if act in ("next", "previous"):
        if send_media_key(act):
            return {"ok": True, "method": "media_key", "app": active_title[:48]}
        if is_youtube_focused and _youtube_browser_shortcut(act, active_title):
            return {"ok": True, "method": "youtube_shortcut", "app": active_title[:48]}
        return {"ok": False, "method": "none", "app": ""}

    has_media_win = any(any(h in t.lower() for h in _MEDIA_WINDOW_HINTS) for t in all_titles)
    if not has_media_win:
        return {"ok": False, "method": "none", "app": ""}

    if act in ("play", "pause", "playpause") and any(h in active_title for h in ("youtube", "spotify", "netflix", "vlc", "chrome", "brave", "edge", "firefox")):
        try:
            import pyautogui
            pyautogui.press("space")
            return {"ok": True, "method": "focused_space", "app": active_title[:48]}
        except Exception:
            pass

    if send_media_key(act):
        return {"ok": True, "method": "media_key", "app": active_title[:48]}
    return {"ok": False, "method": "none", "app": ""}


def tab_control(action):
    if action == "next":
        _press("ctrl", "tab")
    elif action == "previous":
        _press("ctrl", "shift", "tab")
    elif action == "close":
        _press("ctrl", "w")


# ========== CORE AUDIO VOLUME / MUTE ==========

def _with_audio_endpoint(fn):
    """Lazy-load comtypes and invoke `fn(IAudioEndpointVolume)` on default speakers."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import POINTER, c_float, c_int, c_uint, c_void_p
    import comtypes
    from comtypes import COMMETHOD, GUID, HRESULT

    clsid_enum = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")

    class IMMDevice(comtypes.IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = [
            COMMETHOD([], HRESULT, "Activate",
                      (["in"], POINTER(GUID), "iid"),
                      (["in"], c_uint, "dwClsCtx"),
                      (["in"], c_void_p, "pActivationParams"),
                      (["out"], POINTER(POINTER(comtypes.IUnknown)), "ppInterface")),
        ]

    class IMMDeviceEnumerator(comtypes.IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = [
            COMMETHOD([], HRESULT, "EnumAudioEndpoints",
                      (["in"], c_int, "dataFlow"),
                      (["in"], c_uint, "dwStateMask"),
                      (["out"], POINTER(c_void_p), "ppDevices")),
            COMMETHOD([], HRESULT, "GetDefaultAudioEndpoint",
                      (["in"], c_int, "dataFlow"),
                      (["in"], c_int, "role"),
                      (["out"], POINTER(POINTER(IMMDevice)), "ppEndpoint")),
        ]

    class IAudioEndpointVolume(comtypes.IUnknown):
        _iid_ = GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")
        _methods_ = [
            COMMETHOD([], HRESULT, "RegisterControlChangeNotify", (["in"], c_void_p, "pNotify")),
            COMMETHOD([], HRESULT, "UnregisterControlChangeNotify", (["in"], c_void_p, "pNotify")),
            COMMETHOD([], HRESULT, "GetChannelCount", (["out"], POINTER(c_uint), "pnChannelCount")),
            COMMETHOD([], HRESULT, "SetMasterVolumeLevel",
                      (["in"], c_float, "fLevelDB"), (["in"], POINTER(GUID), "pguidEventContext")),
            COMMETHOD([], HRESULT, "SetMasterVolumeLevelScalar",
                      (["in"], c_float, "fLevel"), (["in"], POINTER(GUID), "pguidEventContext")),
            COMMETHOD([], HRESULT, "GetMasterVolumeLevel", (["out"], POINTER(c_float), "pfLevelDB")),
            COMMETHOD([], HRESULT, "GetMasterVolumeLevelScalar", (["out"], POINTER(c_float), "pfLevel")),
            COMMETHOD([], HRESULT, "SetChannelVolumeLevel",
                      (["in"], c_uint, "nChannel"), (["in"], c_float, "fLevelDB"),
                      (["in"], POINTER(GUID), "pguidEventContext")),
            COMMETHOD([], HRESULT, "SetChannelVolumeLevelScalar",
                      (["in"], c_uint, "nChannel"), (["in"], c_float, "fLevel"),
                      (["in"], POINTER(GUID), "pguidEventContext")),
            COMMETHOD([], HRESULT, "GetChannelVolumeLevel",
                      (["in"], c_uint, "nChannel"), (["out"], POINTER(c_float), "pfLevelDB")),
            COMMETHOD([], HRESULT, "GetChannelVolumeLevelScalar",
                      (["in"], c_uint, "nChannel"), (["out"], POINTER(c_float), "pfLevel")),
            COMMETHOD([], HRESULT, "SetMute",
                      (["in"], c_int, "bMute"), (["in"], POINTER(GUID), "pguidEventContext")),
            COMMETHOD([], HRESULT, "GetMute", (["out"], POINTER(c_int), "pbMute")),
        ]

    com_init = False
    try:
        try:
            comtypes.CoInitialize()
            com_init = True
        except OSError:
            com_init = False
        enum = comtypes.CoCreateInstance(clsid_enum, interface=IMMDeviceEnumerator)
        dev = enum.GetDefaultAudioEndpoint(0, 1)
        unk = dev.Activate(ctypes.byref(IAudioEndpointVolume._iid_), 23, None)
        vol = unk.QueryInterface(IAudioEndpointVolume)
        return fn(vol)
    finally:
        if com_init:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


def get_system_volume_percent() -> int | None:
    try:
        val = _with_audio_endpoint(lambda vol: int(round(float(vol.GetMasterVolumeLevelScalar()) * 100)))
        if val is not None:
            return max(0, min(100, val))
    except Exception:
        pass
    return None


def set_system_volume_percent(percent: int) -> bool:
    clamped = max(0, min(100, int(percent)))
    try:
        _with_audio_endpoint(lambda vol: vol.SetMasterVolumeLevelScalar(clamped / 100.0, None))
        return True
    except Exception:
        return False


def set_system_mute(mute: bool) -> bool:
    try:
        _with_audio_endpoint(lambda vol: vol.SetMute(1 if mute else 0, None))
        return True
    except Exception:
        return False


def change_volume(percent_step=10):
    cur = get_system_volume_percent()
    if cur is not None and set_system_volume_percent(cur + int(percent_step)):
        return True
    import pyautogui
    steps = max(1, abs(percent_step) // 2)
    key = "volumeup" if percent_step > 0 else "volumedown"
    for _ in range(int(steps)):
        pyautogui.press(key)
        time.sleep(0.05)
    return True


_BT_HFP_MIC_HINTS = (
    "hands-free",
    "handsfree",
    "ag audio",
    "bthhfenum",
    "hfp",
    "headset (",
    "bluetooth",
)


def is_bluetooth_hfp_device_name(name: str) -> bool:
    """True when an audio device name looks like a Bluetooth Hands-Free (HFP) endpoint."""
    low = str(name or "").strip().lower()
    if not low:
        return False
    return any(h in low for h in _BT_HFP_MIC_HINTS)


def get_audio_ducking_preference() -> int | None:
    """Read Windows HKCU\\Software\\Microsoft\\Multimedia\\Audio\\UserDuckingPreference."""
    if os.name != "nt":
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Multimedia\Audio") as k:
            val, _ = winreg.QueryValueEx(k, "UserDuckingPreference")
            return int(val)
    except Exception:
        return None


def ensure_no_audio_ducking() -> bool:
    """Set Windows Communications ducking to 3 ('Do nothing') so mic use never lowers speaker volume/bass."""
    if os.name != "nt":
        return False
    try:
        import winreg
        key_path = r"Software\Microsoft\Multimedia\Audio"
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
            try:
                cur, _ = winreg.QueryValueEx(k, "UserDuckingPreference")
                if int(cur) == 3:
                    return True
            except FileNotFoundError:
                pass
            winreg.SetValueEx(k, "UserDuckingPreference", 0, winreg.REG_DWORD, 3)
            return True
    except Exception:
        return False


# ========== BRIGHTNESS (Windows WMI) ==========

def _get_wmi_brightness() -> int | None:
    if os.name != "nt":
        return None
    try:
        r = _run_ps_hidden(
            "$b = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop | "
            "Select-Object -First 1 -ExpandProperty CurrentBrightness; if ($null -ne $b) { Write-Output $b }"
        )
        out = (r.stdout or "").strip()
        if r.returncode == 0 and out.lstrip("-").isdigit():
            return max(0, min(100, int(out)))
    except Exception:
        pass
    return None


def _set_wmi_brightness(percent: int) -> bool:
    if os.name != "nt":
        return False
    clamped = max(0, min(100, int(percent)))
    try:
        r = _run_ps_hidden(
            f"$m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop | "
            f"Select-Object -First 1; if ($null -eq $m) {{ exit 1 }}; "
            f"Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness -Arguments @{{Timeout=1; Brightness={clamped}}} | Out-Null"
        )
        return r.returncode == 0
    except Exception:
        return False


def set_brightness_level(percent: int) -> dict:
    """Set screen brightness (0-100) via Windows WMI with readback verification."""
    clamped = max(0, min(100, int(percent)))
    if _set_wmi_brightness(clamped):
        time.sleep(0.12)
        actual = _get_wmi_brightness()
        if actual is not None and abs(actual - clamped) <= 2:
            return {"ok": True, "level": actual, "verified": True, "reason": ""}
        if actual is None:
            return {"ok": True, "level": clamped, "verified": False, "reason": ""}
        return {
            "ok": False,
            "level": actual,
            "verified": False,
            "reason": f"Brightness remained at {actual} percent; Windows did not apply {clamped} percent.",
        }
    return {
        "ok": False,
        "level": None,
        "verified": False,
        "reason": "Brightness control is not supported on this display.",
    }


def change_brightness(delta_or_level: int = 10, absolute: bool = False) -> dict:
    """Adjust brightness relatively (delta) or absolutely via Windows WMI."""
    if absolute:
        return set_brightness_level(delta_or_level)
    current = _get_wmi_brightness()
    if current is None:
        return {
            "ok": False,
            "level": None,
            "reason": "Brightness control is not supported on this display.",
        }
    target = max(0, min(100, current + int(delta_or_level)))
    return set_brightness_level(target)


# ========== YOUTUBE SEARCH ==========

def youtube_search_and_open_first(query):
    import pyautogui
    _press("ctrl", "l")
    time.sleep(0.2)
    _type("https://www.youtube.com")
    pyautogui.press("enter")
    time.sleep(3)
    _press("/")
    time.sleep(0.2)
    _type(query)
    pyautogui.press("enter")
    time.sleep(3)
    pyautogui.press("tab")
    time.sleep(0.1)
    pyautogui.press("tab")
    time.sleep(0.1)
    pyautogui.press("enter")


# ========== TYPE MODE ==========

def start_typing_mode(beep_func=None, focus_search=True):
    if focus_search:
        _press("ctrl", "l")
