"""FastAPI Web UI backend with loopback+CSRF guard, encrypted core handling, native OS actions, and nested folders."""

from __future__ import annotations

import csv
import difflib
import hashlib
import hmac
import html
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal
from urllib.parse import quote, urlsplit

import anyio
import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import HarnessConfig, check_sensitive_system_path, normalize_folder_path, resolve_path, to_portable_relpath
from .desktop_integration import DOCVAULT_ICON_SVG, create_desktop_shortcut, get_desktop_shortcut_status, ui_base_url
from .i18n import list_supported_locales, resolve_locale, tag_display_name, topic_display_name
from .i18n import t as i18n_t
from .crypto_vault import (
    VaultKeyError,
    clear_session_master_key,
    close_vault_sessions,
    ensure_or_init_master_key,
    get_vault_key_status,
    is_manually_locked,
    read_protected_bytes,
    read_protected_text,
    refresh_active_vault_session,
    rekey_vault,
    resolve_master_key_with_source,
    seal_active_vault_session,
    set_session_master_key,
    verify_vault_passphrase,
    write_protected_bytes,
    write_protected_text,
)
from .db import HarnessDB, create_full_archive_backup
from .embedder import LocalEmbedder
from .hardware import (
    detect_hardware,
    get_compute_plan,
    get_resource_guard,
    is_calibration_running,
    load_cached_calibration,
    run_hardware_calibration,
)
from .archive_intel import _compute_source_hash, _fetch_docs_for_dossier, compile_dossier_context, lint_archive as run_lint_archive
from .evidence import build_compact_evidence
from .ingest import (
    build_canonical_filename,
    clear_quarantine_files,
    count_pending_inbox_files,
    delete_quarantine_file,
    ingest_file,
    ingest_pending_inbox,
    list_quarantine_files,
    mark_archive_write,
    move_to_topic_folder,
    retry_quarantine_file,
    scan_all_sources,
    sync_watched_folders,
    validate_watched_folder_path,
)
from .intake_channels import MobileUploadManager, _render_mobile_upload_html, sync_imap_accounts
from .logging_utils import log_event, log_stage, opaque_file_ref, read_recent_logs, sanitize_diagnostics_payload
from .mcp_server import cleanup_all_temp_vlm_images, create_http_mcp_app
from .obsidian_export import export_obsidian_vault as run_export_obsidian_vault
from .ocr_quality import is_apple_vision_available
from .os_actions import open_file_natively, pick_folder_dialog, reveal_file_in_os, resolve_safe_user_file
from .parser import (
    SUPPORTED_EXTENSIONS,
    VISUAL_OCR_EXTENSIONS,
    convert_heic_to_png_bytes,
    extract_entities,
    extract_markdown_tables,
    render_pdf_pages_to_bytes,
)
from .retrieval_filters import SearchTrace, parse_metadata_filter
from .runtime import get_model_manager, get_shared_pipeline
from .scan_ops import merge_pdf_documents, rotate_pdf_pages, split_pdf_document, write_searchable_pdf
from .vault_ipc import clear_key_in_coordinator, push_key_to_coordinator
from .web_events import attach_ipc_bridge, event_bus, schedule_obsidian_export
from .web_jobs import job_manager

mobile_upload_manager = MobileUploadManager()
_HTTP_MCP_APP = create_http_mcp_app(path="/")
_MOBILE_UPLOAD_ROUTE_RE = re.compile(r"^/mobile-upload/([^/]+)$")


@asynccontextmanager
async def _app_lifespan(fastapi_app: FastAPI) -> Any:
    if _HTTP_MCP_APP is not None and hasattr(_HTTP_MCP_APP, "lifespan"):
        async with _HTTP_MCP_APP.lifespan(fastapi_app):
            yield
    else:
        yield


app = FastAPI(title="DocVault — Portable Document Harness", lifespan=_app_lifespan)

_ORIG_LOCAL_EMBEDDER = LocalEmbedder
_LOOPBACK_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}
_BROWSER_PREVIEW_EXTS = {
    ".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".txt",
    ".mp3", ".wav", ".m4a", ".ogg", ".opus", ".flac", ".aac", ".webm",
}
_AUDIO_MEDIA_TYPES: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".webm": "audio/webm",
}
_IMAGE_MEDIA_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".bmp": "image/bmp",
    ".gif": "image/gif",
}
_MAX_UPLOAD_BYTES = 200 * 1024 * 1024
SESSION_TOKEN = secrets.token_urlsafe(32)

_UNLOCK_FAIL_LOCK = threading.Lock()
_UNLOCK_FAILS: dict[str, list[float]] = {}
_RENDER_LOCKS_GUARD = threading.Lock()
_RENDER_LOCKS: dict[tuple[str, int], threading.Lock] = {}


def _parse_host_header(raw: str) -> tuple[str, int | None] | None:
    val = (raw or "").strip().lower()
    if not val or any(c.isspace() for c in val) or "/" in val or "@" in val:
        return None
    if val.startswith("["):
        if val == "[::1]":
            return ("::1", None)
        if val.startswith("[::1]:"):
            port_str = val[6:]
            if not port_str.isdigit():
                return None
            port = int(port_str)
            return ("::1", port) if 1 <= port <= 65535 else None
        return None
    if ":" in val:
        host, port_str = val.split(":", 1)
        if not host or not port_str.isdigit():
            return None
        port = int(port_str)
        return (host, port) if 1 <= port <= 65535 else None
    return (val, None)


def _parse_url_origin(url_val: str) -> tuple[str, str, int | None] | None:
    raw = (url_val or "").strip()
    if not raw or raw == "null":
        return None
    try:
        parsed = urlsplit(raw)
        scheme = (parsed.scheme or "").lower()
        if scheme not in {"http", "https"} or not parsed.hostname:
            return None
        return (scheme, parsed.hostname.lower(), parsed.port)
    except ValueError:
        return None


