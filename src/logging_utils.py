"""Structured persistent file logging with sensitive fragment masking and cross-process rotation lock."""

from __future__ import annotations

import json
import os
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
_CARD_MASK_RE = re.compile(r"\b(\d{4})[ \-]?(\d{4})[ \-]?(\d{4})[ \-]?(\d{4})\b")
_PHONE_INTL_RE = re.compile(r"(?<!\d)(\+\d{1,3}(?:[ \t\-.()]*\d){6,14})(?!\d)")
_PHONE_PAREN_RE = re.compile(r"(?<!\d)((?:\d[ \t\-]*)?\([ \t]*\d{2,5}[ \t]*\)(?:[ \t\-.]*\d){5,10})(?!\d)")
_EMAIL_MASK_RE = re.compile(r"\b([A-Za-z0-9._%+\-]{1,2})[A-Za-z0-9._%+\-]*@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b")
_LONG_DIGITS_RE = re.compile(r"\b(\d{2})\d{6,16}(\d{2})\b")
_HOME_MAC_RE = re.compile(r"/Users/[^/\s\"']+")
_HOME_LINUX_RE = re.compile(r"/home/[^/\s\"']+")
_HOME_WIN_RE = re.compile(r"([A-Za-z]):(?:\\{1,2}|/)Users(?:\\{1,2}|/)[^\\/\s\"']+", re.IGNORECASE)
_SENSITIVE_KEY_TOKENS = ("key", "pass", "secret", "token", "auth")
_TEXT_LEN_FIELDS = frozenset({"query", "fact", "summary", "text", "notes", "note", "reason"})
_FILENAME_LIST_KEYS = frozenset({"quarantine_retryable_files", "missing_files"})
_SAFE_SUFFIX_RE = re.compile(r"^\.[A-Za-z0-9]{1,11}$")
_LOG_JSON_FILENAME_RE = re.compile(r'("filename"\s*:\s*")((?:\\.|[^"\\])*)(")')
_LOG_KV_FILENAME_RE = re.compile(r'(\bfilename=)("(?:\\.|[^"\\])*"|[^\s|,;"\'}]+)')


def _mask_phone(match: re.Match[str]) -> str:
    raw = match.group(1)
    return f"{raw[:2]}***{raw[-2:]}"


def _redact_filename(val: str) -> str:
    if not val:
        return ""
    suf = Path(val).suffix
    safe_suf = suf if len(suf) <= 12 and _SAFE_SUFFIX_RE.match(suf) else ""
    return f"[REDACTED]{safe_suf}"


def _mask_log_filenames(line: str) -> str:
    def _repl_json(m: re.Match[str]) -> str:
        return f"{m.group(1)}{_redact_filename(m.group(2))}{m.group(3)}"

    def _repl_kv(m: re.Match[str]) -> str:
        raw = m.group(2)
        if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
            return f'{m.group(1)}"{_redact_filename(raw[1:-1])}"'
        return f"{m.group(1)}{_redact_filename(raw)}"

    s = _LOG_JSON_FILENAME_RE.sub(_repl_json, line)
    return _LOG_KV_FILENAME_RE.sub(_repl_kv, s)


def _mask_string(val: str) -> str:
    s = _IBAN_MASK_RE.sub(lambda m: f"{m.group(1)}***MASKED***", val)
    s = _CARD_MASK_RE.sub(lambda m: f"{m.group(1)}********{m.group(4)}", s)
    s = _PHONE_INTL_RE.sub(_mask_phone, s)
    s = _PHONE_PAREN_RE.sub(_mask_phone, s)
    s = _EMAIL_MASK_RE.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", s)
    s = _LONG_DIGITS_RE.sub(lambda m: f"{m.group(1)}******{m.group(2)}", s)
    s = _HOME_MAC_RE.sub("/Users/***", s)
    s = _HOME_LINUX_RE.sub("/home/***", s)
    s = _HOME_WIN_RE.sub(lambda m: f"{m.group(1)}:\\Users\\***", s)
    return s


def _sanitize_value(
    obj: Any,
    *,
    collapse_text_fields: bool,
    max_list_items: int,
    redact_filenames: bool = False,
) -> Any:
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, Path):
        return _mask_string(str(obj))
    if isinstance(obj, str):
        return _mask_string(obj)
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            out_k = _mask_string(str(k)) if isinstance(k, Path) else k
            if any(tok in kl for tok in _SENSITIVE_KEY_TOKENS):
                out[out_k] = "[REDACTED]"
            elif collapse_text_fields and kl in _TEXT_LEN_FIELDS and isinstance(v, str):
                out[out_k] = f"[len:{len(v)}]"
            elif redact_filenames and kl == "filename" and isinstance(v, str):
                out[out_k] = _redact_filename(v)
            elif redact_filenames and kl in _FILENAME_LIST_KEYS and isinstance(v, (list, tuple)):
                limit = max(1, int(max_list_items))
                out[out_k] = [
                    _redact_filename(x)
                    if isinstance(x, str)
                    else _sanitize_value(
                        x,
                        collapse_text_fields=collapse_text_fields,
                        max_list_items=limit,
                        redact_filenames=redact_filenames,
                    )
                    for x in v[:limit]
                ]
            elif redact_filenames and kl == "recent_logs" and isinstance(v, (list, tuple)):
                limit = max(1, int(max_list_items))
                out[out_k] = [
                    _mask_log_filenames(_mask_string(x))
                    if isinstance(x, str)
                    else _sanitize_value(
                        x,
                        collapse_text_fields=collapse_text_fields,
                        max_list_items=limit,
                        redact_filenames=redact_filenames,
                    )
                    for x in v[:limit]
                ]
            else:
                out[out_k] = _sanitize_value(
                    v,
                    collapse_text_fields=collapse_text_fields,
                    max_list_items=max_list_items,
                    redact_filenames=redact_filenames,
                )
        return out
    if isinstance(obj, (list, tuple)):
        limit = max(1, int(max_list_items))
        return [
            _sanitize_value(
                x,
                collapse_text_fields=collapse_text_fields,
                max_list_items=limit,
                redact_filenames=redact_filenames,
            )
            for x in obj[:limit]
        ]
    return _mask_string(str(obj)) if not isinstance(obj, (bytes, bytearray)) else f"[bytes:{len(obj)}]"


def _sanitize_details(obj: Any) -> Any:
    return _sanitize_value(obj, collapse_text_fields=True, max_list_items=50)


def sanitize_diagnostics_payload(
    obj: Any,
    *,
    max_list_items: int = 100,
    redact_filenames: bool = False,
) -> Any:
    """Recursively mask private home paths, credentials, tokens, and PII in diagnostic exports."""
    return _sanitize_value(
        obj,
        collapse_text_fields=False,
        max_list_items=max_list_items,
        redact_filenames=redact_filenames,
    )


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
                if os.name != "nt":
                    try:
                        os.chmod(target, 0o600)
                    except OSError:
                        pass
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
