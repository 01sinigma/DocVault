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

app = FastAPI(title="Portable Document Harness")

_EMBEDDER_CACHE: dict[tuple[str, str, int], LocalEmbedder] = {}


class ChatRequest(BaseModel):
    query: str
    topic: str | None = None


class MemoryRequest(BaseModel):
    topic: str
    fact: str
    doc_id: str = ""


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


class EventStatusRequest(BaseModel):
    status: str
    notes: str | None = None


class QuickNoteRequest(BaseModel):
    title: str
    content: str
    topic: str = "Заметки"
    note_type: str = "note"
    event_date: str = ""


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
    return {
        "active_profile": cfg.active_llm_profile_name,
        "available_profiles": list(cfg.raw.get("llm", {}).get("profiles", {}).keys()),
        "quality_tier": tier,
        "quality_warning": warn,
        "ocr_backend": cfg.ocr_backend,
        "max_pages": cfg.max_pages,
        "topics": cfg.topic_categories,
        "quarantine_count": len(list_quarantine_files(cfg)),
        "inbox_dirs": [str(p) for p in cfg.all_inbox_dirs],
        "pending_inbox_files": count_pending_inbox_files(cfg),
        "auto_sort_by_keywords": cfg.auto_sort_by_keywords,
        "obsidian_export_dir": str(cfg.obsidian_export_dir),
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
def api_documents(topic: str | None = Query(default=None)) -> list[dict[str, Any]]:
    _, db, _, _ = _runtime()
    return db.list_documents(topic=topic or None, limit=200, allow_local_only=True)


@app.get("/api/documents/{doc_id}")
def api_document_detail(doc_id: str) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
    passport = db.get_document_passport(doc_id, allow_local_only=True)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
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


@app.get("/api/memory")
def api_memory(q: str = Query(default="")) -> list[dict[str, Any]]:
    _, db, embedder, _ = _runtime()
    vec = embedder.embed_query(q) if q.strip() else None
    return db.memory_search(q, query_embedding=vec, limit=30)


@app.post("/api/memory")
def api_memory_add(req: MemoryRequest) -> dict[str, Any]:
    cfg, db, embedder, _ = _runtime()
    vec = embedder.embed_passages([req.fact])[0]
    mem_id = db.memory_save(
        topic=req.topic,
        fact=req.fact,
        doc_id=req.doc_id,
        author_agent="web_ui_user",
        quality_tier="high:external_agent",
        embedding=vec,
    )
    _seal(cfg)
    return {"ok": True, "memory_id": mem_id}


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
) -> list[dict[str, Any]]:
    _, db, _, _ = _runtime()
    return db.list_events(
        status=status or None,
        category=category or None,
        days_ahead=days_ahead,
        include_past=include_past,
    )