async def _send_json_error(send: Send, status_code: int, detail: str) -> None:
    body = json.dumps({"detail": detail}, ensure_ascii=False).encode("utf-8")
    headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"no-referrer"),
    ]
    await send({"type": "http.response.start", "status": status_code, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


def _is_pytest_process() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST")) or ("pytest" in sys.modules)


def _is_testclient_scope(scope: Scope) -> bool:
    client = scope.get("client")
    return bool(isinstance(client, (tuple, list)) and len(client) >= 1 and str(client[0]) == "testclient")


def _is_loopback_peer(scope: Scope) -> bool:
    client = scope.get("client")
    if not isinstance(client, (tuple, list)) or len(client) < 1:
        return False
    raw_ip = str(client[0] or "").strip().split("%", 1)[0]
    if not raw_ip:
        return False
    try:
        return bool(ipaddress.ip_address(raw_ip).is_loopback)
    except ValueError:
        return False


def _extract_cookie_token(raw_cookie: str, name: str = "dv_token") -> str:
    if not raw_cookie:
        return ""
    for part in raw_cookie.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k.strip() == name:
            return v.strip().strip('"')
    return ""


def _reset_vault_auth_rate_limit() -> None:
    with _UNLOCK_FAIL_LOCK:
        _UNLOCK_FAILS.clear()


class _SecurityMiddleware:
    """Pure ASGI loopback, CSRF, session-token, and security-header middleware (no SSE buffering)."""

    def __init__(self, app_inner: ASGIApp) -> None:
        self.app = app_inner

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        headers_raw = scope.get("headers") or ()
        raw_hosts = [v.decode("latin-1") for k, v in headers_raw if k.lower() == b"host"]
        if len(raw_hosts) != 1:
            await _send_json_error(send, 403, "Forbidden Host header")
            return
        host_pair = _parse_host_header(raw_hosts[0])
        if host_pair is None:
            await _send_json_error(send, 403, f"Forbidden Host header: {raw_hosts[0]}")
            return

        headers_ci = {k.lower(): v.decode("latin-1") for k, v in headers_raw}
        req_scheme = str(scope.get("scheme") or "http").lower()
        expected_origin = (req_scheme, host_pair[0], host_pair[1])
        method = str(scope.get("method") or "GET").upper()
        in_test_client = _is_pytest_process() and _is_testclient_scope(scope)

        # Enforce real TCP loopback peer IP on the main Web UI + MCP server (LAN QR uses its own isolated socket)
        if not in_test_client and not _is_loopback_peer(scope):
            await _send_json_error(send, 403, "Forbidden: DocVault Web UI and MCP accept loopback connections only")
            return

        # Strictly scoped loopback mobile upload route (LAN phones use MobileUploadManager's isolated socket)
        mobile_match = _MOBILE_UPLOAD_ROUTE_RE.match(path)
        is_valid_mobile_route = False
        if mobile_match:
            sess = mobile_upload_manager.validate_token(mobile_match.group(1))
            if sess is None:
                await _send_json_error(send, 403, "Invalid or expired mobile upload session")
                return
            is_valid_mobile_route = True

        # Strictly scoped exception 2: local loopback Streamable HTTP MCP endpoint (/mcp)
        is_mcp_route = path == "/mcp" or path.startswith("/mcp/")

        allowed_hosts = set(_LOOPBACK_HOSTNAMES)
        if in_test_client:
            allowed_hosts.add("testserver")
        if host_pair[0] not in allowed_hosts:
            await _send_json_error(send, 403, f"Forbidden Host header: {raw_hosts[0]}")
            return

        origin = headers_ci.get(b"origin")
        if origin:
            ori_origin = _parse_url_origin(origin)
            if ori_origin is None or ori_origin != expected_origin:
                await _send_json_error(send, 403, f"CSRF protection: untrusted origin '{origin}'")
                return

        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            referer = headers_ci.get(b"referer")
            if referer:
                ref_origin = _parse_url_origin(referer)
                if ref_origin is None or ref_origin != expected_origin:
                    await _send_json_error(send, 403, f"CSRF protection: untrusted referer '{referer}'")
                    return

        enforce_token = (not in_test_client) or (headers_ci.get(b"x-docvault-enforce-token") == "1")

        if is_mcp_route:
            try:
                cfg_mcp = _load_cfg()
            except Exception:
                cfg_mcp = None
            if cfg_mcp is not None and not cfg_mcp.mcp_http_enabled:
                await _send_json_error(send, 404, "HTTP MCP endpoint is disabled")
                return
            expected_tok = os.environ.get(cfg_mcp.mcp_http_token_env, "").strip() if cfg_mcp is not None else ""
            if cfg_mcp is not None and (cfg_mcp.mcp_http_require_token or expected_tok):
                auth_hdr = headers_ci.get(b"authorization", "").strip()
                provided = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
                if not expected_tok or not provided or not hmac.compare_digest(provided, expected_tok):
                    await _send_json_error(send, 401, "Missing or invalid HTTP MCP bearer token")
                    return
        elif not is_valid_mobile_route and enforce_token:
            tok = headers_ci.get(b"x-docvault-token", "")
            tok_ok = bool(tok and hmac.compare_digest(tok, SESSION_TOKEN))
            if method in {"POST", "PUT", "PATCH", "DELETE"}:
                if not tok_ok:
                    await _send_json_error(send, 403, "CSRF protection: missing or invalid DocVault session token")
                    return
            elif method in {"GET", "HEAD"} and path.startswith("/api/") and path != "/api/health":
                cookie_tok = _extract_cookie_token(headers_ci.get(b"cookie", ""), "dv_token")
                cookie_ok = bool(cookie_tok and hmac.compare_digest(cookie_tok, SESSION_TOKEN))
                if not (tok_ok or cookie_ok):
                    await _send_json_error(send, 401, "Missing or invalid DocVault session token")
                    return

        async def _send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                hdrs: list[tuple[bytes, bytes]] = list(message.get("headers") or ())

                def _set_hdr(name: bytes, val: bytes) -> None:
                    nonlocal hdrs
                    low = name.lower()
                    hdrs = [(k, v) for k, v in hdrs if k.lower() != low]
                    hdrs.append((name, val))

                _set_hdr(b"x-content-type-options", b"nosniff")
                _set_hdr(b"x-frame-options", b"DENY")
                _set_hdr(b"referrer-policy", b"no-referrer")
                if path in {"/", "/index.html"}:
                    _set_hdr(b"cache-control", b"no-cache")
                elif path.startswith("/assets/"):
                    _set_hdr(b"cache-control", b"public, max-age=31536000, immutable")
                set_cookie_paths = {"/", "/index.html"}
                if in_test_client and not enforce_token:
                    set_cookie_paths.add("/api/status")
                if method == "GET" and path in set_cookie_paths and int(message.get("status", 200)) < 400:
                    cookie = f"dv_token={SESSION_TOKEN}; HttpOnly; SameSite=Strict; Path=/".encode("ascii")
                    hdrs.append((b"set-cookie", cookie))
                message = {**message, "headers": hdrs}
            await send(message)

        await self.app(scope, receive, _send_with_headers)


app.add_middleware(_SecurityMiddleware)


@app.exception_handler(VaultKeyError)
async def _vault_locked_handler(_request: Request, exc: VaultKeyError) -> JSONResponse:
    return JSONResponse(status_code=423, content={"detail": str(exc), "vault_locked": True})


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class VaultUnlockRequest(BaseModel):
    passphrase: str
    remember_keyring: bool = False


class VaultRekeyRequest(BaseModel):
    old_passphrase: str
    new_passphrase: str
    remember_keyring: bool = False


class FolderCreateRequest(BaseModel):
    path: str
    description: str = ""


class FolderRenameRequest(BaseModel):
    old_path: str
    new_path: str


class UploadPreflightItem(BaseModel):
    name: str
    size: int = 0
    sha256: str = ""


class UploadPreflightRequest(BaseModel):
    files: list[UploadPreflightItem] = Field(default_factory=list)


class MemoryRequest(BaseModel):
    topic: str
    fact: str
    doc_id: str = ""
    privacy_level: str = "standard"


class MemoryUpdateRequest(BaseModel):
    topic: str | None = None
    fact: str | None = None
    privacy_level: str | None = None


class TagDefinitionRequest(BaseModel):
    tag_type: str
    label: str
    description: str = ""
    regex_pattern: str = ""
    table_column_hints: list[str] = Field(default_factory=list)
    link_documents: bool = True
    rescan_existing: bool = True


class TagPreviewRequest(BaseModel):
    example: str = ""
    regex_pattern: str = ""
    table_column_hints: list[str] = Field(default_factory=list)


class AddDocumentTagRequest(BaseModel):
    tag_type: str
    value: str
    label: str = ""
    status: str = "verified"
    page_num: int = 1
    table_idx: int = 0
    note: str = ""


class ReviewTagRequest(BaseModel):
    status: str
    new_value: str | None = None
    note: str | None = None


class RecheckTagsRequest(BaseModel):
    doc_id: str | None = None
    mark_stale_needs_review: bool = True


class RecheckDocRequest(BaseModel):
    reason: str = ""


class RelationReviewRequest(BaseModel):
    action: str = "verify"
    evidence_note: str = ""


class RelationCreateRequest(BaseModel):
    source_doc_id: str
    target_doc_id: str
    relation_type: str = "agent_related"
    shared_value: str = "manual"
    evidence_note: str = ""


class PageMarkdownUpdateRequest(BaseModel):
    markdown_text: str
    clear_vlm_flag: bool = True


class MetadataUpdateRequest(BaseModel):
    topic: str | None = None
    summary: str | None = None
    doc_date: str | None = None
    locked_fields: list[str] | None = None
    unlock_fields: list[str] | None = None
    replace_locked_fields: bool = False
    lock_edited_fields: bool = True


class CompareDocsRequest(BaseModel):
    old_doc_id: str
    new_doc_id: str
    max_diff_chars: int = Field(default=8000, ge=200, le=30000)


class SupersedeDocRequest(BaseModel):
    new_doc_id: str = ""
    evidence_note: str = ""
    clear: bool = False


class QuarantineRetryRequest(BaseModel):
    filename: str
    password: str = ""


class ConnectRegisterRequest(BaseModel):
    client: str
    target_file: str | None = None


class EventCreateRequest(BaseModel):
    title: str
    event_date: str
    event_time: str = ""
    category: str = "meeting"
    location: str = ""
    person_or_org: str = ""
    notes: str = ""
    doc_id: str = ""
    reminder_days: int = 3
    privacy_level: str = "standard"


class EventStatusRequest(BaseModel):
    status: str
    notes: str | None = None


class EventUpdateRequest(BaseModel):
    title: str | None = None
    event_date: str | None = None
    event_time: str | None = None
    category: str | None = None
    location: str | None = None
    person_or_org: str | None = None
    notes: str | None = None
    doc_id: str | None = None
    status: str | None = None
    reminder_days: int | None = None


class QuickNoteRequest(BaseModel):
    title: str
    content: str
    topic: str = "Заметки"
    note_type: str = "note"
    event_date: str = ""
    privacy_level: str = "standard"


class TodoCreateRequest(BaseModel):
    title: str
    priority: str = "normal"
    due_date: str = ""
    topic: str = "Задачи"
    notes: str = ""
    doc_id: str = ""
    notebook_id: int = 0
    privacy_level: str = "standard"


class TodoUpdateRequest(BaseModel):
    title: str | None = None
    done: bool | None = None
    priority: str | None = None
    due_date: str | None = None
    topic: str | None = None
    notes: str | None = None
    doc_id: str | None = None
    privacy_level: str | None = None


class NotebookCreateRequest(BaseModel):
    title: str
    topic: str = "Заметки"
    content: str = ""
    doc_id: str = ""
    pinned: bool = False
    privacy_level: str = "standard"


class NotebookUpdateRequest(BaseModel):
    title: str | None = None
    topic: str | None = None
    content: str | None = None
    append: bool = False
    doc_id: str | None = None
    pinned: bool | None = None
    privacy_level: str | None = None


class DownloadZipRequest(BaseModel):
    doc_ids: list[str] = Field(default_factory=list)
    topic: str = ""
    include_markdown: bool = True


class RestoreBackupRequest(BaseModel):
    backup_name: str


class BulkDocActionRequest(BaseModel):
    doc_ids: list[str] = Field(default_factory=list)
    action: str
    topic: str = ""
    reason: str = ""
    delete_archive_files: bool = True
    delete_original_files: bool = False
    permanent: bool = False


class TrashRestoreRequest(BaseModel):
    doc_ids: list[str] = Field(default_factory=list)


class TrashPurgeRequest(BaseModel):
    retention_days: int = Field(default=30, ge=0, le=3650)
    purge_all: bool = False
    doc_ids: list[str] = Field(default_factory=list)
    delete_archive_files: bool = True
    delete_original_files: bool = False


class UpdateApplyRequest(BaseModel):
    autostash: bool = False


class RotatePdfRequest(BaseModel):
    rotations: dict[str, int] = Field(default_factory=dict)


class SplitPdfRequest(BaseModel):
    ranges: list[list[int]] | None = None
    auto_blank_split: bool = False


class MergePdfRequest(BaseModel):
    doc_ids: list[str] = Field(default_factory=list)
    duplex_interleave: bool = False
    reverse_back: bool = False


class ImapSyncRequest(BaseModel):
    account_id: str = ""
    limit: int = Field(default=25, ge=1, le=200)


class MobileUploadSessionRequest(BaseModel):
    target_topic: str = ""
    ttl_sec: int | None = Field(default=None, ge=30, le=86400)
    max_files: int = Field(default=20, ge=1, le=200)


class DossierCompileRequest(BaseModel):
    entity_key: str = ""
    doc_ids: list[str] | None = None
    title: str = ""
    topic: str = "Досье"
    save: bool = False


class SystemPreferencesRequest(BaseModel):
    language: str | None = None
    auto_open_ui: bool | None = None
    auto_open_ui_cooldown_sec: int | None = None
    auto_watch_archive: bool | None = None
    fallback_scan_interval_sec: int | None = None
    performance_profile: str | None = None
    performance_device: str | None = None
    max_workers: int | None = None
    parse_timeout_sec: int | None = None
    min_free_ram_mb: int | None = None
    gpu_oom_fallback: bool | None = None
    updates_auto_check: bool | None = None
    updates_check_interval_hours: int | None = None
    updates_auto_apply_lightweight: bool | None = None


class ArchiveUpgradeRequest(BaseModel):
    scope: Literal["missing_only", "all"] = "missing_only"
    include_reparse: bool = True
    include_embeddings: bool = True
    include_chunks: bool = True
    include_tags_relations: bool = True
    include_quarantine: bool = False
    doc_ids: list[str] | None = None


class RestartRequest(BaseModel):
    force: bool = False


class ShutdownRequest(BaseModel):
    force: bool = False


class CreateShortcutRequest(BaseModel):
    mode: str = "smart"


class ResetVaultRequest(BaseModel):
    confirm: str
    create_backup_first: bool = True


class WatchedFolderCreateRequest(BaseModel):
    path: str
    target_topic: str = ""
    mode: str = "copy"
    recursive: bool = True
    preserve_subfolders: bool = False
    sync_now: bool = True


class WatchedFolderUpdateRequest(BaseModel):
    target_topic: str | None = None
    mode: str | None = None
    recursive: bool | None = None
    preserve_subfolders: bool | None = None
    enabled: bool | None = None


# ---------------------------------------------------------------------------
# Runtime Helpers
# ---------------------------------------------------------------------------


def _load_cfg() -> HarnessConfig:
    if _is_pytest_process():
        return HarnessConfig.load()
    return HarnessConfig.load_cached()


def _require_unlocked(cfg: HarnessConfig) -> None:
    if getattr(cfg, "encrypt_vault", False) and (not cfg.resolve_master_key() or is_manually_locked(cfg)):
        raise HTTPException(status_code=423, detail=i18n_t("vault_locked_error", cfg.effective_locale()))


def _harness_setup() -> Any:
    mod = sys.modules.get("setup")
    if mod is not None and hasattr(mod, "generate_mcp_configs"):
        return mod
    from . import setup_cli

    return setup_cli


def _get_embedder(cfg: HarnessConfig) -> LocalEmbedder:
    if LocalEmbedder is not _ORIG_LOCAL_EMBEDDER:
        return LocalEmbedder(cfg.embedding_model_name, cfg.embedder_cache_dir, ttl_seconds=cfg.model_idle_ttl_sec)
    return get_model_manager().get_embedder(cfg)


def _runtime() -> tuple[HarnessConfig, HarnessDB, LocalEmbedder]:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    attach_ipc_bridge(cfg)
    db = get_model_manager().get_db(cfg)
    embedder = _get_embedder(cfg)
    return cfg, db, embedder


def _seal(cfg: HarnessConfig) -> None:
    if cfg.encrypt_vault:
        seal_active_vault_session(cfg)


def _sanitize_spreadsheet_cell(val: Any) -> Any:
    if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + val
    return val


def _get_render_lock(doc_id: str, page_num: int) -> threading.Lock:
    key = (doc_id, int(page_num))
    with _RENDER_LOCKS_GUARD:
        if len(_RENDER_LOCKS) > 512:
            for k in [k for k, lk in _RENDER_LOCKS.items() if not lk.locked()]:
                _RENDER_LOCKS.pop(k, None)
        lk = _RENDER_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _RENDER_LOCKS[key] = lk
        return lk


def _etag_matches(request: Request, etag: str) -> bool:
    inm = request.headers.get("if-none-match", "").strip()
    if not inm:
        return False
    if inm == "*":
        return True
    target = etag.strip()
    for part in inm.split(","):
        cand = part.strip()
        if cand.startswith("W/"):
            cand = cand[2:].strip()
        if cand == target:
            return True
    return False


def _etag_response_for_bytes(request: Request, data: bytes, media_type: str) -> Response:
    etag = f'"{hashlib.sha256(data).hexdigest()[:24]}"'
    hdrs = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if _etag_matches(request, etag):
        return Response(status_code=304, headers=hdrs)
    return Response(content=data, media_type=media_type, headers=hdrs)


def _etag_response_for_file(request: Request, abs_path: Path, media_type: str) -> Response:
    st = abs_path.stat()
    etag = f'"{abs_path.name}-{st.st_size}-{st.st_mtime_ns}"'
    hdrs = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if _etag_matches(request, etag):
        return Response(status_code=304, headers=hdrs)
    return FileResponse(path=str(abs_path), media_type=media_type, headers=hdrs)


def _req_locale(request: Request | None = None, cfg: HarnessConfig | None = None, lang: str | None = None) -> str:
    q_lang = lang or (request.query_params.get("lang") if request is not None else None)
    acc = request.headers.get("accept-language") if request is not None else None
    return resolve_locale(preferred=q_lang, accept_language=acc, cfg=cfg)


def _safe_child_path(base_dir: Path, raw_name: str, *, fallback_name: str = "file") -> Path:
    """Resolve a single sanitized child filename strictly inside base_dir."""
    base_norm = os.path.normpath(os.path.realpath(str(base_dir)))
    leaf = os.path.basename(str(raw_name or "").replace("\\", "/")).strip()
    leaf = re.sub(r"[\x00-\x1f/\\]+", "_", leaf)
    if not leaf or leaf in {".", ".."}:
        leaf = fallback_name
    candidate = os.path.normpath(os.path.join(base_norm, leaf))
    if not candidate.startswith(base_norm + os.sep):
        raise HTTPException(status_code=400, detail="Invalid filename")
    return Path(candidate)


def _safe_parsed_path(cfg: HarnessConfig, raw_path: Any, fallback_name: str = "") -> Path | None:
    raw = str(raw_path or "").strip()
    if raw:
        cand = resolve_path(raw, cfg.root_dir)
    elif fallback_name:
        cand = cfg.parsed_dir / fallback_name
    else:
        return None
    if cand.is_symlink() or cand.with_name(cand.name + ".enc").is_symlink():
        return None
    try:
        parsed_root = cfg.parsed_dir.resolve()
        resolved = cand.resolve()
    except OSError:
        return None
    if resolved == parsed_root or not resolved.is_relative_to(parsed_root):
        return None
    return resolved


def _read_doc_markdown_text(cfg: HarnessConfig, db: HarnessDB, passport: dict[str, Any]) -> str:
    md_rel = str(passport.get("md_path") or "")
    abs_md = _safe_parsed_path(cfg, md_rel, f"{passport['doc_id']}.md")
    if abs_md is not None:
        passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
        try:
            return read_protected_text(abs_md, encrypt=cfg.encrypt_vault, passphrase=passphrase)
        except FileNotFoundError:
            pass
    pages = db.read_pages(passport["doc_id"], start_page=1, end_page=max(1, int(passport.get("page_count") or 100)))
    return "\n\n".join(f"<!-- Page {p['page_num']} -->\n{p['text']}" for p in pages)


# ---------------------------------------------------------------------------
# Health, SSE Events, Jobs & Vault Lock / Unlock / Rekey
# ---------------------------------------------------------------------------


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    try:
        vid = _load_cfg().vault_id
    except Exception:
        vid = ""
    return {"ok": True, "app": "docvault", "brand": "DocVault", "pid": os.getpid(), "vault_id": vid}


def _is_vault_locked_fail_closed() -> bool:
    try:
        cfg = _load_cfg()
        if getattr(cfg, "encrypt_vault", False):
            return bool(is_manually_locked(cfg) or not cfg.resolve_master_key())
        return False
    except Exception:
        return True


def _sse_event_allowed(event_type: str, data: dict[str, Any]) -> bool:
    if not _is_vault_locked_fail_closed():
        return True
    if event_type == "vault_locked":
        return True
    if event_type == "state_changed" and isinstance(data, dict) and (
        data.get("reason") == "vault_unlocked"
        or data.get("kind") in {"system_restarting", "system_shutting_down"}
    ):
        return True
    return False


@app.get("/api/events/stream")
async def api_events_stream() -> StreamingResponse:
    return StreamingResponse(
        event_bus.subscribe(event_filter=_sse_event_allowed),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/jobs")
def api_list_jobs(limit: int = Query(default=30, ge=1, le=200)) -> list[dict[str, Any]]:
    _require_unlocked(_load_cfg())
    return job_manager.list_jobs(limit=limit)


@app.get("/api/jobs/{job_id}")
def api_get_job(job_id: str) -> dict[str, Any]:
    _require_unlocked(_load_cfg())
    job = job_manager.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.post("/api/jobs/{job_id}/cancel")
def api_cancel_job(job_id: str) -> dict[str, Any]:
    _require_unlocked(_load_cfg())
    ok = job_manager.cancel(job_id)
    job = job_manager.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"ok": ok, "job_id": job_id, "job": job}


@app.get("/api/vault/status")
def api_vault_status() -> dict[str, Any]:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    key, src, locked = ensure_or_init_master_key(cfg)
    enc_db = cfg.db_path.with_name(cfg.db_path.name + ".enc")
    return {
        "encrypt_vault": bool(cfg.encrypt_vault),
        "vault_locked": bool(locked),
        "key_source": src,
        "has_key_in_memory": bool(key),
        "enc_db_exists": enc_db.is_file(),
        "recovery_key_backed_up": bool((cfg.raw.get("security") or {}).get("recovery_key_backed_up", False)),
    }


@app.get("/api/vault/recovery-status")
def api_vault_recovery_status() -> dict[str, Any]:
    cfg = _load_cfg()
    return get_vault_key_status(cfg)


@app.post("/api/vault/recovery-key")
def api_vault_recovery_key(request: Request) -> dict[str, Any]:
    cfg = _load_cfg()
    loc = _req_locale(request, cfg)
    if not cfg.encrypt_vault:
        raise HTTPException(status_code=400, detail=i18n_t("vault_encryption_disabled", loc))
    _require_unlocked(cfg)
    key, src = resolve_master_key_with_source(cfg)
    if not key:
        raise HTTPException(status_code=423, detail=i18n_t("vault_locked_err", loc))
    log_event(cfg.logs_dir, "web_ui", "recovery_key_viewed", {"key_source": src})
    return {
        "ok": True,
        "recovery_key": key,
        "key_source": src,
        "vault_id": cfg.vault_id,
    }


@app.post("/api/vault/recovery-ack")
def api_vault_recovery_ack() -> dict[str, Any]:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    cfg.raw.setdefault("security", {})["recovery_key_backed_up"] = True
    cfg.save()
    log_event(cfg.logs_dir, "web_ui", "recovery_key_acked", {"backed_up": True})
    event_bus.publish_sync("state_changed", {"kind": "preferences", "recovery_key_backed_up": True})
    return {"ok": True, "recovery_key_backed_up": True}


@app.post("/api/vault/unlock")
def api_vault_unlock(req: VaultUnlockRequest, request: Request) -> dict[str, Any]:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    loc = _req_locale(request, cfg)
    client_host = request.client.host if request.client else "local"
    client_key = f"{client_host}:{cfg.root_dir.resolve()}"
    now = time.monotonic()
    with _UNLOCK_FAIL_LOCK:
        recent = [t for t in _UNLOCK_FAILS.get(client_key, []) if now - t < 60.0]
        _UNLOCK_FAILS[client_key] = recent
        if len(recent) >= 10:
            raise HTTPException(status_code=429, detail="Too many unlock attempts; retry in 60 seconds")

    phrase = (req.passphrase or "").strip()
    if not phrase:
        raise HTTPException(status_code=400, detail=i18n_t("vault_key_empty", loc))
    if cfg.encrypt_vault and not verify_vault_passphrase(cfg, phrase):
        with _UNLOCK_FAIL_LOCK:
            recent = [t for t in _UNLOCK_FAILS.get(client_key, []) if now - t < 60.0]
            recent.append(now)
            _UNLOCK_FAILS[client_key] = recent
        raise HTTPException(status_code=403, detail=i18n_t("vault_invalid_key", loc, error="Invalid passphrase"))

    with _UNLOCK_FAIL_LOCK:
        _UNLOCK_FAILS.pop(client_key, None)

    set_session_master_key(cfg, phrase, persist_keyring=bool(req.remember_keyring))
    push_key_to_coordinator(cfg, phrase)
    get_model_manager().invalidate_db()
    try:
        db = get_model_manager().get_db(cfg)
        stats = db.get_stats()
    except Exception as exc:
        clear_session_master_key(cfg)
        get_model_manager().invalidate_db()
        raise HTTPException(status_code=403, detail=i18n_t("vault_invalid_key", loc, error=str(exc))) from exc
    attach_ipc_bridge(cfg)
    event_bus.publish_sync("state_changed", {"reason": "vault_unlocked"})
    return {"ok": True, "vault_locked": False, "documents": stats.get("documents", 0)}


@app.post("/api/vault/lock")
def api_vault_lock(request: Request) -> dict[str, Any]:
    cfg = _load_cfg()
    loc = _req_locale(request, cfg)
    if not cfg.encrypt_vault:
        return {"ok": False, "error": i18n_t("vault_encryption_disabled", loc)}
    mobile_upload_manager.revoke_session()
    cleanup_all_temp_vlm_images()
    close_vault_sessions(seal=True)
    clear_session_master_key(cfg, manual_lock=True)
    clear_key_in_coordinator(cfg, manual_lock=True)
    get_model_manager().invalidate_db()
    event_bus.publish_sync("vault_locked", {"vault_locked": True})
    return {"ok": True, "vault_locked": True}


@app.post("/api/vault/rekey")
def api_vault_rekey(req: VaultRekeyRequest, request: Request) -> dict[str, Any]:
    cfg = _load_cfg()
    loc = _req_locale(request, cfg)
    if not cfg.encrypt_vault:
        raise HTTPException(status_code=400, detail=i18n_t("vault_encryption_disabled", loc))
    _require_unlocked(cfg)
    client_host = request.client.host if request.client else "local"
    rekey_key = f"rekey:{client_host}:{cfg.root_dir.resolve()}"
    now = time.monotonic()
    with _UNLOCK_FAIL_LOCK:
        recent = [t for t in _UNLOCK_FAILS.get(rekey_key, []) if now - t < 60.0]
        _UNLOCK_FAILS[rekey_key] = recent
        if len(recent) >= 5:
            raise HTTPException(status_code=429, detail="Too many failed passphrase attempts. Try again in 60 seconds.")
    old_phrase = (req.old_passphrase or "").strip()
    new_phrase = (req.new_passphrase or "").strip()
    if not old_phrase or not new_phrase:
        raise HTTPException(status_code=400, detail=i18n_t("vault_key_empty", loc))
    if not verify_vault_passphrase(cfg, old_phrase):
        with _UNLOCK_FAIL_LOCK:
            recent = [t for t in _UNLOCK_FAILS.get(rekey_key, []) if now - t < 60.0]
            recent.append(now)
            _UNLOCK_FAILS[rekey_key] = recent
        raise HTTPException(status_code=403, detail=i18n_t("vault_invalid_key", loc, error="Invalid passphrase"))
    with _UNLOCK_FAIL_LOCK:
        _UNLOCK_FAILS.pop(rekey_key, None)
    res = rekey_vault(cfg, old_phrase, new_phrase)
    if req.remember_keyring:
        set_session_master_key(cfg, new_phrase, persist_keyring=True)
    push_key_to_coordinator(cfg, new_phrase)
    get_model_manager().invalidate_db()
    event_bus.publish_sync("state_changed", {"reason": "vault_rekeyed"})
    return res


_BG_UPDATE_CHECK_LOCK = threading.Lock()
_BG_UPDATE_CHECK_STARTED = False


def _maybe_start_bg_update_check(cfg: HarnessConfig) -> None:
    global _BG_UPDATE_CHECK_STARTED
    if _is_pytest_process() or not cfg.updates_auto_check:
        return
    with _BG_UPDATE_CHECK_LOCK:
        if _BG_UPDATE_CHECK_STARTED:
            return
        _BG_UPDATE_CHECK_STARTED = True

    def _worker() -> None:
        try:
            from .updater import get_cached_update_status, maybe_background_update_check

            before = bool(get_cached_update_status(cfg).get("update_available"))
            res = maybe_background_update_check(cfg)
            after = bool(res.get("update_available"))
            if after != before:
                event_bus.publish_sync("state_changed", {"kind": "update_check", "update_available": after})
        except Exception:
            pass

    threading.Thread(target=_worker, name="dv-bg-update-check", daemon=True).start()


_BG_LIGHTWEIGHT_LOCK = threading.Lock()
_BG_LIGHTWEIGHT_STARTED = False


def _maybe_start_bg_lightweight_upgrade(cfg: HarnessConfig) -> None:
    global _BG_LIGHTWEIGHT_STARTED
    if _is_pytest_process() or not cfg.updates_auto_apply_lightweight:
        return
    with _BG_LIGHTWEIGHT_LOCK:
        if _BG_LIGHTWEIGHT_STARTED:
            return
        _BG_LIGHTWEIGHT_STARTED = True

    def _worker() -> None:
        try:
            from .upgrade_engine import run_lightweight_upgrade_if_enabled

            db = get_model_manager().get_db(cfg)
            res = run_lightweight_upgrade_if_enabled(cfg, db, actor="auto_lightweight")
            if res.get("ran"):
                event_bus.publish_sync("state_changed", {"kind": "archive_upgrade", "lightweight": True})
        except Exception:
            pass

    threading.Thread(target=_worker, name="dv-bg-lightweight-upgrade", daemon=True).start()


_BG_CALIBRATE_LOCK = threading.Lock()
_BG_CALIBRATE_STARTED = False


def _can_run_bg_calibration() -> bool:
    guard = get_resource_guard()
    return (
        not is_calibration_running()
        and not job_manager.has_active_jobs()
        and guard.active_ingest_slots == 0
        and str(guard.status().get("pressure_level", "normal")) == "normal"
    )


def _maybe_start_bg_calibration(cfg: HarnessConfig) -> None:
    global _BG_CALIBRATE_STARTED
    if _is_pytest_process() or load_cached_calibration(cfg) is not None:
        return
    if not _can_run_bg_calibration():
        return
    with _BG_CALIBRATE_LOCK:
        if _BG_CALIBRATE_STARTED:
            return
        _BG_CALIBRATE_STARTED = True

    def _worker() -> None:
        global _BG_CALIBRATE_STARTED
        started_cal = False
        try:
            time.sleep(2.0)
            if _is_pytest_process() or load_cached_calibration(cfg) is not None or not _can_run_bg_calibration():
                return
            started_cal = True
            res = run_hardware_calibration(cfg, force=False)
            if res.get("ok"):
                get_resource_guard().reset_controller()
                get_model_manager().clear_models()
                event_bus.publish_sync("state_changed", {"kind": "hardware_calibrated"})
        except Exception:
            pass
        finally:
            if not started_cal:
                with _BG_CALIBRATE_LOCK:
                    _BG_CALIBRATE_STARTED = False

    threading.Thread(target=_worker, name="dv-bg-hw-calibrate", daemon=True).start()


@app.get("/api/status")
def api_status(request: Request, lang: str | None = Query(default=None)) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    _maybe_start_bg_update_check(cfg)
    _maybe_start_bg_lightweight_upgrade(cfg)
    _maybe_start_bg_calibration(cfg)
    from .updater import _read_app_version, get_cached_update_status, get_pending_restart
    from .upgrade_engine import compute_upgrade_plan

    cached_upd = get_cached_update_status(cfg)
    pending_restart = get_pending_restart(cfg)
    upgrade_summary = compute_upgrade_plan(cfg, db, include_doc_samples=False, check_parsed_files=False)
    loc = _req_locale(request, cfg, lang)
    _, key_src = resolve_master_key_with_source(cfg)
    ui_url = ui_base_url(cfg)
    try:
        trash_count = len(db.list_trashed_documents(limit=500))
    except Exception:
        trash_count = 0
    return {
        "brand": "DocVault",
        "ui_language": cfg.ui_language,
        "effective_language": loc,
        "supported_locales": list_supported_locales(),
        "quality_tier": "raw:no_llm",
        "quality_warning": i18n_t("quality_warning", loc),
        "mcp_data_notice": i18n_t("mcp_data_notice", loc),
        "ocr_backend": cfg.ocr_backend,
        "max_pages": cfg.max_pages,
        "topics": cfg.topic_categories,
        "topic_labels": {t_path: topic_display_name(t_path, loc) for t_path in cfg.topic_categories},
        "supported_extensions": sorted(SUPPORTED_EXTENSIONS),
        "quarantine_count": len(list_quarantine_files(cfg)),
        "trash_count": trash_count,
        "http_mcp_enabled": bool(cfg.mcp_http_enabled),
        "http_mcp_url": f"{ui_url}{cfg.mcp_http_path}",
        "apple_vision_available": is_apple_vision_available(cache_dir=cfg.ocria_cache_dir),
        "inbox_dirs": [str(p) for p in cfg.all_inbox_dirs],
        "originals_dir": str(cfg.originals_dir),
        "archive_dir": str(cfg.archive_dir),
        "pending_inbox_files": count_pending_inbox_files(cfg),
        "watched_folders_count": len([w for w in cfg.watched_folders if w.get("enabled", True)]),
        "auto_watch_archive": bool(cfg.auto_watch_archive),
        "fallback_scan_interval_sec": int(cfg.fallback_scan_interval_sec),
        "hardware": detect_hardware().to_dict(),
        "compute_plan": get_compute_plan(cfg).to_dict(),
        "guard_status": get_resource_guard().status(),
        "calibration_running": is_calibration_running(),
        "auto_sort_by_keywords": cfg.auto_sort_by_keywords,
        "obsidian_export_dir": str(cfg.obsidian_export_dir),
        "encrypt_vault": bool(cfg.encrypt_vault),
        "vault_locked": False,
        "key_source": key_src,
        "reranker_enabled": cfg.reranker_enabled,
        "modules": cfg.modules_flags,
        "ui_url": ui_url,
        "auto_open_ui": bool(cfg.auto_open_ui),
        "auto_open_ui_cooldown_sec": int(cfg.auto_open_ui_cooldown_sec),
        "desktop_shortcut": get_desktop_shortcut_status(cfg),
        "app_version": _read_app_version(cfg.root_dir),
        "restart_required": bool(pending_restart),
        "update_available": bool(cached_upd.get("update_available")),
        "update_remote_version": str(cached_upd.get("remote_version") or ""),
        "updates_auto_check": bool(cfg.updates_auto_check),
        "updates_check_interval_hours": int(cfg.updates_check_interval_hours),
        "updates_auto_apply_lightweight": bool(cfg.updates_auto_apply_lightweight),
        "upgrade_summary": upgrade_summary,
        "stats": db.get_stats(),
    }


@app.post("/api/backup")
def api_backup() -> dict[str, Any]:
    cfg, db, _ = _runtime()
    if cfg.encrypt_vault:
        sealed = seal_active_vault_session(cfg, backups_dir=cfg.backups_dir, keep_count=cfg.backup_keep_count)
        if sealed is not None:
            bpath = sealed.get("backup_enc") or sealed.get("enc_db") or ""
            log_event(cfg.logs_dir, "web_ui", "backup", {"backup_path": Path(bpath).name, "encrypted": True})
            return {"ok": True, "backup_path": bpath, "encrypted": True}
    passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
    bpath = db.checkpoint_and_backup(cfg.backups_dir, keep_count=cfg.backup_keep_count, encrypt_passphrase=passphrase)
    log_event(cfg.logs_dir, "web_ui", "backup", {"backup_path": bpath.name, "encrypted": bool(passphrase)})
    return {"ok": True, "backup_path": str(bpath), "encrypted": bool(passphrase)}


@app.get("/api/backups")
def api_list_backups() -> list[dict[str, Any]]:
    cfg, db, _ = _runtime()
    return db.list_backups(cfg.backups_dir)


@app.post("/api/backups/full")
def api_full_backup() -> dict[str, Any]:
    cfg, db, _ = _runtime()
    try:
        res = create_full_archive_backup(cfg, db, prefix="full_backup")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Full backup failed: {exc}") from exc
    log_event(
        cfg.logs_dir,
        "web_ui",
        "full_backup",
        {
            "bundle": Path(str(res.get("bundle_path") or "")).name,
            "encrypted": bool(res.get("encrypted")),
            "files_archived": int(res.get("files_archived") or 0),
        },
    )
    return res


@app.get("/api/backups/{backup_name}/download")
def api_download_backup(backup_name: str) -> FileResponse:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    target = _safe_child_path(cfg.backups_dir, backup_name, fallback_name="invalid.db")
    if not target.is_file() or not (
        target.name.endswith(".db")
        or target.name.endswith(".db.enc")
        or target.name.endswith(".zip")
    ):
        raise HTTPException(status_code=404, detail="Backup file not found.")
    return FileResponse(path=str(target), filename=target.name, content_disposition_type="attachment")


@app.post("/api/backups/restore")
def api_restore_backup(req: RestoreBackupRequest, request: Request) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    loc = _req_locale(request, cfg)
    passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
    backup_file = _safe_child_path(cfg.backups_dir, req.backup_name, fallback_name="invalid.db")
    res = db.restore_backup(backup_file, cfg=cfg, passphrase=passphrase)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=str(res.get("error") or i18n_t("backup_restore_failed", loc)))
    get_model_manager().invalidate_db()
    reconcile_repaired = 0
    try:
        fresh_db = get_model_manager().get_db(cfg)
        rec = fresh_db.reconcile_archive(cfg)
        reconcile_repaired = int(rec.get("repaired_paths") or 0)
        if cfg.encrypt_vault:
            seal_active_vault_session(cfg, force=False)
    except Exception:
        pass
    log_event(
        cfg.logs_dir,
        "web_ui",
        "backup_restored",
        {
            "backup": backup_file.name,
            "bundle_restored": bool(res.get("bundle_restored")),
            "reconcile_repaired": reconcile_repaired,
        },
    )
    event_bus.publish_sync("state_changed", {"kind": "backup_restored"})
    return {
        "ok": True,
        "restored_from": str(res.get("restored_from") or ""),
        "schema_version": int(res.get("schema_version") or 0),
        "bundle_restored": bool(res.get("bundle_restored")),
        "files_restored": int(res.get("files_restored") or 0),
        "reconcile_repaired": reconcile_repaired,
    }


# ---------------------------------------------------------------------------
# Upload Preflight, Staging & Folder APIs
# ---------------------------------------------------------------------------


@app.post("/api/upload/preflight")
def api_upload_preflight(req: UploadPreflightRequest) -> dict[str, Any]:
    _, db, _ = _runtime()
    hashes = [f.sha256.strip().lower() for f in req.files if f.sha256 and len(f.sha256.strip()) == 64]
    existing_by_id: dict[str, dict[str, Any]] = {}
    if hashes:
        existing_by_id = db.get_doc_paths_map(hashes)

    clean_names = list({Path(f.name or "file").name.lower() for f in req.files if f.name})
    by_name: dict[str, dict[str, Any]] = {}
    if clean_names:
        with db._connect() as conn:
            for idx in range(0, len(clean_names), 200):
                batch = clean_names[idx : idx + 200]
                ph = ",".join("?" for _ in batch)
                for r in conn.execute(
                    f"""
                    SELECT doc_id, filename, original_filename, topic
                    FROM documents
                    WHERE u_lower(filename) IN ({ph}) OR u_lower(original_filename) IN ({ph})
                    """,
                    batch + batch,
                ).fetchall():
                    for nm in (r["filename"], r["original_filename"]):
                        low = str(nm or "").strip().lower()
                        if low and low not in by_name:
                            by_name[low] = {"doc_id": r["doc_id"], "filename": r["filename"], "topic": r["topic"]}

    results: list[dict[str, Any]] = []
    for f in req.files:
        sha = (f.sha256 or "").strip().lower()
        base_name = Path(f.name or "file").name
        ext = Path(base_name).suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            results.append(
                {
                    "name": f.name,
                    "ext": ext,
                    "supported": False,
                    "status": "unsupported",
                }
            )
            continue
        base_low = base_name.lower()
        if sha and sha in existing_by_id:
            ex = existing_by_id[sha]
            results.append(
                {
                    "name": f.name,
                    "ext": ext,
                    "supported": True,
                    "status": "exact_duplicate",
                    "duplicate_doc_id": sha,
                    "duplicate_filename": ex["filename"],
                    "duplicate_topic": ex["topic"],
                }
            )
        elif base_low in by_name:
            ex = by_name[base_low]
            results.append(
                {
                    "name": f.name,
                    "ext": ext,
                    "supported": True,
                    "status": "name_match",
                    "duplicate_doc_id": ex["doc_id"],
                    "duplicate_filename": ex["filename"],
                    "duplicate_topic": ex["topic"],
                }
            )
        else:
            results.append({"name": f.name, "ext": ext, "supported": True, "status": "new"})
    return {"ok": True, "items": results}


@app.post("/api/upload")
async def api_upload(
    request: Request,
    file: UploadFile = File(...),
    topic: str = Form(default=""),
    relative_path: str = Form(default=""),
    privacy_level: str = Form(default="standard"),  # Deprecated no-op
    async_mode: int = Query(default=0, alias="async"),
) -> Any:
    _ = privacy_level
    cfg_rt = _load_cfg()
    if not cfg_rt.db_path.parent.is_dir():
        cfg_rt.ensure_directories()
    _require_unlocked(cfg_rt)
    attach_ipc_bridge(cfg_rt)
    loc = _req_locale(request, cfg_rt)
    if cfg_rt.encrypt_vault:
        refresh_active_vault_session(cfg_rt)

    safe_name = os.path.basename(str(file.filename or "upload.pdf").replace("\\", "/")).strip() or "upload.pdf"
    ext = Path(safe_name).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=i18n_t(
                "unsupported_format",
                loc,
                ext=ext or "(no ext)",
                allowed=", ".join(sorted(SUPPORTED_EXTENSIONS)),
            ),
        )
    staging_dir = cfg_rt.inbox_dir / ".uploading"
    staging_dir.mkdir(parents=True, exist_ok=True)
    part_file = _safe_child_path(staging_dir, f".{uuid.uuid4().hex[:10]}_{safe_name}.part", fallback_name="upload.part")

    forced_topic: str | None = topic.strip() or None
    if relative_path and "/" in relative_path.replace("\\", "/"):
        rel_dir = str(Path(relative_path.replace("\\", "/")).parent).strip(".")
        if rel_dir:
            base = (topic or "").strip()
            combined = f"{base}/{rel_dir}" if base else rel_dir
            norm_t, _, _ = normalize_folder_path(combined, default_topic=cfg_rt.default_topic, max_depth=cfg_rt.max_folder_depth)
            forced_topic = norm_t

    clean_staging = staging_dir / uuid.uuid4().hex[:8]
    hasher = hashlib.sha256()
    total_bytes = 0
    try:
        with part_file.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > _MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Uploaded file exceeds 200 MB limit")
                hasher.update(chunk)
                out.write(chunk)
        clean_staging.mkdir(parents=True, exist_ok=True)
        clean_src = _safe_child_path(clean_staging, safe_name, fallback_name="upload.pdf")
        part_file.replace(clean_src)
    except Exception:
        part_file.unlink(missing_ok=True)
        shutil.rmtree(clean_staging, ignore_errors=True)
        raise

    digest = hasher.hexdigest()

    def _run_ingest(job_id: str | None = None) -> dict[str, Any]:
        try:
            if job_id:
                job_manager.update(job_id, phase="ingesting", current=0, total=1, detail=safe_name)
            cfg_job = _load_cfg()
            if not cfg_job.db_path.parent.is_dir():
                cfg_job.ensure_directories()
            attach_ipc_bridge(cfg_job)
            if cfg_job.encrypt_vault:
                refresh_active_vault_session(cfg_job)
            mgr = get_model_manager()
            db_job = mgr.get_db(cfg_job)
            parser_job = mgr.get_parser(cfg_job)
            embedder_job = _get_embedder(cfg_job)
            with get_resource_guard().dynamic_slot(
                get_compute_plan(cfg_job),
                is_heavy=(ext in VISUAL_OCR_EXTENSIONS),
            ):
                try:
                    res_in = ingest_file(
                        clean_src,
                        cfg_job,
                        db_job,
                        parser_job,
                        embedder_job,
                        move_from_inbox=True,
                        forced_topic=forced_topic,
                        defer_obsidian_export=True,
                        precomputed_sha256=digest,
                        channel="upload",
                    )
                except TypeError as exc:
                    if "channel" not in str(exc):
                        raise
                    res_in = ingest_file(
                        clean_src,
                        cfg_job,
                        db_job,
                        parser_job,
                        embedder_job,
                        move_from_inbox=True,
                        forced_topic=forced_topic,
                        defer_obsidian_export=True,
                        precomputed_sha256=digest,
                    )
            log_event(
                cfg_job.logs_dir,
                "web_ui",
                "upload",
                {"filename": safe_name, "status": res_in.get("status"), "topic": res_in.get("topic", "")},
            )
            schedule_obsidian_export(cfg_job)
            if job_id:
                job_manager.update(job_id, phase="done", current=1, total=1, detail=safe_name)
            return res_in
        finally:
            shutil.rmtree(clean_staging, ignore_errors=True)

    if async_mode:
        try:
            job_id = job_manager.submit(
                "upload",
                _run_ingest,
                total=1,
                label=safe_name,
                on_cancel=lambda: shutil.rmtree(clean_staging, ignore_errors=True),
            )
        except Exception:
            shutil.rmtree(clean_staging, ignore_errors=True)
            raise
        return JSONResponse({"ok": True, "queued": True, "job_id": job_id, "filename": safe_name}, status_code=202)

    res = await anyio.to_thread.run_sync(_run_ingest, None)
    event_bus.publish_sync("state_changed", {"kind": "upload", "doc_id": res.get("doc_id", "")})
    return res


