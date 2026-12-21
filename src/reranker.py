"""Compact CPU cross-encoder reranker (FastEmbed ONNX or llama-server /v1/rerank) with TTL lifecycle."""

from __future__ import annotations

import gc
import logging
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from .hardware import get_resource_guard
from .model_lifecycle import TTLLazyModel

_LOGGER = logging.getLogger(__name__)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _session_has_provider(model: Any, expected_provider: str) -> bool:
    if not expected_provider or expected_provider == "CPUExecutionProvider":
        return True
    inner = getattr(model, "model", None)
    sess = inner if callable(getattr(inner, "get_providers", None)) else getattr(inner, "model", None)
    get_providers = getattr(sess, "get_providers", None)
    if not callable(get_providers):
        return True
    try:
        active = get_providers()
    except Exception:
        return True
    if not active:
        return True
    return expected_provider in [str(p) for p in active]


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
        allow_remote: bool = False,
        providers: list[Any] | None = None,
        threads: int | None = None,
        batch_size: int = 16,
        concurrency: int = 1,
        gpu_oom_fallback: bool = True,
    ) -> None:
        self.enabled = enabled
        self.backend = (backend or "fastembed").strip().lower()
        self.model_name = model_name
        self.cache_dir = cache_dir
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.llama_url = llama_url
        self.allow_download = allow_download
        self.allow_remote = bool(allow_remote)
        self.providers: list[Any] = list(providers) if providers else ["CPUExecutionProvider"]
        self.threads = int(threads) if (threads is not None and int(threads) > 0) else None
        self.batch_size = max(2, int(batch_size or 16))
        self.concurrency = max(1, int(concurrency or 1))
        self.gpu_oom_fallback = bool(gpu_oom_fallback)
        self._active_provider = self._provider_head(self.providers)
        self._client_lock = threading.Lock()
        self._http_client: httpx.Client | None = None
        self._http_in_use: int = 0
        self._http_retire: bool = False
        self._lazy = TTLLazyModel(
            name=f"reranker:{self.backend}:{self.model_name}",
            loader=self._load_fastembed,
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

    def _has_cached_weights(self) -> bool:
        if self.cache_dir is None or not self.cache_dir.exists():
            return False
        slug = self.model_name.replace("/", "--").lower()
        short_name = self.model_name.split("/")[-1].lower()
        candidate_dirs: set[str] = {slug, f"models--{slug}", short_name, f"fast-{short_name}"}
        expected_onnx_name: str | None = None
        try:
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            for desc in TextCrossEncoder.list_supported_models():
                if desc.get("model") == self.model_name:
                    mf = desc.get("model_file")
                    if mf:
                        expected_onnx_name = Path(str(mf)).name
                    hf_src = (desc.get("sources") or {}).get("hf")
                    if hf_src:
                        hf_slug = str(hf_src).replace("/", "--").lower()
                        hf_short = str(hf_src).split("/")[-1].lower()
                        candidate_dirs.update({hf_slug, f"models--{hf_slug}", hf_short})
                    break
        except Exception:
            pass

        onnx_pat = expected_onnx_name or "*.onnx"
        for p in self.cache_dir.iterdir():
            if not p.is_dir():
                continue
            pname = p.name.lower()
            if pname in candidate_dirs or slug in pname or short_name in pname:
                if any(p.rglob(onnx_pat)):
                    return True
                if expected_onnx_name and any(p.rglob("*.onnx")) and (
                    any(p.rglob("tokenizer*.json")) or any(p.rglob("*.model"))
                ):
                    return True
        return False

    def _init_cross_encoder(self, providers: list[Any]):
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        kw: dict[str, Any] = {}
        if self.cache_dir is not None:
            kw["cache_dir"] = str(self.cache_dir)
        if not self.allow_download:
            kw["local_files_only"] = True
        if providers:
            kw["providers"] = providers
        if self.threads is not None and self.threads > 0:
            kw["threads"] = self.threads
        try:
            return TextCrossEncoder(model_name=self.model_name, **kw)
        except TypeError:
            kw.pop("threads", None)
            try:
                return TextCrossEncoder(model_name=self.model_name, **kw)
            except TypeError:
                kw.pop("providers", None)
                try:
                    return TextCrossEncoder(model_name=self.model_name, **kw)
                except TypeError:
                    kw.pop("local_files_only", None)
                    return TextCrossEncoder(model_name=self.model_name, **kw)

    def _load_fastembed(self):
        if not self.allow_download and not self._has_cached_weights():
            raise FileNotFoundError(f"Reranker weights not cached in {self.cache_dir}; run setup.py --download-reranker")
        eff = self._effective_providers()
        head = self._provider_head(eff)
        try:
            model = self._init_cross_encoder(eff)
        except Exception as exc:
            if head != "CPUExecutionProvider" and self.gpu_oom_fallback:
                get_resource_guard().record_gpu_oom(f"reranker_init:{exc}", force_open=True)
                self._active_provider = "CPUExecutionProvider"
                return self._init_cross_encoder(["CPUExecutionProvider"])
            raise
        if head != "CPUExecutionProvider" and not _session_has_provider(model, head):
            if hasattr(model, "close") and callable(model.close):
                try:
                    model.close()
                except Exception:
                    pass
            del model
            gc.collect()
            get_resource_guard().record_gpu_oom(f"reranker_silent_cpu_fallback:{head}", force_open=True)
            self._active_provider = "CPUExecutionProvider"
            return self._init_cross_encoder(["CPUExecutionProvider"])
        self._active_provider = head
        return model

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

    def _close_http_client(self) -> bool:
        with self._client_lock:
            if self._http_in_use > 0:
                self._http_retire = True
                return False
            self._http_retire = False
            client = self._http_client
            self._http_client = None
        if client is not None and not client.is_closed:
            try:
                client.close()
            except Exception:
                pass
        return True

    def close(self) -> None:
        self._close_http_client()

    def unload(self) -> bool:
        http_idle = self._close_http_client()
        lazy_unloaded = self._lazy.retire()
        return bool(http_idle and lazy_unloaded)

    def _validate_llama_url(self) -> str:
        parsed = urlparse(self.llama_url)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError(f"Unsupported llama_url scheme: {parsed.scheme!r}")
        host = (parsed.hostname or "").strip().lower()
        if not self.allow_remote and host not in _LOOPBACK_HOSTS:
            raise ValueError(f"Remote llama_url blocked when allow_remote=False: {self.llama_url!r}")
        return self.llama_url

    def _score_fastembed(self, query: str, docs: list[str]) -> list[float]:
        guard = get_resource_guard()
        cur_batch = max(2, self.batch_size)
        with guard.inference_slot(self.concurrency):
            while True:
                try:
                    with self._lazy.acquire() as model:
                        return [float(s) for s in model.rerank(query, docs, batch_size=cur_batch)]
                except Exception as exc:
                    if not (self.gpu_oom_fallback and self._active_provider != "CPUExecutionProvider" and guard.is_oom_error(exc)):
                        raise
                    guard.record_gpu_oom(f"reranker_run:{exc}")
                    gc.collect()
                    if cur_batch > 4 and guard.is_gpu_allowed():
                        cur_batch = max(4, cur_batch // 2)
                        continue
                    guard.record_gpu_oom(f"reranker_fallback:{exc}", force_open=True)
                    self._lazy.detach()
                    self._active_provider = "CPUExecutionProvider"
                    with self._lazy.acquire() as model:
                        return [float(s) for s in model.rerank(query, docs, batch_size=min(cur_batch, 16))]

    def _score_llama_cpp(self, query: str, docs: list[str]) -> list[float]:
        url = self._validate_llama_url()
        payload = {"model": self.model_name, "query": query, "documents": docs, "top_n": len(docs)}
        with self._client_lock:
            if self._http_client is None or self._http_client.is_closed:
                self._http_client = httpx.Client(timeout=30.0)
            client = self._http_client
            self._http_in_use += 1
        try:
            resp = client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
        finally:
            to_close: httpx.Client | None = None
            with self._client_lock:
                self._http_in_use = max(0, self._http_in_use - 1)
                if self._http_in_use == 0 and self._http_retire:
                    self._http_retire = False
                    if self._http_client is client:
                        to_close = self._http_client
                        self._http_client = None
            if to_close is not None and not to_close.is_closed:
                try:
                    to_close.close()
                except Exception:
                    pass
        scores = [0.0] * len(docs)
        for row in data.get("results", []):
            idx = int(row.get("index", -1))
            if 0 <= idx < len(docs):
                scores[idx] = float(row.get("relevance_score", 0.0))
        return scores

    @staticmethod
    def _window_text(text: str, query: str, max_len: int) -> str:
        if len(text) <= max_len:
            return text
        tokens = [t.casefold() for t in query.split() if len(t) >= 3]
        low = text.casefold()
        hit_pos = -1
        for tok in tokens:
            idx = low.find(tok)
            if idx >= 0 and (hit_pos < 0 or idx < hit_pos):
                hit_pos = idx
        if hit_pos < 0:
            return text[:max_len]
        start = max(0, hit_pos - max_len // 2)
        if start + max_len > len(text):
            start = max(0, len(text) - max_len)
        return text[start : start + max_len]

    @classmethod
    def _build_candidate_text(cls, query: str, item: dict[str, Any], max_chars: int = 1800) -> str:
        header = str(item.get("header") or "").strip()
        body = str(
            item.get("chunk_text")
            or item.get("text")
            or item.get("parent_text")
            or item.get("snippet")
            or ""
        ).strip()
        if not body and not header:
            return "(пустой фрагмент)"
        if not header:
            return cls._window_text(body, query, max_chars) or "(пустой фрагмент)"
        header_part = header[:240]
        body_budget = max(200, max_chars - len(header_part) - 1)
        windowed_body = cls._window_text(body, query, body_budget) if body else ""
        combined = f"{header_part}\n{windowed_body}".strip()
        return combined[:max_chars] or "(пустой фрагмент)"

    def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        top_k: int = 10,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Rerank candidates using CrossEncoder or llama.cpp /v1/rerank. Returns (items, was_reranked)."""
        if not self.enabled or self.backend == "none" or not candidates or not query.strip():
            return candidates[:top_k], False

        docs = [self._build_candidate_text(query, item, max_chars=1800) for item in candidates]

        try:
            if self.backend == "llama_cpp":
                scores = self._score_llama_cpp(query, docs)
            else:
                scores = self._score_fastembed(query, docs)
        except Exception as exc:
            _LOGGER.warning("Reranker (%s) failed, falling back to RRF order: %s", self.backend, exc)
            return candidates[:top_k], False

        scored: list[dict[str, Any]] = []
        for item, r_score in zip(candidates, scores):
            copy = dict(item)
            copy["rerank_score"] = round(float(r_score), 6)
            copy["reranked"] = True
            scored.append(copy)
        scored.sort(key=lambda x: x["rerank_score"], reverse=True)
        return scored[:top_k], True
