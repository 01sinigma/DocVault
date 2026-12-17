"""Local ONNX embedding wrapper backed by FastEmbed inside the portable models/ directory."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

import numpy as np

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
    """CPU-friendly ONNX embeddings with idle TTL auto-unloading (default: intfloat/multilingual-e5-small, 384-dim)."""

    def __init__(self, model_name: str, cache_dir: Path, ttl_seconds: float = 180.0) -> None:
        self.model_name = model_name
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._lazy = TTLLazyModel(
            name=f"embedder:{model_name}",
            loader=self._load_model,
            ttl_seconds=ttl_seconds,
        )

    def _load_model(self):
        from fastembed import TextEmbedding

        ensure_model_registered(self.model_name)
        return TextEmbedding(model_name=self.model_name, cache_dir=str(self.cache_dir))

    def _get_model(self):
        return self._lazy.get()

    def unload(self) -> bool:
        return self._lazy.unload_if_idle(force=True)

    def _is_e5(self) -> bool:
        return "e5" in self.model_name.lower()

    def embed_passages(self, texts: Iterable[str]) -> list[np.ndarray]:
        items = [t if t.strip() else "(пустая страница)" for t in texts]
        if self._is_e5():
            items = [f"passage: {t[:4000]}" for t in items]
        else:
            items = [t[:4000] for t in items]
        model = self._get_model()
        return [np.asarray(vec, dtype=np.float32) for vec in model.embed(items)]

    def embed_query(self, query: str) -> np.ndarray:
        q = f"query: {query}" if self._is_e5() else query
        model = self._get_model()
        return np.asarray(next(iter(model.embed([q]))), dtype=np.float32)
