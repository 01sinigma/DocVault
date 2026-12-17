"""Lightweight offline FastAPI web UI for browsing archive, viewing Markdown/tables/VLM pages, managing dynamic tags, quarantine, registry export, memory, backups, and MCP setup."""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import signal
import threading
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from .config import HarnessConfig, resolve_path
from .crypto_vault import (
    read_protected_text,
    refresh_active_vault_session,
    resolve_runtime_db_path,
    seal_active_vault_session,
    write_protected_text,
)
from .db import HarnessDB
from .embedder import LocalEmbedder
from .ingest import (
    build_pipeline,
    count_pending_inbox_files,
    ingest_file,
    ingest_pending_inbox,
    list_quarantine_files,
    move_to_topic_folder,
    retry_quarantine_file,
)
from .llm_router import LLMRouter
from .logging_utils import log_event, read_recent_logs
from .obsidian_export import export_obsidian_vault as run_export_obsidian_vault
from .parser import extract_entities, extract_markdown_tables, render_pdf_page_png

app = FastAPI(title="DocVault — Portable Document Harness")

_EMBEDDER_CACHE: dict[tuple[str, str, int], LocalEmbedder] = {}


class ChatRequest(BaseModel):
    query: str
    topic: str | None = None


class MemoryRequest(BaseModel):
    topic: str
    fact: str
    doc_id: str = ""
    privacy_level: str = "standard"


class MemoryUpdateRequest(BaseModel):
    topic: str | None = None
    fact: str | None = None
    privacy_level: str | None = None


class ProfileSwitchRequest(BaseModel):
    profile: str


class PrivacyRequest(BaseModel):
    privacy_level: str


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
    page_num: int = 1
    table_idx: int = 0
    status: str = "verified"
    note: str = ""


class ReviewTagRequest(BaseModel):
    status: str
    new_value: str | None = None
    note: str | None = None


class RecheckTagsRequest(BaseModel):
    doc_id: str | None = None
    mark_stale_needs_review: bool = True


class PageMarkdownUpdateRequest(BaseModel):
    markdown_text: str
    clear_vlm_flag: bool = True


class MetadataUpdateRequest(BaseModel):
    topic: str | None = None
    summary: str | None = None


class QuarantineRetryRequest(BaseModel):
    filename: str
    password: str = ""


class ConnectRegisterRequest(BaseModel):
    client: str
    target_file: str = ""


class McpPrivacyRequest(BaseModel):
    enforce_local_only_in_mcp: bool = True
    allow_offline_mcp_override: bool = True


class EjectRequest(BaseModel):
    shutdown: bool = False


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


def _get_embedder(cfg: HarnessConfig) -> LocalEmbedder:
    key = (cfg.embedding_model_name, str(cfg.embedder_cache_dir), id(LocalEmbedder))
    emb = _EMBEDDER_CACHE.get(key)
    if emb is None:
        emb = LocalEmbedder(cfg.embedding_model_name, cfg.embedder_cache_dir)
        _EMBEDDER_CACHE[key] = emb
    return emb


def _runtime() -> tuple[HarnessConfig, HarnessDB, LocalEmbedder, LLMRouter]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    if cfg.encrypt_vault:
        refresh_active_vault_session(cfg)
    db = HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions)
    embedder = _get_embedder(cfg)
    llm = LLMRouter(cfg)
    return cfg, db, embedder, llm


def _seal(cfg: HarnessConfig) -> None:
    if cfg.encrypt_vault:
        seal_active_vault_session(cfg)


def _read_doc_markdown_text(cfg: HarnessConfig, db: HarnessDB, passport: dict[str, Any]) -> str:
    md_rel = str(passport.get("md_path") or "")
    abs_md = resolve_path(md_rel, cfg.root_dir) if md_rel else (cfg.parsed_dir / f"{passport['doc_id']}.md")
    passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
    try:
        return read_protected_text(abs_md, encrypt=cfg.encrypt_vault, passphrase=passphrase)
    except FileNotFoundError:
        pass
    pages = db.read_pages(
        passport["doc_id"],
        start_page=1,
        end_page=max(1, int(passport.get("page_count") or 100)),
        allow_local_only=True,
    )
    return "\n\n".join(f"<!-- Page {p['page_num']} -->\n{p['text']}" for p in pages)


@app.get("/api/status")
def api_status() -> dict[str, Any]:
    cfg, db, _, llm = _runtime()
    tier, warn = llm.quality_metadata()
    priv_dir = str(cfg.extra_inbox_dirs[0] / "_PRIVATE") if cfg.extra_inbox_dirs else ""
    return {
        "brand": "DocVault",
        "active_profile": cfg.active_llm_profile_name,
        "available_profiles": list(cfg.raw.get("llm", {}).get("profiles", {}).keys()),
        "quality_tier": tier,
        "quality_warning": warn,
        "ocr_backend": cfg.ocr_backend,
        "max_pages": cfg.max_pages,
        "topics": cfg.topic_categories,
        "quarantine_count": len(list_quarantine_files(cfg)),
        "inbox_dirs": [str(p) for p in cfg.all_inbox_dirs],
        "private_inbox_dir": priv_dir,
        "originals_dir": str(cfg.originals_dir),
        "archive_dir": str(cfg.archive_dir),
        "pending_inbox_files": count_pending_inbox_files(cfg),
        "auto_sort_by_keywords": cfg.auto_sort_by_keywords,
        "obsidian_export_dir": str(cfg.obsidian_export_dir),
        "encrypt_vault": cfg.encrypt_vault,
        "enforce_local_only_in_mcp": cfg.enforce_local_only_in_mcp,
        "reranker_enabled": cfg.reranker_enabled,
        "stats": db.get_stats(),
    }


@app.post("/api/profile")
def api_switch_profile(req: ProfileSwitchRequest) -> dict[str, Any]:
    cfg = HarnessConfig.load()
    try:
        cfg.set_active_llm_profile(req.profile)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "active_profile": cfg.active_llm_profile_name}


@app.post("/api/backup")
def api_backup() -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    if cfg.encrypt_vault:
        sealed = seal_active_vault_session(cfg, backups_dir=cfg.backups_dir, keep_count=cfg.backup_keep_count)
        if sealed is not None:
            bpath = sealed.get("backup_enc") or sealed.get("enc_db") or ""
            log_event(cfg.logs_dir, "web_ui", "backup", {"backup_path": bpath, "encrypted": True})
            return {"ok": True, "backup_path": bpath, "encrypted": True}
    passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
    bpath = db.checkpoint_and_backup(cfg.backups_dir, keep_count=cfg.backup_keep_count, encrypt_passphrase=passphrase)
    log_event(cfg.logs_dir, "web_ui", "backup", {"backup_path": str(bpath), "encrypted": bool(passphrase)})
    return {"ok": True, "backup_path": str(bpath), "encrypted": bool(passphrase)}


@app.post("/api/eject")
def api_eject(req: EjectRequest) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    if cfg.encrypt_vault:
        sealed = seal_active_vault_session(cfg, backups_dir=cfg.backups_dir, keep_count=cfg.backup_keep_count)
        bpath = (sealed or {}).get("backup_enc") or (sealed or {}).get("enc_db") or ""
    else:
        bpath = str(db.checkpoint_and_backup(cfg.backups_dir, keep_count=cfg.backup_keep_count))
    log_event(cfg.logs_dir, "web_ui", "eject", {"backup_path": str(bpath), "shutdown": req.shutdown})
    if req.shutdown:
        def _delayed_stop() -> None:
            import time

            time.sleep(0.4)
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=_delayed_stop, daemon=True).start()
    return {
        "ok": True,
        "backup_path": str(bpath),
        "shutdown_scheduled": req.shutdown,
        "message": "SQLite WAL сброшен и бэкап создан. Флешку можно безопасно извлекать." if req.shutdown else "SQLite WAL сброшен и бэкап создан.",
    }


@app.post("/api/upload")
async def api_upload(
    file: UploadFile = File(...),
    topic: str = Form(default=""),
    privacy_level: str = Form(default="standard"),
) -> dict[str, Any]:
    cfg, db, parser, embedder, llm = build_pipeline()
    safe_name = Path(file.filename or "upload.pdf").name
    dest = cfg.inbox_dir / safe_name
    with dest.open("wb") as out:
        shutil.copyfileobj(file.file, out)
    priv = "local_only" if str(privacy_level or "").strip() == "local_only" else "standard"
    res = ingest_file(
        dest,
        cfg,
        db,
        parser,
        embedder,
        llm,
        move_from_inbox=True,
        forced_topic=topic.strip() or None,
        privacy_level=priv,
    )
    log_event(
        cfg.logs_dir,
        "web_ui",
        "upload",
        {"filename": safe_name, "status": res.get("status"), "topic": res.get("topic", ""), "privacy_level": priv},
    )
    return res


@app.post("/api/inbox/scan")
def api_scan_inbox() -> dict[str, Any]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    results = ingest_pending_inbox(cfg)
    log_event(cfg.logs_dir, "web_ui", "inbox_scan", {"processed": len(results)})
    return {"ok": True, "processed": len(results), "results": results}


@app.post("/api/export/obsidian")
def api_export_obsidian(include_local_only: bool | None = Query(default=None)) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    allow_local = cfg.export_local_only_to_obsidian if include_local_only is None else bool(include_local_only)
    res = run_export_obsidian_vault(cfg, db, allow_local_only=allow_local)
    log_event(cfg.logs_dir, "web_ui", "obsidian_export", {"documents_exported": res.get("documents_exported")})
    return res


@app.get("/api/documents")
def api_documents(
    topic: str | None = Query(default=None),
    privacy: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    _, db, _, _ = _runtime()
    priv = privacy if privacy in {"standard", "local_only"} else None
    return db.list_documents(topic=topic or None, limit=200, allow_local_only=True, privacy_level=priv)


@app.get("/api/documents/{doc_id}")
def api_document_detail(doc_id: str) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    passport = db.get_document_passport(doc_id, allow_local_only=True)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    passport["relations"] = db.get_related_documents(doc_id, allow_local_only=True)
    passport["memories"] = db.memory_search("", doc_id=doc_id, limit=50, allow_local_only=True)
    passport["events"] = db.list_events(doc_id=doc_id, include_past=True, limit=50, allow_local_only=True)
    passport["tables"] = db.get_tables(doc_id, allow_local_only=True)
    max_p = max(5, int(passport.get("page_count") or 10))
    pages = db.read_pages(doc_id, 1, max_p, allow_local_only=True)
    for p in pages:
        if p.get("screenshot_path"):
            p["screenshot_url"] = f"/api/documents/{doc_id}/pages/{p['page_num']}/screenshot"
    passport["pages_preview"] = pages[:5]
    passport["pages"] = pages
    passport["full_markdown"] = _read_doc_markdown_text(cfg, db, passport)
    return passport


@app.get("/api/documents/{doc_id}/original")
def api_document_original(doc_id: str, inline: int = Query(default=0)) -> FileResponse:
    cfg, db, _, _ = _runtime()
    passport = db.get_document_passport(doc_id, allow_local_only=True)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    cand_paths = [
        str(passport.get("original_path") or ""),
        str(passport.get("archive_path") or ""),
    ]
    abs_path: Path | None = None
    for rel in cand_paths:
        if not rel:
            continue
        p = resolve_path(rel, cfg.root_dir).resolve()
        if p.is_relative_to(cfg.root_dir.resolve()) and p.is_file():
            abs_path = p
            break
    if abs_path is None:
        raise HTTPException(status_code=404, detail="Original file not found")
    dl_name = passport.get("original_filename") or passport["filename"]
    disp = "inline" if inline else "attachment"
    return FileResponse(path=str(abs_path), filename=dl_name, content_disposition_type=disp)


@app.post("/api/documents/{doc_id}/metadata")
def api_update_document_metadata(doc_id: str, req: MetadataUpdateRequest) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    passport = db.get_document_passport(doc_id, allow_local_only=True)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")

    new_rel_archive: str | None = None
    if req.topic and req.topic != passport["topic"]:
        cur_arch = resolve_path(passport["archive_path"], cfg.root_dir)
        if cur_arch.exists():
            moved = move_to_topic_folder(cur_arch, cfg.archive_dir, req.topic, doc_id)
            new_rel_archive = str(moved.relative_to(cfg.root_dir)) if moved.is_relative_to(cfg.root_dir) else str(moved)

    ok = db.update_document_analysis(
        doc_id=doc_id,
        topic=req.topic,
        summary=req.summary,
        quality_tier="high:user",
        quality_warning="",
        actor="web_ui_user",
        new_archive_path=new_rel_archive,
    )
    if ok and cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian)
        except Exception:
            pass
    _seal(cfg)
    return {"ok": ok, "doc_id": doc_id, "topic": req.topic or passport["topic"]}


@app.get("/api/documents/{doc_id}/markdown")
def api_document_markdown(doc_id: str) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    passport = db.get_document_passport(doc_id, allow_local_only=True)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    md_rel = str(passport.get("md_path") or "")
    abs_md = resolve_path(md_rel, cfg.root_dir) if md_rel else (cfg.parsed_dir / f"{doc_id}.md")
    full_md = _read_doc_markdown_text(cfg, db, passport)
    pages = db.read_pages(doc_id, 1, max(1, int(passport.get("page_count") or 100)), allow_local_only=True)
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
    cfg, db, _, _ = _runtime()
    passport = db.get_document_passport(doc_id, allow_local_only=True)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    full_md = _read_doc_markdown_text(cfg, db, passport)
    return PlainTextResponse(content=full_md, media_type="text/markdown; charset=utf-8")


@app.post("/api/documents/{doc_id}/pages/{page_num}/markdown")
def api_update_page_markdown(doc_id: str, page_num: int, req: PageMarkdownUpdateRequest) -> dict[str, Any]:
    cfg, db, embedder, _ = _runtime()
    passport = db.get_document_passport(doc_id, allow_local_only=True)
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
        allow_local_only=True,
    )
    if res.get("ok"):
        md_rel = str(passport.get("md_path") or "")
        abs_md = resolve_path(md_rel, cfg.root_dir) if md_rel else (cfg.parsed_dir / f"{doc_id}.md")
        passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
        write_protected_text(abs_md, res["full_markdown"], encrypt=cfg.encrypt_vault, passphrase=passphrase)
        _seal(cfg)
    return res


@app.get("/api/documents/{doc_id}/pages/{page_num}/screenshot")
def api_page_screenshot(doc_id: str, page_num: int) -> FileResponse:
    cfg, db, _, _ = _runtime()
    rel = db.get_page_screenshot(doc_id, page_num, allow_local_only=True)
    if not rel:
        raise HTTPException(status_code=404, detail="Screenshot not found")
    abs_path = resolve_path(rel, cfg.root_dir).resolve()
    root_resolved = cfg.root_dir.resolve()
    if not abs_path.is_relative_to(root_resolved) or not abs_path.is_file():
        raise HTTPException(status_code=404, detail="Screenshot file missing")
    return FileResponse(path=str(abs_path), media_type="image/png")


@app.get("/api/documents/{doc_id}/pages/{page_num}/render")
def api_page_render(doc_id: str, page_num: int) -> FileResponse:
    cfg, db, _, _ = _runtime()
    passport = db.get_document_passport(doc_id, allow_local_only=True)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    rel = db.get_page_screenshot(doc_id, page_num, allow_local_only=True)
    if rel:
        existing_abs = resolve_path(rel, cfg.root_dir).resolve()
        if existing_abs.is_relative_to(cfg.root_dir.resolve()) and existing_abs.is_file():
            return FileResponse(path=str(existing_abs), media_type="image/png")

    src_abs: Path | None = None
    for cand in (str(passport.get("archive_path") or ""), str(passport.get("original_path") or "")):
        if cand:
            p = resolve_path(cand, cfg.root_dir).resolve()
            if p.is_relative_to(cfg.root_dir.resolve()) and p.is_file():
                src_abs = p
                break
    if src_abs is None:
        raise HTTPException(status_code=404, detail="Source document file not found")

    ext = src_abs.suffix.lower()
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}:
        media = "image/png" if ext == ".png" else ("image/jpeg" if ext in {".jpg", ".jpeg"} else "application/octet-stream")
        return FileResponse(path=str(src_abs), media_type=media)
    if ext != ".pdf":
        raise HTTPException(status_code=400, detail=f"Page render is only supported for PDF/images, got {ext}")

    shot_path = cfg.parsed_dir / f"{doc_id}_p{int(page_num)}.png"
    if not render_pdf_page_png(src_abs, int(page_num), shot_path):
        raise HTTPException(status_code=404, detail=f"Failed to render page {page_num}")

    rel_shot = str(shot_path.relative_to(cfg.root_dir)) if shot_path.is_relative_to(cfg.root_dir) else str(shot_path)
    with db._connect() as conn:
        conn.execute(
            "UPDATE pages SET screenshot_path = ? WHERE doc_id = ? AND page_num = ?",
            (rel_shot, doc_id, int(page_num)),
        )
        conn.commit()
    _seal(cfg)
    return FileResponse(path=str(shot_path), media_type="image/png")


@app.get("/api/documents/{doc_id}/tables/{table_idx}/csv", response_class=PlainTextResponse)
def api_table_csv(doc_id: str, table_idx: int, page_num: int | None = Query(default=None)) -> PlainTextResponse:
    _, db, _, _ = _runtime()
    tables = db.get_tables(doc_id, allow_local_only=True)
    for tbl in tables:
        if int(tbl["table_idx"]) == table_idx and (page_num is None or int(tbl["page_num"]) == page_num):
            return PlainTextResponse(content="\ufeff" + tbl["csv_text"], media_type="text/csv; charset=utf-8")
    raise HTTPException(status_code=404, detail="Table not found")


@app.post("/api/documents/{doc_id}/privacy")
def api_set_privacy(doc_id: str, req: PrivacyRequest) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    try:
        ok = db.set_privacy_level(doc_id, req.privacy_level, actor="web_ui_user")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail="Document not found")
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian)
        except Exception:
            pass
    _seal(cfg)
    log_event(cfg.logs_dir, "web_ui", "privacy_changed", {"doc_id": doc_id[:12], "privacy_level": req.privacy_level})
    return {"ok": True, "doc_id": doc_id, "privacy_level": req.privacy_level}


@app.get("/api/tag-definitions")
def api_list_tag_definitions() -> list[dict[str, Any]]:
    _, db, _, _ = _runtime()
    return db.list_tag_definitions()


