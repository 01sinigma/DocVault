"""Modular, independently toggleable DocVault feature packages."""

from __future__ import annotations

import importlib.util
from typing import Any

from .audio_transcriber import AUDIO_EXTENSIONS, AUDIO_MEDIA_TYPES, detect_audio_backend

MODULE_DEFINITIONS: tuple[dict[str, str], ...] = (
    {
        "id": "smart_titles",
        "title": "Smart Titles & Safe Rename",
        "description": "Concise meaning-based display titles and safe data/archive/ copy renaming without touching originals.",
    },
    {
        "id": "orphan_triage",
        "title": "Orphan File Triage",
        "description": "Finds unlinked documents, diagnoses causes, proposes similarity links, and marks standalone keepers.",
    },
    {
        "id": "semantic_graph",
        "title": "Semantic & Entity Graph",
        "description": "Multi-layer graph presets (Documents, Orgs & Details, Meanings) with entity, dossier, and event hubs.",
    },
    {
        "id": "audio_local",
        "title": "Local Offline Audio",
        "description": "Archives, plays, and locally transcribes audio recordings (.mp3/.wav/.m4a/.ogg/.opus/.flac) with timestamps.",
    },
    {
        "id": "github_update_modal",
        "title": "Header GitHub Update Modal",
        "description": "One-click in-app GitHub release comparison, conflict check, and safe update modal from the header.",
    },
)

KNOWN_MODULE_IDS: frozenset[str] = frozenset(m["id"] for m in MODULE_DEFINITIONS)


def get_modules_status(cfg: Any) -> dict[str, Any]:
    """Return enabled flags plus runtime capability status for every optional module."""
    flags = dict(getattr(cfg, "modules_flags", {}) or {})
    for mid in KNOWN_MODULE_IDS:
        flags.setdefault(mid, True)
    audio_rt = detect_audio_backend()
    ner_installed = bool(
        importlib.util.find_spec("gliner2") is not None or importlib.util.find_spec("gliner") is not None
    )
    ner_enabled = bool(getattr(cfg, "raw", {}).get("ner", {}).get("enabled", False))
    return {
        "ok": True,
        "modules": flags,
        "definitions": list(MODULE_DEFINITIONS),
        "audio": {
            "backend": str(getattr(cfg, "audio_backend", "auto")),
            "model_size": str(getattr(cfg, "audio_model_size", "small")),
            "language": str(getattr(cfg, "audio_language", "auto")),
            "compute_type": str(getattr(cfg, "audio_compute_type", "int8")),
            "max_duration_sec": int(getattr(cfg, "audio_max_duration_sec", 7200)),
            "extensions": sorted(AUDIO_EXTENSIONS),
            "runtime": audio_rt,
        },
        "ner": {
            "enabled": ner_enabled,
            "installed": ner_installed,
            "model_name": str(getattr(cfg, "raw", {}).get("ner", {}).get("model_name", "fastino/gliner2.5-multi-v1")),
        },
    }


__all__ = [
    "MODULE_DEFINITIONS",
    "KNOWN_MODULE_IDS",
    "AUDIO_EXTENSIONS",
    "AUDIO_MEDIA_TYPES",
    "get_modules_status",
]
