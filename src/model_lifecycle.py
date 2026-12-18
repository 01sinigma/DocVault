"""Lazy model lifecycle manager with idle TTL auto-unloading and deduplicated registry."""

from __future__ import annotations

import gc
import threading
import time
from typing import Any, Callable


class TTLLazyModel:
    """Thread-safe lazy loader that automatically unloads its model instance after idle TTL."""

    def __init__(self, name: str, loader: Callable[[], Any], ttl_seconds: float = 180.0) -> None:
        self.name = name
        self._loader = loader
        self.ttl_seconds = float(ttl_seconds)
        self._lock = threading.Lock()
        self._instance: Any = None
        self.last_used: float = 0.0
        register_managed_model(self)

    @property
    def is_loaded(self) -> bool:
        return self._instance is not None

    def get(self) -> Any:
        with self._lock:
            if self._instance is None:
                self._instance = self._loader()
            self.last_used = time.monotonic()
            return self._instance

    def touch(self) -> None:
        self.last_used = time.monotonic()

    def unload_if_idle(self, now: float | None = None, *, force: bool = False) -> bool:
        with self._lock:
            if self._instance is None:
                return False
            cur = time.monotonic() if now is None else now
            if not force and (self.ttl_seconds <= 0 or (cur - self.last_used) < self.ttl_seconds):
                return False
            self._instance = None
            gc.collect()
            return True


_REGISTRY_LOCK = threading.Lock()
_REGISTRY: list[TTLLazyModel] = []
_REAPER_STARTED = False


def register_managed_model(model: TTLLazyModel) -> None:
    global _REAPER_STARTED
    with _REGISTRY_LOCK:
        # Replace existing entry with same model name if inactive to prevent unbounded registry growth
        for i, existing in enumerate(_REGISTRY):
            if existing is model:
                return
            if existing.name == model.name and not existing.is_loaded:
                _REGISTRY[i] = model
                break
        else:
            _REGISTRY.append(model)
        if not _REAPER_STARTED:
            _REAPER_STARTED = True
            t = threading.Thread(target=_reaper_loop, name="pdh-model-ttl-reaper", daemon=True)
            t.start()


def unregister_managed_model(model: TTLLazyModel) -> None:
    with _REGISTRY_LOCK:
        try:
            _REGISTRY.remove(model)
        except ValueError:
            pass


def _reaper_loop() -> None:
    while True:
        time.sleep(30.0)
        try:
            unload_idle_models(force=False)
        except Exception:
            pass


def unload_idle_models(force: bool = False) -> list[str]:
    now = time.monotonic()
    unloaded: list[str] = []
    with _REGISTRY_LOCK:
        items = list(_REGISTRY)
    for m in items:
        if m.unload_if_idle(now=now, force=force):
            unloaded.append(m.name)
    return unloaded


def get_loaded_models_status() -> list[dict[str, Any]]:
    now = time.monotonic()
    with _REGISTRY_LOCK:
        items = list(_REGISTRY)
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for m in items:
        if m.name in seen and not m.is_loaded:
            continue
        seen.add(m.name)
        out.append(
            {
                "name": m.name,
                "loaded": m.is_loaded,
                "ttl_sec": m.ttl_seconds,
                "idle_sec": round(max(0.0, now - m.last_used), 1) if m.is_loaded and m.last_used else 0.0,
            }
        )
    return out
