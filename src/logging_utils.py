"""Structured persistent file logging with sensitive fragment masking and cross-process rotation lock."""

from __future__ import annotations

import hashlib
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
_VALID_STAGE_STATUSES = frozenset({"ok", "fallback", "skipped", "error"})

_IBAN_MASK_RE = re.compile(r"\b([A-Z]{2}\d{2})(?:[\s\-]?[A-Z0-9]{4}){2,7}(?:[\s\-]?[A-Z0-9]{1,4})?\b")
_CARD_MASK_RE = re.compile(r"\b(\d{4})[ \-]?(\d{4})[ \-]?(\d{4})[ \-]?(\d{4})\b")
_PHONE_INTL_RE = re.compile(r"(?<!\d)(\+\d{1,3}(?:[ \t\-.()]*\d){6,14})(?!\d)")
_PHONE_PAREN_RE = re.compile(r"(?<!\d)((?:\d[ \t\-]*)?\([ \t]*\d{2,5}[ \t]*\)(?:[ \t\-.]*\d){5,10})(?!\d)")
_EMAIL_MASK_RE = re.compile(r"\b([A-Za-z0-9._%+\-]{1,2})[A-Za-z0-9._%+\-]*@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b")
_URL_CRED_MASK_RE = re.compile(r"(https?://)([^/\s@'\"]+)@")
_LONG_DIGITS_RE = re.compile(r"\b(\d{2})\d{6,16}(\d{2})\b")
_HOME_MAC_RE = re.compile(r"/Users/[^/\s\"']+")
_HOME_LINUX_RE = re.compile(r"/home/[^/\s\"']+")
_HOME_WIN_RE = re.compile(r"([A-Za-z]):(?:\\{1,2}|/)Users(?:\\{1,2}|/)[^\\/\s\"']+", re.IGNORECASE)
_POSIX_ABS_PATH_RE = re.compile(r"/(?:Users|home|var|tmp|private|Volumes|opt|etc|mnt|srv)/[^\s\"'<>|;,)}\]]+")
_POSIX_NONHOME_PATH_RE = re.compile(r"/(?:var|tmp|private|Volumes|opt|etc|mnt|srv)/[^\s\"'<>|;,)}\]]+")
_WIN_DRIVE_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"'<>|;,)}\]]+")
_WIN_DRIVE_FWD_PATH_RE = re.compile(r"[A-Za-z]:/[^\s\"'<>|;,)}\]]+")
_REL_VAULT_PATH_RE = re.compile(
    r"\b(?:data/(?:archive|originals|inbox|quarantine|parsed|backups|db|obsidian_vault)|INBOX_DROP_HERE)/[^\s\"'<>|;,)}\]]+"
)
_SENSITIVE_KEY_TOKENS = ("key", "pass", "secret", "token", "auth")
_TEXT_LEN_FIELDS = frozenset({"query", "fact", "summary", "text", "notes", "note", "reason"})
_PATH_AND_NAME_KEYS = frozenset(
    {
        "filename",
        "original_filename",
        "file",
        "zip",
        "member",
        "path",
        "file_path",
        "source_path",
        "archive_path",
        "original_path",
        "watched_path",
        "target_path",
        "src_path",
        "dest_path",
        "dir",
        "directory",
        "quarantine_path",
        "backup_path",
        "md_path",
        "json_path",
        "screenshot_path",
    }
)
_META_REDACT_KEYS = frozenset(
    {
        "folder",
        "topic",
        "subject",
        "sender",
        "recipient",
        "mailbox",
        "imap_user",
        "imap_host",
        "username",
        "email",
    }
)
_FILENAME_LIST_KEYS = frozenset({"quarantine_retryable_files", "missing_files"})
_SAFE_SUFFIX_RE = re.compile(r"^\.[A-Za-z0-9]{1,11}$")
_LOG_JSON_FILENAME_RE = re.compile(r'("filename"\s*:\s*")((?:\\.|[^"\\])*)(")')
_LOG_KV_FILENAME_RE = re.compile(r'(\bfilename=)("(?:\\.|[^"\\])*"|[^\s|,;"\'}]+)')
_PATH_KEYS_RE = "|".join(sorted(_PATH_AND_NAME_KEYS, key=len, reverse=True))
_META_KEYS_RE = "|".join(sorted(_META_REDACT_KEYS, key=len, reverse=True))
_LOG_JSON_PATH_RE = re.compile(rf'("(?:{_PATH_KEYS_RE})"\s*:\s*")((?:\\.|[^"\\])*)(")', re.IGNORECASE)
_LOG_KV_PATH_RE = re.compile(rf'(\b(?:{_PATH_KEYS_RE})=)("(?:\\.|[^"\\])*"|[^\s|,;"\'\}}]+)', re.IGNORECASE)
_LOG_JSON_META_RE = re.compile(rf'("(?:{_META_KEYS_RE})"\s*:\s*")((?:\\.|[^"\\])*)(")', re.IGNORECASE)
_LOG_KV_META_RE = re.compile(rf'(\b(?:{_META_KEYS_RE})=)("(?:\\.|[^"\\])*"|[^\s|,;"\'\}}]+)', re.IGNORECASE)


