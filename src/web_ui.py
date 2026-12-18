"""Lightweight offline FastAPI web UI for browsing archive, viewing Markdown/tables/VLM pages, managing dynamic tags, quarantine, registry export, memory, backups, and MCP setup."""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import threading
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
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
from .logging_utils import log_event, read_recent_logs
from .obsidian_export import export_obsidian_vault as run_export_obsidian_vault
from .parser import extract_entities, extract_markdown_tables, render_pdf_page_png

app = FastAPI(title="DocVault — Portable Document Harness")

_EMBEDDER_CACHE: dict[tuple[str, str, int], LocalEmbedder] = {}



class MemoryRequest(BaseModel):
    topic: str
    fact: str
    doc_id: str = ""
    privacy_level: str = "standard"


class MemoryUpdateRequest(BaseModel):
    topic: str | None = None
    fact: str | None = None
    privacy_level: str | None = None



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


def _get_embedder(cfg: HarnessConfig) -> LocalEmbedder:
    key = (cfg.embedding_model_name, str(cfg.embedder_cache_dir), id(LocalEmbedder))
    emb = _EMBEDDER_CACHE.get(key)
    if emb is None:
        emb = LocalEmbedder(cfg.embedding_model_name, cfg.embedder_cache_dir)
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
    cfg, db, _ = _runtime()
    tier = "raw:no_llm"
    warn = "Анализ и поиск выполняет внешний AI-агент по MCP."
    priv_dir = str(cfg.extra_inbox_dirs[0] / "_PRIVATE") if cfg.extra_inbox_dirs else ""
    return {
        "brand": "DocVault",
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


@app.post("/api/backup")
def api_backup() -> dict[str, Any]:
    cfg, db, _ = _runtime()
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


@app.post("/api/upload")
async def api_upload(
    file: UploadFile = File(...),
    topic: str = Form(default=""),
    privacy_level: str = Form(default="standard"),
) -> dict[str, Any]:
    cfg, db, parser, embedder = build_pipeline()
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
    cfg, db, _ = _runtime()
    allow_local = cfg.export_local_only_to_obsidian if include_local_only is None else bool(include_local_only)
    res = run_export_obsidian_vault(cfg, db, allow_local_only=allow_local)
    log_event(cfg.logs_dir, "web_ui", "obsidian_export", {"documents_exported": res.get("documents_exported")})
    return res


@app.get("/api/documents")
def api_documents(
    topic: str | None = Query(default=None),
    privacy: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    _, db, _ = _runtime()
    priv = privacy if privacy in {"standard", "local_only"} else None
    return db.list_documents(topic=topic or None, limit=200, allow_local_only=True, privacy_level=priv)


@app.get("/api/documents/{doc_id}")
def api_document_detail(doc_id: str) -> dict[str, Any]:
    cfg, db, _ = _runtime()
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
    cfg, db, _ = _runtime()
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


@app.get("/api/documents/{doc_id}/download")
def api_document_download(doc_id: str, kind: str = Query(default="original")) -> Response:
    from urllib.parse import quote

    cfg, db, _ = _runtime()
    passport = db.get_document_passport(doc_id, allow_local_only=True)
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

    cand_paths = (
        [str(passport.get("archive_path") or ""), str(passport.get("original_path") or "")]
        if kind == "archive"
        else [str(passport.get("original_path") or ""), str(passport.get("archive_path") or "")]
    )
    abs_path: Path | None = None
    for rel in cand_paths:
        if not rel:
            continue
        p = resolve_path(rel, cfg.root_dir).resolve()
        if p.is_relative_to(cfg.root_dir.resolve()) and p.is_file():
            abs_path = p
            break
    if abs_path is None:
        raise HTTPException(status_code=404, detail="File not found")
    dl_name = passport["filename"] if kind == "archive" else (passport.get("original_filename") or passport["filename"])
    return FileResponse(path=str(abs_path), filename=dl_name, content_disposition_type="attachment")


@app.post("/api/documents/download-zip")
def api_documents_download_zip(req: DownloadZipRequest) -> Response:
    import zipfile

    cfg, db, _ = _runtime()
    docs = db.list_documents(topic=req.topic.strip() or None, limit=500, allow_local_only=True)
    if req.doc_ids:
        wanted = set(req.doc_ids)
        docs = [d for d in docs if d["doc_id"] in wanted]
    if not docs:
        raise HTTPException(status_code=404, detail="Нет документов для архива")

    buf = io.BytesIO()
    used_names: set[str] = set()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for d in docs:
            did = d["doc_id"]
            passport = db.get_document_passport(did, allow_local_only=True)
            if not passport:
                continue
            src_abs: Path | None = None
            for rel in (str(passport.get("archive_path") or ""), str(passport.get("original_path") or "")):
                if not rel:
                    continue
                p = resolve_path(rel, cfg.root_dir).resolve()
                if p.is_relative_to(cfg.root_dir.resolve()) and p.is_file():
                    src_abs = p
                    break
            topic_dir = str(passport.get("topic") or "Разное").replace("/", "_")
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
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="docvault_export.zip"'},
    )


@app.post("/api/documents/{doc_id}/metadata")
def api_update_document_metadata(doc_id: str, req: MetadataUpdateRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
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
    cfg, db, _ = _runtime()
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
    cfg, db, _ = _runtime()
    passport = db.get_document_passport(doc_id, allow_local_only=True)
    if not passport:
        raise HTTPException(status_code=404, detail="Document not found")
    full_md = _read_doc_markdown_text(cfg, db, passport)
    return PlainTextResponse(content=full_md, media_type="text/markdown; charset=utf-8")


@app.post("/api/documents/{doc_id}/pages/{page_num}/markdown")
def api_update_page_markdown(doc_id: str, page_num: int, req: PageMarkdownUpdateRequest) -> dict[str, Any]:
    cfg, db, embedder = _runtime()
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
    cfg, db, _ = _runtime()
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
    cfg, db, _ = _runtime()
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
    _, db, _ = _runtime()
    tables = db.get_tables(doc_id, allow_local_only=True)
    for tbl in tables:
        if int(tbl["table_idx"]) == table_idx and (page_num is None or int(tbl["page_num"]) == page_num):
            return PlainTextResponse(content="\ufeff" + tbl["csv_text"], media_type="text/csv; charset=utf-8")
    raise HTTPException(status_code=404, detail="Table not found")


@app.post("/api/documents/{doc_id}/privacy")
def api_set_privacy(doc_id: str, req: PrivacyRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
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
    _, db, _ = _runtime()
    return db.list_tag_definitions()


@app.post("/api/tag-definitions/preview")
def api_preview_tag_rule(req: TagPreviewRequest) -> dict[str, Any]:
    _, db, _ = _runtime()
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
    _, db, _ = _runtime()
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
    cfg, db, _ = _runtime()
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
    cfg, db, _ = _runtime()
    res = db.verify_all_document_tags(doc_id, actor="web_ui_user", allow_local_only=True)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Document not found"))
    _seal(cfg)
    return res


@app.post("/api/tags/{tag_id}/review")
def api_review_tag(tag_id: int, req: ReviewTagRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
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
    cfg, db, _ = _runtime()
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
    cfg, db, parser, embedder = build_pipeline()
    res = retry_quarantine_file(req.filename, cfg, db, parser, embedder, password=req.password or None)
    log_event(cfg.logs_dir, "web_ui", "quarantine_retry", {"filename": req.filename, "status": res.get("status")})
    if res.get("status") == "error":
        raise HTTPException(status_code=404, detail=res.get("error", "File not found"))
    return res


@app.get("/api/export/registry.csv", response_class=PlainTextResponse)
def api_export_registry_csv(topic: str | None = Query(default=None)) -> PlainTextResponse:
    _, db, _ = _runtime()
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

    _, db, _ = _runtime()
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
    cfg, db, _ = _runtime()
    res = db.prune_non_vlm_screenshots(cfg.root_dir, parsed_dir=cfg.parsed_dir)
    _seal(cfg)
    log_event(cfg.logs_dir, "web_ui", "screenshots_pruned", res)
    return res


@app.get("/api/vlm-pages")
def api_vlm_pages() -> list[dict[str, Any]]:
    _, db, _ = _runtime()
    return db.list_needs_vlm_pages(limit=100, allow_local_only=True)


@app.get("/api/memory")
def api_memory(
    q: str = Query(default=""),
    topic: str | None = Query(default=None),
    doc_id: str | None = Query(default=None),
    privacy: str | None = Query(default=None),
    limit: int = Query(default=100),
) -> list[dict[str, Any]]:
    _, db, embedder = _runtime()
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
    cfg, db, embedder = _runtime()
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
    cfg, db, embedder = _runtime()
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
    cfg, db, _ = _runtime()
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
    _, db, _ = _runtime()
    return db.get_history(limit=50)


@app.get("/api/logs")
def api_logs(file: str = Query(default="harness.log"), limit: int = Query(default=120)) -> dict[str, Any]:
    cfg, _, _ = _runtime()
    lines = read_recent_logs(cfg.logs_dir, limit=limit, log_name=file)
    return {"file": file, "logs_dir": str(cfg.logs_dir), "lines": lines}


@app.get("/api/integrity")
def api_integrity() -> dict[str, Any]:
    cfg, db, _ = _runtime()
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
    include_entities: bool = Query(default=False),
    include_topics: bool = Query(default=False),
    hide_semantic: bool = Query(default=False),
    limit_nodes: int = Query(default=120),
) -> dict[str, Any]:
    _, db, _ = _runtime()
    return db.get_graph_data(
        topic=topic or None,
        relation_type=relation_type or None,
        allow_local_only=True,
        limit_nodes=max(10, min(500, int(limit_nodes))),
        include_entities=include_entities,
        include_topics=include_topics,
        hide_semantic=hide_semantic,
    )


@app.post("/api/relations/rebuild")
def api_relations_rebuild() -> dict[str, Any]:
    cfg, db, _ = _runtime()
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
    cfg, _, _ = _runtime()
    import setup as harness_setup

    return harness_setup.run_doctor(cfg)


@app.post("/api/doctor/sync")
def api_doctor_sync() -> dict[str, Any]:
    cfg, _, _ = _runtime()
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
    _, db, _ = _runtime()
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
    cfg, db, _ = _runtime()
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
    return PlainTextResponse(
        ics,
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="harness_events.ics"'},
    )


@app.post("/api/notes/quick")
def api_quick_note(req: QuickNoteRequest) -> dict[str, Any]:
    import re
    import tempfile

    cfg, db, embedder = _runtime()
    _, _, parser, _ = build_pipeline(cfg)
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
    _, db, _ = _runtime()
    return db.get_daily_brief(days_ahead=days_ahead, allow_local_only=True)


@app.get("/api/todos")
def api_list_todos(
    done: int | None = Query(default=None),
    topic: str | None = Query(default=None),
    doc_id: str | None = Query(default=None),
    notebook_id: int | None = Query(default=None),
    privacy: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    _, db, _ = _runtime()
    done_flag = None if done is None else bool(done)
    priv = privacy if privacy in {"standard", "local_only"} else None
    return db.list_todos(
        done=done_flag,
        topic=topic or None,
        doc_id=doc_id or None,
        notebook_id=notebook_id,
        privacy_level=priv,
        allow_local_only=True,
        limit=300,
    )


@app.post("/api/todos")
def api_add_todo(req: TodoCreateRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    priv = "local_only" if req.privacy_level == "local_only" else "standard"
    try:
        todo = db.add_todo(
            title=req.title,
            priority=req.priority,
            due_date=req.due_date,
            topic=req.topic,
            notes=req.notes,
            doc_id=req.doc_id,
            notebook_id=req.notebook_id,
            privacy_level=priv,
            created_by="web_ui_user",
            allow_local_only=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian)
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
            privacy_level=req.privacy_level,
            actor="web_ui_user",
            allow_local_only=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Todo not found"))
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian)
        except Exception:
            pass
    _seal(cfg)
    return res


@app.delete("/api/todos/{todo_id}")
def api_delete_todo(todo_id: int) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    res = db.delete_todo(todo_id, actor="web_ui_user", allow_local_only=True)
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
    _, db, _ = _runtime()
    priv = privacy if privacy in {"standard", "local_only"} else None
    return db.list_notebooks(
        topic=topic or None,
        doc_id=doc_id or None,
        query=q or None,
        privacy_level=priv,
        allow_local_only=True,
        limit=200,
    )


@app.post("/api/notebooks")
def api_create_notebook(req: NotebookCreateRequest) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    priv = "local_only" if req.privacy_level == "local_only" else "standard"
    try:
        res = db.save_notebook(
            title=req.title,
            topic=req.topic,
            content=req.content,
            doc_id=req.doc_id,
            pinned=req.pinned,
            privacy_level=priv,
            created_by="web_ui_user",
            allow_local_only=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian)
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
            privacy_level=req.privacy_level or "standard",
            created_by="web_ui_user",
            allow_local_only=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Notebook not found"))
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian)
        except Exception:
            pass
    _seal(cfg)
    return res


@app.delete("/api/notebooks/{notebook_id}")
def api_delete_notebook(notebook_id: int) -> dict[str, Any]:
    cfg, db, _ = _runtime()
    res = db.delete_notebook(notebook_id, actor="web_ui_user", allow_local_only=True)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Notebook not found"))
    _seal(cfg)
    return res


@app.get("/api/system/update-check")
def api_system_update_check(fetch: int = Query(default=0)) -> dict[str, Any]:
    cfg, _, _ = _runtime()
    import setup as harness_setup

    return harness_setup.check_github_updates(cfg, fetch=bool(fetch))


@app.post("/api/system/update-apply")
def api_system_update_apply() -> dict[str, Any]:
    cfg, _, _ = _runtime()
    import setup as harness_setup

    res = harness_setup.apply_safe_github_update(cfg)
    log_event(cfg.logs_dir, "web_ui", "system_update_apply", {"ok": res.get("ok"), "updated": res.get("updated")})
    return res


@app.post("/api/system/reanalyze")
def api_system_reanalyze() -> dict[str, Any]:
    cfg, db, _ = _runtime()
    tags_res = db.recheck_tags(mark_stale_needs_review=False, actor="web_ui_user", allow_local_only=True)
    rel_res = db.rebuild_all_semantic_relations(
        threshold=cfg.semantic_link_threshold,
        top_k=cfg.semantic_link_top_k,
    )
    obs_res: dict[str, Any] = {}
    if cfg.auto_export_obsidian:
        try:
            obs_res = run_export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian)
        except Exception:
            obs_res = {}
    _seal(cfg)
    log_event(cfg.logs_dir, "web_ui", "system_reanalyze", {"tags": tags_res, "relations": rel_res})
    return {"ok": True, "tags": tags_res, "relations": rel_res, "obsidian": obs_res}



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
