"""Ecosystem sync: INSANE-NOTES, INSANE-BTY-CHECKER, and Unified Daily Briefing.

Strictly lazy-loaded when queried. Never modifies sibling app folders;
reads INSANE-NOTES from its real disk location (D:\\EvernoteClone\\Data) and
replicates INSANE-BTY-CHECKER's exact health/cycle/power-path diagnostics.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
from typing import Any, Callable
import uuid
import xml.etree.ElementTree as ET

DEFAULT_NOTES_DIR = Path(r"D:\EvernoteClone\Data")
DEFAULT_NOTES_BACKUP = DEFAULT_NOTES_DIR / "notes_backup.json"
DEFAULT_NOTES_DB = DEFAULT_NOTES_DIR / "notes.db"
DEFAULT_NOTES_EXE = Path(r"D:\INSANE-APPS\INSANE-NOTES\INSANE-NOTES.exe")
BTY_NOTCH_PIPE = r"\\.\pipe\battery_health_notch_sync"

_CREATE_NO_WINDOW = 0x08000000
_POWERCFG_TTL_SEC = 1800.0
_powercfg_cache: dict[str, Any] = {"ts": 0.0, "data": None}


# ---------------------------------------------------------------------------
# INSANE-NOTES Sync
# ---------------------------------------------------------------------------

def _is_notes_app_running() -> bool:
    try:
        import psutil
        for proc in psutil.process_iter(["name"]):
            pname = (proc.info.get("name") or "").lower()
            if pname in ("insane-notes.exe", "insane-notes"):
                return True
    except Exception:
        pass
    return False


def _trim_words(text: str, max_len: int = 48) -> str:
    """Trim strictly on word boundaries and drop trailing single-letter fragments."""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if not s:
        return ""
    if len(s) <= max_len:
        words = s.split(" ")
    else:
        cut = s[:max_len].rsplit(" ", 1)[0].strip()
        words = (cut or s[:max_len]).split(" ")
    while len(words) > 1 and len(words[-1].strip(".,!?;:-")) <= 1:
        words.pop()
    return " ".join(words).strip(" .,;:-")


def _strip_md(text: str, max_len: int = 120) -> str:
    s = re.sub(r"```[\s\S]*?```", " ", str(text or ""))
    s = re.sub(r"[#*_`>]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) <= max_len:
        return s
    return _trim_words(s, max_len=max_len)


def _extract_tasks_from_markdown(md: str) -> list[str]:
    tasks: list[str] = []
    for line in str(md or "").splitlines():
        m = re.match(r"^\s*(?:[-*+]|\d+\.)?\s*\[\s*\]\s+(.+)$", line)
        if m:
            item = _strip_md(m.group(1), 90)
            if item:
                tasks.append(item)
    return tasks


def _read_notes_from_json(backup_path: Path) -> list[dict[str, Any]]:
    if not backup_path.is_file():
        return []
    raw = json.loads(backup_path.read_text(encoding="utf-8"))
    notes = raw.get("notes") if isinstance(raw, dict) else None
    if not isinstance(notes, list):
        return []
    return [n for n in notes if isinstance(n, dict)]


def _read_notes_from_sqlite(db_path: Path) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, notebook_id, title, content_markdown, is_pinned, is_favorite, "
            "is_archived, is_deleted, version, created_at, updated_at "
            "FROM notes WHERE is_deleted = 0 ORDER BY is_pinned DESC, updated_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def read_notes_snapshot(
    backup_path: str | Path | None = None,
    db_path: str | Path | None = None,
    limit: int = 5,
    include_archived: bool = False,
) -> dict[str, Any]:
    """Read real notes & checklist tasks from INSANE-NOTES disk storage."""
    b_path = Path(backup_path or os.getenv("INSANE_NOTES_BACKUP_PATH") or DEFAULT_NOTES_BACKUP)
    d_path = Path(db_path or os.getenv("INSANE_NOTES_DB_PATH") or DEFAULT_NOTES_DB)

    source = "none"
    raw_notes: list[dict[str, Any]] = []
    # Prefer whichever store exists and has newer mtime
    has_db = d_path.is_file()
    has_json = b_path.is_file()
    try:
        if has_db and (not has_json or d_path.stat().st_mtime >= b_path.stat().st_mtime):
            raw_notes = _read_notes_from_sqlite(d_path)
            source = str(d_path)
        elif has_json:
            raw_notes = _read_notes_from_json(b_path)
            source = str(b_path)
    except Exception:
        if has_json and source != str(b_path):
            try:
                raw_notes = _read_notes_from_json(b_path)
                source = str(b_path)
            except Exception:
                raw_notes = []

    active: list[dict[str, Any]] = []
    pending_tasks: list[dict[str, str]] = []
    for n in raw_notes:
        if int(n.get("is_deleted") or 0):
            continue
        if not include_archived and int(n.get("is_archived") or 0):
            continue
        title = str(n.get("title") or "Untitled Note").strip() or "Untitled Note"
        md = str(n.get("content_markdown") or "")
        tags = n.get("tags") if isinstance(n.get("tags"), list) else []
        updated_at = int(n.get("updated_at") or n.get("created_at") or 0)
        is_pinned = bool(n.get("is_pinned"))
        is_fav = bool(n.get("is_favorite"))
        tasks = _extract_tasks_from_markdown(md)
        for t in tasks:
            pending_tasks.append({"note_title": title, "task": t})
        # Also treat short notes tagged task/todo/reminder as pending items
        tag_low = {str(tg).lower() for tg in tags}
        if not tasks and (tag_low & {"task", "tasks", "todo", "reminder"} or "task" in title.lower()):
            preview = _strip_md(md, 90) or title
            pending_tasks.append({"note_title": title, "task": preview})

        active.append({
            "id": str(n.get("id") or ""),
            "title": title,
            "preview": _strip_md(md, 100),
            "is_pinned": is_pinned,
            "is_favorite": is_fav,
            "updated_at": updated_at,
            "tags": [str(tg) for tg in tags],
        })

    active.sort(key=lambda item: (1 if item["is_pinned"] else 0, item["updated_at"]), reverse=True)
    return {
        "available": source != "none",
        "source": source,
        "total_active": len(active),
        "pinned_count": sum(1 for a in active if a["is_pinned"]),
        "notes": active[:limit],
        "pending_tasks": pending_tasks[:8],
    }


def format_notes_dual(snapshot: dict[str, Any], lang: str = "en", tasks_focus: bool = False) -> tuple[str, str]:
    """Return (display_text, tts_text) for INSANE-NOTES."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    if not snapshot.get("available"):
        disp = (
            "INSANE Notes ki storage file abhi nahi mili."
            if is_hi else "I couldn't find any INSANE Notes data on disk yet."
        )
        tts_txt = "इंसेन नोट्स की स्टोरेज फाइल अभी नहीं मिली।" if is_hi else disp
        return disp, tts_txt
    tasks = snapshot.get("pending_tasks") or []
    notes = snapshot.get("notes") or []
    total = int(snapshot.get("total_active") or 0)
    if tasks_focus and tasks:
        top = "; ".join(f"{t['task']}" for t in tasks[:3])
        disp = (
            f"Aapke {len(tasks)} pending tasks hain: {top}."
            if is_hi else f"You have {len(tasks)} pending tasks: {top}."
        )
        tts_txt = f"आपके {len(tasks)} पेंडिंग टास्क्स हैं: {top}।" if is_hi else disp
        return disp, tts_txt
    if total == 0 or not notes:
        disp = (
            "Abhi koi active note ya task pending nahi hai."
            if is_hi else "You don't have any active notes or pending tasks right now."
        )
        tts_txt = "अभी कोई एक्टिव नोट या टास्क पेंडिंग नहीं है।" if is_hi else disp
        return disp, tts_txt
    titles = []
    for n in notes[:3]:
        t = n["title"]
        if t.lower() == "untitled note" and n.get("preview"):
            t = _trim_words(n["preview"], max_len=48)
        else:
            t = _trim_words(t, max_len=48)
        if t:
            titles.append(t)
    joined = ", ".join(titles)
    if is_hi:
        extra = f" aur {len(tasks)} pending tasks bhi hain" if tasks else ""
        disp = f"INSANE Notes mein {total} notes hain{extra}. Recent notes: {joined}."
        extra_hi = f" और {len(tasks)} पेंडिंग टास्क्स भी हैं" if tasks else ""
        tts_txt = f"इंसेन नोट्स में {total} नोट्स हैं{extra_hi}। हाल के नोट्स हैं: {joined}।"
        return disp, tts_txt
    extra_en = f" and {len(tasks)} pending tasks" if tasks else ""
    disp_en = f"You have {total} active notes{extra_en}. Most recent: {joined}."
    return disp_en, disp_en


