"""Structured persistent file logging for install, ingest, OCR, MCP, Web UI, and backups."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()
_ALLOWED_LOG_FILES = {"harness.log", "install.log", "llama_server.log"}
_MAX_LOG_BYTES = 5 * 1024 * 1024


def log_event(
    logs_dir: Path | None,
    component: str,
    event: str,
    details: dict[str, Any] | None = None,
    level: str = "INFO",
    log_name: str = "harness.log",
) -> None:
    """Append a structured UTC log line to data/logs/<log_name> with safe size rotation."""
    if logs_dir is None:
        return
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        fname = log_name if log_name in _ALLOWED_LOG_FILES else "harness.log"
        target = logs_dir / fname
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        payload = json.dumps(details or {}, ensure_ascii=False, separators=(",", ":"))
        line = f"{ts} | {level.upper()} | {component} | {event} | {payload}\n"
        with _LOCK:
            if target.exists() and target.stat().st_size >= _MAX_LOG_BYTES:
                backup = logs_dir / f"{fname}.1"
                if backup.exists():
                    backup.unlink(missing_ok=True)
                target.rename(backup)
            with target.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except Exception:
        # Logging must never break ingestion, MCP, or Web UI operations.
        return


def read_recent_logs(
    logs_dir: Path,
    limit: int = 120,
    log_name: str = "harness.log",
) -> list[str]:
    """Read the last `limit` lines from a whitelisted log file in data/logs/."""
    fname = log_name if log_name in _ALLOWED_LOG_FILES else "harness.log"
    target = logs_dir / fname
    if not target.is_file():
        return []
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-max(1, min(1000, int(limit))):]
    except Exception:
        return []
