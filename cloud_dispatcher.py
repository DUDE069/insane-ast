"""Stdlib-only cloud job dispatcher with a persistent local retry queue.

Reads CLOUD_WORKER_URL and CLOUD_WORKER_API_KEY from the environment / .env
(never logs or returns the API key). Jobs are POSTed as JSON:

    {"id": "...", "type": "discord_announce", "payload": {...}, "created_at": "..."}

Failed jobs are stored in data/pending_cloud_jobs.json and retried by flush().
Job types: discord_announce, admin_tournament_card, or any generic custom type.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MODULE_DIR = Path(__file__).resolve().parent
DEFAULT_QUEUE_PATH = MODULE_DIR / "data" / "pending_cloud_jobs.json"

KNOWN_JOB_TYPES = ("discord_announce", "admin_tournament_card")


def _load_dotenv_if_available() -> None:
    try:
        from dotenv import load_dotenv  # optional; project normally has python-dotenv
        load_dotenv(MODULE_DIR / ".env")
    except Exception:
        pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_job_id() -> str:
    return f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"


def discord_announce(message: str, **extra: Any) -> dict[str, Any]:
    """Payload builder for a Discord announcement job."""
    text = str(message or "").strip()
    if not text:
        raise ValueError("discord_announce requires a non-empty message")
    payload: dict[str, Any] = {"message": text}
    payload.update(extra)
    return payload


def admin_tournament_card(title: str, **extra: Any) -> dict[str, Any]:
    """Payload builder for an admin tournament card job."""
    name = str(title or extra.get("name") or "").strip()
    if not name:
        raise ValueError("admin_tournament_card requires a title")
    payload: dict[str, Any] = {"title": name}
    payload.update(extra)
    return payload


def build_job(job_type: str, payload: dict[str, Any] | None = None,
              job_id: str | None = None) -> dict[str, Any]:
    """Validate and shape a job; preserves caller payload for known types."""
    if not isinstance(job_type, str) or not job_type.strip():
        raise ValueError("job_type must be a non-empty string")
    jt = job_type.strip().lower()
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object (dict)")
    if jt == "discord_announce":
        message = payload.get("message", payload.get("content", ""))
        if not str(message or "").strip():
            raise ValueError("discord_announce payload requires 'message' or 'content'")
    elif jt == "admin_tournament_card":
        title = payload.get("title", payload.get("name", ""))
        if not str(title or "").strip():
            raise ValueError("admin_tournament_card payload requires 'title' or 'name'")
    elif not payload:
        raise ValueError("payload must not be empty for generic jobs")
    return {
        "id": job_id or _new_job_id(),
        "type": jt,
        "payload": payload,
        "created_at": _utc_now(),
        "attempts": 0,
        "last_error": "",
    }


class CloudDispatcher:
    """POST jobs to a cloud worker; queue failures locally for later retry."""

    def __init__(
        self,
        url: str | None = None,
        api_key: str | None = None,
        queue_path: str | os.PathLike[str] | None = None,
        timeout: float = 10.0,
        load_env: bool = True,
    ) -> None:
        if load_env:
            _load_dotenv_if_available()
        self.url: str = (
            os.getenv("CLOUD_WORKER_URL", "") if url is None else url
        ).strip()
        self._api_key: str = (
            os.getenv("CLOUD_WORKER_API_KEY", "") if api_key is None else api_key
        ).strip()
        self.timeout = float(timeout)
        self.queue_path = (
            DEFAULT_QUEUE_PATH if queue_path is None else Path(queue_path)
        )
        self._lock = threading.RLock()

    def __repr__(self) -> str:  # never expose the API key
        return f"CloudDispatcher(url={self.url!r}, queue_path={str(self.queue_path)!r})"

    # ---------- persistent queue ----------
    def pending_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._read_queue()

    def _read_queue(self) -> list[dict[str, Any]]:
        try:
            if not self.queue_path.exists():
                return []
            raw = self.queue_path.read_text(encoding="utf-8").strip()
            if not raw:
                return []
            data = json.loads(raw)
            if isinstance(data, list):
                return [j for j in data if isinstance(j, dict)]
            return []
        except Exception:
            return []

    def _write_queue(self, jobs: list[dict[str, Any]]) -> None:
        self.queue_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.queue_path.with_name(self.queue_path.name + ".tmp")
        tmp.write_text(json.dumps(jobs, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.queue_path)

    def _enqueue_locked(self, job: dict[str, Any], error: str) -> tuple[dict[str, Any], int]:
        queue = self._read_queue()
        stored = dict(job)
        stored["attempts"] = int(stored.get("attempts", 0)) + 1
        stored["last_error"] = str(error or "dispatch failed")[:300]
        stored["last_attempt_at"] = _utc_now()
        replaced = False
        for i, existing in enumerate(queue):
            if existing.get("id") == stored.get("id"):
                queue[i] = stored
                replaced = True
                break
        if not replaced:
            queue.append(stored)
        self._write_queue(queue)
        return stored, len(queue)

    # ---------- transport ----------
    def _post(self, job: dict[str, Any]) -> dict[str, Any]:
        if not self.url:
            return {"ok": False, "error": "CLOUD_WORKER_URL not configured"}
        if not (self.url.startswith("http://") or self.url.startswith("https://")):
            return {"ok": False, "error": "CLOUD_WORKER_URL must start with http:// or https://"}
        body = json.dumps({
            "id": job.get("id", ""),
            "type": job.get("type", ""),
            "payload": job.get("payload", {}),
            "created_at": job.get("created_at", _utc_now()),
        }, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "INSANE-CloudDispatcher/1.0",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
            headers["X-API-Key"] = self._api_key
        request = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status = int(getattr(response, "status", 200) or 200)
                text = response.read(4096).decode("utf-8", "replace")
                if 200 <= status < 300:
                    return {"ok": True, "status": status, "response": text[:500]}
                return {"ok": False, "status": status, "error": f"HTTP {status}"}
        except urllib.error.HTTPError as exc:
            return {"ok": False, "status": int(exc.code), "error": f"HTTP {exc.code}"}
        except Exception as exc:  # URLError, timeout, DNS, etc.
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}

    # ---------- public API ----------
    def dispatch(self, job_type: str, payload: dict[str, Any] | None = None,
                 job: dict[str, Any] | None = None) -> dict[str, Any]:
        """Try to send a job now; on any failure persist it to the retry queue."""
        try:
            job = dict(job) if job is not None else build_job(job_type, payload)
        except ValueError as exc:
            return {"ok": False, "sent": False, "queued": False, "reason": str(exc)}

        with self._lock:
            result = self._post(job)
            if result.get("ok"):
                return {
                    "ok": True, "sent": True, "queued": False,
                    "job": job, "status": result.get("status", 200),
                    "response": result.get("response", ""),
                }
            error = str(result.get("error", "dispatch failed"))
            stored, size = self._enqueue_locked(job, error)
            return {
                "ok": False, "sent": False, "queued": True,
                "job": stored, "reason": error, "queue_size": size,
            }

    def enqueue(self, job_type: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Queue a job without attempting network delivery."""
        job = build_job(job_type, payload)
        with self._lock:
            stored, size = self._enqueue_locked(job, "queued locally (not attempted)")
            return {"ok": True, "queued": True, "job": stored, "queue_size": size}

    def flush(self, limit: int | None = None) -> dict[str, Any]:
        """Retry queued jobs in order; successful ones leave the queue."""
        with self._lock:
            queue = self._read_queue()
            total = len(queue)
            if total == 0:
                return {"ok": True, "sent": 0, "failed": 0, "remaining": 0,
                        "attempted": 0, "errors": []}
            if limit is None or int(limit) <= 0:
                take = total
            else:
                take = min(total, int(limit))
            sent = 0
            failed = 0
            remaining: list[dict[str, Any]] = []
            errors: list[str] = []
            for index, job in enumerate(queue):
                if index >= take:
                    remaining.append(job)
                    continue
                result = self._post(job)
                if result.get("ok"):
                    sent += 1
                    continue
                failed += 1
                updated = dict(job)
                updated["attempts"] = int(updated.get("attempts", 0)) + 1
                updated["last_error"] = str(result.get("error", "dispatch failed"))[:300]
                updated["last_attempt_at"] = _utc_now()
                remaining.append(updated)
                errors.append(f"{job.get('type', '?')}: {updated['last_error']}")
            self._write_queue(remaining)
            return {
                "ok": failed == 0,
                "sent": sent,
                "failed": failed,
                "remaining": len(remaining),
                "attempted": take,
                "errors": errors[:5],
            }


