"""Structured persistent file logging with sensitive fragment masking and cross-process rotation lock."""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .crypto_vault import vault_file_lock

_LOCK = threading.Lock()
_ALLOWED_LOG_FILES = {"harness.log", "install.log"}
_MAX_LOG_BYTES = 5 * 1024 * 1024

_IBAN_MASK_RE = re.compile(r"\b([A-Z]{2}\d{2})(?:[\s\-]?[A-Z0-9]{4}){2,7}(?:[\s\-]?[A-Z0-9]{1,4})?\b")
_EMAIL_MASK_RE = re.compile(r"\b([A-Za-z0-9._%+\-]{1,2})[A-Za-z0-9._%+\-]*@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b")
_LONG_DIGITS_RE = re.compile(r"\b(\d{2})\d{6,16}(\d{2})\b")
_KEY_FIELD_NAMES = {"key", "passphrase", "password", "secret", "token", "master_key", "harness_master_key"}


def _mask_string(val: str) -> str:
    s = _IBAN_MASK_RE.sub(lambda m: f"{m.group(1)}***MASKED***", val)
    s = _EMAIL_MASK_RE.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", s)
    s = _LONG_DIGITS_RE.sub(lambda m: f"{m.group(1)}******{m.group(2)}", s)
    return s


def _sanitize_details(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in _KEY_FIELD_NAMES:
                out[k] = "[REDACTED]"
            elif kl in {"query", "fact", "summary", "text", "notes"} and isinstance(v, str):
                out[k] = f"[len:{len(v)}]"
            else:
                out[k] = _sanitize_details(v)
        return out
    if isinstance(obj, list):
        return [_sanitize_details(x) for x in obj[:50]]
    if isinstance(obj, str):
        return _mask_string(obj)
    return obj


def log_event(
    logs_dir: Path | None,
    component: str,
    event: str,
    details: dict[str, Any] | None = None,
    level: str = "INFO",
    log_name: str = "harness.log",
) -> None:
    """Append a structured UTC log line to data/logs/<log_name> with masking and safe size rotation."""
    if logs_dir is None:
        return
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        fname = log_name if log_name in _ALLOWED_LOG_FILES else "harness.log"
        target = logs_dir / fname
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        sanitized = _sanitize_details(details or {})
        payload = json.dumps(sanitized, ensure_ascii=False, separators=(",", ":"))
        line = f"{ts} | {level.upper()} | {component} | {event} | {payload}\n"
        lock_file = logs_dir / f".{fname}.lock"
        with _LOCK:
            with vault_file_lock(lock_file, timeout=5.0):
                if target.exists() and target.stat().st_size >= _MAX_LOG_BYTES:
                    backup = logs_dir / f"{fname}.1"
                    if backup.exists():
                        backup.unlink(missing_ok=True)
                    target.replace(backup)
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
        return lines[-max(1, min(1000, int(limit))) :]
    except Exception:
        return []
