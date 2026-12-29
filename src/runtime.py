"""Shared singleton runtime & model pool preventing duplicate ONNX sessions and registry leaks."""

from __future__ import annotations

import threading
from typing import Any

from .config import HarnessConfig
from .crypto_vault import refresh_active_vault_session, resolve_runtime_db_path
from .db import HarnessDB
from .embedder import LocalEmbedder
from .hardware import get_compute_plan
from .model_lifecycle import unregister_managed_model
from .ner_extractor import OptionalGLiNER
from .parser import DocumentParser
from .reranker import LocalReranker


def _dispose_model(inst: Any) -> None:
    lazy = getattr(inst, "_lazy", None) or getattr(inst, "_lazy_parser", None)
    unloaded = True
    if lazy is not None and hasattr(lazy, "retire") and callable(lazy.retire):
        try:
            unloaded = bool(lazy.retire())
        except Exception:
            unloaded = False
    elif hasattr(inst, "unload") and callable(inst.unload):
        try:
            res = inst.unload()
            unloaded = True if res is None else bool(res)
        except Exception:
            unloaded = False
    elif lazy is not None:
        try:
            unloaded = bool(lazy.unload_if_idle(force=True))
        except Exception:
            unloaded = False
    if lazy is not None and unloaded:
        unregister_managed_model(lazy)
    if unloaded and hasattr(inst, "close") and callable(inst.close):
        try:
            inst.close()
        except Exception:
            pass