def dispatch_job(job_type: str, payload: dict[str, Any] | None = None,
                 **dispatcher_kwargs: Any) -> dict[str, Any]:
    """Convenience one-shot dispatch using environment configuration."""
    return CloudDispatcher(**dispatcher_kwargs).dispatch(job_type, payload)


def _cli() -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="INSANE cloud dispatcher")
    parser.add_argument("--type", dest="job_type", default="", help="job type")
    parser.add_argument("--payload", default="{}", help="JSON object payload (or @file.json)")
    parser.add_argument("--message", default="", help="discord_announce message shorthand")
    parser.add_argument("--title", default="", help="admin_tournament_card title shorthand")
    parser.add_argument("--flush", action="store_true", help="retry queued jobs")
    parser.add_argument("--limit", type=int, default=0, help="max queued jobs to retry")
    args = parser.parse_args()

    dispatcher = CloudDispatcher()
    if args.flush:
        summary = dispatcher.flush(limit=args.limit or None)
    else:
        payload_text = args.payload or "{}"
        if payload_text.startswith("@"):
            try:
                payload_text = Path(payload_text[1:]).read_text(encoding="utf-8")
            except OSError as exc:
                print(json.dumps({"ok": False, "reason": f"cannot read payload: {exc}"}))
                return 2
        try:
            payload = json.loads(payload_text) if payload_text.strip() else {}
        except json.JSONDecodeError as exc:
            print(json.dumps({"ok": False, "reason": f"invalid JSON payload: {exc}"}))
            return 2
        if not isinstance(payload, dict):
            print(json.dumps({"ok": False, "reason": "payload must be a JSON object"}))
            return 2
        job_type = args.job_type
        if args.message:
            job_type = job_type or "discord_announce"
            payload = discord_announce(args.message, **payload)
        if args.title:
            job_type = job_type or "admin_tournament_card"
            payload = admin_tournament_card(args.title, **payload)
        if not job_type:
            print(json.dumps({"ok": False, "reason": "--type is required (or --flush)"}))
            return 2
        summary = dispatcher.dispatch(job_type, payload)
    print(json.dumps(summary, ensure_ascii=False, default=str))
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
