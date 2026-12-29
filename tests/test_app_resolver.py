"""App Resolver gate: multilingual parse + strict 3-tier installed-first resolution.

Dry-run only: never launches any real application or browser.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app_registry as ar  # noqa: E402

CASES = [
    ("open chrome", "chrome", "prefix", "open"),
    ("Brave kholo", "brave", "suffix", "kholo"),
    ("WhatsApp open karo", "whatsapp", "suffix", "open karo"),
    ("Instagram चालू करो", "instagram", "suffix", "चालू करो"),
    ("open nonexistentappxyz", "nonexistentappxyz", "prefix", "open"),
]


def main() -> int:
    print("=" * 68)
    print(" APP RESOLVER TEST (dry-run, no real launches)")
    print("=" * 68)

    results = {}
    for text, canonical, position, trigger in CASES:
        parsed = ar.parse_open_command(text)
        assert parsed is not None, f"not parsed: {text!r}"
        assert parsed["canonical"] == canonical, (text, parsed)
        assert parsed["position"] == position, (text, parsed)
        assert parsed["trigger"] == trigger, (text, parsed)

        t0 = time.perf_counter()
        res = ar.resolve_and_open_app(text, dry_run=True)
        dt = (time.perf_counter() - t0) * 1000.0
        results[text] = res
        print(f"parse OK: {text!r} -> {canonical} | trigger={trigger!r} ({position})")
        print(f"  tier={res['tier']} kind={res['kind']} installed={res['installed']} "
              f"source={res.get('source')} target={res.get('target')!r} "
              f"spoken={res['spoken']!r} [{dt:.1f} ms]")
        assert res["launched"] is False, "dry_run must never launch"

    # Tier 1/2: installed native apps (Chrome + Brave via registry PWA -> Tier 1).
    for text in ("open chrome", "Brave kholo", "Instagram चालू करो"):
        res = results[text]
        assert res["tier"] in (1, 2), res
        assert res["installed"] is True, res
        assert res["spoken"].startswith("Opening "), res
    assert results["open chrome"]["tier"] == 1
    assert results["Brave kholo"]["tier"] == 1
    assert results["Brave kholo"]["spoken"] == "Opening Brave"
    assert results["Instagram चालू करो"]["installed"] is True
    assert results["Instagram चालू करो"]["spoken"] == "Opening Instagram"

    # WhatsApp: native exe if present, otherwise Start Menu / installed Store app.
    wa = results["WhatsApp open karo"]
    assert wa["tier"] in (1, 2), wa
    assert wa["installed"] is True, wa
    assert wa["kind"] in ("exe", "start_menu_lnk", "start_app"), wa
    assert wa["spoken"] == "Opening WhatsApp", wa

    # Unknown app: no installed app and no mapped website -> unresolved Tier 3.
    nx = results["open nonexistentappxyz"]
    assert nx["tier"] == 3 and nx["kind"] == "unresolved", nx
    assert nx["installed"] is False, nx
    assert "couldn't find" in nx["spoken"].lower(), nx

    # Tier 3 website fallback only when no installed app exists.
    fake = "demowebappxyz"
    ar.APP_REGISTRY[fake] = {"web": "https://example.invalid/demo"}
    try:
        t3 = ar.resolve_and_open_app(fake, dry_run=True)
        assert t3["tier"] == 3 and t3["kind"] == "website", t3
        assert t3["installed"] is False and t3["launched"] is False, t3
        assert t3["spoken"] == "Demowebappxyz app isn't installed, opening the website", t3
        print(f"Tier 3 website fallback OK: {t3['spoken']!r} -> {t3['target']}")
    finally:
        ar.APP_REGISTRY.pop(fake, None)

    # Aliases across scripts.
    assert ar.canonicalize_app_name("Whats App") == "whatsapp"
    assert ar.canonicalize_app_name("insta") == "instagram"
    assert ar.canonicalize_app_name("vs code") == "vs code"
    assert ar.canonicalize_app_name("व्हाट्सएप") == "whatsapp"
    assert ar.parse_open_command("Insane, Chrome khol do please bro")["canonical"] == "chrome"

    print("APP_RESOLVER_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
