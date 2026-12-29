"""Local ONNX embedding wrapper backed by FastEmbed inside the portable models/ directory."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import gc
import threading
import time
import numpy as np

from .hardware import (
    effective_onnx_providers,
    get_resource_guard,
    provider_head,
    verify_fastembed_provider,
)
from .model_lifecycle import TTLLazyModel


def ensure_model_registered(model_name: str) -> None:
    """Register supported custom ONNX models (e.g. intfloat/multilingual-e5-small) in fastembed."""
    from fastembed import TextEmbedding

    supported = {m.get("model") for m in TextEmbedding.list_supported_models()}
    if model_name in supported:
        return
    if model_name == "intfloat/multilingual-e5-small":
        from fastembed.common.model_description import ModelSource, PoolingType

        try:
            TextEmbedding.add_custom_model(
                model="intfloat/multilingual-e5-small",
                pooling=PoolingType.MEAN,
                normalization=True,
                sources=ModelSource(hf="intfloat/multilingual-e5-small"),
                dim=384,
                model_file="onnx/model.onnx",
                additional_files=[
                    "onnx/tokenizer.json",
                    "onnx/config.json",
                    "onnx/tokenizer_config.json",
                    "onnx/special_tokens_map.json",
                    "onnx/sentencepiece.bpe.model",
                ],
            )
        except ValueError:
            pass


@dataclass
class _BatchRequest:
    items: list[str]
    event: threading.Event
    result: list[np.ndarray] | None = None
    error: BaseException | None = None


class LocalEmbedder:
    """Hardware-aware ONNX embeddings with idle TTL auto-unloading and GPU-to-CPU OOM fallback."""

    def __init__(
        self,
        model_name: str,
        cache_dir: Path,
        ttl_seconds: float = 180.0,
        *,
        providers: list[Any] | None = None,
        threads: int | None = None,
        batch_size: int = 32,
        concurrency: int = 1,
        gpu_oom_fallback: bool = True,
        microbatch_window_ms: float = 20.0,
    ) -> None:
        self.model_name = model_name
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.providers: list[Any] = list(providers) if providers else ["CPUExecutionProvider"]
        self.threads = int(threads) if (threads is not None and int(threads) > 0) else None
        self.batch_size = max(4, int(batch_size or 32))
        self.concurrency = max(1, int(concurrency or 1))
        self.gpu_oom_fallback = bool(gpu_oom_fallback)
        self.microbatch_window_ms = max(0.0, float(microbatch_window_ms))
        self._mb_lock = threading.Lock()
        self._mb_cond = threading.Condition(self._mb_lock)
        self._mb_pending: list[_BatchRequest] = []
        self._mb_active_leaders: int = 0
        self._active_provider = provider_head(self.providers)
        self._lazy = TTLLazyModel(
            name=f"embedder:{model_name}",
            loader=self._load_model,
            ttl_seconds=ttl_seconds,
        )

    @staticmethod
    def _init_fastembed(model_name: str, cache_dir: Path, providers: list[Any], threads: int | None):
        from fastembed import TextEmbedding

        ensure_model_registered(model_name)
        kwargs: dict[str, Any] = {"model_name": model_name, "cache_dir": str(cache_dir)}
        if providers:
            kwargs["providers"] = providers
        if threads is not None and threads > 0:
            kwargs["threads"] = threads
        try:
            return TextEmbedding(**kwargs)
        except TypeError:
            kwargs.pop("threads", None)
            try:
                return TextEmbedding(**kwargs)
            except TypeError:
                kwargs.pop("providers", None)
                return TextEmbedding(**kwargs)

    def _load_model(self):
        eff = effective_onnx_providers(
            self.providers,
            gpu_oom_fallback=self.gpu_oom_fallback,
            guard=get_resource_guard(),
        )
        head = provider_head(eff)
        try:
            model = self._init_fastembed(self.model_name, self.cache_dir, eff, self.threads)
        except Exception as exc:
            if head != "CPUExecutionProvider" and self.gpu_oom_fallback:
                get_resource_guard().record_gpu_oom(f"embedder_init:{exc}", force_open=True)
                self._active_provider = "CPUExecutionProvider"
                return self._init_fastembed(self.model_name, self.cache_dir, ["CPUExecutionProvider"], self.threads)
            raise
        if head != "CPUExecutionProvider" and not verify_fastembed_provider(model, head):
            if hasattr(model, "close") and callable(model.close):
                try:
                    model.close()
                except Exception:
                    pass
            del model
            gc.collect()
            get_resource_guard().record_gpu_oom(f"embedder_silent_cpu_fallback:{head}", force_open=True)
            self._active_provider = "CPUExecutionProvider"
            return self._init_fastembed(self.model_name, self.cache_dir, ["CPUExecutionProvider"], self.threads)
        self._active_provider = head
        return model

    def unload(self) -> bool:
        return self._lazy.unload_if_idle(force=True)

    def _is_e5(self) -> bool:
        return "e5" in self.model_name.lower()

    @staticmethod
    def _embed_items_with_batch(model: Any, items: list[str], batch_size: int) -> list[np.ndarray]:
        try:
            gen = model.embed(items, batch_size=max(1, int(batch_size)))
        except TypeError:
            gen = model.embed(items)
        return [np.asarray(vec, dtype=np.float32) for vec in gen]

    def _run_embed_guarded(self, items: list[str]) -> list[np.ndarray]:
        guard = get_resource_guard()
        pressure = guard.status().get("pressure_level", "normal")
        if pressure in ("high", "critical"):
            cur_batch = max(8, self.batch_size // 2) if self.batch_size >= 8 else max(4, self.batch_size)
        else:
            cur_batch = max(4, self.batch_size)
        with guard.inference_slot(self.concurrency):
            while True:
                try:
                    with self._lazy.acquire() as model:
                        return self._embed_items_with_batch(model, items, cur_batch)
                except Exception as exc:
                    if not (self.gpu_oom_fallback and self._active_provider != "CPUExecutionProvider" and guard.is_oom_error(exc)):
                        raise
                    guard.record_gpu_oom(f"embedder_run:{exc}")
                    gc.collect()
                    if cur_batch > 8 and guard.is_gpu_allowed():
                        cur_batch = max(8, cur_batch // 2)
                        continue
                    guard.record_gpu_oom(f"embedder_fallback:{exc}", force_open=True)
                    self._lazy.detach()
                    self._active_provider = "CPUExecutionProvider"
                    cur_batch = min(cur_batch, 32)
                    with self._lazy.acquire() as model:
                        return self._embed_items_with_batch(model, items, cur_batch)

    def _embed_passages_coalesced(self, items: list[str]) -> list[np.ndarray]:
        if self.microbatch_window_ms <= 0 or len(items) >= self.batch_size:
            return self._run_embed_guarded(items)
        my_req = _BatchRequest(items=items, event=threading.Event())
        max_leaders = max(1, int(self.concurrency))
        max_items = max(self.batch_size * 2, 64)
        is_leader = False
        with self._mb_cond:
            self._mb_pending.append(my_req)
            while not my_req.event.is_set():
                if my_req in self._mb_pending and self._mb_active_leaders < max_leaders:
                    self._mb_active_leaders += 1
                    is_leader = True
                    break
                self._mb_cond.wait(timeout=max(0.01, self.microbatch_window_ms / 1000.0))

        if is_leader:
            batch: list[_BatchRequest] = []
            try:
                with self._mb_cond:
                    queued_items = sum(len(r.items) for r in self._mb_pending)
                active_slots = int(getattr(get_resource_guard(), "active_ingest_slots", 0) or 0)
                if active_slots > 1 and queued_items < self.batch_size:
                    time.sleep(self.microbatch_window_ms / 1000.0)
                with self._mb_cond:
                    if my_req in self._mb_pending:
                        self._mb_pending.remove(my_req)
                        batch.append(my_req)
                        total = len(my_req.items)
                        while self._mb_pending and total + len(self._mb_pending[0].items) <= max_items:
                            req = self._mb_pending.pop(0)
                            batch.append(req)
                            total += len(req.items)
                        if self._mb_pending and self._mb_active_leaders < max_leaders:
                            self._mb_cond.notify_all()
                if batch:
                    combined = [t for r in batch for t in r.items]
                    try:
                        vecs = self._run_embed_guarded(combined)
                        if len(vecs) != len(combined):
                            raise RuntimeError(f"embed_count_mismatch:{len(vecs)}!={len(combined)}")
                        offset = 0
                        with self._mb_cond:
                            for r in batch:
                                end = offset + len(r.items)
                                r.result = vecs[offset:end]
                                offset = end
                                r.event.set()
                            self._mb_cond.notify_all()
                    except Exception as exc:
                        with self._mb_cond:
                            for r in batch:
                                if not r.event.is_set():
                                    r.error = exc
                                    r.event.set()
                            self._mb_cond.notify_all()
            except BaseException as exc:
                with self._mb_cond:
                    for r in batch:
                        if not r.event.is_set():
                            r.error = exc
                            r.event.set()
                    leftover = self._mb_pending
                    self._mb_pending = []
                    for r in leftover:
                        if not r.event.is_set():
                            r.error = exc
                            r.event.set()
                    self._mb_cond.notify_all()
                raise
            finally:
                with self._mb_cond:
                    self._mb_active_leaders = max(0, self._mb_active_leaders - 1)
                    self._mb_cond.notify_all()

        if not my_req.event.is_set():
            with self._mb_cond:
                while not my_req.event.is_set():
                    self._mb_cond.wait(timeout=0.05)
        if my_req.error is not None:
            raise my_req.error
        return my_req.result or []

    def embed_passages(self, texts: Iterable[str]) -> list[np.ndarray]:
        raw_items = [t if (t and t.strip()) else "(пустая страница)" for t in texts]
        if not raw_items:
            return []
        use_e5 = self._is_e5()
        flat_windows: list[str] = []
        spans: list[tuple[int, int]] = []
        for txt in raw_items:
            start_idx = len(flat_windows)
            if len(txt) <= 1300:
                flat_windows.append(f"passage: {txt}" if use_e5 else txt)
            else:
                for offset in (0, 1000, 2000):
                    if offset >= len(txt):
                        break
                    chunk = txt[offset : offset + 1200]
                    flat_windows.append(f"passage: {chunk}" if use_e5 else chunk)
            spans.append((start_idx, len(flat_windows)))

        all_vecs = self._embed_passages_coalesced(flat_windows)
        out: list[np.ndarray] = []
        for s_idx, e_idx in spans:
            if e_idx - s_idx == 1:
                out.append(all_vecs[s_idx])
            else:
                mean_vec = np.mean(np.stack(all_vecs[s_idx:e_idx], axis=0), axis=0).astype(np.float32)
                norm = float(np.linalg.norm(mean_vec))
                out.append((mean_vec / max(norm, 1e-9)).astype(np.float32))
        return out

    def embed_query(self, query: str) -> np.ndarray:
        q_clean = str(query or "")[:1000]
        q = f"query: {q_clean}" if self._is_e5() else q_clean
        return self._run_embed_guarded([q])[0]