@app.post("/api/tag-definitions/preview")
def api_preview_tag_rule(req: TagPreviewRequest) -> dict[str, Any]:
    _, db, _, _ = _runtime()
    try:
        return db.preview_tag_rule(
            example=req.example,
            regex_pattern=req.regex_pattern,
            table_column_hints=req.table_column_hints,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tag-definitions")
def api_define_tag(req: TagDefinitionRequest) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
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
        _seal(cfg)
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/tags")
def api_list_tags(
    doc_id: str | None = Query(default=None),
    tag_type: str | None = Query(default=None),
    status: str | None = Query(default=None),
    only_tables: bool = Query(default=False),
    limit: int = Query(default=200),
) -> list[dict[str, Any]]:
    _, db, _, _ = _runtime()
    return db.list_tags(
        doc_id=doc_id or None,
        tag_type=tag_type or None,
        status=status or None,
        only_tables=only_tables,
        limit=limit,
        allow_local_only=True,
    )


@app.post("/api/documents/{doc_id}/tags")
def api_add_document_tag(doc_id: str, req: AddDocumentTagRequest) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    try:
        res = db.upsert_manual_tags(
            doc_id,
            [
                {
                    "tag_type": req.tag_type,
                    "value": req.value,
                    "label": req.label or req.tag_type,
                    "page_num": req.page_num,
                    "table_idx": req.table_idx,
                    "status": req.status,
                    "note": req.note,
                }
            ],
            actor="web_ui_user",
            allow_local_only=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Failed to save tag"))
    _seal(cfg)
    return res


@app.post("/api/documents/{doc_id}/tags/verify-all")
def api_verify_all_doc_tags(doc_id: str) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    res = db.verify_all_document_tags(doc_id, actor="web_ui_user", allow_local_only=True)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Document not found"))
    _seal(cfg)
    return res


@app.post("/api/tags/{tag_id}/review")
def api_review_tag(tag_id: int, req: ReviewTagRequest) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    try:
        res = db.review_tag(
            tag_id=tag_id,
            status=req.status,
            new_value=req.new_value,
            note=req.note,
            actor="web_ui_user",
            allow_local_only=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Tag not found"))
    _seal(cfg)
    return res


@app.post("/api/tags/recheck")
def api_recheck_tags(req: RecheckTagsRequest) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    res = db.recheck_tags(
        doc_id=req.doc_id or None,
        mark_stale_needs_review=req.mark_stale_needs_review,
        actor="web_ui_user",
    )
    _seal(cfg)
    return {"ok": True, **res}


@app.get("/api/quarantine")
def api_quarantine_list() -> list[dict[str, Any]]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    return list_quarantine_files(cfg)


@app.post("/api/quarantine/retry")
def api_quarantine_retry(req: QuarantineRetryRequest) -> dict[str, Any]:
    cfg, db, parser, embedder, llm = build_pipeline()
    res = retry_quarantine_file(req.filename, cfg, db, parser, embedder, llm, password=req.password or None)
    log_event(cfg.logs_dir, "web_ui", "quarantine_retry", {"filename": req.filename, "status": res.get("status")})
    if res.get("status") == "error":
        raise HTTPException(status_code=404, detail=res.get("error", "File not found"))
    return res


@app.get("/api/export/registry.csv", response_class=PlainTextResponse)
def api_export_registry_csv(topic: str | None = Query(default=None)) -> PlainTextResponse:
    _, db, _, _ = _runtime()
    rows = db.build_registry_rows(topic=topic or None, allow_local_only=True)
    headers = [
        ("filename", "Файл"),
        ("topic", "Тема"),
        ("quality_tier", "Качество"),
        ("page_count", "Страниц"),
        ("table_count", "Таблиц"),
        ("dates", "Даты"),
        ("doc_numbers", "Номера документов"),
        ("counterparties", "Контрагенты"),
        ("inns", "ИНН"),
        ("phones", "Телефоны"),
        ("amounts", "Суммы"),
        ("skus", "Артикулы"),
        ("other_tags", "Прочие теги"),
        ("summary", "Описание"),
        ("archive_path", "Путь в архиве"),
    ]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([label for _, label in headers])
    for r in rows:
        writer.writerow([r.get(k, "") for k, _ in headers])
    return PlainTextResponse(
        content="\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="harness_registry.csv"'},
    )


@app.get("/api/export/registry.xlsx")
def api_export_registry_xlsx(topic: str | None = Query(default=None)) -> Response:
    import openpyxl

    _, db, _, _ = _runtime()
    rows = db.build_registry_rows(topic=topic or None, allow_local_only=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Реестр документов"
    headers = [
        ("filename", "Файл"),
        ("topic", "Тема"),
        ("quality_tier", "Качество"),
        ("page_count", "Страниц"),
        ("table_count", "Таблиц"),
        ("dates", "Даты"),
        ("doc_numbers", "Номера документов"),
        ("counterparties", "Контрагенты"),
        ("inns", "ИНН"),
        ("phones", "Телефоны"),
        ("amounts", "Суммы"),
        ("skus", "Артикулы"),
        ("other_tags", "Прочие теги"),
        ("summary", "Описание"),
        ("archive_path", "Путь в архиве"),
    ]
    ws.append([label for _, label in headers])
    for r in rows:
        ws.append([r.get(k, "") for k, _ in headers])
    out = io.BytesIO()
    wb.save(out)
    return Response(
        content=out.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="harness_registry.xlsx"'},
    )


@app.get("/api/connect-info")
def api_connect_info() -> dict[str, Any]:
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    import setup as harness_setup

    out_dir = harness_setup.generate_mcp_configs(cfg)
    paths = harness_setup.client_mcp_paths()
    registered_clients: dict[str, bool] = {}
    for client_name, target_file in paths.items():
        reg = False
        if target_file.exists():
            try:
                data = json.loads(target_file.read_text(encoding="utf-8") or "{}")
                reg = "portable-doc-harness" in data.get("mcpServers", {})
            except Exception:
                reg = False
        registered_clients[client_name] = reg

    project_files = [
        str(cfg.root_dir / ".mcp.json"),
        str(cfg.root_dir / ".cursor" / "mcp.json"),
        str(cfg.root_dir / ".vscode" / "mcp.json"),
    ]
    return {
        "root_dir": str(cfg.root_dir),
        "inbox_dir": str(cfg.inbox_dir),
        "parsed_dir": str(cfg.parsed_dir),
        "mcp_configs_dir": str(out_dir),
        "project_mcp_files": project_files,
        "enforce_local_only_in_mcp": cfg.enforce_local_only_in_mcp,
        "allow_offline_mcp_override": cfg.allow_offline_mcp_override,
        "export_local_only_to_obsidian": cfg.export_local_only_to_obsidian,
        "registered_clients": registered_clients,
        "agent_prompt": (out_dir / "PASTE_TO_AGENT_PROMPT.txt").read_text(encoding="utf-8"),
        "antigravity_json": (out_dir / "antigravity_mcp.json").read_text(encoding="utf-8"),
        "cursor_json": (out_dir / "cursor_mcp.json").read_text(encoding="utf-8"),
        "claude_desktop_json": (out_dir / "claude_desktop_mcp.json").read_text(encoding="utf-8"),
        "offline_local_json": (out_dir / "offline_local_mcp.json").read_text(encoding="utf-8"),
        "claude_code_command": (out_dir / "claude_code_command.txt").read_text(encoding="utf-8"),
        "client_paths": {k: str(v) for k, v in paths.items()},
    }


@app.post("/api/connect-register")
def api_connect_register(req: ConnectRegisterRequest) -> dict[str, Any]:
    import setup as harness_setup

    if req.client not in {"antigravity", "cursor", "claude-desktop"}:
        raise HTTPException(status_code=400, detail="client must be antigravity, cursor, or claude-desktop")
    cfg = HarnessConfig.load()
    out_dir = harness_setup.generate_mcp_configs(cfg)
    cfg_file = "cursor_mcp.json" if req.client == "cursor" else "antigravity_mcp.json"
    entry = json.loads((out_dir / cfg_file).read_text(encoding="utf-8"))["mcpServers"]["portable-doc-harness"]
    target = Path(req.target_file) if req.target_file else harness_setup.client_mcp_paths()[req.client]
    written = harness_setup.register_mcp_in_file(target, entry)
    return {"ok": True, "client": req.client, "written_path": str(written)}


@app.post("/api/connect-unregister")
def api_connect_unregister(req: ConnectRegisterRequest) -> dict[str, Any]:
    import setup as harness_setup

    if req.client not in {"antigravity", "cursor", "claude-desktop"}:
        raise HTTPException(status_code=400, detail="client must be antigravity, cursor, or claude-desktop")
    target = Path(req.target_file) if req.target_file else harness_setup.client_mcp_paths()[req.client]
    removed = harness_setup.unregister_mcp_in_file(target)
    return {"ok": True, "client": req.client, "target_path": str(target), "removed": removed}


@app.post("/api/security/mcp-privacy")
def api_set_mcp_privacy(req: McpPrivacyRequest) -> dict[str, Any]:
    cfg = HarnessConfig.load()
    cfg.set_security_option("enforce_local_only_in_mcp", bool(req.enforce_local_only_in_mcp))
    cfg.set_security_option("allow_offline_mcp_override", bool(req.allow_offline_mcp_override))
    log_event(
        cfg.logs_dir,
        "web_ui",
        "mcp_privacy_updated",
        {
            "enforce_local_only_in_mcp": cfg.enforce_local_only_in_mcp,
            "allow_offline_mcp_override": cfg.allow_offline_mcp_override,
        },
    )
    return {
        "ok": True,
        "enforce_local_only_in_mcp": cfg.enforce_local_only_in_mcp,
        "allow_offline_mcp_override": cfg.allow_offline_mcp_override,
    }


@app.post("/api/maintenance/prune-screenshots")
def api_prune_screenshots() -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    res = db.prune_non_vlm_screenshots(cfg.root_dir, parsed_dir=cfg.parsed_dir)
    _seal(cfg)
    log_event(cfg.logs_dir, "web_ui", "screenshots_pruned", res)
    return res


@app.get("/api/vlm-pages")
def api_vlm_pages() -> list[dict[str, Any]]:
    _, db, _, _ = _runtime()
    return db.list_needs_vlm_pages(limit=100, allow_local_only=True)


@app.get("/api/search/exact")
def api_search_exact(q: str = Query(...)) -> dict[str, Any]:
    _, db, _, _ = _runtime()
    return db.find_exact(q, limit=30, allow_local_only=True)


@app.get("/api/search/hybrid")
def api_search_hybrid(q: str = Query(...), topic: str | None = Query(default=None)) -> list[dict[str, Any]]:
    _, db, embedder, _ = _runtime()
    vec = embedder.embed_query(q)
    return db.search_hybrid(q, vec, topic=topic or None, limit=15, include_inactive=False, allow_local_only=True)


@app.get("/api/search/by-date")
def api_search_by_date(
    exact_date: str = Query(default=""),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
) -> dict[str, Any]:
    _, db, _, _ = _runtime()
    return db.find_by_date(
        exact_date=exact_date,
        date_from=date_from,
        date_to=date_to,
        include_events=True,
        include_documents=True,
        allow_local_only=True,
    )


@app.get("/api/memory")
def api_memory(
    q: str = Query(default=""),
    topic: str | None = Query(default=None),
    doc_id: str | None = Query(default=None),
    privacy: str | None = Query(default=None),
    limit: int = Query(default=100),
) -> list[dict[str, Any]]:
    _, db, embedder, _ = _runtime()
    vec = embedder.embed_query(q) if q.strip() else None
    priv = privacy if privacy in {"standard", "local_only"} else None
    return db.memory_search(
        q,
        query_embedding=vec,
        topic=topic or None,
        doc_id=doc_id or None,
        privacy_level=priv,
        limit=limit,
        allow_local_only=True,
    )


@app.post("/api/memory")
def api_memory_add(req: MemoryRequest) -> dict[str, Any]:
    cfg, db, embedder, _ = _runtime()
    priv = "local_only" if req.privacy_level == "local_only" else "standard"
    vec = embedder.embed_passages([req.fact])[0]
    mem_id = db.memory_save(
        topic=req.topic,
        fact=req.fact,
        doc_id=req.doc_id,
        author_agent="web_ui_user",
        quality_tier="high:external_agent",
        privacy_level=priv,
        embedding=vec,
    )
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian)
        except Exception:
            pass
    _seal(cfg)
    return {"ok": True, "memory_id": mem_id, "privacy_level": priv}


@app.post("/api/memory/{memory_id}")
def api_memory_update(memory_id: int, req: MemoryUpdateRequest) -> dict[str, Any]:
    cfg, db, embedder, _ = _runtime()
    emb = embedder.embed_passages([req.fact])[0] if (req.fact is not None and req.fact.strip()) else None
    try:
        res = db.update_memory(
            memory_id,
            topic=req.topic,
            fact=req.fact,
            privacy_level=req.privacy_level,
            embedding=emb,
            actor="web_ui_user",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Memory not found"))
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian)
        except Exception:
            pass
    _seal(cfg)
    return res


@app.delete("/api/memory/{memory_id}")
def api_memory_delete(memory_id: int) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    ok = db.delete_memory(memory_id, actor="web_ui_user")
    if not ok:
        raise HTTPException(status_code=404, detail="Memory not found")
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian)
        except Exception:
            pass
    _seal(cfg)
    return {"ok": True, "deleted": memory_id}


@app.get("/api/history")
def api_history() -> list[dict[str, Any]]:
    _, db, _, _ = _runtime()
    return db.get_history(limit=50)


@app.get("/api/logs")
def api_logs(file: str = Query(default="harness.log"), limit: int = Query(default=120)) -> dict[str, Any]:
    cfg, _, _, _ = _runtime()
    lines = read_recent_logs(cfg.logs_dir, limit=limit, log_name=file)
    return {"file": file, "logs_dir": str(cfg.logs_dir), "lines": lines}


@app.get("/api/integrity")
def api_integrity() -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    res = db.check_integrity(cfg.root_dir)
    log_event(
        cfg.logs_dir,
        "web_ui",
        "integrity_check",
        {
            "ok": res["ok"],
            "integrity_check": res["integrity_check"],
            "documents": res["documents"],
            "missing": len(res["missing_files"]),
        },
        level="INFO" if res["ok"] else "ERROR",
    )
    return res


@app.get("/api/graph")
def api_graph(
    topic: str | None = Query(default=None),
    relation_type: str | None = Query(default=None),
) -> dict[str, Any]:
    _, db, _, _ = _runtime()
    return db.get_graph_data(
        topic=topic or None,
        relation_type=relation_type or None,
        allow_local_only=True,
    )


@app.post("/api/relations/rebuild")
def api_relations_rebuild() -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    res = db.rebuild_all_semantic_relations(
        threshold=cfg.semantic_link_threshold,
        top_k=cfg.semantic_link_top_k,
    )
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian)
        except Exception:
            pass
    _seal(cfg)
    log_event(cfg.logs_dir, "webui", "relations_rebuilt", res)
    return {"ok": True, **res}


@app.get("/api/doctor")
def api_doctor() -> dict[str, Any]:
    cfg, _, _, _ = _runtime()
    import setup as harness_setup

    return harness_setup.run_doctor(cfg)


@app.post("/api/doctor/sync")
def api_doctor_sync() -> dict[str, Any]:
    cfg, _, _, _ = _runtime()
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
    _, db, _, _ = _runtime()
    priv = privacy if privacy in {"standard", "local_only"} else None
    return db.list_events(
        status=status or None,
        category=category or None,
        days_ahead=days_ahead,
        include_past=include_past,
        doc_id=doc_id or None,
        privacy_level=priv,
        allow_local_only=True,
    )


@app.post("/api/events")
def api_add_event(req: EventCreateRequest) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    priv = "local_only" if req.privacy_level == "local_only" else "standard"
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
            privacy_level=priv,
            created_by="web_ui_user",
        )
        _seal(cfg)
        log_event(cfg.logs_dir, "web_ui", "event_created", {"event_id": ev["id"], "event_date": req.event_date})
        return {"ok": True, "event": ev}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/events/{event_id}/status")
def api_update_event_status(event_id: int, req: EventStatusRequest) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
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
    _, db, _, _ = _runtime()
    ics = db.export_events_ics(status="planned")
    return PlainTextResponse(
        ics,
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="harness_events.ics"'},
    )


@app.post("/api/notes/quick")
def api_quick_note(req: QuickNoteRequest) -> dict[str, Any]:
    import re
    import tempfile

    cfg, db, embedder, llm = _runtime()
    _, _, parser, _, _ = build_pipeline(cfg)
    priv = "local_only" if req.privacy_level == "local_only" else "standard"
    safe_stem = re.sub(r"[^\w\-]+", "_", (req.title or "note").strip(), flags=re.UNICODE).strip("_")[:60] or "note"
    md_body = f"# {req.title}\n\nТип: {req.note_type}\n\n{req.content.strip()}\n"
    with tempfile.TemporaryDirectory(prefix="pdh_note_") as td:
        note_path = Path(td) / f"{safe_stem}.md"
        note_path.write_text(md_body, encoding="utf-8")
        res = ingest_file(
            note_path,
            cfg,
            db,
            parser,
            embedder,
            llm,
            move_from_inbox=False,
            forced_topic=req.topic or "Заметки",
            privacy_level=priv,
        )
    ev = None
    if req.event_date.strip():
        ev = db.add_event(
            title=req.title,
            event_date=req.event_date.strip(),
            category=req.note_type or "note",
            notes=req.content[:400],
            doc_id=res.get("doc_id", ""),
            privacy_level=priv,
            created_by="web_ui_user",
        )
    _seal(cfg)
    return {"ok": True, "ingest": res, "doc_id": res.get("doc_id", ""), "event": ev}


@app.get("/api/brief")
def api_brief(days_ahead: int = Query(default=14)) -> dict[str, Any]:
    _, db, _, _ = _runtime()
    return db.get_daily_brief(days_ahead=days_ahead, allow_local_only=True)


