"""Shared singleton runtime & model pool preventing duplicate ONNX sessions and registry leaks."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from .config import HarnessConfig
from .crypto_vault import refresh_active_vault_session, resolve_runtime_db_path
from .db import HarnessDB
from .embedder import LocalEmbedder
from .ner_extractor import OptionalGLiNER
from .parser import DocumentParser
from .reranker import LocalReranker


class ModelManager:
    """Thread-safe singleton cache for heavy CPU/ONNX models keyed by cache path & model name."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._embedders: dict[tuple[str, str], LocalEmbedder] = {}
        self._parsers: dict[tuple[str, str, int, int], DocumentParser] = {}
        self._rerankers: dict[tuple[bool, str, str, str], LocalReranker] = {}
        self._ners: dict[tuple[bool, str, float, tuple[str, ...]], OptionalGLiNER] = {}

    def get_embedder(self, cfg: HarnessConfig) -> LocalEmbedder:
        key = (cfg.embedding_model_name, str(cfg.embedder_cache_dir.resolve()))
        with self._lock:
            inst = self._embedders.get(key)
            if inst is None:
                inst = LocalEmbedder(
                    model_name=cfg.embedding_model_name,
                    cache_dir=cfg.embedder_cache_dir,
                    ttl_seconds=cfg.model_idle_ttl_sec,
                )
                self._embedders[key] = inst
            return inst

    def get_parser(self, cfg: HarnessConfig) -> DocumentParser:
        key = (
            cfg.ocr_backend,
            str(cfg.ocria_cache_dir.resolve()),
            int(cfg.max_pages),
            int(cfg.min_chars_per_page),
        )
        with self._lock:
            inst = self._parsers.get(key)
            if inst is None:
                inst = DocumentParser(
                    backend=cfg.ocr_backend,
                    cache_dir=cfg.ocria_cache_dir,
                    max_pages=cfg.max_pages,
                    min_chars_per_page=cfg.min_chars_per_page,
                    ttl_seconds=cfg.model_idle_ttl_sec,
                )
                self._parsers[key] = inst
            return inst

    def get_reranker(self, cfg: HarnessConfig) -> LocalReranker:
        key = (
            bool(cfg.reranker_enabled),
            cfg.reranker_backend,
            cfg.reranker_model_name,
            str(cfg.reranker_cache_dir.resolve()),
        )
        with self._lock:
            inst = self._rerankers.get(key)
            if inst is None:
                inst = LocalReranker(
                    enabled=cfg.reranker_enabled,
                    backend=cfg.reranker_backend,
                    model_name=cfg.reranker_model_name,
                    cache_dir=cfg.reranker_cache_dir,
                    llama_url=cfg.reranker_llama_url,
                    ttl_seconds=cfg.model_idle_ttl_sec,
                    allow_download=False,
                )
                self._rerankers[key] = inst
            return inst

    def get_ner(self, cfg: HarnessConfig) -> OptionalGLiNER:
        key = (
            bool(cfg.ner_enabled),
            cfg.ner_model_name,
            float(cfg.ner_threshold),
            tuple(cfg.ner_labels),
        )
        with self._lock:
            inst = self._ners.get(key)
            if inst is None:
                inst = OptionalGLiNER(
                    enabled=cfg.ner_enabled,
                    model_name=cfg.ner_model_name,
                    threshold=cfg.ner_threshold,
                    labels=cfg.ner_labels,
                    ttl_seconds=cfg.model_idle_ttl_sec,
                )
                self._ners[key] = inst
            return inst

    def clear(self) -> None:
        with self._lock:
            self._embedders.clear()
            self._parsers.clear()
            self._rerankers.clear()
            self._ners.clear()


_MANAGER = ModelManager()


def get_model_manager() -> ModelManager:
    return _MANAGER


def get_shared_pipeline(cfg: HarnessConfig | None = None) -> tuple[HarnessConfig, HarnessDB, DocumentParser, LocalEmbedder]:
    """Return shared (cfg, db, parser, embedder) without spawning duplicate ONNX sessions."""
    c = cfg or HarnessConfig.load()
    c.ensure_directories()
    if c.encrypt_vault:
        refresh_active_vault_session(c)
    db = HarnessDB(resolve_runtime_db_path(c), embedding_dim=c.embedding_dimensions)
    parser = _MANAGER.get_parser(c)
    embedder = _MANAGER.get_embedder(c)
    return c, db, parser, embedder