def _safe_suffix(val: str) -> str:
    suf = Path(val).suffix
    return suf if len(suf) <= 12 and _SAFE_SUFFIX_RE.match(suf) else ""


def opaque_file_ref(path_or_name: str | Path) -> str:
    """Return a non-reversible opaque file token preserving only a validated short extension."""
    raw = str(path_or_name or "")
    if not raw:
        return ""
    digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:8]
    return f"[FILE:{digest}]{_safe_suffix(raw)}"


def _redact_meta(val: str) -> str:
    if not val:
        return ""
    digest = hashlib.sha256(val.encode("utf-8", "replace")).hexdigest()[:8]
    return f"[META:{digest}]"


def _mask_phone(match: re.Match[str]) -> str:
    raw = match.group(1)
    return f"{raw[:2]}***{raw[-2:]}"


def _redact_filename(val: str) -> str:
    if not val:
        return ""
    return f"[REDACTED]{_safe_suffix(val)}"


def _replace_path_redacted(match: re.Match[str]) -> str:
    return f"[PATH_REDACTED]{_safe_suffix(match.group(0))}"


def _mask_log_filenames(line: str, *, opaque: bool = False) -> str:
    if opaque:
        def _repl_json_p(m: re.Match[str]) -> str:
            return f"{m.group(1)}{opaque_file_ref(m.group(2))}{m.group(3)}"

        def _repl_kv_p(m: re.Match[str]) -> str:
            raw = m.group(2)
            if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
                return f'{m.group(1)}"{opaque_file_ref(raw[1:-1])}"'
            return f"{m.group(1)}{opaque_file_ref(raw)}"

        def _repl_json_m(m: re.Match[str]) -> str:
            return f"{m.group(1)}{_redact_meta(m.group(2))}{m.group(3)}"

        def _repl_kv_m(m: re.Match[str]) -> str:
            raw = m.group(2)
            if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
                return f'{m.group(1)}"{_redact_meta(raw[1:-1])}"'
            return f"{m.group(1)}{_redact_meta(raw)}"

        s = _LOG_JSON_PATH_RE.sub(_repl_json_p, line)
        s = _LOG_KV_PATH_RE.sub(_repl_kv_p, s)
        s = _LOG_JSON_META_RE.sub(_repl_json_m, s)
        return _LOG_KV_META_RE.sub(_repl_kv_m, s)

    def _repl_json(m: re.Match[str]) -> str:
        return f"{m.group(1)}{_redact_filename(m.group(2))}{m.group(3)}"

    def _repl_kv(m: re.Match[str]) -> str:
        raw = m.group(2)
        if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
            return f'{m.group(1)}"{_redact_filename(raw[1:-1])}"'
        return f"{m.group(1)}{_redact_filename(raw)}"

    s = _LOG_JSON_FILENAME_RE.sub(_repl_json, line)
    return _LOG_KV_FILENAME_RE.sub(_repl_kv, s)


def _mask_string(val: str, *, strict_paths: bool = False) -> str:
    s = _URL_CRED_MASK_RE.sub(r"\1***@", val)
    s = _IBAN_MASK_RE.sub(lambda m: f"{m.group(1)}***MASKED***", s)
    s = _CARD_MASK_RE.sub(lambda m: f"{m.group(1)}********{m.group(4)}", s)
    s = _PHONE_INTL_RE.sub(_mask_phone, s)
    s = _PHONE_PAREN_RE.sub(_mask_phone, s)
    if strict_paths:
        s = _EMAIL_MASK_RE.sub("[EMAIL_REDACTED]", s)
    else:
        s = _EMAIL_MASK_RE.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", s)
    s = _LONG_DIGITS_RE.sub(lambda m: f"{m.group(1)}******{m.group(2)}", s)
    s = _REL_VAULT_PATH_RE.sub(_replace_path_redacted, s)
    if strict_paths:
        s = _POSIX_ABS_PATH_RE.sub(_replace_path_redacted, s)
        s = _WIN_DRIVE_PATH_RE.sub(_replace_path_redacted, s)
        s = _WIN_DRIVE_FWD_PATH_RE.sub(_replace_path_redacted, s)
    else:
        s = _POSIX_NONHOME_PATH_RE.sub(_replace_path_redacted, s)
        s = _HOME_MAC_RE.sub("/Users/***", s)
        s = _HOME_LINUX_RE.sub("/home/***", s)
        s = _HOME_WIN_RE.sub(lambda m: f"{m.group(1)}:\\Users\\***", s)
    return s