@app.post("/api/chat")
def api_chat(req: ChatRequest) -> dict[str, Any]:
    cfg, db, embedder, llm = _runtime()
    tier, warning = llm.quality_metadata()
    if not llm.is_llm_active:
        return {
            "ok": False,
            "quality_tier": tier,
            "quality_warning": warning,
            "answer": (
                "Сейчас выбран профиль 'external_agent' (без локальной LLM). "
                "Используйте внешнего AI-агента по MCP для глубокого анализа, "
                "либо переключите профиль на 'local_gguf' (упрощённая Qwen2.5-3B) / 'ollama' / 'openai_api' вверху страницы."
            ),
            "sources": [],
        }
    q_vec = embedder.embed_query(req.query)
    hits = db.search_hybrid(req.query, q_vec, topic=req.topic or None, limit=6, include_inactive=False, allow_local_only=True)
    context_parts = [
        f"[{h['filename']} | стр. {h['page_num']} | тема: {h['topic']}]\n{h['snippet']}"
        for h in hits
    ]
    context = "\n\n---\n\n".join(context_parts) or "Релевантные фрагменты не найдены."
    prompt = (
        "Отвечай строго на основе приведённых фрагментов документов. "
        "Указывай имя файла и номер страницы. Если данных не хватает — так и скажи.\n\n"
        f"Контекст:\n{context}\n\nВопрос: {req.query}"
    )
    try:
        answer = llm.chat([{"role": "user", "content": prompt}], temperature=0.1, max_tokens=1000)
        return {
            "ok": True,
            "quality_tier": tier,
            "quality_warning": warning,
            "answer": answer,
            "sources": hits,
        }
    except Exception as exc:
        return {
            "ok": False,
            "quality_tier": tier,
            "quality_warning": warning,
            "answer": f"Ошибка обращения к LLM ({cfg.active_llm_profile_name}): {exc}",
            "sources": hits,
        }