@app.post("/api/inbox/scan")
def api_scan_inbox(
    request: Request,
    async_mode: int = Query(default=0, alias="async"),
    include_watched: int = Query(default=1),
    include_archive: int = Query(default=1),
) -> Any:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    _require_unlocked(cfg)
    attach_ipc_bridge(cfg)
    loc = _req_locale(request, cfg)
    if cfg.encrypt_vault:
        refresh_active_vault_session(cfg)

    def _run_scan(job_id: str | None = None) -> dict[str, Any]:
        if job_id:
            job_manager.update(job_id, phase="scanning", detail="Scanning inboxes, watched folders, and archive")
        res = scan_all_sources(
            cfg,
            include_inboxes=True,
            include_watched=bool(include_watched),
            include_archive=bool(include_archive),
            locale=loc,
        )
        log_event(
            cfg.logs_dir,
            "web_ui",
            "inbox_scan",
            {
                "processed": res["processed"],
                "inbox_processed": res["inbox_processed"],
                "watched_processed": res["watched_processed"],
                "archive_processed": res["archive_processed"],
            },
        )
        if job_id:
            job_manager.update(job_id, phase="done", current=res["processed"], total=max(1, res["processed"]))
        return res

    if async_mode:
        job_id = job_manager.submit("inbox_scan", _run_scan, label="Inbox & folders scan")
        return JSONResponse({"ok": True, "queued": True, "job_id": job_id}, status_code=202)

    out = _run_scan()
    event_bus.publish_sync("state_changed", {"kind": "inbox_scan", "processed": out["processed"]})
    return out


@app.get("/api/search")
def api_search(
    q: str = Query(default=""),
    mode: str = Query(default="hybrid"),
    topic: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    include_subfolders: bool = Query(default=True),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    filter_json: str = Query(default=""),
    include_trace: bool = Query(default=False),
) -> dict[str, Any]:
    cfg, db, embedder = _runtime()
    _require_unlocked(cfg)
    mode_norm = (mode or "hybrid").strip().lower()
    if mode_norm not in {"hybrid", "exact", "date"}:
        raise HTTPException(status_code=400, detail=f"Unsupported search mode: {mode}")

    parsed_filter: dict[str, Any] | None = None
    if filter_json and filter_json.strip():
        try:
            raw_filter = json.loads(filter_json)
            if not isinstance(raw_filter, dict):
                raise ValueError("filter_json must be a JSON object")
            parsed_filter = parse_metadata_filter(raw_filter)
        except (ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid filter_json: {exc}") from exc

    q_clean = (q or "").strip()
    resolved_topic = cfg.resolve_existing_topic(topic) if (topic and topic.strip()) else None
    trace = SearchTrace() if include_trace else None

    def _matches_topic(cand_topic: str) -> bool:
        if not resolved_topic:
            return True
        if include_subfolders:
            return cand_topic == resolved_topic or cand_topic.startswith(f"{resolved_topic}/")
        return cand_topic == resolved_topic

    hits: list[dict[str, Any]] = []
    if mode_norm == "hybrid":
        if not q_clean:
            return {"query": q, "mode": mode_norm, "hits": [], "total": 0}
        q_vec = embedder.embed_query(q_clean)
        reranker = get_model_manager().get_reranker(cfg)
        raw_hits = db.search_hybrid(
            q_clean,
            query_embedding=q_vec,
            topic=resolved_topic,
            limit=limit,
            reranker=reranker,
            candidate_pool=cfg.reranker_candidate_pool,
            include_subfolders=include_subfolders,
            metadata_filter=parsed_filter,
            trace=trace,
        )
        for item in raw_hits:
            hits.append(
                {
                    "doc_id": item.get("doc_id", ""),
                    "filename": item.get("filename", ""),
                    "topic": item.get("topic", ""),
                    "doc_date": item.get("doc_date", ""),
                    "page_num": int(item.get("page_num") or 1),
                    "snippet": item.get("snippet", ""),
                    "score": float(item.get("score") or 0.0),
                    "rerank_score": item.get("rerank_score"),
                    "reranked": bool(item.get("reranked", False)),
                    "status": item.get("analysis_status") or item.get("status") or "raw",
                    "folder_context": str(item.get("folder_context") or ""),
                    "section_id": str(item.get("section_id") or ""),
                    "section_path": str(item.get("section_path") or ""),
                    "bbox": item.get("bbox") if item.get("bbox") is not None else [],
                    "prompt_injection_risk": str(item.get("prompt_injection_risk") or ""),
                }
            )
    elif mode_norm == "exact":
        if not q_clean:
            return {"query": q, "mode": mode_norm, "hits": [], "total": 0}
        res = db.find_exact(q_clean, limit=limit * 2)
        all_raw = list(res.get("entity_matches") or []) + list(res.get("text_matches") or [])
        doc_ids = [str(m.get("doc_id") or "") for m in all_raw if m.get("doc_id")]
        meta_map = db.get_doc_paths_map(doc_ids) if doc_ids else {}
        seen_exact: set[tuple[str, int, str]] = set()
        for m in res.get("entity_matches") or []:
            did = str(m.get("doc_id") or "")
            t = str(m.get("topic") or "")
            if not _matches_topic(t):
                continue
            pg = int(m.get("page_num") or 1)
            snip = f"{m.get('entity_type', '')}: {m.get('value', '')}".strip(": ")
            key = (did, pg, snip)
            if key in seen_exact:
                continue
            seen_exact.add(key)
            meta = meta_map.get(did, {})
            hits.append(
                {
                    "doc_id": did,
                    "filename": m.get("filename") or meta.get("filename", ""),
                    "topic": t,
                    "doc_date": meta.get("doc_date", ""),
                    "page_num": pg,
                    "snippet": snip,
                    "score": 1.0,
                    "rerank_score": None,
                    "reranked": False,
                    "status": m.get("status") or meta.get("analysis_status") or "auto",
                }
            )
        for m in res.get("text_matches") or []:
            did = str(m.get("doc_id") or "")
            t = str(m.get("topic") or "")
            if not _matches_topic(t):
                continue
            pg = int(m.get("page_num") or 1)
            snip = str(m.get("snippet") or "")
            key = (did, pg, snip)
            if key in seen_exact:
                continue
            seen_exact.add(key)
            meta = meta_map.get(did, {})
            hits.append(
                {
                    "doc_id": did,
                    "filename": m.get("filename") or meta.get("filename", ""),
                    "topic": t,
                    "doc_date": meta.get("doc_date", ""),
                    "page_num": pg,
                    "snippet": snip,
                    "score": 0.8,
                    "rerank_score": None,
                    "reranked": False,
                    "status": meta.get("analysis_status") or "text_match",
                }
            )
        hits = hits[:limit]
    else:
        d_from = date_from.strip()
        d_to = date_to.strip()
        d_exact = ""
        if q_clean and not d_from and not d_to:
            if ".." in q_clean:
                p1, p2 = q_clean.split("..", 1)
                d_from, d_to = p1.strip(), p2.strip()
            else:
                d_exact = q_clean
        if not (d_exact or d_from or d_to):
            return {"query": q, "mode": mode_norm, "hits": [], "total": 0}
        res = db.find_by_date(date_from=d_from, date_to=d_to, exact_date=d_exact, limit=limit * 2)
        seen_docs: set[tuple[str, int]] = set()
        matched_doc_ids: set[str] = set()
        for d in res.get("documents") or []:
            t = str(d.get("topic") or "")
            if not _matches_topic(t):
                continue
            did = str(d.get("doc_id") or "")
            seen_docs.add((did, 1))
            matched_doc_ids.add(did)
            hits.append(
                {
                    "doc_id": did,
                    "filename": d.get("filename", ""),
                    "topic": t,
                    "doc_date": d.get("doc_date", ""),
                    "page_num": 1,
                    "snippet": d.get("summary") or d.get("subject") or d.get("doc_date") or "",
                    "score": 1.0,
                    "rerank_score": None,
                    "reranked": False,
                    "status": "date_doc",
                }
            )
        for m in res.get("date_mentions") or []:
            t = str(m.get("topic") or "")
            if not _matches_topic(t):
                continue
            did = str(m.get("doc_id") or "")
            pg = int(m.get("page_num") or 1)
            matched_doc_ids.add(did)
            if (did, pg) in seen_docs:
                continue
            seen_docs.add((did, pg))
            hits.append(
                {
                    "doc_id": did,
                    "filename": m.get("filename", ""),
                    "topic": t,
                    "doc_date": m.get("normalized_value", ""),
                    "page_num": pg,
                    "snippet": m.get("value") or m.get("normalized_value") or "",
                    "score": 0.85,
                    "rerank_score": None,
                    "reranked": False,
                    "status": "date_mention",
                }
            )
        for ev in res.get("events") or []:
            did = str(ev.get("doc_id") or "")
            ev_topic = str(ev.get("category") or "")
            if resolved_topic and did not in matched_doc_ids and not _matches_topic(ev_topic):
                continue
            hits.append(
                {
                    "doc_id": did,
                    "filename": ev.get("title") or "",
                    "topic": ev_topic,
                    "doc_date": ev.get("event_date", ""),
                    "page_num": 1,
                    "snippet": f"{ev.get('title', '')} ({ev.get('event_date', '')})".strip(),
                    "score": 0.9,
                    "rerank_score": None,
                    "reranked": False,
                    "status": ev.get("status") or "event",
                }
            )
        hits = hits[:limit]

    resp: dict[str, Any] = {"query": q, "mode": mode_norm, "hits": hits, "total": len(hits)}
    if trace is not None:
        resp["trace"] = trace.to_dict()
    return resp


@app.post("/api/export/obsidian")
def api_export_obsidian(
    include_local_only: bool | None = Query(default=None),  # Deprecated no-op
    export_plain: bool = Query(default=False),
) -> dict[str, Any]:
    _ = include_local_only
    cfg, db, _ = _runtime()
    res = run_export_obsidian_vault(cfg, db, export_plain=bool(export_plain))
    log_event(cfg.logs_dir, "web_ui", "obsidian_export", {"documents_exported": res.get("documents_exported"), "export_plain": export_plain})
    return res


@app.get("/api/folders")
def api_list_folders(request: Request, lang: str | None = Query(default=None)) -> list[dict[str, Any]]:
    cfg, db, _ = _runtime()
    loc = _req_locale(request, cfg, lang)
    tree = db.list_folders_tree()
    for node in tree:
        node["display_name"] = topic_display_name(node["path"], loc)
    return tree


@app.post("/api/folders")
def api_create_folder(req: FolderCreateRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    norm = cfg.ensure_topic_registered(req.path)
    res = db.ensure_folder(norm, description=req.description, created_by="web_ui_user")
    event_bus.publish_sync("state_changed", {"kind": "folder", "action": "created", "path": norm})
    return res


@app.patch("/api/folders")
def api_rename_folder(req: FolderRenameRequest, request: Request) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    loc = _req_locale(request, cfg)
    res = db.rename_folder(req.old_path, req.new_path, cfg=cfg, actor="web_ui_user")
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", i18n_t("folder_rename_failed", loc)))
    event_bus.publish_sync("state_changed", {"kind": "folder", "action": "renamed"})
    return res


@app.delete("/api/folders")
def api_delete_folder(request: Request, path: str = Query(...), move_docs_to: str = Query(default="")) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    loc = _req_locale(request, cfg)
    res = db.delete_folder(path, cfg=cfg, move_docs_to=move_docs_to or None, actor="web_ui_user")
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", i18n_t("folder_delete_failed", loc)))
    event_bus.publish_sync("state_changed", {"kind": "folder", "action": "deleted", "path": path})
    return res


# ---------------------------------------------------------------------------
# Documents, Native OS Open / Reveal, Downloads & Metadata
# ---------------------------------------------------------------------------


@app.get("/api/documents")
def api_documents(
    response: Response,
    topic: str | None = Query(default=None),
    include_subfolders: bool = Query(default=True),
    analysis_status: str | None = Query(default=None),
    needs_review_only: bool = Query(default=False),
    q: str | None = Query(default=None),
    limit: int = Query(default=200),
    offset: int = Query(default=0),
    cursor: str | None = Query(default=None),
    paginated: int = Query(default=0),
    privacy: str | None = Query(default=None),  # Deprecated no-op
) -> Any:
    _ = privacy
    _, db, _ = _runtime()
    lim = max(1, min(1000, int(limit)))
    off = 0 if cursor else max(0, int(offset))
    total = db.count_documents(
        topic=topic or None,
        include_subfolders=include_subfolders,
        analysis_status=analysis_status or None,
        needs_review_only=needs_review_only,
        query=q or None,
    )
    response.headers["X-Total-Count"] = str(total)
    if paginated:
        rows = db.list_documents(
            topic=topic or None,
            include_subfolders=include_subfolders,
            analysis_status=analysis_status or None,
            needs_review_only=needs_review_only,
            query=q or None,
            limit=lim + 1,
            offset=off,
            cursor=cursor or None,
        )
        has_more = len(rows) > lim
        items = rows[:lim]
        next_cursor = f"{items[-1]['updated_at']}|{items[-1]['doc_id']}" if (has_more and items) else None
        return {"items": items, "total": total, "limit": lim, "offset": off, "next_cursor": next_cursor}
    return db.list_documents(
        topic=topic or None,
        include_subfolders=include_subfolders,
        analysis_status=analysis_status or None,
        needs_review_only=needs_review_only,
        query=q or None,
        limit=lim,
        offset=off,
        cursor=cursor or None,
    )


@app.get("/api/documents/{doc_id}")
def api_document_detail(
    doc_id: str,
    include_markdown: bool = Query(default=True),
    include_blocks: bool = Query(default=True),
) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    passport = db.get_document_passport(doc_id, include_proposed=True)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    passport["relations"] = [
        {
            **rel,
            "doc_id": rel.get("doc_id") or rel.get("target_doc_id", ""),
            "filename": rel.get("filename") or rel.get("target_filename", ""),
            "topic": rel.get("topic") or rel.get("target_topic", ""),
        }
        for rel in (passport.get("related_documents") or [])
    ]
    passport["memories"] = db.memory_search("", doc_id=doc_id, limit=50)
    passport["events"] = db.list_events(doc_id=doc_id, include_past=True, limit=50)
    passport["tables"] = db.get_tables(doc_id)
    max_p = max(5, int(passport.get("page_count") or 10))
    pages = db.read_pages(doc_id, 1, max_p)
    ocr_meta_map: dict[int, dict[str, Any]] = {}
    with db._connect() as conn:
        om_rows = conn.execute(
            """
            SELECT page_num, ocr_quality_score, ocr_loop_detected, text_source
            FROM pages
            WHERE doc_id = ? AND page_num BETWEEN 1 AND ?
            """,
            (doc_id, max_p),
        ).fetchall()
        for r in om_rows:
            ocr_meta_map[int(r["page_num"])] = dict(r)
    total_chars = sum(len(str(p.get("text") or "")) for p in pages)
    total_words = sum(len(str(p.get("text") or "").split()) for p in pages)
    for p in pages:
        om = ocr_meta_map.get(int(p["page_num"]), {})
        p["ocr_quality_score"] = float(om.get("ocr_quality_score") if om.get("ocr_quality_score") is not None else -1.0)
        p["ocr_loop_detected"] = bool(om.get("ocr_loop_detected"))
        p["text_source"] = str(om.get("text_source") or "parser")
        if p.get("screenshot_path"):
            p["screenshot_url"] = f"/api/documents/{doc_id}/pages/{p['page_num']}/screenshot"
        if not include_blocks:
            p.pop("blocks", None)
        if not include_markdown:
            p.pop("text", None)
    passport["pages"] = pages
    passport["sections"] = db.get_document_sections(doc_id)
    passport["exhibits"] = db.get_document_exhibits(doc_id)
    passport["prompt_injection_risk"] = str(passport.get("prompt_injection_risk") or "")
    passport["extraction_profile"] = str(passport.get("extraction_profile") or "")
    passport["searchable_pdf_applied"] = bool(passport.get("searchable_pdf_applied"))
    passport["folder_context"] = db.get_folder_context_chain(str(passport.get("topic") or ""))
    if include_markdown:
        passport["pages_preview"] = pages[:5]
        passport["full_markdown"] = _read_doc_markdown_text(cfg, db, passport)
    probe = Path(str(passport.get("archive_path") or passport.get("filename") or "")).suffix.lower()
    passport["can_preview_in_browser"] = probe in _BROWSER_PREVIEW_EXTS
    arch_resolved = resolve_safe_user_file(cfg, passport, prefer="archive", allow_fallback=False)
    orig_resolved = resolve_safe_user_file(cfg, passport, prefer="original", allow_fallback=False)
    size_src = arch_resolved or orig_resolved
    passport["extraction_stats"] = {
        "chars_count": total_chars,
        "words_count": total_words,
        "chunks_count": int((passport.get("analysis_stages") or {}).get("indexed_chunks", 0)),
        "pages_count": len(pages),
        "vlm_pages_count": int(passport.get("needs_vlm_pages_count") or 0),
        "tables_count": len(passport["tables"]),
        "entities_count": len(passport.get("entities") or []),
        "tags_count": len(passport.get("tags") or []),
        "outline_count": len(passport.get("outline") or []),
        "relations_count": len(passport["relations"]),
        "memories_count": len(passport["memories"]),
        "events_count": len(passport["events"]),
        "todos_count": len(passport.get("todos") or []),
        "notebooks_count": len(passport.get("notebooks") or []),
        "archive_file_exists": arch_resolved is not None,
        "original_file_exists": orig_resolved is not None,
        "file_size_bytes": int(size_src.stat().st_size) if size_src is not None and size_src.is_file() else 0,
        "ocr_backend": cfg.ocr_backend,
    }
    passport["last_ai_diff"] = db.get_latest_ai_diff(doc_id)
    return passport


@app.post("/api/documents/{doc_id}/open-native")
def api_document_open_native(doc_id: str, request: Request, prefer: str = Query(default="archive")) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    loc = _req_locale(request, cfg)
    passport = db.get_document_passport(doc_id)
    if not passport:
        raise HTTPException(status_code=404, detail=i18n_t("doc_not_found", loc))
    target = resolve_safe_user_file(cfg, passport, prefer=prefer)
    if target is None:
        raise HTTPException(status_code=404, detail=i18n_t("file_not_found_disk", loc))
    try:
        res = open_file_natively(target)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=i18n_t("open_native_failed", loc, error=str(exc))) from exc
    if isinstance(res, dict) and res.get("ok") is False:
        raise HTTPException(status_code=500, detail=i18n_t("open_native_failed", loc, error=str(res.get("error") or "unknown")))
    return {"ok": True, "path": str(target), "filename": target.name}


@app.post("/api/documents/{doc_id}/reveal")
def api_document_reveal(doc_id: str, request: Request, prefer: str = Query(default="archive")) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    loc = _req_locale(request, cfg)
    passport = db.get_document_passport(doc_id)
    if not passport:
        raise HTTPException(status_code=404, detail=i18n_t("doc_not_found", loc))
    target = resolve_safe_user_file(cfg, passport, prefer=prefer)
    if target is None:
        raise HTTPException(status_code=404, detail=i18n_t("file_not_found_disk", loc))
    try:
        res = reveal_file_in_os(target)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=i18n_t("reveal_failed", loc, error=str(exc))) from exc
    if isinstance(res, dict) and res.get("ok") is False:
        raise HTTPException(status_code=500, detail=i18n_t("reveal_failed", loc, error=str(res.get("error") or "unknown")))
    return {"ok": True, "path": str(target), "filename": target.name}