class ModelManager:
    """Thread-safe singleton cache for heavy CPU/GPU models keyed by model path and compute plan."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._embedders: dict[tuple[Any, ...], LocalEmbedder] = {}
        self._parsers: dict[tuple[Any, ...], DocumentParser] = {}
        self._rerankers: dict[tuple[Any, ...], LocalReranker] = {}
        self._ners: dict[tuple[Any, ...], OptionalGLiNER] = {}
        self._dbs: dict[str, HarnessDB] = {}

    def get_db(self, cfg: HarnessConfig) -> HarnessDB:
        runtime_path = resolve_runtime_db_path(cfg)
        key = str(runtime_path.resolve())
        with self._lock:
            inst = self._dbs.get(key)
            if (
                inst is None
                or inst.db_path != runtime_path
                or inst.embedding_dim != int(cfg.embedding_dimensions)
            ):
                inst = HarnessDB(runtime_path, embedding_dim=cfg.embedding_dimensions)
                self._dbs[key] = inst
            return inst

    def invalidate_db(self) -> None:
        with self._lock:
            self._dbs.clear()

    def _evict_slot(self, store: dict[tuple[Any, ...], Any], slot_prefix: tuple[Any, ...], keep_key: tuple[Any, ...]) -> None:
        stale_keys = [k for k in store if k != keep_key and k[: len(slot_prefix)] == slot_prefix]
        for sk in stale_keys:
            _dispose_model(store.pop(sk))

    def get_embedder(self, cfg: HarnessConfig) -> LocalEmbedder:
        plan = get_compute_plan(cfg)
        slot = (cfg.embedding_model_name, str(cfg.embedder_cache_dir.resolve()))
        key = (
            *slot,
            plan.onnx_provider_name,
            plan.onnx_threads,
            plan.embed_batch_size,
            plan.embed_concurrency,
            plan.vram_limit_mb,
            plan.gpu_oom_fallback,
        )
        with self._lock:
            inst = self._embedders.get(key)
            if inst is None:
                self._evict_slot(self._embedders, slot, key)
                inst = LocalEmbedder(
                    model_name=cfg.embedding_model_name,
                    cache_dir=cfg.embedder_cache_dir,
                    ttl_seconds=cfg.model_idle_ttl_sec,
                    providers=plan.onnx_providers,
                    threads=plan.onnx_threads,
                    batch_size=plan.embed_batch_size,
                    concurrency=plan.embed_concurrency,
                    gpu_oom_fallback=plan.gpu_oom_fallback,
                )
                self._embedders[key] = inst
            return inst

    def get_parser(self, cfg: HarnessConfig) -> DocumentParser:
        plan = get_compute_plan(cfg)
        slot = (
            cfg.ocr_backend,
            str(cfg.ocria_cache_dir.resolve()),
            int(cfg.max_pages),
            int(cfg.min_chars_per_page),
            bool(cfg.apple_vision_enabled),
            bool(cfg.preserve_better_native_text),
            bool(cfg.detect_repetition_loops),
            bool(cfg.extract_pdf_exhibits),
        )
        key = (
            *slot,
            plan.ocr_pool_size,
            plan.ocr_workers,
            plan.parse_timeout_sec,
        )
        with self._lock:
            inst = self._parsers.get(key)
            if inst is None:
                self._evict_slot(self._parsers, slot, key)
                inst = DocumentParser(
                    backend=cfg.ocr_backend,
                    cache_dir=cfg.ocria_cache_dir,
                    max_pages=cfg.max_pages,
                    min_chars_per_page=cfg.min_chars_per_page,
                    ttl_seconds=cfg.model_idle_ttl_sec,
                    num_workers=plan.ocr_workers,
                    pool_size=plan.ocr_pool_size if plan.ocr_pool_size > 0 else None,
                    parse_timeout=plan.parse_timeout_sec,
                    apple_vision_enabled=cfg.apple_vision_enabled,
                    preserve_better_native_text=cfg.preserve_better_native_text,
                    detect_repetition_loops=cfg.detect_repetition_loops,
                    extract_pdf_exhibits_enabled=cfg.extract_pdf_exhibits,
                    logs_dir=cfg.logs_dir,
                    audio_cfg=cfg,
                )
                self._parsers[key] = inst
            inst.logs_dir = cfg.logs_dir
            inst.audio_cfg = cfg
            return inst

    def get_reranker(self, cfg: HarnessConfig) -> LocalReranker:
        plan = get_compute_plan(cfg)
        allow_remote = bool(cfg.raw.get("reranker", {}).get("allow_remote", False))
        providers = plan.onnx_providers if plan.reranker_on_gpu else ["CPUExecutionProvider"]
        provider_name = plan.onnx_provider_name if plan.reranker_on_gpu else "CPUExecutionProvider"
        slot = (
            bool(cfg.reranker_enabled),
            cfg.reranker_backend,
            cfg.reranker_model_name,
            str(cfg.reranker_cache_dir.resolve()),
            cfg.reranker_llama_url,
            allow_remote,
        )
        key = (
            *slot,
            provider_name,
            plan.onnx_threads,
            plan.rerank_batch_size,
            plan.embed_concurrency,
            plan.vram_limit_mb,
            plan.gpu_oom_fallback,
        )
        with self._lock:
            inst = self._rerankers.get(key)
            if inst is None:
                self._evict_slot(self._rerankers, slot, key)
                inst = LocalReranker(
                    enabled=cfg.reranker_enabled,
                    backend=cfg.reranker_backend,
                    model_name=cfg.reranker_model_name,
                    cache_dir=cfg.reranker_cache_dir,
                    llama_url=cfg.reranker_llama_url,
                    ttl_seconds=cfg.model_idle_ttl_sec,
                    allow_download=False,
                    allow_remote=allow_remote,
                    providers=providers,
                    threads=plan.onnx_threads,
                    batch_size=plan.rerank_batch_size,
                    concurrency=plan.embed_concurrency,
                    gpu_oom_fallback=plan.gpu_oom_fallback,
                )
                self._rerankers[key] = inst
            return inst

    def get_ner(self, cfg: HarnessConfig) -> OptionalGLiNER:
        plan = get_compute_plan(cfg)
        slot = (
            bool(cfg.ner_enabled),
            cfg.ner_model_name,
            float(cfg.ner_threshold),
            tuple(cfg.ner_labels),
        )
        key = (*slot, plan.ner_on_gpu, plan.gpu_oom_fallback)
        with self._lock:
            inst = self._ners.get(key)
            if inst is None:
                self._evict_slot(self._ners, slot, key)
                inst = OptionalGLiNER(
                    enabled=cfg.ner_enabled,
                    model_name=cfg.ner_model_name,
                    threshold=cfg.ner_threshold,
                    labels=cfg.ner_labels,
                    ttl_seconds=cfg.model_idle_ttl_sec,
                    use_gpu=plan.ner_on_gpu,
                    gpu_oom_fallback=plan.gpu_oom_fallback,
                )
                self._ners[key] = inst
            return inst

    def clear_models(self) -> None:
        with self._lock:
            for inst in (
                *self._embedders.values(),
                *self._parsers.values(),
                *self._rerankers.values(),
                *self._ners.values(),
            ):
                _dispose_model(inst)
            self._embedders.clear()
            self._parsers.clear()
            self._rerankers.clear()
            self._ners.clear()

    def clear(self) -> None:
        with self._lock:
            self.clear_models()
            self._dbs.clear()


_MANAGER = ModelManager()


def get_model_manager() -> ModelManager:
    return _MANAGER


def get_shared_pipeline(cfg: HarnessConfig | None = None) -> tuple[HarnessConfig, HarnessDB, DocumentParser, LocalEmbedder]:
    """Return shared (cfg, db, parser, embedder) without spawning duplicate ONNX sessions."""
    c = cfg or HarnessConfig.load()
    c.ensure_directories()
    if c.encrypt_vault:
        refresh_active_vault_session(c)
    db = _MANAGER.get_db(c)
    parser = _MANAGER.get_parser(c)
    embedder = _MANAGER.get_embedder(c)
    return c, db, parser, embedder
