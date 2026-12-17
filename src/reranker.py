"""Compact CPU cross-encoder reranker (FastEmbed ONNX or llama-server /v1/rerank) with TTL lifecycle."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from .model_lifecycle import TTLLazyModel


class LocalReranker:
    """Reranks top-N hybrid candidates (RRF -> CrossEncoder) with graceful fallback when uncached."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        backend: str = "fastembed",
        model_name: str = "BAAI/bge-reranker-v2-m3-int8",
        cache_dir: Path | None = None,
        llama_url: str = "http://127.0.0.1:8080/v1/rerank",
        ttl_seconds: float = 180.0,
        allow_download: bool = False,
    ) -> None:
        self.enabled = enabled
        self.backend = (backend or "fastembed").strip().lower()
        self.model_name = model_name
        self.cache_dir = cache_dir
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.llama_url = llama_url
        self.allow_download = allow_download
        self._lazy = TTLLazyModel(
            name=f"reranker:{self.backend}:{self.model_name}",
            loader=self._load_fastembed,
            ttl_seconds=ttl_seconds,
        )

    def _has_cached_weights(self) -> bool:
        if self.cache_dir is None or not self.cache_dir.exists():
            return False
        slug = self.model_name.replace("/", "--")
        for p in self.cache_dir.iterdir():
            if slug.lower() in p.name.lower() or "onnx" in p.name.lower():
                if any(p.rglob("*.onnx")):
                    return True
        return any(self.cache_dir.rglob("*.onnx"))

    def _load_fastembed(self):
        if not self.allow_download and not self._has_cached_weights():
            raise FileNotFoundError(f"Reranker weights not cached in {self.cache_dir}; run setup.py --download-reranker")
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        kw: dict[str, Any] = {}
        if self.cache_dir is not None:
            kw["cache_dir"] = str(self.cache_dir)
        if not self.allow_download:
            kw["local_files_only"] = True
        try:
            return TextCrossEncoder(model_name=self.model_name, **kw)
        except TypeError:
            kw.pop("local_files_only", None)
            return TextCrossEncoder(model_name=self.model_name, **kw)

    def download_weights(self) -> bool:
        """Explicitly download reranker weights into cache_dir."""
        prev = self.allow_download
        self.allow_download = True
        try:
            self._lazy.get()
            return True
        finally:
            self.allow_download = prev

    def is_cached(self) -> bool:
        return self._has_cached_weights()

    def _score_fastembed(self, query: str, docs: list[str]) -> list[float]:
        model = self._lazy.get()
        return [float(s) for s in model.rerank(query, docs, batch_size=16)]

    def _score_llama_cpp(self, query: str, docs: list[str]) -> list[float]:
        payload = {"model": self.model_name, "query": query, "documents": docs, "top_n": len(docs)}
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(self.llama_url, json=payload)
            resp.raise_for_status()
            data = resp.json()
        scores = [0.0] * len(docs)
        for row in data.get("results", []):
            idx = int(row.get("index", -1))
            if 0 <= idx < len(docs):
                scores[idx] = float(row.get("relevance_score", 0.0))
        return scores

    def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        top_k: int = 10,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Rerank candidates using CrossEncoder or llama.cpp /v1/rerank. Returns (items, was_reranked)."""
        if not self.enabled or self.backend == "none" or not candidates or not query.strip():
            return candidates[:top_k], False

        docs: list[str] = []
        for item in candidates:
            header = str(item.get("header") or "").strip()
            body = str(item.get("parent_text") or item.get("text") or item.get("snippet") or "").strip()
            combined = f"{header}\n{body}".strip() if header else body
            docs.append(combined[:2500] or "(пустой фрагмент)")

        try:
            if self.backend == "llama_cpp":
                scores = self._score_llama_cpp(query, docs)
            else:
                scores = self._score_fastembed(query, docs)
        except Exception:
            return candidates[:top_k], False

        scored: list[dict[str, Any]] = []
        for item, r_score in zip(candidates, scores):
            copy = dict(item)
            copy["rerank_score"] = round(float(r_score), 6)
            copy["reranked"] = True
            scored.append(copy)
        scored.sort(key=lambda x: x["rerank_score"], reverse=True)
        return scored[:top_k], True
