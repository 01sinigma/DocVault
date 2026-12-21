"""Lazy model lifecycle manager with idle TTL auto-unloading and deduplicated registry."""

from __future__ import annotations

from contextlib import contextmanager
import gc
import sys
import threading
import time
from typing import Any, Callable, Iterator


class TTLLazyModel:
    """Thread-safe lazy loader that automatically unloads its model instance after idle TTL."""

    def __init__(
        self,
        name: str,
        loader: Callable[[], Any],
        ttl_seconds: float = 180.0,
        on_unload: Callable[[Any], None] | None = None,
    ) -> None:
        self.name = name
        self._loader = loader
        self._on_unload = on_unload
        self.ttl_seconds = float(ttl_seconds)
        self._lock = threading.Lock()
        self._instance: Any = None
        self._in_use: int = 0
        self._retired: bool = False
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

    def _teardown_instance(self, inst: Any) -> None:
        if self._on_unload is not None:
            try:
                self._on_unload(inst)
            except Exception:
                pass
        elif hasattr(inst, "close") and callable(inst.close):
            try:
                inst.close()
            except Exception:
                pass
        del inst
        gc.collect()
        if "torch" in sys.modules:
            try:
                torch_mod = sys.modules.get("torch")
                if torch_mod is not None and getattr(torch_mod, "cuda", None) is not None and torch_mod.cuda.is_available():
                    torch_mod.cuda.empty_cache()
            except Exception:
                pass

    @contextmanager
    def acquire(self) -> Iterator[Any]:
        """Acquire loaded model instance and pin _in_use across inference."""
        with self._lock:
            if self._instance is None:
                self._instance = self._loader()
            self._in_use += 1
            self.last_used = time.monotonic()
            inst = self._instance
        try:
            yield inst
        finally:
            to_unregister = False
            with self._lock:
                self._in_use = max(0, self._in_use - 1)
                self.last_used = time.monotonic()
                if self._in_use == 0 and self._retired:
                    if self._instance is not None:
                        if self._instance is inst:
                            stale = self._instance
                            self._instance = None
                            self._teardown_instance(stale)
                            to_unregister = True
                    else:
                        to_unregister = True
            if to_unregister:
                unregister_managed_model(self)

    def detach(self) -> bool:
        """Detach active instance so new callers reload immediately; unload now if idle."""
        with self._lock:
            inst = self._instance
            self._instance = None
            self.last_used = 0.0
            idle = self._in_use == 0
            if idle and inst is not None:
                self._teardown_instance(inst)
            return idle

    def retire(self) -> bool:
        """Mark model retired; unload immediately if idle, else keep registered until callers exit."""
        with self._lock:
            self._retired = True
            if self._instance is None:
                return True
            if self._in_use > 0:
                return False
            inst = self._instance
            self._instance = None
            self._teardown_instance(inst)
            return True

    def touch(self) -> None:
        with self._lock:
            self.last_used = time.monotonic()

    def unload_if_idle(self, now: float | None = None, *, force: bool = False) -> bool:
        with self._lock:
            if self._instance is None or self._in_use > 0:
                return False
            cur = time.monotonic() if now is None else now
            if not force and (self.ttl_seconds <= 0 or (cur - self.last_used) < self.ttl_seconds):
                return False
            inst = self._instance
            self._instance = None
            self._teardown_instance(inst)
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