HTML_PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>DocVault — Portable Document &amp; Memory Archive</title>
<style>
  :root {
    --bg: #0b1120;
    --bg-elev: #111827;
    --card: #162033;
    --subcard: #0e1627;
    --border: #26354d;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #3b82f6;
    --accent-hover: #2563eb;
    --accent-soft: rgba(59, 130, 246, 0.14);
    --cyan: #06b6d4;
    --ok: #10b981;
    --ok-bg: rgba(16, 185, 129, 0.15);
    --warn: #f59e0b;
    --warn-bg: rgba(245, 158, 11, 0.14);
    --bad: #ef4444;
    --bad-bg: rgba(239, 68, 68, 0.16);
    --vlm-bg: rgba(168, 85, 247, 0.18);
    --vlm: #d8b4fe;
    --code-bg: #090f1c;
    --shadow: 0 8px 24px rgba(2, 6, 23, 0.45);
  }
  [data-theme="light"] {
    --bg: #f1f5f9;
    --bg-elev: #ffffff;
    --card: #ffffff;
    --subcard: #f8fafc;
    --border: #cbd5e1;
    --text: #0f172a;
    --muted: #475569;
    --accent: #2563eb;
    --accent-hover: #1d4ed8;
    --accent-soft: rgba(37, 99, 235, 0.1);
    --cyan: #0891b2;
    --ok: #047857;
    --ok-bg: rgba(16, 185, 129, 0.12);
    --warn: #b45309;
    --warn-bg: rgba(245, 158, 11, 0.14);
    --bad: #b91c1c;
    --bad-bg: rgba(239, 68, 68, 0.12);
    --vlm-bg: rgba(147, 51, 234, 0.12);
    --vlm: #7e22ce;
    --code-bg: #f1f5f9;
    --shadow: 0 4px 16px rgba(15, 23, 42, 0.08);
  }
  * { box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", sans-serif;
    margin: 0;
    background: var(--bg);
    color: var(--text);
    display: flex;
    min-height: 100vh;
  }
  .sidebar {
    width: 256px;
    flex-shrink: 0;
    background: var(--bg-elev);
    border-right: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    padding: 16px 12px;
    gap: 14px;
    position: sticky;
    top: 0;
    height: 100vh;
    overflow-y: auto;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 4px 6px;
    cursor: pointer;
  }
  .brand-title { font-size: 18px; font-weight: 800; letter-spacing: -0.02em; }
  .brand-sub { font-size: 11px; color: var(--muted); }
  .quick-find {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 8px 10px;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--subcard);
    color: var(--muted);
    font-size: 12px;
    cursor: pointer;
  }
  .quick-find:hover { border-color: var(--accent); color: var(--text); }
  .kbd { background: var(--card); border: 1px solid var(--border); border-radius: 4px; padding: 1px 5px; font-size: 11px; }
  .nav-group { display: flex; flex-direction: column; gap: 3px; }
  .nav-label { font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); padding: 6px 10px 2px; font-weight: 700; }
  .nav-btn {
    display: flex;
    align-items: center;
    justify-content: space-between;
    width: 100%;
    text-align: left;
    background: transparent;
    border: 1px solid transparent;
    color: var(--text);
    padding: 8px 10px;
    border-radius: 8px;
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    transition: background 0.12s, border-color 0.12s;
  }
  .nav-btn:hover { background: var(--accent-soft); }
  .nav-btn.active { background: var(--accent); color: #ffffff; font-weight: 600; }
  .nav-btn.active .pill { background: rgba(255, 255, 255, 0.22); color: #ffffff; }
  .pill { background: var(--card); color: var(--muted); border-radius: 999px; padding: 1px 7px; font-size: 11px; font-weight: 700; }
  .pill-priv { background: var(--bad-bg); color: var(--bad); }
  .main-shell { flex: 1; min-width: 0; display: flex; flex-direction: column; }
  .topbar {
    background: var(--bg-elev);
    border-bottom: 1px solid var(--border);
    padding: 12px 22px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
    position: sticky;
    top: 0;
    z-index: 20;
  }
  .topbar-title { font-size: 16px; font-weight: 700; }
  .content { padding: 18px 22px 48px; max-width: 1360px; width: 100%; margin: 0 auto; }
  .row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 14px; }
  .kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 12px; margin-bottom: 16px; }
  .kpi {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px 16px;
    cursor: pointer;
    box-shadow: var(--shadow);
    transition: transform 0.12s, border-color 0.12s;
  }
  .kpi:hover { transform: translateY(-1px); border-color: var(--accent); }
  .kpi-val { font-size: 24px; font-weight: 800; margin-top: 4px; }
  .kpi-lbl { font-size: 12px; color: var(--muted); }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px;
    margin-bottom: 16px;
    box-shadow: var(--shadow);
    min-width: 0;
    overflow-wrap: anywhere;
  }
  code, pre { overflow-wrap: anywhere; word-break: break-word; }
  .subcard {
    background: var(--subcard);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 13px 14px;
    margin-top: 12px;
  }
  .item-card {
    background: var(--subcard);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 11px 13px;
    margin-bottom: 9px;
  }
  .item-card:hover { border-color: var(--accent); }
  .dropzone {
    border: 2px dashed var(--border);
    border-radius: 12px;
    padding: 14px 16px;
    margin-bottom: 16px;
    background: var(--subcard);
    transition: border-color 0.15s, background 0.15s;
  }
  .dropzone.drag { border-color: var(--accent); background: var(--accent-soft); }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; margin-left: 4px; }
  .badge-high, .badge-verified { background: var(--ok-bg); color: var(--ok); }
  .badge-draft, .badge-needs_review, .badge-proposed { background: var(--warn-bg); color: var(--warn); }
  .badge-raw, .badge-auto { background: var(--accent-soft); color: var(--muted); }
  .badge-priv, .badge-rejected { background: var(--bad-bg); color: var(--bad); }
  .badge-old { background: var(--accent-soft); color: var(--muted); }
  .badge-vlm { background: var(--vlm-bg); color: var(--vlm); }
  .badge-tbl { background: var(--accent-soft); color: var(--accent); }
  .tag { display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 11px; background: var(--accent-soft); color: var(--text); border: 1px solid var(--border); margin-right: 4px; }
  .warn { background: var(--warn-bg); border: 1px solid var(--warn); color: var(--warn); padding: 10px 14px; border-radius: 10px; margin-bottom: 14px; font-size: 13px; }
  .okbanner { background: var(--ok-bg); border: 1px solid var(--ok); color: var(--ok); padding: 12px 16px; border-radius: 10px; margin-bottom: 14px; font-size: 13px; }
  input, select, textarea, button {
    background: var(--subcard);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 7px 11px;
    font-size: 13px;
  }
  button { background: var(--accent); border-color: var(--accent); color: #ffffff; cursor: pointer; font-weight: 600; }
  button:hover { background: var(--accent-hover); }
  button.sec { background: var(--subcard); border-color: var(--border); color: var(--text); }
  button.sec:hover { border-color: var(--accent); background: var(--accent-soft); }
  button.ok { background: #059669; border-color: #059669; color: #ffffff; padding: 5px 9px; font-size: 12px; }
  button.bad { background: #dc2626; border-color: #dc2626; color: #ffffff; padding: 5px 9px; font-size: 12px; }
  button.mini { padding: 4px 8px; font-size: 12px; }
  pre, code { background: var(--code-bg); border-radius: 6px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  pre { padding: 12px; overflow-x: auto; font-size: 12px; white-space: pre-wrap; border: 1px solid var(--border); }
  code { padding: 1px 5px; font-size: 12px; }
  .md-view { background: var(--code-bg); padding: 16px; border-radius: 10px; border: 1px solid var(--border); max-height: 540px; overflow-y: auto; line-height: 1.6; }
  .md-view h1, .md-view h2, .md-view h3, .md-view h4 { color: var(--accent); margin: 12px 0 6px; }
  .md-view table, table.data-tbl { border-collapse: collapse; width: 100%; margin: 10px 0; font-size: 13px; }
  .md-view th, .md-view td, table.data-tbl th, table.data-tbl td { border: 1px solid var(--border); padding: 6px 8px; text-align: left; }
  .md-view th, table.data-tbl th { background: var(--card); }
  .doc-item { border-bottom: 1px solid var(--border); padding: 10px 8px; cursor: pointer; border-radius: 8px; }
  .doc-item:hover { background: var(--accent-soft); }
  .muted { color: var(--muted); font-size: 13px; }
  .tag-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; padding: 7px 0; border-bottom: 1px solid var(--border); flex-wrap: wrap; }
  a.btn-link { color: var(--accent); text-decoration: none; font-size: 12px; padding: 5px 10px; border: 1px solid var(--border); border-radius: 8px; background: var(--subcard); display: inline-block; font-weight: 600; }
  a.btn-link:hover { border-color: var(--accent); background: var(--accent-soft); }
  img.vlm-shot { max-width: 100%; border: 1px solid var(--border); border-radius: 8px; margin-top: 8px; }
  mark.hl { background: #f59e0b; color: #0f172a; padding: 0 3px; border-radius: 3px; font-weight: 700; }
  .tag-chip { cursor: pointer; text-decoration: underline dotted var(--accent); }
  .toast-stack { position: fixed; right: 18px; bottom: 18px; z-index: 999; display: flex; flex-direction: column; gap: 8px; max-width: 420px; }
  .toast { background: var(--card); border: 1px solid var(--border); border-left: 4px solid var(--accent); color: var(--text); padding: 10px 14px; border-radius: 10px; box-shadow: var(--shadow); font-size: 13px; }
  .toast.ok { border-left-color: var(--ok); }
  .toast.err { border-left-color: var(--bad); }
  .toast.warn { border-left-color: var(--warn); }
  .graph-stage { background: var(--code-bg); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; position: relative; }
  @media (max-width: 880px) {
    body { flex-direction: column; }
    .sidebar { width: 100%; height: auto; position: static; }
  }
</style>
</head>
<body>
<aside class="sidebar">
  <div class="brand" onclick="showTab('overview')">
    <svg width="32" height="32" viewBox="0 0 32 32" fill="none" aria-label="DocVault">
      <rect width="32" height="32" rx="8" fill="#2563eb"/>
      <path d="M9 8.5C9 7.67 9.67 7 10.5 7H19L23 11V23.5C23 24.33 22.33 25 21.5 25H10.5C9.67 25 9 24.33 9 23.5V8.5Z" fill="#0f172a" stroke="#93c5fd" stroke-width="1.5"/>
      <path d="M18.5 7V11.5H23" stroke="#93c5fd" stroke-width="1.5"/>
      <circle cx="16" cy="17.5" r="3" fill="#38bdf8"/>
      <path d="M16 14.5V12.5M16 22.5V20.5M13 17.5H11M21 17.5H19" stroke="#38bdf8" stroke-width="1.3" stroke-linecap="round"/>
    </svg>
    <div>
      <div class="brand-title">DocVault</div>
      <div class="brand-sub">Portable Document &amp; Memory Harness</div>
    </div>
  </div>

  <div class="quick-find" onclick="showTab('search'); setTimeout(() => document.getElementById('searchQuery').focus(), 40)">
    <span>Быстрый поиск...</span>
    <span class="kbd">⌘K</span>
  </div>

  <div class="nav-group">
    <div class="nav-label">Рабочее пространство</div>
    <button id="tabbtn-overview" class="nav-btn active" onclick="showTab('overview')"><span>Обзор</span></button>
    <button id="tabbtn-docs" class="nav-btn" onclick="showTab('docs')"><span>Документы</span><span id="navCountDocs" class="pill">0</span></button>
    <button id="tabbtn-private" class="nav-btn" onclick="showTab('private')"><span>Личное (local_only)</span><span id="navCountPrivate" class="pill pill-priv">0</span></button>
    <button id="tabbtn-graph" class="nav-btn" onclick="showTab('graph')"><span>Граф связей</span><span id="navCountGraph" class="pill">0</span></button>
    <button id="tabbtn-memory" class="nav-btn" onclick="showTab('memory')"><span>Общая память</span><span id="navCountMemory" class="pill">0</span></button>
    <button id="tabbtn-events" class="nav-btn" onclick="showTab('events')"><span>Встречи и Заметки</span><span id="navCountEvents" class="pill">0</span></button>
  </div>

  <div class="nav-group">
    <div class="nav-label">Инструменты</div>
    <button id="tabbtn-search" class="nav-btn" onclick="showTab('search')"><span>Поиск (Точный / Смысл / Дата)</span></button>
    <button id="tabbtn-tags" class="nav-btn" onclick="showTab('tags')"><span>Теги и правила</span><span id="navCountTags" class="pill">0</span></button>
    <button id="tabbtn-chat" class="nav-btn" onclick="showTab('chat')"><span>Локальный чат</span></button>
    <button id="tabbtn-quarantine" class="nav-btn" onclick="showTab('quarantine')"><span>Карантин</span><span id="qBadge" class="pill">0</span></button>
    <button id="tabbtn-history" class="nav-btn" onclick="showTab('history')"><span>История и Логи</span></button>
    <button id="tabbtn-connect" class="nav-btn" onclick="showTab('connect')"><span>Подключить MCP</span></button>
  </div>

  <div class="muted" id="sidebarStats" style="margin-top:auto; padding:8px; border-top:1px solid var(--border); font-size:11px;">Загрузка...</div>
</aside>

<div class="main-shell">
  <header class="topbar">
    <div>
      <div id="pageTitle" class="topbar-title">Обзор DocVault</div>
      <div id="stats" class="muted">Загрузка статистики...</div>
    </div>
    <div class="row">
      <a class="btn-link" href="/api/export/registry.xlsx" download="docvault_registry.xlsx">Реестр .xlsx</a>
      <a class="btn-link" href="/api/export/registry.csv" download="docvault_registry.csv">Реестр .csv</a>
      <button class="sec mini" onclick="exportObsidian()">Граф Obsidian</button>
      <button class="sec mini" onclick="checkIntegrity()">Целостность</button>
      <button class="sec mini" onclick="runBackup()">Бэкап БД</button>
      <button class="bad mini" onclick="safeEject()">Извлечь флешку</button>
      <label class="muted">LLM:</label>
      <select id="profileSelect" onchange="switchProfile()"></select>
      <button id="themeBtn" class="sec mini" onclick="toggleTheme()" title="Переключить тему">☀️</button>
    </div>
  </header>

  <main class="content">
    <div id="banner" class="warn" style="display:none;"></div>
    <div id="ejectBanner" class="okbanner" style="display:none;"></div>

    <div id="dropZone" class="dropzone">
      <div class="row">
        <input type="file" id="fileInput" multiple />
        <select id="uploadTopic"><option value="">Автосортировка по теме</option></select>
        <label class="muted" title="Скрыть от облачных AI-агентов через MCP; видно только в DocVault UI и оффлайн-MCP"><input type="checkbox" id="uploadPrivate" /> Личный (local_only)</label>
        <button onclick="uploadSelectedFiles()">Загрузить файлы</button>
        <button class="sec" onclick="scanInboxes()">Сканировать INBOX</button>
        <span id="uploadStatus" class="muted">Перетащите PDF / Office / .xls / .rtf / .ics / EML / ZIP или кладите в INBOX_DROP_HERE/ (_PRIVATE/ для личных)</span>
      </div>
    </div>

    <section id="tab-overview">
      <div id="kpiGrid" class="kpi-grid"></div>
      <div class="grid-2">
        <div class="card">
          <div class="row" style="justify-content:space-between; margin-bottom:8px;">
            <strong>Ближайшие визиты и дедлайны</strong>
            <button class="sec mini" onclick="showTab('events')">Все события →</button>
          </div>
          <div id="ovEvents"></div>
        </div>
        <div class="card">
          <div class="row" style="justify-content:space-between; margin-bottom:8px;">
            <strong>Свежая память</strong>
            <button class="sec mini" onclick="showTab('memory')">Вся память →</button>
          </div>
          <div id="ovMemory"></div>
        </div>
      </div>
      <div class="grid-2">
        <div class="card">
          <div class="row" style="justify-content:space-between; margin-bottom:8px;">
            <strong>Ожидают глубокого анализа / недавние документы</strong>
            <button class="sec mini" onclick="showTab('docs')">Все документы →</button>
          </div>
          <div id="ovDocs"></div>
        </div>
        <div class="card">
          <div class="row" style="justify-content:space-between; margin-bottom:8px;">
            <strong>Хранилище, оригиналы и приватность</strong>
            <button class="sec mini" onclick="showTab('private')">Личный раздел →</button>
          </div>
          <div id="ovPaths" class="muted"></div>
        </div>
      </div>
    </section>

    <section id="tab-docs" class="card" style="display:none;">
      <div class="row" style="margin-bottom: 12px;">
        <select id="topicFilter" onchange="loadDocs()"><option value="">Все темы</option></select>
        <select id="docPrivacyFilter" onchange="loadDocs()">
          <option value="">Любая приватность</option>
          <option value="standard">Только обычные (standard)</option>
          <option value="local_only">Только личные (local_only)</option>
        </select>
        <input id="docTextFilter" oninput="renderDocsList()" placeholder="Фильтр по имени файла или описанию..." style="flex:1; min-width:200px;" />
        <button class="sec" onclick="loadDocs()">Обновить</button>
      </div>
      <div id="docsList"></div>
      <div id="docDetail" style="margin-top:16px;"></div>
    </section>

    <section id="tab-private" style="display:none;">
      <div class="card">
        <div class="row" style="justify-content:space-between;">
          <div>
            <h3 style="margin:0 0 4px;">Личное пространство (<code>local_only</code>)</h3>
            <div id="privStatusLine" class="muted">Загрузка статуса защиты...</div>
          </div>
          <div class="row">
            <button class="sec mini" onclick="document.getElementById('uploadPrivate').checked=true; document.getElementById('fileInput').click()">+ Загрузить личный файл</button>
            <button class="sec mini" onclick="loadPrivateVault()">Обновить</button>
          </div>
        </div>
      </div>
      <div class="grid-2">
        <div class="card">
          <strong>Приватные документы (<code>local_only</code>)</strong>
          <div id="privDocsList" style="margin-top:10px;"></div>
        </div>
        <div class="card">
          <strong>Личная память (<code>local_only</code>)</strong>
          <div class="row" style="margin:8px 0;">
            <input id="privMemTopic" placeholder="Тема" value="Личное" style="width:120px;" />
            <input id="privMemFact" placeholder="Добавить личный факт..." style="flex:1;" />
            <button class="mini" onclick="savePrivateMemory()">Сохранить</button>
          </div>
          <div id="privMemList"></div>
        </div>
      </div>
      <div class="card">
        <strong>Личные визиты, заметки и дедлайны (<code>local_only</code>)</strong>
        <div id="privEventsList" style="margin-top:10px;"></div>
      </div>
    </section>

    <section id="tab-graph" class="card" style="display:none;">
      <div class="row" style="justify-content:space-between; margin-bottom:10px;">
        <div class="row">
          <select id="graphTopicFilter" onchange="loadGraph()"><option value="">Все темы</option></select>
          <select id="graphRelFilter" onchange="loadGraph()"><option value="">Все типы связей</option></select>
          <button class="sec mini" onclick="loadGraph()">Обновить</button>
          <button class="mini" onclick="rebuildSemanticRelations()">Пересчитать смысловые связи</button>
        </div>
        <div class="row">
          <button class="sec mini" onclick="graphZoom(1.2)">+ Зум</button>
          <button class="sec mini" onclick="graphZoom(0.83)">− Зум</button>
          <button class="sec mini" onclick="graphReset()">Сброс</button>
          <span id="graphStats" class="muted">Загрузка графа...</span>
        </div>
      </div>
      <div id="graphLegend" class="row muted" style="margin-bottom:8px; font-size:12px;"></div>
      <div class="graph-stage">
        <svg id="graphSvg" viewBox="0 0 960 520" style="width:100%; height:480px; display:block; cursor:grab;"></svg>
      </div>
      <div id="graphNodeDetail" class="subcard" style="margin-top:12px;">
        <span class="muted">Нажмите на любой узел графа (или перетащите поле мышкой / крутите колёсико для зума), чтобы увидеть связи, память, события и открыть оригинал.</span>
      </div>
      <div class="subcard" style="margin-top:10px;">
        <strong>Связи между документами (<span id="graphEdgesCount">0</span>):</strong>
        <div id="graphEdgesList" class="muted" style="max-height:220px; overflow-y:auto; margin-top:6px;"></div>
      </div>
    </section>

    <section id="tab-memory" class="card" style="display:none;">
      <div class="subcard" style="margin-top:0; margin-bottom:12px;">
        <strong>+ Новая запись в общую память</strong>
        <div class="row" style="margin-top:8px;">
          <input id="memTopic" placeholder="Тема" style="width:140px;" />
          <select id="memDocSelect" style="max-width:220px;"><option value="">Без привязки к файлу</option></select>
          <input id="memFact" placeholder="Факт, решение, договорённость, реквизит..." style="flex:1; min-width:220px;" />
          <label class="muted"><input type="checkbox" id="memPrivate" /> Личное (local_only)</label>
          <button onclick="saveMemory()">Сохранить</button>
        </div>
      </div>
      <div class="row" style="margin-bottom:12px;">
        <input id="memSearchInput" placeholder="Поиск по памяти (смысл + текст)..." style="flex:1; min-width:200px;" />
        <select id="memFilterPrivacy" onchange="loadMemory()">
          <option value="">Вся память</option>
          <option value="standard">Только обычная</option>
          <option value="local_only">Только личная (local_only)</option>
        </select>
        <button class="sec" onclick="loadMemory()">Найти / Обновить</button>
      </div>
      <div id="memoryList"></div>
    </section>

    <section id="tab-events" class="card" style="display:none;">
      <div class="row" style="justify-content:space-between; margin-bottom:10px;">
        <h3 style="margin:0;">Встречи, визиты к врачу, дедлайны и быстрые заметки</h3>
        <a class="btn-link" href="/api/events/calendar.ics" download="docvault_events.ics">Скачать календарь (.ics)</a>
      </div>
      <div class="subcard">
        <strong>+ Запланировать визит / встречу / дедлайн:</strong>
        <div class="row" style="margin-top:8px;">
          <input id="evTitle" placeholder="Название (напр. Визит к Dr. Müller)" style="flex:1; min-width:200px;" />
          <input id="evDate" type="date" />
          <input id="evTime" placeholder="14:30" style="width:80px;" />
          <select id="evCategory">
            <option value="doctor">Врач</option>
            <option value="meeting">Встреча</option>
            <option value="deadline">Дедлайн</option>
            <option value="call">Звонок</option>
          </select>
          <input id="evPlace" placeholder="Адрес / клиника" style="width:170px;" />
          <select id="evDocSelect" style="max-width:200px;"><option value="">Без файла</option></select>
          <label class="muted"><input type="checkbox" id="evPrivate" /> Личное</label>
          <button onclick="addEvent()">Добавить событие</button>
        </div>
      </div>
      <div class="subcard">
        <strong>+ Быстрая заметка без файла (сразу индексируется и связывается):</strong>
        <div class="row" style="margin-top:8px;">
          <input id="qnTitle" placeholder="Заголовок заметки" style="width:200px;" />
          <input id="qnTopic" placeholder="Тема (напр. Медицина/Врачи)" value="Заметки" style="width:180px;" />
          <input id="qnContent" placeholder="Текст заметки, телефоны, назначения..." style="flex:1; min-width:220px;" />
          <label class="muted"><input type="checkbox" id="qnPrivate" /> Личное</label>
          <button onclick="createQuickNote()">Сохранить заметку</button>
        </div>
      </div>
      <div id="eventsList" style="margin-top:12px;"></div>
    </section>

    <section id="tab-search" class="card" style="display:none;">
      <div class="row" style="margin-bottom:10px;">
        <input id="searchQuery" style="flex:1; min-width:240px;" placeholder="Телефон (+7...), ИНН, IBAN, номер договора или смысловой запрос..." />
        <button onclick="runExact()">Точный поиск</button>
        <button class="sec" onclick="runHybrid()">Смысловой + Гибрид</button>
      </div>
      <div class="row" style="margin-bottom:12px;">
        <span class="muted">По датам:</span>
        <input id="searchDateFrom" type="date" />
        <span class="muted">—</span>
        <input id="searchDateTo" type="date" />
        <button class="sec mini" onclick="runByDate()">Найти по датам</button>
      </div>
      <div id="searchResults"></div>
    </section>

    <section id="tab-tags" class="card" style="display:none;">
      <div class="row" style="justify-content:space-between; margin-bottom:12px;">
        <h3 style="margin:0;">Динамические теги документов и таблиц</h3>
        <button onclick="recheckAllTags()">Перепроверить старые теги по архиву</button>
      </div>
      <div class="subcard">
        <strong>+ Новый тип тега (можно без Regex — по примеру или по колонкам таблиц):</strong>
        <div class="row" style="margin-top:8px;">
          <input id="newDefType" placeholder="Код (латиницей, напр. project_code)" style="width:180px;" />
          <input id="newDefLabel" placeholder="Название (напр. Код проекта)" style="width:170px;" />
          <input id="newDefExample" placeholder="Пример (напр. КД-2026-15)" style="width:170px;" />
          <input id="newDefRegex" placeholder="Regex (заполнится сам или вручную)" style="flex:1; min-width:170px;" />
          <input id="newDefHints" placeholder="Колонки таблиц (через запятую)" style="flex:1; min-width:170px;" />
          <label class="muted"><input type="checkbox" id="newDefLink" checked /> Связывать документы</label>
          <button class="sec" onclick="previewTagDef()">Предпросмотр</button>
          <button onclick="createTagDef()">Создать и просканировать</button>
        </div>
        <div id="tagDefStatus" class="muted" style="margin-top:8px;"></div>
        <div id="tagPreviewBox" class="muted" style="margin-top:6px;"></div>
      </div>
      <div class="subcard">
        <strong>Активные правила тегов:</strong>
        <div id="tagDefsList" class="muted" style="margin-top:6px;"></div>
      </div>
      <div class="subcard">
        <div class="row" style="margin-bottom:10px;">
          <strong>Проверка тегов:</strong>
          <select id="tagFilterStatus" onchange="loadAllTags()">
            <option value="">Все статусы</option>
            <option value="needs_review">Требуют проверки (needs_review)</option>
            <option value="auto">Авто (auto)</option>
            <option value="verified">Подтверждены (verified)</option>
            <option value="rejected">Отклонены (rejected)</option>
          </select>
          <select id="tagFilterType" onchange="loadAllTags()"><option value="">Все типы</option></select>
          <label class="muted"><input type="checkbox" id="tagOnlyTables" onchange="loadAllTags()" /> Только из таблиц</label>
          <button class="sec mini" onclick="loadAllTags()">Обновить</button>
        </div>
        <div id="allTagsList"></div>
      </div>
    </section>

    <section id="tab-chat" class="card" style="display:none;">
      <div class="row" style="margin-bottom:12px;">
        <input id="chatInput" style="flex:1;" placeholder="Задать вопрос локальной или подключённой LLM по документам..." />
        <button onclick="sendChat()">Спросить</button>
      </div>
      <div id="chatOutput"></div>
    </section>

    <section id="tab-quarantine" class="card" style="display:none;">
      <div class="row" style="justify-content:space-between; margin-bottom:12px;">
        <h3 style="margin:0;">Карантин (битые или запароленные файлы)</h3>
        <button class="sec mini" onclick="loadQuarantine()">Обновить</button>
      </div>
      <div id="quarantineList" class="muted">Загрузка...</div>
    </section>

    <section id="tab-history" class="card" style="display:none;">
      <div class="subcard" style="margin-top:0;">
        <div class="row" style="justify-content:space-between; margin-bottom:8px;">
          <strong>Журнал логов (<span id="logDirLabel">data/logs/</span>)</strong>
          <div class="row">
            <select id="logFileSelect" onchange="loadLogs()">
              <option value="harness.log">harness.log</option>
              <option value="install.log">install.log</option>
              <option value="llama_server.log">llama_server.log</option>
            </select>
            <button class="sec mini" onclick="loadLogs()">Обновить логи</button>
          </div>
        </div>
        <pre id="logsBox" style="max-height:240px; overflow-y:auto;">Загрузка логов...</pre>
      </div>
      <h4 style="margin:14px 0 8px;">Аудит-история БД</h4>
      <div id="historyList"></div>
    </section>

    <section id="tab-connect" class="card" style="display:none;">
      <h3 style="margin-top:0;">Подключение AI-агента к DocVault (MCP)</h3>
      <div id="connectBox" class="muted">Загрузка конфигурации...</div>
    </section>
  </main>
</div>

<div id="toastStack" class="toast-stack"></div>

<script>
const TAB_IDS = ['overview','docs','private','graph','memory','events','search','tags','chat','quarantine','history','connect'];
const TAB_TITLES = {
  overview: 'Обзор DocVault',
  docs: 'Документы, Оригиналы и Markdown',
  private: 'Личное пространство (local_only)',
  graph: 'Интерактивный граф связей',
  memory: 'Общая память между агентами',
  events: 'Встречи, визиты и быстрые заметки',
  search: 'Поиск (Точный / Смысл / Даты)',
  tags: 'Динамические теги и правила',
  chat: 'Локальный чат по архиву',
  quarantine: 'Карантин файлов',
  history: 'История аудита и логи',
  connect: 'Подключение агента (MCP)',
};
let CURRENT_DOC = null;
let CURRENT_MD_MODE = 'rendered';
let CURRENT_HL = '';
let CURRENT_FOCUS_PAGE = null;
let TOPICS_LIST = [];
let DOCS_CACHE = [];
let GRAPH_CACHE = { nodes: [], edges: [] };
let GRAPH_POS = {};
let GRAPH_SELECTED = null;
let GRAPH_VIEW = { x: 0, y: 0, w: 960, h: 520 };
let GRAPH_DRAG = null;

function esc(s) {
  return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function showToast(msg, kind = 'info') {
  const stack = document.getElementById('toastStack');
  if (!stack) return;
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.textContent = msg;
  stack.appendChild(el);
  setTimeout(() => el.remove(), 4200);
}
function applyTheme(theme) {
  document.documentElement.setAttribute('data-theme', theme);
  const btn = document.getElementById('themeBtn');
  if (btn) btn.textContent = theme === 'light' ? '🌙' : '☀️';
  try { localStorage.setItem('docvault_theme', theme); } catch (_) {}
}
function toggleTheme() {
  const cur = document.documentElement.getAttribute('data-theme') || 'dark';
  applyTheme(cur === 'light' ? 'dark' : 'light');
}
function badge(tier) {
  if (!tier) return '';
  if (tier.startsWith('high:')) return `<span class="badge badge-high">${esc(tier)}</span>`;
  if (tier.startsWith('draft:')) return `<span class="badge badge-draft">${esc(tier)} (упрощённая модель)</span>`;
  return `<span class="badge badge-raw">${esc(tier)}</span>`;
}
function tagStatusBadge(st) {
  const cls = 'badge-' + (st || 'auto');
  return `<span class="badge ${esc(cls)}">${esc(st || 'auto')}</span>`;
}
function extraBadges(d) {
  let out = '';
  if (d.privacy_level === 'local_only') out += `<span class="badge badge-priv">local_only</span>`;
  if (d.is_active === 0 || d.is_active === false) out += `<span class="badge badge-old">устарел</span>`;
  if (d.needs_vlm_pages_count > 0) out += `<span class="badge badge-vlm">VLM стр: ${d.needs_vlm_pages_count}</span>`;
  return out;
}
function docLinksBar(docId, pageNum) {
  if (!docId) return '';
  const pg = pageNum || 1;
  return `
    <span class="row" style="gap:6px; display:inline-flex;">
      <button class="sec mini" onclick="openDoc('${esc(docId)}', ${pageNum ? pg : 'null'})">Открыть${pageNum ? ' стр.' + pg : ''}</button>
      <a class="btn-link" href="/api/documents/${encodeURIComponent(docId)}/original?inline=1" target="_blank">Оригинал</a>
      <button class="sec mini" onclick="focusInGraph('${esc(docId)}')">В графе</button>
    </span>`;
}
function applyHighlight(escapedHtml) {
  if (!CURRENT_HL || CURRENT_HL.length < 2) return escapedHtml;
  const target = esc(CURRENT_HL).replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&');
  return escapedHtml.replace(new RegExp(target, 'gi'), m => `<mark class="hl">${m}</mark>`);
}
function renderSimpleMarkdown(md) {
  const lines = String(md || '').split(/\\r?\\n/);
  let html = '';
  let i = 0;
  const fmtInline = (txt) => applyHighlight(
    esc(txt).replace(/`([^`]+)`/g, '<code>$1</code>').replace(/\\*\\*([^*]+)\\*\\*/g, '<strong>$1</strong>')
  );
  while (i < lines.length) {
    const raw = lines[i];
    const trim = raw.trim();
    if (trim.startsWith('<!--')) {
      html += `<div class="muted" style="margin-top:10px; border-top:1px dashed var(--border); padding-top:6px;">${esc(trim.replace(/<!--|-->/g, '').trim())}</div>`;
      i++;
      continue;
    }
    if (trim.startsWith('|') && i + 1 < lines.length && /^\\|[\\s:\\-\\|]+\\|$/.test(lines[i+1].trim())) {
      const tblLines = [lines[i], lines[i+1]];
      let j = i + 2;
      while (j < lines.length && lines[j].trim().startsWith('|')) { tblLines.push(lines[j]); j++; }
      html += '<table><thead><tr>';
      tblLines[0].trim().replace(/^\\||\\|$/g, '').split('|').forEach(c => { html += `<th>${fmtInline(c.trim())}</th>`; });
      html += '</tr></thead><tbody>';
      for (let r = 2; r < tblLines.length; r++) {
        html += '<tr>';
        tblLines[r].trim().replace(/^\\||\\|$/g, '').split('|').forEach(c => { html += `<td>${fmtInline(c.trim())}</td>`; });
        html += '</tr>';
      }
      html += '</tbody></table>';
      i = j;
      continue;
    }
    const hm = trim.match(/^(#{1,4})\\s+(.*)$/);
    if (hm) {
      const lvl = hm[1].length;
      html += `<h${lvl}>${fmtInline(hm[2])}</h${lvl}>`;
      i++;
      continue;
    }
    if (trim.startsWith('- ')) {
      html += `<div style="padding-left:14px;">• ${fmtInline(trim.slice(2))}</div>`;
      i++;
      continue;
    }
    if (!trim) { html += '<div style="height:6px;"></div>'; i++; continue; }
    html += `<div>${fmtInline(raw)}</div>`;
    i++;
  }
  return html || '<div class="muted">Пустой Markdown</div>';
}
function showTab(name) {
  for (const t of TAB_IDS) {
    const sec = document.getElementById('tab-' + t);
    if (sec) sec.style.display = (t === name) ? 'block' : 'none';
    const btn = document.getElementById('tabbtn-' + t);
    if (btn) btn.classList.toggle('active', t === name);
  }
  const pt = document.getElementById('pageTitle');
  if (pt) pt.textContent = TAB_TITLES[name] || 'DocVault';
  if (name === 'overview') loadOverview();
  if (name === 'docs') loadDocs();
  if (name === 'private') loadPrivateVault();
  if (name === 'graph') loadGraph();
  if (name === 'tags') { loadTagDefs(); loadAllTags(); }
  if (name === 'quarantine') loadQuarantine();
  if (name === 'memory') loadMemory();
  if (name === 'events') loadEvents();
  if (name === 'history') loadHistory();
  if (name === 'connect') loadConnectInfo();
}
function populateDocSelects() {
  const opts = `<option value="">Без привязки к файлу</option>` +
    DOCS_CACHE.map(d => `<option value="${esc(d.doc_id)}">${esc(d.filename)} [${esc(d.topic)}]</option>`).join('');
  for (const id of ['memDocSelect', 'evDocSelect']) {
    const el = document.getElementById(id);
    if (el) {
      const prev = el.value;
      el.innerHTML = opts;
      el.value = prev;
    }
  }
}
async function loadStatus() {
  const s = await (await fetch('/api/status')).json();
  TOPICS_LIST = s.topics || [];
  const st = s.stats || {};
  document.getElementById('stats').innerText =
    `Документов: ${st.documents} | Личных: ${st.local_only_docs || 0} | Память: ${st.memories || 0} | События: ${st.events_planned || 0} | Связи: ${st.relations || 0}`;
  document.getElementById('sidebarStats').innerHTML =
    `Реранкер: <b>${s.reranker_enabled ? 'ВКЛ' : 'ВЫКЛ'}</b><br/>` +
    `Шифрование: <b>${s.encrypt_vault ? 'AES-256' : 'ВЫКЛ'}</b><br/>` +
    `MCP-защита: <b>${s.enforce_local_only_in_mcp ? 'cloud-safe' : 'открыто'}</b>`;
  const setTxt = (id, v) => { const el = document.getElementById(id); if (el) el.innerText = String(v ?? 0); };
  setTxt('navCountDocs', st.documents || 0);
  setTxt('navCountPrivate', st.local_only_docs || 0);
  setTxt('navCountGraph', st.relations || 0);
  setTxt('navCountMemory', st.memories || 0);
  setTxt('navCountEvents', st.events_planned || 0);
  setTxt('navCountTags', st.tags || 0);
  setTxt('qBadge', s.quarantine_count || 0);

  const sel = document.getElementById('profileSelect');
  sel.innerHTML = s.available_profiles.map(p => `<option value="${esc(p)}" ${p===s.active_profile?'selected':''}>${esc(p)}</option>`).join('');
  const tf = document.getElementById('topicFilter');
  if (tf) {
    const cur = tf.value;
    tf.innerHTML = `<option value="">Все темы</option>` + TOPICS_LIST.map(t => `<option value="${esc(t)}">${esc(t)}</option>`).join('');
    tf.value = cur;
  }
  const ut = document.getElementById('uploadTopic');
  if (ut) {
    const ucur = ut.value;
    ut.innerHTML = `<option value="">Автосортировка по теме</option>` + TOPICS_LIST.filter(t => t !== 'Без_темы').map(t => `<option value="${esc(t)}">${esc(t)}</option>`).join('');
    ut.value = ucur;
  }
  if (s.pending_inbox_files > 0) {
    document.getElementById('uploadStatus').innerText = `Во входящих папках ждут файлы: ${s.pending_inbox_files} шт. — нажмите «Сканировать INBOX».`;
  }
  const b = document.getElementById('banner');
  if (s.quality_warning) { b.style.display = 'block'; b.innerText = `[${s.quality_tier}] ${s.quality_warning}`; }
  else { b.style.display = 'none'; }
  window._STATUS_CACHE = s;
  return s;
}
async function loadOverview() {
  const [s, events, mems, docs] = await Promise.all([
    loadStatus(),
    fetch('/api/events?days_ahead=30').then(r => r.json()),
    fetch('/api/memory?limit=6').then(r => r.json()),
    fetch('/api/documents').then(r => r.json()),
  ]);
  DOCS_CACHE = docs;
  populateDocSelects();
  const st = s.stats || {};
  document.getElementById('kpiGrid').innerHTML = `
    <div class="kpi" onclick="showTab('docs')"><div class="kpi-lbl">Всего документов</div><div class="kpi-val">${st.documents || 0}</div></div>
    <div class="kpi" onclick="showTab('private')"><div class="kpi-lbl">Личные (local_only)</div><div class="kpi-val" style="color:var(--bad);">${st.local_only_docs || 0}</div></div>
    <div class="kpi" onclick="showTab('memory')"><div class="kpi-lbl">Факты памяти</div><div class="kpi-val" style="color:var(--cyan);">${st.memories || 0}</div></div>
    <div class="kpi" onclick="showTab('events')"><div class="kpi-lbl">Ближайшие визиты</div><div class="kpi-val" style="color:var(--ok);">${st.events_planned || 0}</div></div>
    <div class="kpi" onclick="showTab('graph')"><div class="kpi-lbl">Связи в графе</div><div class="kpi-val" style="color:var(--accent);">${st.relations || 0}</div></div>
  `;
  document.getElementById('ovEvents').innerHTML = (events || []).slice(0, 5).map(e => `
    <div class="item-card">
      <div class="row" style="justify-content:space-between;">
        <div><strong>${esc(e.event_date)} ${esc(e.event_time || '')}</strong> — ${esc(e.title)} <span class="tag">${esc(e.category)}</span> ${e.privacy_level === 'local_only' ? '<span class="badge badge-priv">local_only</span>' : ''}</div>
        ${docLinksBar(e.doc_id, null)}
      </div>
      ${e.location || e.person_or_org ? `<div class="muted" style="margin-top:4px;">${esc(e.person_or_org || '')} ${esc(e.location || '')}</div>` : ''}
    </div>
  `).join('') || '<div class="muted">Нет запланированных событий на ближайшие 30 дней.</div>';

  document.getElementById('ovMemory').innerHTML = (mems || []).slice(0, 5).map(m => `
    <div class="item-card">
      <div class="row" style="justify-content:space-between;">
        <div><strong>[${esc(m.topic)}]</strong> ${m.privacy_level === 'local_only' ? '<span class="badge badge-priv">local_only</span>' : ''} ${badge(m.quality_tier)}</div>
        ${docLinksBar(m.doc_id, null)}
      </div>
      <div style="margin-top:5px;">${esc(m.fact)}</div>
    </div>
  `).join('') || '<div class="muted">Память пока пуста.</div>';

  document.getElementById('ovDocs').innerHTML = (docs || []).slice(0, 6).map(d => `
    <div class="doc-item" onclick="openDoc('${esc(d.doc_id)}')">
      <div class="row" style="justify-content:space-between;">
        <div><strong>${esc(d.filename)}</strong> <span class="muted">· ${esc(d.topic)}</span> ${badge(d.quality_tier)} ${extraBadges(d)}</div>
        <a class="btn-link" onclick="event.stopPropagation()" href="/api/documents/${encodeURIComponent(d.doc_id)}/original?inline=1" target="_blank">Оригинал</a>
      </div>
      <div class="muted">${esc(d.summary || 'Ожидает анализа')}</div>
    </div>
  `).join('') || '<div class="muted">Архив пуст — загрузите файлы вверху.</div>';

  document.getElementById('ovPaths').innerHTML = `
    <div style="margin-bottom:6px;">• <strong>Обычный импорт:</strong> <code>${esc((s.inbox_dirs || []).join(' | '))}</code></div>
    <div style="margin-bottom:6px;">• <strong>Приватный импорт (сразу local_only):</strong> <code>${esc(s.private_inbox_dir || 'INBOX_DROP_HERE/_PRIVATE')}</code></div>
    <div style="margin-bottom:6px;">• <strong>Оригиналы (неприкосновенные):</strong> <code>${esc(s.originals_dir || 'data/originals')}</code></div>
    <div style="margin-bottom:6px;">• <strong>Отсортированный архив:</strong> <code>${esc(s.archive_dir || 'data/archive')}</code></div>
    <div>• <strong>Граф Obsidian:</strong> <code>${esc(s.obsidian_export_dir || 'data/obsidian_vault')}</code></div>
  `;
}
async function runBackup() {
  const res = await (await fetch('/api/backup', {method:'POST'})).json();
  showToast('WAL сброшен, бэкап создан: ' + res.backup_path, 'ok');
}
async function checkIntegrity() {
  const r = await (await fetch('/api/integrity')).json();
  showToast(
    `Целостность: ${r.ok ? 'OK' : 'ОШИБКА'} | Документов: ${r.documents} | Страниц: ${r.pages} | Потеряно файлов: ${(r.missing_files || []).length}`,
    r.ok ? 'ok' : 'err'
  );
}
async function exportObsidian() {
  const res = await (await fetch('/api/export/obsidian', {method:'POST'})).json();
  showToast(`Граф Obsidian обновлён: ${res.documents_exported} док., ${res.links_written} связей.`, 'ok');
}
async function scanInboxes() {
  const st = document.getElementById('uploadStatus');
  st.innerText = 'Сканирую INBOX_DROP_HERE/ (_PRIVATE/ включительно) и data/inbox/ ...';
  const res = await (await fetch('/api/inbox/scan', {method:'POST'})).json();
  st.innerText = `Готово: обработано файлов из INBOX: ${res.processed}.`;
  showToast(`INBOX отсканирован: ${res.processed} файл(ов)`, 'ok');
  await refreshAllViews();
}
async function safeEject() {
  if (!confirm('Сбросить WAL, сделать резервную копию и остановить сервер для безопасного извлечения флешки?')) return;
  const res = await (await fetch('/api/eject', {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({shutdown: true})
  })).json();
  const eb = document.getElementById('ejectBanner');
  eb.style.display = 'block';
  eb.innerText = res.message + ' Бэкап: ' + res.backup_path;
  showToast('Сервер подготовлен к извлечению флешки', 'ok');
}
async function switchProfile() {
  const profile = document.getElementById('profileSelect').value;
  await fetch('/api/profile', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({profile})});
  await loadStatus();
  showToast('Профиль LLM переключён: ' + profile, 'info');
}
async function refreshAllViews() {
  await loadStatus();
  await loadDocs();
  const active = TAB_IDS.find(t => {
    const el = document.getElementById('tab-' + t);
    return el && el.style.display !== 'none';
  });
  if (active === 'overview') await loadOverview();
  if (active === 'private') await loadPrivateVault();
  if (active === 'memory') await loadMemory();
  if (active === 'events') await loadEvents();
  if (active === 'graph') await loadGraph();
}
async function uploadFilesList(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return;
  const st = document.getElementById('uploadStatus');
  let ok = 0;
  const ut = document.getElementById('uploadTopic');
  const forcedTopic = ut ? ut.value : '';
  const privChk = document.getElementById('uploadPrivate');
  const isPrivate = !!(privChk && privChk.checked);
  for (let i = 0; i < files.length; i++) {
    st.innerText = `Разбор файла ${i + 1} из ${files.length}: ${files[i].name} ...`;
    const fd = new FormData();
    fd.append('file', files[i]);
    if (forcedTopic) fd.append('topic', forcedTopic);
    if (isPrivate) fd.append('privacy_level', 'local_only');
    const res = await (await fetch('/api/upload', {method:'POST', body: fd})).json();
    if (res.status === 'ingested' || res.status === 'zip_unpacked' || res.status === 'duplicate') ok++;
  }
  st.innerText = `Готово: обработано ${files.length} файл(ов), успешно: ${ok}.`;
  showToast(`Загружено файлов: ${ok} из ${files.length}`, 'ok');
  await refreshAllViews();
}
function uploadSelectedFiles() {
  uploadFilesList(document.getElementById('fileInput').files);
}
(function setupDropZone() {
  const dz = document.getElementById('dropZone');
  dz.addEventListener('dragover', e => { e.preventDefault(); dz.classList.add('drag'); });
  dz.addEventListener('dragleave', () => dz.classList.remove('drag'));
  dz.addEventListener('drop', e => {
    e.preventDefault();
    dz.classList.remove('drag');
    uploadFilesList(e.dataTransfer.files);
  });
})();
async function loadDocs() {
  const topic = document.getElementById('topicFilter') ? document.getElementById('topicFilter').value : '';
  const priv = document.getElementById('docPrivacyFilter') ? document.getElementById('docPrivacyFilter').value : '';
  const docs = await (await fetch('/api/documents?topic=' + encodeURIComponent(topic) + '&privacy=' + encodeURIComponent(priv))).json();
  DOCS_CACHE = docs;
  populateDocSelects();
  renderDocsList();
}
function renderDocsList() {
  const q = (document.getElementById('docTextFilter') ? document.getElementById('docTextFilter').value : '').trim().toLowerCase();
  const list = q ? DOCS_CACHE.filter(d => (d.filename + ' ' + (d.summary || '') + ' ' + (d.original_filename || '')).toLowerCase().includes(q)) : DOCS_CACHE;
  const box = document.getElementById('docsList');
  if (!box) return;
  box.innerHTML = list.map(d => `
    <div class="doc-item" onclick="CURRENT_HL=''; viewDoc('${esc(d.doc_id)}')">
      <div class="row" style="justify-content:space-between;">
        <div><strong>${esc(d.filename)}</strong> — <span class="muted">${esc(d.topic)} · ${d.page_count} стр.</span> ${badge(d.quality_tier)} ${extraBadges(d)}</div>
        <div class="row" onclick="event.stopPropagation()">
          <a class="btn-link" href="/api/documents/${encodeURIComponent(d.doc_id)}/original?inline=1" target="_blank">Оригинал</a>
          <button class="sec mini" onclick="focusInGraph('${esc(d.doc_id)}')">В графе</button>
        </div>
      </div>
      <div class="muted">${esc(d.summary || '')}</div>
    </div>
  `).join('') || '<div class="muted">Документы по выбранному фильтру не найдены.</div>';
}
async function togglePrivacy(docId, currentLevel) {
  const next = currentLevel === 'local_only' ? 'standard' : 'local_only';
  await fetch(`/api/documents/${encodeURIComponent(docId)}/privacy`, {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({privacy_level: next})
  });
  showToast(`Приватность изменена на ${next}`, 'ok');
  await refreshAllViews();
  await viewDoc(docId);
}
async function saveDocMetadata(docId) {
  const topic = document.getElementById('editDocTopic').value;
  const summary = document.getElementById('editDocSummary').value;
  await fetch(`/api/documents/${encodeURIComponent(docId)}/metadata`, {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({topic, summary})
  });
  showToast('Паспорт документа сохранён', 'ok');
  await refreshAllViews();
  await viewDoc(docId);
}
async function savePageMarkdown(docId, pageNum) {
  const txt = document.getElementById(`pageMdEdit_${pageNum}`).value;
  const r = await fetch(`/api/documents/${encodeURIComponent(docId)}/pages/${pageNum}/markdown`, {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({markdown_text: txt, clear_vlm_flag: true})
  });
  const data = await r.json();
  if (data.ok) {
    showToast(`Страница ${pageNum} переиндексирована`, 'ok');
    await loadStatus();
    await viewDoc(docId, pageNum);
  }
}
function setMdMode(mode) {
  CURRENT_MD_MODE = mode;
  renderDocMarkdownBox();
}
function focusTagInDoc(val) {
  CURRENT_HL = val;
  CURRENT_MD_MODE = 'rendered';
  renderDocMarkdownBox();
  document.getElementById('searchQuery').value = val;
}
function renderDocMarkdownBox() {
  const box = document.getElementById('mdContentBox');
  if (!box || !CURRENT_DOC) return;
  if (CURRENT_MD_MODE === 'raw') {
    box.innerHTML = `<pre style="max-height:520px; overflow-y:auto;">${esc(CURRENT_DOC.full_markdown || '')}</pre>`;
  } else if (CURRENT_MD_MODE === 'pages') {
    const pages = CURRENT_DOC.pages || [];
    box.innerHTML = pages.map(p => `
      <div class="subcard" id="pageCard_${p.page_num}" style="${p.page_num === CURRENT_FOCUS_PAGE ? 'outline: 2px solid var(--accent);' : ''}">
        <div class="row" style="justify-content:space-between;">
          <div><strong>Страница ${p.page_num}</strong> ${p.needs_vlm_ocr ? '<span class="badge badge-vlm">needs_vlm_ocr (сложный скан)</span>' : ''}</div>
          <button class="sec mini" onclick="togglePageRender('${esc(CURRENT_DOC.doc_id)}', ${p.page_num})">Показать скан страницы (PNG)</button>
        </div>
        <div class="md-view" style="margin-top:6px;">${renderSimpleMarkdown(p.text)}</div>
        <div id="pageRenderBox_${p.page_num}">${p.screenshot_url ? `<div><img class="vlm-shot" src="${esc(p.screenshot_url)}" alt="Page ${p.page_num}" /></div>` : ''}</div>
        <details style="margin-top:8px;">
          <summary class="muted" style="cursor:pointer;">✎ Расшифровать / исправить текст страницы ${p.page_num}</summary>
          <textarea id="pageMdEdit_${p.page_num}" rows="6" style="width:100%; margin-top:6px;">${esc(p.text)}</textarea>
          <button class="ok" style="margin-top:6px;" onclick="savePageMarkdown('${esc(CURRENT_DOC.doc_id)}', ${p.page_num})">Сохранить текст и переиндексировать</button>
        </details>
      </div>
    `).join('') || '<div class="muted">Нет страниц</div>';
  } else {
    box.innerHTML = `<div class="md-view">${renderSimpleMarkdown(CURRENT_DOC.full_markdown || '')}</div>`;
  }
}
function togglePageRender(docId, pageNum) {
  const holder = document.getElementById(`pageRenderBox_${pageNum}`);
  if (!holder) return;
  if (holder.innerHTML.trim()) {
    holder.innerHTML = '';
    return;
  }
  const url = `/api/documents/${encodeURIComponent(docId)}/pages/${pageNum}/render`;
  holder.innerHTML = `<div><img class="vlm-shot" src="${url}" alt="Page ${pageNum}" onerror="this.parentElement.innerHTML='<div class=muted>PNG доступен только для PDF и изображений</div>'" /></div>`;
}
function openDoc(id, page) {
  showTab('docs');
  CURRENT_HL = '';
  viewDoc(id, page || null);
}
async function copyDocMarkdown() {
  if (!CURRENT_DOC) return;
  await navigator.clipboard.writeText(CURRENT_DOC.full_markdown || '');
  showToast('Markdown скопирован в буфер обмена', 'ok');
}
function copyText(txt) {
  navigator.clipboard.writeText(txt);
  showToast('Скопировано в буфер обмена', 'ok');
}
async function addDocMemory(docId, topicDefault) {
  const fact = (document.getElementById('docMemFact').value || '').trim();
  if (!fact) return;
  const priv = !!(document.getElementById('docMemPriv') && document.getElementById('docMemPriv').checked);
  await fetch('/api/memory', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ topic: topicDefault || 'Документ', fact, doc_id: docId, privacy_level: priv ? 'local_only' : 'standard' })
  });
  showToast('Факт памяти привязан к документу', 'ok');
  await loadStatus();
  await viewDoc(docId);
}
async function reviewTagAction(tagId, status, curVal, reloadDoc) {
  let newVal = null;
  if (status === 'edit') {
    const entered = prompt('Исправить значение тега:', curVal || '');
    if (entered === null || !entered.trim()) return;
    status = 'verified';
    newVal = entered.trim();
  }
  await fetch(`/api/tags/${tagId}/review`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({status, new_value: newVal})
  });
  await loadStatus();
  if (reloadDoc && CURRENT_DOC) await viewDoc(CURRENT_DOC.doc_id);
  else await loadAllTags();
}
async function verifyAllDocTags(docId) {
  await fetch(`/api/documents/${encodeURIComponent(docId)}/tags/verify-all`, {method: 'POST'});
  showToast('Все теги документа подтверждены', 'ok');
  await loadStatus();
  await viewDoc(docId);
}
async function addDocTag(docId) {
  const tag_type = document.getElementById('addTagType').value.trim();
  const value = document.getElementById('addTagVal').value.trim();
  const table_idx = parseInt(document.getElementById('addTagTbl').value || '0', 10) || 0;
  if (!tag_type || !value) return;
  await fetch(`/api/documents/${encodeURIComponent(docId)}/tags`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({tag_type, value, label: tag_type, table_idx, status: 'verified'})
  });
  await loadStatus();
  await viewDoc(docId);
}
async function viewDoc(id, focusPage = null) {
  const d = await (await fetch('/api/documents/' + encodeURIComponent(id))).json();
  CURRENT_DOC = d;
  CURRENT_FOCUS_PAGE = focusPage ? (parseInt(focusPage, 10) || null) : null;
  if (CURRENT_FOCUS_PAGE) CURRENT_MD_MODE = 'pages';

  const memsHtml = (d.memories || []).map(m => `
    <div class="item-card">
      <div class="row" style="justify-content:space-between;">
        <div><strong>[${esc(m.topic)}]</strong> ${m.privacy_level === 'local_only' ? '<span class="badge badge-priv">local_only</span>' : ''} ${badge(m.quality_tier)} <span class="muted">${esc(m.created_at)}</span></div>
        <button class="bad mini" onclick="deleteMemory(${m.id}, true)">✕</button>
      </div>
      <div style="margin-top:4px;">${esc(m.fact)}</div>
    </div>
  `).join('') || '<div class="muted">По этому документу ещё нет фактов памяти.</div>';

  const evsHtml = (d.events || []).map(e => `
    <div class="item-card">
      <strong>${esc(e.event_date)} ${esc(e.event_time || '')}</strong> — ${esc(e.title)}
      <span class="tag">${esc(e.category)}</span>
      ${e.privacy_level === 'local_only' ? '<span class="badge badge-priv">local_only</span>' : ''}
      ${e.location ? `<div class="muted">${esc(e.location)}</div>` : ''}
    </div>
  `).join('') || '<div class="muted">Связанных визитов/дедлайнов нет.</div>';

  const tagsHtml = (d.tags || []).map(t => `
    <div class="tag-row">
      <div>
        <strong>${esc(t.label || t.tag_type)}</strong> (<code>${esc(t.tag_type)}</code>):
        <code class="tag-chip" title="Подсветить в Markdown" onclick="focusTagInDoc('${esc(t.value)}')">${esc(t.value)}</code>
        <span class="muted">стр.${t.page_num}${t.table_idx > 0 ? ` <span class="badge badge-tbl">Табл. #${t.table_idx}</span>` : ''}</span>
        ${tagStatusBadge(t.status)}
      </div>
      <div class="row">
        <button class="ok" onclick="reviewTagAction(${t.id}, 'verified', '${esc(t.value)}', true)">✓ Подтв.</button>
        <button class="sec mini" onclick="reviewTagAction(${t.id}, 'edit', '${esc(t.value)}', true)">✎ Править</button>
        <button class="bad" onclick="reviewTagAction(${t.id}, 'rejected', '${esc(t.value)}', true)">✕ Откл.</button>
      </div>
    </div>
  `).join('') || '<div class="muted">Теги не найдены</div>';

  const tbls = (d.tables || []).map(t => `
    <div class="subcard">
      <div class="row" style="justify-content:space-between;">
        <strong>Таблица #${t.table_idx} (стр.${t.page_num}, ${t.row_count}×${t.col_count})</strong>
        <a class="btn-link" href="/api/documents/${encodeURIComponent(d.doc_id)}/tables/${t.table_idx}/csv?page_num=${t.page_num}" download="table_${t.table_idx}.csv">Скачать CSV</a>
      </div>
      <div class="md-view" style="margin-top:8px; max-height:280px;">${renderSimpleMarkdown(t.markdown)}</div>
    </div>
  `).join('') || '<div class="muted">Таблиц нет</div>';

  const topicOpts = (TOPICS_LIST.length ? TOPICS_LIST : [d.topic]).map(t => `<option value="${esc(t)}" ${t===d.topic?'selected':''}>${esc(t)}</option>`).join('');

  const relHtml = (d.relations || []).map(r => `
    <span class="tag" style="cursor:pointer;" onclick="openDoc('${esc(r.doc_id)}')">
      <b>${esc(r.relation_type)}</b> → ${esc(r.filename)} <span class="muted">(${esc(r.shared_value)})</span>
    </span>
  `).join('') || '<span class="muted">Связей пока нет — нажмите «Пересчитать смысловые связи» на вкладке Граф</span>';

  const deepUrl = `${window.location.origin}/?doc=${encodeURIComponent(d.doc_id)}&page=${CURRENT_FOCUS_PAGE || 1}`;

  document.getElementById('docDetail').innerHTML = `
    <div class="card" style="margin-top:12px;">
      <div class="row" style="justify-content:space-between;">
        <h3 style="margin:0;">${esc(d.filename)} ${badge(d.quality_tier)} ${extraBadges(d)}</h3>
        <div class="row">
          <a class="btn-link" href="/api/documents/${encodeURIComponent(d.doc_id)}/original?inline=1" target="_blank">Открыть оригинал</a>
          <a class="btn-link" href="/api/documents/${encodeURIComponent(d.doc_id)}/original" download="${esc(d.original_filename || d.filename)}">Скачать</a>
          <button class="sec mini" onclick="focusInGraph('${esc(d.doc_id)}')">Показать в графе</button>
          <button class="sec mini" onclick="copyText('${esc(deepUrl)}')">Ссылка-доказательство</button>
          <button class="${d.privacy_level === 'local_only' ? 'bad mini' : 'sec mini'}" onclick="togglePrivacy('${esc(d.doc_id)}', '${esc(d.privacy_level)}')">
            ${d.privacy_level === 'local_only' ? 'Снять local_only' : 'Сделать local_only'}
          </button>
        </div>
      </div>
      ${d.quality_warning ? `<div class="warn" style="margin-top:10px;">${esc(d.quality_warning)}</div>` : ''}
      <div class="muted" style="margin-top:8px;">
        <strong>Оригинал:</strong> <code>${esc(d.original_filename || d.filename)}</code> ·
        <strong>Архив:</strong> <code>${esc(d.archive_path)}</code> ·
        <strong>Markdown:</strong> <code>${esc(d.md_path)}</code>
      </div>
      <div style="margin-top:8px;"><strong>Связи документа (${(d.relations || []).length}):</strong> ${relHtml}</div>
      ${d.superseded_by ? `<div class="warn">Устаревшая версия. Заменён на doc_id: ${esc(d.superseded_by)}</div>` : ''}

      <div class="subcard">
        <div class="row">
          <label class="muted">Тема:</label>
          <select id="editDocTopic">${topicOpts}</select>
          <input id="editDocSummary" value="${esc(d.summary)}" style="flex:1; min-width:240px;" />
          <button class="mini" onclick="saveDocMetadata('${esc(d.doc_id)}')">Сохранить паспорт</button>
        </div>
      </div>

      <div class="grid-2">
        <div class="subcard">
          <strong>Память по документу (${(d.memories || []).length})</strong>
          <div class="row" style="margin:8px 0;">
            <input id="docMemFact" placeholder="Добавить факт в память к этому документу..." style="flex:1;" />
            <label class="muted"><input type="checkbox" id="docMemPriv" ${d.privacy_level === 'local_only' ? 'checked' : ''} /> Личное</label>
            <button class="mini" onclick="addDocMemory('${esc(d.doc_id)}', '${esc(d.topic)}')">+ Память</button>
          </div>
          ${memsHtml}
        </div>
        <div class="subcard">
          <strong>Связанные визиты и события (${(d.events || []).length})</strong>
          <div style="margin-top:8px;">${evsHtml}</div>
        </div>
      </div>

      <div class="subcard">
        <div class="row" style="justify-content:space-between; margin-bottom:8px;">
          <strong>Просмотр Markdown</strong>
          <div class="row">
            <button class="sec mini" onclick="setMdMode('rendered')">Форматированный</button>
            <button class="sec mini" onclick="setMdMode('raw')">Исходный .md</button>
            <button class="sec mini" onclick="setMdMode('pages')">По страницам + PNG + VLM</button>
            <button class="sec mini" onclick="copyDocMarkdown()">Копировать .md</button>
            <a class="btn-link" href="/api/documents/${encodeURIComponent(d.doc_id)}/markdown/raw" target="_blank">Скачать .md</a>
          </div>
        </div>
        <div id="mdContentBox"></div>
      </div>

      <div class="subcard">
        <div class="row" style="justify-content:space-between;">
          <strong>Теги документа и таблиц (${(d.tags || []).length}):</strong>
          <button class="ok" onclick="verifyAllDocTags('${esc(d.doc_id)}')">✓ Подтвердить все теги</button>
        </div>
        <div class="row" style="margin:8px 0;">
          <input id="addTagType" placeholder="Тип тега (напр. project_code)" style="width:180px;" />
          <input id="addTagVal" placeholder="Значение" style="flex:1;" />
          <input id="addTagTbl" type="number" min="0" value="0" title="0 = документ, >=1 = таблица" style="width:70px;" />
          <button class="mini" onclick="addDocTag('${esc(d.doc_id)}')">+ Добавить тег</button>
        </div>
        ${tagsHtml}
      </div>

      <div class="subcard"><strong>Таблицы (${(d.tables || []).length}):</strong>${tbls}</div>
    </div>`;
  renderDocMarkdownBox();
  if (CURRENT_FOCUS_PAGE) {
    const pc = document.getElementById(`pageCard_${CURRENT_FOCUS_PAGE}`);
    if (pc) pc.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }
}
async function loadPrivateVault() {
  const [st, docs, mems, evs] = await Promise.all([
    loadStatus(),
    fetch('/api/documents?privacy=local_only').then(r => r.json()),
    fetch('/api/memory?privacy=local_only&limit=100').then(r => r.json()),
    fetch('/api/events?privacy=local_only&include_past=true').then(r => r.json()),
  ]);
  document.getElementById('privStatusLine').innerHTML =
    `Облачный MCP: <b>${st.enforce_local_only_in_mcp ? 'ЗАБЛОКИРОВАН для local_only' : 'открыт'}</b> · ` +
    `Шифрование БД: <b>${st.encrypt_vault ? 'AES-256-GCM ВКЛ' : 'ВЫКЛ (используйте VeraCrypt/FileVault или encrypt_vault)'}</b> · ` +
    `Папка автоприёма: <code>${esc(st.private_inbox_dir || 'INBOX_DROP_HERE/_PRIVATE')}</code>`;

  document.getElementById('privDocsList').innerHTML = docs.map(d => `
    <div class="item-card">
      <div class="row" style="justify-content:space-between;">
        <div><strong>${esc(d.filename)}</strong> <span class="muted">· ${esc(d.topic)}</span> <span class="badge badge-priv">local_only</span></div>
        ${docLinksBar(d.doc_id, null)}
      </div>
      <div class="muted" style="margin-top:4px;">${esc(d.summary || '')}</div>
    </div>
  `).join('') || '<div class="muted">Приватных документов пока нет. Положите файл в <code>INBOX_DROP_HERE/_PRIVATE/</code> или включите галочку «Личный (local_only)» при загрузке.</div>';

  document.getElementById('privMemList').innerHTML = mems.map(m => `
    <div class="item-card">
      <div class="row" style="justify-content:space-between;">
        <div><strong>[${esc(m.topic)}]</strong> <span class="badge badge-priv">local_only</span> <span class="muted">${esc(m.created_at)}</span></div>
        <div class="row">
          ${docLinksBar(m.doc_id, null)}
          <button class="bad mini" onclick="deleteMemory(${m.id}, false)">✕</button>
        </div>
      </div>
      <div style="margin-top:4px;">${esc(m.fact)}</div>
    </div>
  `).join('') || '<div class="muted">Личной памяти пока нет.</div>';

  document.getElementById('privEventsList').innerHTML = evs.map(e => `
    <div class="item-card">
      <div class="row" style="justify-content:space-between;">
        <div><strong>${esc(e.event_date)} ${esc(e.event_time || '')}</strong> — ${esc(e.title)} <span class="tag">${esc(e.category)}</span> <span class="badge badge-priv">local_only</span></div>
        ${docLinksBar(e.doc_id, null)}
      </div>
      ${e.notes ? `<div class="muted" style="margin-top:4px;">${esc(e.notes)}</div>` : ''}
    </div>
  `).join('') || '<div class="muted">Личных событий пока нет.</div>';
}
async function savePrivateMemory() {
  const topic = (document.getElementById('privMemTopic').value || '').trim() || 'Личное';
  const fact = (document.getElementById('privMemFact').value || '').trim();
  if (!fact) return;
  await fetch('/api/memory', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ topic, fact, privacy_level: 'local_only' })
  });
  document.getElementById('privMemFact').value = '';
  showToast('Личная заметка памяти сохранена', 'ok');
  await loadPrivateVault();
}
async function loadTagDefs() {
  const defs = await (await fetch('/api/tag-definitions')).json();
  document.getElementById('tagDefsList').innerHTML = defs.map(td =>
    `<div style="padding:4px 0; border-bottom:1px solid var(--border);">
      <strong>${esc(td.label)}</strong> (<code>${esc(td.tag_type)}</code>) — использований: ${td.usage_count}, не проверено: ${td.unverified_count}
      ${td.regex_pattern ? ` | regex: <code>${esc(td.regex_pattern)}</code>` : ''}
      ${td.table_column_hints && td.table_column_hints.length ? ` | колонки: <code>${esc(td.table_column_hints.join(', '))}</code>` : ''}
    </div>`
  ).join('');
  const sel = document.getElementById('tagFilterType');
  const cur = sel.value;
  sel.innerHTML = `<option value="">Все типы</option>` + defs.map(td => `<option value="${esc(td.tag_type)}">${esc(td.label)} (${esc(td.tag_type)})</option>`).join('');
  sel.value = cur;
}
async function previewTagDef() {
  const example = document.getElementById('newDefExample').value.trim();
  const regex_pattern = document.getElementById('newDefRegex').value.trim();
  const hintsRaw = document.getElementById('newDefHints').value.trim();
  const table_column_hints = hintsRaw ? hintsRaw.split(',').map(s => s.trim()).filter(Boolean) : [];
  const r = await fetch('/api/tag-definitions/preview', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({example, regex_pattern, table_column_hints})
  });
  const data = await r.json();
  if (!r.ok) { document.getElementById('tagPreviewBox').innerText = 'Ошибка: ' + (data.detail || 'неизвестно'); return; }
  if (data.generated_regex && !regex_pattern) document.getElementById('newDefRegex').value = data.generated_regex;
  const samples = (data.sample_matches || []).slice(0, 8).map(m => `${esc(m.filename)} (стр.${m.page_num}): <code>${esc(m.value)}</code>`).join(' | ');
  document.getElementById('tagPreviewBox').innerHTML = `Сгенерирован Regex: <code>${esc(data.generated_regex || 'нет')}</code> | Совпадений: <strong>${data.match_count}</strong> в ${data.documents_matched} док.<br/>${samples}`;
}
async function createTagDef() {
  const tag_type = document.getElementById('newDefType').value.trim();
  const label = document.getElementById('newDefLabel').value.trim();
  const example = document.getElementById('newDefExample').value.trim();
  let regex_pattern = document.getElementById('newDefRegex').value.trim();
  const hintsRaw = document.getElementById('newDefHints').value.trim();
  const table_column_hints = hintsRaw ? hintsRaw.split(',').map(s => s.trim()).filter(Boolean) : [];
  const link_documents = document.getElementById('newDefLink').checked;
  if (!tag_type || !label) { document.getElementById('tagDefStatus').innerText = 'Укажите код и название тега.'; return; }
  if (!regex_pattern && example) {
    await previewTagDef();
    regex_pattern = document.getElementById('newDefRegex').value.trim();
  }
  const r = await fetch('/api/tag-definitions', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({tag_type, label, regex_pattern, table_column_hints, link_documents, rescan_existing: true})
  });
  const data = await r.json();
  if (!r.ok) { document.getElementById('tagDefStatus').innerText = 'Ошибка: ' + (data.detail || 'неизвестно'); return; }
  document.getElementById('tagDefStatus').innerText = `Правило сохранено (${data.tag_type}). Проверено: ${data.documents_checked}, добавлено тегов: ${data.added}, связей: ${data.new_relations}.`;
  showToast('Правило тега создано', 'ok');
  await loadStatus(); await loadTagDefs(); await loadAllTags();
}
async function recheckAllTags() {
  const data = await (await fetch('/api/tags/recheck', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({mark_stale_needs_review: true})
  })).json();
  showToast(`Перепроверено: ${data.documents_checked} док., добавлено: ${data.added}, связей: ${data.new_relations}`, 'ok');
  await loadStatus(); await loadTagDefs(); await loadAllTags();
}
async function loadAllTags() {
  const st = document.getElementById('tagFilterStatus').value;
  const tp = document.getElementById('tagFilterType').value;
  const ot = document.getElementById('tagOnlyTables').checked;
  const rows = await (await fetch(`/api/tags?status=${encodeURIComponent(st)}&tag_type=${encodeURIComponent(tp)}&only_tables=${ot}`)).json();
  document.getElementById('allTagsList').innerHTML = rows.map(t => `
    <div class="tag-row">
      <div>
        <strong style="cursor:pointer; color:var(--accent);" onclick="showTab('docs'); CURRENT_HL='${esc(t.value)}'; viewDoc('${esc(t.doc_id)}', ${t.page_num})">${esc(t.filename)}</strong>
        — <strong>${esc(t.label)}</strong>: <code>${esc(t.value)}</code>
        <span class="muted">стр.${t.page_num}${t.table_idx > 0 ? ` <span class="badge badge-tbl">Табл. #${t.table_idx}</span>` : ''}</span>
        ${tagStatusBadge(t.status)}
      </div>
      <div class="row">
        <button class="sec mini" onclick="focusInGraph('${esc(t.doc_id)}')">В графе</button>
        <button class="ok" onclick="reviewTagAction(${t.id}, 'verified', '${esc(t.value)}', false)">✓</button>
        <button class="sec mini" onclick="reviewTagAction(${t.id}, 'edit', '${esc(t.value)}', false)">✎</button>
        <button class="bad" onclick="reviewTagAction(${t.id}, 'rejected', '${esc(t.value)}', false)">✕</button>
      </div>
    </div>
  `).join('') || '<div class="muted">Теги по выбранному фильтру не найдены.</div>';
}
async function loadQuarantine() {
  const items = await (await fetch('/api/quarantine')).json();
  document.getElementById('quarantineList').innerHTML = items.map((q, idx) => `
    <div class="subcard">
      <div><strong>${esc(q.filename)}</strong> (${q.size_bytes} Б)</div>
      <pre style="margin:6px 0;">${esc(q.error)}</pre>
      <div class="row">
        <input id="qPass_${idx}" placeholder="Пароль (если PDF защищён паролем)" style="width:260px;" />
        <button class="mini" onclick="retryQuarantine('${esc(q.filename)}', 'qPass_${idx}')">Повторить разбор</button>
      </div>
    </div>
  `).join('') || '<div class="muted">Карантин пуст — все файлы разобраны успешно.</div>';
}
async function retryQuarantine(filename, inputId) {
  const password = document.getElementById(inputId).value;
  const r = await fetch('/api/quarantine/retry', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({filename, password})
  });
  const data = await r.json();
  showToast(`Результат: ${data.status}${data.reason ? ' — ' + data.reason : ''}`, data.status === 'ingested' ? 'ok' : 'warn');
  await refreshAllViews(); await loadQuarantine();
}
async function runExact() {
  const q = document.getElementById('searchQuery').value;
  if (!q.trim()) return;
  const res = await (await fetch('/api/search/exact?q=' + encodeURIComponent(q))).json();
  document.getElementById('searchResults').innerHTML =
    `<h4>Совпадения в тегах и сущностях (${res.entity_matches.length})</h4>` +
    (res.entity_matches.map(e => `
      <div class="item-card">
        <div class="row" style="justify-content:space-between;">
          <div><strong style="cursor:pointer; color:var(--accent);" onclick="CURRENT_HL='${esc(e.value)}'; openDoc('${esc(e.doc_id)}', ${e.page_num})">${esc(e.filename)}</strong> стр.${e.page_num}${e.table_idx > 0 ? ` [Табл.#${e.table_idx}]` : ''} — ${esc(e.entity_type)}: <code>${esc(e.value)}</code></div>
          ${docLinksBar(e.doc_id, e.page_num)}
        </div>
      </div>
    `).join('') || '<div class="muted">Нет совпадений в сущностях</div>') +
    `<h4>Текстовые совпадения (${res.text_matches.length})</h4>` +
    (res.text_matches.map(t => `
      <div class="item-card">
        <div class="row" style="justify-content:space-between;">
          <div><strong style="cursor:pointer; color:var(--accent);" onclick="CURRENT_HL='${esc(q)}'; openDoc('${esc(t.doc_id)}', ${t.page_num})">${esc(t.filename)}</strong> стр.${t.page_num}</div>
          ${docLinksBar(t.doc_id, t.page_num)}
        </div>
        <div class="muted" style="margin-top:4px;">${esc(t.snippet)}</div>
      </div>
    `).join('') || '<div class="muted">Нет текстовых совпадений</div>');
}
async function runHybrid() {
  const q = document.getElementById('searchQuery').value;
  if (!q.trim()) return;
  const res = await (await fetch('/api/search/hybrid?q=' + encodeURIComponent(q))).json();
  document.getElementById('searchResults').innerHTML = res.map(r => `
    <div class="item-card">
      <div class="row" style="justify-content:space-between;">
        <div>
          <strong style="cursor:pointer; color:var(--accent);" onclick="CURRENT_HL=''; openDoc('${esc(r.doc_id)}', ${r.page_num})">${esc(r.filename)}</strong>
          стр.${r.page_num} [${esc(r.topic)}] ${badge(r.quality_tier)}
          ${r.reranked ? '<span class="badge badge-high">reranked</span>' : ''}
        </div>
        ${docLinksBar(r.doc_id, r.page_num)}
      </div>
      <div class="muted" style="margin-top:4px;">${esc(r.snippet)}</div>
    </div>
  `).join('') || '<div class="muted">Ничего не найдено</div>';
}
async function runByDate() {
  const dFrom = document.getElementById('searchDateFrom').value;
  const dTo = document.getElementById('searchDateTo').value;
  const res = await (await fetch(`/api/search/by-date?date_from=${encodeURIComponent(dFrom)}&date_to=${encodeURIComponent(dTo)}`)).json();
  document.getElementById('searchResults').innerHTML =
    `<h4>События (${(res.events || []).length})</h4>` +
    ((res.events || []).map(e => `
      <div class="item-card">
        <div class="row" style="justify-content:space-between;">
          <div><strong>${esc(e.event_date)}</strong> — ${esc(e.title)} <span class="tag">${esc(e.category)}</span></div>
          ${docLinksBar(e.doc_id, null)}
        </div>
      </div>
    `).join('') || '<div class="muted">События не найдены</div>') +
    `<h4>Документы по дате (${(res.documents || []).length})</h4>` +
    ((res.documents || []).map(d => `
      <div class="item-card">
        <div class="row" style="justify-content:space-between;">
          <div><strong>${esc(d.doc_date)}</strong> — ${esc(d.filename)} <span class="muted">[${esc(d.topic)}]</span></div>
          ${docLinksBar(d.doc_id, 1)}
        </div>
      </div>
    `).join('') || '<div class="muted">Документы не найдены</div>');
}
async function loadMemory() {
  if (!DOCS_CACHE.length) {
    DOCS_CACHE = await (await fetch('/api/documents')).json();
    populateDocSelects();
  }
  const q = document.getElementById('memSearchInput') ? document.getElementById('memSearchInput').value.trim() : '';
  const priv = document.getElementById('memFilterPrivacy') ? document.getElementById('memFilterPrivacy').value : '';
  const items = await (await fetch(`/api/memory?q=${encodeURIComponent(q)}&privacy=${encodeURIComponent(priv)}`)).json();
  document.getElementById('memoryList').innerHTML = items.map(m => `
    <div class="item-card">
      <div class="row" style="justify-content:space-between;">
        <div>
          <strong>[${esc(m.topic)}]</strong>
          ${m.privacy_level === 'local_only' ? '<span class="badge badge-priv">local_only</span>' : ''}
          ${badge(m.quality_tier)}
          <span class="muted">${esc(m.author_agent)} · ${esc(m.created_at)}</span>
          ${m.doc_filename ? `<span class="tag">${esc(m.doc_filename)}</span>` : ''}
        </div>
        <div class="row">
          ${docLinksBar(m.doc_id, null)}
          <button class="sec mini" onclick="editMemory(${m.id}, '${esc(m.topic)}', '${esc(m.fact)}')">✎</button>
          <button class="bad mini" onclick="deleteMemory(${m.id}, false)">✕</button>
        </div>
      </div>
      <div style="margin-top:6px;">${esc(m.fact)}</div>
    </div>
  `).join('') || '<div class="muted">Записей памяти по фильтру не найдено.</div>';
}
async function saveMemory() {
  const topic = document.getElementById('memTopic').value.trim() || 'Общее';
  const fact = document.getElementById('memFact').value.trim();
  const doc_id = document.getElementById('memDocSelect') ? document.getElementById('memDocSelect').value : '';
  const priv = !!(document.getElementById('memPrivate') && document.getElementById('memPrivate').checked);
  if (!fact) return;
  await fetch('/api/memory', {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({topic, fact, doc_id, privacy_level: priv ? 'local_only' : 'standard'})
  });
  document.getElementById('memFact').value = '';
  showToast('Запись сохранена в память', 'ok');
  await loadStatus();
  await loadMemory();
}
async function editMemory(id, curTopic, curFact) {
  const nextFact = prompt('Исправить факт памяти:', curFact || '');
  if (nextFact === null || !nextFact.trim()) return;
  await fetch('/api/memory/' + id, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ topic: curTopic, fact: nextFact.trim() })
  });
  showToast('Запись памяти обновлена', 'ok');
  await loadMemory();
}
async function deleteMemory(id, reloadDoc) {
  await fetch('/api/memory/' + id, { method: 'DELETE' });
  showToast('Запись памяти удалена', 'info');
  await loadStatus();
  if (reloadDoc && CURRENT_DOC) await viewDoc(CURRENT_DOC.doc_id);
  else {
    await loadMemory();
    const privSec = document.getElementById('tab-private');
    if (privSec && privSec.style.display !== 'none') await loadPrivateVault();
  }
}
async function sendChat() {
  const query = document.getElementById('chatInput').value;
  if (!query.trim()) return;
  document.getElementById('chatOutput').innerHTML = '<div class="muted">Думаю...</div>';
  const r = await (await fetch('/api/chat', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({query})})).json();
  const srcHtml = (r.sources || []).map(h => `
    <div class="item-card">
      <div class="row" style="justify-content:space-between;">
        <div><strong>${esc(h.filename)}</strong> · стр.${h.page_num} [${esc(h.topic)}]</div>
        ${docLinksBar(h.doc_id, h.page_num)}
      </div>
      <div class="muted" style="margin-top:4px;">${esc(h.snippet || '')}</div>
    </div>
  `).join('');
  document.getElementById('chatOutput').innerHTML =
    (r.quality_warning ? `<div class="warn">${esc(r.quality_warning)}</div>` : '') +
    `<pre>${esc(r.answer)}</pre>` +
    (srcHtml ? `<div class="subcard"><strong>Источники-доказательства (${r.sources.length}):</strong><div style="margin-top:8px;">${srcHtml}</div></div>` : '');
}
async function loadLogs() {
  const file = document.getElementById('logFileSelect').value || 'harness.log';
  const res = await (await fetch('/api/logs?file=' + encodeURIComponent(file) + '&limit=120')).json();
  document.getElementById('logDirLabel').innerText = res.logs_dir || 'data/logs/';
  document.getElementById('logsBox').innerText = (res.lines && res.lines.length) ? res.lines.join('\\n') : 'Лог пока пуст.';
}
async function loadHistory() {
  await loadLogs();
  const items = await (await fetch('/api/history')).json();
  document.getElementById('historyList').innerHTML = items.map(h =>
    `<div class="muted" style="padding:4px 0; border-bottom:1px solid var(--border);">${esc(h.created_at)} | <strong>${esc(h.event_type)}</strong> | ${esc(h.actor)} | ${esc(JSON.stringify(h.details))}</div>`
  ).join('');
}
async function registerClient(client) {
  const r = await fetch('/api/connect-register', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({client})
  });
  const d = await r.json();
  showToast(r.ok ? `Прописано в ${d.written_path}` : `Ошибка: ${d.detail}`, r.ok ? 'ok' : 'err');
  await loadConnectInfo();
}
async function unregisterClient(client) {
  const r = await fetch('/api/connect-unregister', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({client})
  });
  const d = await r.json();
  showToast(r.ok ? (d.removed ? `Удалена глобальная запись из ${d.target_path}` : 'Запись не найдена') : `Ошибка: ${d.detail}`, 'info');
  await loadConnectInfo();
}
async function saveMcpPrivacySettings() {
  const enf = !!document.getElementById('chkEnforceLocalOnly').checked;
  const off = !!document.getElementById('chkAllowOfflineMcp').checked;
  const r = await fetch('/api/security/mcp-privacy', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ enforce_local_only_in_mcp: enf, allow_offline_mcp_override: off })
  });
  const d = await r.json();
  if (d.ok) showToast('Настройки приватности MCP сохранены в config.toml', 'ok');
  await loadConnectInfo();
  await loadStatus();
}
async function pruneScreenshots() {
  const d = await (await fetch('/api/maintenance/prune-screenshots', { method: 'POST' })).json();
  showToast(`Кэш PNG очищен: удалено ${d.deleted_files}, VLM сохранено: ${d.kept_vlm_screenshots}`, 'ok');
  await loadDoctorBox();
}
async function loadEvents() {
  if (!DOCS_CACHE.length) {
    DOCS_CACHE = await (await fetch('/api/documents')).json();
    populateDocSelects();
  }
  const rows = await (await fetch('/api/events?include_past=true')).json();
  document.getElementById('eventsList').innerHTML = rows.map(e => `
    <div class="item-card">
      <div class="row" style="justify-content:space-between;">
        <div>
          <strong>${esc(e.event_date)} ${e.event_time ? esc(e.event_time) : ''}</strong> — ${esc(e.title)}
          <span class="tag">${esc(e.category)}</span>
          <span class="badge badge-raw">${esc(e.status)}</span>
          ${e.privacy_level === 'local_only' ? '<span class="badge badge-priv">local_only</span>' : ''}
          ${e.doc_filename ? `<span class="tag">${esc(e.doc_filename)}</span>` : ''}
        </div>
        <div class="row">
          ${docLinksBar(e.doc_id, null)}
          ${e.status === 'planned' ? `<button class="ok mini" onclick="setEventStatus(${e.id}, 'done')">Выполнено</button><button class="sec mini" onclick="setEventStatus(${e.id}, 'cancelled')">Отменить</button>` : ''}
        </div>
      </div>
      ${e.location || e.person_or_org ? `<div class="muted" style="margin-top:4px;">${esc(e.person_or_org)} ${esc(e.location)}</div>` : ''}
      ${e.notes ? `<div style="margin-top:4px;">${esc(e.notes)}</div>` : ''}
    </div>
  `).join('') || '<div class="muted">Событий пока нет</div>';
}
async function addEvent() {
  const title = document.getElementById('evTitle').value.trim();
  const event_date = document.getElementById('evDate').value.trim();
  if (!title || !event_date) { showToast('Укажите название и дату.', 'warn'); return; }
  const doc_id = document.getElementById('evDocSelect') ? document.getElementById('evDocSelect').value : '';
  const priv = !!(document.getElementById('evPrivate') && document.getElementById('evPrivate').checked);
  await fetch('/api/events', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({
      title,
      event_date,
      event_time: document.getElementById('evTime').value.trim(),
      category: document.getElementById('evCategory').value,
      location: document.getElementById('evPlace').value.trim(),
      doc_id,
      privacy_level: priv ? 'local_only' : 'standard',
    }),
  });
  document.getElementById('evTitle').value = '';
  showToast('Событие добавлено', 'ok');
  await loadEvents();
  await loadStatus();
}
async function setEventStatus(id, status) {
  await fetch('/api/events/' + id + '/status', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ status }),
  });
  await loadEvents();
  await loadStatus();
}
async function createQuickNote() {
  const title = document.getElementById('qnTitle').value.trim();
  const content = document.getElementById('qnContent').value.trim();
  if (!title || !content) { showToast('Укажите заголовок и текст заметки.', 'warn'); return; }
  const topic = document.getElementById('qnTopic').value.trim() || 'Заметки';
  const priv = !!(document.getElementById('qnPrivate') && document.getElementById('qnPrivate').checked);
  await fetch('/api/notes/quick', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ title, content, topic, privacy_level: priv ? 'local_only' : 'standard' }),
  });
  document.getElementById('qnTitle').value = '';
  document.getElementById('qnContent').value = '';
  showToast('Заметка сохранена и проиндексирована', 'ok');
  await refreshAllViews();
}
async function rebuildSemanticRelations() {
  const r = await fetch('/api/relations/rebuild', { method: 'POST' });
  const d = await r.json();
  showToast(`Проверено: ${d.documents_checked}, смысловых связей: ${d.new_relations}`, 'ok');
  await loadStatus();
  await loadGraph();
}
async function loadDoctorBox() {
  const box = document.getElementById('doctorBox');
  if (!box) return;
  box.innerHTML = '<span class="muted">Проверка системы...</span>';
  const d = await (await fetch('/api/doctor')).json();
  const okBadge = (ok, label) => `<span class="tag" style="border-color:${ok ? 'var(--ok)' : 'var(--bad)'}; color:${ok ? 'var(--ok)' : 'var(--bad)'};">${ok ? '✓' : '✗'} ${esc(label)}</span>`;
  const clientsHtml = Object.entries(d.mcp_clients || {}).map(([name, info]) => {
    const label = info.registered ? `${name}: глобально` : (info.detected ? `${name}: только проектный` : `${name}: не найден`);
    return okBadge(true, label);
  }).join(' ');
  box.innerHTML = `
    <div style="margin-top:8px;">
      ${okBadge(d.ok, 'Система: ' + d.platform + ' (Py ' + d.python_version + ')')}
      ${okBadge(d.ocria_nano_ok, 'OCRia-nano')}
      ${okBadge((d.embedder_dim || 0) > 0, 'Embedder ' + (d.embedder_dim || 0) + 'd')}
      ${okBadge(d.reranker && d.reranker.cached, 'Реранкер ' + (d.reranker && d.reranker.enabled ? 'ВКЛ' : 'ВЫКЛ'))}
      ${okBadge(d.db_integrity && d.db_integrity.ok, 'БД целостность')}
      ${okBadge(d.project_mcp_ok, 'Проектный MCP')}
      ${okBadge(!d.encrypt_vault || d.master_key_set, d.encrypt_vault ? (d.master_key_set ? 'Шифрование: ВКЛ' : 'Нет ключа') : 'Шифрование: ВЫКЛ')}
    </div>
    <div style="margin-top:8px;"><strong>MCP-клиенты:</strong> ${clientsHtml}</div>
    ${(d.missing || []).length ? `<div class="warn" style="margin-top:8px;">Не хватает: ${esc(d.missing.join(', '))}</div>` : ''}
    ${(d.recommendations || []).length ? `<div class="muted" style="margin-top:6px;">${esc(d.recommendations.join(' | '))}</div>` : ''}
  `;
}
async function syncDoctor() {
  const box = document.getElementById('doctorBox');
  if (box) box.innerHTML = '<span class="muted">Синхронизация...</span>';
  await fetch('/api/doctor/sync', { method: 'POST' });
  await loadDoctorBox();
  await loadStatus();
}
async function loadConnectInfo() {
  const c = await (await fetch('/api/connect-info')).json();
  window._CONNECT = c;
  const reg = c.registered_clients || {};
  const unregBtns = ['antigravity', 'cursor', 'claude-desktop']
    .filter(k => reg[k])
    .map(k => `<button class="bad mini" onclick="unregisterClient('${k}')">Удалить глобальную запись (${k})</button>`)
    .join(' ');
  const projFilesHtml = (c.project_mcp_files || []).map(p => `<div>• <code>${esc(p)}</code></div>`).join('');
  document.getElementById('connectBox').innerHTML = `
    <div class="warn" style="margin-bottom:12px;">
      <strong>Важно о приватности MCP (Онлайн vs Оффлайн):</strong>
      К DocVault через MCP может подключиться любой агент или харнес.
      При использовании <strong>онлайн/облачной модели</strong> (Claude, Gemini, GPT) открытые документы (<code>standard</code>) отправляются её провайдеру.
      Личные файлы кладите в <code>INBOX_DROP_HERE/_PRIVATE/</code> (или отмечайте <code>local_only</code>) — стандартные конфиги (<code>.mcp.json</code> и др.) полностью скрывают их от агентов.
      Для <strong>100% локальных оффлайн-моделей/харнесов</strong> (Ollama, LM Studio, llama.cpp) используйте <code>offline_local_mcp.json</code> (открывает <code>local_only</code>).
      <div class="row" style="margin-top:8px;">
        <label><input type="checkbox" id="chkEnforceLocalOnly" ${c.enforce_local_only_in_mcp ? 'checked' : ''} /> Блокировать <code>local_only</code> в облачном MCP</label>
        <label><input type="checkbox" id="chkAllowOfflineMcp" ${c.allow_offline_mcp_override ? 'checked' : ''} /> Разрешить оффлайн-режим <code>--allow-local-only</code></label>
        <button class="mini" onclick="saveMcpPrivacySettings()">Сохранить режим</button>
      </div>
    </div>
    <div class="subcard">
      <div class="row" style="justify-content:space-between;">
        <strong>Диагностика системы (Doctor)</strong>
        <div class="row">
          <button class="sec mini" onclick="loadDoctorBox()">Проверить систему</button>
          <button class="ok mini" onclick="syncDoctor()">Починить / синхронизировать</button>
          <button class="sec mini" onclick="pruneScreenshots()">Очистить кэш PNG</button>
        </div>
      </div>
      <div id="doctorBox" style="margin-top:6px;"></div>
    </div>
    <div class="subcard">
      <strong>Рекомендуется: Проектный MCP (встроен внутрь папки — не засоряет глобальные конфиги)</strong>
      <div class="muted" style="margin-top:6px;">Откройте эту папку в Antigravity / Claude Code / Cursor / VS Code / Codex — проект подхватит MCP и правила <code>AGENT_RULES.md</code> автоматически:</div>
      <div style="margin-top:6px;">${projFilesHtml}</div>
    </div>
    <div class="subcard">
      <div class="row" style="justify-content:space-between;">
        <strong>Отправить агенту одно сообщение (агент проверит и настроит всё сам)</strong>
        <button class="mini" onclick="copyText(window._CONNECT.agent_prompt)">Копировать промпт</button>
      </div>
      <pre style="margin-top:8px;">${esc(c.agent_prompt)}</pre>
    </div>
    <div class="subcard">
      <div class="row" style="justify-content:space-between;">
        <strong>Для 100% локальных оффлайн-харнесов и моделей (<code>offline_local_mcp.json</code> — открывает <code>local_only</code>)</strong>
        <button class="sec mini" onclick="copyText(window._CONNECT.offline_local_json)">Копировать оффлайн JSON</button>
      </div>
      <pre style="margin-top:8px;">${esc(c.offline_local_json)}</pre>
    </div>
    <details class="subcard">
      <summary style="cursor:pointer;"><strong>Глобальная регистрация (опционально) и ручной JSON</strong></summary>
      <div class="row" style="margin-top:10px;">
        <button class="ok" onclick="registerClient('antigravity')">Прописать в Antigravity</button>
        <button class="sec mini" onclick="registerClient('cursor')">Прописать в Cursor</button>
        <button class="sec mini" onclick="registerClient('claude-desktop')">Прописать в Claude Desktop</button>
        ${unregBtns}
      </div>
      <div class="subcard">
        <div class="row" style="justify-content:space-between;">
          <strong>Antigravity (${esc(c.client_paths.antigravity)})</strong>
          <button class="sec mini" onclick="copyText(window._CONNECT.antigravity_json)">Копировать JSON</button>
        </div>
        <pre style="margin-top:8px;">${esc(c.antigravity_json)}</pre>
      </div>
      <div class="subcard">
        <div class="row" style="justify-content:space-between;">
          <strong>Cursor (${esc(c.client_paths.cursor)})</strong>
          <button class="sec mini" onclick="copyText(window._CONNECT.cursor_json)">Копировать JSON</button>
        </div>
        <pre style="margin-top:8px;">${esc(c.cursor_json)}</pre>
      </div>
      <div class="subcard">
        <div class="row" style="justify-content:space-between;">
          <strong>Claude Code / Claude Desktop (${esc(c.client_paths['claude-desktop'])})</strong>
          <button class="sec mini" onclick="copyText(window._CONNECT.claude_code_command)">Копировать команду</button>
        </div>
        <pre style="margin-top:8px;">${esc(c.claude_code_command)}</pre>
      </div>
    </details>
    <div class="subcard">
      <strong>Папки на этом ПК:</strong>
      <div>Inbox (<code>_PRIVATE/</code> для личных): <code>${esc(c.inbox_dir)}</code></div>
      <div>Parsed Markdown (.md): <code>${esc(c.parsed_dir)}</code></div>
    </div>
  `;
  loadDoctorBox();
}
function topicColor(topic) {
  const palette = ['#3b82f6','#10b981','#f59e0b','#a855f7','#ec4899','#06b6d4','#64748b'];
  const idx = Math.max(0, TOPICS_LIST.indexOf(topic));
  return palette[idx % palette.length];
}
function applyGraphViewBox() {
  const svg = document.getElementById('graphSvg');
  if (svg) svg.setAttribute('viewBox', `${GRAPH_VIEW.x} ${GRAPH_VIEW.y} ${GRAPH_VIEW.w} ${GRAPH_VIEW.h}`);
}
function graphZoom(factor) {
  const cx = GRAPH_VIEW.x + GRAPH_VIEW.w / 2;
  const cy = GRAPH_VIEW.y + GRAPH_VIEW.h / 2;
  GRAPH_VIEW.w = Math.max(240, Math.min(2400, GRAPH_VIEW.w / factor));
  GRAPH_VIEW.h = Math.max(130, Math.min(1300, GRAPH_VIEW.h / factor));
  GRAPH_VIEW.x = cx - GRAPH_VIEW.w / 2;
  GRAPH_VIEW.y = cy - GRAPH_VIEW.h / 2;
  applyGraphViewBox();
}
function graphReset() {
  GRAPH_VIEW = { x: 0, y: 0, w: 960, h: 520 };
  GRAPH_SELECTED = null;
  applyGraphViewBox();
  renderGraphSvg();
}
async function focusInGraph(docId) {
  GRAPH_SELECTED = docId;
  showTab('graph');
  await loadGraph();
  const p = GRAPH_POS[docId];
  if (p) {
    GRAPH_VIEW = { x: p.x - 300, y: p.y - 165, w: 600, h: 330 };
    applyGraphViewBox();
  }
  selectGraphNode(docId);
}
function selectGraphNode(docId) {
  GRAPH_SELECTED = docId;
  renderGraphSvg();
  const n = (GRAPH_CACHE.nodes || []).find(x => x.id === docId);
  if (!n) return;
  const rels = (GRAPH_CACHE.edges || []).filter(e => e.source === docId || e.target === docId);
  document.getElementById('graphNodeDetail').innerHTML = `
    <div class="row" style="justify-content:space-between;">
      <div>
        <strong>${esc(n.filename)}</strong> — <span class="muted">${esc(n.topic)} · ${n.page_count} стр. · Память: ${n.memory_count || 0} · События: ${n.event_count || 0}</span>
        ${badge(n.quality_tier)} ${!n.is_active ? '<span class="badge badge-old">Устарел</span>' : ''}
        ${n.privacy_level === 'local_only' ? '<span class="badge badge-priv">local_only</span>' : ''}
      </div>
      <div class="row">
        <button class="mini" onclick="openDoc('${esc(n.id)}')">Открыть документ</button>
        <a class="btn-link" href="/api/documents/${encodeURIComponent(n.id)}/original?inline=1" target="_blank">Открыть оригинал</a>
        <a class="btn-link" href="/api/documents/${encodeURIComponent(n.id)}/pages/1/render" target="_blank">Скан стр.1 (PNG)</a>
      </div>
    </div>
    <div class="muted" style="margin:6px 0;">${esc(n.summary || '')}</div>
    <div><strong>Связи (${rels.length}):</strong> ${rels.map(e => {
      const otherId = e.source === docId ? e.target : e.source;
      const otherName = e.source === docId ? e.target_filename : e.source_filename;
      return `<span class="badge badge-tbl" style="cursor:pointer;" onclick="selectGraphNode('${esc(otherId)}')">${esc(otherName)} [${esc(e.relation_type)}: ${esc(e.shared_value)}]</span>`;
    }).join(' ') || '<span class="muted">Нет связей</span>'}</div>
  `;
}
function renderGraphSvg() {
  const svg = document.getElementById('graphSvg');
  if (!svg) return;
  while (svg.firstChild) svg.removeChild(svg.firstChild);
  const ns = 'http://www.w3.org/2000/svg';
  const W = 960, H = 520;
  const nodes = GRAPH_CACHE.nodes || [];
  if (!nodes.length) {
    const t = document.createElementNS(ns, 'text');
    t.setAttribute('x', '480'); t.setAttribute('y', '260'); t.setAttribute('text-anchor', 'middle');
    t.setAttribute('fill', '#94a3b8'); t.setAttribute('font-size', '15');
    t.textContent = 'Нет документов для отображения графа';
    svg.appendChild(t);
    return;
  }
  const neighborSet = new Set();
  if (GRAPH_SELECTED) {
    neighborSet.add(GRAPH_SELECTED);
    (GRAPH_CACHE.edges || []).forEach(e => {
      if (e.source === GRAPH_SELECTED) neighborSet.add(e.target);
      if (e.target === GRAPH_SELECTED) neighborSet.add(e.source);
    });
  }

  (GRAPH_CACHE.edges || []).forEach(e => {
    const p1 = GRAPH_POS[e.source], p2 = GRAPH_POS[e.target];
    if (!p1 || !p2) return;
    const activeEdge = !GRAPH_SELECTED || (e.source === GRAPH_SELECTED || e.target === GRAPH_SELECTED);
    const line = document.createElementNS(ns, 'line');
    line.setAttribute('x1', p1.x); line.setAttribute('y1', p1.y);
    line.setAttribute('x2', p2.x); line.setAttribute('y2', p2.y);
    line.setAttribute('stroke', e.relation_type === 'supersedes' ? '#f59e0b' : (activeEdge ? '#60a5fa' : '#334155'));
    line.setAttribute('stroke-opacity', activeEdge ? '0.9' : '0.22');
    line.setAttribute('stroke-width', activeEdge && GRAPH_SELECTED ? '2.4' : (e.directed ? '2' : '1.4'));
    if (e.relation_type === 'supersedes') line.setAttribute('stroke-dasharray', '5,4');
    const title = document.createElementNS(ns, 'title');
    title.textContent = `${e.source_filename} — ${e.target_filename} (${e.relation_type}: ${e.shared_value})`;
    line.appendChild(title);
    svg.appendChild(line);
  });

  nodes.forEach(n => {
    const p = GRAPH_POS[n.id];
    if (!p) return;
    const isSel = GRAPH_SELECTED === n.id;
    const isRel = !GRAPH_SELECTED || neighborSet.has(n.id);
    const g = document.createElementNS(ns, 'g');
    g.style.cursor = 'pointer';
    g.setAttribute('opacity', isRel ? '1' : '0.25');
    g.onclick = (ev) => { ev.stopPropagation(); selectGraphNode(n.id); };
    const r = Math.min(25, 11 + Math.sqrt(n.degree || 0) * 3) + (isSel ? 3 : 0);
    const c = document.createElementNS(ns, 'circle');
    c.setAttribute('cx', p.x); c.setAttribute('cy', p.y); c.setAttribute('r', String(r));
    c.setAttribute('fill', topicColor(n.topic));
    c.setAttribute('fill-opacity', n.is_active ? '0.92' : '0.45');
    c.setAttribute('stroke', isSel ? '#38bdf8' : (n.privacy_level === 'local_only' ? '#ef4444' : '#e2e8f0'));
    c.setAttribute('stroke-width', isSel ? '3.5' : (n.privacy_level === 'local_only' ? '2.5' : '1.5'));
    if (!n.is_active) c.setAttribute('stroke-dasharray', '3,3');
    const ttl = document.createElementNS(ns, 'title');
    ttl.textContent = `${n.filename} [${n.topic}] (связей: ${n.degree}, память: ${n.memory_count || 0})`;
    c.appendChild(ttl);
    g.appendChild(c);

    const lbl = document.createElementNS(ns, 'text');
    lbl.setAttribute('x', p.x); lbl.setAttribute('y', p.y + r + 13);
    lbl.setAttribute('text-anchor', 'middle'); lbl.setAttribute('fill', isSel ? '#38bdf8' : 'currentColor'); lbl.setAttribute('font-size', '11');
    const shortName = n.filename.length > 22 ? n.filename.slice(0, 19) + '...' : n.filename;
    lbl.textContent = shortName;
    g.appendChild(lbl);
    svg.appendChild(g);
  });
}
async function loadGraph() {
  const gtf = document.getElementById('graphTopicFilter');
  const curTopic = gtf ? gtf.value : '';
  if (gtf && TOPICS_LIST.length) {
    gtf.innerHTML = `<option value="">Все темы</option>` + TOPICS_LIST.map(t => `<option value="${esc(t)}">${esc(t)}</option>`).join('');
    gtf.value = curTopic;
  }
  const grf = document.getElementById('graphRelFilter');
  const curRel = grf ? grf.value : '';
  const data = await (await fetch('/api/graph?topic=' + encodeURIComponent(curTopic) + '&relation_type=' + encodeURIComponent(curRel))).json();
  GRAPH_CACHE = data;
  if (grf && data.relation_types) {
    grf.innerHTML = `<option value="">Все типы связей</option>` + data.relation_types.map(rt => `<option value="${esc(rt)}">${esc(rt)}</option>`).join('');
    grf.value = curRel;
  }
  document.getElementById('graphStats').innerText = `Узлов: ${data.node_count} | Связей: ${data.edge_count}`;
  document.getElementById('graphEdgesCount').innerText = data.edge_count;
  const topicsSeen = Array.from(new Set((data.nodes || []).map(n => n.topic)));
  document.getElementById('graphLegend').innerHTML =
    topicsSeen.map(tp => `<span class="row" style="gap:4px;"><span style="width:10px;height:10px;border-radius:50%;background:${topicColor(tp)};display:inline-block;"></span>${esc(tp)}</span>`).join(' ') +
    ` <span class="row" style="gap:4px;"><span style="width:10px;height:10px;border-radius:50%;border:2px solid #ef4444;display:inline-block;"></span>local_only</span>`;

  document.getElementById('graphEdgesList').innerHTML = (data.edges || []).slice(0, 120).map(e =>
    `<div style="padding:3px 0; border-bottom:1px solid var(--border);">
      <strong style="cursor:pointer; color:var(--accent);" onclick="selectGraphNode('${esc(e.source)}')">${esc(e.source_filename)}</strong>
      ${e.directed ? ' → ' : ' ↔ '}
      <strong style="cursor:pointer; color:var(--accent);" onclick="selectGraphNode('${esc(e.target)}')">${esc(e.target_filename)}</strong>
      <span class="badge badge-tbl">${esc(e.relation_type)}</span> <code>${esc(e.shared_value)}</code>
    </div>`
  ).join('') || '<div class="muted">Связей пока нет (загрузите несколько документов с общими реквизитами).</div>';

  GRAPH_POS = {};
  const cx = 480, cy = 260, rad = Math.min(960, 520) * 0.36;
  const ordered = [...(data.nodes || [])].sort((a, b) => (a.topic || '').localeCompare(b.topic || '') || a.filename.localeCompare(b.filename));
  ordered.forEach((n, idx) => {
    const angle = (2 * Math.PI * idx) / Math.max(1, ordered.length) - Math.PI / 2;
    const ring = ordered.length > 14 && (idx % 2 === 1) ? 0.68 : 1.0;
    GRAPH_POS[n.id] = { x: cx + rad * ring * Math.cos(angle), y: cy + rad * ring * Math.sin(angle) };
  });
  renderGraphSvg();
}
(function setupGraphPanZoom() {
  const svg = document.getElementById('graphSvg');
  if (!svg) return;
  svg.addEventListener('wheel', e => {
    e.preventDefault();
    graphZoom(e.deltaY < 0 ? 1.12 : 0.89);
  }, { passive: false });
  svg.addEventListener('mousedown', e => {
    GRAPH_DRAG = { x: e.clientX, y: e.clientY, vx: GRAPH_VIEW.x, vy: GRAPH_VIEW.y };
    svg.style.cursor = 'grabbing';
  });
  window.addEventListener('mousemove', e => {
    if (!GRAPH_DRAG) return;
    const rect = svg.getBoundingClientRect();
    const scaleX = GRAPH_VIEW.w / Math.max(1, rect.width);
    const scaleY = GRAPH_VIEW.h / Math.max(1, rect.height);
    GRAPH_VIEW.x = GRAPH_DRAG.vx - (e.clientX - GRAPH_DRAG.x) * scaleX;
    GRAPH_VIEW.y = GRAPH_DRAG.vy - (e.clientY - GRAPH_DRAG.y) * scaleY;
    applyGraphViewBox();
  });
  window.addEventListener('mouseup', () => {
    if (GRAPH_DRAG) {
      GRAPH_DRAG = null;
      svg.style.cursor = 'grab';
    }
  });
})();
window.addEventListener('keydown', e => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    showTab('search');
    const sq = document.getElementById('searchQuery');
    if (sq) sq.focus();
  }
});
(function bootHarnessUi() {
  try {
    const savedTheme = localStorage.getItem('docvault_theme');
    if (savedTheme === 'light' || savedTheme === 'dark') applyTheme(savedTheme);
  } catch (_) {}
  loadOverview();
  const sp = new URLSearchParams(window.location.search);
  const d = sp.get('doc');
  const p = sp.get('page');
  if (d) {
    showTab('docs');
    viewDoc(d, p ? (parseInt(p, 10) || null) : null);
  }
})();
</script>
</body>
</html>
"""

@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return HTML_PAGE


def main() -> None:
    cfg = HarnessConfig.load()
    srv = cfg.raw.get("server", {})
    uvicorn.run(
        "src.web_ui:app",
        host=str(srv.get("web_host", "127.0.0.1")),
        port=int(srv.get("web_port", 8765)),
        reload=False,
    )


if __name__ == "__main__":
    main()
