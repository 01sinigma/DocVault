"""Cross-platform helpers to open archived documents in native desktop apps or reveal them in Finder/Explorer."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any


def resolve_safe_user_file(cfg: Any, passport: dict[str, Any], prefer: str = "archive") -> Path | None:
    """Resolve existing user-visible file in data/archive/ or data/originals/ strictly inside cfg.root_dir."""
    from .config import resolve_path

    root_res = cfg.root_dir.resolve()
    allowed_bases = (cfg.archive_dir.resolve(), cfg.originals_dir.resolve())
    keys = ("original_path", "archive_path") if str(prefer).lower() == "original" else ("archive_path", "original_path")
    for key in keys:
        rel = str(passport.get(key) or "").strip()
        if not rel:
            continue
        cand = resolve_path(rel, cfg.root_dir).resolve()
        if cand.is_relative_to(root_res) and any(cand.is_relative_to(b) for b in allowed_bases) and cand.is_file():
            return cand
    return None


def open_file_natively(path: Path) -> dict[str, Any]:
    """Open a local file using the OS default desktop application."""
    target = path.resolve()
    if not target.is_file():
        return {"ok": False, "error": f"Файл не найден: {target}"}
    if sys.platform.startswith("win") or os.name == "nt":
        os.startfile(str(target))  # type: ignore[attr-defined]
        return {"ok": True, "action": "os.startfile", "path": str(target)}
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "action": "open", "path": str(target)}
    subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"ok": True, "action": "xdg-open", "path": str(target)}


def reveal_file_in_os(path: Path) -> dict[str, Any]:
    """Open the containing folder and highlight the file in Finder (macOS), Explorer (Windows), or file manager (Linux)."""
    target = path.resolve()
    if not target.exists():
        return {"ok": False, "error": f"Файл не найден: {target}"}
    if sys.platform.startswith("win") or os.name == "nt":
        # explorer requires '/select,<path>' as one argument without space after comma
        subprocess.Popen(["explorer", f"/select,{target}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "action": "explorer_select", "path": str(target)}
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "action": "open_reveal", "path": str(target)}
    subprocess.Popen(["xdg-open", str(target.parent)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"ok": True, "action": "xdg-open-dir", "path": str(target.parent)}