@app.post("/api/events")
def api_add_event(req: EventCreateRequest) -> dict[str, Any]:
    cfg, db, _, _ = _runtime()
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
<title>Portable Doc Harness</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 0; background: #0f172a; color: #e2e8f0; }
  header { background: #1e293b; padding: 14px 24px; display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid #334155; gap: 12px; flex-wrap: wrap; }
  h1 { margin: 0; font-size: 18px; }
  .wrap { max-width: 1320px; margin: 20px auto; padding: 0 20px; }
  .row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
  .card { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 16px; margin-bottom: 16px; }
  .subcard { background: #0f172a; border: 1px solid #334155; border-radius: 8px; padding: 14px; margin-top: 12px; }
  .dropzone { border: 2px dashed #475569; border-radius: 10px; padding: 14px 16px; margin-bottom: 16px; background: #162033; transition: border-color 0.15s; }
  .dropzone.drag { border-color: #60a5fa; background: #1e293b; }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; margin-left: 4px; }
  .badge-high, .badge-verified { background: #14532d; color: #86efac; }
  .badge-draft, .badge-needs_review, .badge-proposed { background: #78350f; color: #fde68a; }
  .badge-raw, .badge-auto { background: #334155; color: #cbd5e1; }
  .badge-priv, .badge-rejected { background: #7f1d1d; color: #fecaca; }
  .badge-old { background: #475569; color: #cbd5e1; }
  .badge-vlm { background: #581c87; color: #e9d5ff; }
  .badge-tbl { background: #1e3a8a; color: #bfdbfe; }
  .warn { background: #451a03; border: 1px solid #b45309; color: #fde68a; padding: 10px 14px; border-radius: 8px; margin-bottom: 14px; font-size: 13px; }
  .okbanner { background: #052e16; border: 1px solid #15803d; color: #86efac; padding: 12px 16px; border-radius: 8px; margin-bottom: 14px; font-size: 14px; }
  input, select, textarea, button { background: #0f172a; color: #e2e8f0; border: 1px solid #475569; border-radius: 6px; padding: 7px 11px; font-size: 13px; }
  button { background: #2563eb; border-color: #2563eb; cursor: pointer; font-weight: 600; }
  button:hover { background: #1d4ed8; }
  button.sec { background: #334155; border-color: #475569; }
  button.ok { background: #166534; border-color: #15803d; padding: 4px 8px; font-size: 12px; }
  button.bad { background: #991b1b; border-color: #b91c1c; padding: 4px 8px; font-size: 12px; }
  button.mini { padding: 4px 8px; font-size: 12px; }
  .tabs button { margin-right: 6px; margin-bottom: 6px; }
  pre { background: #0b1220; padding: 12px; border-radius: 8px; overflow-x: auto; font-size: 12px; white-space: pre-wrap; border: 1px solid #1e293b; }
  .md-view { background: #0b1220; padding: 16px; border-radius: 8px; border: 1px solid #334155; max-height: 520px; overflow-y: auto; line-height: 1.55; }
  .md-view h1, .md-view h2, .md-view h3, .md-view h4 { color: #93c5fd; margin: 12px 0 6px; }
  .md-view table, table.data-tbl { border-collapse: collapse; width: 100%; margin: 10px 0; font-size: 13px; }
  .md-view th, .md-view td, table.data-tbl th, table.data-tbl td { border: 1px solid #334155; padding: 6px 8px; text-align: left; }
  .md-view th, table.data-tbl th { background: #1e293b; color: #e2e8f0; }
  .doc-item { border-bottom: 1px solid #334155; padding: 10px 6px; cursor: pointer; }
  .doc-item:hover { background: #263349; }
  .muted { color: #94a3b8; font-size: 13px; }
  .tag-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; padding: 6px 0; border-bottom: 1px solid #1e293b; flex-wrap: wrap; }
  a.btn-link { color: #93c5fd; text-decoration: none; font-size: 13px; padding: 6px 10px; border: 1px solid #475569; border-radius: 6px; background: #0f172a; display: inline-block; }
  a.btn-link:hover { background: #1e293b; }
  img.vlm-shot { max-width: 100%; border: 1px solid #475569; border-radius: 8px; margin-top: 8px; }
  mark.hl { background: #f59e0b; color: #0f172a; padding: 0 3px; border-radius: 3px; font-weight: 600; }
  .tag-chip { cursor: pointer; text-decoration: underline dotted #60a5fa; }
</style>
</head>
<body>
<header>
  <div>
    <h1>Portable Document &amp; Memory Harness</h1>
    <div id="stats" class="muted">Загрузка...</div>
  </div>
  <div class="row">
    <a class="btn-link" href="/api/export/registry.xlsx" download="harness_registry.xlsx">Реестр (.xlsx)</a>
    <a class="btn-link" href="/api/export/registry.csv" download="harness_registry.csv">Реестр (.csv)</a>
    <button class="sec" onclick="exportObsidian()">Граф Obsidian</button>
    <button class="sec" onclick="checkIntegrity()">Целостность</button>
    <button class="sec" onclick="runBackup()">Бэкап БД</button>
    <button class="bad" onclick="safeEject()">Извлечь флешку (Стоп)</button>
    <label class="muted">LLM:</label>
    <select id="profileSelect" onchange="switchProfile()"></select>
  </div>
</header>

<div class="wrap">
  <div id="banner" class="warn" style="display:none;"></div>
  <div id="ejectBanner" class="okbanner" style="display:none;"></div>

  <div id="dropZone" class="dropzone">
    <div class="row">
      <input type="file" id="fileInput" multiple />
      <select id="uploadTopic"><option value="">Автосортировка</option></select>
      <label class="muted" title="Скрыть от облачных AI-агентов через MCP; видно только в Web UI и доверенном оффлайн-MCP"><input type="checkbox" id="uploadPrivate" /> Приватный (local_only)</label>
      <button onclick="uploadSelectedFiles()">Загрузить файлы (PDF / Office / .xls / .rtf / EML / ZIP)</button>
      <button class="sec" onclick="scanInboxes()">Сканировать INBOX</button>
      <span id="uploadStatus" class="muted">Или перетащите пачку файлов сюда / положите в INBOX_DROP_HERE/ (_PRIVATE/ для личных) или data/inbox/</span>
    </div>
  </div>

  <div class="tabs" style="margin-bottom: 14px;">
    <button id="tabbtn-docs" onclick="showTab('docs')">Документы и Markdown</button>
    <button id="tabbtn-graph" class="sec" onclick="showTab('graph')">Граф связей</button>
    <button id="tabbtn-tags" class="sec" onclick="showTab('tags')">Теги и правила</button>
    <button id="tabbtn-search" class="sec" onclick="showTab('search')">Поиск (Теги / Смысл)</button>
    <button id="tabbtn-quarantine" class="sec" onclick="showTab('quarantine')">Карантин <span id="qBadge"></span></button>
    <button id="tabbtn-memory" class="sec" onclick="showTab('memory')">Общая память</button>
    <button id="tabbtn-events" class="sec" onclick="showTab('events')">Встречи и Заметки</button>
    <button id="tabbtn-chat" class="sec" onclick="showTab('chat')">Локальный чат</button>
    <button id="tabbtn-history" class="sec" onclick="showTab('history')">История</button>
    <button id="tabbtn-connect" class="sec" onclick="showTab('connect')">Подключить агента (MCP)</button>
  </div>

  <div id="tab-docs" class="card">
    <div class="row" style="margin-bottom: 12px;">
      <select id="topicFilter" onchange="loadDocs()"><option value="">Все темы</option></select>
      <button class="sec" onclick="loadDocs()">Обновить</button>
    </div>
    <div id="docsList"></div>
    <div id="docDetail" style="margin-top:16px;"></div>
  </div>

  <div id="tab-graph" class="card" style="display:none;">
    <div class="row" style="justify-content:space-between; margin-bottom:10px;">
      <div class="row">
        <select id="graphTopicFilter" onchange="loadGraph()"><option value="">Все темы</option></select>
        <select id="graphRelFilter" onchange="loadGraph()"><option value="">Все типы связей</option></select>
        <button class="sec" onclick="loadGraph()">Обновить граф</button>
        <button onclick="rebuildSemanticRelations()">Пересчитать смысловые связи</button>
      </div>
      <div id="graphStats" class="muted">Загрузка графа...</div>
    </div>
    <div style="background:#0b1220; border:1px solid #334155; border-radius:8px; overflow:hidden;">
      <svg id="graphSvg" viewBox="0 0 960 520" style="width:100%; height:480px; display:block;"></svg>
    </div>
    <div id="graphNodeDetail" class="subcard" style="margin-top:12px;">
      <span class="muted">Нажмите на любой узел графа, чтобы увидеть его связи и открыть документ.</span>
    </div>
    <div class="subcard" style="margin-top:10px;">
      <strong>Связи между документами (<span id="graphEdgesCount">0</span>):</strong>
      <div id="graphEdgesList" class="muted" style="max-height:220px; overflow-y:auto; margin-top:6px;"></div>
    </div>
  </div>

  <div id="tab-tags" class="card" style="display:none;">
    <div class="row" style="justify-content:space-between; margin-bottom:12px;">
      <h3 style="margin:0;">Динамические теги документов и таблиц</h3>
      <button onclick="recheckAllTags()">Перепроверить старые теги по архиву</button>
    </div>
    <div class="subcard">
      <strong>+ Новый тип тега (можно без Regex — по примеру или по колонкам таблиц):</strong>
      <div class="row" style="margin-top:8px;">
        <input id="newDefType" placeholder="Код (латиницей, напр. project_code)" style="width:190px;" />
        <input id="newDefLabel" placeholder="Название (напр. Код проекта)" style="width:180px;" />
        <input id="newDefExample" placeholder="Пример (напр. КД-2026-15)" style="width:180px;" />
        <input id="newDefRegex" placeholder="Regex (заполнится сам или вручную)" style="flex:1; min-width:180px;" />
        <input id="newDefHints" placeholder="Колонки таблиц (через запятую)" style="flex:1; min-width:180px;" />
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
  </div>

  <div id="tab-search" class="card" style="display:none;">
    <div class="row" style="margin-bottom:12px;">
      <input id="searchQuery" style="flex:1;" placeholder="Телефон (+7...), ИНН, БИК, артикул, номер договора или смысловой запрос..." />
      <button onclick="runExact()">Точный поиск</button>
      <button class="sec" onclick="runHybrid()">Смысловой + Гибрид</button>
    </div>
    <div id="searchResults"></div>
  </div>

  <div id="tab-quarantine" class="card" style="display:none;">
    <div class="row" style="justify-content:space-between; margin-bottom:12px;">
      <h3 style="margin:0;">Карантин (битые или запароленные файлы)</h3>
      <button class="sec mini" onclick="loadQuarantine()">Обновить</button>
    </div>
    <div id="quarantineList" class="muted">Загрузка...</div>
  </div>

  <div id="tab-memory" class="card" style="display:none;">
    <div class="row" style="margin-bottom:12px;">
      <input id="memTopic" placeholder="Тема" style="width:160px;" />
      <input id="memFact" placeholder="Сохранить факт в общую память..." style="flex:1;" />
      <button onclick="saveMemory()">Сохранить</button>
    </div>
    <div id="memoryList"></div>
  </div>

  <div id="tab-chat" class="card" style="display:none;">
    <div class="row" style="margin-bottom:12px;">
      <input id="chatInput" style="flex:1;" placeholder="Задать вопрос по документам..." />
      <button onclick="sendChat()">Спросить</button>
    </div>
    <div id="chatOutput"></div>
  </div>

  <div id="tab-history" class="card" style="display:none;">
    <div class="subcard">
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
    <h4 style="margin:12px 0 8px;">Аудит-история БД</h4>
    <div id="historyList"></div>
  </div>

  <div id="tab-events" class="card" style="display:none;">
    <div class="row" style="justify-content:space-between; margin-bottom:10px;">
      <h3 style="margin:0;">Встречи, визиты к врачу, дедлайны и быстрые заметки</h3>
      <a class="btn-link" href="/api/events/calendar.ics" download="harness_events.ics">Скачать календарь (.ics)</a>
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
        <input id="evPlace" placeholder="Адрес / клиника" style="width:180px;" />
        <button onclick="addEvent()">Добавить событие</button>
      </div>
    </div>
    <div class="subcard">
      <strong>+ Быстрая заметка без файла (сразу индексируется и связывается):</strong>
      <div class="row" style="margin-top:8px;">
        <input id="qnTitle" placeholder="Заголовок заметки" style="width:220px;" />
        <input id="qnTopic" placeholder="Тема (напр. Медицина/Врачи)" value="Заметки" style="width:190px;" />
        <input id="qnContent" placeholder="Текст заметки, телефоны, назначения..." style="flex:1; min-width:240px;" />
        <button onclick="createQuickNote()">Сохранить заметку</button>
      </div>
    </div>
    <div id="eventsList" style="margin-top:10px;"></div>
  </div>

  <div id="tab-connect" class="card" style="display:none;">
    <h3 style="margin-top:0;">Подключение AI-агента (MCP)</h3>
    <div id="connectBox" class="muted">Загрузка конфигурации...</div>
  </div>
</div>

<script>
let CURRENT_DOC = null;
let CURRENT_MD_MODE = 'rendered';
let CURRENT_HL = '';
let CURRENT_FOCUS_PAGE = null;
let TOPICS_LIST = [];

function esc(s) {
  return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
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
      html += `<div class="muted" style="margin-top:10px; border-top:1px dashed #334155; padding-top:6px;">${esc(trim.replace(/<!--|-->/g, '').trim())}</div>`;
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
  for (const t of ['docs','graph','tags','search','quarantine','memory','events','chat','history','connect']) {
    document.getElementById('tab-'+t).style.display = (t === name) ? 'block' : 'none';
    const btn = document.getElementById('tabbtn-'+t);
    if (btn) btn.classList.toggle('sec', t !== name);
  }
  if (name === 'graph') loadGraph();
  if (name === 'tags') { loadTagDefs(); loadAllTags(); }
  if (name === 'quarantine') loadQuarantine();
  if (name === 'memory') loadMemory();
  if (name === 'events') loadEvents();
  if (name === 'history') loadHistory();
  if (name === 'connect') loadConnectInfo();
}
async function loadStatus() {
  const s = await (await fetch('/api/status')).json();
  TOPICS_LIST = s.topics || [];
  document.getElementById('stats').innerText =
    `Документов: ${s.stats.documents} | Страниц: ${s.stats.pages} | Таблиц: ${s.stats.tables} | Тегов: ${s.stats.tags || 0} (проверить: ${s.stats.tags_needs_review || 0}) | Связей: ${s.stats.relations} | VLM-стр: ${s.stats.needs_vlm_pages}`;
  document.getElementById('qBadge').innerText = s.quarantine_count > 0 ? `(${s.quarantine_count})` : '';
  const sel = document.getElementById('profileSelect');
  sel.innerHTML = s.available_profiles.map(p => `<option value="${esc(p)}" ${p===s.active_profile?'selected':''}>${esc(p)}</option>`).join('');
  const tf = document.getElementById('topicFilter');
  const cur = tf.value;
  tf.innerHTML = `<option value="">Все темы</option>` + TOPICS_LIST.map(t => `<option value="${esc(t)}">${esc(t)}</option>`).join('');
  tf.value = cur;
  const ut = document.getElementById('uploadTopic');
  if (ut) {
    const ucur = ut.value;
    ut.innerHTML = `<option value="">Автосортировка</option>` + TOPICS_LIST.filter(t => t !== 'Без_темы').map(t => `<option value="${esc(t)}">${esc(t)}</option>`).join('');
    ut.value = ucur;
  }
  if (s.pending_inbox_files > 0) {
    document.getElementById('uploadStatus').innerText = `Во входящих папках (INBOX_DROP_HERE/ и data/inbox/) ждут файлы: ${s.pending_inbox_files} шт. — нажмите «Сканировать INBOX».`;
  }
  const b = document.getElementById('banner');
  if (s.quality_warning) { b.style.display = 'block'; b.innerText = `[${s.quality_tier}] ${s.quality_warning}`; }
  else { b.style.display = 'none'; }
}
async function runBackup() {
  const res = await (await fetch('/api/backup', {method:'POST'})).json();
  alert('WAL сброшен, резервная копия создана: ' + res.backup_path);
}
async function checkIntegrity() {
  const r = await (await fetch('/api/integrity')).json();
  alert([
    `Целостность: ${r.ok ? 'OK' : 'ОШИБКА'}`,
    `SQLite PRAGMA: ${r.integrity_check} | FK нарушений: ${r.fk_violations}`,
    `Документов: ${r.documents} | Страниц: ${r.pages} (FTS5: ${r.pages_fts}, триграммы: ${r.pages_fts_trigram}, vec: ${r.vec_pages ?? '-'})`,
    `Потерянных файлов на диске: ${(r.missing_files || []).length}`
  ].join('\\n'));
}
async function exportObsidian() {
  const res = await (await fetch('/api/export/obsidian', {method:'POST'})).json();
  alert(`Граф Obsidian обновлён: ${res.documents_exported} док., ${res.links_written} связей.\\nПапка: ${res.vault_dir}`);
}
async function scanInboxes() {
  const st = document.getElementById('uploadStatus');
  st.innerText = 'Сканирую INBOX_DROP_HERE/ и data/inbox/ ...';
  const res = await (await fetch('/api/inbox/scan', {method:'POST'})).json();
  st.innerText = `Готово: обработано файлов из INBOX: ${res.processed}.`;
  await loadStatus(); await loadDocs();
}
async function safeEject() {
  if (!confirm('Сбросить WAL, сделать резервную копию и остановить сервер для извлечения флешки?')) return;
  const res = await (await fetch('/api/eject', {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({shutdown: true})
  })).json();
  const eb = document.getElementById('ejectBanner');
  eb.style.display = 'block';
  eb.innerText = res.message + ' Бэкап: ' + res.backup_path;
}
async function switchProfile() {
  const profile = document.getElementById('profileSelect').value;
  await fetch('/api/profile', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({profile})});
  await loadStatus();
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
  await loadStatus(); await loadDocs();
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
  const topic = document.getElementById('topicFilter').value;
  const docs = await (await fetch('/api/documents?topic=' + encodeURIComponent(topic))).json();
  document.getElementById('docsList').innerHTML = docs.map(d =>
    `<div class="doc-item" onclick="CURRENT_HL=''; viewDoc('${esc(d.doc_id)}')">
      <div><strong>${esc(d.filename)}</strong> — <span class="muted">${esc(d.topic)} | ${d.page_count} стр.</span> ${badge(d.quality_tier)} ${extraBadges(d)}</div>
      <div class="muted">${esc(d.summary || '')}</div>
    </div>`
  ).join('') || '<div class="muted">Архив пуст. Загрузите файлы вверху или положите в INBOX_DROP_HERE/ / data/inbox/</div>';
}
async function togglePrivacy(docId, currentLevel) {
  const next = currentLevel === 'local_only' ? 'standard' : 'local_only';
  await fetch(`/api/documents/${encodeURIComponent(docId)}/privacy`, {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({privacy_level: next})
  });
  await loadStatus(); await loadDocs(); await viewDoc(docId);
}
async function saveDocMetadata(docId) {
  const topic = document.getElementById('editDocTopic').value;
  const summary = document.getElementById('editDocSummary').value;
  await fetch(`/api/documents/${encodeURIComponent(docId)}/metadata`, {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({topic, summary})
  });
  await loadStatus(); await loadDocs(); await viewDoc(docId);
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
    await loadStatus();
    await viewDoc(docId);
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
      <div class="subcard" id="pageCard_${p.page_num}" style="${p.page_num === CURRENT_FOCUS_PAGE ? 'outline: 2px solid #38bdf8;' : ''}">
        <div class="row" style="justify-content:space-between;">
          <div><strong>Страница ${p.page_num}</strong> ${p.needs_vlm_ocr ? '<span class="badge badge-vlm">needs_vlm_ocr (сложный скан)</span>' : ''}</div>
          <button class="sec mini" onclick="togglePageRender('${esc(CURRENT_DOC.doc_id)}', ${p.page_num})">Показать скан страницы (PNG)</button>
        </div>
        <div class="md-view" style="margin-top:6px;">${renderSimpleMarkdown(p.text)}</div>
        ${p.screenshot_url ? `<div><img class="vlm-shot" src="${esc(p.screenshot_url)}" alt="Page ${p.page_num}" /></div>` : ''}
        <div id="pageRenderBox_${p.page_num}"></div>
        <details style="margin-top:8px;">
          <summary class="muted" style="cursor:pointer;">✎ Расшифровать / исправить текст страницы ${p.page_num}</summary>
          <textarea id="pageMdEdit_${p.page_num}" rows="6" style="width:100%; box-sizing:border-box; margin-top:6px;">${esc(p.text)}</textarea>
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
  alert('Markdown скопирован в буфер обмена');
}
function copyText(txt) {
  navigator.clipboard.writeText(txt);
  alert('Скопировано в буфер обмена');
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
  const rels = (d.related_documents || []).map(r =>
    `<span class="tag-chip" onclick="CURRENT_HL=''; viewDoc('${esc(r.target_doc_id)}')">${esc(r.target_filename)}</span> [${esc(r.relation_type)}: ${esc(r.shared_value)}]`
  ).join('<br/>');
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

  document.getElementById('docDetail').innerHTML = `
    <div class="card">
      <div class="row" style="justify-content:space-between;">
        <h3 style="margin:0;">${esc(d.filename)} ${badge(d.quality_tier)} ${extraBadges(d)}</h3>
        <div class="row">
          <a class="btn-link" href="/api/documents/${encodeURIComponent(d.doc_id)}/original?inline=1" target="_blank">Открыть оригинал</a>
          <a class="btn-link" href="/api/documents/${encodeURIComponent(d.doc_id)}/original" download="${esc(d.original_filename || d.filename)}">Скачать оригинал</a>
          <button class="sec" onclick="togglePrivacy('${esc(d.doc_id)}', '${esc(d.privacy_level)}')">
            ${d.privacy_level === 'local_only' ? 'Разрешить внешний MCP' : 'Сделать local_only (закрыть от MCP)'}
          </button>
        </div>
      </div>
      ${d.quality_warning ? `<div class="warn" style="margin-top:10px;">${esc(d.quality_warning)}</div>` : ''}
      <div style="margin-top:8px;"><strong>Исходный файл:</strong> <code>${esc(d.original_filename || d.filename)}</code> | <strong>Архив:</strong> <code>${esc(d.archive_path)}</code> | <strong>Markdown:</strong> <code>${esc(d.md_path)}</code></div>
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

      <div class="subcard">
        <div class="row" style="justify-content:space-between; margin-bottom:8px;">
          <strong>Просмотр Markdown</strong>
          <div class="row">
            <button class="sec mini" onclick="setMdMode('rendered')">Форматированный</button>
            <button class="sec mini" onclick="setMdMode('raw')">Исходный .md</button>
            <button class="sec mini" onclick="setMdMode('pages')">По страницам + VLM</button>
            <button class="sec mini" onclick="copyDocMarkdown()">Копировать .md</button>
            <a class="btn-link" href="/api/documents/${encodeURIComponent(d.doc_id)}/markdown/raw" target="_blank">Открыть / Скачать .md</a>
          </div>
        </div>
        <div id="mdContentBox"></div>
      </div>

      <div class="subcard">
        <div class="row" style="justify-content:space-between;">
          <strong>Теги документа и таблиц (${(d.tags || []).length}):</strong>
          <button class="ok" onclick="verifyAllDocTags('${esc(d.doc_id)}')">✓ Подтвердить все теги документа</button>
        </div>
        <div class="row" style="margin:8px 0;">
          <input id="addTagType" placeholder="Тип тега (напр. project_code)" style="width:180px;" />
          <input id="addTagVal" placeholder="Значение" style="flex:1;" />
          <input id="addTagTbl" type="number" min="0" value="0" title="0 = весь документ, >=1 = номер таблицы" style="width:70px;" />
          <button class="mini" onclick="addDocTag('${esc(d.doc_id)}')">+ Добавить тег</button>
        </div>
        ${tagsHtml}
      </div>

      <div class="subcard"><strong>Связанные документы:</strong><div class="muted" style="margin-top:4px;">${rels || 'пока не найдено'}</div></div>
      <div class="subcard"><strong>Таблицы (${(d.tables || []).length}):</strong>${tbls}</div>
    </div>`;
  renderDocMarkdownBox();
  if (CURRENT_FOCUS_PAGE) {
    const pc = document.getElementById(`pageCard_${CURRENT_FOCUS_PAGE}`);
    if (pc) pc.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }
}
async function loadTagDefs() {
  const defs = await (await fetch('/api/tag-definitions')).json();
  document.getElementById('tagDefsList').innerHTML = defs.map(td =>
    `<div style="padding:4px 0; border-bottom:1px solid #1e293b;">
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
  document.getElementById('tagPreviewBox').innerHTML = `Сгенерирован Regex: <code>${esc(data.generated_regex || 'нет')}</code> | Найдено совпадений: <strong>${data.match_count}</strong> в ${data.documents_matched} док.<br/>${samples}`;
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
  document.getElementById('tagDefStatus').innerText = `Правило сохранено (${data.tag_type}). Проверено документов: ${data.documents_checked}, добавлено тегов: ${data.added}, новых связей: ${data.new_relations}.`;
  await loadStatus(); await loadTagDefs(); await loadAllTags();
}
async function recheckAllTags() {
  const data = await (await fetch('/api/tags/recheck', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({mark_stale_needs_review: true})
  })).json();
  alert(`Перепроверено документов: ${data.documents_checked}. Добавлено: ${data.added}, помечено на проверку: ${data.flagged_needs_review}, связей: ${data.new_relations}`);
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
        <strong style="cursor:pointer; color:#93c5fd;" onclick="showTab('docs'); CURRENT_HL='${esc(t.value)}'; viewDoc('${esc(t.doc_id)}')">${esc(t.filename)}</strong>
        — <strong>${esc(t.label)}</strong>: <code>${esc(t.value)}</code>
        <span class="muted">стр.${t.page_num}${t.table_idx > 0 ? ` <span class="badge badge-tbl">Табл. #${t.table_idx}</span>` : ''}</span>
        ${tagStatusBadge(t.status)}
      </div>
      <div class="row">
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
  alert(`Результат: ${data.status}${data.reason ? ' — ' + data.reason : ''}`);
  await loadStatus(); await loadQuarantine(); await loadDocs();
}
async function runExact() {
  const q = document.getElementById('searchQuery').value;
  const res = await (await fetch('/api/search/exact?q=' + encodeURIComponent(q))).json();
  document.getElementById('searchResults').innerHTML =
    `<h4>Совпадения в тегах и сущностях (${res.entity_matches.length})</h4>` +
    res.entity_matches.map(e => `<div><strong style="cursor:pointer; color:#93c5fd;" onclick="showTab('docs'); CURRENT_HL='${esc(e.value)}'; viewDoc('${esc(e.doc_id)}')">${esc(e.filename)}</strong> стр.${e.page_num}${e.table_idx > 0 ? ` [Табл.#${e.table_idx}]` : ''} — ${esc(e.entity_type)}: <code>${esc(e.value)}</code></div>`).join('') +
    `<h4>Текстовые совпадения (${res.text_matches.length})</h4>` +
    res.text_matches.map(t => `<div style="margin-bottom:8px;"><strong style="cursor:pointer; color:#93c5fd;" onclick="showTab('docs'); CURRENT_HL='${esc(q)}'; viewDoc('${esc(t.doc_id)}')">${esc(t.filename)}</strong> стр.${t.page_num}: <span class="muted">${esc(t.snippet)}</span></div>`).join('');
}
async function runHybrid() {
  const q = document.getElementById('searchQuery').value;
  const res = await (await fetch('/api/search/hybrid?q=' + encodeURIComponent(q))).json();
  document.getElementById('searchResults').innerHTML = res.map(r =>
    `<div style="margin-bottom:10px;"><strong style="cursor:pointer; color:#93c5fd;" onclick="showTab('docs'); CURRENT_HL=''; viewDoc('${esc(r.doc_id)}')">${esc(r.filename)}</strong> стр.${r.page_num} [${esc(r.topic)}] ${badge(r.quality_tier)}<div class="muted">${esc(r.snippet)}</div></div>`
  ).join('');
}
async function loadMemory() {
  const items = await (await fetch('/api/memory')).json();
  document.getElementById('memoryList').innerHTML = items.map(m =>
    `<div style="border-bottom:1px solid #334155; padding:8px 0;">
      <strong>[${esc(m.topic)}]</strong> ${badge(m.quality_tier)} <span class="muted">${esc(m.author_agent)} | ${esc(m.created_at)}</span>
      <div>${esc(m.fact)}</div>
    </div>`
  ).join('') || '<div class="muted">Память пока пуста.</div>';
}
async function saveMemory() {
  const topic = document.getElementById('memTopic').value || 'Общее';
  const fact = document.getElementById('memFact').value;
  if (!fact) return;
  await fetch('/api/memory', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({topic, fact})});
  document.getElementById('memFact').value = '';
  loadMemory();
}
async function sendChat() {
  const query = document.getElementById('chatInput').value;
  document.getElementById('chatOutput').innerHTML = '<div class="muted">Думаю...</div>';
  const r = await (await fetch('/api/chat', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({query})})).json();
  document.getElementById('chatOutput').innerHTML =
    (r.quality_warning ? `<div class="warn">${esc(r.quality_warning)}</div>` : '') +
    `<pre>${esc(r.answer)}</pre>`;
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
    `<div class="muted" style="padding:4px 0;">${esc(h.created_at)} | <strong>${esc(h.event_type)}</strong> | ${esc(h.actor)} | ${esc(JSON.stringify(h.details))}</div>`
  ).join('');
}
async function registerClient(client) {
  const r = await fetch('/api/connect-register', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({client})
  });
  const d = await r.json();
  alert(r.ok ? `Прописано в ${d.written_path} (резервная копия .bak создана). Откройте новый чат у агента.` : `Ошибка: ${d.detail}`);
  await loadConnectInfo();
}
async function unregisterClient(client) {
  const r = await fetch('/api/connect-unregister', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({client})
  });
  const d = await r.json();
  alert(r.ok ? (d.removed ? `Удалена глобальная запись из ${d.target_path} (бэкап .bak сохранён).` : `Запись в ${d.target_path} не найдена.`) : `Ошибка: ${d.detail}`);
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
  if (d.ok) alert('Настройки приватности MCP сохранены в config.toml. Перезапустите MCP-сессию агента при необходимости.');
  await loadConnectInfo();
}
async function pruneScreenshots() {
  const d = await (await fetch('/api/maintenance/prune-screenshots', { method: 'POST' })).json();
  alert(`Кэш PNG очищен: удалено файлов ${d.deleted_files}, сохранено VLM-сканов: ${d.kept_vlm_screenshots}.`);
  await loadDoctorBox();
}
async function loadEvents() {
  const rows = await (await fetch('/api/events?include_past=true')).json();
  document.getElementById('eventsList').innerHTML = rows.map(e => `
    <div class="item">
      <div class="row" style="justify-content:space-between;">
        <div>
          <strong>${esc(e.event_date)} ${e.event_time ? esc(e.event_time) : ''}</strong> — ${esc(e.title)}
          <span class="tag">${esc(e.category)}</span>
          <span class="badge">${esc(e.status)}</span>
        </div>
        <div class="row">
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
  if (!title || !event_date) { alert('Укажите название и дату.'); return; }
  await fetch('/api/events', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({
      title,
      event_date,
      event_time: document.getElementById('evTime').value.trim(),
      category: document.getElementById('evCategory').value,
      location: document.getElementById('evPlace').value.trim(),
    }),
  });
  document.getElementById('evTitle').value = '';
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
  if (!title || !content) { alert('Укажите заголовок и текст заметки.'); return; }
  const topic = document.getElementById('qnTopic').value.trim() || 'Заметки';
  await fetch('/api/notes/quick', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ title, content, topic }),
  });
  document.getElementById('qnTitle').value = '';
  document.getElementById('qnContent').value = '';
  await loadStatus();
  await loadDocs();
  alert('Заметка сохранена и проиндексирована.');
}
async function rebuildSemanticRelations() {
  const r = await fetch('/api/relations/rebuild', { method: 'POST' });
  const d = await r.json();
  await loadStatus();
  await loadGraph();
  alert(`Проверено документов: ${d.documents_checked}, добавлено смысловых связей: ${d.new_relations}`);
}
async function loadDoctorBox() {
  const box = document.getElementById('doctorBox');
  if (!box) return;
  box.innerHTML = '<span class="muted">Проверка системы...</span>';
  const d = await (await fetch('/api/doctor')).json();
  const okBadge = (ok, label) => `<span class="tag" style="border-color:${ok ? '#065f46' : '#991b1b'}; color:${ok ? '#6ee7b7' : '#fca5a5'};">${ok ? '✓' : '✗'} ${esc(label)}</span>`;
  const clientsHtml = Object.entries(d.mcp_clients || {}).map(([name, info]) => {
    const label = info.registered ? `${name}: подключён` : (info.detected ? `${name}: не подключён` : `${name}: не найден`);
    return okBadge(info.registered, label);
  }).join(' ');
  box.innerHTML = `
    <div style="margin-top:8px;">
      ${okBadge(d.ok, 'Система: ' + d.platform + ' (Py ' + d.python_version + ')')}
      ${okBadge(d.ocria_nano_ok, 'OCRia-nano')}
      ${okBadge((d.embedder_dim || 0) > 0, 'Embedder ' + (d.embedder_dim || 0) + 'd')}
      ${okBadge(d.db_integrity && d.db_integrity.ok, 'БД целостность')}
      ${okBadge(d.all_os_bundle && d.all_os_bundle.ocria_x86_u8_present, 'x86 OCR')}
      ${okBadge(d.optional_offline && d.optional_offline.gguf_present, 'Локальная GGUF')}
      ${okBadge(!d.encrypt_vault || d.master_key_set, d.encrypt_vault ? (d.master_key_set ? 'Шифрование: ВКЛ' : 'Шифрование: НЕТ КЛЮЧА') : 'Шифрование: ВЫКЛ')}
    </div>
    <div style="margin-top:8px;"><strong>MCP-клиенты:</strong> ${clientsHtml}</div>
    ${(d.missing || []).length ? `<div class="warn" style="margin-top:8px;">Не хватает: ${esc(d.missing.join(', '))}</div>` : ''}
    ${(d.recommendations || []).length ? `<div class="muted" style="margin-top:6px;">${esc(d.recommendations.join(' | '))}</div>` : ''}
  `;
}
async function syncDoctor() {
  const box = document.getElementById('doctorBox');
  if (box) box.innerHTML = '<span class="muted">Синхронизация и донастройка под систему...</span>';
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
      К системе через MCP может подключиться любой AI-агент или харнес.
      При работе с <strong>онлайн/облачной моделью</strong> (Claude, Gemini, GPT и т.д.) открытые документы (<code>standard</code>) отправляются её провайдеру.
      Личные файлы кладите в <code>INBOX_DROP_HERE/_PRIVATE/</code> (или отмечайте <code>local_only</code>) — стандартные конфиги (<code>.mcp.json</code> и др.) полностью скрывают их от агентов.
      Для <strong>100% локальных оффлайн-моделей/харнесов</strong> (Ollama, LM Studio, llama.cpp и др.) можно подключиться через <code>offline_local_mcp.json</code> (открывает <code>local_only</code>).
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
      <div>Inbox (сюда кидать файлы, <code>_PRIVATE/</code> для личных): <code>${esc(c.inbox_dir)}</code></div>
      <div>Parsed Markdown (.md): <code>${esc(c.parsed_dir)}</code></div>
    </div>
  `;
  loadDoctorBox();
}
let GRAPH_CACHE = { nodes: [], edges: [] };
function topicColor(topic) {
  const palette = ['#3b82f6','#10b981','#f59e0b','#a855f7','#ec4899','#06b6d4','#64748b'];
  const idx = Math.max(0, TOPICS_LIST.indexOf(topic));
  return palette[idx % palette.length];
}
function selectGraphNode(docId) {
  const n = (GRAPH_CACHE.nodes || []).find(x => x.id === docId);
  if (!n) return;
  const rels = (GRAPH_CACHE.edges || []).filter(e => e.source === docId || e.target === docId);
  document.getElementById('graphNodeDetail').innerHTML = `
    <div class="row" style="justify-content:space-between;">
      <div>
        <strong>${esc(n.filename)}</strong> — <span class="muted">${esc(n.topic)} | ${n.page_count} стр.</span>
        ${badge(n.quality_tier)} ${!n.is_active ? '<span class="badge badge-old">Устарел</span>' : ''}
        ${n.privacy_level === 'local_only' ? '<span class="badge badge-priv">local_only</span>' : ''}
      </div>
      <button onclick="showTab('docs'); viewDoc('${esc(n.id)}')">Открыть документ и Markdown</button>
    </div>
    <div class="muted" style="margin:6px 0;">${esc(n.summary || '')}</div>
    <div><strong>Связи (${rels.length}):</strong> ${rels.map(e => {
      const otherId = e.source === docId ? e.target : e.source;
      const otherName = e.source === docId ? e.target_filename : e.source_filename;
      return `<span class="badge badge-tbl" style="cursor:pointer;" onclick="selectGraphNode('${esc(otherId)}')">${esc(otherName)} [${esc(e.relation_type)}: ${esc(e.shared_value)}]</span>`;
    }).join(' ') || '<span class="muted">Нет связей</span>'}</div>
  `;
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
  document.getElementById('graphEdgesList').innerHTML = (data.edges || []).slice(0, 120).map(e =>
    `<div style="padding:3px 0; border-bottom:1px solid #1e293b;">
      <strong style="cursor:pointer; color:#93c5fd;" onclick="selectGraphNode('${esc(e.source)}')">${esc(e.source_filename)}</strong>
      ${e.directed ? ' → ' : ' ↔ '}
      <strong style="cursor:pointer; color:#93c5fd;" onclick="selectGraphNode('${esc(e.target)}')">${esc(e.target_filename)}</strong>
      <span class="badge badge-tbl">${esc(e.relation_type)}</span> <code>${esc(e.shared_value)}</code>
    </div>`
  ).join('') || '<div class="muted">Связей пока нет (загрузите несколько документов с общими реквизитами).</div>';

  const svg = document.getElementById('graphSvg');
  while (svg.firstChild) svg.removeChild(svg.firstChild);
  const ns = 'http://www.w3.org/2000/svg';
  const W = 960, H = 520;
  const nodes = data.nodes || [];
  if (!nodes.length) {
    const t = document.createElementNS(ns, 'text');
    t.setAttribute('x', '480'); t.setAttribute('y', '260'); t.setAttribute('text-anchor', 'middle');
    t.setAttribute('fill', '#94a3b8'); t.setAttribute('font-size', '15');
    t.textContent = 'Нет документов для отображения графа';
    svg.appendChild(t);
    return;
  }
  const pos = {};
  const cx = W / 2, cy = H / 2, rad = Math.min(W, H) * 0.36;
  const ordered = [...nodes].sort((a, b) => (a.topic || '').localeCompare(b.topic || '') || a.filename.localeCompare(b.filename));
  ordered.forEach((n, idx) => {
    const angle = (2 * Math.PI * idx) / ordered.length - Math.PI / 2;
    const ring = ordered.length > 14 && (idx % 2 === 1) ? 0.68 : 1.0;
    pos[n.id] = { x: cx + rad * ring * Math.cos(angle), y: cy + rad * ring * Math.sin(angle) };
  });

  (data.edges || []).forEach(e => {
    const p1 = pos[e.source], p2 = pos[e.target];
    if (!p1 || !p2) return;
    const line = document.createElementNS(ns, 'line');
    line.setAttribute('x1', p1.x); line.setAttribute('y1', p1.y);
    line.setAttribute('x2', p2.x); line.setAttribute('y2', p2.y);
    line.setAttribute('stroke', e.relation_type === 'supersedes' ? '#f59e0b' : (e.directed ? '#a855f7' : '#475569'));
    line.setAttribute('stroke-width', e.directed ? '2' : '1.4');
    if (e.relation_type === 'supersedes') line.setAttribute('stroke-dasharray', '5,4');
    const title = document.createElementNS(ns, 'title');
    title.textContent = `${e.source_filename} — ${e.target_filename} (${e.relation_type}: ${e.shared_value})`;
    line.appendChild(title);
    svg.appendChild(line);
  });

  ordered.forEach(n => {
    const p = pos[n.id];
    const g = document.createElementNS(ns, 'g');
    g.style.cursor = 'pointer';
    g.onclick = () => selectGraphNode(n.id);
    const r = Math.min(24, 11 + Math.sqrt(n.degree || 0) * 3);
    const c = document.createElementNS(ns, 'circle');
    c.setAttribute('cx', p.x); c.setAttribute('cy', p.y); c.setAttribute('r', String(r));
    c.setAttribute('fill', topicColor(n.topic));
    c.setAttribute('fill-opacity', n.is_active ? '0.9' : '0.45');
    c.setAttribute('stroke', n.privacy_level === 'local_only' ? '#ef4444' : '#e2e8f0');
    c.setAttribute('stroke-width', n.privacy_level === 'local_only' ? '2.5' : '1.5');
    if (!n.is_active) c.setAttribute('stroke-dasharray', '3,3');
    const ttl = document.createElementNS(ns, 'title');
    ttl.textContent = `${n.filename} [${n.topic}] (связей: ${n.degree})`;
    c.appendChild(ttl);
    g.appendChild(c);

    const lbl = document.createElementNS(ns, 'text');
    lbl.setAttribute('x', p.x); lbl.setAttribute('y', p.y + r + 13);
    lbl.setAttribute('text-anchor', 'middle'); lbl.setAttribute('fill', '#cbd5e1'); lbl.setAttribute('font-size', '11');
    const shortName = n.filename.length > 22 ? n.filename.slice(0, 19) + '...' : n.filename;
    lbl.textContent = shortName;
    g.appendChild(lbl);
    svg.appendChild(g);
  });
}
(function bootHarnessUi() {
  loadStatus();
  loadDocs();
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
