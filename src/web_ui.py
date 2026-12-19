"""FastAPI Web UI backend with loopback+CSRF guard, encrypted core handling, native OS actions, and nested folders."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote, urlparse

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import HarnessConfig, check_sensitive_system_path, normalize_folder_path, resolve_path, to_portable_relpath
from .desktop_integration import DOCVAULT_ICON_SVG, create_desktop_shortcut, get_desktop_shortcut_status, ui_base_url
from .i18n import list_supported_locales, resolve_locale, topic_display_name
from .i18n import t as i18n_t
from .crypto_vault import (
    VaultKeyError,
    clear_session_master_key,
    close_vault_sessions,
    ensure_or_init_master_key,
    read_protected_bytes,
    read_protected_text,
    refresh_active_vault_session,
    resolve_master_key_with_source,
    resolve_runtime_db_path,
    seal_active_vault_session,
    set_session_master_key,
    write_protected_bytes,
    write_protected_text,
)
from .db import HarnessDB
from .embedder import LocalEmbedder
from .ingest import (
    build_canonical_filename,
    count_pending_inbox_files,
    ingest_file,
    ingest_pending_inbox,
    list_quarantine_files,
    move_to_topic_folder,
    retry_quarantine_file,
    sync_watched_folders,
    validate_watched_folder_path,
)
from .logging_utils import log_event, read_recent_logs
from .obsidian_export import export_obsidian_vault as run_export_obsidian_vault
from .os_actions import open_file_natively, reveal_file_in_os, resolve_safe_user_file
from .parser import SUPPORTED_EXTENSIONS, extract_entities, extract_markdown_tables, render_pdf_page_png
from .runtime import get_shared_pipeline
from .vault_ipc import clear_key_in_coordinator, push_key_to_coordinator

app = FastAPI(title="DocVault — Portable Document Harness")

_EMBEDDER_CACHE: dict[tuple[str, str, int], LocalEmbedder] = {}
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}
_BROWSER_PREVIEW_EXTS = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".txt", ".md", ".csv", ".json"}


def _extract_host_only(header_val: str) -> str:
    raw = (header_val or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        return raw.split("]", 1)[0].lstrip("[")
    return raw.split(":", 1)[0]


def _extract_origin_host(url_val: str) -> str:
    raw = (url_val or "").strip()
    if not raw or raw == "null":
        return "null"
    parsed = urlparse(raw)
    return (parsed.hostname or "").lower()


@app.middleware("http")
async def _loopback_and_csrf_middleware(request: Request, call_next: Any) -> Response:
    host_only = _extract_host_only(request.headers.get("host", ""))
    if host_only and host_only not in _LOOPBACK_HOSTS:
        return JSONResponse(status_code=403, content={"detail": f"Forbidden Host header: {host_only}"})
    if request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        referer = request.headers.get("referer")
        for hdr in (origin, referer):
            if hdr:
                h = _extract_origin_host(hdr)
                if h not in _LOOPBACK_HOSTS:
                    return JSONResponse(
                        status_code=403,
                        content={"detail": f"CSRF protection: untrusted origin '{h}'"},
                    )
                break
    return await call_next(request)


@app.exception_handler(VaultKeyError)
async def _vault_locked_handler(_request: Request, exc: VaultKeyError) -> JSONResponse:
    return JSONResponse(status_code=423, content={"detail": str(exc), "vault_locked": True})


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class VaultUnlockRequest(BaseModel):
    passphrase: str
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
    lock_edited_fields: bool = True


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


class SystemPreferencesRequest(BaseModel):
    language: str | None = None
    auto_open_ui: bool | None = None
    auto_open_ui_cooldown_sec: int | None = None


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
    sync_now: bool = True


class WatchedFolderUpdateRequest(BaseModel):
    target_topic: str | None = None
    mode: str | None = None
    recursive: bool | None = None
    enabled: bool | None = None


# ---------------------------------------------------------------------------
# Runtime Helpers
# ---------------------------------------------------------------------------


def _get_embedder(cfg: HarnessConfig) -> LocalEmbedder:
    key = (cfg.embedding_model_name, str(cfg.embedder_cache_dir), id(LocalEmbedder))
    emb = _EMBEDDER_CACHE.get(key)
    if emb is None:
        emb = LocalEmbedder(cfg.embedding_model_name, cfg.embedder_cache_dir, ttl_seconds=cfg.model_idle_ttl_sec)
        _EMBEDDER_CACHE[key] = emb
    return emb


def _runtime() -> tuple[HarnessConfig, HarnessDB, LocalEmbedder]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    if cfg.encrypt_vault:
        refresh_active_vault_session(cfg)
    db = HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions)
    embedder = _get_embedder(cfg)
    return cfg, db, embedder


def _seal(cfg: HarnessConfig) -> None:
    if cfg.encrypt_vault:
        seal_active_vault_session(cfg)


def _req_locale(request: Request | None = None, cfg: HarnessConfig | None = None, lang: str | None = None) -> str:
    q_lang = lang or (request.query_params.get("lang") if request is not None else None)
    acc = request.headers.get("accept-language") if request is not None else None
    return resolve_locale(preferred=q_lang, accept_language=acc, cfg=cfg)


def _read_doc_markdown_text(cfg: HarnessConfig, db: HarnessDB, passport: dict[str, Any]) -> str:
    md_rel = str(passport.get("md_path") or "")
    abs_md = resolve_path(md_rel, cfg.root_dir) if md_rel else (cfg.parsed_dir / f"{passport['doc_id']}.md")
    passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
    try:
        return read_protected_text(abs_md, encrypt=cfg.encrypt_vault, passphrase=passphrase)
    except FileNotFoundError:
        pass
    pages = db.read_pages(passport["doc_id"], start_page=1, end_page=max(1, int(passport.get("page_count") or 100)))
    return "\n\n".join(f"<!-- Page {p['page_num']} -->\n{p['text']}" for p in pages)


# ---------------------------------------------------------------------------
# Vault Lock / Unlock & System Status
# ---------------------------------------------------------------------------


@app.get("/api/vault/status")
def api_vault_status() -> dict[str, Any]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    key, src, locked = ensure_or_init_master_key(cfg)
    enc_db = cfg.db_path.with_name(cfg.db_path.name + ".enc")
    return {
        "encrypt_vault": bool(cfg.encrypt_vault),
        "vault_locked": bool(locked),
        "key_source": src,
        "has_key_in_memory": bool(key),
        "enc_db_exists": enc_db.is_file(),
    }


@app.post("/api/vault/unlock")
def api_vault_unlock(req: VaultUnlockRequest, request: Request) -> dict[str, Any]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    loc = _req_locale(request, cfg)
    phrase = (req.passphrase or "").strip()
    if not phrase:
        raise HTTPException(status_code=400, detail=i18n_t("vault_key_empty", loc))
    set_session_master_key(cfg, phrase, persist_keyring=bool(req.remember_keyring))
    try:
        rt_db = resolve_runtime_db_path(cfg)
        db = HarnessDB(rt_db, embedding_dim=cfg.embedding_dimensions)
        push_key_to_coordinator(cfg, phrase)
        stats = db.get_stats()
    except Exception as exc:
        clear_session_master_key(cfg)
        raise HTTPException(status_code=403, detail=i18n_t("vault_invalid_key", loc, error=str(exc))) from exc
    return {"ok": True, "vault_locked": False, "documents": stats.get("documents", 0)}


@app.post("/api/vault/lock")
def api_vault_lock(request: Request) -> dict[str, Any]:
    cfg = HarnessConfig.load()
    loc = _req_locale(request, cfg)
    if not cfg.encrypt_vault:
        return {"ok": False, "error": i18n_t("vault_encryption_disabled", loc)}
    try:
        seal_active_vault_session(cfg, force=False)
    except Exception:
        pass
    close_vault_sessions(seal=False)
    clear_session_master_key(cfg)
    clear_key_in_coordinator(cfg)
    return {"ok": True, "vault_locked": True}


@app.get("/api/status")
def api_status(request: Request, lang: str | None = Query(default=None)) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    loc = _req_locale(request, cfg, lang)
    _, key_src = resolve_master_key_with_source(cfg)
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
        "inbox_dirs": [str(p) for p in cfg.all_inbox_dirs],
        "originals_dir": str(cfg.originals_dir),
        "archive_dir": str(cfg.archive_dir),
        "pending_inbox_files": count_pending_inbox_files(cfg),
        "watched_folders_count": len([w for w in cfg.watched_folders if w.get("enabled", True)]),
        "auto_sort_by_keywords": cfg.auto_sort_by_keywords,
        "obsidian_export_dir": str(cfg.obsidian_export_dir),
        "encrypt_vault": bool(cfg.encrypt_vault),
        "vault_locked": False,
        "key_source": key_src,
        "reranker_enabled": cfg.reranker_enabled,
        "ui_url": ui_base_url(cfg),
        "auto_open_ui": bool(cfg.auto_open_ui),
        "auto_open_ui_cooldown_sec": int(cfg.auto_open_ui_cooldown_sec),
        "desktop_shortcut": get_desktop_shortcut_status(cfg),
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


@app.post("/api/backups/restore")
def api_restore_backup(req: RestoreBackupRequest, request: Request) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    loc = _req_locale(request, cfg)
    passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
    res = db.restore_backup(cfg.backups_dir / Path(req.backup_name).name, cfg=cfg, passphrase=passphrase)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", i18n_t("backup_restore_failed", loc)))
    log_event(cfg.logs_dir, "web_ui", "backup_restored", {"backup": Path(req.backup_name).name})
    return res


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

    with db._connect() as conn:
        name_rows = conn.execute("SELECT doc_id, filename, original_filename, topic FROM documents").fetchall()
    by_name: dict[str, dict[str, Any]] = {}
    for r in name_rows:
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
) -> dict[str, Any]:
    _ = privacy_level
    cfg_rt = HarnessConfig.load()
    cfg_rt.ensure_directories()
    loc = _req_locale(request, cfg_rt)
    if cfg_rt.encrypt_vault:
        refresh_active_vault_session(cfg_rt)

    cfg, db, parser, embedder = get_shared_pipeline(cfg_rt)
    safe_name = Path(file.filename or "upload.pdf").name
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
    staging_dir = cfg.inbox_dir / ".uploading"
    staging_dir.mkdir(parents=True, exist_ok=True)
    staged_file = staging_dir / f"{uuid.uuid4().hex[:10]}_{safe_name}"

    forced_topic: str | None = topic.strip() or None
    if relative_path and "/" in relative_path.replace("\\", "/"):
        rel_dir = str(Path(relative_path.replace("\\", "/")).parent).strip(".")
        if rel_dir:
            base = (topic or "").strip()
            combined = f"{base}/{rel_dir}" if base else rel_dir
            norm_t, _, _ = normalize_folder_path(combined, default_topic=cfg.default_topic, max_depth=cfg.max_folder_depth)
            forced_topic = norm_t

    try:
        with staged_file.open("wb") as out:
            shutil.copyfileobj(file.file, out)
        # Preserve original user filename via temporary rename into clean subfolder or direct move
        clean_staging = staging_dir / uuid.uuid4().hex[:8]
        clean_staging.mkdir(parents=True, exist_ok=True)
        clean_src = clean_staging / safe_name
        staged_file.replace(clean_src)
        try:
            res = ingest_file(
                clean_src,
                cfg,
                db,
                parser,
                embedder,
                move_from_inbox=True,
                forced_topic=forced_topic,
            )
        finally:
            shutil.rmtree(clean_staging, ignore_errors=True)
    finally:
        staged_file.unlink(missing_ok=True)

    log_event(
        cfg.logs_dir,
        "web_ui",
        "upload",
        {"filename": safe_name, "status": res.get("status"), "topic": res.get("topic", "")},
    )
    return res


@app.post("/api/inbox/scan")
def api_scan_inbox() -> dict[str, Any]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    if cfg.encrypt_vault:
        refresh_active_vault_session(cfg)
    results = ingest_pending_inbox(cfg)
    log_event(cfg.logs_dir, "web_ui", "inbox_scan", {"processed": len(results)})
    return {"ok": True, "processed": len(results), "results": results}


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
    _seal(cfg)
    return res


@app.patch("/api/folders")
def api_rename_folder(req: FolderRenameRequest, request: Request) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    loc = _req_locale(request, cfg)
    res = db.rename_folder(req.old_path, req.new_path, cfg=cfg, actor="web_ui_user")
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", i18n_t("folder_rename_failed", loc)))
    _seal(cfg)
    return res


@app.delete("/api/folders")
def api_delete_folder(request: Request, path: str = Query(...), move_docs_to: str = Query(default="")) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    loc = _req_locale(request, cfg)
    res = db.delete_folder(path, cfg=cfg, move_docs_to=move_docs_to or None, actor="web_ui_user")
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", i18n_t("folder_delete_failed", loc)))
    _seal(cfg)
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
    paginated: int = Query(default=0),
    privacy: str | None = Query(default=None),  # Deprecated no-op
) -> Any:
    _ = privacy
    _, db, _ = _runtime()
    total = db.count_documents(
        topic=topic or None,
        include_subfolders=include_subfolders,
        analysis_status=analysis_status or None,
        needs_review_only=needs_review_only,
        query=q or None,
    )
    items = db.list_documents(
        topic=topic or None,
        include_subfolders=include_subfolders,
        analysis_status=analysis_status or None,
        needs_review_only=needs_review_only,
        query=q or None,
        limit=max(1, min(1000, int(limit))),
        offset=max(0, int(offset)),
    )
    response.headers["X-Total-Count"] = str(total)
    if paginated:
        return {"items": items, "total": total, "limit": limit, "offset": offset}
    return items


@app.get("/api/documents/{doc_id}")
def api_document_detail(doc_id: str) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    passport = db.get_document_passport(doc_id, include_proposed=True)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    passport["relations"] = db.get_related_documents(doc_id, include_proposed=True)
    passport["memories"] = db.memory_search("", doc_id=doc_id, limit=50)
    passport["events"] = db.list_events(doc_id=doc_id, include_past=True, limit=50)
    passport["tables"] = db.get_tables(doc_id)
    max_p = max(5, int(passport.get("page_count") or 10))
    pages = db.read_pages(doc_id, 1, max_p)
    for p in pages:
        if p.get("screenshot_path"):
            p["screenshot_url"] = f"/api/documents/{doc_id}/pages/{p['page_num']}/screenshot"
    passport["pages_preview"] = pages[:5]
    passport["pages"] = pages
    passport["full_markdown"] = _read_doc_markdown_text(cfg, db, passport)
    probe = Path(str(passport.get("archive_path") or passport.get("filename") or "")).suffix.lower()
    passport["can_preview_in_browser"] = probe in _BROWSER_PREVIEW_EXTS
    total_chars = sum(len(str(p.get("text") or "")) for p in pages)
    total_words = sum(len(str(p.get("text") or "").split()) for p in pages)
    arch_resolved = resolve_safe_user_file(cfg, passport, prefer="archive")
    orig_resolved = resolve_safe_user_file(cfg, passport, prefer="original")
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
        open_file_natively(target)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=i18n_t("open_native_failed", loc, error=str(exc))) from exc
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
        reveal_file_in_os(target)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=i18n_t("reveal_failed", loc, error=str(exc))) from exc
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
    disp = "inline" if inline else "attachment"
    return FileResponse(path=str(abs_path), filename=dl_name, content_disposition_type=disp)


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
    docs = db.list_documents(topic=req.topic.strip() or None, include_subfolders=True, limit=1000)
    if req.doc_ids:
        wanted = set(req.doc_ids)
        docs = [d for d in docs if d["doc_id"] in wanted]
    if not docs:
        raise HTTPException(status_code=404, detail="Нет документов для архива")

    with tempfile.NamedTemporaryFile(prefix="dv_zip_", suffix=".zip", delete=False) as tf:
        tmp_zip = Path(tf.name)

    used_names: set[str] = set()
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for d in docs:
                did = d["doc_id"]
                passport = db.get_document_passport(did)
                if not passport:
                    continue
                src_abs = resolve_safe_user_file(cfg, passport, prefer="archive")
                topic_dir = str(passport.get("topic") or "Разное").strip("/")
                if src_abs is not None:
                    arc_name = f"{topic_dir}/{src_abs.name}"
                    if arc_name in used_names:
                        arc_name = f"{topic_dir}/{did[:8]}_{src_abs.name}"
                    used_names.add(arc_name)
                    zf.write(src_abs, arcname=arc_name)
                if req.include_markdown:
                    md_txt = _read_doc_markdown_text(cfg, db, passport)
                    md_arc = f"{topic_dir}/markdown/{Path(passport['filename']).stem}_{did[:6]}.md"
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
            cur_arch = resolve_path(passport["archive_path"], cfg.root_dir)
            if cur_arch.exists():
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
    if req.lock_edited_fields:
        if req.topic is not None:
            locked.append("topic")
        if req.summary is not None:
            locked.append("summary")
        if req.doc_date is not None:
            locked.append("doc_date")

    ok = db.update_document_analysis(
        doc_id=doc_id,
        topic=target_topic if req.topic is not None else None,
        summary=req.summary,
        doc_date=req.doc_date,
        actor="web_ui_user",
        new_archive_path=new_rel_archive,
        new_filename=new_filename,
        locked_fields=locked or None,
    )
    if ok and cfg.auto_export_obsidian and not defer_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    if not defer_seal:
        _seal(cfg)
    return {"ok": ok, "doc_id": doc_id, "topic": target_topic, "archive_path": new_rel_archive or passport["archive_path"]}


@app.post("/api/documents/bulk-action")
def api_documents_bulk_action(req: BulkDocActionRequest, request: Request) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    loc = _req_locale(request, cfg)
    clean_ids = list(dict.fromkeys(str(d).strip() for d in req.doc_ids if str(d).strip()))
    if not clean_ids:
        raise HTTPException(status_code=400, detail=i18n_t("bulk_empty_ids", loc))

    action = (req.action or "").strip().lower()
    if action == "delete":
        res = db.delete_documents(
            clean_ids,
            cfg=cfg,
            delete_archive_files=bool(req.delete_archive_files),
            delete_original_files=bool(req.delete_original_files),
            actor="web_ui_user",
        )
        if res.get("deleted_count", 0) > 0 and cfg.auto_export_obsidian:
            try:
                run_export_obsidian_vault(cfg, db, export_plain=False)
            except Exception:
                pass
        _seal(cfg)
        log_event(cfg.logs_dir, "web_ui", "bulk_delete", {"count": res.get("deleted_count", 0)})
        return {"ok": True, "action": "delete", **res}

    if action == "move":
        if not req.topic.strip():
            raise HTTPException(status_code=400, detail=i18n_t("bulk_topic_required", loc))
        moved = 0
        target_topic = cfg.ensure_topic_registered(req.topic.strip())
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
        if moved > 0 and cfg.auto_export_obsidian:
            try:
                run_export_obsidian_vault(cfg, db, export_plain=False)
            except Exception:
                pass
        _seal(cfg)
        log_event(cfg.logs_dir, "web_ui", "bulk_move", {"count": moved, "topic": target_topic})
        return {"ok": True, "action": "move", "updated_count": moved, "topic": target_topic}

    if action == "recheck":
        updated = 0
        reason = (req.reason or "Bulk recheck requested from Web UI").strip()
        for did in clean_ids:
            r = db.request_recheck(doc_id=did, reason=reason, actor="web_ui_user")
            updated += int(r.get("flagged_count") or r.get("updated") or 0)
        _seal(cfg)
        log_event(cfg.logs_dir, "web_ui", "bulk_recheck", {"count": updated})
        return {"ok": True, "action": "recheck", "updated_count": updated}

    if action == "mark_verified":
        updated = 0
        for did in clean_ids:
            if db.update_document_analysis(
                doc_id=did,
                quality_tier="high:manual_verified",
                quality_warning="",
                analysis_status="verified_agent",
                actor="web_ui_user",
            ):
                updated += 1
        _seal(cfg)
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


@app.post("/api/documents/{doc_id}/recheck")
def api_request_doc_recheck(doc_id: str, req: RecheckDocRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    res = db.request_recheck(doc_id=doc_id, reason=req.reason, actor="web_ui_user")
    _seal(cfg)
    return res


@app.get("/api/documents/{doc_id}/markdown")
def api_document_markdown(doc_id: str) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    passport = db.get_document_passport(doc_id)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    md_rel = str(passport.get("md_path") or "")
    abs_md = resolve_path(md_rel, cfg.root_dir) if md_rel else (cfg.parsed_dir / f"{doc_id}.md")
    full_md = _read_doc_markdown_text(cfg, db, passport)
    pages = db.read_pages(doc_id, 1, max(1, int(passport.get("page_count") or 100)))
    for p in pages:
        if p.get("screenshot_path"):
            p["screenshot_url"] = f"/api/documents/{doc_id}/pages/{p['page_num']}/screenshot"
    return {
        "doc_id": doc_id,
        "filename": passport["filename"],
        "md_path": md_rel,
        "abs_md_path": str(abs_md),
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
        abs_md = resolve_path(md_rel, cfg.root_dir) if md_rel else (cfg.parsed_dir / f"{doc_id}.md")
        passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
        write_protected_text(abs_md, res["full_markdown"], encrypt=cfg.encrypt_vault, passphrase=passphrase)
        _seal(cfg)
    return res


def _serve_protected_png(cfg: HarnessConfig, abs_path: Path) -> Response:
    root_resolved = cfg.root_dir.resolve()
    enc_path = abs_path.with_name(abs_path.name + ".enc")
    if abs_path.is_relative_to(root_resolved) and abs_path.is_file():
        return FileResponse(path=str(abs_path), media_type="image/png")
    if enc_path.is_relative_to(root_resolved) and enc_path.is_file():
        passphrase = cfg.resolve_master_key()
        data = read_protected_bytes(abs_path, encrypt=True, passphrase=passphrase, kind="parsed_png")
        return Response(content=data, media_type="image/png")
    raise HTTPException(status_code=404, detail="Screenshot file missing")


@app.get("/api/documents/{doc_id}/pages/{page_num}/screenshot")
def api_page_screenshot(doc_id: str, page_num: int) -> Response:
    cfg, db, _ = _runtime()
    rel = db.get_page_screenshot(doc_id, page_num)
    if not rel:
        raise HTTPException(status_code=404, detail="Screenshot not found")
    abs_path = resolve_path(rel, cfg.root_dir).resolve()
    return _serve_protected_png(cfg, abs_path)


@app.get("/api/documents/{doc_id}/pages/{page_num}/render")
def api_page_render(doc_id: str, page_num: int) -> Response:
    cfg, db, _ = _runtime()
    passport = db.get_document_passport(doc_id)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    rel = db.get_page_screenshot(doc_id, page_num)
    if rel:
        existing_abs = resolve_path(rel, cfg.root_dir).resolve()
        try:
            return _serve_protected_png(cfg, existing_abs)
        except HTTPException:
            pass

    src_abs = resolve_safe_user_file(cfg, passport, prefer="archive")
    if src_abs is None:
        raise HTTPException(status_code=404, detail="Source document file not found")

    ext = src_abs.suffix.lower()
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}:
        media = "image/png" if ext == ".png" else ("image/jpeg" if ext in {".jpg", ".jpeg"} else "application/octet-stream")
        return FileResponse(path=str(src_abs), media_type=media)
    if ext != ".pdf":
        raise HTTPException(status_code=400, detail=f"Page render is only supported for PDF/images, got {ext}")

    shot_path = cfg.parsed_dir / f"{doc_id}_p{int(page_num)}.png"
    with tempfile.NamedTemporaryFile(prefix="dv_render_", suffix=".png", delete=False) as tf:
        tmp_png = Path(tf.name)
    try:
        if not render_pdf_page_png(src_abs, int(page_num), tmp_png):
            raise HTTPException(status_code=404, detail=f"Failed to render page {page_num}")
        png_bytes = tmp_png.read_bytes()
    finally:
        tmp_png.unlink(missing_ok=True)

    passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
    write_protected_bytes(shot_path, png_bytes, encrypt=cfg.encrypt_vault, passphrase=passphrase, kind="parsed_png")
    rel_shot = to_portable_relpath(shot_path, cfg.root_dir)
    with db._connect() as conn:
        conn.execute("UPDATE pages SET screenshot_path = ? WHERE doc_id = ? AND page_num = ?", (rel_shot, doc_id, int(page_num)))
        conn.commit()
    _seal(cfg)
    return Response(content=png_bytes, media_type="image/png")


@app.get("/api/documents/{doc_id}/tables/{table_idx}/csv", response_class=PlainTextResponse)
def api_table_csv(doc_id: str, table_idx: int, page_num: int | None = Query(default=None)) -> PlainTextResponse:
    _, db, _ = _runtime()
    for tbl in db.get_tables(doc_id):
        if int(tbl["table_idx"]) == table_idx and (page_num is None or int(tbl["page_num"]) == page_num):
            return PlainTextResponse(content="\ufeff" + tbl["csv_text"], media_type="text/csv; charset=utf-8")
    raise HTTPException(status_code=404, detail="Table not found")


# ---------------------------------------------------------------------------
# Dynamic Tags, Quarantine & Registry Export
# ---------------------------------------------------------------------------


@app.get("/api/tag-definitions")
def api_list_tag_definitions() -> list[dict[str, Any]]:
    _, db, _ = _runtime()
    return db.list_tag_definitions()


@app.post("/api/tag-definitions/preview")
def api_preview_tag_definition(req: TagPreviewRequest) -> dict[str, Any]:
    _, db, _ = _runtime()
    try:
        return db.preview_tag_rule(example=req.example, regex_pattern=req.regex_pattern, table_column_hints=req.table_column_hints)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tag-definitions")
def api_define_tag(req: TagDefinitionRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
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
    _seal(cfg)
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
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    _seal(cfg)
    return res


@app.post("/api/documents/{doc_id}/tags/verify-all")
def api_verify_all_doc_tags(doc_id: str) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    res = db.verify_all_document_tags(doc_id, actor="web_ui_user")
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Document not found"))
    _seal(cfg)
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
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    _seal(cfg)
    return res


@app.post("/api/tags/recheck")
def api_recheck_tags(req: RecheckTagsRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    res = db.recheck_tags(doc_id=req.doc_id, mark_stale_needs_review=req.mark_stale_needs_review, actor="web_ui_user")
    _seal(cfg)
    return res


@app.get("/api/quarantine")
def api_quarantine_list() -> list[dict[str, Any]]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    return list_quarantine_files(cfg)


@app.post("/api/quarantine/retry")
def api_quarantine_retry(req: QuarantineRetryRequest) -> dict[str, Any]:
    cfg_rt = HarnessConfig.load()
    cfg_rt.ensure_directories()
    if cfg_rt.encrypt_vault:
        refresh_active_vault_session(cfg_rt)
    cfg, db, parser, embedder = get_shared_pipeline(cfg_rt)
    res = retry_quarantine_file(req.filename, cfg, db, parser, embedder, password=req.password)
    _seal(cfg)
    return res


@app.get("/api/export/registry.csv", response_class=PlainTextResponse)
def api_export_registry_csv(topic: str | None = Query(default=None)) -> PlainTextResponse:
    _, db, _ = _runtime()
    rows = db.build_registry_rows(topic=topic or None, include_subfolders=True)
    buf = io.StringIO()
    cols = ["doc_id", "filename", "topic", "quality_tier", "analysis_status", "page_count", "table_count", "dates", "doc_numbers", "counterparties", "inns", "phones", "amounts", "skus", "other_tags", "summary", "archive_path"]
    writer = csv.DictWriter(buf, fieldnames=cols)
    writer.writeheader()
    writer.writerows(rows)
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
    for r in rows:
        ws.append([
            r["filename"], r["topic"], r["analysis_status"], r["quality_tier"],
            r["page_count"], r["table_count"], r["dates"], r["doc_numbers"],
            r["counterparties"], r["inns"], r["phones"], r["amounts"],
            r["skus"], r["other_tags"], r["summary"], r["archive_path"], r["doc_id"],
        ])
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
    cfg = HarnessConfig.load()
    loc = _req_locale(request, cfg, lang)
    import setup as harness_setup

    out_dir = cfg.mcp_configs_dir
    paths = harness_setup.client_mcp_paths()
    registered_clients: dict[str, bool] = {
        client_name: harness_setup.is_mcp_registered_in_file(target_file)
        for client_name, target_file in paths.items()
    }

    base_entry = harness_setup._build_mcp_server_entry(cfg, include_cwd=False)
    cwd_entry = harness_setup._build_mcp_server_entry(cfg, include_cwd=True)
    return {
        "root_dir": str(cfg.root_dir),
        "inbox_dir": str(cfg.inbox_dir),
        "parsed_dir": str(cfg.parsed_dir),
        "mcp_configs_dir": str(out_dir),
        "project_mcp_files": [
            str(cfg.root_dir / ".mcp.json"),
            str(cfg.root_dir / ".cursor" / "mcp.json"),
            str(cfg.root_dir / ".vscode" / "mcp.json"),
        ],
        "encrypt_vault": bool(cfg.encrypt_vault),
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
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    import setup as harness_setup

    out_dir = harness_setup.generate_mcp_configs(cfg)
    return {"ok": True, "mcp_configs_dir": str(out_dir)}


@app.post("/api/connect-register")
def api_connect_register(req: ConnectRegisterRequest) -> dict[str, Any]:
    import setup as harness_setup

    paths = harness_setup.client_mcp_paths()
    if req.client not in paths:
        raise HTTPException(status_code=400, detail=f"Unsupported MCP client: {req.client}")
    allowed_target = paths[req.client].resolve()
    if req.target_file and Path(req.target_file).resolve() != allowed_target:
        raise HTTPException(status_code=403, detail="Target MCP path is not in the client allowlist")
    cfg = HarnessConfig.load()
    harness_setup.generate_mcp_configs(cfg)
    entry = harness_setup._build_mcp_server_entry(cfg, include_cwd=(req.client in {"cursor", "windsurf", "codex"}))
    written = harness_setup.register_mcp_in_file(allowed_target, entry)
    return {"ok": True, "client": req.client, "written_path": str(written)}


@app.post("/api/connect-unregister")
def api_connect_unregister(req: ConnectRegisterRequest) -> dict[str, Any]:
    import setup as harness_setup

    paths = harness_setup.client_mcp_paths()
    if req.client not in paths:
        raise HTTPException(status_code=400, detail=f"Unsupported MCP client: {req.client}")
    allowed_target = paths[req.client].resolve()
    if req.target_file and Path(req.target_file).resolve() != allowed_target:
        raise HTTPException(status_code=403, detail="Target MCP path is not in the client allowlist")
    removed = harness_setup.unregister_mcp_in_file(allowed_target)
    return {"ok": True, "client": req.client, "target_path": str(allowed_target), "removed": removed}


# ---------------------------------------------------------------------------
# Maintenance, Graph, Events, Memory, Todos, Notebooks, Updates
# ---------------------------------------------------------------------------


@app.post("/api/maintenance/prune-screenshots")
def api_prune_screenshots() -> dict[str, Any]:
    cfg, db, _ = _runtime()
    res = db.prune_non_vlm_screenshots(cfg.root_dir, parsed_dir=cfg.parsed_dir)
    _seal(cfg)
    log_event(cfg.logs_dir, "web_ui", "screenshots_pruned", res)
    return res


@app.post("/api/system/reconcile")
def api_system_reconcile() -> dict[str, Any]:
    cfg, db, _ = _runtime()
    res = db.reconcile_archive(cfg)
    _seal(cfg)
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
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    _seal(cfg)
    return {"ok": True, "memory_id": mem_id}


@app.post("/api/memory/{memory_id}")
def api_update_memory(memory_id: int, req: MemoryUpdateRequest) -> dict[str, Any]:
    cfg, db, embedder = _runtime()
    emb = embedder.embed_passages([req.fact])[0] if (req.fact and req.fact.strip()) else None
    res = db.update_memory(memory_id, topic=req.topic, fact=req.fact, embedding=emb, actor="web_ui_user")
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Memory not found"))
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    _seal(cfg)
    return res


@app.delete("/api/memory/{memory_id}")
def api_delete_memory(memory_id: int) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    deleted = db.delete_memory(memory_id, actor="web_ui_user")
    if not deleted:
        raise HTTPException(status_code=404, detail="Memory not found")
    _seal(cfg)
    return {"ok": True, "deleted": memory_id}


@app.get("/api/history")
def api_history() -> list[dict[str, Any]]:
    _, db, _ = _runtime()
    return db.get_history(limit=50)


@app.get("/api/logs")
def api_logs(file: str = Query(default="harness.log"), limit: int = Query(default=120)) -> dict[str, Any]:
    cfg = HarnessConfig.load()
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
def api_relations_rebuild() -> dict[str, Any]:
    cfg, db, _ = _runtime()
    res = db.rebuild_all_semantic_relations(threshold=cfg.semantic_link_threshold, top_k=cfg.semantic_link_top_k)
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    _seal(cfg)
    log_event(cfg.logs_dir, "webui", "relations_rebuilt", res)
    return {"ok": True, **res}


@app.post("/api/relations/{relation_id}/review")
def api_review_relation(relation_id: int, req: RelationReviewRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    try:
        res = db.review_relation(relation_id, req.action, actor="web_ui_user", evidence_note=req.evidence_note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Relation not found"))
    _seal(cfg)
    return res


@app.post("/api/relations")
def api_create_relation(req: RelationCreateRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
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
    _seal(cfg)
    return {"ok": True, "added": added}


@app.get("/api/doctor")
def api_doctor() -> dict[str, Any]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    import setup as harness_setup

    return harness_setup.run_doctor(cfg)


@app.post("/api/doctor/sync")
def api_doctor_sync() -> dict[str, Any]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    import setup as harness_setup

    res = harness_setup.sync_installation(cfg, offline=False)
    log_event(cfg.logs_dir, "webui", "doctor_sync", {"ok": res.get("ok"), "missing": res.get("missing", [])})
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
        _seal(cfg)
        log_event(cfg.logs_dir, "web_ui", "event_created", {"event_id": ev["id"], "event_date": req.event_date})
        return {"ok": True, "event": ev}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/events/{event_id}/status")
def api_update_event_status(event_id: int, req: EventStatusRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    try:
        ok = db.update_event_status(event_id, req.status, notes=req.notes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail="Event not found")
    _seal(cfg)
    return {"ok": True, "event_id": event_id, "status": req.status}


@app.get("/api/events/calendar.ics")
def api_events_ics() -> PlainTextResponse:
    _, db, _ = _runtime()
    ics = db.export_events_ics(status="planned")
    return PlainTextResponse(ics, media_type="text/calendar; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="harness_events.ics"'})


@app.post("/api/notes/quick")
def api_quick_note(req: QuickNoteRequest) -> dict[str, Any]:
    cfg_rt, _, _ = _runtime()
    cfg, db, parser, embedder = get_shared_pipeline(cfg_rt)
    safe_stem = re.sub(r"[^\w\-]+", "_", (req.title or "note").strip(), flags=re.UNICODE).strip("_")[:60] or "note"
    md_body = f"# {req.title}\n\nТип: {req.note_type}\n\n{req.content.strip()}\n"
    with tempfile.TemporaryDirectory(prefix="pdh_note_") as td:
        note_path = Path(td) / f"{safe_stem}.md"
        note_path.write_text(md_body, encoding="utf-8")
        res = ingest_file(note_path, cfg, db, parser, embedder, move_from_inbox=False, forced_topic=req.topic or "Заметки")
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
    _seal(cfg)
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
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    _seal(cfg)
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
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    _seal(cfg)
    return res


@app.delete("/api/todos/{todo_id}")
def api_delete_todo(todo_id: int) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    res = db.delete_todo(todo_id, actor="web_ui_user")
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Todo not found"))
    _seal(cfg)
    return res


@app.get("/api/notebooks")
def api_list_notebooks(
    topic: str | None = Query(default=None),
    doc_id: str | None = Query(default=None),
    q: str | None = Query(default=None),
    privacy: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    _ = privacy
    _, db, _ = _runtime()
    return db.list_notebooks(topic=topic or None, doc_id=doc_id or None, query=q or None, limit=200)


@app.post("/api/notebooks")
def api_create_notebook(req: NotebookCreateRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    try:
        res = db.save_notebook(title=req.title, topic=req.topic, content=req.content, doc_id=req.doc_id, pinned=req.pinned, created_by="web_ui_user")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    _seal(cfg)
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
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    _seal(cfg)
    return res


@app.delete("/api/notebooks/{notebook_id}")
def api_delete_notebook(notebook_id: int) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    res = db.delete_notebook(notebook_id, actor="web_ui_user")
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Notebook not found"))
    _seal(cfg)
    return res


@app.get("/api/system/update-check")
def api_system_update_check(request: Request, fetch: int = Query(default=0), lang: str | None = Query(default=None)) -> dict[str, Any]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    loc = _req_locale(request, cfg, lang)
    import setup as harness_setup

    return harness_setup.check_github_updates(cfg, fetch=bool(fetch), locale=loc)


@app.post("/api/system/update-apply")
def api_system_update_apply(request: Request) -> dict[str, Any]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    loc = _req_locale(request, cfg)
    import setup as harness_setup

    res = harness_setup.apply_safe_github_update(cfg, locale=loc)
    log_event(cfg.logs_dir, "web_ui", "system_update_apply", {"ok": res.get("ok"), "updated": res.get("updated")})
    return res


@app.patch("/api/system/preferences")
def api_system_preferences(req: SystemPreferencesRequest, request: Request) -> dict[str, Any]:
    cfg = HarnessConfig.load()
    if req.language is not None:
        cfg.set_ui_language(req.language)
    if req.auto_open_ui is not None or req.auto_open_ui_cooldown_sec is not None:
        cfg.set_ui_behavior(
            auto_open_ui=req.auto_open_ui,
            cooldown_sec=req.auto_open_ui_cooldown_sec,
        )
    cfg.ensure_directories()
    saved_lang = cfg.ui_language
    loc = _req_locale(request, cfg, None if saved_lang == "auto" else saved_lang)
    log_event(
        cfg.logs_dir,
        "web_ui",
        "preferences_updated",
        {"language": saved_lang, "auto_open_ui": cfg.auto_open_ui},
    )
    return {
        "ok": True,
        "ui_language": saved_lang,
        "effective_language": loc,
        "supported_locales": list_supported_locales(),
        "auto_open_ui": cfg.auto_open_ui,
        "auto_open_ui_cooldown_sec": cfg.auto_open_ui_cooldown_sec,
    }


@app.post("/api/system/create-shortcut")
def api_system_create_shortcut(req: CreateShortcutRequest) -> dict[str, Any]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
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
    if req.create_backup_first:
        bak = api_backup()
        backup_path = str(bak.get("backup_path") or "")
    res = db.reset_all_vault_data(cfg, actor="web_ui_user")
    _seal(cfg)
    log_event(cfg.logs_dir, "web_ui", "vault_reset", {"previous_documents": res.get("previous_documents", 0)})
    return {**res, "backup_path": backup_path}


@app.get("/api/watched-folders")
def api_list_watched_folders(request: Request) -> list[dict[str, Any]]:
    cfg = HarnessConfig.load()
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
    cfg = HarnessConfig.load()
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
        "enabled": True,
    }
    rules.append(new_rule)
    saved = cfg.save_watched_folders(rules)
    sync_res = sync_watched_folders(cfg, rule_id=new_rule["id"], locale=loc) if req.sync_now else None
    log_event(cfg.logs_dir, "web_ui", "watched_folder_added", {"path": str(resolved), "mode": new_rule["mode"]})
    return {"ok": True, "rule": new_rule, "rules": saved, "sync": sync_res}


@app.patch("/api/watched-folders/{rule_id}")
def api_update_watched_folder(rule_id: str, req: WatchedFolderUpdateRequest, request: Request) -> dict[str, Any]:
    cfg = HarnessConfig.load()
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
    if req.enabled is not None:
        target["enabled"] = bool(req.enabled)
    cfg.save_watched_folders(rules)
    return {"ok": True, "rule": target}


@app.delete("/api/watched-folders/{rule_id}")
def api_delete_watched_folder(rule_id: str, request: Request) -> dict[str, Any]:
    cfg = HarnessConfig.load()
    loc = _req_locale(request, cfg)
    rules = cfg.watched_folders
    filtered = [r for r in rules if r["id"] != rule_id]
    if len(filtered) == len(rules):
        raise HTTPException(status_code=404, detail=i18n_t("watched_not_found", loc))
    cfg.save_watched_folders(filtered)
    return {"ok": True, "deleted": rule_id}


@app.post("/api/watched-folders/sync")
def api_sync_watched_folders(request: Request, rule_id: str | None = Query(default=None)) -> dict[str, Any]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    loc = _req_locale(request, cfg)
    if cfg.encrypt_vault:
        refresh_active_vault_session(cfg)
    return sync_watched_folders(cfg, rule_id=rule_id or None, locale=loc)


@app.post("/api/system/reanalyze")
def api_system_reanalyze() -> dict[str, Any]:
    cfg, db, _ = _runtime()
    tags_res = db.recheck_tags(mark_stale_needs_review=False, actor="web_ui_user")
    rel_res = db.rebuild_all_semantic_relations(threshold=cfg.semantic_link_threshold, top_k=cfg.semantic_link_top_k)
    obs_res: dict[str, Any] = {}
    if cfg.auto_export_obsidian:
        try:
            obs_res = run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            obs_res = {}
    _seal(cfg)
    log_event(cfg.logs_dir, "web_ui", "system_reanalyze", {"tags": tags_res, "relations": rel_res})
    return {"ok": True, "tags": tags_res, "relations": rel_res, "obsidian": obs_res}


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    return Response(content=DOCVAULT_ICON_SVG, media_type="image/svg+xml")


@app.get("/api/icon.svg", include_in_schema=False)
def api_icon_svg() -> Response:
    return Response(content=DOCVAULT_ICON_SVG, media_type="image/svg+xml")


_FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if (_FRONTEND_DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=str(_FRONTEND_DIST / "assets")), name="assets")


@app.get("/", response_class=HTMLResponse)
def index() -> Response:
    idx = _FRONTEND_DIST / "index.html"
    if idx.is_file():
        return FileResponse(idx)
    return HTMLResponse(
        "<!doctype html><html><head><meta charset=utf-8><title>DocVault</title></head>"
        '<body style="font-family:sans-serif;padding:24px"><h1>DocVault</h1>'
        "<p>Frontend not built yet. Run: <code>cd frontend && npm install && npm run build</code></p></body></html>"
    )


def main() -> None:
    from .launcher import main as launcher_main

    launcher_main()


if __name__ == "__main__":
    main()
