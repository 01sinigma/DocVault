"""Local ONNX embedding wrapper backed by FastEmbed inside the portable models/ directory."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

import gc
import numpy as np

from .hardware import get_resource_guard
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
    ) -> None:
        self.model_name = model_name
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.providers: list[Any] = list(providers) if providers else ["CPUExecutionProvider"]
        self.threads = int(threads) if (threads is not None and int(threads) > 0) else None
        self.batch_size = max(4, int(batch_size or 32))
        self.concurrency = max(1, int(concurrency or 1))
        self.gpu_oom_fallback = bool(gpu_oom_fallback)
        self._active_provider = self._provider_head(self.providers)
        self._lazy = TTLLazyModel(
            name=f"embedder:{model_name}",
            loader=self._load_model,
            ttl_seconds=ttl_seconds,
        )

    @staticmethod
    def _provider_head(providers: list[Any]) -> str:
        if not providers:
            return "CPUExecutionProvider"
        first = providers[0]
        return str(first[0] if isinstance(first, (tuple, list)) else first)

    def _effective_providers(self) -> list[Any]:
        if self._provider_head(self.providers) == "CPUExecutionProvider":
            return ["CPUExecutionProvider"]
        if not get_resource_guard().is_gpu_allowed():
            return ["CPUExecutionProvider"]
        return list(self.providers)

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
        eff = self._effective_providers()
        head = self._provider_head(eff)
        try:
            model = self._init_fastembed(self.model_name, self.cache_dir, eff, self.threads)
            self._active_provider = head
            return model
        except Exception as exc:
            if head != "CPUExecutionProvider" and self.gpu_oom_fallback:
                get_resource_guard().record_gpu_oom(f"embedder_init:{exc}", force_open=True)
                self._active_provider = "CPUExecutionProvider"
                return self._init_fastembed(self.model_name, self.cache_dir, ["CPUExecutionProvider"], self.threads)
            raise

    def _get_model(self):
        return self._lazy.get()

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
                    self.unload()
                    self._active_provider = "CPUExecutionProvider"
                    cur_batch = min(cur_batch, 32)
                    with self._lazy.acquire() as model:
                        return self._embed_items_with_batch(model, items, cur_batch)

    def embed_passages(self, texts: Iterable[str]) -> list[np.ndarray]:
        items = [t if t.strip() else "(пустая страница)" for t in texts]
        if not items:
            return []
        if self._is_e5():
            items = [f"passage: {t[:2200]}" for t in items]
        else:
            items = [t[:2200] for t in items]
        return self._run_embed_guarded(items)

    def embed_query(self, query: str) -> np.ndarray:
        q_clean = str(query or "")[:1000]
        q = f"query: {q_clean}" if self._is_e5() else q_clean
        return self._run_embed_guarded([q])[0]
