"""Milestone 4 gate: cloud dispatcher against a local HTTP stub server."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cloud_dispatcher import (  # noqa: E402
    CloudDispatcher,
    DEFAULT_QUEUE_PATH,
    admin_tournament_card,
    build_job,
    discord_announce,
)


class StubHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = {"_raw": raw.decode("utf-8", "replace")}
        self.server.records.append({  # type: ignore[attr-defined]
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body,
        })
        status = int(self.server.status_code)  # type: ignore[attr-defined]
        payload = json.dumps({"ok": 200 <= status < 300}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:  # silence test server
        return


def _start_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
    server.records = []  # type: ignore[attr-defined]
    server.status_code = 200  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/webhook"
    return server, url


def _free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def main() -> int:
    assert str(DEFAULT_QUEUE_PATH).replace("\\", "/").endswith("data/pending_cloud_jobs.json")

    # 1. Payload builders + job validation.
    assert discord_announce("Hello world") == {"message": "Hello world"}
    assert discord_announce("Hi", channel="general") == {"message": "Hi", "channel": "general"}
    card = admin_tournament_card("Sunday Cup", prize=500)
    assert card == {"title": "Sunday Cup", "prize": 500}
    for bad in (lambda: discord_announce("  "), lambda: admin_tournament_card("")):
        try:
            bad()
            raise AssertionError("expected ValueError")
        except ValueError:
            pass
    for args in (("", {}), ("x", []), ("discord_announce", {}), ("admin_tournament_card", {"name": " "}),
                 ("custom_event", {})):
        try:
            build_job(args[0], args[1])  # type: ignore[arg-type]
            raise AssertionError(f"expected ValueError for {args}")
        except ValueError:
            pass
    job = build_job("custom_event", {"answer": 42})
    assert job["type"] == "custom_event" and job["payload"] == {"answer": 42} and job["attempts"] == 0
    assert "api_key" not in repr(CloudDispatcher(url="http://x", api_key="super-secret"))
    assert "super-secret" not in repr(CloudDispatcher(url="http://x", api_key="super-secret"))

    server, url = _start_server()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            queue_path = Path(tmp) / "data" / "pending_cloud_jobs.json"

            # 2. Successful dispatch with API key headers + body shape.
            disp = CloudDispatcher(url=url, api_key="test-secret-key", queue_path=queue_path, timeout=3.0)
            result = disp.dispatch("discord_announce", {"message": "Morning report", "channel": "updates"})
            assert result["ok"] and result["sent"] and result["queued"] is False, result
            assert result["job"]["type"] == "discord_announce"
            assert "test-secret-key" not in json.dumps(result)
            assert len(server.records) == 1
            rec = server.records[0]
            assert rec["path"] == "/webhook"
            assert rec["headers"]["authorization"] == "Bearer test-secret-key"
            assert rec["headers"]["x-api-key"] == "test-secret-key"
            assert rec["headers"]["content-type"] == "application/json"
            assert rec["body"]["type"] == "discord_announce"
            assert rec["body"]["payload"] == {"message": "Morning report", "channel": "updates"}
            assert rec["body"]["id"] == result["job"]["id"]
            assert "created_at" in rec["body"]

            # 3. Second job type: admin_tournament_card; no secret in stored queue file.
            res2 = disp.dispatch("admin_tournament_card", admin_tournament_card("Valorant Finals", entrants=16))
            assert res2["ok"] and server.records[1]["body"]["type"] == "admin_tournament_card"
            assert server.records[1]["body"]["payload"]["title"] == "Valorant Finals"
            assert not queue_path.exists() or disp.pending_jobs() == []

            # 4. Server failure -> queued locally -> flush retries successfully.
            server.status_code = 503
            failed = disp.dispatch("custom_event", {"key": "value"})
            assert failed["ok"] is False and failed["queued"] is True and failed["sent"] is False
            assert failed["reason"] == "HTTP 503" and failed["queue_size"] == 1, failed
            queued = disp.pending_jobs()
            assert len(queued) == 1 and queued[0]["type"] == "custom_event"
            assert queued[0]["payload"] == {"key": "value"} and queued[0]["attempts"] == 1
            assert queued[0]["last_error"] == "HTTP 503"
            raw_queue = queue_path.read_text(encoding="utf-8")
            assert "test-secret-key" not in raw_queue
            server.status_code = 200
            flush = disp.flush()
            assert flush["ok"] and flush["sent"] == 1 and flush["remaining"] == 0, flush
            assert disp.pending_jobs() == []
            assert server.records[-1]["body"]["type"] == "custom_event"
            assert server.records[-1]["body"]["payload"] == {"key": "value"}

            # 5. Unreachable worker -> queued; flush with still-bad URL keeps job; fix URL drains it.
            bad_url = f"http://127.0.0.1:{_free_port()}/webhook"
            offline = CloudDispatcher(url=bad_url, api_key="k", queue_path=queue_path, timeout=0.6)
            off_res = offline.dispatch("discord_announce", {"message": "queued while offline"})
            assert off_res["ok"] is False and off_res["queued"] is True and off_res["queue_size"] == 1
            off_flush = offline.flush()
            assert off_flush["ok"] is False and off_flush["failed"] == 1 and off_flush["remaining"] == 1
            assert offline.pending_jobs()[0]["attempts"] == 2  # 1 from dispatch + 1 from flush retry
            offline.url = url
            drained = offline.flush()
            assert drained["ok"] and drained["sent"] == 1 and drained["remaining"] == 0, drained

            # 6. Missing URL -> queued with clear reason, then flush reports failure without network.
            noconf = CloudDispatcher(url="", api_key="", queue_path=queue_path, timeout=0.5)
            nc = noconf.dispatch("discord_announce", {"message": "no url"})
            assert nc["ok"] is False and nc["queued"] is True and "CLOUD_WORKER_URL not configured" in nc["reason"]
            nc_flush = noconf.flush()
            assert nc_flush["failed"] == 1 and nc_flush["remaining"] == 1
            noconf.url = url
            assert noconf.flush()["sent"] == 1

            # 7. Invalid payload rejected without touching queue.
            bad = disp.dispatch("discord_announce", {"message": ""})
            assert bad["ok"] is False and bad["queued"] is False and "requires" in bad["reason"]
            assert disp.pending_jobs() == []

            # 8. Enqueue + flush(limit) preserves unprocessed jobs in order.
            for i in range(3):
                enq = disp.enqueue("custom_event", {"index": i})
                assert enq["ok"] and enq["queue_size"] == i + 1
            limited = disp.flush(limit=1)
            assert limited["sent"] == 1 and limited["remaining"] == 2, limited
            remaining = disp.pending_jobs()
            assert [j["payload"]["index"] for j in remaining] == [1, 2]
            rest = disp.flush()
            assert rest["sent"] == 2 and rest["remaining"] == 0
            assert [r["body"]["payload"]["index"] for r in server.records[-3:]] == [0, 1, 2]

            # 9. HTTP error responses are also queued (e.g., 401) without leaking key.
            server.status_code = 401
            unauthorized = disp.dispatch("discord_announce", {"message": "denied"})
            assert unauthorized["ok"] is False and unauthorized["queued"] is True
            assert unauthorized["reason"] == "HTTP 401"
            assert "test-secret-key" not in json.dumps(unauthorized)
            assert disp.pending_jobs()[0]["last_error"] == "HTTP 401"
            server.status_code = 200
            assert disp.flush()["sent"] == 1

    finally:
        server.shutdown()
        server.server_close()

    print("CLOUD_DISPATCHER_PASS", {
        "job_types": ["discord_announce", "admin_tournament_card", "custom_event"],
        "retry_queue": True,
        "flush_limit": True,
        "secret_not_leaked": True,
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
