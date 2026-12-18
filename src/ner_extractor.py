"""Optional CPU local NER / classification adapter (fastino/gliner2.5-multi-v1) with TTL lifecycle."""

from __future__ import annotations

from typing import Any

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
    ) -> None:
        self.enabled = enabled
        self.model_name = model_name
        self.threshold = threshold
        self.labels = labels or ["organization", "person", "deadline", "doctor", "clinic", "project", "address"]
        self._lazy = TTLLazyModel(
            name=f"ner:{self.model_name}",
            loader=self._load_model,
            ttl_seconds=ttl_seconds,
        )

    def _load_model(self):
        try:
            from gliner2 import GLiNER2  # type: ignore

            return ("gliner2", GLiNER2.from_pretrained(self.model_name))
        except ImportError:
            from gliner import GLiNER  # type: ignore

            return ("gliner", GLiNER.from_pretrained(self.model_name))

    def extract_tags_and_type(self, text: str, page_num: int = 1) -> tuple[list[dict[str, Any]], str | None]:
        """Extract typed proposed tags (never auto-verified) from text; returns ([], None) if disabled."""
        if not self.enabled or not text.strip():
            return [], None
        try:
            kind, model = self._lazy.get()
        except Exception:
            return [], None

        snippet = text[:8000]
        tags: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        try:
            if kind == "gliner2" and hasattr(model, "extract_entities"):
                raw = model.extract_entities(snippet, self.labels, threshold=self.threshold)
                ents = raw.get("entities", raw) if isinstance(raw, dict) else []
                if isinstance(ents, dict):
                    for lbl, vals in ents.items():
                        for v in vals if isinstance(vals, list) else [vals]:
                            val_s = str(v).strip()
                            if val_s and (str(lbl), val_s.lower()) not in seen:
                                seen.add((str(lbl), val_s.lower()))
                                tags.append({
                                    "tag_type": str(lbl),
                                    "value": val_s,
                                    "page_num": page_num,
                                    "status": "proposed",
                                    "confidence": float(self.threshold),
                                    "source": "ner:gliner",
                                })
                elif isinstance(ents, list):
                    for e in ents:
                        lbl = str(e.get("label", "")).strip()
                        val_s = str(e.get("text", "")).strip()
                        sc = float(e.get("score") or self.threshold)
                        if lbl and val_s and (lbl, val_s.lower()) not in seen:
                            seen.add((lbl, val_s.lower()))
                            tags.append({
                                "tag_type": lbl,
                                "value": val_s,
                                "page_num": page_num,
                                "status": "proposed",
                                "confidence": round(sc, 3),
                                "source": "ner:gliner",
                            })
            else:
                ents = model.predict_entities(snippet, self.labels, threshold=self.threshold)
                for e in ents or []:
                    lbl = str(e.get("label", "")).strip()
                    val_s = str(e.get("text", "")).strip()
                    sc = float(e.get("score") or self.threshold)
                    if lbl and val_s and (lbl, val_s.lower()) not in seen:
                        seen.add((lbl, val_s.lower()))
                        tags.append({
                            "tag_type": lbl,
                            "value": val_s,
                            "page_num": page_num,
                            "status": "proposed",
                            "confidence": round(sc, 3),
                            "source": "ner:gliner",
                        })
        except Exception:
            return [], None
        return tags, None
