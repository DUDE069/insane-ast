"""Administrative PC telemetry & safe Windows admin tools (strictly lazy-loaded).

Separates laptop/PC telemetry (CPU/laptop temperature, CPU/RAM load,
top memory-heavy apps, disk space, uptime, Wi-Fi/IP details, Task Manager,
Services, and confirmed process termination) from outdoor weather queries.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import os
import re
import socket
import subprocess
from typing import Any, Callable

import trace_logger

CREATE_NO_WINDOW = 0x08000000

_PROTECTED_PROCESSES = {
    "system", "idle", "registry", "smss.exe", "csrss.exe", "wininit.exe",
    "services.exe", "lsass.exe", "svchost.exe", "dwm.exe", "explorer.exe",
    "audiodg.exe", "python.exe", "pythonw.exe", "powershell.exe", "pwsh.exe",
    "windowsterminal.exe", "cmd.exe", "taskmgr.exe",
}

_TEMP_RE = re.compile(
    r"\b(?:laptop|pc|system|cpu|processor|machine|motherboard)\s+(?:ka\s+)?(?:temp|temperature)\b"
    r"|\b(?:cpu|gpu|laptop)\s+(?:kitna\s+)?garam\b"
    r"|\bcore\s+temp(?:erature)?\b",
    re.IGNORECASE,
)
_USAGE_RE = re.compile(
    r"\b(?:cpu|ram|memory)\s+(?:usage|load|consumption|kitna|kya\s+hai|status)\b"
    r"|\bcpu\s*(?:/|aur|and)\s*ram\b"
    r"|\b(?:kaunsa|which|most)\s+app\b.*\b(?:ram|memory)\b",
    re.IGNORECASE,
)
_DISK_RE = re.compile(
    r"\b(?:c|d|e|f)\s*(?:drive)?\s+(?:mein|me|pe|ki)?\s*(?:kitni\s+)?(?:space|storage|khali|free)\b"
    r"|\bdisk\s+space\b|\bstorage\s+(?:batao|bataiye|kitni|check|status)\b",
    re.IGNORECASE,
)
_STATUS_NET_RE = re.compile(
    r"\b(?:system\s+status|pc\s+status|uptime|kitni\s+der\s+se\s+on|wifi\s+ip|ip\s+address|ip\s+details|network\s+details)\b"
    r"|\bopen\s+(?:task\s+manager|services)\b"
    r"|\b(?:task\s+manager|services)\s+(?:kholo|khol\s+do|kholiye|open)\b",
    re.IGNORECASE,
)
_KILL_HUNG_RE = re.compile(
    r"^(?:force\s+kill|kill\s+hung(?:\s+app)?|end\s+task)\s+(.+)$",
    re.IGNORECASE,
)


def parse_system_admin_intent(text: str) -> dict[str, Any] | None:
    """Detect PC/admin queries before outdoor weather/general web handlers."""
    raw = str(text or "").strip()
    if not raw:
        return None
    low = re.sub(r"\s+", " ", raw).strip().lower()

    m_kill = _KILL_HUNG_RE.match(low)
    if m_kill:
        return {"kind": "kill_process", "target": m_kill.group(1).strip()}

    if _TEMP_RE.search(low):
        return {"kind": "cpu_temp"}

    if "sabse zyada ram" in low or "sabse jyada ram" in low or "most ram" in low or "heavy ram" in low or "top ram" in low:
        return {"kind": "top_ram"}

    if _USAGE_RE.search(low):
        return {"kind": "cpu_ram"}

    if _DISK_RE.search(low):
        m_drv = re.search(r"\b([c-f])\s*(?:drive)?\b", low)
        drive = m_drv.group(1).upper() if m_drv else ""
        return {"kind": "disk_space", "drive": drive}

    if _STATUS_NET_RE.search(low):
        if "task manager" in low:
            return {"kind": "open_tool", "tool": "taskmgr"}
        if "services" in low:
            return {"kind": "open_tool", "tool": "services"}
        if "uptime" in low or "kitni der se" in low:
            return {"kind": "uptime"}
        if "ip" in low or "wifi" in low or "network" in low:
            return {"kind": "network"}
        return {"kind": "system_status"}

    return None


def _run_hidden_ps(cmd: str, timeout: float = 4.0) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": timeout}
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", cmd],
            **kwargs,
        )
        return int(res.returncode), (res.stdout or "").strip(), (res.stderr or "").strip()
    except Exception as exc:
        return 1, "", str(exc)


def read_cpu_temperature_c() -> dict[str, Any]:
    """Read CPU/ACPI thermal zone sensor via Windows WMI; reports restrictions honestly."""
    if os.name != "nt":
        return {"available": False, "temp_c": None, "restricted": False, "reason": "non_windows"}
    ps_script = (
        "$ErrorActionPreference='Stop';"
        "try {"
        "  $tz = Get-CimInstance -Namespace root/WMI -ClassName MSAcpi_ThermalZoneTemperature | Select-Object -First 1;"
        "  if ($tz -and $tz.CurrentTemperature) { "
        "    $c = [math]::Round((($tz.CurrentTemperature / 10.0) - 273.15), 1); "
        "    Write-Output ('OK:' + $c); exit 0 "
        "  }"
        "} catch { "
        "  if ($_.Exception.Message -match 'Access|denied|Privilege|0x80041003') { Write-Output 'RESTRICTED'; exit 0 } "
        "};"
        "try {"
        "  $p = Get-CimInstance -ClassName Win32_PerfFormattedData_Counters_ThermalZoneInformation | Select-Object -First 1;"
        "  if ($p -and $p.Temperature -gt 200) { "
        "    $c = [math]::Round(($p.Temperature - 273.15), 1); "
        "    Write-Output ('OK:' + $c); exit 0 "
        "  }"
        "} catch {};"
        "Write-Output 'UNAVAILABLE'"
    )
    rc, out, err = _run_hidden_ps(ps_script, timeout=4.5)
    if out.startswith("OK:"):
        try:
            val = float(out.split(":", 1)[1].strip())
            if 5.0 <= val <= 125.0:
                return {"available": True, "temp_c": val, "restricted": False, "reason": "wmi"}
        except Exception:
            pass
    if "RESTRICTED" in out or "access" in (err or "").lower() or "denied" in (err or "").lower():
        return {"available": False, "temp_c": None, "restricted": True, "reason": "admin_required"}
    return {"available": False, "temp_c": None, "restricted": False, "reason": "sensor_unavailable"}


def collect_system_telemetry(psutil_mod: Any = None) -> dict[str, Any]:
    """Gather CPU load, RAM %, top memory apps, disk usage, uptime, network, and temp."""
    ps = psutil_mod
    if ps is None:
        import psutil
        ps = psutil

    cpu_pct = float(ps.cpu_percent(interval=0.2))
    vm = ps.virtual_memory()
    ram_pct = float(vm.percent)
    ram_used_gb = round(vm.used / (1024 ** 3), 1)
    ram_total_gb = round(vm.total / (1024 ** 3), 1)

    disks: dict[str, dict[str, float]] = {}
    for letter in ("C", "D", "E"):
        root = f"{letter}:\\"
        if os.path.exists(root):
            try:
                du = ps.disk_usage(root)
                disks[letter] = {
                    "free_gb": round(du.free / (1024 ** 3), 1),
                    "total_gb": round(du.total / (1024 ** 3), 1),
                    "used_pct": float(du.percent),
                }
            except Exception:
                pass

    boot_ts = float(ps.boot_time())
    uptime_secs = max(0, int(datetime.now().timestamp() - boot_ts))
    uptime_str = str(timedelta(seconds=uptime_secs))

    # Top RAM consumers (skip OS idle/System)
    ram_by_app: dict[str, float] = {}
    try:
        for proc in ps.process_iter(["name", "memory_info"]):
            name = str(proc.info.get("name") or "").strip()
            mi = proc.info.get("memory_info")
            if not name or not mi or name.lower() in ("system idle process", "system", "registry"):
                continue
            mb = float(mi.rss) / (1024 ** 2)
            ram_by_app[name] = ram_by_app.get(name, 0.0) + mb
    except Exception:
        pass
    top_apps = sorted(ram_by_app.items(), key=lambda kv: -kv[1])[:3]

    # Network / local IP
    local_ip = "unavailable"
    try:
        local_ip = socket.gethostbyname(socket.gethostname())
    except Exception:
        pass

    return {
        "cpu_pct": round(cpu_pct, 1),
        "ram_pct": round(ram_pct, 1),
        "ram_used_gb": ram_used_gb,
        "ram_total_gb": ram_total_gb,
        "disks": disks,
        "uptime": uptime_str,
        "top_ram_apps": [(n, round(mb, 0)) for n, mb in top_apps],
        "local_ip": local_ip,
    }


def _battery_brief() -> str:
    try:
        import ecosystem_sync
        diag = ecosystem_sync.read_battery_diagnostics()
        if diag.get("has_battery") and diag.get("charge_percent") is not None:
            pct = int(round(float(diag["charge_percent"])))
            return f"battery {pct}% ({diag.get('power_state')})"
    except Exception:
        pass
    return ""


def answer_system_admin(
    parsed: dict[str, Any],
    *,
    lang: str = "en",
    temp_reader: Callable[[], dict[str, Any]] | None = None,
    telemetry_reader: Callable[[], dict[str, Any]] | None = None,
    confirm_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Execute or format administrative telemetry respectfully in Hinglish or English."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    kind = str(parsed.get("kind") or "system_status")
    trace_logger.trace("EXEC_START", f"system_admin:{kind}")

    if kind == "open_tool":
        tool = parsed.get("tool")
        if os.name == "nt":
            try:
                if tool == "taskmgr":
                    subprocess.Popen(["taskmgr"], creationflags=CREATE_NO_WINDOW)
                else:
                    subprocess.Popen(["cmd", "/c", "start", "services.msc"], creationflags=CREATE_NO_WINDOW)
            except Exception as exc:
                msg = f"Admin tool open nahi ho paaya: {exc}" if is_hi else f"Could not open tool: {exc}"
                return {"ok": False, "speech": msg, "tts_text": msg, "kind": kind}
        lbl = "Task Manager" if tool == "taskmgr" else "Services"
        disp = f"Ji Ariyan, {lbl} khol raha hoon." if is_hi else f"Opening {lbl} now."
        tts_txt = f"जी अरियन, {lbl} खोल रहा हूँ।" if is_hi else disp
        return {"ok": True, "speech": disp, "tts_text": tts_txt, "kind": kind}

    if kind == "kill_process":
        target = str(parsed.get("target") or "").strip()
        proc_name = target if target.lower().endswith(".exe") else f"{target}.exe"
        if proc_name.lower() in _PROTECTED_PROCESSES:
            disp = f"Maaf kijiye, {target} ek surakshit system process hai, ise band nahi kar sakte." if is_hi else f"Sorry, {target} is a protected system process."
            return {"ok": False, "speech": disp, "tts_text": disp, "kind": kind}
        if confirm_fn is None or not confirm_fn(f"Force close {proc_name}?"):
            disp = f"Theek hai Ariyan, {target} ko band karne se pehle aapki confirmation chahiye hogi." if is_hi else f"Confirmation cancelled for closing {target}."
            return {"ok": False, "speech": disp, "tts_text": disp, "kind": kind}
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/IM", proc_name, "/T"], capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
        disp = f"Ji Ariyan, {target} process ko band kar diya gaya hai." if is_hi else f"Terminated {target}."
        return {"ok": True, "speech": disp, "tts_text": disp, "kind": kind}

    tel = (telemetry_reader or collect_system_telemetry)()

    if kind == "cpu_temp":
        t_res = (temp_reader or read_cpu_temperature_c)()
        bat = _battery_brief()
        bat_part_hi = f", aur {bat}" if bat else ""
        if t_res.get("available") and t_res.get("temp_c") is not None:
            tc = t_res["temp_c"]
            disp = (
                f"Aapke CPU ka temperature abhi {tc} degree Celsius hai, CPU load {tel['cpu_pct']}% aur RAM {tel['ram_pct']}% pe hai{bat_part_hi}."
                if is_hi else
                f"Your CPU temperature is {tc} degrees Celsius, with CPU load at {tel['cpu_pct']}% and RAM at {tel['ram_pct']}%."
            )
            tts_txt = (
                f"आपके सीपीयू का तापमान अभी {tc} डिग्री सेल्सियस है, सीपीयू लोड {tel['cpu_pct']} परसेंट और रैम {tel['ram_pct']} परसेंट पर है।"
                if is_hi else disp
            )
        else:
            why_hi = (
                "Windows ne bina administrator permission ke thermal sensor access block kiya hua hai"
                if t_res.get("restricted")
                else "is laptop ka CPU thermal sensor abhi WMI ke zariye readable nahi hai"
            )
            why_en = (
                "Windows restricts hardware thermal sensor access without administrator privileges"
                if t_res.get("restricted")
                else "the hardware thermal sensor isn't exposed cleanly through WMI"
            )
            disp = (
                f"Ariyan, {why_hi}. Abhi CPU load {tel['cpu_pct']}%, RAM {tel['ram_pct']}% ({tel['ram_used_gb']}/{tel['ram_total_gb']} GB){bat_part_hi} hai."
                if is_hi else
                f"Ariyan, {why_en}. Right now CPU load is {tel['cpu_pct']}% and RAM is {tel['ram_pct']}%."
            )
            tts_txt = (
                f"अरियन, विंडोज ने बिना एडमिन परमिशन के थर्मल सेंसर ब्लॉक किया हुआ है। अभी सीपीयू लोड {tel['cpu_pct']} परसेंट और रैम {tel['ram_pct']} परसेंट पर है।"
                if is_hi else disp
            )
        return {"ok": True, "speech": disp, "tts_text": tts_txt, "kind": kind, "telemetry": tel, "temp": t_res}

    if kind == "top_ram":
        tops = tel.get("top_ram_apps") or []
        if tops:
            names_txt = ", ".join(f"{n.replace('.exe', '')} ({int(mb)} MB)" for n, mb in tops)
            disp = (
                f"Abhi sabse zyada RAM yeh apps use kar rahe hain: {names_txt}."
                if is_hi else f"Top memory consumers right now are {names_txt}."
            )
            tts_txt = (
                f"अभी सबसे ज़्यादा रैम ये ऐप्स यूज़ कर रहे हैं: {names_txt}।"
                if is_hi else disp
            )
        else:
            disp = "Process memory data abhi read nahi ho paaya." if is_hi else "Could not read process memory list."
            tts_txt = disp
        return {"ok": True, "speech": disp, "tts_text": tts_txt, "kind": kind, "telemetry": tel}

    if kind == "disk_space":
        disks = tel.get("disks") or {}
        req = str(parsed.get("drive") or "").upper()
        if req and req in disks:
            d = disks[req]
            disp = (
                f"Aapki {req} drive mein {d['free_gb']} GB free hai, total {d['total_gb']} GB mein se ({d['used_pct']}% used)."
                if is_hi else
                f"Drive {req} has {d['free_gb']} GB free out of {d['total_gb']} GB ({d['used_pct']}% used)."
            )
            tts_txt = (
                f"आपकी {req} ड्राइव में {d['free_gb']} जीबी खाली है, कुल {d['total_gb']} जीबी में से।"
                if is_hi else disp
            )
        elif disks:
            parts = [f"{k} drive mein {v['free_gb']} GB free" for k, v in disks.items()]
            joined = ", aur ".join(parts)
            disp = f"Aapke system mein {joined} hai." if is_hi else "Free disk space: " + ", ".join(f"{k}: {v['free_gb']} GB free" for k, v in disks.items())
            tts_txt = disp
        else:
            disp = "Drive information read nahi ho paayi." if is_hi else "Could not read drive space."
            tts_txt = disp
        return {"ok": True, "speech": disp, "tts_text": tts_txt, "kind": kind, "telemetry": tel}

    if kind == "uptime":
        disp = f"Aapka laptop {tel['uptime']} se lagatar on hai." if is_hi else f"Your PC has been running for {tel['uptime']}."
        tts_txt = f"आपका लैपटॉप {tel['uptime']} से ऑन है।" if is_hi else disp
        return {"ok": True, "speech": disp, "tts_text": tts_txt, "kind": kind, "telemetry": tel}

    if kind == "network":
        disp = f"Aapka local IP address {tel['local_ip']} hai." if is_hi else f"Your local IP address is {tel['local_ip']}."
        tts_txt = f"आपका लोकल आईपी एड्रेस {tel['local_ip']} है।" if is_hi else disp
        return {"ok": True, "speech": disp, "tts_text": tts_txt, "kind": kind, "telemetry": tel}

    if kind == "cpu_ram":
        disp = (
            f"Abhi aapka CPU load {tel['cpu_pct']}% hai aur RAM {tel['ram_pct']}% ({tel['ram_used_gb']} GB out of {tel['ram_total_gb']} GB) use ho rahi hai."
            if is_hi else
            f"CPU usage is {tel['cpu_pct']}% and RAM usage is {tel['ram_pct']}% ({tel['ram_used_gb']} of {tel['ram_total_gb']} GB)."
        )
        tts_txt = (
            f"अभी आपका सीपीयू लोड {tel['cpu_pct']} परसेंट है और रैम {tel['ram_pct']} परसेंट इस्तेमाल हो रही है।"
            if is_hi else disp
        )
        return {"ok": True, "speech": disp, "tts_text": tts_txt, "kind": kind, "telemetry": tel}

    # Full system_status
    bat = _battery_brief()
    d_str = ", ".join(f"{k}: {v['free_gb']}GB free" for k, v in (tel.get("disks") or {}).items())
    disp = (
        f"System healthy hai Ariyan: CPU {tel['cpu_pct']}%, RAM {tel['ram_pct']}%, {d_str}"
        + (f", aur {bat}." if bat else ".")
        if is_hi else
        f"System status: CPU {tel['cpu_pct']}%, RAM {tel['ram_pct']}%, {d_str}, uptime {tel['uptime']}."
    )
    tts_txt = (
        f"सिस्टम स्टेटस बढ़िया है अरियन। सीपीयू {tel['cpu_pct']} परसेंट और रैम {tel['ram_pct']} परसेंट पर है।"
        if is_hi else disp
    )
    return {"ok": True, "speech": disp, "tts_text": tts_txt, "kind": kind, "telemetry": tel}