def format_notes_reply(snapshot: dict[str, Any], lang: str = "en", tasks_focus: bool = False) -> str:
    return format_notes_dual(snapshot, lang=lang, tasks_focus=tasks_focus)[0]


def add_quick_note(
    content: str,
    title: str | None = None,
    backup_path: str | Path | None = None,
    is_app_running_fn: Callable[[], bool] | None = None,
    launch_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Safely add a spoken note when lock-safe; otherwise focus INSANE-NOTES."""
    body = str(content or "").strip()
    if not body:
        return {"ok": False, "reason": "empty", "focused": False}

    running = is_app_running_fn() if is_app_running_fn is not None else _is_notes_app_running()
    b_path = Path(backup_path or os.getenv("INSANE_NOTES_BACKUP_PATH") or DEFAULT_NOTES_BACKUP)

    # INSANE-NOTES Tauri app caches dbData in WebView localStorage and overwrites
    # notes_backup.json on every save; never race a live running instance.
    if running:
        if launch_fn is not None and DEFAULT_NOTES_EXE.is_file():
            launch_fn(str(DEFAULT_NOTES_EXE))
        return {
            "ok": False,
            "reason": "app_running",
            "focused": True,
            "content": body,
        }

    now_ms = int(time.time() * 1000)
    note_title = (title or "").strip() or (body[:42] + ("..." if len(body) > 42 else ""))
    new_note = {
        "id": f"note_{uuid.uuid4().hex[:10]}",
        "notebook_id": "nb_default",
        "title": note_title,
        "content_markdown": body,
        "tags": [],
        "is_pinned": 0,
        "is_favorite": 0,
        "is_archived": 0,
        "is_deleted": 0,
        "version": 1,
        "created_at": now_ms,
        "updated_at": now_ms,
    }

    b_path.parent.mkdir(parents=True, exist_ok=True)
    if b_path.is_file():
        data = json.loads(b_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    else:
        data = {
            "notebooks": [{"id": "nb_default", "name": "First Notebook", "is_default": 1, "is_deleted": 0, "created_at": now_ms, "updated_at": now_ms}],
            "tags": [],
            "notes": [],
            "attachments": [],
            "revisions": [],
            "syncMeta": {"last_usn": 1},
        }
    notes_list = data.setdefault("notes", [])
    if not isinstance(notes_list, list):
        notes_list = []
        data["notes"] = notes_list
    notes_list.insert(0, new_note)

    # Atomic replace so partial writes cannot corrupt JSON
    fd, tmp_name = tempfile.mkstemp(prefix="insane_notes_", suffix=".tmp", dir=str(b_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp_name, b_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.remove(tmp_name)
        raise

    return {"ok": True, "note": new_note, "path": str(b_path), "focused": False}


# ---------------------------------------------------------------------------
# INSANE-BTY-CHECKER Sync (exact formulas from metrics.rs / METRICS_AND_FORMULAS.md)
# ---------------------------------------------------------------------------

def compute_health_metrics(
    designed_capacity: int | None,
    full_charged_capacity: int | None,
) -> dict[str, Any]:
    if designed_capacity and full_charged_capacity and designed_capacity > 0 and full_charged_capacity > 0:
        raw = (float(full_charged_capacity) / float(designed_capacity)) * 100.0
        raw_rounded = round(raw, 1)
        visual_rounded = round(max(0.0, min(100.0, raw)), 1)
        wear_rounded = round(max(0.0, 100.0 - raw), 1)
        over_provisioned = raw > 100.0
        if raw >= 80.0:
            category, label = "healthy", "Healthy"
        elif raw >= 60.0:
            category, label = "fair", "Fair"
        else:
            category, label = "replace_soon", "Replace Soon"
        return {
            "raw_health_pct": raw_rounded,
            "visual_health_pct": visual_rounded,
            "wear_level_pct": wear_rounded,
            "over_provisioned": over_provisioned,
            "category": category,
            "status_label": label,
        }
    return {
        "raw_health_pct": None,
        "visual_health_pct": 0.0,
        "wear_level_pct": None,
        "over_provisioned": False,
        "category": "unknown",
        "status_label": "Unknown",
    }


def normalize_cycle_count(
    raw_cycle: int | None,
    wmi_supported: bool = True,
    has_prior_usage: bool = False,
) -> tuple[int | None, str]:
    if raw_cycle is None or raw_cycle >= 0xFFFFFFFF:
        return None, "Not reported by firmware"
    if raw_cycle == 0 and (not wmi_supported or has_prior_usage):
        return None, "Not reported by firmware"
    return int(raw_cycle), str(int(raw_cycle))


def _query_wmi_battery() -> dict[str, Any]:
    ps = (
        "$o = @{"
        "Static=(Get-CimInstance -Namespace root\\wmi -ClassName BatteryStaticData -EA SilentlyContinue | Select-Object -First 1 DeviceName,DesignedCapacity);"
        "Full=(Get-CimInstance -Namespace root\\wmi -ClassName BatteryFullChargedCapacity -EA SilentlyContinue | Select-Object -First 1 FullChargedCapacity);"
        "Cycle=(Get-CimInstance -Namespace root\\wmi -ClassName BatteryCycleCount -EA SilentlyContinue | Select-Object -First 1 CycleCount);"
        "Status=(Get-CimInstance -Namespace root\\wmi -ClassName BatteryStatus -EA SilentlyContinue | Select-Object -First 1 Charging,Discharging,PowerOnline,RemainingCapacity,Voltage,ChargeRate,DischargeRate)"
        "}; $o | ConvertTo-Json -Depth 3"
    )
    kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": 4.0}
    if os.name == "nt":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-NonInteractive", "-Command", ps],
            **kwargs,
        )
        if r.returncode != 0 or not (r.stdout or "").strip():
            return {}
        data = json.loads(r.stdout)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _query_powercfg_static(force: bool = False) -> dict[str, Any]:
    now = time.monotonic()
    if not force and _powercfg_cache["data"] is not None and (now - _powercfg_cache["ts"]) < _POWERCFG_TTL_SEC:
        return dict(_powercfg_cache["data"])

    fd, tmp_xml = tempfile.mkstemp(prefix="insane_bty_", suffix=".xml")
    os.close(fd)
    kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": 7.0}
    if os.name == "nt":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    try:
        r = subprocess.run(
            ["powercfg", "/batteryreport", "/xml", "/output", tmp_xml],
            **kwargs,
        )
        if r.returncode != 0 or not os.path.exists(tmp_xml):
            return {}
        root = ET.parse(tmp_xml).getroot()
        bats = [el for el in root.iter() if el.tag.rsplit("}", 1)[-1] == "Battery"]
        if not bats:
            return {}
        design_sum = 0
        full_sum = 0
        cycle_val: int | None = None
        for b in bats:
            fields = {c.tag.rsplit("}", 1)[-1]: (c.text or "").strip() for c in b}
            d = int(fields["DesignCapacity"]) if fields.get("DesignCapacity", "").isdigit() else 0
            f = int(fields["FullChargeCapacity"]) if fields.get("FullChargeCapacity", "").isdigit() else 0
            if d > 0 and f > 0:
                design_sum += d
                full_sum += f
            if cycle_val is None and fields.get("CycleCount", "").isdigit():
                cycle_val = int(fields["CycleCount"])
        out = {
            "designed_capacity": design_sum or None,
            "full_charged_capacity": full_sum or None,
            "cycle_count": cycle_val,
        }
        _powercfg_cache["ts"] = now
        _powercfg_cache["data"] = dict(out)
        return out
    except Exception:
        return {}
    finally:
        try:
            if os.path.exists(tmp_xml):
                os.remove(tmp_xml)
        except Exception:
            pass


def read_battery_diagnostics(
    psutil_fn: Callable[[], Any] | None = None,
    wmi_fn: Callable[[], dict[str, Any]] | None = None,
    powercfg_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Collect live battery + health metrics matching INSANE-BTY-CHECKER."""
    if psutil_fn is None:
        import psutil
        bat = psutil.sensors_battery()
    else:
        bat = psutil_fn()

    wmi = wmi_fn() if wmi_fn is not None else _query_wmi_battery()
    static = wmi.get("Static") if isinstance(wmi.get("Static"), dict) else {}
    full_wmi = wmi.get("Full") if isinstance(wmi.get("Full"), dict) else {}
    cycle_wmi = wmi.get("Cycle") if isinstance(wmi.get("Cycle"), dict) else {}
    status_wmi = wmi.get("Status") if isinstance(wmi.get("Status"), dict) else {}

    designed = static.get("DesignedCapacity")
    full_cap = full_wmi.get("FullChargedCapacity")
    raw_cycle = cycle_wmi.get("CycleCount")

    if not designed or not full_cap:
        pcfg = powercfg_fn() if powercfg_fn is not None else _query_powercfg_static()
        designed = designed or pcfg.get("designed_capacity")
        full_cap = full_cap or pcfg.get("full_charged_capacity")
        if raw_cycle is None:
            raw_cycle = pcfg.get("cycle_count")

    def _valid_cap(v: Any) -> int | None:
        try:
            iv = int(v)
            return iv if 0 < iv < 0xFFFFFFFF else None
        except Exception:
            return None

    design_mwh = _valid_cap(designed)
    full_mwh = _valid_cap(full_cap)
    health = compute_health_metrics(design_mwh, full_mwh)

    has_prior_wear = bool(design_mwh and full_mwh and full_mwh < design_mwh)
    wmi_cycle_supported = "CycleCount" in cycle_wmi
    try:
        rc_int = int(raw_cycle) if raw_cycle is not None else None
    except Exception:
        rc_int = None
    cycle_num, cycle_display = normalize_cycle_count(
        rc_int, wmi_supported=wmi_cycle_supported, has_prior_usage=has_prior_wear
    )

    charge_pct = round(float(bat.percent), 1) if bat is not None else None
    ac_online = bool(status_wmi.get("PowerOnline")) if "PowerOnline" in status_wmi else (
        bool(bat.power_plugged) if bat is not None else False
    )
    charging = bool(status_wmi.get("Charging")) if "Charging" in status_wmi else (
        bool(bat.power_plugged and bat.percent < 100) if bat is not None else False
    )
    discharging = bool(status_wmi.get("Discharging")) if "Discharging" in status_wmi else (
        bool(bat is not None and not bat.power_plugged)
    )

    if bat is None and not status_wmi and design_mwh is None:
        power_state = "no_battery"
    elif charge_pct is not None and charge_pct <= 10 and not ac_online:
        power_state = "critical"
    elif ac_online and charging and not discharging:
        # Check if rate is zero and battery >= 99% -> AC bypass / full
        charge_rate = int(status_wmi.get("ChargeRate") or 0)
        if charge_pct is not None and charge_pct >= 99 and charge_rate == 0:
            power_state = "ac_bypass"
        else:
            power_state = "charging"
    elif ac_online and not charging and not discharging:
        power_state = "ac_bypass"
    elif discharging:
        power_state = "discharging"
    else:
        power_state = "ac_bypass" if ac_online else "unknown"

    voltage_mv = status_wmi.get("Voltage")
    voltage_v = round(float(voltage_mv) / 1000.0, 2) if voltage_mv and 0 < int(voltage_mv) < 0xFFFFFFFF else None

    return {
        "has_battery": power_state != "no_battery",
        "charge_percent": charge_pct,
        "ac_online": ac_online,
        "charging": charging,
        "discharging": discharging,
        "power_state": power_state,
        "designed_capacity_mwh": design_mwh,
        "full_charged_capacity_mwh": full_mwh,
        "health_pct": health["raw_health_pct"],
        "wear_level_pct": health["wear_level_pct"],
        "status_label": health["status_label"],
        "cycle_count": cycle_num,
        "cycle_count_display": cycle_display,
        "voltage_v": voltage_v,
    }


def push_battery_notch_telemetry(diag: dict[str, Any]) -> None:
    try:
        from notch_bridge import set_assistant_widget
        pct = diag.get("charge_percent")
        if pct is None:
            return
        is_alert = (not diag.get("ac_online") and float(pct) <= 20.0) or (
            diag.get("health_pct") is not None and float(diag["health_pct"]) < 60.0
        )
        set_assistant_widget("thermal", {"battery_pct": int(round(float(pct))), "alert": bool(is_alert)})
    except Exception:
        pass


def format_battery_health_dual(diag: dict[str, Any], lang: str = "en", detailed: bool = False) -> tuple[str, str]:
    """Return (display_text, tts_text) concisely unless detailed specs are requested."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    if not diag.get("has_battery"):
        disp = (
            "Is system mein internal battery detect nahi hui hai."
            if is_hi else "No internal battery was detected on this system."
        )
        tts_txt = "इस सिस्टम में इंटरनल बैटरी डिटेक्ट नहीं हुई है।" if is_hi else disp
        return disp, tts_txt

    pct = diag.get("charge_percent")
    pct_int = int(round(float(pct))) if pct is not None else None
    health = diag.get("health_pct")
    status = diag.get("status_label") or "Unknown"
    state = diag.get("power_state")
    design = diag.get("designed_capacity_mwh")
    full = diag.get("full_charged_capacity_mwh")
    cycles = diag.get("cycle_count")

    if is_hi:
        state_disp = {
            "charging": "aur charging chal rahi hai",
            "ac_bypass": "aur AC bypass power pe chal rahi hai",
            "discharging": "aur battery pe chal raha hai",
            "critical": "aur battery critical hai, turant charger lagao",
        }.get(state, "")
        state_hi = {
            "charging": "और चार्जिंग चल रही है",
            "ac_bypass": "और एसी बायपास पावर पर चल रही है",
            "discharging": "और बैटरी पर चल रहा है",
            "critical": "और बैटरी क्रिटिकल है, तुरंत चार्जर लगाओ",
        }.get(state, "")

        disp_parts: list[str] = []
        tts_parts: list[str] = []
        if pct_int is not None:
            disp_parts.append(f"Battery {pct_int} percent pe hai {state_disp}".strip() + ".")
            tts_parts.append(f"बैटरी {pct_int} परसेंट पर है {state_hi}".strip() + "।")
        if health is not None:
            disp_parts.append(f"Design ke mukable {health} percent health hai ({status}).")
            tts_parts.append(f"डिज़ाइन के मुकाबले {health} परसेंट हेल्थ है।")
        if detailed and design and full:
            disp_parts.append(f"Full charge capacity {full} mWh hai, {design} mWh design capacity mein se.")
            tts_parts.append(f"फुल चार्ज कैपेसिटी {full} मिलिवॉट आवर है।")
        if detailed and cycles is not None:
            disp_parts.append(f"Cycle count {cycles} hai.")
            tts_parts.append(f"साइकिल काउंट {cycles} है।")
        return " ".join(disp_parts), " ".join(tts_parts)

    state_en = {
        "charging": "and charging",
        "ac_bypass": "on AC bypass power",
        "discharging": "and discharging on battery",
        "critical": "and critically low, please plug in",
    }.get(state, "")
    parts_en: list[str] = []
    if pct_int is not None:
        parts_en.append(f"Battery is at {pct_int} percent {state_en}".strip() + ".")
    if health is not None:
        parts_en.append(f"Health is {health} percent ({status}).")
    if detailed and design and full:
        parts_en.append(f"Full charge capacity is {full} out of {design} milliwatt hours.")
    if detailed and cycles is not None:
        parts_en.append(f"Cycle count is {cycles}.")
    joined_en = " ".join(parts_en)
    return joined_en, joined_en


def format_battery_health_reply(diag: dict[str, Any], lang: str = "en", detailed: bool = False) -> str:
    return format_battery_health_dual(diag, lang=lang, detailed=detailed)[0]


# ---------------------------------------------------------------------------
# Unified Context & Daily Briefing Engine
# ---------------------------------------------------------------------------

def _get_recent_notifications_summary() -> dict[str, Any]:
    try:
        from notifier_triage import get_active_listener
        listener = get_active_listener()
        if listener is None:
            return {"active": False, "count": 0, "latest": None}
        recent = list(getattr(listener, "_recent", []))
        latest = recent[-1] if recent else None
        return {"active": True, "count": len(recent), "latest": latest}
    except Exception:
        return {"active": False, "count": 0, "latest": None}


def build_daily_briefing_dual(
    lang: str = "en",
    gemini_brain: Any = None,
    timers_summary: dict[str, Any] | None = None,
    notif_summary: dict[str, Any] | None = None,
    notes_data: dict[str, Any] | None = None,
    battery_data: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Return (display_text, tts_text) aggregating time, timers, notifications, notes, and battery."""
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    now = datetime.now()
    time_str = now.strftime("%I:%M %p").lstrip("0")
    date_str = now.strftime("%A, %d %B")

    if timers_summary is None:
        try:
            import command_handlers as ch
            timers_summary = ch.get_active_timers_alarms_summary()
        except Exception:
            timers_summary = {"timers": 0, "alarms": []}
    if notif_summary is None:
        notif_summary = _get_recent_notifications_summary()
    if notes_data is None:
        notes_data = read_notes_snapshot(limit=3)
    if battery_data is None:
        battery_data = read_battery_diagnostics()

    push_battery_notch_telemetry(battery_data)

    facts = {
        "date": date_str,
        "time": time_str,
        "active_timers": int(timers_summary.get("timers") or 0),
        "active_alarms": timers_summary.get("alarms") or [],
        "notifications_count": int(notif_summary.get("count") or 0),
        "latest_notification": (notif_summary.get("latest") or {}).get("summary", ""),
        "notes_total": int(notes_data.get("total_active") or 0),
        "pending_tasks": [t["task"] for t in (notes_data.get("pending_tasks") or [])[:3]],
        "recent_note_titles": [_trim_words(n["title"], 40) for n in (notes_data.get("notes") or [])[:2]],
        "battery_percent": battery_data.get("charge_percent"),
        "battery_health_pct": battery_data.get("health_pct"),
        "battery_state": battery_data.get("power_state"),
    }

    if gemini_brain is not None and getattr(gemini_brain, "available", False) and not getattr(gemini_brain, "_auth_rejected", False):
        try:
            client = getattr(gemini_brain, "client", None)
            if client is not None:
                model_id = os.getenv("GEMINI_MODEL", "").strip() or getattr(gemini_brain, "model", "gemini-3.5-flash-lite")
                if is_hi:
                    resp = client.models.generate_content(
                        model=model_id,
                        contents=f"Turn this live status snapshot into one smooth 2-3 sentence spoken briefing for Ariyan:\n{json.dumps(facts)}",
                        config={
                            "system_instruction": (
                                "You are Insane, Ariyan's respectful voice assistant. Be concise, natural, and address Ariyan with respectful 'aap' (no bullets, no markdown). "
                                'Return ONLY valid JSON: {"display":"Roman Hinglish ASCII","speech":"Natural Devanagari Hindi with crisp English nouns"}'
                            ),
                            "temperature": 0.45,
                            "max_output_tokens": 240,
                            "response_mime_type": "application/json",
                        },
                    )
                    raw = str(getattr(resp, "text", None) or "").strip()
                    s_idx, e_idx = raw.find("{"), raw.rfind("}")
                    if s_idx >= 0 and e_idx > s_idx:
                        data = json.loads(raw[s_idx : e_idx + 1])
                        disp = re.sub(r"[*_`#]+", "", str(data.get("display") or "")).strip()
                        spch = re.sub(r"[*_`#]+", "", str(data.get("speech") or "")).strip()
                        if disp or spch:
                            return disp or spch, spch or disp
                else:
                    resp = client.models.generate_content(
                        model=model_id,
                        contents=f"Turn this live status snapshot into one smooth 2-3 sentence spoken briefing for Ariyan:\n{json.dumps(facts)}",
                        config={
                            "system_instruction": "You are Insane, Ariyan's respectful voice assistant. Speak in crisp, warm conversational English (no bullets, no markdown).",
                            "temperature": 0.45,
                            "max_output_tokens": 180,
                        },
                    )
                    txt = re.sub(r"[*_`#]+", "", str(getattr(resp, "text", None) or "")).strip()
                    if txt:
                        return txt, txt
        except Exception:
            pass

    bat_pct = facts["battery_percent"]
    bat_hp = facts["battery_health_pct"]
    t_cnt = facts["active_timers"]
    n_cnt = facts["notifications_count"]
    notes_cnt = facts["notes_total"]
    tasks = facts["pending_tasks"]

    if is_hi:
        disp_chunks = [f"Aaj {date_str} hai aur abhi {time_str} baj rahe hain."]
        tts_chunks = [f"आज {date_str} है और अभी {time_str} बज रहे हैं।"]
        if bat_pct is not None:
            pct_i = int(round(float(bat_pct)))
            hp_txt = f", health {bat_hp} percent" if bat_hp is not None else ""
            hp_hi = f", हेल्थ {bat_hp} परसेंट" if bat_hp is not None else ""
            disp_chunks.append(f"Battery {pct_i} percent pe hai{hp_txt}.")
            tts_chunks.append(f"बैटरी {pct_i} परसेंट पर है{hp_hi}।")
        if notes_cnt or tasks:
            task_txt = f", jisme {len(tasks)} pending tasks hain" if tasks else ""
            task_hi = f", जिसमें {len(tasks)} पेंडिंग टास्क्स हैं" if tasks else ""
            disp_chunks.append(f"INSANE Notes mein {notes_cnt} notes hain{task_txt}.")
            tts_chunks.append(f"इंसेन नोट्स में {notes_cnt} नोट्स हैं{task_hi}।")
        if n_cnt:
            disp_chunks.append(f"Aur {n_cnt} recent notifications aaye hain.")
            tts_chunks.append(f"और {n_cnt} नए नोटिफिकेशन आए हैं।")
        if t_cnt or facts["active_alarms"]:
            disp_chunks.append(f"{t_cnt} timer aur {len(facts['active_alarms'])} alarm active hain.")
            tts_chunks.append(f"{t_cnt} टाइमर और {len(facts['active_alarms'])} अलार्म एक्टिव हैं।")
        return " ".join(disp_chunks), " ".join(tts_chunks)

    chunks_en = [f"Today is {date_str} and it's {time_str}."]
    if bat_pct is not None:
        hp_en = f" with {bat_hp} percent health" if bat_hp is not None else ""
        chunks_en.append(f"Your battery is at {int(round(float(bat_pct)))} percent{hp_en}.")
    if notes_cnt or tasks:
        task_en = f" including {len(tasks)} pending tasks" if tasks else ""
        chunks_en.append(f"You have {notes_cnt} active notes{task_en}.")
    if n_cnt:
        chunks_en.append(f"There are {n_cnt} recent notifications.")
    if t_cnt or facts["active_alarms"]:
        chunks_en.append(f"{t_cnt} timer and {len(facts['active_alarms'])} alarm running.")
    joined_en = " ".join(chunks_en)
    return joined_en, joined_en


def build_daily_briefing(
    lang: str = "en",
    gemini_brain: Any = None,
    timers_summary: dict[str, Any] | None = None,
    notif_summary: dict[str, Any] | None = None,
    notes_data: dict[str, Any] | None = None,
    battery_data: dict[str, Any] | None = None,
) -> str:
    return build_daily_briefing_dual(
        lang=lang,
        gemini_brain=gemini_brain,
        timers_summary=timers_summary,
        notif_summary=notif_summary,
        notes_data=notes_data,
        battery_data=battery_data,
    )[0]
