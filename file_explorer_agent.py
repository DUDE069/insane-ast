"""Whole File Explorer search, open/reveal, and code/log/doc analysis (strictly lazy-loaded).

Uses `es.exe` (Everything CLI) when available, else pruned `os.scandir` skipping heavy
build/system directories (`node_modules`, `.git`, `target`, `Windows`, etc.).
Reads text/code/log/CSV/JSON and DOCX (via stdlib zipfile XML) / lightweight PDF
extracts to summarize cleanly through Gemini without eager RAM bloat.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Callable
import xml.etree.ElementTree as ET
import zipfile
import zlib

CREATE_NO_WINDOW = 0x08000000

_SKIP_DIRS = {
    "node_modules", ".git", ".hg", ".svn", "target", "__pycache__", ".venv", "venv",
    "windows", "$recycle.bin", "system volume information", "programdata", "program files",
    "program files (x86)", "appdata", "dist", "build", ".next",
}

_SEARCH_FILE_RE = re.compile(
    r"^(?:file\s+search\s+karo|search\s+file|find\s+file|file\s+dhundo)\s+(.+)$"
    r"|^([c-f])\s*(?:drive)?\s+(?:mein|me|par|pe)\s+(.+?)\s+(?:wala\s+)?file\s+(?:dhundo|search\s+karo|khojo)$"
    r"|^(.+?)\s+(?:ka|ki|wala)?\s*file\s+(?:dhundo|search\s+karo|khojo)$",
    re.IGNORECASE,
)

_OPEN_FILE_RE = re.compile(
    r"^(?:(?:is|iss|that|this)\s+file\s+(?:ko\s+)?(?:kholo|khol\s+do|kholiye|open(?:\s+karo)?)|"
    r"reveal\s+(?:in\s+explorer|this\s+file|file)|open\s+(?:that|this|last)\s+file|"
    r"explorer\s+(?:mein|me)\s+(?:dikhao|kholo))$",
    re.IGNORECASE,
)

_ANALYZE_FILE_RE = re.compile(
    r"^(?:(?:is|iss|this|that)\s+(?:pdf|code|log|text|markdown|md|py|python|json|csv|docx?)?\s*file\s+(?:ko\s+)?(?:analyze|analyse|summarize|read|padh)\s*(?:karke\s+bata(?:o|iye)|kar(?:o|ke)|kijiye)?|"
    r"(?:analyze|analyse|summarize)\s+(?:file\s+)?(.+))$",
    re.IGNORECASE,
)


def parse_file_explorer_intent(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    low = re.sub(r"\s+", " ", raw).strip().strip(".!?")

    if _OPEN_FILE_RE.match(low):
        reveal = "reveal" in low or "explorer" in low
        return {"kind": "reveal" if reveal else "open", "target": ""}

    m_an = _ANALYZE_FILE_RE.match(low)
    if m_an:
        target = (m_an.group(1) or "").strip()
        return {"kind": "analyze", "target": target}

    m_s = _SEARCH_FILE_RE.match(low)
    if m_s:
        if m_s.group(1):
            return {"kind": "search", "query": m_s.group(1).strip(), "drive": ""}
        if m_s.group(2) and m_s.group(3):
            return {"kind": "search", "query": m_s.group(3).strip(), "drive": m_s.group(2).upper()}
        if m_s.group(4):
            q = re.sub(r"\b(?:meri|mera|mere|ek)\b", "", m_s.group(4), flags=re.IGNORECASE).strip()
            return {"kind": "search", "query": q, "drive": ""}

    return None


def _default_search_roots(drive: str = "") -> list[Path]:
    if drive:
        d = Path(f"{drive.upper()}:\\")
        return [d] if d.exists() else []
    roots: list[Path] = []
    home = Path.home()
    for sub in ("Desktop", "Documents", "Downloads"):
        p = home / sub
        if p.is_dir():
            roots.append(p)
    d_root = Path("D:\\")
    if d_root.is_dir():
        roots.append(d_root)
    return roots or [home]


def search_files(
    query: str,
    *,
    drive: str = "",
    roots: list[Path] | None = None,
    limit: int = 5,
    max_dirs: int = 2500,
) -> list[Path]:
    """Search matching files quickly using `es.exe` if available, else pruned `os.scandir`."""
    q = str(query or "").strip().lower()
    if not q:
        return []
    tokens = [t for t in re.split(r"[\s_\-]+", q) if t]

    es_bin = shutil.which("es.exe") or shutil.which("es")
    if es_bin and roots is None:
        try:
            es_q = f"{drive.upper()}:\\ {q}" if drive else q
            kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": 3.5}
            if os.name == "nt":
                kwargs["creationflags"] = CREATE_NO_WINDOW
            r = subprocess.run([es_bin, "-n", str(limit), es_q], **kwargs)
            if r.returncode == 0 and r.stdout:
                hits = [Path(ln.strip()) for ln in r.stdout.splitlines() if ln.strip() and Path(ln.strip()).exists()]
                if hits:
                    return hits[:limit]
        except Exception:
            pass

    scan_roots = roots if roots is not None else _default_search_roots(drive)
    matches: list[tuple[int, float, Path]] = []
    queue = list(scan_roots)
    dirs_visited = 0

    while queue and dirs_visited < max_dirs:
        cur = queue.pop(0)
        dirs_visited += 1
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    name_low = entry.name.lower()
                    if entry.is_dir(follow_symlinks=False):
                        if name_low not in _SKIP_DIRS and not name_low.startswith("."):
                            queue.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        if all(tok in name_low for tok in tokens):
                            try:
                                mtime = entry.stat().st_mtime
                            except Exception:
                                mtime = 0.0
                            exact_bonus = 2 if q in name_low else 1
                            matches.append((exact_bonus, mtime, Path(entry.path)))
        except (PermissionError, OSError):
            continue

    matches.sort(key=lambda item: (-item[0], -item[1]))
    return [m[2] for m in matches[:limit]]


def read_file_excerpt(path: Path, max_chars: int = 8000) -> tuple[str, str]:
    """Read text from code/log/txt/md/json/csv, DOCX XML, or lightweight PDF streams."""
    ext = path.suffix.lower()
    if ext in (".txt", ".md", ".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".csv", ".log", ".toml", ".yaml", ".yml", ".ini", ".env"):
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
            return raw[:max_chars], "text"
        except Exception as exc:
            return f"READ_ERROR:{exc}", "error"

    if ext == ".docx":
        try:
            with zipfile.ZipFile(path, "r") as zf:
                xml_bytes = zf.read("word/document.xml")
            root = ET.fromstring(xml_bytes)
            texts = [el.text for el in root.iter() if el.tag.endswith("}t") and el.text]
            return " ".join(texts)[:max_chars], "docx"
        except Exception as exc:
            return f"READ_ERROR:{exc}", "error"

    if ext == ".pdf":
        try:
            data = path.read_bytes()[:2_000_000]
            # Lightweight pure-stdlib text literal & FlateDecode stream extraction
            chunks: list[str] = []
            for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.DOTALL):
                raw_stream = m.group(1)
                for candidate in (raw_stream,):
                    try:
                        text_bytes = zlib.decompress(candidate)
                    except Exception:
                        text_bytes = candidate
                    for t_match in re.finditer(rb"\(([^()]{2,200})\)\s*Tj", text_bytes):
                        chunks.append(t_match.group(1).decode("latin1", errors="ignore"))
            extracted = re.sub(r"\s+", " ", " ".join(chunks)).strip()
            if extracted:
                return extracted[:max_chars], "pdf"
            return "SCANNED_OR_EMPTY_PDF", "pdf_empty"
        except Exception as exc:
            return f"READ_ERROR:{exc}", "error"

    return f"UNSUPPORTED_EXT:{ext}", "unsupported"


def handle_file_explorer_command(
    raw_cmd: str,
    *,
    lang: str = "en",
    memory: Any = None,
    gemini_brain: Any = None,
    roots_override: list[Path] | None = None,
) -> dict[str, Any] | None:
    parsed = parse_file_explorer_intent(raw_cmd)
    if not parsed:
        return None
    is_hi = str(lang or "").lower() in ("hi", "hinglish")
    kind = parsed["kind"]

    if kind == "search":
        q = str(parsed.get("query") or "")
        drv = str(parsed.get("drive") or "")
        hits = search_files(q, drive=drv, roots=roots_override, limit=5)
        if not hits:
            disp = (
                f"Maaf kijiye Ariyan, '{q}' naam ki koi file nahi mili."
                if is_hi else f"Sorry Ariyan, I couldn't find any file matching {q}."
            )
            return {"ok": False, "speech": disp, "tts_text": disp, "matches": []}
        top = hits[0]
        if memory is not None and hasattr(memory, "set_last_file_path"):
            memory.set_last_file_path(str(top))
        names = ", ".join(h.name for h in hits[:3])
        disp = (
            f"Ji Ariyan, {len(hits)} file mili: {names}. Sabse pehli file {top.parent.name} folder mein hai."
            if is_hi else
            f"Found {len(hits)} matching files: {names}. Top match is in {top.parent}."
        )
        tts_txt = (
            f"जी अरियन, {len(hits)} फाइल मिली: {names}।"
            if is_hi else disp
        )
        return {"ok": True, "speech": disp, "tts_text": tts_txt, "matches": [str(h) for h in hits]}

    # Resolve target path for open/reveal/analyze
    target_str = str(parsed.get("target") or "").strip()
    target_path: Path | None = None
    if target_str:
        cand = Path(target_str)
        if cand.is_file():
            target_path = cand
        else:
            hits = search_files(target_str, roots=roots_override, limit=1)
            if hits:
                target_path = hits[0]
    elif memory is not None and hasattr(memory, "get_last_file_path"):
        last_p = memory.get_last_file_path()
        if last_p and Path(last_p).is_file():
            target_path = Path(last_p)

    if target_path is None:
        disp = (
            "Ariyan, kripya bataiye kaunsi file kholni ya analyze karni hai, ya pehle file search kijiye."
            if is_hi else "Please tell me which file you want to open or analyze."
        )
        return {"ok": False, "speech": disp, "tts_text": disp}

    if memory is not None and hasattr(memory, "set_last_file_path"):
        memory.set_last_file_path(str(target_path))

    if kind in ("open", "reveal"):
        if os.name == "nt":
            try:
                if kind == "reveal":
                    subprocess.Popen(["explorer", f'/select,"{target_path}"'], creationflags=CREATE_NO_WINDOW)
                else:
                    os.startfile(str(target_path))  # type: ignore[attr-defined]
            except Exception as exc:
                msg = f"File open nahi ho paayi: {exc}" if is_hi else f"Could not open file: {exc}"
                return {"ok": False, "speech": msg, "tts_text": msg, "path": str(target_path)}
        disp = (
            f"Ji Ariyan, {target_path.name} {'folder mein dikha' if kind == 'reveal' else 'khol'} raha hoon."
            if is_hi else
            f"{'Revealing' if kind == 'reveal' else 'Opening'} {target_path.name}."
        )
        return {"ok": True, "speech": disp, "tts_text": disp, "path": str(target_path)}

    # kind == "analyze"
    content, ctype = read_file_excerpt(target_path)
    if ctype == "pdf_empty":
        disp = (
            f"Ariyan, {target_path.name} ek scanned ya encrypted PDF lag rahi hai — bina PDF OCR library ke text read nahi ho paaya."
            if is_hi else f"{target_path.name} appears scanned or encrypted, so plain text could not be extracted."
        )
        return {"ok": False, "speech": disp, "tts_text": disp, "path": str(target_path)}
    if ctype in ("error", "unsupported"):
        disp = f"Maaf kijiye, {target_path.name} read nahi ho paayi ({content})." if is_hi else f"Could not read {target_path.name}: {content}."
        return {"ok": False, "speech": disp, "tts_text": disp, "path": str(target_path)}

    summary = ""
    if gemini_brain is not None and getattr(gemini_brain, "available", False) and not getattr(gemini_brain, "_auth_rejected", False):
        prompt = (
            f"Summarize this file ({target_path.name}) respectfully for Ariyan in 2-3 clear spoken sentences (no markdown):\n\n"
            f"{content[:5000]}"
        )
        if is_hi and hasattr(gemini_brain, "chat_bilingual"):
            bi = gemini_brain.chat_bilingual(prompt, lang=lang)
            if bi:
                return {
                    "ok": True,
                    "speech": bi["display"],
                    "tts_text": bi["speech"],
                    "path": str(target_path),
                }
        summary = (gemini_brain.chat(prompt, lang=lang) or "").strip() if hasattr(gemini_brain, "chat") else ""

    if not summary:
        lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
        preview = " ".join(lines[:3])[:180]
        summary = (
            f"Ji Ariyan, {target_path.name} mein {len(content)} characters hain. Shuruat yeh hai: {preview}"
            if is_hi else
            f"{target_path.name} has {len(content)} characters. Beginning: {preview}"
        )
    return {"ok": True, "speech": summary, "tts_text": summary, "path": str(target_path)}
