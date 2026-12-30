"""Unit tests for real wpndatabase.db toast monitoring, Hinglish speech, dedup, mute, and recall."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import notifier_triage as nt  # noqa: E402


def _make_toast_xml(title: str, body: str) -> bytes:
    xml = (
        "<toast>"
        "<visual><binding template=\"ToastGeneric\">"
        f"<text>{title}</text>"
        f"<text>{body}</text>"
        "</binding></visual>"
        "</toast>"
    )
    return xml.encode("utf-8")


def _create_wpn_db(db_path: Path, wal_mode: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    if wal_mode:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE NotificationHandler ("
        "RecordId INTEGER PRIMARY KEY, "
        "PrimaryId TEXT)"
    )
    conn.execute(
        "CREATE TABLE Notification ("
        "Id INTEGER PRIMARY KEY, "
        "HandlerId INTEGER, "
        "Type TEXT, "
        "Payload BLOB, "
        "ArrivalTime INTEGER)"
    )
    conn.executemany(
        "INSERT INTO NotificationHandler (RecordId, PrimaryId) VALUES (?, ?)",
        [
            (1, "5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"),
            (2, "Instagram"),
            (3, "electron.app.Antigravity"),
            (4, "Microsoft.YourPhone_8wekyb3d8bbwe!App"),
        ],
    )
    conn.commit()
    return conn


def test_parse_toast_xml_and_wpndatabase_flow() -> None:
    sender, body = nt.parse_toast_payload(
        _make_toast_xml("KV Goalpara", "Kal subah 8 baje practice hai")
    )
    assert sender == "KV Goalpara"
    assert "practice hai" in body

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "wpndatabase.db"
        conn = _create_wpn_db(db_path, wal_mode=True)
        try:
            # Historical row inserted BEFORE listener.start() — must be skipped.
            conn.execute(
                "INSERT INTO Notification (Id, HandlerId, Type, Payload, ArrivalTime) VALUES (?, ?, ?, ?, ?)",
                (10, 1, "toast", _make_toast_xml("Old Chat", "Old historical message"), 100),
            )
            # Non-toast badge row — should never be spoken.
            conn.execute(
                "INSERT INTO Notification (Id, HandlerId, Type, Payload, ArrivalTime) VALUES (?, ?, ?, ?, ?)",
                (11, 4, "badge", b"<badge value='1'/>", 101),
            )
            conn.commit()

            spoken: list[str] = []
            notch_msgs: list[str] = []
            fake_clock = [1000.0]

            listener = nt.NotificationTriageListener(
                speak_fn=spoken.append,
                require_bluetooth=False,
                poll_interval=30.0,
                db_path=db_path,
                language="hinglish",
                mute_instagram=False,
                notch_status_fn=notch_msgs.append,
                can_announce_fn=lambda: True,
                dedup_window_sec=15.0,
                clock_fn=lambda: fake_clock[0],
            )
            assert listener.start() is True
            try:
                assert spoken == [], "Historical notification must not speak"

                # Unchanged DB -> zero extra SQL queries.
                q_before = listener.sql_query_count
                assert listener.poll_once() == 0
                assert listener.sql_query_count == q_before

                # 1) New WhatsApp toast (KV Goalpara)
                conn.execute(
                    "INSERT INTO Notification (Id, HandlerId, Type, Payload, ArrivalTime) VALUES (?, ?, ?, ?, ?)",
                    (12, 1, "toast", _make_toast_xml("KV Goalpara", "Practice timing updated"), 200),
                )
                conn.commit()
                time.sleep(0.02)
                assert listener.poll_once() == 1
                assert len(spoken) == 1
                assert spoken[-1] == "Ariyan, WhatsApp pe KV Goalpara chat se naya message aaya hai: Practice timing updated"
                assert notch_msgs[-1].startswith("WA:") and len(notch_msgs[-1]) <= 12

                # 2) Duplicate WhatsApp toast with DIFFERENT Notification.Id within 15s -> suppressed
                fake_clock[0] += 9.0
                conn.execute(
                    "INSERT INTO Notification (Id, HandlerId, Type, Payload, ArrivalTime) VALUES (?, ?, ?, ?, ?)",
                    (13, 1, "toast", _make_toast_xml("KV Goalpara", "Practice timing updated"), 205),
                )
                conn.commit()
                listener.poll_once()
                assert len(spoken) == 1, f"Expected 15s dedup, got: {spoken}"

                # 3) After both the 15s general dedup and the 30s WhatsApp dedup windows expire,
                #    same content speaks again. Clock: 1009 + 22 = 1031 (31s since first at 1000),
                #    which is also past the 8s speech rate limit.
                fake_clock[0] += 22.0
                conn.execute(
                    "INSERT INTO Notification (Id, HandlerId, Type, Payload, ArrivalTime) VALUES (?, ?, ?, ?, ?)",
                    (14, 1, "toast", _make_toast_xml("KV Goalpara", "Practice timing updated"), 221),
                )
                conn.commit()
                listener.poll_once()
                assert len(spoken) == 2

                # 4) Coding Agent completion toast (distinct alert: advance past 8s speech rate limit)
                fake_clock[0] += 9.0
                conn.execute(
                    "INSERT INTO Notification (Id, HandlerId, Type, Payload, ArrivalTime) VALUES (?, ?, ?, ?, ?)",
                    (15, 3, "toast", _make_toast_xml("Antigravity", "Build and tests finished"), 225),
                )
                conn.commit()
                listener.poll_once()
                assert len(spoken) == 3
                assert spoken[-1] == "Tumhare coding agent ka kaam complete ho gaya hai, check karna hai?"
                assert notch_msgs[-1] == "Coder Done" and len(notch_msgs[-1]) <= 12

                # 5) Instagram reel like toast (distinct alert: advance past 8s speech rate limit)
                fake_clock[0] += 9.0
                conn.execute(
                    "INSERT INTO Notification (Id, HandlerId, Type, Payload, ArrivalTime) VALUES (?, ?, ?, ?, ?)",
                    (16, 2, "toast", _make_toast_xml("alex_07", "liked your reel"), 230),
                )
                conn.commit()
                listener.poll_once()
                assert len(spoken) == 4
                assert spoken[-1] == "Instagram pe kisi ne aapki reel like ki hai"
                assert len(notch_msgs[-1]) <= 12

                # 6) Muted Instagram toggle
                listener.mute_instagram = True
                res_muted = listener.ingest_notification("Instagram", "rohan", "liked your reel", notif_id=999)
                assert res_muted["speak"] is False
                assert len(spoken) == 4

                assert listener.last_notification()["sender"] == "rohan"
            finally:
                listener.stop()
        finally:
            conn.close()


def test_duplicate_generic_whatsapp_summary_suppressed_within_30s() -> None:
    """Duplicate generic 'WhatsApp' summary toast within 30s is deduped (1 spoken, not 2)."""
    spoken: list[str] = []
    fake_clock = [1000.0]
    listener = nt.NotificationTriageListener(
        speak_fn=spoken.append,
        require_bluetooth=False,
        language="hinglish",
        clock_fn=lambda: fake_clock[0],
        dedup_window_sec=15.0,
    )
    try:
        first = listener.ingest_notification(
            "WhatsApp",
            "WhatsApp",
            "KV Goalpara: Practice timing updated",
            notif_id=1,
        )
        assert first["spoken"] is True
        assert len(spoken) == 1

        # Past the 15s general dedup and 8s speech rate limit, but still inside
        # the 30s WhatsApp dedup window -> duplicate must be suppressed.
        fake_clock[0] += 16.0
        second = listener.ingest_notification(
            "WhatsApp",
            "WhatsApp",
            "KV Goalpara: Practice timing updated",
            notif_id=2,
        )
        assert second["category"] == "duplicate"
        assert second["speak"] is False
        assert len(spoken) == 1, f"Expected 30s WhatsApp dedup (1 spoken), got: {spoken}"
    finally:
        listener.stop()


def test_ring_buffer_and_voice_recall_commands() -> None:
    import ai_assistant as ai
    import command_handlers as ch

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "wpn_recall.db"
        conn = _create_wpn_db(db_path, wal_mode=False)
        conn.close()

        spoken: list[str] = []
        listener = nt.NotificationTriageListener(
            speak_fn=lambda _: None,
            require_bluetooth=False,
            db_path=db_path,
            language="hinglish",
        )
        assert listener.start() is True
        orig_speak = ai.speak
        try:
            ai.speak = lambda text, mode="normal": spoken.append(str(text))

            # Empty ring buffer recall
            ai.handle_command("koi naya notification hai", detected_lang="hinglish")
            assert spoken[-1] == "Startup ke baad se koi naya notification nahi aaya hai."

            ai.handle_command("read my last notification", detected_lang="en")
            assert spoken[-1] == "No new notifications have arrived since startup."

            # Feed 12 unique WhatsApp messages -> ring buffer keeps last 10
            for idx in range(1, 13):
                listener.ingest_notification("WhatsApp", f"Chat {idx}", f"Hello {idx}", notif_id=idx)
            recent = listener.recent_notifications()
            assert len(recent) == 10
            assert recent[0]["sender"] == "Chat 3"
            assert recent[-1]["sender"] == "Chat 12"

            # Recall phrases hit latest entry cleanly
            for phrase in (
                "read my last notification",
                "last notification padho",
                "koi naya notification hai",
            ):
                assert ch.is_notification_recall_command(phrase) is True
                assert ai.is_auto_pass(phrase) is True
                ai.handle_command(phrase, detected_lang="hinglish")
                assert "Chat 12" in spoken[-1] and "Hello 12" in spoken[-1]

            # Ensure multi-step app + notification intent STILL routes to DesktopEngine
            assert ch.is_multistep_desktop_intent("open instagram and check notifications") is True
        finally:
            ai.speak = orig_speak
            listener.stop()


def test_env_defaults_for_triage() -> None:
    env_map = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k, v = s.split("=", 1)
            env_map[k.strip()] = v.strip()
    assert env_map.get("TRIAGE_NOTIFICATIONS") == "true"
    assert env_map.get("TRIAGE_ONLY_ON_BLUETOOTH") == "false"
    assert env_map.get("TRIAGE_LANGUAGE") == "hinglish"


def main() -> int:
    test_parse_toast_xml_and_wpndatabase_flow()
    test_duplicate_generic_whatsapp_summary_suppressed_within_30s()
    test_ring_buffer_and_voice_recall_commands()
    test_env_defaults_for_triage()
    print("[PASS] test_notifier_triage: all wpndatabase/Hinglish/dedup/recall tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
