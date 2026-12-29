"""Thread-safe background job runner with bounded history and SSE progress notifications."""

from __future__ import annotations

import concurrent.futures
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from .web_events import event_bus

_FINISHED_STATUSES = {"done", "error", "cancelled"}
_STALLED_IDLE_SEC = 180.0


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso_ts(raw: Any) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _enrich_snapshot(job: dict[str, Any]) -> dict[str, Any]:
    snap = dict(job)
    now_ts = datetime.now(timezone.utc).timestamp()
    start_ts = _parse_iso_ts(snap.get("started_at") or snap.get("created_at"))
    upd_ts = _parse_iso_ts(snap.get("updated_at") or snap.get("created_at"))
    elapsed = max(0, int(now_ts - start_ts)) if start_ts is not None else 0
    idle = max(0, int(now_ts - upd_ts)) if upd_ts is not None else 0
    snap["elapsed_sec"] = elapsed
    snap["idle_sec"] = idle
    snap["stalled"] = bool(snap.get("status") == "running" and idle > _STALLED_IDLE_SEC)
    return snap


class JobManager:
    """Background ThreadPoolExecutor job manager emitting SSE progress and completion events."""

    def __init__(self, *, max_workers: int = 2, max_finished: int = 50) -> None:
        self._lock = threading.Lock()
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="dv-job")
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancel_flags: dict[str, threading.Event] = {}
        self._cancel_callbacks: dict[str, Callable[[], None]] = {}
        self._max_finished = max(1, int(max_finished))
        self._rejecting_new = False

    def _prune_locked(self) -> None:
        finished_ids = [jid for jid, job in self._jobs.items() if job.get("status") in _FINISHED_STATUSES]
        excess = len(finished_ids) - self._max_finished
        if excess > 0:
            for jid in finished_ids[:excess]:
                self._jobs.pop(jid, None)
                self._cancel_flags.pop(jid, None)
                self._cancel_callbacks.pop(jid, None)

    def submit(
        self,
        kind: str,
        fn: Callable[[str], Any],
        *,
        total: int = 0,
        label: str = "",
        on_cancel: Callable[[], None] | None = None,
    ) -> str:
        job_id = uuid.uuid4().hex[:12]
        now = _utc_now()
        snapshot: dict[str, Any] = {
            "job_id": job_id,
            "kind": str(kind),
            "label": str(label or kind),
            "status": "queued",
            "phase": "queued",
            "current": 0,
            "total": max(0, int(total)),
            "detail": "",
            "error": None,
            "result": None,
            "created_at": now,
            "started_at": "",
            "updated_at": now,
        }
        with self._lock:
            if self._rejecting_new:
                raise RuntimeError("Server is restarting")
            self._jobs[job_id] = snapshot
            self._cancel_flags[job_id] = threading.Event()
            if on_cancel is not None:
                self._cancel_callbacks[job_id] = on_cancel
            self._prune_locked()
            initial_copy = dict(snapshot)

        event_bus.publish_sync("job_progress", initial_copy)

        def _run() -> None:
            cancel_cb: Callable[[], None] | None = None
            with self._lock:
                job = self._jobs.get(job_id)
                flag = self._cancel_flags.get(job_id)
                if job is None or (flag is not None and flag.is_set()) or job.get("status") == "cancelled":
                    cancel_cb = self._cancel_callbacks.pop(job_id, None)
                    cancelled_early = True
                else:
                    self._cancel_callbacks.pop(job_id, None)
                    job["status"] = "running"
                    job["phase"] = "running"
                    ts_now = _utc_now()
                    job["started_at"] = ts_now
                    job["updated_at"] = ts_now
                    running_copy = _enrich_snapshot(job)
                    cancelled_early = False
            if cancelled_early:
                if cancel_cb is not None:
                    try:
                        cancel_cb()
                    except Exception:
                        pass
                return
            event_bus.publish_sync("job_progress", running_copy)

            final_copy: dict[str, Any] | None = None
            try:
                res = fn(job_id)
                with self._lock:
                    job = self._jobs.get(job_id)
                    flag = self._cancel_flags.get(job_id)
                    if job is not None:
                        cancelled = bool(flag is not None and flag.is_set())
                        job["status"] = "cancelled" if cancelled else "done"
                        job["phase"] = job["status"]
                        job["result"] = res
                        if not cancelled and int(job["total"]) > 0 and int(job["current"]) < int(job["total"]):
                            job["current"] = int(job["total"])
                        job["updated_at"] = _utc_now()
                        self._prune_locked()
                        final_copy = dict(job)
            except Exception as exc:
                with self._lock:
                    job = self._jobs.get(job_id)
                    flag = self._cancel_flags.get(job_id)
                    if job is not None:
                        cancelled = bool(flag is not None and flag.is_set())
                        job["status"] = "cancelled" if cancelled else "error"
                        job["phase"] = job["status"]
                        job["error"] = f"{type(exc).__name__}: {exc}"
                        job["updated_at"] = _utc_now()
                        self._prune_locked()
                        final_copy = dict(job)

            if final_copy is not None:
                event_bus.publish_sync("job_progress", final_copy)
                event_bus.publish_sync("state_changed", {"kind": str(kind), "job_id": job_id})

        self._executor.submit(_run)
        return job_id

    def update(
        self,
        job_id: str,
        *,
        phase: str | None = None,
        current: int | None = None,
        total: int | None = None,
        detail: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if phase is not None:
                job["phase"] = str(phase)
            if current is not None:
                job["current"] = max(0, int(current))
            if total is not None:
                job["total"] = max(0, int(total))
            if detail is not None:
                job["detail"] = str(detail)
            job["updated_at"] = _utc_now()
            snap = dict(job)
        event_bus.publish_sync("job_progress", snap)
        return snap

    def cancel(self, job_id: str) -> bool:
        emit_state = False
        kind = ""
        snap: dict[str, Any] | None = None
        cancel_cb: Callable[[], None] | None = None
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.get("status") in _FINISHED_STATUSES:
                return False
            flag = self._cancel_flags.get(job_id)
            if flag is not None:
                flag.set()
            if job.get("status") == "queued":
                job["status"] = "cancelled"
                job["phase"] = "cancelled"
                emit_state = True
                kind = str(job.get("kind") or "")
                cancel_cb = self._cancel_callbacks.pop(job_id, None)
                self._prune_locked()
            job["updated_at"] = _utc_now()
            snap = dict(job)
        if cancel_cb is not None:
            try:
                cancel_cb()
            except Exception:
                pass
        if snap is not None:
            event_bus.publish_sync("job_progress", snap)
            if emit_state:
                event_bus.publish_sync("state_changed", {"kind": kind, "job_id": job_id})
        return True

    def is_cancelled(self, job_id: str) -> bool:
        with self._lock:
            flag = self._cancel_flags.get(job_id)
            return bool(flag is not None and flag.is_set())

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return _enrich_snapshot(job) if job is not None else None

    def list_jobs(self, limit: int = 30) -> list[dict[str, Any]]:
        lim = max(1, int(limit))
        with self._lock:
            return [_enrich_snapshot(j) for j in reversed(list(self._jobs.values()))][:lim]

    def force_reset_active(self, *, stalled_only: bool = False) -> int:
        """Mark active (or only stalled) jobs cancelled and signal cancel flags to unblock UI/restart."""
        reset_snaps: list[dict[str, Any]] = []
        cancel_cbs: list[Callable[[], None]] = []
        with self._lock:
            for jid, job in list(self._jobs.items()):
                if job.get("status") not in {"queued", "running"}:
                    continue
                enriched = _enrich_snapshot(job)
                if stalled_only and not enriched.get("stalled"):
                    continue
                flag = self._cancel_flags.get(jid)
                if flag is not None:
                    flag.set()
                cb = self._cancel_callbacks.pop(jid, None)
                if cb is not None:
                    cancel_cbs.append(cb)
                job["status"] = "cancelled"
                job["phase"] = "cancelled"
                job["detail"] = "force_reset"
                job["updated_at"] = _utc_now()
                reset_snaps.append(_enrich_snapshot(job))
            if reset_snaps:
                self._prune_locked()
        for cb in cancel_cbs:
            try:
                cb()
            except Exception:
                pass
        for snap in reset_snaps:
            event_bus.publish_sync("job_progress", snap)
        if reset_snaps:
            event_bus.publish_sync("state_changed", {"kind": "jobs_reset", "count": len(reset_snaps)})
        return len(reset_snaps)

    def has_active_jobs(self) -> bool:
        with self._lock:
            return any(job.get("status") in {"queued", "running"} for job in self._jobs.values())

    def reject_new_jobs(self) -> None:
        with self._lock:
            self._rejecting_new = True

    def shutdown(self, *, wait: bool = False) -> None:
        self._executor.shutdown(wait=wait)


job_manager = JobManager()
