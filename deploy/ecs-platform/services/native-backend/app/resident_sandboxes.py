"""Bounded, durable keepalive for explicitly retained console-owned gray sandboxes.

No record means no cloud writes. Restart resumes only unexpired, enabled records;
missing instances are never recreated. Stop means stop renewal, not delete.
"""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import time
from gray_provider import GrayError, atomic_json, checked_id, utc


def epoch(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


class ResidentSandboxes:
    def __init__(self, provider, root, *, clock=time.time, interval=30, start_worker=True):
        self.provider, self.root, self.clock = provider, Path(root), clock
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock, self.mutexes = threading.RLock(), {}
        self.records = {}
        self.done = threading.Event()
        for path in self.root.glob("*.json"):
            if path.is_symlink():
                continue
            try:
                record = json.loads(path.read_text())
                sid = checked_id(record["sandbox_id"])
                if path.stem != sid or record.get("hours") not in (1, 4, 8):
                    continue
                epoch(record["deadline_at"])
                self.records[sid] = record
            except (KeyError, ValueError, TypeError, GrayError):
                continue
        self.worker = None
        if start_worker:
            self.worker = threading.Thread(target=self._loop, args=(interval,), daemon=True)
            self.worker.start()

    def _mutex(self, sid):
        with self.lock:
            return self.mutexes.setdefault(sid, threading.RLock())

    def _save(self, record):
        record["updated_at"] = timestamp(self.clock())
        atomic_json(self.root / (record["sandbox_id"] + ".json"), record)

    def _public(self, record):
        value = deepcopy(record)
        value["remaining_seconds"] = max(0, int(epoch(record["deadline_at"]) - self.clock()))
        return value

    def snapshot(self, sid=None):
        if sid is not None:
            checked_id(sid)
        with self.lock:
            if sid is not None:
                record = self.records.get(sid)
                return self._public(record) if record else None
            return {key: self._public(record) for key, record in self.records.items()}

    def list(self):
        return list(self.snapshot().values())

    def set(self, sid, hours):
        checked_id(sid)
        if type(hours) is not int or hours not in (1, 4, 8):
            raise GrayError("invalid_keepalive_hours", 400)
        if self.done.is_set():
            raise GrayError("console_restarting", 503)
        # Read-only fast rejection before recording an authorization. renew()
        # subsequently validates template/build/resources and private ownership.
        box = self.provider.get(sid)
        if (not box.get("owned") or box.get("purpose") != "interactive" or
                not box.get("allowed") or box.get("unsafe") or box.get("state") != "running"):
            raise GrayError("sandbox_not_resident_eligible", 409)
        with self._mutex(sid):
            if self.done.is_set():
                raise GrayError("console_restarting", 503)
            now = self.clock()
            with self.lock:
                record = {"sandbox_id": sid, "hours": hours, "enabled": True,
                          "status": "renewing", "deadline_at": timestamp(now + hours * 3600),
                          "created_at": self.records.get(sid, {}).get("created_at", timestamp(now)),
                          "next_renew_at": timestamp(now), "error": None}
                self.records[sid] = record
                self._save(record)  # Explicit authorization survives process exit.
            self._renew_one(sid, raise_errors=True)
            return self.snapshot(sid)

    def stop(self, sid):
        checked_id(sid)
        with self._mutex(sid), self.lock:
            record = self.records.get(sid)
            if record is None:
                return {"sandbox_id": sid, "enabled": False, "status": "stopped"}
            record.update(enabled=False, status="stopped", next_renew_at=None, stopped_at=timestamp(self.clock()))
            self._save(record)
            return self._public(record)

    def _renew_one(self, sid, raise_errors=False):
        with self._mutex(sid):
            with self.lock:
                record = self.records.get(sid)
                if record is None or not record.get("enabled") or self.done.is_set():
                    return
                deadline = epoch(record["deadline_at"])
                remaining = int(deadline - self.clock())
                if remaining <= 2:
                    record.update(status="expired", enabled=False, next_renew_at=None)
                    self._save(record)
                    return
                record["status"] = "renewing"
                self._save(record)
            try:
                box = self.provider.renew(sid, min(3600, remaining), deadline=deadline)
                now = self.clock()
                end_at = box["end_at"]
                ttl_remaining = max(1, epoch(end_at) - now)
                with self.lock:
                    record.update(status="active", error=None, last_renewed_at=timestamp(now),
                                  end_at=end_at, next_renew_at=timestamp(min(deadline, now + max(1, min(1500, ttl_remaining / 2)))))
                    self._save(record)
            except Exception as exc:
                error = exc.code if isinstance(exc, GrayError) else "resident_renewal_failed"
                terminal = error in ("sandbox_not_found", "resident_deadline_reached",
                    "foreign_sandbox_reuse_forbidden", "sandbox_benchmark_state_unsafe_delete_required",
                    "sandbox_owner_mismatch", "sandbox_template_not_reusable", "sandbox_purpose_not_reusable",
                    "sandbox_resources_mismatch", "sandbox_not_running")
                with self.lock:
                    record.update(status="missing" if error == "sandbox_not_found" else "error",
                                  enabled=not terminal, error=error,
                                  next_renew_at=None if terminal else timestamp(self.clock() + 60))
                    self._save(record)
                if raise_errors:
                    raise GrayError(error, getattr(exc, "status", 502)) from None

    def tick(self):
        with self.lock:
            due = [sid for sid, r in self.records.items() if r.get("enabled") and
                   (epoch(r["deadline_at"]) <= self.clock() + 2 or
                    not r.get("next_renew_at") or epoch(r["next_renew_at"]) <= self.clock())]
        for sid in due:
            if self.done.is_set():
                return
            self._renew_one(sid)

    def _loop(self, interval):
        while not self.done.is_set():
            self.tick()
            self.done.wait(interval)

    def close(self):
        self.done.set()
        if self.worker and self.worker is not threading.current_thread():
            self.worker.join(timeout=1)
