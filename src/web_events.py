"""Thread-safe SSE event bus, Vault IPC bridge, and debounced Obsidian export scheduler."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from . import obsidian_export
from .crypto_vault import is_manually_locked
from .runtime import get_model_manager
from .vault_ipc import register_ipc_event_listener


_EventItem = tuple[str, dict[str, Any], str]
_EOF_EVENT = "__eof__"
_TERMINAL_STATE_KINDS = frozenset({"system_restarting", "system_shutting_down"})


def _enqueue_drop_oldest(queue: asyncio.Queue[_EventItem], item: _EventItem) -> None:
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        pass


class EventBus:
    """Bounded thread-safe broadcast bus feeding Server-Sent Events (SSE) subscribers."""

    def __init__(self, *, max_queue_size: int = 128, keepalive_sec: float = 20.0) -> None:
        self._lock = threading.Lock()
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[_EventItem]]] = []
        self._max_queue_size = max(1, int(max_queue_size))
        self._keepalive_sec = float(keepalive_sec)
        self._closing = threading.Event()

    def reset(self) -> None:
        self._closing.clear()

    def close_all(self) -> None:
        """Signal all active SSE subscribers to wake up and terminate cleanly."""
        self._closing.set()
        eof_item: _EventItem = (_EOF_EVENT, {}, "")
        with self._lock:
            self._prune_closed_locked()
            subs = list(self._subscribers)
        for loop, queue in subs:
            if loop.is_closed():
                continue
            try:
                loop.call_soon_threadsafe(_enqueue_drop_oldest, queue, eof_item)
            except RuntimeError:
                pass

    def _prune_closed_locked(self) -> None:
        self._subscribers = [(lp, q) for lp, q in self._subscribers if not lp.is_closed()]

    def subscriber_count(self) -> int:
        with self._lock:
            self._prune_closed_locked()
            return len(self._subscribers)

    def has_clients(self) -> bool:
        return self.subscriber_count() > 0

    async def subscribe(
        self,
        event_filter: Callable[[str, dict[str, Any]], bool] | None = None,
    ) -> AsyncIterator[str]:
        if self._closing.is_set():
            return
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[_EventItem] = asyncio.Queue(maxsize=self._max_queue_size)
        sub = (loop, queue)
        with self._lock:
            self._subscribers.append(sub)
        try:
            while not self._closing.is_set():
                try:
                    event_type, data, frame = await asyncio.wait_for(queue.get(), timeout=self._keepalive_sec)
                    if event_type == _EOF_EVENT:
                        break
                    if event_filter is not None and not event_filter(event_type, data):
                        continue
                    yield frame
                    if (
                        event_type == "state_changed"
                        and isinstance(data, dict)
                        and data.get("kind") in _TERMINAL_STATE_KINDS
                    ):
                        break
                except asyncio.TimeoutError:
                    if self._closing.is_set():
                        break
                    yield ": ping\n\n"
        finally:
            with self._lock:
                try:
                    self._subscribers.remove(sub)
                except ValueError:
                    pass

    def publish_sync(self, event_type: str, data: dict[str, Any] | None = None) -> int:
        payload_json = json.dumps(
            data if data is not None else {},
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        parsed = json.loads(payload_json)
        data_copy: dict[str, Any] = parsed if isinstance(parsed, dict) else {}
        frame = f"event: {event_type}\ndata: {payload_json}\n\n"
        item: _EventItem = (event_type, data_copy, frame)
        with self._lock:
            self._prune_closed_locked()
            subs = list(self._subscribers)

        delivered = 0
        stale: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[_EventItem]]] = []
        for sub in subs:
            loop, queue = sub
            if loop.is_closed():
                stale.append(sub)
                continue
            try:
                loop.call_soon_threadsafe(_enqueue_drop_oldest, queue, item)
                delivered += 1
            except RuntimeError:
                stale.append(sub)

        if stale:
            with self._lock:
                for sub in stale:
                    try:
                        self._subscribers.remove(sub)
                    except ValueError:
                        pass
        return delivered


event_bus = EventBus()

_BRIDGE_LOCK = threading.Lock()
_ATTACHED_ROOTS: set[str] = set()

_EXPORT_LOCK = threading.Lock()
_EXPORT_TIMERS: dict[str, threading.Timer] = {}


def _root_key(cfg: Any) -> str:
    return str(Path(cfg.root_dir).resolve())


def attach_ipc_bridge(cfg: Any) -> None:
    """Idempotently connect Vault IPC coordinator change/navigate events to the SSE event bus."""
    rk = _root_key(cfg)
    with _BRIDGE_LOCK:
        if rk in _ATTACHED_ROOTS:
            return
        _ATTACHED_ROOTS.add(rk)

    def _on_ipc_event(event_type: str, payload: dict[str, Any]) -> int:
        mapped = "state_changed" if event_type == "change" else ("navigate" if event_type == "navigate" else str(event_type))
        return event_bus.publish_sync(mapped, payload)

    register_ipc_event_listener(cfg, _on_ipc_event)  # type: ignore[arg-type]


def schedule_obsidian_export(cfg: Any, delay_sec: float = 5.0) -> None:
    """Debounce Obsidian vault exports per vault root so rapid CRUD writes coalesce cleanly."""
    if not getattr(cfg, "auto_export_obsidian", True):
        return
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return

    rk = _root_key(cfg)
    delay = max(0.05, float(delay_sec))
    timer_holder: list[threading.Timer] = []

    def _run() -> None:
        with _EXPORT_LOCK:
            current = _EXPORT_TIMERS.get(rk)
            if timer_holder and current is timer_holder[0]:
                _EXPORT_TIMERS.pop(rk, None)
        if getattr(cfg, "encrypt_vault", False):
            if is_manually_locked(cfg) or not cfg.resolve_master_key():
                return
        try:
            db = get_model_manager().get_db(cfg)
            export_fn = getattr(obsidian_export, "run_export_obsidian_vault", obsidian_export.export_obsidian_vault)
            export_fn(cfg, db, export_plain=False)
        except Exception:
            pass

    with _EXPORT_LOCK:
        prev = _EXPORT_TIMERS.pop(rk, None)
        if prev is not None:
            prev.cancel()
        timer = threading.Timer(delay, _run)
        timer.daemon = True
        timer.name = "dv-obsidian-debounce"
        timer_holder.append(timer)
        _EXPORT_TIMERS[rk] = timer
        timer.start()


def cancel_scheduled_obsidian_exports() -> None:
    """Cancel all pending debounced Obsidian export timers (for clean shutdown)."""
    with _EXPORT_LOCK:
        timers = list(_EXPORT_TIMERS.values())
        _EXPORT_TIMERS.clear()
    for t in timers:
        try:
            t.cancel()
        except Exception:
            pass