@app.get("/api/documents/{doc_id}/original")
def api_document_original(doc_id: str, inline: int = Query(default=0)) -> FileResponse:
    cfg, db, _ = _runtime()
    passport = db.get_document_passport(doc_id)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    abs_path = resolve_safe_user_file(cfg, passport, prefer="original")
    if abs_path is None:
        raise HTTPException(status_code=404, detail="Original file not found")
    dl_name = passport.get("original_filename") or passport["filename"]
    allow_inline = bool(inline) and (abs_path.suffix.lower() in _BROWSER_PREVIEW_EXTS)
    disp = "inline" if allow_inline else "attachment"
    ext_low = abs_path.suffix.lower()
    media_type = _AUDIO_MEDIA_TYPES.get(ext_low) if allow_inline else None
    return FileResponse(
        path=str(abs_path),
        filename=dl_name,
        media_type=media_type,
        content_disposition_type=disp,
        headers={
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/documents/{doc_id}/download")
def api_document_download(doc_id: str, kind: str = Query(default="original")) -> Response:
    cfg, db, _ = _runtime()
    passport = db.get_document_passport(doc_id)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")

    if kind == "markdown":
        full_md = _read_doc_markdown_text(cfg, db, passport)
        stem = Path(passport.get("original_filename") or passport["filename"] or doc_id).stem
        dl_name = f"{stem}.md"
        return Response(
            content=full_md.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(dl_name)}"},
        )

    prefer = "archive" if kind == "archive" else "original"
    abs_path = resolve_safe_user_file(cfg, passport, prefer=prefer)
    if abs_path is None:
        raise HTTPException(status_code=404, detail="File not found")
    dl_name = passport["filename"] if kind == "archive" else (passport.get("original_filename") or passport["filename"])
    return FileResponse(path=str(abs_path), filename=dl_name, content_disposition_type="attachment")


@app.post("/api/documents/download-zip")
def api_documents_download_zip(req: DownloadZipRequest) -> StreamingResponse:
    import zipfile

    cfg, db, _ = _runtime()
    clean_ids = list(dict.fromkeys(str(d).strip() for d in req.doc_ids if str(d).strip()))
    topic_filter = req.topic.strip()
    docs: list[dict[str, Any]] = []
    with db._connect() as conn:
        clauses = ["1=1"]
        params: list[Any] = []
        if topic_filter:
            norm_t, _, _ = normalize_folder_path(topic_filter, default_topic=cfg.default_topic, max_depth=cfg.max_folder_depth)
            clauses.append("(topic = ? OR topic LIKE ?)")
            params.extend([norm_t, f"{norm_t}/%"])
        if clean_ids:
            for idx in range(0, len(clean_ids), 200):
                batch = clean_ids[idx : idx + 200]
                ph = ",".join("?" for _ in batch)
                where = " AND ".join([*clauses, f"doc_id IN ({ph})"])
                rows = conn.execute(
                    f"""
                    SELECT doc_id, filename, original_filename, archive_path, original_path, md_path, topic, page_count
                    FROM documents
                    WHERE {where}
                    ORDER BY updated_at DESC, doc_id DESC
                    """,
                    [*params, *batch],
                ).fetchall()
                docs.extend(dict(r) for r in rows)
        else:
            where = " AND ".join(clauses)
            rows = conn.execute(
                f"""
                SELECT doc_id, filename, original_filename, archive_path, original_path, md_path, topic, page_count
                FROM documents
                WHERE {where}
                ORDER BY updated_at DESC, doc_id DESC
                LIMIT 1000
                """,
                params,
            ).fetchall()
            docs = [dict(r) for r in rows]

    if not docs:
        raise HTTPException(status_code=404, detail="Нет документов для архива")

    md_texts: dict[str, str] = {}
    if req.include_markdown:
        passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
        missing_md_ids: list[str] = []
        for d in docs:
            md_rel = str(d.get("md_path") or "")
            abs_md = _safe_parsed_path(cfg, md_rel, f"{d['doc_id']}.md")
            if abs_md is None:
                missing_md_ids.append(d["doc_id"])
                continue
            try:
                md_texts[d["doc_id"]] = read_protected_text(abs_md, encrypt=cfg.encrypt_vault, passphrase=passphrase)
            except FileNotFoundError:
                missing_md_ids.append(d["doc_id"])
        if missing_md_ids:
            md_texts.update(db.get_bulk_pages_text(missing_md_ids))

    with tempfile.NamedTemporaryFile(prefix="dv_zip_", suffix=".zip", delete=False) as tf:
        tmp_zip = Path(tf.name)

    used_names: set[str] = set()
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for d in docs:
                did = d["doc_id"]
                src_abs = resolve_safe_user_file(cfg, d, prefer="archive")
                topic_dir = str(d.get("topic") or "Разное").strip("/")
                if src_abs is not None:
                    arc_name = f"{topic_dir}/{src_abs.name}"
                    if arc_name in used_names:
                        arc_name = f"{topic_dir}/{did[:8]}_{src_abs.name}"
                    used_names.add(arc_name)
                    zf.write(src_abs, arcname=arc_name)
                if req.include_markdown:
                    md_txt = md_texts.get(did, "")
                    md_arc = f"{topic_dir}/markdown/{Path(d['filename']).stem}_{did[:6]}.md"
                    zf.writestr(md_arc, md_txt.encode("utf-8"))
    except Exception:
        tmp_zip.unlink(missing_ok=True)
        raise

    def _stream_and_cleanup() -> Iterator[bytes]:
        try:
            with tmp_zip.open("rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    yield chunk
        finally:
            tmp_zip.unlink(missing_ok=True)

    return StreamingResponse(
        _stream_and_cleanup(),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="docvault_export.zip"'},
    )


def _apply_ui_metadata_update(
    cfg: HarnessConfig,
    db: HarnessDB,
    doc_id: str,
    req: MetadataUpdateRequest,
    *,
    defer_obsidian: bool = False,
    defer_seal: bool = False,
) -> dict[str, Any]:
    passport = db.get_document_passport(doc_id)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")

    target_topic = passport["topic"]
    new_rel_archive: str | None = None
    new_filename: str | None = None
    if req.topic is not None and req.topic.strip():
        target_topic = cfg.ensure_topic_registered(req.topic)
        db.ensure_folder(target_topic, created_by="web_ui_user")
        if target_topic != passport["topic"]:
            raw_arch = str(passport.get("archive_path") or "").strip()
            cur_arch = resolve_path(raw_arch, cfg.root_dir) if raw_arch else None
            archive_root = cfg.archive_dir.resolve()
            if (
                cur_arch is not None
                and not cur_arch.is_symlink()
                and cur_arch.resolve().is_relative_to(archive_root)
                and cur_arch.exists()
            ):
                base_name = passport.get("original_filename") or passport["filename"]
                t_name = build_canonical_filename(
                    base_name,
                    target_topic,
                    req.doc_date or passport.get("doc_date") or None,
                    topic_mode=cfg.filename_topic_mode,
                    max_rel_path_len=cfg.max_archive_rel_path_len,
                )
                moved = move_to_topic_folder(cur_arch, cfg.archive_dir, target_topic, doc_id, target_name=t_name)
                new_rel_archive = to_portable_relpath(moved, cfg.root_dir)
                new_filename = moved.name

    locked = list(req.locked_fields or [])
    if req.lock_edited_fields and not req.replace_locked_fields:
        if req.topic is not None and target_topic != str(passport.get("topic") or ""):
            locked.append("topic")
        if req.summary is not None and req.summary != str(passport.get("summary") or ""):
            locked.append("summary")
        if req.doc_date is not None and req.doc_date != str(passport.get("doc_date") or ""):
            locked.append("doc_date")

    ok = db.update_document_analysis(
        doc_id=doc_id,
        topic=target_topic if req.topic is not None else None,
        summary=req.summary,
        doc_date=req.doc_date,
        actor="web_ui_user",
        new_archive_path=new_rel_archive,
        new_filename=new_filename,
        locked_fields=locked if (req.replace_locked_fields or locked) else None,
        unlock_fields=req.unlock_fields,
        replace_locked_fields=bool(req.replace_locked_fields),
    )
    updated_passport = db.get_document_passport(doc_id) if ok else None
    if ok and not defer_obsidian:
        schedule_obsidian_export(cfg)
        event_bus.publish_sync("state_changed", {"kind": "document", "doc_id": doc_id})
    return {
        "ok": ok,
        "doc_id": doc_id,
        "topic": target_topic,
        "archive_path": new_rel_archive or passport["archive_path"],
        "locked_fields": (updated_passport or passport).get("locked_fields", []),
    }


@app.post("/api/documents/bulk-action")
def api_documents_bulk_action(req: BulkDocActionRequest, request: Request) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    loc = _req_locale(request, cfg)
    clean_ids = list(dict.fromkeys(str(d).strip() for d in req.doc_ids if str(d).strip()))
    if not clean_ids:
        raise HTTPException(status_code=400, detail=i18n_t("bulk_empty_ids", loc))

    action = (req.action or "").strip().lower()
    if action == "delete":
        if cfg.trash_enabled and not bool(req.permanent):
            res = db.soft_delete_documents(clean_ids, actor="web_ui_user")
            if res.get("trashed_count", res.get("deleted_count", 0)) > 0:
                schedule_obsidian_export(cfg)
            event_bus.publish_sync("state_changed", {"kind": "bulk_action", "action": "soft_delete"})
            log_stage(cfg.logs_dir, "web_ui", "trash_soft_delete", "ok", details={"count": len(clean_ids)})
            return {"ok": True, "action": "soft_delete", **res}
        res = db.delete_documents(
            clean_ids,
            cfg=cfg,
            delete_archive_files=bool(req.delete_archive_files),
            delete_original_files=bool(req.delete_original_files),
            actor="web_ui_user",
        )
        if res.get("deleted_count", 0) > 0:
            schedule_obsidian_export(cfg)
        event_bus.publish_sync("state_changed", {"kind": "bulk_action", "action": "delete"})
        log_event(cfg.logs_dir, "web_ui", "bulk_delete", {"count": res.get("deleted_count", 0)})
        return {"ok": True, "action": "delete", **res}

    if action == "move":
        if not req.topic.strip():
            raise HTTPException(status_code=400, detail=i18n_t("bulk_topic_required", loc))
        moved = 0
        target_topic = cfg.ensure_topic_registered(req.topic.strip())
        with db.batch_write():
            for did in clean_ids:
                try:
                    upd = _apply_ui_metadata_update(
                        cfg,
                        db,
                        did,
                        MetadataUpdateRequest(topic=target_topic, lock_edited_fields=True),
                        defer_obsidian=True,
                        defer_seal=True,
                    )
                    if upd.get("ok"):
                        moved += 1
                except HTTPException:
                    continue
        if moved > 0:
            schedule_obsidian_export(cfg)
        event_bus.publish_sync("state_changed", {"kind": "bulk_action", "action": "move", "topic": target_topic})
        log_event(cfg.logs_dir, "web_ui", "bulk_move", {"count": moved, "topic": target_topic})
        return {"ok": True, "action": "move", "updated_count": moved, "topic": target_topic}

    if action == "recheck":
        updated = 0
        reason = (req.reason or "Bulk recheck requested from Web UI").strip()
        with db.batch_write():
            for did in clean_ids:
                r = db.request_recheck(doc_id=did, reason=reason, actor="web_ui_user")
                updated += int(r.get("flagged_count") or r.get("updated") or 0)
        event_bus.publish_sync("state_changed", {"kind": "bulk_action", "action": "recheck"})
        log_event(cfg.logs_dir, "web_ui", "bulk_recheck", {"count": updated})
        return {"ok": True, "action": "recheck", "updated_count": updated}

    if action == "mark_verified":
        updated = 0
        with db.batch_write():
            for did in clean_ids:
                if db.update_document_analysis(
                    doc_id=did,
                    quality_tier="high:manual_verified",
                    quality_warning="",
                    analysis_status="verified_agent",
                    actor="web_ui_user",
                ):
                    updated += 1
        event_bus.publish_sync("state_changed", {"kind": "bulk_action", "action": "mark_verified"})
        log_event(cfg.logs_dir, "web_ui", "bulk_verify", {"count": updated})
        return {"ok": True, "action": "mark_verified", "updated_count": updated}

    raise HTTPException(status_code=400, detail=i18n_t("bulk_unknown_action", loc, action=action))


@app.post("/api/documents/{doc_id}/metadata")
def api_update_document_metadata_post(doc_id: str, req: MetadataUpdateRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    return _apply_ui_metadata_update(cfg, db, doc_id, req)


@app.patch("/api/documents/{doc_id}/metadata")
def api_update_document_metadata_patch(doc_id: str, req: MetadataUpdateRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    return _apply_ui_metadata_update(cfg, db, doc_id, req)


@app.post("/api/documents/compare")
def api_compare_documents(req: CompareDocsRequest) -> dict[str, Any]:
    _, db, _ = _runtime()
    old_id = str(req.old_doc_id or "").strip()
    new_id = str(req.new_doc_id or "").strip()
    if not old_id or not new_id:
        raise HTTPException(status_code=400, detail="old_doc_id and new_doc_id are required")
    old_p = db.get_document_passport(old_id)
    if not old_p:
        raise HTTPException(status_code=404, detail=f"Document {old_id} not found")
    new_p = db.get_document_passport(new_id)
    if not new_p:
        raise HTTPException(status_code=404, detail=f"Document {new_id} not found")

    texts = db.get_bulk_pages_text([old_id, new_id])
    old_lines = texts.get(old_id, "").splitlines()
    new_lines = texts.get(new_id, "").splitlines()
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=str(old_p.get("filename") or old_id),
            tofile=str(new_p.get("filename") or new_id),
            lineterm="",
        )
    )
    full_diff = "\n".join(diff_lines)
    budget = max(200, int(req.max_diff_chars))
    diff_truncated = len(full_diff) > budget

    def _money_map(passport: dict[str, Any]) -> dict[str, str]:
        out_m: dict[str, str] = {}
        for t in passport.get("tags") or []:
            if t.get("tag_type") == "money" and t.get("status") != "rejected":
                key = str(t.get("normalized_value") or t.get("value") or "").strip()
                if key:
                    out_m[key] = str(t.get("value") or key)
        return out_m

    old_money = _money_map(old_p)
    new_money = _money_map(new_p)
    old_date = str(old_p.get("doc_date") or "")
    new_date = str(new_p.get("doc_date") or "")
    old_tc = int(old_p.get("table_count") or 0)
    new_tc = int(new_p.get("table_count") or 0)

    return {
        "ok": True,
        "old_doc_id": old_id,
        "new_doc_id": new_id,
        "old_filename": old_p["filename"],
        "new_filename": new_p["filename"],
        "old_display_title": str(old_p.get("display_title") or ""),
        "new_display_title": str(new_p.get("display_title") or ""),
        "doc_date_diff": {"old": old_date, "new": new_date, "changed": old_date != new_date},
        "table_count_diff": {"old": old_tc, "new": new_tc, "delta": new_tc - old_tc},
        "money_tags_diff": {
            "added": [new_money[k] for k in sorted(set(new_money) - set(old_money))],
            "removed": [old_money[k] for k in sorted(set(old_money) - set(new_money))],
            "unchanged": [new_money[k] for k in sorted(set(new_money) & set(old_money))],
        },
        "diff": full_diff[:budget],
        "diff_truncated": diff_truncated,
        "ev_old": build_compact_evidence(doc_id=old_id, page_num=1, quote=str(old_p.get("summary") or old_p["filename"])),
        "ev_new": build_compact_evidence(doc_id=new_id, page_num=1, quote=str(new_p.get("summary") or new_p["filename"])),
    }


@app.post("/api/documents/{doc_id}/supersede")
def api_supersede_document(doc_id: str, req: SupersedeDocRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    if not db.document_exists(doc_id):
        raise HTTPException(status_code=404, detail=f"Document {doc_id} not found")
    if req.clear:
        ok = db.clear_superseded(doc_id=doc_id, actor="web_ui_user")
        sup_by = ""
    else:
        new_id = str(req.new_doc_id or "").strip()
        if not new_id or new_id == doc_id:
            raise HTTPException(status_code=400, detail="new_doc_id must be a different existing document")
        if not db.document_exists(new_id):
            raise HTTPException(status_code=404, detail=f"Document {new_id} not found")
        ok = db.mark_superseded(
            old_doc_id=doc_id,
            new_doc_id=new_id,
            actor="web_ui_user",
            evidence_note=str(req.evidence_note or "").strip(),
        )
        sup_by = new_id
    if ok:
        schedule_obsidian_export(cfg)
        _seal(cfg)
        event_bus.publish_sync("state_changed", {"kind": "document", "action": "supersede", "doc_id": doc_id})
    return {"ok": ok, "doc_id": doc_id, "superseded_by": sup_by}


@app.post("/api/documents/{doc_id}/recheck")
def api_request_doc_recheck(doc_id: str, req: RecheckDocRequest) -> dict[str, Any]:
    _, db, _ = _runtime()
    res = db.request_recheck(doc_id=doc_id, reason=req.reason, actor="web_ui_user")
    event_bus.publish_sync("state_changed", {"kind": "document", "action": "recheck", "doc_id": doc_id})
    return res


@app.get("/api/documents/{doc_id}/markdown")
def api_document_markdown(doc_id: str) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    passport = db.get_document_passport(doc_id)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    md_rel = str(passport.get("md_path") or "")
    abs_md = _safe_parsed_path(cfg, md_rel, f"{doc_id}.md")
    full_md = _read_doc_markdown_text(cfg, db, passport)
    pages = db.read_pages(doc_id, 1, max(1, int(passport.get("page_count") or 100)))
    for p in pages:
        if p.get("screenshot_path"):
            p["screenshot_url"] = f"/api/documents/{doc_id}/pages/{p['page_num']}/screenshot"
    return {
        "doc_id": doc_id,
        "filename": passport["filename"],
        "md_path": md_rel if abs_md is not None else "",
        "abs_md_path": str(abs_md) if abs_md is not None else "",
        "full_markdown": full_md,
        "pages": pages,
    }


@app.get("/api/documents/{doc_id}/markdown/raw", response_class=PlainTextResponse)
def api_document_markdown_raw(doc_id: str) -> PlainTextResponse:
    cfg, db, _ = _runtime()
    passport = db.get_document_passport(doc_id)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    full_md = _read_doc_markdown_text(cfg, db, passport)
    return PlainTextResponse(content=full_md, media_type="text/markdown; charset=utf-8")


@app.post("/api/documents/{doc_id}/pages/{page_num}/markdown")
def api_update_page_markdown(doc_id: str, page_num: int, req: PageMarkdownUpdateRequest) -> dict[str, Any]:
    cfg, db, embedder = _runtime()
    passport = db.get_document_passport(doc_id)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    tables = extract_markdown_tables(req.markdown_text, page_num)
    entities = extract_entities(req.markdown_text, page_num)
    emb = embedder.embed_passages([req.markdown_text])[0]
    res = db.update_page_content(
        doc_id=doc_id,
        page_num=page_num,
        text=req.markdown_text,
        embedding=emb,
        tables=tables,
        entities=entities,
        clear_vlm_flag=req.clear_vlm_flag,
        actor="web_ui_user",
        embedder=embedder,
    )
    if res.get("ok"):
        md_rel = str(passport.get("md_path") or "")
        abs_md = _safe_parsed_path(cfg, md_rel, f"{doc_id}.md")
        if abs_md is not None:
            passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
            write_protected_text(abs_md, res["full_markdown"], encrypt=cfg.encrypt_vault, passphrase=passphrase)
        event_bus.publish_sync("state_changed", {"kind": "page_markdown", "doc_id": doc_id, "page_num": page_num})
    return res


def _serve_protected_png(request: Request, cfg: HarnessConfig, abs_path: Path) -> Response:
    parsed_root = cfg.parsed_dir.resolve()
    enc_path = abs_path.with_name(abs_path.name + ".enc")
    if abs_path.is_symlink() or enc_path.is_symlink():
        raise HTTPException(status_code=404, detail="Screenshot file missing")
    resolved = abs_path.resolve()
    enc_resolved = enc_path.resolve()
    if resolved != parsed_root and resolved.is_relative_to(parsed_root) and resolved.is_file():
        return _etag_response_for_file(request, resolved, "image/png")
    if enc_resolved != parsed_root and enc_resolved.is_relative_to(parsed_root) and enc_resolved.is_file():
        passphrase = cfg.resolve_master_key()
        data = read_protected_bytes(resolved, encrypt=True, passphrase=passphrase, kind="parsed_png")
        return _etag_response_for_bytes(request, data, "image/png")
    raise HTTPException(status_code=404, detail="Screenshot file missing")


@app.get("/api/documents/{doc_id}/pages/{page_num}/screenshot")
def api_page_screenshot(doc_id: str, page_num: int, request: Request) -> Response:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    cfg, db, _ = _runtime()
    rel = db.get_page_screenshot(doc_id, page_num)
    if not rel:
        return api_page_render(doc_id, page_num, request)
    abs_path = _safe_parsed_path(cfg, rel)
    if abs_path is None:
        return api_page_render(doc_id, page_num, request)
    return _serve_protected_png(request, cfg, abs_path)


@app.get("/api/documents/{doc_id}/pages/{page_num}/render")
def api_page_render(doc_id: str, page_num: int, request: Request) -> Response:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    cfg, db, _ = _runtime()
    passport = db.get_document_passport(doc_id)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    rel = db.get_page_screenshot(doc_id, page_num)
    if rel:
        existing_abs = _safe_parsed_path(cfg, rel)
        if existing_abs is not None:
            try:
                return _serve_protected_png(request, cfg, existing_abs)
            except HTTPException:
                pass

    shot_path = _safe_parsed_path(cfg, "", f"{doc_id}_p{int(page_num)}.png")
    if shot_path is None:
        raise HTTPException(status_code=400, detail="Invalid document ID")
    try:
        return _serve_protected_png(request, cfg, shot_path)
    except HTTPException:
        pass

    src_abs = resolve_safe_user_file(cfg, passport, prefer="archive")
    if src_abs is None:
        raise HTTPException(status_code=404, detail="Source document file not found")

    ext = src_abs.suffix.lower()
    if ext in _IMAGE_MEDIA_TYPES:
        return _etag_response_for_file(request, src_abs, _IMAGE_MEDIA_TYPES[ext])
    if ext in {".heic", ".heif"}:
        png_bytes = _convert_heic_to_png_bytes(src_abs)
        if png_bytes:
            return _etag_response_for_bytes(request, png_bytes, "image/png")
        raise HTTPException(status_code=400, detail=f"HEIC/HEIF preview converter unavailable for {ext}")
    if ext != ".pdf":
        raise HTTPException(status_code=400, detail=f"Page render is only supported for PDF/images, got {ext}")

    with _get_render_lock(doc_id, int(page_num)):
        try:
            return _serve_protected_png(request, cfg, shot_path)
        except HTTPException:
            pass
        images_by_page, _ = render_pdf_pages_to_bytes(src_abs, [int(page_num)])
        png_bytes = images_by_page.get(int(page_num))
        if not png_bytes:
            raise HTTPException(status_code=404, detail=f"Failed to render page {page_num}")
        passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
        write_protected_bytes(shot_path, png_bytes, encrypt=cfg.encrypt_vault, passphrase=passphrase, kind="parsed_png")
        return _etag_response_for_bytes(request, png_bytes, "image/png")


@app.get("/api/documents/{doc_id}/tables/{table_idx}/csv", response_class=PlainTextResponse)
def api_table_csv(doc_id: str, table_idx: int, page_num: int | None = Query(default=None)) -> PlainTextResponse:
    _, db, _ = _runtime()
    for tbl in db.get_tables(doc_id):
        if int(tbl["table_idx"]) == table_idx and (page_num is None or int(tbl["page_num"]) == page_num):
            sio = io.StringIO()
            writer = csv.writer(sio)
            for row in csv.reader(io.StringIO(tbl.get("csv_text") or "")):
                writer.writerow([_sanitize_spreadsheet_cell(cell) for cell in row])
            return PlainTextResponse(content="\ufeff" + sio.getvalue(), media_type="text/csv; charset=utf-8")
    raise HTTPException(status_code=404, detail="Table not found")


# ---------------------------------------------------------------------------
# Dynamic Tags, Quarantine & Registry Export
# ---------------------------------------------------------------------------


@app.get("/api/tag-definitions")
def api_list_tag_definitions(request: Request, lang: str | None = Query(default=None)) -> list[dict[str, Any]]:
    cfg, db, _ = _runtime()
    loc = _req_locale(request, cfg, lang)
    defs = db.list_tag_definitions()
    for d in defs:
        d["display_label"] = tag_display_name(d["tag_type"], loc, str(d.get("label") or ""))
    return defs


@app.post("/api/tag-definitions/preview")
def api_preview_tag_definition(req: TagPreviewRequest) -> dict[str, Any]:
    _, db, _ = _runtime()
    try:
        return db.preview_tag_rule(example=req.example, regex_pattern=req.regex_pattern, table_column_hints=req.table_column_hints)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tag-definitions")
def api_define_tag(req: TagDefinitionRequest) -> dict[str, Any]:
    _, db, _ = _runtime()
    try:
        res = db.define_tag(
            tag_type=req.tag_type,
            label=req.label,
            description=req.description,
            regex_pattern=req.regex_pattern,
            table_column_hints=req.table_column_hints,
            link_documents=req.link_documents,
            actor="web_ui_user",
            rescan_existing=req.rescan_existing,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    event_bus.publish_sync("state_changed", {"kind": "tag_definition", "tag_type": req.tag_type})
    return res


@app.get("/api/tags")
def api_list_tags(
    doc_id: str | None = Query(default=None),
    tag_type: str | None = Query(default=None),
    status: str | None = Query(default=None),
    only_tables: bool = Query(default=False),
    limit: int = Query(default=150),
) -> list[dict[str, Any]]:
    _, db, _ = _runtime()
    return db.list_tags(doc_id=doc_id or None, tag_type=tag_type or None, status=status or None, only_tables=only_tables, limit=limit)


@app.post("/api/documents/{doc_id}/tags")
def api_add_doc_tag(doc_id: str, req: AddDocumentTagRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    try:
        res = db.upsert_manual_tags(
            doc_id,
            [{"tag_type": req.tag_type, "value": req.value, "label": req.label or req.tag_type, "status": req.status, "page_num": req.page_num, "table_idx": req.table_idx, "note": req.note}],
            actor="web_ui_user",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Document not found"))
    schedule_obsidian_export(cfg)
    event_bus.publish_sync("state_changed", {"kind": "tag", "doc_id": doc_id})
    return res


@app.post("/api/documents/{doc_id}/tags/verify-all")
def api_verify_all_doc_tags(doc_id: str) -> dict[str, Any]:
    _, db, _ = _runtime()
    res = db.verify_all_document_tags(doc_id, actor="web_ui_user")
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Document not found"))
    event_bus.publish_sync("state_changed", {"kind": "tag", "doc_id": doc_id})
    return res


@app.post("/api/tags/{tag_id}/review")
def api_review_tag(tag_id: int, req: ReviewTagRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    try:
        res = db.review_tag(tag_id=tag_id, status=req.status, new_value=req.new_value, note=req.note, actor="web_ui_user")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Tag not found"))
    schedule_obsidian_export(cfg)
    event_bus.publish_sync("state_changed", {"kind": "tag", "tag_id": tag_id})
    return res


@app.post("/api/tags/recheck")
def api_recheck_tags(req: RecheckTagsRequest, async_mode: int = Query(default=0, alias="async")) -> Any:
    cfg, db, _ = _runtime()

    def _run_recheck(job_id: str | None = None) -> dict[str, Any]:
        if job_id:
            job_manager.update(job_id, phase="rechecking_tags", detail="Rechecking document tags")
        res = db.recheck_tags(doc_id=req.doc_id, mark_stale_needs_review=req.mark_stale_needs_review, actor="web_ui_user")
        if job_id:
            job_manager.update(job_id, phase="done", current=1, total=1)
        return res

    if async_mode:
        job_id = job_manager.submit("tags_recheck", _run_recheck, total=1, label="Recheck tags")
        return JSONResponse({"ok": True, "queued": True, "job_id": job_id}, status_code=202)

    out = _run_recheck()
    event_bus.publish_sync("state_changed", {"kind": "tags_recheck", "doc_id": req.doc_id or ""})
    return out


@app.get("/api/quarantine")
def api_quarantine_list() -> list[dict[str, Any]]:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    _require_unlocked(cfg)
    return list_quarantine_files(cfg)


@app.post("/api/quarantine/retry")
def api_quarantine_retry(req: QuarantineRetryRequest) -> dict[str, Any]:
    cfg_rt = _load_cfg()
    if not cfg_rt.db_path.parent.is_dir():
        cfg_rt.ensure_directories()
    _require_unlocked(cfg_rt)
    attach_ipc_bridge(cfg_rt)
    if cfg_rt.encrypt_vault:
        refresh_active_vault_session(cfg_rt)
    cfg, db, parser, embedder = get_shared_pipeline(cfg_rt)
    if LocalEmbedder is not _ORIG_LOCAL_EMBEDDER:
        embedder = _get_embedder(cfg)
    res = retry_quarantine_file(req.filename, cfg, db, parser, embedder, password=req.password)
    event_bus.publish_sync("state_changed", {"kind": "quarantine_retry", "filename": req.filename})
    return res


@app.delete("/api/quarantine")
def api_quarantine_delete(
    filename: str = Query(default=""),
    all_files: int = Query(default=0, alias="all"),
    empty_only: int = Query(default=0),
) -> dict[str, Any]:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    _require_unlocked(cfg)
    if all_files or empty_only:
        res = clear_quarantine_files(cfg, empty_only=bool(empty_only))
        event_bus.publish_sync("state_changed", {"kind": "quarantine", "action": "clear"})
        return res
    if not filename.strip():
        raise HTTPException(status_code=400, detail="filename or all=1 is required")
    res = delete_quarantine_file(filename, cfg)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=str(res.get("error") or "Invalid quarantine filename"))
    event_bus.publish_sync("state_changed", {"kind": "quarantine", "action": "delete"})
    return res


@app.get("/api/export/registry.csv", response_class=PlainTextResponse)
def api_export_registry_csv(topic: str | None = Query(default=None)) -> PlainTextResponse:
    _, db, _ = _runtime()
    rows = db.build_registry_rows(topic=topic or None, include_subfolders=True)
    buf = io.StringIO()
    cols = ["doc_id", "filename", "topic", "quality_tier", "analysis_status", "page_count", "table_count", "dates", "doc_numbers", "counterparties", "inns", "phones", "amounts", "skus", "other_tags", "summary", "archive_path"]
    writer = csv.DictWriter(buf, fieldnames=cols)
    writer.writeheader()
    safe_rows = [{k: _sanitize_spreadsheet_cell(r.get(k, "")) for k in cols} for r in rows]
    writer.writerows(safe_rows)
    return PlainTextResponse(
        content="\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="harness_registry.csv"'},
    )


@app.get("/api/export/registry.xlsx")
def api_export_registry_xlsx(topic: str | None = Query(default=None)) -> Response:
    import openpyxl

    _, db, _ = _runtime()
    rows = db.build_registry_rows(topic=topic or None, include_subfolders=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Реестр документов"
    headers = ["Файл", "Раздел", "Статус AI", "Уровень", "Страниц", "Таблиц", "Даты", "Номера", "Контрагенты", "ИНН", "Телефоны", "Суммы", "Артикулы", "Прочие теги", "Описание", "Путь", "Doc ID"]
    ws.append(headers)
    xlsx_keys = (
        "filename", "topic", "analysis_status", "quality_tier",
        "page_count", "table_count", "dates", "doc_numbers",
        "counterparties", "inns", "phones", "amounts",
        "skus", "other_tags", "summary", "archive_path", "doc_id",
    )
    for r in rows:
        ws.append([_sanitize_spreadsheet_cell(r[k]) for k in xlsx_keys])
    bio = io.BytesIO()
    wb.save(bio)
    return Response(
        content=bio.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="harness_registry.xlsx"'},
    )


# ---------------------------------------------------------------------------
# MCP Configs (Read-Only GET, Sync POST, Strict Allowlisted Register)
# ---------------------------------------------------------------------------


def _read_or_preview_mcp_config(cfg: HarnessConfig, out_dir: Path, filename: str, entry_builder: Any) -> str:
    f = out_dir / filename
    if f.is_file():
        return f.read_text(encoding="utf-8")
    return json.dumps(entry_builder(), ensure_ascii=False, indent=2)


@app.get("/api/connect-info")
def api_connect_info(request: Request, lang: str | None = Query(default=None)) -> dict[str, Any]:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    loc = _req_locale(request, cfg, lang)
    harness_setup = _harness_setup()

    out_dir = cfg.mcp_configs_dir
    paths = harness_setup.client_mcp_paths()
    registered_clients: dict[str, bool] = {
        client_name: harness_setup.is_mcp_registered_in_file(target_file)
        for client_name, target_file in paths.items()
    }
    ws_status_fn = getattr(harness_setup, "get_workspace_mcp_status", None)
    workspace_clients = ws_status_fn(cfg) if callable(ws_status_fn) else {}
    workspace_all_ready = bool(workspace_clients) and all(
        bool(v.get("registered")) and bool(v.get("paths_current")) for v in workspace_clients.values()
    )

    base_entry = harness_setup._build_mcp_server_entry(cfg, include_cwd=False)
    cwd_entry = harness_setup._build_mcp_server_entry(cfg, include_cwd=True)
    return {
        "root_dir": str(cfg.root_dir),
        "inbox_dir": str(cfg.inbox_dir),
        "parsed_dir": str(cfg.parsed_dir),
        "mcp_configs_dir": str(out_dir),
        "project_mcp_files": [v["path"] for v in workspace_clients.values()] if workspace_clients else [
            str(cfg.root_dir / ".mcp.json"),
            str(cfg.root_dir / ".cursor" / "mcp.json"),
            str(cfg.root_dir / ".vscode" / "mcp.json"),
        ],
        "workspace_clients": workspace_clients,
        "workspace_all_ready": workspace_all_ready,
        "any_global_registered": any(registered_clients.values()),
        "encrypt_vault": bool(cfg.encrypt_vault),
        "http_mcp_enabled": bool(cfg.mcp_http_enabled),
        "http_mcp_url": f"{ui_base_url(cfg)}{cfg.mcp_http_path}",
        "apple_vision_available": is_apple_vision_available(cache_dir=cfg.ocria_cache_dir),
        "mcp_data_notice": i18n_t("mcp_data_notice", loc),
        "registered_clients": registered_clients,
        "agent_prompt": (out_dir / "PASTE_TO_AGENT_PROMPT.txt").read_text(encoding="utf-8") if (out_dir / "PASTE_TO_AGENT_PROMPT.txt").is_file() else f"Подключи DocVault ({cfg.root_dir}) и вызови get_harness_status().",
        "antigravity_json": _read_or_preview_mcp_config(cfg, out_dir, "antigravity_mcp.json", lambda: {"mcpServers": {"portable-doc-harness": base_entry}}),
        "cursor_json": _read_or_preview_mcp_config(cfg, out_dir, "cursor_mcp.json", lambda: {"mcpServers": {"portable-doc-harness": cwd_entry}}),
        "windsurf_json": _read_or_preview_mcp_config(cfg, out_dir, "windsurf_mcp.json", lambda: {"mcpServers": {"portable-doc-harness": cwd_entry}}),
        "codex_json": _read_or_preview_mcp_config(cfg, out_dir, "codex_mcp.json", lambda: {"mcpServers": {"portable-doc-harness": cwd_entry}}),
        "claude_desktop_json": _read_or_preview_mcp_config(cfg, out_dir, "claude_desktop_mcp.json", lambda: {"mcpServers": {"portable-doc-harness": base_entry}}),
        "claude_code_command": (out_dir / "claude_code_command.txt").read_text(encoding="utf-8") if (out_dir / "claude_code_command.txt").is_file() else "",
        "client_paths": {k: str(v) for k, v in paths.items()},
    }


@app.post("/api/connect-sync")
def api_connect_sync() -> dict[str, Any]:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    _require_unlocked(cfg)
    harness_setup = _harness_setup()

    out_dir = harness_setup.generate_mcp_configs(cfg)
    event_bus.publish_sync("state_changed", {"kind": "connect_sync"})
    return {"ok": True, "mcp_configs_dir": str(out_dir)}


@app.post("/api/connect-register")
def api_connect_register(req: ConnectRegisterRequest) -> dict[str, Any]:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    harness_setup = _harness_setup()

    paths = harness_setup.client_mcp_paths()
    if req.client not in paths:
        raise HTTPException(status_code=400, detail=f"Unsupported MCP client: {req.client}")
    allowed_target = paths[req.client].resolve()
    if req.target_file and Path(req.target_file).resolve() != allowed_target:
        raise HTTPException(status_code=403, detail="Target MCP path is not in the client allowlist")
    harness_setup.generate_mcp_configs(cfg)
    entry = harness_setup._build_mcp_server_entry(cfg, include_cwd=(req.client in {"cursor", "windsurf", "codex"}))
    written = harness_setup.register_mcp_in_file(allowed_target, entry)
    event_bus.publish_sync("state_changed", {"kind": "connect_register", "client": req.client})
    return {"ok": True, "client": req.client, "written_path": str(written)}


@app.post("/api/connect-unregister")
def api_connect_unregister(req: ConnectRegisterRequest) -> dict[str, Any]:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    harness_setup = _harness_setup()

    paths = harness_setup.client_mcp_paths()
    if req.client not in paths:
        raise HTTPException(status_code=400, detail=f"Unsupported MCP client: {req.client}")
    allowed_target = paths[req.client].resolve()
    if req.target_file and Path(req.target_file).resolve() != allowed_target:
        raise HTTPException(status_code=403, detail="Target MCP path is not in the client allowlist")
    removed = harness_setup.unregister_mcp_in_file(allowed_target)
    event_bus.publish_sync("state_changed", {"kind": "connect_unregister", "client": req.client})
    return {"ok": True, "client": req.client, "target_path": str(allowed_target), "removed": removed}


@app.post("/api/connect-unregister-all")
def api_connect_unregister_all() -> dict[str, Any]:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    harness_setup = _harness_setup()
    harness_setup.generate_mcp_configs(cfg)
    res = harness_setup.unregister_all_global_mcp()
    event_bus.publish_sync("state_changed", {"kind": "connect_unregister_all"})
    return res


# ---------------------------------------------------------------------------
# Maintenance, Graph, Events, Memory, Todos, Notebooks, Updates
# ---------------------------------------------------------------------------


@app.post("/api/maintenance/prune-screenshots")
def api_prune_screenshots() -> dict[str, Any]:
    cfg, db, _ = _runtime()
    res = db.prune_non_vlm_screenshots(cfg.root_dir, parsed_dir=cfg.parsed_dir)
    log_event(cfg.logs_dir, "web_ui", "screenshots_pruned", res)
    event_bus.publish_sync("state_changed", {"kind": "maintenance", "action": "prune_screenshots"})
    return res


@app.post("/api/system/reconcile")
def api_system_reconcile() -> dict[str, Any]:
    cfg, db, _ = _runtime()
    res = db.reconcile_archive(cfg)
    event_bus.publish_sync("state_changed", {"kind": "reconcile"})
    return res


@app.get("/api/vlm-pages")
def api_vlm_pages() -> list[dict[str, Any]]:
    _, db, _ = _runtime()
    return db.list_needs_vlm_pages(limit=50)


@app.get("/api/memory")
def api_memory(
    q: str = Query(default=""),
    topic: str | None = Query(default=None),
    doc_id: str | None = Query(default=None),
    privacy: str | None = Query(default=None),  # Deprecated no-op
) -> list[dict[str, Any]]:
    _ = privacy
    _, db, embedder = _runtime()
    q_vec = embedder.embed_query(q) if q.strip() else None
    return db.memory_search(query=q, query_embedding=q_vec, topic=topic or None, doc_id=doc_id or None, limit=100)


@app.post("/api/memory")
def api_add_memory(req: MemoryRequest) -> dict[str, Any]:
    cfg, db, embedder = _runtime()
    emb = embedder.embed_passages([req.fact])[0]
    mem_id = db.memory_save(topic=req.topic, fact=req.fact, author_agent="web_ui_user", doc_id=req.doc_id, quality_tier="high:external_agent", embedding=emb)
    schedule_obsidian_export(cfg)
    event_bus.publish_sync("state_changed", {"kind": "memory", "memory_id": mem_id})
    return {"ok": True, "memory_id": mem_id}


@app.post("/api/memory/{memory_id}")
def api_update_memory(memory_id: int, req: MemoryUpdateRequest) -> dict[str, Any]:
    cfg, db, embedder = _runtime()
    emb = embedder.embed_passages([req.fact])[0] if (req.fact and req.fact.strip()) else None
    res = db.update_memory(memory_id, topic=req.topic, fact=req.fact, embedding=emb, actor="web_ui_user")
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Memory not found"))
    schedule_obsidian_export(cfg)
    event_bus.publish_sync("state_changed", {"kind": "memory", "memory_id": memory_id})
    return res


@app.delete("/api/memory/{memory_id}")
def api_delete_memory(memory_id: int) -> dict[str, Any]:
    _, db, _ = _runtime()
    deleted = db.delete_memory(memory_id, actor="web_ui_user")
    if not deleted:
        raise HTTPException(status_code=404, detail="Memory not found")
    event_bus.publish_sync("state_changed", {"kind": "memory", "action": "deleted", "memory_id": memory_id})
    return {"ok": True, "deleted": memory_id}


@app.get("/api/history")
def api_history() -> list[dict[str, Any]]:
    _, db, _ = _runtime()
    return db.get_history(limit=50)


@app.get("/api/logs")
def api_logs(file: str = Query(default="harness.log"), limit: int = Query(default=120)) -> dict[str, Any]:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    lines = read_recent_logs(cfg.logs_dir, limit=limit, log_name=file)
    return {"file": file, "logs_dir": str(cfg.logs_dir), "lines": lines}


@app.get("/api/integrity")
def api_integrity() -> dict[str, Any]:
    cfg, db, _ = _runtime()
    res = db.check_integrity(cfg.root_dir, encrypt_vault=cfg.encrypt_vault)
    log_event(
        cfg.logs_dir,
        "web_ui",
        "integrity_check",
        {"ok": res["ok"], "integrity_check": res["integrity_check"], "documents": res["documents"], "missing": len(res["missing_files"])},
        level="INFO" if res["ok"] else "ERROR",
    )
    return res


@app.get("/api/graph")
def api_graph(
    topic: str | None = Query(default=None),
    include_subfolders: bool = Query(default=True),
    relation_type: str | None = Query(default=None),
    include_entities: bool = Query(default=False),
    include_topics: bool = Query(default=False),
    hide_semantic: bool = Query(default=False),
    include_proposed: bool = Query(default=False),
    status: str | None = Query(default=None),
    limit_nodes: int = Query(default=250),
) -> dict[str, Any]:
    _, db, _ = _runtime()
    return db.get_graph_data(
        topic=topic or None,
        include_subfolders=include_subfolders,
        relation_type=relation_type or None,
        limit_nodes=max(10, min(500, int(limit_nodes))),
        include_entities=include_entities,
        include_topics=include_topics,
        hide_semantic=hide_semantic,
        include_proposed=include_proposed,
        status_filter=status or None,
    )


@app.post("/api/relations/rebuild")
def api_relations_rebuild(async_mode: int = Query(default=0, alias="async")) -> Any:
    cfg, db, _ = _runtime()

    def _run_rebuild(job_id: str | None = None) -> dict[str, Any]:
        if job_id:
            job_manager.update(job_id, phase="rebuilding", detail="Rebuilding semantic relations")
        res = db.rebuild_all_semantic_relations(threshold=cfg.semantic_link_threshold, top_k=cfg.semantic_link_top_k)
        schedule_obsidian_export(cfg)
        log_event(cfg.logs_dir, "webui", "relations_rebuilt", res)
        if job_id:
            job_manager.update(job_id, phase="done", current=1, total=1)
        return {"ok": True, **res}

    if async_mode:
        job_id = job_manager.submit("relations_rebuild", _run_rebuild, total=1, label="Rebuild semantic relations")
        return JSONResponse({"ok": True, "queued": True, "job_id": job_id}, status_code=202)

    out = _run_rebuild()
    event_bus.publish_sync("state_changed", {"kind": "relations"})
    return out


@app.post("/api/relations/{relation_id}/review")
def api_review_relation(relation_id: int, req: RelationReviewRequest) -> dict[str, Any]:
    _, db, _ = _runtime()
    try:
        res = db.review_relation(relation_id, req.action, actor="web_ui_user", evidence_note=req.evidence_note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Relation not found"))
    event_bus.publish_sync("state_changed", {"kind": "relation", "relation_id": relation_id})
    return res


@app.post("/api/relations")
def api_create_relation(req: RelationCreateRequest) -> dict[str, Any]:
    _, db, _ = _runtime()
    if not db.document_exists(req.source_doc_id) or not db.document_exists(req.target_doc_id):
        raise HTTPException(status_code=404, detail="Документ не найден")
    added = db.add_relation(
        source_doc_id=req.source_doc_id,
        target_doc_id=req.target_doc_id,
        relation_type=req.relation_type,
        shared_value=req.shared_value,
        status="verified",
        source="web_ui_user",
        verified_by="web_ui_user",
        evidence_note=req.evidence_note,
        unreject=True,
        bidirectional=True,
    )
    event_bus.publish_sync("state_changed", {"kind": "relation", "source_doc_id": req.source_doc_id})
    return {"ok": True, "added": added}


@app.get("/api/doctor")
def api_doctor() -> dict[str, Any]:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    _require_unlocked(cfg)
    harness_setup = _harness_setup()

    return harness_setup.run_doctor(cfg)


@app.post("/api/doctor/sync")
def api_doctor_sync() -> dict[str, Any]:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    _require_unlocked(cfg)
    harness_setup = _harness_setup()

    res = harness_setup.sync_installation(cfg, offline=False)
    log_event(cfg.logs_dir, "webui", "doctor_sync", {"ok": res.get("ok"), "missing": res.get("missing", [])})
    event_bus.publish_sync("state_changed", {"kind": "doctor_sync"})
    return res


@app.get("/api/events")
def api_list_events(
    status: str | None = Query(default=None),
    category: str | None = Query(default=None),
    days_ahead: int | None = Query(default=None),
    include_past: bool = Query(default=False),
    doc_id: str | None = Query(default=None),
    privacy: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    _ = privacy
    _, db, _ = _runtime()
    return db.list_events(status=status or None, category=category or None, days_ahead=days_ahead, include_past=include_past, doc_id=doc_id or None)


@app.post("/api/events")
def api_add_event(req: EventCreateRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    try:
        ev = db.add_event(
            title=req.title,
            event_date=req.event_date,
            event_time=req.event_time,
            category=req.category,
            location=req.location,
            person_or_org=req.person_or_org,
            notes=req.notes,
            doc_id=req.doc_id,
            reminder_days=req.reminder_days,
            created_by="web_ui_user",
        )
        log_event(cfg.logs_dir, "web_ui", "event_created", {"event_id": ev["id"], "event_date": req.event_date})
        event_bus.publish_sync("state_changed", {"kind": "event", "action": "created", "event_id": ev["id"]})
        return {"ok": True, "event": ev}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/events/{event_id}/status")
def api_update_event_status(event_id: int, req: EventStatusRequest) -> dict[str, Any]:
    _, db, _ = _runtime()
    try:
        ok = db.update_event_status(event_id, req.status, notes=req.notes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail="Event not found")
    event_bus.publish_sync("state_changed", {"kind": "event", "action": "updated", "event_id": event_id})
    return {"ok": True, "event_id": event_id, "status": req.status}


@app.patch("/api/events/{event_id}")
def api_update_event(event_id: int, req: EventUpdateRequest) -> dict[str, Any]:
    _, db, _ = _runtime()
    try:
        res = db.update_event(
            event_id,
            title=req.title,
            event_date=req.event_date,
            event_time=req.event_time,
            category=req.category,
            location=req.location,
            person_or_org=req.person_or_org,
            notes=req.notes,
            doc_id=req.doc_id,
            status=req.status,
            reminder_days=req.reminder_days,
            actor="web_ui_user",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Event not found"))
    event_bus.publish_sync("state_changed", {"kind": "event", "action": "updated", "event_id": event_id})
    return res


@app.delete("/api/events/{event_id}")
def api_delete_event(event_id: int) -> dict[str, Any]:
    _, db, _ = _runtime()
    res = db.delete_event(event_id, actor="web_ui_user")
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Event not found"))
    event_bus.publish_sync("state_changed", {"kind": "event", "action": "deleted", "event_id": event_id})
    return res


@app.get("/api/events/calendar.ics")
def api_events_ics() -> PlainTextResponse:
    _, db, _ = _runtime()
    ics = db.export_events_ics(status="planned")
    return PlainTextResponse(ics, media_type="text/calendar; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="harness_events.ics"'})


@app.post("/api/notes/quick")
def api_quick_note(req: QuickNoteRequest) -> dict[str, Any]:
    cfg_rt, _, _ = _runtime()
    cfg, db, parser, embedder = get_shared_pipeline(cfg_rt)
    if LocalEmbedder is not _ORIG_LOCAL_EMBEDDER:
        embedder = _get_embedder(cfg)
    safe_stem = re.sub(r"[^\w\-]+", "_", (req.title or "note").strip(), flags=re.UNICODE).strip("_")[:60] or "note"
    md_body = f"# {req.title}\n\nТип: {req.note_type}\n\n{req.content.strip()}\n"
    with tempfile.TemporaryDirectory(prefix="pdh_note_") as td:
        note_path = _safe_child_path(Path(td), f"{safe_stem}.md", fallback_name="note.md")
        note_path.write_text(md_body, encoding="utf-8")
        res = ingest_file(
            note_path,
            cfg,
            db,
            parser,
            embedder,
            move_from_inbox=False,
            forced_topic=req.topic or "Заметки",
            defer_obsidian_export=True,
        )
    ev = None
    if req.event_date.strip():
        ev = db.add_event(
            title=req.title,
            event_date=req.event_date.strip(),
            category=req.note_type or "note",
            notes=req.content[:400],
            doc_id=res.get("doc_id", ""),
            created_by="web_ui_user",
        )
    schedule_obsidian_export(cfg)
    event_bus.publish_sync("state_changed", {"kind": "quick_note", "doc_id": res.get("doc_id", "")})
    return {"ok": True, "ingest": res, "doc_id": res.get("doc_id", ""), "event": ev}


@app.get("/api/brief")
def api_brief(days_ahead: int = Query(default=14)) -> dict[str, Any]:
    _, db, _ = _runtime()
    return db.get_daily_brief(days_ahead=days_ahead)


@app.get("/api/todos")
def api_list_todos(
    done: int | None = Query(default=None),
    topic: str | None = Query(default=None),
    doc_id: str | None = Query(default=None),
    notebook_id: int | None = Query(default=None),
    q: str | None = Query(default=None),
    privacy: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    _ = privacy
    _, db, _ = _runtime()
    done_flag = None if done is None else bool(done)
    return db.list_todos(done=done_flag, topic=topic or None, doc_id=doc_id or None, notebook_id=notebook_id, query=q or None, limit=300)


@app.post("/api/todos")
def api_add_todo(req: TodoCreateRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    try:
        todo = db.add_todo(
            title=req.title,
            priority=req.priority,
            due_date=req.due_date,
            topic=req.topic,
            notes=req.notes,
            doc_id=req.doc_id,
            notebook_id=req.notebook_id,
            created_by="web_ui_user",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    schedule_obsidian_export(cfg)
    event_bus.publish_sync("state_changed", {"kind": "todo"})
    return {"ok": True, "todo": todo}


@app.post("/api/todos/{todo_id}")
def api_update_todo(todo_id: int, req: TodoUpdateRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    try:
        res = db.update_todo(
            todo_id,
            title=req.title,
            done=req.done,
            priority=req.priority,
            due_date=req.due_date,
            topic=req.topic,
            notes=req.notes,
            doc_id=req.doc_id,
            actor="web_ui_user",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Todo not found"))
    schedule_obsidian_export(cfg)
    event_bus.publish_sync("state_changed", {"kind": "todo", "todo_id": todo_id})
    return res


@app.delete("/api/todos/{todo_id}")
def api_delete_todo(todo_id: int) -> dict[str, Any]:
    _, db, _ = _runtime()
    res = db.delete_todo(todo_id, actor="web_ui_user")
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Todo not found"))
    event_bus.publish_sync("state_changed", {"kind": "todo", "action": "deleted", "todo_id": todo_id})
    return res


def _hydrate_dossiers_staleness(db: HarnessDB, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    dossier_items = [it for it in items if str(it.get("kind") or "note") == "dossier"]
    if not dossier_items:
        return items
    parsed_ids: dict[int, list[str]] = {}
    all_ids: set[str] = set()
    for idx, it in enumerate(dossier_items):
        raw_ids = it.get("source_doc_ids")
        if not isinstance(raw_ids, list):
            try:
                raw_ids = json.loads(str(it.get("source_doc_ids_json") or "[]"))
            except Exception:
                raw_ids = []
        clean = [str(x).strip() for x in (raw_ids or []) if str(x).strip()]
        parsed_ids[idx] = clean
        all_ids.update(clean)

    active_map: dict[str, dict[str, Any]] = {}
    if all_ids:
        id_list = sorted(all_ids)
        with db._connect() as conn:
            for start in range(0, len(id_list), 400):
                batch = id_list[start : start + 400]
                ph = ",".join("?" for _ in batch)
                for row in conn.execute(
                    f"""
                    SELECT doc_id, updated_at
                    FROM documents
                    WHERE doc_id IN ({ph})
                      AND COALESCE(deleted_at, '') = ''
                      AND COALESCE(is_active, 1) = 1
                    """,
                    batch,
                ).fetchall():
                    active_map[str(row["doc_id"])] = {"doc_id": str(row["doc_id"]), "updated_at": str(row["updated_at"] or "")}

    for idx, it in enumerate(dossier_items):
        s_ids = parsed_ids[idx]
        s_id_set = set(s_ids)
        cur_docs = [active_map[did] for did in s_ids if did in active_map]
        cur_hash = _compute_source_hash(cur_docs)
        stored_hash = str(it.get("source_hash") or "")
        stale = bool((cur_hash != stored_hash) or (len(cur_docs) != len(s_ids)))
        if not stale:
            ek = str(it.get("entity_key") or "").strip()
            if ek:
                matched = _fetch_docs_for_dossier(db, ek, None)
                if any(str(d.get("doc_id") or "") not in s_id_set for d in matched):
                    stale = True
        it["is_stale"] = stale
    return items


@app.get("/api/notebooks")
def api_list_notebooks(
    topic: str | None = Query(default=None),
    doc_id: str | None = Query(default=None),
    q: str | None = Query(default=None),
    privacy: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    _ = privacy
    _, db, _ = _runtime()
    items = db.list_notebooks(topic=topic or None, doc_id=doc_id or None, query=q or None, limit=200)
    return _hydrate_dossiers_staleness(db, items)


@app.post("/api/notebooks")
def api_create_notebook(req: NotebookCreateRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    try:
        res = db.save_notebook(title=req.title, topic=req.topic, content=req.content, doc_id=req.doc_id, pinned=req.pinned, created_by="web_ui_user")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    schedule_obsidian_export(cfg)
    event_bus.publish_sync("state_changed", {"kind": "notebook"})
    return res


@app.post("/api/notebooks/{notebook_id}")
def api_update_notebook(notebook_id: int, req: NotebookUpdateRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    try:
        res = db.save_notebook(
            notebook_id=notebook_id,
            title=req.title or "",
            topic=req.topic or "Заметки",
            content=req.content if req.content is not None else "",
            append=req.append,
            doc_id=req.doc_id if req.doc_id is not None else "",
            pinned=req.pinned,
            created_by="web_ui_user",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Notebook not found"))
    schedule_obsidian_export(cfg)
    event_bus.publish_sync("state_changed", {"kind": "notebook", "notebook_id": notebook_id})
    return res


@app.delete("/api/notebooks/{notebook_id}")
def api_delete_notebook(notebook_id: int) -> dict[str, Any]:
    _, db, _ = _runtime()
    res = db.delete_notebook(notebook_id, actor="web_ui_user")
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Notebook not found"))
    event_bus.publish_sync("state_changed", {"kind": "notebook", "action": "deleted", "notebook_id": notebook_id})
    return res


@app.get("/api/system/update-check")
def api_system_update_check(request: Request, fetch: int = Query(default=0), lang: str | None = Query(default=None)) -> dict[str, Any]:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    _require_unlocked(cfg)
    loc = _req_locale(request, cfg, lang)
    harness_setup = _harness_setup()

    return harness_setup.check_github_updates(cfg, fetch=bool(fetch), locale=loc)


@app.post("/api/system/update-apply")
def api_system_update_apply(request: Request, req: UpdateApplyRequest | None = None) -> dict[str, Any]:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    _require_unlocked(cfg)
    loc = _req_locale(request, cfg)
    harness_setup = _harness_setup()

    autostash = bool(req.autostash) if req is not None else False
    try:
        res = harness_setup.apply_safe_github_update(cfg, locale=loc, autostash=autostash)
    except TypeError:
        res = harness_setup.apply_safe_github_update(cfg, locale=loc)
    log_event(cfg.logs_dir, "web_ui", "system_update_apply", {"ok": res.get("ok"), "updated": res.get("updated")})
    event_bus.publish_sync(
        "state_changed",
        {"kind": "system_update", "restart_required": bool(res.get("restart_required"))},
    )
    return res


@app.post("/api/system/reset-stuck")
def api_system_reset_stuck() -> dict[str, Any]:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    _require_unlocked(cfg)
    reset_jobs = job_manager.force_reset_active(stalled_only=False)
    guard = get_resource_guard()
    guard.reset_controller()
    guard.reset_gpu_circuit()
    log_event(cfg.logs_dir, "web_ui", "system_reset_stuck", {"reset_jobs": reset_jobs})
    event_bus.publish_sync("state_changed", {"kind": "system_reset_stuck", "reset_jobs": reset_jobs})
    return {"ok": True, "reset_jobs": reset_jobs, "guard_status": guard.status()}


@app.get("/api/system/upgrade-plan")
def api_system_upgrade_plan() -> dict[str, Any]:
    cfg, db, _ = _runtime()
    from .upgrade_engine import compute_upgrade_plan

    return compute_upgrade_plan(cfg, db, include_doc_samples=True, check_parsed_files=True)


@app.post("/api/system/upgrade-archive")
def api_system_upgrade_archive(
    req: ArchiveUpgradeRequest,
    async_mode: int = Query(default=1, alias="async"),
) -> Any:
    cfg_rt = _load_cfg()
    if not cfg_rt.db_path.parent.is_dir():
        cfg_rt.ensure_directories()
    _require_unlocked(cfg_rt)
    attach_ipc_bridge(cfg_rt)
    if cfg_rt.encrypt_vault:
        refresh_active_vault_session(cfg_rt)
    from .upgrade_engine import run_archive_upgrade

    def _run_upgrade(job_id: str | None = None) -> dict[str, Any]:
        cfg_job = _load_cfg()
        if not cfg_job.db_path.parent.is_dir():
            cfg_job.ensure_directories()
        attach_ipc_bridge(cfg_job)
        if cfg_job.encrypt_vault:
            refresh_active_vault_session(cfg_job)
        mgr = get_model_manager()
        db_job = mgr.get_db(cfg_job)
        parser_job = mgr.get_parser(cfg_job)
        embedder_job = _get_embedder(cfg_job)

        def _progress(info: dict[str, Any]) -> None:
            if job_id:
                job_manager.update(
                    job_id,
                    phase=str(info.get("phase") or "upgrading"),
                    current=int(info.get("current") or 0),
                    total=int(info.get("total") or 0),
                    detail=str(info.get("detail") or ""),
                )

        res = run_archive_upgrade(
            cfg_job,
            db_job,
            parser_job,
            embedder_job,
            scope=req.scope,
            include_reparse=req.include_reparse,
            include_embeddings=req.include_embeddings,
            include_chunks=req.include_chunks,
            include_tags_relations=req.include_tags_relations,
            include_quarantine=req.include_quarantine,
            doc_ids=req.doc_ids,
            progress_cb=_progress if job_id else None,
            cancel_check=(lambda: job_manager.is_cancelled(job_id)) if job_id else None,
            actor="web_ui_user",
        )
        log_event(
            cfg_job.logs_dir,
            "web_ui",
            "archive_upgrade",
            {
                "scope": req.scope,
                "documents_updated": res.get("documents_updated", 0),
                "reparsed": res.get("reparsed", 0),
                "preserved_vlm_pages": res.get("preserved_vlm_pages", 0),
                "cancelled": bool(res.get("cancelled")),
            },
        )
        return res

    if async_mode:
        job_id = job_manager.submit("archive_upgrade", _run_upgrade, total=0, label="Archive upgrade")
        return JSONResponse({"ok": True, "queued": True, "job_id": job_id}, status_code=202)

    out = _run_upgrade()
    event_bus.publish_sync("state_changed", {"kind": "archive_upgrade", "scope": req.scope})
    safe_errors = [
        {
            "doc_id": str(e.get("doc_id") or ""),
            "filename": str(e.get("filename") or ""),
            "step": str(e.get("step") or ""),
            "error": re.sub(r"[^A-Za-z0-9_.-]+", "_", str(e.get("error") or "error"))[:64],
        }
        for e in (out.get("errors") or [])
        if isinstance(e, dict)
    ]
    if not out.get("ok"):
        return {
            "ok": False,
            "busy": bool(out.get("busy")),
            "error": re.sub(r"[^A-Za-z0-9_.-]+", "_", str(out.get("error") or "upgrade_failed"))[:64],
            "scope": str(out.get("scope") or req.scope),
            "cancelled": bool(out.get("cancelled")),
        }
    return {
        "ok": True,
        "scope": str(out.get("scope") or req.scope),
        "cancelled": bool(out.get("cancelled")),
        "documents_total": int(out.get("documents_total") or 0),
        "documents_updated": int(out.get("documents_updated") or 0),
        "reparsed": int(out.get("reparsed") or 0),
        "embeddings_updated": int(out.get("embeddings_updated") or 0),
        "chunks_updated": int(out.get("chunks_updated") or 0),
        "parsed_cache_rebuilt": int(out.get("parsed_cache_rebuilt") or 0),
        "preserved_vlm_pages": int(out.get("preserved_vlm_pages") or 0),
        "quarantine_retried": int(out.get("quarantine_retried") or 0),
        "quarantine_succeeded": int(out.get("quarantine_succeeded") or 0),
        "tags": out.get("tags") if isinstance(out.get("tags"), dict) else {},
        "relations": out.get("relations") if isinstance(out.get("relations"), dict) else {},
        "errors": safe_errors,
        "plan_after": out.get("plan_after") if isinstance(out.get("plan_after"), dict) else {},
    }


@app.get("/api/system/upgrade-history")
def api_system_upgrade_history(limit: int = Query(default=10, ge=1, le=50)) -> list[dict[str, Any]]:
    _, db, _ = _runtime()
    return db.get_history(event_types=("archive_upgrade", "lightweight_auto_upgrade"), limit=limit)


@app.get("/api/system/diagnostics-bundle")
def api_system_diagnostics_bundle() -> dict[str, Any]:
    cfg, db, _ = _runtime()
    from .updater import _read_app_version
    from .upgrade_engine import compute_upgrade_plan, get_pipeline_versions

    pipeline_versions = get_pipeline_versions(cfg)
    doctor = _harness_setup().run_doctor(cfg)
    bundle = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "app_version": _read_app_version(cfg.root_dir),
        "schema_version": pipeline_versions.get("schema_version"),
        "pipeline_versions": pipeline_versions,
        "doctor": doctor,
        "hardware": detect_hardware().to_dict(),
        "compute_plan": get_compute_plan(cfg).to_dict(),
        "guard_status": get_resource_guard().status(),
        "upgrade_plan": compute_upgrade_plan(cfg, db, include_doc_samples=False, check_parsed_files=False),
        "upgrade_history": db.get_history(
            event_types=("archive_upgrade", "lightweight_auto_upgrade"),
            limit=5,
        ),
        "recent_logs": read_recent_logs(cfg.logs_dir, limit=40, log_name="harness.log"),
    }
    return sanitize_diagnostics_payload(
        bundle,
        max_list_items=100,
        redact_filenames=True,
        strict_privacy=bool(getattr(cfg, "strict_privacy_redaction", True)),
    )


@app.post("/api/system/restart")
def api_system_restart(req: RestartRequest) -> JSONResponse:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    _require_unlocked(cfg)
    active = [j for j in job_manager.list_jobs(limit=50) if j.get("status") in {"queued", "running"}]
    active_ingests = get_resource_guard().active_ingest_slots
    cal_running = is_calibration_running()
    if (active or active_ingests > 0 or cal_running) and not req.force:
        return JSONResponse(
            {
                "ok": False,
                "restarting": False,
                "active_jobs": len(active),
                "active_ingest_slots": active_ingests,
                "calibration_running": cal_running,
                "detail": "Active background jobs, ingestions, or hardware calibration are running. Wait or cancel them before restarting.",
            },
            status_code=409,
        )
    if cfg.encrypt_vault:
        try:
            seal_active_vault_session(cfg, force=False)
        except Exception:
            pass
    from .launcher import request_graceful_restart

    scheduled = request_graceful_restart(delay_sec=0.35)
    if scheduled:
        job_manager.reject_new_jobs()
        mode = "supervised" if os.environ.get("DOCVAULT_SUPERVISED") == "1" else ("execv" if os.name != "nt" else "detached_spawn")
        event_bus.publish_sync("state_changed", {"kind": "system_restarting", "mode": mode})
        log_event(cfg.logs_dir, "web_ui", "system_restart_requested", {"mode": mode})
        return JSONResponse(
            {"ok": True, "restarting": True, "mode": mode, "message": "Restarting DocVault..."},
            status_code=202,
        )
    return JSONResponse(
        {
            "ok": True,
            "restarting": False,
            "mode": "manual",
            "message": "Automatic restart is unavailable in this launch mode — please restart DocVault manually.",
        },
        status_code=202,
    )


@app.post("/api/system/shutdown")
def api_system_shutdown(req: ShutdownRequest) -> JSONResponse:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    _require_unlocked(cfg)
    active = [j for j in job_manager.list_jobs(limit=50) if j.get("status") in {"queued", "running"}]
    active_ingests = get_resource_guard().active_ingest_slots
    cal_running = is_calibration_running()
    if (active or active_ingests > 0 or cal_running) and not req.force:
        return JSONResponse(
            {
                "ok": False,
                "shutting_down": False,
                "active_jobs": len(active),
                "active_ingest_slots": active_ingests,
                "calibration_running": cal_running,
                "detail": "Active background jobs, ingestions, or hardware calibration are running. Wait or cancel them before shutting down.",
            },
            status_code=409,
        )
    if cfg.encrypt_vault:
        try:
            seal_active_vault_session(cfg, force=False)
        except Exception:
            pass
    from .launcher import request_graceful_shutdown

    scheduled = request_graceful_shutdown(delay_sec=0.35)
    if scheduled:
        job_manager.reject_new_jobs()
        event_bus.publish_sync("state_changed", {"kind": "system_shutting_down"})
        log_event(cfg.logs_dir, "web_ui", "system_shutdown_requested", {})
        return JSONResponse(
            {"ok": True, "shutting_down": True, "mode": "graceful", "message": "Shutting down DocVault..."},
            status_code=202,
        )
    return JSONResponse(
        {
            "ok": True,
            "shutting_down": False,
            "mode": "manual",
            "message": "Automatic shutdown is unavailable in this launch mode — please stop the DocVault process manually.",
        },
        status_code=202,
    )


@app.get("/api/system/hardware")
def api_system_hardware(refresh: int = Query(default=0)) -> dict[str, Any]:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    hw = detect_hardware(force_refresh=bool(refresh))
    return {
        "ok": True,
        "hardware": hw.to_dict(),
        "compute_plan": get_compute_plan(cfg).to_dict(),
        "guard_status": get_resource_guard().status(),
        "calibration": load_cached_calibration(cfg),
        "calibration_running": is_calibration_running(),
        "auto_watch_archive": bool(cfg.auto_watch_archive),
        "fallback_scan_interval_sec": int(cfg.fallback_scan_interval_sec),
    }


@app.post("/api/system/hardware/calibrate")
async def api_system_hardware_calibrate() -> Any:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    guard = get_resource_guard()
    if is_calibration_running() or job_manager.has_active_jobs() or guard.active_ingest_slots > 0:
        return JSONResponse(
            {
                "ok": False,
                "calibration_running": is_calibration_running(),
                "detail": "Calibration cannot start while calibration, background jobs, or ingestions are active.",
            },
            status_code=409,
        )
    cal = await anyio.to_thread.run_sync(lambda: run_hardware_calibration(cfg, force=True))
    if cal.get("ok"):
        guard.reset_controller()
        guard.reset_gpu_circuit()
        get_model_manager().clear_models()
        event_bus.publish_sync("state_changed", {"kind": "hardware_calibrated"})
    return {
        "ok": bool(cal.get("ok")),
        "calibration": cal,
        "compute_plan": get_compute_plan(cfg).to_dict(),
        "guard_status": guard.status(),
        "calibration_running": is_calibration_running(),
    }


@app.post("/api/system/pick-folder")
async def api_system_pick_folder() -> dict[str, Any]:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    return await anyio.to_thread.run_sync(pick_folder_dialog, "Select folder to watch")


@app.patch("/api/system/preferences")
def api_system_preferences(req: SystemPreferencesRequest, request: Request) -> dict[str, Any]:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    if req.language is not None:
        cfg.set_ui_language(req.language)
    if req.auto_open_ui is not None or req.auto_open_ui_cooldown_sec is not None:
        cfg.set_ui_behavior(
            auto_open_ui=req.auto_open_ui,
            cooldown_sec=req.auto_open_ui_cooldown_sec,
        )
    if req.auto_watch_archive is not None or req.fallback_scan_interval_sec is not None:
        cfg.set_watched_settings(
            auto_watch_archive=req.auto_watch_archive,
            fallback_scan_interval_sec=req.fallback_scan_interval_sec,
        )
    if (
        req.updates_auto_check is not None
        or req.updates_check_interval_hours is not None
        or req.updates_auto_apply_lightweight is not None
    ):
        cfg.set_update_settings(
            auto_check=req.updates_auto_check,
            check_interval_hours=req.updates_check_interval_hours,
            auto_apply_lightweight_upgrades=req.updates_auto_apply_lightweight,
        )
    perf_changed = any(
        val is not None
        for val in (
            req.performance_profile,
            req.performance_device,
            req.max_workers,
            req.parse_timeout_sec,
            req.min_free_ram_mb,
            req.gpu_oom_fallback,
        )
    )
    if perf_changed:
        try:
            cfg.set_performance_settings(
                profile=req.performance_profile,
                device=req.performance_device,
                max_workers=req.max_workers,
                parse_timeout_sec=req.parse_timeout_sec,
                min_free_ram_mb=req.min_free_ram_mb,
                gpu_oom_fallback=req.gpu_oom_fallback,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        guard = get_resource_guard()
        guard.reset_controller()
        guard.reset_gpu_circuit()
        get_model_manager().clear_models()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    saved_lang = cfg.ui_language
    loc = _req_locale(request, cfg, None if saved_lang == "auto" else saved_lang)
    plan = get_compute_plan(cfg)
    log_event(
        cfg.logs_dir,
        "web_ui",
        "preferences_updated",
        {
            "language": saved_lang,
            "auto_open_ui": cfg.auto_open_ui,
            "auto_watch_archive": cfg.auto_watch_archive,
            "performance_profile": plan.profile,
            "active_device": plan.active_device,
        },
    )
    event_bus.publish_sync("state_changed", {"kind": "preferences"})
    return {
        "ok": True,
        "ui_language": saved_lang,
        "effective_language": loc,
        "supported_locales": list_supported_locales(),
        "auto_open_ui": cfg.auto_open_ui,
        "auto_open_ui_cooldown_sec": cfg.auto_open_ui_cooldown_sec,
        "auto_watch_archive": cfg.auto_watch_archive,
        "fallback_scan_interval_sec": cfg.fallback_scan_interval_sec,
        "updates_auto_check": bool(cfg.updates_auto_check),
        "updates_check_interval_hours": int(cfg.updates_check_interval_hours),
        "updates_auto_apply_lightweight": bool(cfg.updates_auto_apply_lightweight),
        "compute_plan": plan.to_dict(),
    }


@app.post("/api/system/create-shortcut")
def api_system_create_shortcut(req: CreateShortcutRequest) -> dict[str, Any]:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    _require_unlocked(cfg)
    res = create_desktop_shortcut(cfg, mode=req.mode)
    log_event(
        cfg.logs_dir,
        "web_ui",
        "desktop_shortcut_created",
        {"mode": res.get("mode", ""), "platform": res.get("platform", ""), "ok": bool(res.get("ok"))},
    )
    return res


@app.post("/api/system/reset-vault")
def api_system_reset_vault(req: ResetVaultRequest, request: Request) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    loc = _req_locale(request, cfg)
    if (req.confirm or "").strip().upper() != "RESET DOCVAULT":
        raise HTTPException(status_code=400, detail=i18n_t("reset_invalid_confirm", loc))
    backup_path = ""
    bundle_path = ""
    if req.create_backup_first:
        bundle = create_full_archive_backup(cfg, db, prefix="pre_reset")
        backup_path = str(bundle.get("backup_path") or "")
        bundle_path = str(bundle.get("bundle_path") or "")
    res = db.reset_all_vault_data(cfg, actor="web_ui_user")
    get_model_manager().invalidate_db()
    log_event(cfg.logs_dir, "web_ui", "vault_reset", {"previous_documents": res.get("previous_documents", 0)})
    event_bus.publish_sync("state_changed", {"kind": "vault_reset"})
    return {**res, "backup_path": backup_path, "bundle_path": bundle_path}


@app.get("/api/watched-folders")
def api_list_watched_folders(request: Request) -> list[dict[str, Any]]:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    loc = _req_locale(request, cfg)
    out: list[dict[str, Any]] = []
    for r in cfg.watched_folders:
        resolved, err = validate_watched_folder_path(str(r["path"]), cfg, locale=loc)
        out.append(
            {
                **r,
                "exists": resolved is not None and resolved.is_dir(),
                "error": err or "",
            }
        )
    return out


@app.post("/api/watched-folders")
def api_add_watched_folder(req: WatchedFolderCreateRequest, request: Request) -> dict[str, Any]:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    loc = _req_locale(request, cfg)
    resolved, err = validate_watched_folder_path(req.path, cfg, locale=loc)
    if err or resolved is None:
        raise HTTPException(status_code=400, detail=err or "Invalid folder path")

    target_topic = ""
    if req.target_topic.strip():
        target_topic = cfg.ensure_topic_registered(req.target_topic.strip())

    rules = cfg.watched_folders
    for existing in rules:
        try:
            if Path(existing["path"]).expanduser().resolve() == resolved:
                return {"ok": True, "already_exists": True, "rule": existing}
        except Exception:
            continue

    new_rule = {
        "id": uuid.uuid4().hex[:10],
        "path": str(resolved),
        "target_topic": target_topic,
        "mode": "move" if str(req.mode).lower() == "move" else "copy",
        "recursive": bool(req.recursive),
        "preserve_subfolders": bool(req.preserve_subfolders),
        "enabled": True,
    }
    rules.append(new_rule)
    saved = cfg.save_watched_folders(rules)
    sync_res = sync_watched_folders(cfg, rule_id=new_rule["id"], locale=loc) if req.sync_now else None
    log_event(cfg.logs_dir, "web_ui", "watched_folder_added", {"path": str(resolved), "mode": new_rule["mode"]})
    event_bus.publish_sync("state_changed", {"kind": "watched_folder", "action": "added"})
    return {"ok": True, "rule": new_rule, "rules": saved, "sync": sync_res}


@app.patch("/api/watched-folders/{rule_id}")
def api_update_watched_folder(rule_id: str, req: WatchedFolderUpdateRequest, request: Request) -> dict[str, Any]:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    loc = _req_locale(request, cfg)
    rules = cfg.watched_folders
    target = next((r for r in rules if r["id"] == rule_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail=i18n_t("watched_not_found", loc))
    if req.target_topic is not None:
        target["target_topic"] = cfg.ensure_topic_registered(req.target_topic) if req.target_topic.strip() else ""
    if req.mode is not None:
        target["mode"] = "move" if str(req.mode).lower() == "move" else "copy"
    if req.recursive is not None:
        target["recursive"] = bool(req.recursive)
    if req.preserve_subfolders is not None:
        target["preserve_subfolders"] = bool(req.preserve_subfolders)
    if req.enabled is not None:
        target["enabled"] = bool(req.enabled)
    cfg.save_watched_folders(rules)
    event_bus.publish_sync("state_changed", {"kind": "watched_folder", "action": "updated", "rule_id": rule_id})
    return {"ok": True, "rule": target}


@app.delete("/api/watched-folders/{rule_id}")
def api_delete_watched_folder(rule_id: str, request: Request) -> dict[str, Any]:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    loc = _req_locale(request, cfg)
    rules = cfg.watched_folders
    filtered = [r for r in rules if r["id"] != rule_id]
    if len(filtered) == len(rules):
        raise HTTPException(status_code=404, detail=i18n_t("watched_not_found", loc))
    cfg.save_watched_folders(filtered)
    event_bus.publish_sync("state_changed", {"kind": "watched_folder", "action": "deleted", "rule_id": rule_id})
    return {"ok": True, "deleted": rule_id}


@app.post("/api/watched-folders/sync")
def api_sync_watched_folders(
    request: Request,
    rule_id: str | None = Query(default=None),
    async_mode: int = Query(default=0, alias="async"),
) -> Any:
    cfg = _load_cfg()
    if not cfg.db_path.parent.is_dir():
        cfg.ensure_directories()
    _require_unlocked(cfg)
    attach_ipc_bridge(cfg)
    loc = _req_locale(request, cfg)
    if cfg.encrypt_vault:
        refresh_active_vault_session(cfg)

    def _run_sync(job_id: str | None = None) -> dict[str, Any]:
        if job_id:
            job_manager.update(job_id, phase="syncing", detail="Syncing watched folders")
        res = sync_watched_folders(cfg, rule_id=rule_id or None, locale=loc)
        if job_id:
            job_manager.update(job_id, phase="done", current=1, total=1)
        return res

    if async_mode:
        job_id = job_manager.submit("watched_sync", _run_sync, total=1, label="Watched folders sync")
        return JSONResponse({"ok": True, "queued": True, "job_id": job_id}, status_code=202)

    out = _run_sync()
    event_bus.publish_sync("state_changed", {"kind": "watched_sync", "processed": out.get("processed", 0)})
    return out


@app.post("/api/system/reanalyze")
def api_system_reanalyze(async_mode: int = Query(default=0, alias="async")) -> Any:
    cfg, db, _ = _runtime()

    def _run_reanalyze(job_id: str | None = None) -> dict[str, Any]:
        with db.batch_write():
            if job_id:
                job_manager.update(job_id, phase="tags", current=0, total=2, detail="Rechecking tags")
            tags_res = db.recheck_tags(mark_stale_needs_review=False, actor="web_ui_user")
            if job_id:
                job_manager.update(job_id, phase="relations", current=1, total=2, detail="Rebuilding relations")
            rel_res = db.rebuild_all_semantic_relations(threshold=cfg.semantic_link_threshold, top_k=cfg.semantic_link_top_k)
        schedule_obsidian_export(cfg)
        log_event(cfg.logs_dir, "web_ui", "system_reanalyze", {"tags": tags_res, "relations": rel_res})
        if job_id:
            job_manager.update(job_id, phase="done", current=2, total=2)
        return {"ok": True, "tags": tags_res, "relations": rel_res, "obsidian": {"scheduled": bool(cfg.auto_export_obsidian)}}

    if async_mode:
        job_id = job_manager.submit("reanalyze", _run_reanalyze, total=2, label="System reanalyze")
        return JSONResponse({"ok": True, "queued": True, "job_id": job_id}, status_code=202)

    out = _run_reanalyze()
    event_bus.publish_sync("state_changed", {"kind": "reanalyze"})
    return out


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    return Response(content=DOCVAULT_ICON_SVG, media_type="image/svg+xml")


@app.get("/api/icon.svg", include_in_schema=False)
def api_icon_svg() -> Response:
    return Response(content=DOCVAULT_ICON_SVG, media_type="image/svg+xml")


_FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"


@app.get("/manifest.json", include_in_schema=False)
def web_manifest() -> Response:
    manifest_file = _FRONTEND_DIST / "manifest.json"
    if manifest_file.is_file():
        return FileResponse(
            path=str(manifest_file),
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-cache"},
        )
    return JSONResponse(
        {
            "name": "DocVault",
            "short_name": "DocVault",
            "start_url": "/",
            "display": "standalone",
            "icons": [{"src": "/favicon.ico", "sizes": "any", "type": "image/svg+xml"}],
        },
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


def _convert_heic_to_png_bytes(src_abs: Path) -> bytes | None:
    return convert_heic_to_png_bytes(src_abs)


def _ingest_with_channel(
    file_path: Path,
    cfg: HarnessConfig,
    db: HarnessDB,
    parser: Any,
    embedder: Any,
    *,
    channel: str,
    move_from_inbox: bool = False,
    parent_doc_id: str = "",
    forced_topic: str | None = None,
) -> dict[str, Any]:
    try:
        return ingest_file(
            file_path,
            cfg,
            db,
            parser,
            embedder,
            move_from_inbox=move_from_inbox,
            parent_doc_id=parent_doc_id,
            forced_topic=forced_topic,
            channel=channel,
        )
    except TypeError as exc:
        if "channel" not in str(exc):
            raise
        return ingest_file(
            file_path,
            cfg,
            db,
            parser,
            embedder,
            move_from_inbox=move_from_inbox,
            parent_doc_id=parent_doc_id,
            forced_topic=forced_topic,
        )


def _clear_page_screenshots(cfg: HarnessConfig, db: HarnessDB, doc_id: str) -> None:
    for suffix in (".png", ".png.enc"):
        for f in cfg.parsed_dir.glob(f"{doc_id}_p*{suffix}"):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
    with db._connect() as conn:
        conn.execute("UPDATE pages SET screenshot_path = '' WHERE doc_id = ?", (doc_id,))
        conn.commit()


# ---------------------------------------------------------------------------
# Trash, Structure, Scan Ops, Intake Channels, Dossiers & Lint
# ---------------------------------------------------------------------------


@app.get("/api/trash")
def api_list_trash(limit: int = Query(default=200, ge=1, le=500)) -> dict[str, Any]:
    _, db, _ = _runtime()
    items = db.list_trashed_documents(limit=limit)
    return {"ok": True, "count": len(items), "items": items}


@app.post("/api/trash/restore")
def api_trash_restore(req: TrashRestoreRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    clean_ids = list(dict.fromkeys(str(d).strip() for d in req.doc_ids if str(d).strip()))
    if not clean_ids:
        raise HTTPException(status_code=400, detail="doc_ids is required")
    res = db.restore_documents(clean_ids, actor="web_ui_user")
    _seal(cfg)
    event_bus.publish_sync("state_changed", {"kind": "trash", "action": "restore"})
    log_stage(cfg.logs_dir, "web_ui", "trash_restore", "ok", details={"count": len(clean_ids)})
    return {"ok": True, **res}


@app.post("/api/trash/purge")
def api_trash_purge(req: TrashPurgeRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    res = db.purge_trash_documents(
        doc_ids=req.doc_ids or None,
        purge_all=bool(req.purge_all),
        retention_days=int(req.retention_days),
        cfg=cfg,
        delete_archive_files=bool(req.delete_archive_files),
        delete_original_files=bool(req.delete_original_files),
        actor="web_ui_user",
    )
    _seal(cfg)
    event_bus.publish_sync("state_changed", {"kind": "trash", "action": "purge"})
    log_stage(
        cfg.logs_dir,
        "web_ui",
        "trash_purge",
        "ok",
        details={
            "retention_days": int(req.retention_days),
            "purge_all": bool(req.purge_all),
            "deleted_count": int(res.get("deleted_count") or 0),
        },
    )
    return {"ok": True, **res}


@app.get("/api/documents/{doc_id}/sections")
def api_document_sections(doc_id: str) -> dict[str, Any]:
    _, db, _ = _runtime()
    if not db.document_exists(doc_id):
        raise HTTPException(status_code=404, detail="Document not found")
    items = db.get_document_sections(doc_id)
    return {"ok": True, "doc_id": doc_id, "count": len(items), "sections": items}


@app.get("/api/documents/{doc_id}/exhibits")
def api_document_exhibits(doc_id: str) -> dict[str, Any]:
    _, db, _ = _runtime()
    if not db.document_exists(doc_id):
        raise HTTPException(status_code=404, detail="Document not found")
    items = db.get_document_exhibits(doc_id)
    return {"ok": True, "doc_id": doc_id, "count": len(items), "exhibits": items}


@app.get("/api/documents/{doc_id}/pages/{page_num}/compare-ocr")
def api_compare_ocr(doc_id: str, page_num: int) -> dict[str, Any]:
    _, db, _ = _runtime()
    with db._connect() as conn:
        row = conn.execute(
            """
            SELECT text, native_text, ocr_quality_score, ocr_loop_detected, text_source
            FROM pages
            WHERE doc_id = ? AND page_num = ?
            """,
            (doc_id, int(page_num)),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Page not found")
    return {
        "ok": True,
        "doc_id": doc_id,
        "page_num": int(page_num),
        "native_text": str(row["native_text"] or ""),
        "ocr_text": str(row["text"] or ""),
        "ocr_quality_score": float(row["ocr_quality_score"] if row["ocr_quality_score"] is not None else -1.0),
        "ocr_loop_detected": bool(row["ocr_loop_detected"]),
        "text_source": str(row["text_source"] or "parser"),
    }


@app.post("/api/documents/merge")
def api_documents_merge(req: MergePdfRequest) -> dict[str, Any]:
    cfg_rt, db_rt, _ = _runtime()
    clean_ids = [str(d).strip() for d in req.doc_ids if str(d).strip()]
    if len(clean_ids) < 2:
        raise HTTPException(status_code=400, detail="At least 2 doc_ids are required")
    src_paths: list[Path] = []
    first_topic: str | None = None
    for did in clean_ids:
        passport = db_rt.get_document_passport(did)
        if not passport:
            raise HTTPException(status_code=404, detail=f"Document not found: {did}")
        arch = resolve_safe_user_file(cfg_rt, passport, prefer="archive", allow_fallback=False)
        if arch is None or arch.suffix.lower() != ".pdf":
            raise HTTPException(status_code=400, detail=f"Archive PDF not found: {did}")
        src_paths.append(arch)
        if first_topic is None:
            first_topic = str(passport.get("topic") or "") or None
    cfg, db, parser, embedder = get_shared_pipeline(cfg_rt)
    with tempfile.TemporaryDirectory(prefix="dv_merge_") as td:
        safe_prefix = re.sub(r"[^a-fA-F0-9_-]", "", clean_ids[0][:8]) or "doc"
        merged_path = _safe_child_path(Path(td), f"merged_{safe_prefix}_{len(clean_ids)}docs.pdf", fallback_name="merged.pdf")
        merge_info = merge_pdf_documents(
            src_paths,
            merged_path,
            duplex_interleave=bool(req.duplex_interleave),
            reverse_back=bool(req.reverse_back),
        )
        ing_res = _ingest_with_channel(merged_path, cfg, db, parser, embedder, channel="scan_op", forced_topic=first_topic)
    _seal(cfg)
    event_bus.publish_sync("state_changed", {"kind": "scan_ops", "action": "merge"})
    log_stage(cfg.logs_dir, "web_ui", "scan_ops", "ok", ext=".pdf", details={"action": "merge", "inputs": len(clean_ids)})
    return {"ok": True, "merge": merge_info, "result": ing_res}


@app.post("/api/documents/{doc_id}/rotate")
def api_document_rotate(doc_id: str, req: RotatePdfRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    passport = db.get_document_passport(doc_id)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    arch = resolve_safe_user_file(cfg, passport, prefer="archive", allow_fallback=False)
    if arch is None or arch.suffix.lower() != ".pdf":
        raise HTTPException(status_code=400, detail="Archive PDF file not found")
    int_rots: dict[int, int] = {}
    for k, v in (req.rotations or {}).items():
        try:
            int_rots[int(k)] = int(v)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid rotation entry: {k}={v}") from exc
    with mark_archive_write(arch):
        res = rotate_pdf_pages(arch, int_rots, out_path=arch)
    _clear_page_screenshots(cfg, db, doc_id)
    _seal(cfg)
    event_bus.publish_sync("state_changed", {"kind": "scan_ops", "action": "rotate", "doc_id": doc_id})
    log_stage(cfg.logs_dir, "web_ui", "scan_ops", "ok", doc_id=doc_id, ext=".pdf", details={"action": "rotate"})
    return {"ok": True, "doc_id": doc_id, **res}


@app.post("/api/documents/{doc_id}/split")
def api_document_split(doc_id: str, req: SplitPdfRequest) -> dict[str, Any]:
    cfg_rt, db_rt, _ = _runtime()
    passport = db_rt.get_document_passport(doc_id)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    arch = resolve_safe_user_file(cfg_rt, passport, prefer="archive", allow_fallback=False)
    if arch is None or arch.suffix.lower() != ".pdf":
        raise HTTPException(status_code=400, detail="Archive PDF file not found")
    tuple_ranges: list[tuple[int, int]] | None = None
    if req.ranges:
        try:
            tuple_ranges = [(int(r[0]), int(r[1])) for r in req.ranges if len(r) >= 2]
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="Invalid split ranges") from exc
    cfg, db, parser, embedder = get_shared_pipeline(cfg_rt)
    ingested: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="dv_split_") as td:
        parts = split_pdf_document(arch, Path(td), ranges=tuple_ranges, auto_blank_split=bool(req.auto_blank_split))
        for p_file in parts:
            ingested.append(
                _ingest_with_channel(
                    p_file,
                    cfg,
                    db,
                    parser,
                    embedder,
                    channel="scan_op",
                    parent_doc_id=doc_id,
                    forced_topic=str(passport.get("topic") or "") or None,
                )
            )
    _seal(cfg)
    event_bus.publish_sync("state_changed", {"kind": "scan_ops", "action": "split", "doc_id": doc_id})
    log_stage(cfg.logs_dir, "web_ui", "scan_ops", "ok", doc_id=doc_id, ext=".pdf", details={"action": "split", "parts": len(ingested)})
    return {"ok": True, "source_doc_id": doc_id, "parts_count": len(ingested), "results": ingested}


@app.post("/api/documents/{doc_id}/make-searchable")
def api_document_make_searchable(doc_id: str) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    passport = db.get_document_passport(doc_id)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    arch = resolve_safe_user_file(cfg, passport, prefer="archive", allow_fallback=False)
    if arch is None or arch.suffix.lower() != ".pdf":
        raise HTTPException(status_code=400, detail="Archive PDF file not found")
    page_count = max(1, int(passport.get("page_count") or 1))
    pages_data = db.read_pages(doc_id, 1, page_count)
    with mark_archive_write(arch):
        res = write_searchable_pdf(arch, pages_data, arch)
    with db._connect() as conn:
        conn.execute("UPDATE documents SET searchable_pdf_applied = 1 WHERE doc_id = ?", (doc_id,))
        conn.commit()
    _seal(cfg)
    event_bus.publish_sync("state_changed", {"kind": "scan_ops", "action": "make_searchable", "doc_id": doc_id})
    log_stage(cfg.logs_dir, "web_ui", "scan_ops", "ok", doc_id=doc_id, ext=".pdf", details={"action": "make_searchable"})
    return {"ok": True, "doc_id": doc_id, "searchable_pdf_applied": True, **res}


@app.get("/api/intake-log")
def api_intake_log(
    limit: int = Query(default=50, ge=1, le=500),
    status: str = Query(default=""),
    channel: str = Query(default=""),
) -> dict[str, Any]:
    _, db, _ = _runtime()
    items = db.list_intake_log(limit=limit, status=status, channel=channel)
    return {"ok": True, "total": len(items), "items": items}


@app.post("/api/imap/sync")
def api_imap_sync(req: ImapSyncRequest | None = None) -> dict[str, Any]:
    cfg_rt, _, _ = _runtime()
    cfg, db, parser, embedder = get_shared_pipeline(cfg_rt)
    acct_id = req.account_id if req is not None else ""
    lim = int(req.limit) if req is not None else 25
    res = sync_imap_accounts(cfg, db, parser, embedder, account_id=acct_id, limit=lim)
    if int(res.get("ingested") or 0) > 0:
        _seal(cfg)
        event_bus.publish_sync("state_changed", {"kind": "imap_sync"})
    return res


@app.post("/api/mobile-upload/session")
def api_mobile_upload_create(req: MobileUploadSessionRequest | None = None) -> dict[str, Any]:
    cfg = _load_cfg()
    _require_unlocked(cfg)
    target_topic = req.target_topic if req is not None else ""
    ttl_sec = req.ttl_sec if (req is not None and req.ttl_sec is not None) else cfg.mobile_qr_upload_ttl_sec
    max_files = int(req.max_files) if req is not None else 20
    sess = mobile_upload_manager.create_session(
        target_topic=target_topic,
        ttl_sec=ttl_sec,
        max_files=max_files,
        port=cfg.web_port,
    )
    return {"ok": True, **sess}


@app.get("/api/mobile-upload/session")
def api_mobile_upload_get() -> dict[str, Any]:
    sess = mobile_upload_manager.get_active_session()
    return {"ok": True, "active": sess is not None, "session": sess}


@app.delete("/api/mobile-upload/session")
def api_mobile_upload_revoke(token: str = Query(default="")) -> dict[str, Any]:
    revoked = mobile_upload_manager.revoke_session(token=token)
    return {"ok": True, "revoked": revoked}


@app.get("/mobile-upload/{token}", response_class=HTMLResponse, include_in_schema=False)
def mobile_upload_page(token: str) -> Response:
    sess = mobile_upload_manager.validate_token(token)
    if sess is None:
        raise HTTPException(status_code=403, detail="Invalid or expired mobile upload session")
    return HTMLResponse(content=_render_mobile_upload_html(token, sess).decode("utf-8"))


def _ingest_mobile_bytes(token: str, safe_name: str, raw_bytes: bytes, sess: dict[str, Any]) -> dict[str, Any]:
    _ = token
    cfg_rt = _load_cfg()
    _require_unlocked(cfg_rt)
    cfg, db, parser, embedder = get_shared_pipeline(cfg_rt)
    ext = Path(safe_name).suffix.lower()
    with tempfile.TemporaryDirectory(prefix="dv_mobile_") as td:
        tmp_path = _safe_child_path(Path(td), safe_name, fallback_name="scan.jpg")
        tmp_path.write_bytes(raw_bytes)
        forced_topic = str(sess.get("target_topic") or "").strip() or None
        res = _ingest_with_channel(tmp_path, cfg, db, parser, embedder, channel="mobile", forced_topic=forced_topic)
    r_status = str(res.get("status") or "error")
    doc_id = str(res.get("doc_id") or "")
    _seal(cfg)
    event_bus.publish_sync("state_changed", {"kind": "mobile_upload", "status": r_status})
    log_stage(
        cfg.logs_dir,
        "mobile_upload",
        "upload",
        "ok" if r_status in {"ingested", "stored", "duplicate"} else "error",
        doc_id=doc_id,
        ext=ext,
    )
    return {"ok": True, "status": r_status, "doc_id": doc_id}


mobile_upload_manager.set_upload_callback(_ingest_mobile_bytes)


@app.post("/mobile-upload/{token}", include_in_schema=False)
async def mobile_upload_submit(
    token: str,
    request: Request,
    file: list[UploadFile] = File(...),
) -> Response:
    sess = mobile_upload_manager.validate_token(token)
    if sess is None:
        raise HTTPException(status_code=403, detail="Invalid or expired mobile upload session")
    if not file:
        raise HTTPException(status_code=400, detail="No files uploaded")

    prepared: list[tuple[str, bytes]] = []
    for up in file:
        safe_name = os.path.basename(str(up.filename or "scan.jpg").replace("\\", "/")).strip() or "scan.jpg"
        ext = Path(safe_name).suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            raise HTTPException(status_code=400, detail=f"Unsupported extension: {ext}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await up.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="Uploaded file exceeds 200 MB limit")
            chunks.append(chunk)
        prepared.append((safe_name, b"".join(chunks)))

    results: list[dict[str, Any]] = []
    for safe_name, raw_bytes in prepared:
        if not mobile_upload_manager.consume_upload_slot(token):
            if not results:
                raise HTTPException(status_code=429, detail="Mobile upload session limit reached")
            break
        results.append(_ingest_mobile_bytes(token, safe_name, raw_bytes, sess))

    last_res = results[-1]
    payload_out = (
        {**last_res, "uploaded_count": len(results)}
        if len(results) == 1
        else {**last_res, "uploaded_count": len(results), "results": results}
    )
    accept = str(request.headers.get("accept") or "").lower()
    if "text/html" in accept and "application/json" not in accept:
        updated_sess = mobile_upload_manager.validate_token(token) or sess
        notice_msg = (
            f"Uploaded {len(results)} file(s) to DocVault."
            if len(results) > 1
            else f"Uploaded: {last_res.get('status', 'ok')}"
        )
        return HTMLResponse(
            content=_render_mobile_upload_html(token, updated_sess, notice=notice_msg).decode("utf-8"),
            status_code=200,
        )
    return JSONResponse(content=payload_out, status_code=200)


@app.get("/api/dossiers")
def api_list_dossiers(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
    _, db, _ = _runtime()
    items = _hydrate_dossiers_staleness(db, db.list_dossiers(limit=limit))
    return {"ok": True, "count": len(items), "dossiers": items}


@app.post("/api/dossiers/compile")
def api_compile_dossier(req: DossierCompileRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    ek = str(req.entity_key or "").strip()
    if not ek and not req.doc_ids:
        raise HTTPException(status_code=400, detail="entity_key or doc_ids is required")
    compiled = compile_dossier_context(db, cfg, entity_key=ek, doc_ids=req.doc_ids, title=req.title)
    if req.save and ek:
        saved = db.upsert_dossier(
            entity_key=ek,
            title=req.title.strip() or str(compiled["title"]),
            content=str(compiled["markdown"]),
            topic=req.topic or "Досье",
            source_doc_ids=list(compiled["source_doc_ids"]),
            source_hash=str(compiled["source_hash"]),
            created_by="web_ui_user",
        )
        _seal(cfg)
        event_bus.publish_sync("state_changed", {"kind": "dossier", "action": "save"})
        return {"ok": True, **compiled, "dossier": saved}
    return {"ok": True, **compiled}


@app.get("/api/archive/lint")
def api_archive_lint(
    checks: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=500),
) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    check_list = [c.strip() for c in checks.split(",") if c.strip()] if checks.strip() else None
    return run_lint_archive(db, cfg, checks=check_list, limit=limit)


from .modules.router import create_modules_router

app.include_router(
    create_modules_router(
        load_cfg=lambda: _load_cfg(),
        get_runtime=lambda: _runtime(),
        require_unlocked=lambda c: _require_unlocked(c),
        seal_fn=lambda c: _seal(c),
    )
)

if _HTTP_MCP_APP is not None:
    app.mount("/mcp", _HTTP_MCP_APP)

if (_FRONTEND_DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=str(_FRONTEND_DIST / "assets")), name="assets")


def _render_index_html() -> HTMLResponse:
    meta_tag = f'<meta name="dv-session-token" content="{html.escape(SESSION_TOKEN, quote=True)}" />'
    idx = _FRONTEND_DIST / "index.html"
    if idx.is_file():
        raw_html = idx.read_text(encoding="utf-8")
        if "</head>" in raw_html:
            raw_html = raw_html.replace("</head>", f"  {meta_tag}\n  </head>", 1)
        else:
            raw_html = f"{meta_tag}\n{raw_html}"
        return HTMLResponse(content=raw_html)
    return HTMLResponse(
        f"<!doctype html><html><head><meta charset=utf-8>{meta_tag}<title>DocVault</title></head>"
        '<body style="font-family:sans-serif;padding:24px"><h1>DocVault</h1>'
        "<p>Frontend not built yet. Run: <code>cd frontend && npm install && npm run build</code></p></body></html>"
    )


@app.get("/", response_class=HTMLResponse)
def index() -> Response:
    return _render_index_html()


@app.get("/index.html", response_class=HTMLResponse, include_in_schema=False)
def index_html() -> Response:
    return _render_index_html()


def main() -> None:
    from .launcher import main as launcher_main

    launcher_main()


if __name__ == "__main__":
    main()
