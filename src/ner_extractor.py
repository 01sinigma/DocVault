"""Optional CPU local NER / classification adapter (fastino/gliner2.5-multi-v1) with TTL lifecycle."""

from __future__ import annotations

import gc
import sys
from typing import Any

from .hardware import get_resource_guard
from .model_lifecycle import TTLLazyModel


class OptionalGLiNER:
    """Zero-overhead adapter: returns empty results unless ner.enabled=true and gliner/gliner2 is installed."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        model_name: str = "fastino/gliner2.5-multi-v1",
        threshold: float = 0.4,
        labels: list[str] | None = None,
        ttl_seconds: float = 180.0,
        use_gpu: bool = False,
        gpu_oom_fallback: bool = True,
    ) -> None:
        self.enabled = enabled
        self.model_name = model_name
        self.threshold = threshold
        self.labels = labels or ["organization", "person", "deadline", "doctor", "clinic", "project", "address"]
        self.use_gpu = bool(use_gpu)
        self.gpu_oom_fallback = bool(gpu_oom_fallback)
        self._active_device = "cpu"
        self._lazy = TTLLazyModel(
            name=f"ner:{self.model_name}",
            loader=self._load_model,
            ttl_seconds=ttl_seconds,
        )

    def _try_move_model(self, model: Any, device: str) -> str:
        if hasattr(model, "to") and callable(model.to):
            try:
                model.to(device)
                return device
            except Exception:
                return "cpu"
        return "cpu"

    def _load_model(self):
        try:
            from gliner2 import GLiNER2  # type: ignore

            kind, model = "gliner2", GLiNER2.from_pretrained(self.model_name)
        except ImportError:
            from gliner import GLiNER  # type: ignore

            kind, model = "gliner", GLiNER.from_pretrained(self.model_name)
        want_gpu = self.use_gpu and get_resource_guard().is_gpu_allowed()
        if want_gpu:
            torch_mod = sys.modules.get("torch")
            if torch_mod is None:
                try:
                    import torch as torch_mod  # type: ignore
                except Exception:
                    torch_mod = None
            if torch_mod is not None and getattr(torch_mod, "cuda", None) is not None and torch_mod.cuda.is_available():
                self._active_device = self._try_move_model(model, "cuda")
                return (kind, model)
        self._active_device = "cpu"
        return (kind, model)

    def unload(self) -> bool:
        return self._lazy.unload_if_idle(force=True)

    @staticmethod
    def _split_windows(text: str, *, max_chars: int = 1500, max_windows: int = 4, overlap: int = 150) -> list[str]:
        clean = text.strip()
        if not clean:
            return []
        if len(clean) <= max_chars:
            return [clean]
        windows: list[str] = []
        start = 0
        n = len(clean)
        while start < n and len(windows) < max_windows:
            end = min(n, start + max_chars)
            if end < n:
                ws = clean.rfind(" ", start + max_chars // 2, end)
                if ws > start:
                    end = ws
            chunk = clean[start:end].strip()
            if chunk:
                windows.append(chunk)
            if end >= n:
                break
            start = max(start + 1, end - overlap)
        return windows

    def extract_tags_and_type(self, text: str, page_num: int = 1) -> tuple[list[dict[str, Any]], str | None]:
        """Extract typed proposed tags (never auto-verified) from text; returns ([], None) if disabled."""
        if not self.enabled or not text.strip():
            return [], None

        windows = self._split_windows(text, max_chars=1500, max_windows=4, overlap=150)
        if not windows:
            return [], None

        tags: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        def _record(lbl: Any, val: Any, score: float) -> None:
            lbl_s = str(lbl or "").strip()
            val_s = " ".join(str(val or "").split())
            if not lbl_s or len(val_s) < 3:
                return
            key = (lbl_s.casefold(), val_s.casefold())
            if key in seen:
                return
            seen.add(key)
            tags.append(
                {
                    "tag_type": lbl_s,
                    "value": val_s,
                    "page_num": page_num,
                    "status": "proposed",
                    "confidence": round(float(score), 3),
                    "source": "ner:gliner",
                }
            )

        def _run_once() -> None:
            with self._lazy.acquire() as (kind, model):
                for snippet in windows:
                    if kind == "gliner2" and hasattr(model, "extract_entities"):
                        raw = model.extract_entities(snippet, self.labels, threshold=self.threshold)
                        ents = raw.get("entities", raw) if isinstance(raw, dict) else []
                        if isinstance(ents, dict):
                            for lbl, vals in ents.items():
                                for v in vals if isinstance(vals, list) else [vals]:
                                    _record(lbl, v, float(self.threshold))
                        elif isinstance(ents, list):
                            for e in ents:
                                sc = float(e.get("score") or self.threshold)
                                _record(e.get("label", ""), e.get("text", ""), sc)
                    else:
                        ents = model.predict_entities(snippet, self.labels, threshold=self.threshold)
                        for e in ents or []:
                            sc = float(e.get("score") or self.threshold)
                            _record(e.get("label", ""), e.get("text", ""), sc)

        try:
            _run_once()
        except Exception as exc:
            guard = get_resource_guard()
            if self.gpu_oom_fallback and self._active_device == "cuda" and guard.is_oom_error(exc):
                guard.record_gpu_oom(f"ner_run:{exc}", force_open=True)
                self.use_gpu = False
                self._active_device = "cpu"
                gc.collect()
                self.unload()
                try:
                    _run_once()
                except Exception:
                    return [], None
            else:
                return [], None
        return tags, None