_DIAG_DOC_FILE_KEYS = frozenset(
    {
        "filename",
        "original_filename",
        "source_path",
        "archive_path",
        "original_path",
        "quarantine_path",
        "md_path",
        "json_path",
        "screenshot_path",
    }
)


def _sanitize_value(
    obj: Any,
    *,
    collapse_text_fields: bool,
    max_list_items: int,
    redact_filenames: bool = False,
    strict_privacy: bool = False,
    redact_diag_strict: bool = False,
) -> Any:
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, Path):
        return opaque_file_ref(obj) if strict_privacy else _mask_string(str(obj), strict_paths=strict_privacy)
    if isinstance(obj, str):
        return _mask_string(obj, strict_paths=strict_privacy)
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            out_k = _mask_string(str(k), strict_paths=strict_privacy) if isinstance(k, Path) else k
            if any(tok in kl for tok in _SENSITIVE_KEY_TOKENS):
                out[out_k] = "[REDACTED]"
            elif collapse_text_fields and kl in _TEXT_LEN_FIELDS and isinstance(v, str):
                out[out_k] = f"[len:{len(v)}]"
            elif (strict_privacy and kl in _PATH_AND_NAME_KEYS or redact_diag_strict and kl in _DIAG_DOC_FILE_KEYS) and isinstance(v, (str, Path)):
                out[out_k] = opaque_file_ref(v)
            elif (strict_privacy and kl in _PATH_AND_NAME_KEYS or redact_diag_strict and kl in _DIAG_DOC_FILE_KEYS) and isinstance(v, (list, tuple)):
                limit = max(1, int(max_list_items))
                out[out_k] = [
                    opaque_file_ref(x)
                    if isinstance(x, (str, Path))
                    else _sanitize_value(
                        x,
                        collapse_text_fields=collapse_text_fields,
                        max_list_items=limit,
                        redact_filenames=redact_filenames,
                        strict_privacy=strict_privacy,
                        redact_diag_strict=redact_diag_strict,
                    )
                    for x in v[:limit]
                ]
            elif (strict_privacy or redact_diag_strict) and kl in _META_REDACT_KEYS and isinstance(v, str):
                out[out_k] = _redact_meta(v)
            elif (strict_privacy or redact_diag_strict) and kl in _META_REDACT_KEYS and isinstance(v, (list, tuple)):
                limit = max(1, int(max_list_items))
                out[out_k] = [
                    _redact_meta(x)
                    if isinstance(x, str)
                    else _sanitize_value(
                        x,
                        collapse_text_fields=collapse_text_fields,
                        max_list_items=limit,
                        redact_filenames=redact_filenames,
                        strict_privacy=strict_privacy,
                        redact_diag_strict=redact_diag_strict,
                    )
                    for x in v[:limit]
                ]
            elif redact_filenames and kl == "filename" and isinstance(v, (str, Path)):
                out[out_k] = opaque_file_ref(v) if (strict_privacy or redact_diag_strict) else _redact_filename(str(v))
            elif redact_filenames and kl in _FILENAME_LIST_KEYS and isinstance(v, (list, tuple)):
                limit = max(1, int(max_list_items))
                out[out_k] = [
                    (opaque_file_ref(x) if (strict_privacy or redact_diag_strict) else _redact_filename(str(x)))
                    if isinstance(x, (str, Path))
                    else _sanitize_value(
                        x,
                        collapse_text_fields=collapse_text_fields,
                        max_list_items=limit,
                        redact_filenames=redact_filenames,
                        strict_privacy=strict_privacy,
                        redact_diag_strict=redact_diag_strict,
                    )
                    for x in v[:limit]
                ]
            elif redact_filenames and kl == "recent_logs" and isinstance(v, (list, tuple)):
                limit = max(1, int(max_list_items))
                out[out_k] = [
                    _mask_log_filenames(_mask_string(x, strict_paths=strict_privacy), opaque=(strict_privacy or redact_diag_strict))
                    if isinstance(x, str)
                    else _sanitize_value(
                        x,
                        collapse_text_fields=collapse_text_fields,
                        max_list_items=limit,
                        redact_filenames=redact_filenames,
                        strict_privacy=strict_privacy,
                        redact_diag_strict=redact_diag_strict,
                    )
                    for x in v[:limit]
                ]
            else:
                out[out_k] = _sanitize_value(
                    v,
                    collapse_text_fields=collapse_text_fields,
                    max_list_items=max_list_items,
                    redact_filenames=redact_filenames,
                    strict_privacy=strict_privacy,
                    redact_diag_strict=redact_diag_strict,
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
                strict_privacy=strict_privacy,
                redact_diag_strict=redact_diag_strict,
            )
            for x in obj[:limit]
        ]
    return (
        _mask_string(str(obj), strict_paths=strict_privacy)
        if not isinstance(obj, (bytes, bytearray))
        else f"[bytes:{len(obj)}]"
    )


def _sanitize_details(obj: Any) -> Any:
    return _sanitize_value(
        obj,
        collapse_text_fields=True,
        max_list_items=50,
        redact_filenames=True,
        strict_privacy=True,
    )


def sanitize_diagnostics_payload(
    obj: Any,
    *,
    max_list_items: int = 100,
    redact_filenames: bool = False,
    strict_privacy: bool = False,
) -> Any:
    """Recursively mask private home paths, credentials, tokens, and PII in diagnostic exports."""
    return _sanitize_value(
        obj,
        collapse_text_fields=bool(strict_privacy),
        max_list_items=max_list_items,
        redact_filenames=redact_filenames or bool(strict_privacy),
        strict_privacy=False,
        redact_diag_strict=bool(strict_privacy),
    )


def _sanitize_header_token(val: str) -> str:
    return str(val or "").replace("\r", "").replace("\n", "").replace("|", "_")


def log_event(
    logs_dir: Path | None,
    component: str,
    event: str,
    details: dict[str, Any] | None = None,
    level: str = "INFO",
    log_name: str = "harness.log",
) -> None:
    """Append a structured UTC log line to data/logs/<log_name> with strict privacy redaction and rotation lock."""
    if logs_dir is None:
        return
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(logs_dir, 0o700)
            except OSError:
                pass
        fname = log_name if log_name in _ALLOWED_LOG_FILES else "harness.log"
        target = logs_dir / fname
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        clean_level = _sanitize_header_token(level.upper())
        clean_component = _sanitize_header_token(component)
        clean_event = _sanitize_header_token(event)
        sanitized = _sanitize_details(details or {})
        payload = json.dumps(sanitized, ensure_ascii=False, separators=(",", ":"))
        line = f"{ts} | {clean_level} | {clean_component} | {clean_event} | {payload}\n"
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
                    for p in (target, lock_file):
                        try:
                            os.chmod(p, 0o600)
                        except OSError:
                            pass
    except Exception:
        # Logging must never break ingestion, MCP, or Web UI operations.
        return


def log_stage(
    logs_dir: Path | None,
    component: str,
    stage: str,
    status: str,
    *,
    doc_id: str = "",
    ext: str = "",
    duration_ms: float | int | None = None,
    details: dict[str, Any] | None = None,
    level: str | None = None,
) -> None:
    """Emit a compact structured pipeline stage event into harness.log with privacy redaction."""
    if logs_dir is None:
        return
    try:
        raw_status = str(status or "").strip().lower()
        if raw_status in _VALID_STAGE_STATUSES:
            norm_status = raw_status
        elif raw_status in {"fail", "failed", "err"}:
            norm_status = "error"
        elif raw_status in {"warn", "warning"}:
            norm_status = "fallback"
        elif raw_status in {"skip", "ignored"}:
            norm_status = "skipped"
        else:
            norm_status = "ok"

        eff_level = (
            level
            if level is not None
            else ("ERROR" if norm_status == "error" else "WARNING" if norm_status == "fallback" else "INFO")
        )
        clean_stage = _sanitize_header_token(str(stage or "").strip())
        payload: dict[str, Any] = dict(details) if isinstance(details, dict) else {}
        payload["stage"] = clean_stage
        payload["status"] = norm_status
        if doc_id:
            payload["doc_id"] = str(doc_id)[:12]
        if ext:
            ext_val = str(ext).strip().lower()
            if ext_val and not ext_val.startswith("."):
                ext_val = f".{ext_val}"
            if len(ext_val) <= 12 and _SAFE_SUFFIX_RE.match(ext_val):
                payload["ext"] = ext_val
        if duration_ms is not None:
            if isinstance(duration_ms, int) and not isinstance(duration_ms, bool):
                payload["duration_ms"] = duration_ms
            else:
                payload["duration_ms"] = round(float(duration_ms), 2)
        log_event(logs_dir, component, f"stage:{clean_stage}" if clean_stage else "stage", payload, level=eff_level)
    except Exception:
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
