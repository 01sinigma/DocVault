"""FastMCP server exposing 29 compact & batch-capable tools for DocVault external AI agents."""

from __future__ import annotations

import os
import platform
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from . import __version__
from .config import (
    ROOT_DIR,
    HarnessConfig,
    check_sensitive_system_path,
    normalize_folder_path,
    resolve_path,
    to_portable_relpath,
)
from .crypto_vault import (
    VaultKeyError,
    read_protected_bytes,
    read_protected_text,
    refresh_active_vault_session,
    resolve_runtime_db_path,
    seal_active_vault_session,
    write_protected_bytes,
    write_protected_text,
)
from .db import HarnessDB
from .desktop_integration import (
    get_desktop_shortcut_status,
    is_headless_or_test_env,
    open_docvault_ui,
    ui_base_url,
)
from .embedder import LocalEmbedder
from .evidence import attach_evidence_to_items, build_compact_evidence, build_evidence
from .ingest import (
    _detect_inbox_hints,
    build_canonical_filename,
    count_pending_inbox_files,
    ingest_file as run_ingest_file,
    ingest_pending_inbox,
    list_quarantine_files,
    move_to_topic_folder,
)
from .i18n import t as i18n_t
from .logging_utils import log_event
from .model_lifecycle import get_loaded_models_status
from .obsidian_export import export_obsidian_vault as run_export_obsidian_vault
from .parser import extract_entities, extract_markdown_tables, render_pdf_page_png
from .reranker import LocalReranker
from .runtime import get_shared_pipeline

def _build_mcp_instructions() -> str:
    """Build universal cross-agent MCP instructions dynamically from this user's live workspace/config."""
    sys_name = platform.system()
    mach = platform.machine()
    root = ROOT_DIR
    archive_dir = root / "data" / "archive"
    originals_dir = root / "data" / "originals"
    db_dir = root / "data" / "db"
    parsed_dir = root / "data" / "parsed"
    obsidian_dir = root / "data" / "obsidian_vault"
    backups_dir = root / "data" / "backups"
    inboxes = f"{root / 'INBOX_DROP_HERE'} & {root / 'data' / 'inbox'}"
    ui_url = "http://127.0.0.1:8765"
    ui_lang = "auto"
    try:
        cfg = HarnessConfig.load()
        root = cfg.root_dir
        archive_dir = cfg.archive_dir
        originals_dir = cfg.originals_dir
        db_dir = cfg.db_path.parent
        parsed_dir = cfg.parsed_dir
        obsidian_dir = cfg.obsidian_export_dir
        backups_dir = cfg.backups_dir
        inboxes = " & ".join(str(p) for p in cfg.all_inbox_dirs)
        ui_url = ui_base_url(cfg)
        ui_lang = cfg.effective_locale()
    except Exception:
        pass
    return (
        f"DocVault MCP Server (v{__version__}, 29 tools, OS: {sys_name} {mach}, UI Language: {ui_lang}, Web UI: {ui_url}, Workspace: {root}).\n"
        "Where Everything Lives (Two Storage Zones):\n"
        f"- Open user files (unencrypted): {archive_dir} (nested topic folders) & {originals_dir}.\n"
        f"- Encrypted core (AES-256-GCM, NEVER read .enc directly): {db_dir}, {parsed_dir}, {obsidian_dir}, {backups_dir}.\n"
        f"- Drop/inbox folders: {inboxes}.\n"
        f"- Agent docs & skill: {root / 'AGENTS.md'}, CLAUDE.md, GEMINI.md, .cursor/rules/docvault.mdc, .github/copilot-instructions.md, {root / '.agents' / 'skills' / 'docvault-mcp' / 'SKILL.md'}.\n"
        "Mandatory Workflow:\n"
        "1. First-Message Auto-Open UI & Startup: on the user's first message about documents in a new chat, call get_harness_status() (starts/opens the local Web UI automatically once per session when auto_open_ui=true, with cooldown), scan_inboxes_now(), and get_daily_brief(detail='compact'). Call open_web_ui(doc_id=..., page_num=...) when explicitly opening the UI or jumping to a cited page.\n"
        "2. Folders & Localization: call manage_folders(action='list') before classifying. Built-in topics translate across all 10 supported languages (`en`, `ru`, `de`, `es`, `fr`, `zh`, `ja`, `pt`, `ko`, `it`) while preserving canonical archive roots; passing `Contracts/Rent` or `Договоры/Miete` or creating custom nested folders works seamlessly.\n"
        "3. Review Queue & Batch API (token-efficient): use get_review_queue() -> batch_get_passports() -> get_document_markdown() / get_document_tables() -> batch_update_document_analysis(). Verify complex scans/charts (`needs_vlm_ocr=True`) visually via get_page_image() + update_page_markdown().\n"
        "4. Graph & Search: audit edges with get_graph_context() and review_graph_relations(); always cite evidence objects `ev` (d=doc_id, p=page, q=quote, u=deep-link URL) for every stated fact, date, amount, or ID.\n"
        "5. Memory, Todos, Events & Safety: persist durable facts/decisions via memory_save(), add_event(), manage_todos(), manage_notebooks(); never bypass system/data path guards in ingest_file_now(); only call export_obsidian_vault(export_plain=True) when explicitly requested."
    )


mcp = FastMCP("portable-doc-harness", version=__version__, instructions=_build_mcp_instructions())

_CFG: HarnessConfig | None = None
_CFG_MTIME: float = 0.0
_DB: HarnessDB | None = None
_EMBEDDER: LocalEmbedder | None = None
_RERANKER: LocalReranker | None = None
_SESSION_AUTO_OPEN_DONE = False
_SESSION_AUTO_OPEN_LOCK = threading.Lock()


def _trigger_session_auto_open(cfg: HarnessConfig) -> None:
    """Open the DocVault Web UI asynchronously at most once per MCP server process."""
    global _SESSION_AUTO_OPEN_DONE
    if _SESSION_AUTO_OPEN_DONE or not cfg.auto_open_ui or is_headless_or_test_env():
        return
    with _SESSION_AUTO_OPEN_LOCK:
        if _SESSION_AUTO_OPEN_DONE:
            return
        _SESSION_AUTO_OPEN_DONE = True

    def _runner() -> None:
        try:
            res = open_docvault_ui(cfg, force=False, respect_cooldown=True, start_server=True)
            log_event(
                cfg.logs_dir,
                "mcp",
                "auto_open_ui",
                {"opened": bool(res.get("opened")), "reason": str(res.get("reason") or "")},
            )
        except Exception:
            pass

    threading.Thread(target=_runner, name="dv-mcp-auto-open", daemon=True).start()


def _is_sensitive_system_path(path: Path, cfg: HarnessConfig | None = None) -> str | None:
    return check_sensitive_system_path(path, cfg=cfg, for_watched_dir=False)


def _get_runtime() -> tuple[HarnessConfig, HarnessDB, LocalEmbedder]:
    global _CFG, _CFG_MTIME, _DB, _EMBEDDER, _RERANKER
    if _CFG is None:
        _CFG = HarnessConfig.load()
        _CFG.ensure_directories()
        try:
            _CFG_MTIME = _CFG.config_path.stat().st_mtime
        except OSError:
            _CFG_MTIME = 0.0
    elif _CFG_MTIME > 0 and _CFG.config_path.is_file():
        try:
            cur_mt = _CFG.config_path.stat().st_mtime
            if cur_mt > _CFG_MTIME:
                _CFG = HarnessConfig.load(_CFG.config_path)
                _CFG.ensure_directories()
                _CFG_MTIME = cur_mt
                _RERANKER = None
        except OSError:
            pass

    if _DB is None:
        _DB = HarnessDB(resolve_runtime_db_path(_CFG), embedding_dim=_CFG.embedding_dimensions)
    elif _CFG.encrypt_vault:
        refresh_active_vault_session(_CFG)
    if _EMBEDDER is None:
        _EMBEDDER = LocalEmbedder(
            _CFG.embedding_model_name,
            _CFG.embedder_cache_dir,
            ttl_seconds=_CFG.model_idle_ttl_sec,
        )
    _trigger_session_auto_open(_CFG)
    return _CFG, _DB, _EMBEDDER


def _seal_vault_if_needed(cfg: HarnessConfig) -> None:
    if cfg.encrypt_vault:
        seal_active_vault_session(cfg)


def _get_reranker(cfg: HarnessConfig) -> LocalReranker:
    global _RERANKER
    if _RERANKER is None:
        _RERANKER = LocalReranker(
            enabled=cfg.reranker_enabled,
            backend=cfg.reranker_backend,
            model_name=cfg.reranker_model_name,
            cache_dir=cfg.reranker_cache_dir,
            llama_url=cfg.reranker_llama_url,
            ttl_seconds=cfg.model_idle_ttl_sec,
            allow_download=False,
        )
    return _RERANKER


def _vault_locked_error(exc: VaultKeyError) -> dict[str, Any]:
    return {
        "ok": False,
        "vault_locked": True,
        "error": str(exc),
    }


def _project_fields(item: dict[str, Any], fields: list[str] | None) -> dict[str, Any]:
    if not fields:
        return item
    wanted = set(fields)
    if "doc_id" in item:
        wanted.add("doc_id")
    return {k: v for k, v in item.items() if k in wanted}


def _cleanup_old_temp_vlm_images(max_age_sec: int = 1800) -> None:
    tmp_root = Path(tempfile.gettempdir())
    cutoff = time.time() - max_age_sec
    try:
        for f in tmp_root.glob("dv_vlm_*.png"):
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
    except OSError:
        pass


def _attach_detail_evidence(
    cfg: HarnessConfig,
    db: HarnessDB,
    items: list[dict[str, Any]],
    *,
    quote_fields: tuple[str, ...],
    forced_doc_id: str = "",
    detail: str = "compact",
    doc_refs: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    mode = "full" if str(detail or "compact").lower() == "full" else "compact"
    return attach_evidence_to_items(
        cfg,
        db,
        items,
        quote_fields=quote_fields,
        forced_doc_id=forced_doc_id,
        detail=mode,
        doc_refs=doc_refs,
    )


def _compact_doc_row(row: dict[str, Any], detail: str) -> dict[str, Any]:
    if str(detail).lower() != "compact":
        return row
    out: dict[str, Any] = {
        "doc_id": row["doc_id"],
        "filename": row["filename"],
        "topic": row["topic"],
        "page_count": int(row.get("page_count") or 0),
        "analysis_status": row.get("analysis_status") or "raw",
    }
    doc_date = str(row.get("doc_date") or "").strip()
    if doc_date:
        out["doc_date"] = doc_date
    summary = str(row.get("summary") or "").strip()
    if summary and (row.get("analysis_status") != "raw"):
        out["summary"] = summary[:60]
    vlm_cnt = int(row.get("needs_vlm_pages_count") or 0)
    if vlm_cnt > 0:
        out["needs_vlm_pages_count"] = vlm_cnt
    if row.get("recheck_requested"):
        out["recheck_requested"] = True
    if not row.get("is_active", 1):
        out["is_active"] = False
    return out


@mcp.tool()
def get_harness_status() -> dict[str, Any]:
    """Return DocVault archive stats, folder tree summary, vault encryption status, and agent workflow guide."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        if _CFG is not None:
            _trigger_session_auto_open(_CFG)
        return _vault_locked_error(exc)
    _trigger_session_auto_open(cfg)
    folders = db.list_folders_tree()
    return {
        "name": "DocVault",
        "version": __version__,
        "os": platform.system(),
        "machine": platform.machine(),
        "root_dir": str(cfg.root_dir),
        "archive_dir": str(cfg.archive_dir),
        "originals_dir": str(cfg.originals_dir),
        "instructions_file": str(cfg.root_dir / "AGENTS.md"),
        "ui_url": ui_base_url(cfg),
        "auto_open_ui": bool(cfg.auto_open_ui),
        "auto_open_ui_cooldown_sec": int(cfg.auto_open_ui_cooldown_sec),
        "desktop_shortcut": get_desktop_shortcut_status(cfg),
        "default_quality_tier": "raw:no_llm",
        "ocr_backend": cfg.ocr_backend,
        "max_pages": cfg.max_pages,
        "encrypt_vault": bool(cfg.encrypt_vault),
        "vault_locked": False,
        "auto_sort_by_keywords": cfg.auto_sort_by_keywords,
        "mcp_data_notice": i18n_t("mcp_data_notice", cfg.effective_locale()),
        "inbox_dirs": [str(p) for p in cfg.all_inbox_dirs],
        "pending_inbox_files": count_pending_inbox_files(cfg),
        "quarantine_count": len(list_quarantine_files(cfg)),
        "obsidian_export_dir": str(cfg.obsidian_export_dir),
        "topic_categories": cfg.topic_categories,
        "folders_count": len(folders),
        "reranker_enabled": cfg.reranker_enabled,
        "loaded_models": get_loaded_models_status(),
        "stats": db.get_stats(),
        "recommended_workflow": "get_review_queue -> batch_get_passports -> get_document_markdown -> batch_update_document_analysis",
    }


@mcp.tool()
def scan_inboxes_now() -> dict[str, Any]:
    """Scan INBOX_DROP_HERE/ and data/inbox/, parse, extract entities/tags, and auto-sort all pending files."""
    try:
        cfg, _, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    results = ingest_pending_inbox(cfg)
    log_event(cfg.logs_dir, "mcp", "scan_inboxes_now", {"processed": len(results)})
    return {
        "ok": True,
        "processed": len(results),
        "inbox_dirs": [str(p) for p in cfg.all_inbox_dirs],
        "results": results,
    }


@mcp.tool()
def ingest_file_now(file_path: str) -> dict[str, Any]:
    """Immediately parse and index a local file using OCRia-nano/Office/EML/ZIP + FTS5 + vectors."""
    try:
        cfg_rt, db_rt, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    target = Path(file_path)
    if cfg_rt.restrict_ingest_sensitive_paths:
        reason = _is_sensitive_system_path(target, cfg_rt)
        if reason:
            log_event(
                cfg_rt.logs_dir,
                "mcp",
                "ingest_blocked_sensitive_path",
                {"path": str(target.name), "reason": reason},
                level="WARNING",
            )
            return {"ok": False, "status": "blocked", "error": reason}
    cfg, db, parser, embedder = get_shared_pipeline(cfg_rt)
    _ = db_rt
    topic_hint, _ = _detect_inbox_hints(target, cfg)
    return run_ingest_file(
        target,
        cfg,
        db,
        parser,
        embedder,
        move_from_inbox=False,
        forced_topic=topic_hint,
    )


@mcp.tool()
def list_documents(
    topic: str | None = None,
    include_subfolders: bool = True,
    analysis_status: str | None = None,
    needs_review_only: bool = False,
    query: str | None = None,
    limit: int = 40,
    offset: int = 0,
    cursor: str | None = None,
    detail: str = "compact",
    fields: list[str] | None = None,
    paginated: bool = False,
) -> list[dict[str, Any]] | dict[str, Any]:
    """List indexed documents (supports nested topics, review status filter, compact detail, cursor pagination)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc) if paginated else [_vault_locked_error(exc)]

    if needs_review_only and not analysis_status and not topic and not query and cursor is None and offset == 0:
        rows = db.list_needs_review(limit=limit, include_subfolders=include_subfolders)
    else:
        rows = db.list_documents(
            topic=topic,
            include_subfolders=include_subfolders,
            analysis_status=analysis_status,
            needs_review_only=needs_review_only,
            query=query,
            limit=limit + (1 if (paginated or cursor is not None) else 0),
            offset=offset,
            cursor=cursor,
        )

    has_more = False
    if (paginated or cursor is not None) and len(rows) > limit:
        has_more = True
        rows = rows[:limit]

    formatted = [_project_fields(_compact_doc_row(r, detail), fields) for r in rows]
    if paginated or cursor is not None:
        next_c = f"{rows[-1]['updated_at']}|{rows[-1]['doc_id']}" if (has_more and rows) else None
        return {
            "ok": True,
            "items": formatted,
            "count": len(formatted),
            "next_cursor": next_c,
            "has_more": has_more,
        }
    return formatted


@mcp.tool()
def get_review_queue(
    limit: int = 20,
    cursor: str | None = None,
    topic: str | None = None,
    include_subfolders: bool = True,
    include_recheck: bool = True,
    detail: str = "compact",
) -> dict[str, Any]:
    """Get paginated queue of documents needing AI verification (raw:no_llm, draft, truncated, or recheck requested)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    rows = db.list_needs_review(
        limit=limit + 1,
        topic=topic,
        include_subfolders=include_subfolders,
        include_recheck=include_recheck,
        cursor=cursor,
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    total_pending = db.count_documents(topic=topic, include_subfolders=include_subfolders, needs_review_only=True)
    items = [_compact_doc_row(r, detail) for r in rows]
    next_c = f"{rows[-1]['updated_at']}|{rows[-1]['doc_id']}" if (has_more and rows) else None
    return {
        "ok": True,
        "items": items,
        "count": len(items),
        "total_pending": total_pending,
        "next_cursor": next_c,
        "has_more": has_more,
    }


@mcp.tool()
def get_document_passport(
    doc_id: str,
    detail: str = "compact",
    fields: list[str] | None = None,
    include_proposed: bool = False,
) -> dict[str, Any]:
    """Get document metadata, outline, tags, relations, and citation evidence (compact by default; 'full' for all arrays)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    passport = db.get_document_passport(doc_id, include_proposed=include_proposed)
    if not passport:
        return {"ok": False, "error": f"Document {doc_id} not found"}

    mode = str(detail or "compact").lower()
    if mode == "full":
        passport["evidence"] = build_evidence(
            cfg,
            doc_id=doc_id,
            filename=str(passport.get("filename") or ""),
            original_filename=str(passport.get("original_filename") or ""),
            archive_path=str(passport.get("archive_path") or ""),
            original_path=str(passport.get("original_path") or ""),
            page_num=1,
            quote=str(passport.get("summary") or passport.get("filename") or ""),
        )
        return _project_fields(passport, fields)

    compact_out: dict[str, Any] = {
        "doc_id": passport["doc_id"],
        "filename": passport["filename"],
        "original_filename": passport.get("original_filename") or "",
        "topic": passport["topic"],
        "doc_date": passport.get("doc_date") or "",
        "doc_date_source": passport.get("doc_date_source") or "extracted",
        "doc_type": passport.get("doc_type") or "document",
        "sender": passport.get("sender") or "",
        "recipient": passport.get("recipient") or "",
        "subject": passport.get("subject") or "",
        "summary": passport.get("summary") or "",
        "page_count": int(passport.get("page_count") or 0),
        "quality_tier": passport.get("quality_tier") or "raw:no_llm",
        "analysis_status": passport.get("analysis_status") or "raw",
        "locked_fields": passport.get("locked_fields") or [],
        "recheck_requested": bool(passport.get("recheck_requested")),
        "recheck_reason": passport.get("recheck_reason") or "",
        "is_active": bool(passport.get("is_active", 1)),
        "superseded_by": passport.get("superseded_by") or "",
        "archive_path": passport.get("archive_path") or "",
        "md_path": passport.get("md_path") or "",
        "outline": (passport.get("outline") or [])[:25],
        "tags": [
            {"id": t["id"], "tag_type": t["tag_type"], "value": t["value"], "status": t["status"], "page_num": t["page_num"]}
            for t in (passport.get("tags") or [])[:40]
        ],
        "related_documents": [
            {
                "relation_id": r["relation_id"],
                "target_doc_id": r["target_doc_id"],
                "target_filename": r["target_filename"],
                "relation_type": r["relation_type"],
                "shared_value": r["shared_value"],
                "status": r["status"],
            }
            for r in (passport.get("related_documents") or [])[:25]
        ],
        "proposed_relations_count": int(passport.get("proposed_relations_count") or 0),
        "todo_count": len(passport.get("todos") or []),
        "notebook_count": len(passport.get("notebooks") or []),
        "analysis_stages": passport.get("analysis_stages") or {},
        "ev": build_compact_evidence(
            doc_id=doc_id,
            page_num=1,
            quote=str(passport.get("summary") or passport.get("filename") or ""),
        ),
    }
    if mode == "standard":
        compact_out["entities"] = (passport.get("entities") or [])[:40]
        compact_out["todos"] = (passport.get("todos") or [])[:15]
        compact_out["notebooks"] = (passport.get("notebooks") or [])[:10]
    return _project_fields(compact_out, fields)


@mcp.tool()
def batch_get_passports(
    doc_ids: list[str],
    detail: str = "compact",
    max_snippet_chars: int = 400,
) -> dict[str, Any]:
    """Fetch passports and leading page snippets for up to 30 documents in a single round-trip."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    clean_ids = [str(d).strip() for d in doc_ids if str(d).strip()][:30]
    items: list[dict[str, Any]] = []
    missing: list[str] = []
    for did in clean_ids:
        p = get_document_passport(did, detail=detail)
        if p.get("ok") is False and "not found" in str(p.get("error", "")):
            missing.append(did)
            continue
        if max_snippet_chars > 0:
            pages = db.read_pages(did, start_page=1, end_page=1)
            p["snippet"] = (pages[0]["text"][:max_snippet_chars] if pages else "")
        items.append(p)
    return {"ok": True, "count": len(items), "missing": missing, "items": items}


@mcp.tool()
def get_document_markdown(
    doc_id: str,
    start_page: int = 1,
    end_page: int | None = None,
    max_chars: int = 8000,
    return_full_markdown: bool = False,
    detail: str = "compact",
) -> dict[str, Any]:
    """Read extracted Markdown for a document (bounded by max_chars or specific start_page..end_page range)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    passport = db.get_document_passport(doc_id)
    if not passport:
        return {"ok": False, "error": f"Document {doc_id} not found"}

    limit = max(200, int(max_chars))
    if end_page is not None or start_page > 1:
        hi = end_page if end_page is not None else max(start_page, int(passport.get("page_count") or start_page))
        pages = db.read_pages(doc_id, start_page=start_page, end_page=hi)
        _attach_detail_evidence(cfg, db, pages, quote_fields=("text",), forced_doc_id=doc_id, detail=detail)
        return {
            "ok": True,
            "doc_id": doc_id,
            "filename": passport["filename"],
            "start_page": start_page,
            "end_page": hi,
            "pages": pages,
        }

    md_rel = str(passport.get("md_path") or "")
    abs_md = resolve_path(md_rel, cfg.root_dir) if md_rel else (cfg.parsed_dir / f"{doc_id}.md")
    passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
    try:
        full_md = read_protected_text(abs_md, encrypt=cfg.encrypt_vault, passphrase=passphrase)
    except FileNotFoundError:
        pages = db.read_pages(doc_id, start_page=1, end_page=max(1, int(passport.get("page_count") or 100)))
        full_md = "\n\n".join(f"<!-- Page {p['page_num']} -->\n{p['text']}" for p in pages)

    total_chars = len(full_md)
    effective_limit = total_chars if return_full_markdown and limit == 8000 else limit
    out: dict[str, Any] = {
        "ok": True,
        "doc_id": doc_id,
        "filename": passport["filename"],
        "page_count": int(passport.get("page_count") or 1),
        "total_chars": total_chars,
        "truncated": total_chars > effective_limit,
        "markdown": full_md[:effective_limit],
        "ev": build_compact_evidence(doc_id=doc_id, page_num=1, quote=full_md[:140]),
    }
    if str(detail).lower() == "full":
        out["md_path"] = md_rel
        out["abs_md_path"] = str(abs_md)
    return out


@mcp.tool()
def get_document_tables(doc_id: str, detail: str = "compact") -> list[dict[str, Any]]:
    """Retrieve all extracted tables from a document in Markdown and CSV formats."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return [_vault_locked_error(exc)]
    tables = db.get_tables(doc_id=doc_id)
    return _attach_detail_evidence(cfg, db, tables, quote_fields=("markdown", "csv_text"), forced_doc_id=doc_id, detail=detail)


@mcp.tool()
def get_page_image(doc_id: str, page_num: int = 1) -> dict[str, Any]:
    """Decrypt/render PDF or image page into a temporary readable PNG for visual VLM inspection."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    passport = db.get_document_passport(doc_id)
    if not passport:
        return {"ok": False, "error": f"Document {doc_id} not found"}

    _cleanup_old_temp_vlm_images()
    ev = build_evidence(
        cfg,
        doc_id=doc_id,
        filename=str(passport.get("filename") or ""),
        original_filename=str(passport.get("original_filename") or ""),
        archive_path=str(passport.get("archive_path") or ""),
        original_path=str(passport.get("original_path") or ""),
        page_num=page_num,
        quote=str(passport.get("summary") or passport.get("filename") or ""),
    )

    passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
    existing_rel = db.get_page_screenshot(doc_id, page_num)
    if existing_rel:
        existing_abs = resolve_path(existing_rel, cfg.root_dir)
        enc_abs = existing_abs.with_name(existing_abs.name + ".enc")
        if existing_abs.is_file():
            return {"ok": True, "doc_id": doc_id, "page_num": page_num, "image_path": str(existing_abs), "evidence": ev}
        if enc_abs.is_file() and cfg.encrypt_vault:
            raw_png = read_protected_bytes(existing_abs, encrypt=True, passphrase=passphrase, kind="parsed_png")
            with tempfile.NamedTemporaryFile(prefix=f"dv_vlm_{doc_id[:8]}_p{int(page_num)}_", suffix=".png", delete=False) as tf:
                tmp_png = Path(tf.name)
                tf.write(raw_png)
            try:
                os.chmod(tmp_png, 0o600)
            except OSError:
                pass
            return {"ok": True, "doc_id": doc_id, "page_num": page_num, "image_path": str(tmp_png), "evidence": ev}

    src_abs: Path | None = None
    for rel in (str(passport.get("archive_path") or ""), str(passport.get("original_path") or "")):
        if rel:
            p = resolve_path(rel, cfg.root_dir)
            if p.is_file():
                src_abs = p
                break
    if src_abs is None:
        return {"ok": False, "error": "Source document file not found"}

    ext = src_abs.suffix.lower()
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}:
        return {"ok": True, "doc_id": doc_id, "page_num": 1, "image_path": str(src_abs), "evidence": ev}
    if ext != ".pdf":
        return {"ok": False, "error": f"Page rendering is supported for PDF/images, got {ext}"}

    plain_shot = cfg.parsed_dir / f"{doc_id}_p{int(page_num)}.png"
    with tempfile.NamedTemporaryFile(prefix=f"dv_vlm_{doc_id[:8]}_p{int(page_num)}_", suffix=".png", delete=False) as tf:
        render_dst = Path(tf.name)
    if not render_pdf_page_png(src_abs, int(page_num), render_dst):
        render_dst.unlink(missing_ok=True)
        return {"ok": False, "error": f"Failed to render page {page_num} of {src_abs.name}"}

    png_bytes = render_dst.read_bytes()
    write_protected_bytes(plain_shot, png_bytes, encrypt=cfg.encrypt_vault, passphrase=passphrase, kind="parsed_png")
    if cfg.encrypt_vault:
        plain_shot.unlink(missing_ok=True)
        returned_path = str(render_dst)
    else:
        render_dst.unlink(missing_ok=True)
        returned_path = str(plain_shot)
    try:
        os.chmod(returned_path, 0o600)
    except OSError:
        pass

    rel_shot = to_portable_relpath(plain_shot, cfg.root_dir)
    with db._connect() as conn:
        conn.execute("UPDATE pages SET screenshot_path = ? WHERE doc_id = ? AND page_num = ?", (rel_shot, doc_id, int(page_num)))
        conn.commit()
    _seal_vault_if_needed(cfg)
    return {"ok": True, "doc_id": doc_id, "page_num": page_num, "image_path": returned_path, "evidence": ev}


@mcp.tool()
def find_exact(query: str, limit: int = 20, detail: str = "compact", fields: list[str] | None = None) -> dict[str, Any]:
    """Exact search for phone numbers, contract/invoice numbers, INN/KPP, IBAN, dates, emails, or Russian trigram substrings."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    res = db.find_exact(query=query, limit=limit)
    doc_refs: dict[str, dict[str, str]] = {}
    _attach_detail_evidence(cfg, db, res.get("entity_matches", []), quote_fields=("value",), detail=detail, doc_refs=doc_refs)
    _attach_detail_evidence(cfg, db, res.get("text_matches", []), quote_fields=("snippet",), detail=detail, doc_refs=doc_refs)
    if fields:
        res["entity_matches"] = [_project_fields(x, fields) for x in res.get("entity_matches", [])]
        res["text_matches"] = [_project_fields(x, fields) for x in res.get("text_matches", [])]
    if str(detail).lower() != "full":
        res["doc_refs"] = doc_refs
    log_event(
        cfg.logs_dir,
        "mcp",
        "find_exact",
        {"query": query[:64], "entity_hits": len(res.get("entity_matches", [])), "text_hits": len(res.get("text_matches", []))},
    )
    return res


@mcp.tool()
def find_by_date(
    date_from: str = "",
    date_to: str = "",
    exact_date: str = "",
    include_events: bool = True,
    include_documents: bool = True,
    limit: int = 30,
    detail: str = "compact",
) -> dict[str, Any]:
    """Search normalized YYYY-MM-DD timeline across events, documents.doc_date, and extracted date entities."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    res = db.find_by_date(
        date_from=date_from,
        date_to=date_to,
        exact_date=exact_date,
        include_events=include_events,
        include_documents=include_documents,
        limit=limit,
    )
    for k in ("documents", "date_mentions", "events"):
        if isinstance(res.get(k), list):
            res[k] = res[k][:limit]
    doc_refs: dict[str, dict[str, str]] = {}
    _attach_detail_evidence(cfg, db, res.get("documents", []), quote_fields=("summary", "subject", "filename"), detail=detail, doc_refs=doc_refs)
    _attach_detail_evidence(cfg, db, res.get("date_mentions", []), quote_fields=("value",), detail=detail, doc_refs=doc_refs)
    _attach_detail_evidence(cfg, db, res.get("events", []), quote_fields=("notes", "title"), detail=detail, doc_refs=doc_refs)
    if str(detail).lower() != "full":
        res["doc_refs"] = doc_refs
    return res


@mcp.tool()
def search_documents(
    query: str,
    topic: str | None = None,
    include_subfolders: bool = True,
    limit: int = 10,
    include_inactive: bool = False,
    use_reranker: bool = True,
    detail: str = "compact",
    fields: list[str] | None = None,
    max_snippet_chars: int = 400,
) -> list[dict[str, Any]]:
    """Hybrid search: FTS5 + trigram + sqlite-vec KNN over chunks -> RRF -> optional CrossEncoder reranker -> evidence."""
    try:
        cfg, db, embedder = _get_runtime()
    except VaultKeyError as exc:
        return [_vault_locked_error(exc)]
    q_vec = embedder.embed_query(query)
    reranker = _get_reranker(cfg) if use_reranker else None
    hits = db.search_hybrid(
        query=query,
        query_embedding=q_vec,
        topic=topic,
        include_subfolders=include_subfolders,
        limit=limit,
        include_inactive=include_inactive,
        reranker=reranker,
        candidate_pool=cfg.reranker_candidate_pool,
    )
    _attach_detail_evidence(cfg, db, hits, quote_fields=("snippet", "parent_text"), detail=detail)
    mode = str(detail or "compact").lower()
    if mode == "compact":
        slim: list[dict[str, Any]] = []
        for h in hits:
            item = {
                "doc_id": h["doc_id"],
                "page_num": h["page_num"],
                "filename": h["filename"],
                "topic": h["topic"],
                "doc_date": h.get("doc_date", ""),
                "score": round(float(h.get("score") or 0.0), 4),
                "analysis_status": h.get("analysis_status", "raw"),
                "is_active": h.get("is_active", True),
                "snippet": str(h.get("snippet") or "")[:240],
                "ev": h.get("ev"),
            }
            if max_snippet_chars > 0:
                item["parent_text"] = str(h.get("parent_text") or "")[: min(max_snippet_chars, 500)]
            if h.get("reranked"):
                item["reranked"] = True
            slim.append(_project_fields(item, fields))
        out = slim
    else:
        out = [_project_fields(h, fields) for h in hits]
    log_event(
        cfg.logs_dir,
        "mcp",
        "search_documents",
        {"query": query[:64], "topic": topic or "", "hits": len(out), "detail": mode},
    )
    return out


@mcp.tool()
def get_graph_context(
    doc_id: str,
    depth: int = 2,
    max_nodes: int = 25,
    max_edges: int = 40,
    include_proposed: bool = False,
    detail: str = "compact",
) -> dict[str, Any]:
    """Return 1-2 hop neighborhood around doc_id (verified+auto edges by default; include_proposed=True adds drafts)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    ctx = db.get_graph_context(
        doc_id=doc_id,
        depth=depth,
        max_nodes=max_nodes,
        max_edges=max_edges,
        include_proposed=include_proposed,
    )
    if not ctx.get("ok"):
        return ctx

    mode = str(detail or "compact").lower()
    center = ctx.get("center") or {}
    paths_map = db.get_doc_paths_map([doc_id])
    cmeta = paths_map.get(doc_id, {})
    if mode == "full":
        center["evidence"] = build_evidence(
            cfg,
            doc_id=doc_id,
            filename=str(center.get("filename") or cmeta.get("filename") or ""),
            original_filename=str(cmeta.get("original_filename") or ""),
            archive_path=str(cmeta.get("archive_path") or ""),
            original_path=str(cmeta.get("original_path") or ""),
            page_num=1,
            quote=str(center.get("summary") or center.get("filename") or ""),
        )
        attach_evidence_to_items(cfg, db, ctx.get("nodes", []), quote_fields=("summary", "subject", "filename"), detail="full")
        attach_evidence_to_items(cfg, db, ctx.get("events", []), quote_fields=("notes", "title"), detail="full")
        return ctx

    compact_center: dict[str, Any] = {
        "doc_id": center.get("doc_id", doc_id),
        "filename": center.get("filename") or cmeta.get("filename") or "",
        "topic": center.get("topic") or "",
        "analysis_status": center.get("analysis_status") or "raw",
        "ev": build_compact_evidence(doc_id=doc_id, page_num=1, quote=str(center.get("summary") or center.get("filename") or "")),
    }
    if center.get("doc_date"):
        compact_center["doc_date"] = center["doc_date"]
    if center.get("summary"):
        compact_center["summary"] = str(center["summary"])[:100]

    doc_refs: dict[str, dict[str, str]] = {}
    compact_nodes: list[dict[str, Any]] = []
    for n in ctx.get("nodes", []):
        cn: dict[str, Any] = {
            "doc_id": n["doc_id"],
            "filename": n["filename"],
            "topic": n["topic"],
            "hop": n.get("hop", 1),
        }
        st = n.get("analysis_status", "raw")
        if st and st != "raw":
            cn["analysis_status"] = st
        compact_nodes.append(cn)

    compact_edges: list[dict[str, Any]] = []
    for e in ctx.get("edges", []):
        ce: dict[str, Any] = {
            "id": e.get("relation_id"),
            "src": str(e.get("source_doc_id") or "")[:12],
            "dst": str(e.get("target_doc_id") or "")[:12],
            "relation_type": e.get("relation_type"),
        }
        sval = str(e.get("shared_value") or "").strip()
        if sval:
            ce["val"] = sval[:24]
        est = str(e.get("status") or "auto")
        if est != "auto":
            ce["st"] = est
        compact_edges.append(ce)

    compact_tags: list[dict[str, Any]] = []
    for t in (ctx.get("tags") or [])[:10]:
        ct: dict[str, Any] = {"tag_type": t["tag_type"], "value": t["value"]}
        if t.get("status") and t["status"] != "auto":
            ct["status"] = t["status"]
        compact_tags.append(ct)

    compact_events = ctx.get("events", [])[:10]
    attach_evidence_to_items(cfg, db, compact_events, quote_fields=("notes", "title"), detail="compact", doc_refs=doc_refs)
    out_ctx: dict[str, Any] = {
        "ok": True,
        "center_doc_id": doc_id,
        "depth": ctx.get("depth"),
        "center": compact_center,
        "nodes": compact_nodes,
        "edges": compact_edges,
        "tags": compact_tags,
        "events": compact_events,
    }
    if doc_refs:
        out_ctx["doc_refs"] = doc_refs
    return out_ctx


def _apply_single_document_update(
    cfg: HarnessConfig,
    db: HarnessDB,
    *,
    doc_id: str,
    topic: str | None = None,
    summary: str | None = None,
    outline: list[dict[str, Any]] | None = None,
    doc_date: str | None = None,
    canonical_name: str | None = None,
    tags: list[dict[str, Any]] | None = None,
    related_doc_ids: list[str] | None = None,
    force_overwrite_locked: bool = False,
    actor: str = "external_agent",
) -> dict[str, Any]:
    passport = db.get_document_passport(doc_id)
    if not passport:
        return {"ok": False, "doc_id": doc_id, "error": f"Document {doc_id} not found"}

    locked = set(passport.get("locked_fields") or [])
    is_agent = actor in {"external_agent", "agent", "mcp"}
    effective_topic = topic
    if is_agent and not force_overwrite_locked and "topic" in locked:
        effective_topic = None
    target_topic = cfg.ensure_topic_registered(effective_topic) if effective_topic else passport["topic"]
    if effective_topic:
        db.ensure_folder(target_topic, created_by=actor)

    effective_date = doc_date if not (is_agent and not force_overwrite_locked and "doc_date" in locked) else None
    target_date = effective_date or passport.get("doc_date") or ""
    new_rel_archive: str | None = None
    new_filename: str | None = None

    should_relocate = bool(
        (effective_topic and target_topic != passport["topic"])
        or (canonical_name and not (is_agent and not force_overwrite_locked and "filename" in locked))
        or (effective_date and effective_date != passport.get("doc_date"))
    )
    if should_relocate:
        cur_arch = resolve_path(passport["archive_path"], cfg.root_dir)
        if cur_arch.exists():
            base_name = passport.get("original_filename") or passport["filename"]
            target_name = (
                build_canonical_filename(
                    base_name,
                    target_topic,
                    target_date or None,
                    custom_stem=canonical_name,
                    topic_mode=cfg.filename_topic_mode,
                    max_rel_path_len=cfg.max_archive_rel_path_len,
                )
                if (cfg.canonical_rename or canonical_name)
                else cur_arch.name
            )
            moved = move_to_topic_folder(cur_arch, cfg.archive_dir, target_topic, doc_id, target_name=target_name)
            new_rel_archive = to_portable_relpath(moved, cfg.root_dir)
            new_filename = moved.name

    ok = db.update_document_analysis(
        doc_id=doc_id,
        topic=target_topic if effective_topic else None,
        summary=summary,
        outline=outline,
        quality_tier="high:external_agent",
        quality_warning="",
        actor=actor,
        new_archive_path=new_rel_archive,
        new_filename=new_filename,
        doc_date=effective_date,
        force_overwrite_locked=force_overwrite_locked,
    )

    tags_saved = 0
    new_relations = 0
    if ok and tags:
        tag_res = db.upsert_manual_tags(doc_id, tags, actor=actor)
        tags_saved = len(tag_res.get("saved", []))
        new_relations += int(tag_res.get("new_relations", 0))

    if ok and related_doc_ids:
        for other_id in related_doc_ids:
            if other_id and other_id != doc_id and db.document_exists(other_id):
                new_relations += db.add_relation(
                    source_doc_id=doc_id,
                    target_doc_id=other_id,
                    relation_type="agent_related",
                    shared_value=doc_id[:12],
                    confidence=0.95,
                    status="verified",
                    source=actor,
                    verified_by=actor,
                    bidirectional=True,
                )

    return {
        "ok": ok,
        "doc_id": doc_id,
        "quality_tier": "high:external_agent",
        "analysis_status": "verified_agent" if ok else passport.get("analysis_status"),
        "topic": target_topic,
        "filename": new_filename or passport["filename"],
        "archive_path": new_rel_archive or passport["archive_path"],
        "tags_saved": tags_saved,
        "new_relations": new_relations,
    }


@mcp.tool()
def update_document_analysis(
    doc_id: str,
    topic: str | None = None,
    summary: str | None = None,
    outline: list[dict[str, Any]] | None = None,
    doc_date: str | None = None,
    canonical_name: str | None = None,
    tags: list[dict[str, Any]] | None = None,
    related_doc_ids: list[str] | None = None,
    force_overwrite_locked: bool = False,
    actor: str = "external_agent",
) -> dict[str, Any]:
    """Save verified topic/subfolder/summary/outline/date/tags/relations, rename/move file, and mark verified_agent."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    res = _apply_single_document_update(
        cfg,
        db,
        doc_id=doc_id,
        topic=topic,
        summary=summary,
        outline=outline,
        doc_date=doc_date,
        canonical_name=canonical_name,
        tags=tags,
        related_doc_ids=related_doc_ids,
        force_overwrite_locked=force_overwrite_locked,
        actor=actor,
    )
    if res.get("ok") and cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    _seal_vault_if_needed(cfg)
    log_event(
        cfg.logs_dir,
        "mcp",
        "update_document_analysis",
        {"doc_id": doc_id[:12], "topic": res.get("topic", ""), "tags_saved": res.get("tags_saved", 0), "ok": res.get("ok")},
    )
    return res


@mcp.tool()
def batch_update_document_analysis(
    updates: list[dict[str, Any]],
    actor: str = "external_agent",
    export_obsidian: bool = False,
) -> dict[str, Any]:
    """Batch-save verified classification/summaries/tags for up to 50 docs inside a single encrypted DB commit."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    results: list[dict[str, Any]] = []
    updated_count = 0
    errors: list[dict[str, Any]] = []
    with db.batch_write():
        for item in updates[:50]:
            did = str(item.get("doc_id") or "").strip()
            if not did:
                errors.append({"error": "missing doc_id"})
                continue
            r = _apply_single_document_update(
                cfg,
                db,
                doc_id=did,
                topic=item.get("topic"),
                summary=item.get("summary"),
                outline=item.get("outline"),
                doc_date=item.get("doc_date"),
                canonical_name=item.get("canonical_name"),
                tags=item.get("tags"),
                related_doc_ids=item.get("related_doc_ids"),
                force_overwrite_locked=bool(item.get("force_overwrite_locked", False)),
                actor=actor,
            )
            results.append({"doc_id": did, "ok": r.get("ok"), "topic": r.get("topic"), "error": r.get("error")})
            if r.get("ok"):
                updated_count += 1
            else:
                errors.append(r)

    if export_obsidian or (updated_count > 0 and cfg.auto_export_obsidian):
        try:
            run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    _seal_vault_if_needed(cfg)
    log_event(cfg.logs_dir, "mcp", "batch_update_document_analysis", {"total": len(updates), "updated": updated_count})
    return {
        "ok": len(errors) == 0,
        "updated_count": updated_count,
        "error_count": len(errors),
        "results": results,
    }


@mcp.tool()
def manage_folders(
    action: str = "list",
    path: str = "",
    new_path: str = "",
    description: str = "",
    move_docs_to: str = "",
) -> dict[str, Any]:
    """List, create, rename, or delete hierarchical folders/subfolders (action: list|create|rename|delete)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    act = (action or "list").strip().lower()
    if act == "list":
        folders = db.list_folders_tree()
        return {"ok": True, "folders": folders, "count": len(folders)}
    if act == "create":
        if not path.strip():
            return {"ok": False, "error": "path is required"}
        norm = cfg.ensure_topic_registered(path)
        res = db.ensure_folder(norm, description=description, created_by="external_agent")
        _seal_vault_if_needed(cfg)
        return res
    if act == "rename":
        if not path.strip() or not new_path.strip():
            return {"ok": False, "error": "path and new_path are required"}
        res = db.rename_folder(path, new_path, cfg=cfg, actor="external_agent")
        _seal_vault_if_needed(cfg)
        return res
    if act == "delete":
        if not path.strip():
            return {"ok": False, "error": "path is required"}
        res = db.delete_folder(path, cfg=cfg, move_docs_to=move_docs_to or None, actor="external_agent")
        _seal_vault_if_needed(cfg)
        return res
    return {"ok": False, "error": f"Unknown action: {action}"}


@mcp.tool()
def review_graph_relations(
    reviews: list[dict[str, Any]],
    actor: str = "external_agent",
) -> dict[str, Any]:
    """Batch verify/reject/reset existing edges or add verified manual edges between documents."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    processed = 0
    errors: list[dict[str, Any]] = []
    with db.batch_write():
        for item in reviews[:100]:
            act = str(item.get("action") or "verify").strip().lower()
            if act == "add":
                src = str(item.get("source_doc_id") or "").strip()
                dst = str(item.get("target_doc_id") or "").strip()
                rtype = str(item.get("relation_type") or "agent_related").strip()
                sval = str(item.get("shared_value") or "verified").strip()
                conf = float(item.get("confidence", 1.0) or 1.0)
                note = str(item.get("evidence_note") or "").strip()
                if not src or not dst or not db.document_exists(src) or not db.document_exists(dst):
                    errors.append({"error": f"Invalid source/target doc_id: {src} -> {dst}"})
                    continue
                db.add_relation(
                    source_doc_id=src,
                    target_doc_id=dst,
                    relation_type=rtype,
                    shared_value=sval,
                    confidence=conf,
                    status="verified",
                    source=actor,
                    verified_by=actor,
                    evidence_note=note,
                    unreject=True,
                    bidirectional=True,
                )
                processed += 1
            else:
                rel_id = int(item.get("relation_id") or 0)
                if not rel_id:
                    errors.append({"error": "relation_id is required"})
                    continue
                res = db.review_relation(rel_id, act, actor=actor, evidence_note=str(item.get("evidence_note") or ""))
                if res.get("ok"):
                    processed += 1
                else:
                    errors.append(res)
    _seal_vault_if_needed(cfg)
    return {"ok": len(errors) == 0, "processed": processed, "errors": errors}


@mcp.tool()
def request_recheck(
    doc_id: str = "",
    topic: str = "",
    include_subfolders: bool = True,
    all_docs: bool = False,
    reason: str = "",
) -> dict[str, Any]:
    """Flag one document, a folder/subfolder, or entire archive as needs_recheck in AI review queue."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    res = db.request_recheck(
        doc_id=doc_id or None,
        topic=topic or None,
        include_subfolders=include_subfolders,
        all_docs=all_docs,
        reason=reason,
        actor="external_agent",
    )
    _seal_vault_if_needed(cfg)
    return res


@mcp.tool()
def update_page_markdown(
    doc_id: str,
    page_num: int,
    markdown_text: str,
    clear_vlm_flag: bool = True,
    actor: str = "external_agent",
) -> dict[str, Any]:
    """Save VLM-transcribed or corrected Markdown for a page, re-index FTS5/chunks/vectors/tables/tags."""
    try:
        cfg, db, embedder = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    passport = db.get_document_passport(doc_id)
    if not passport:
        return {"ok": False, "error": f"Document {doc_id} not found"}

    tables = extract_markdown_tables(markdown_text, page_num)
    entities = extract_entities(markdown_text, page_num)
    emb = embedder.embed_passages([markdown_text])[0]
    res = db.update_page_content(
        doc_id=doc_id,
        page_num=page_num,
        text=markdown_text,
        embedding=emb,
        tables=tables,
        entities=entities,
        clear_vlm_flag=clear_vlm_flag,
        actor=actor,
        embedder=embedder,
    )
    if res.get("ok"):
        md_rel = str(passport.get("md_path") or "")
        abs_md = resolve_path(md_rel, cfg.root_dir) if md_rel else (cfg.parsed_dir / f"{doc_id}.md")
        passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
        write_protected_text(abs_md, res["full_markdown"], encrypt=cfg.encrypt_vault, passphrase=passphrase)
        _seal_vault_if_needed(cfg)
    log_event(cfg.logs_dir, "mcp", "update_page_markdown", {"doc_id": doc_id[:12], "page_num": page_num, "ok": res.get("ok")})
    return res


@mcp.tool()
def mark_document_superseded(
    old_doc_id: str,
    new_doc_id: str,
    note: str = "",
    actor: str = "external_agent",
) -> dict[str, Any]:
    """Mark an older draft/version document as superseded by a newer document so search prioritizes active version."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    if not db.document_exists(old_doc_id) or not db.document_exists(new_doc_id):
        return {"ok": False, "error": "One or both documents not found"}
    ok = db.mark_superseded(old_doc_id=old_doc_id, new_doc_id=new_doc_id, actor=actor)
    _seal_vault_if_needed(cfg)
    log_event(cfg.logs_dir, "mcp", "mark_document_superseded", {"old": old_doc_id[:12], "new": new_doc_id[:12], "note": note[:80], "ok": ok})
    return {"ok": ok, "old_doc_id": old_doc_id, "superseded_by": new_doc_id}


@mcp.tool()
def memory_save(
    topic: str,
    fact: str,
    doc_id: str = "",
    author_agent: str = "external_agent",
) -> dict[str, Any]:
    """Save a research conclusion, user decision, deadline, or contact into shared agent memory."""
    try:
        cfg, db, embedder = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    emb = embedder.embed_passages([fact])[0]
    mem_id = db.memory_save(
        topic=topic,
        fact=fact,
        author_agent=author_agent,
        doc_id=doc_id,
        quality_tier="high:external_agent",
        quality_warning="",
        embedding=emb,
    )
    if cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    _seal_vault_if_needed(cfg)
    log_event(cfg.logs_dir, "mcp", "memory_save", {"memory_id": mem_id, "topic": topic, "doc_id": doc_id[:12]})
    return {"ok": True, "memory_id": mem_id, "quality_tier": "high:external_agent"}


@mcp.tool()
def memory_search(
    query: str = "",
    topic: str | None = None,
    limit: int = 15,
    detail: str = "compact",
) -> list[dict[str, Any]]:
    """Search shared cross-agent memory and prior research notes."""
    try:
        cfg, db, embedder = _get_runtime()
    except VaultKeyError as exc:
        return [_vault_locked_error(exc)]
    q_vec = embedder.embed_query(query) if query.strip() else None
    hits = db.memory_search(query=query, query_embedding=q_vec, topic=topic, limit=limit)
    return _attach_detail_evidence(cfg, db, hits, quote_fields=("fact",), detail=detail)


@mcp.tool()
def add_event(
    title: str,
    event_date: str,
    event_time: str = "",
    category: str = "meeting",
    location: str = "",
    person_or_org: str = "",
    notes: str = "",
    doc_id: str = "",
    reminder_days: int = 3,
) -> dict[str, Any]:
    """Create a planned appointment, doctor visit, deadline, or meeting (YYYY-MM-DD)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    ev = db.add_event(
        title=title,
        event_date=event_date,
        event_time=event_time,
        category=category,
        location=location,
        person_or_org=person_or_org,
        notes=notes,
        doc_id=doc_id,
        reminder_days=reminder_days,
        created_by="external_agent",
    )
    _seal_vault_if_needed(cfg)
    log_event(cfg.logs_dir, "mcp", "add_event", {"event_id": ev["id"], "event_date": event_date, "category": category})
    return {"ok": True, "event": ev}


@mcp.tool()
def get_daily_brief(days_ahead: int = 14, detail: str = "compact") -> dict[str, Any]:
    """Return operational brief: upcoming events/deadlines, open todos, review queue, VLM pages, and stats."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    brief = db.get_daily_brief(days_ahead=days_ahead)
    doc_refs: dict[str, dict[str, str]] = {}
    mode = str(detail or "compact").lower()
    if mode == "compact":
        brief["upcoming_events"] = brief.get("upcoming_events", [])[:8]
        brief["open_todos"] = brief.get("open_todos", [])[:8]
        brief["needs_review_docs"] = [_compact_doc_row(d, "compact") for d in brief.get("needs_review_docs", [])[:1]]
        brief["needs_vlm_pages"] = brief.get("needs_vlm_pages", [])[:8]
        brief["recent_memories"] = brief.get("recent_memories", [])[:5]
        _attach_detail_evidence(cfg, db, brief["upcoming_events"], quote_fields=("notes", "title"), detail="compact", doc_refs=doc_refs)
        _attach_detail_evidence(cfg, db, brief["recent_memories"], quote_fields=("fact",), detail="compact", doc_refs=doc_refs)
        if doc_refs:
            brief["doc_refs"] = doc_refs
    else:
        _attach_detail_evidence(cfg, db, brief.get("upcoming_events", []), quote_fields=("notes", "title"), detail="full")
        _attach_detail_evidence(cfg, db, brief.get("recent_memories", []), quote_fields=("fact",), detail="full")
    return brief


@mcp.tool()
def export_obsidian_vault(export_plain: bool = False) -> dict[str, Any]:
    """Export Obsidian Knowledge Graph (encrypted vault_bundle.enc by default; plain .md only when export_plain=True)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    return run_export_obsidian_vault(cfg, db, export_plain=export_plain)


@mcp.tool()
def manage_todos(
    action: str = "list",
    todo_id: int = 0,
    title: str = "",
    done: bool | None = None,
    priority: str = "normal",
    due_date: str = "",
    topic: str = "Задачи",
    notes: str = "",
    doc_id: str = "",
    notebook_id: int = 0,
    query: str = "",
    limit: int = 50,
    detail: str = "compact",
) -> dict[str, Any]:
    """Manage To-Do checklists (action: list|add|toggle|update|delete) with optional filters and document links."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    act = (action or "list").strip().lower()
    if act == "list":
        items = db.list_todos(
            done=done,
            topic=topic if (topic and topic != "Задачи") else None,
            doc_id=doc_id or None,
            notebook_id=notebook_id or None,
            query=query or None,
            limit=limit,
        )
        _attach_detail_evidence(cfg, db, items, quote_fields=("title", "notes"), detail=detail)
        return {"ok": True, "todos": items, "count": len(items)}
    if act == "add":
        item = db.add_todo(
            title=title,
            priority=priority,
            due_date=due_date,
            topic=topic or "Задачи",
            notes=notes,
            doc_id=doc_id,
            notebook_id=notebook_id,
            created_by="external_agent",
        )
        _seal_vault_if_needed(cfg)
        return {"ok": True, "todo": item}
    if act in {"toggle", "update"}:
        if not todo_id:
            return {"ok": False, "error": "todo_id is required"}
        next_done = done
        if act == "toggle" and next_done is None:
            found = next((t for t in db.list_todos(limit=500) if int(t["id"]) == int(todo_id)), None)
            if not found:
                return {"ok": False, "error": f"Задача {todo_id} не найдена"}
            next_done = not bool(found["done"])
        res = db.update_todo(
            int(todo_id),
            title=title or None,
            done=next_done,
            priority=priority if priority in {"low", "normal", "high"} else None,
            due_date=due_date if due_date != "" else None,
            topic=topic if (topic and topic != "Задачи") else None,
            notes=notes if notes != "" else None,
            doc_id=doc_id if doc_id != "" else None,
            actor="external_agent",
        )
        _seal_vault_if_needed(cfg)
        return res
    if act == "delete":
        if not todo_id:
            return {"ok": False, "error": "todo_id is required"}
        res = db.delete_todo(int(todo_id), actor="external_agent")
        _seal_vault_if_needed(cfg)
        return res
    return {"ok": False, "error": f"Unknown action: {action}"}


@mcp.tool()
def manage_notebooks(
    action: str = "list",
    notebook_id: int = 0,
    title: str = "",
    content: str = "",
    append: bool = False,
    topic: str = "Заметки",
    doc_id: str = "",
    pinned: bool | None = None,
    query: str = "",
    limit: int = 50,
    detail: str = "compact",
) -> dict[str, Any]:
    """Manage Markdown notebooks (action: list|get|save|delete, supports append=True and document links)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    act = (action or "list").strip().lower()
    if act == "list":
        items = db.list_notebooks(
            topic=topic if (topic and topic != "Заметки") else None,
            doc_id=doc_id or None,
            query=query or None,
            limit=limit,
        )
        _attach_detail_evidence(cfg, db, items, quote_fields=("title", "content"), detail=detail)
        if str(detail).lower() == "compact":
            for it in items:
                if isinstance(it.get("content"), str) and len(it["content"]) > 300:
                    it["content_preview"] = it["content"][:300]
                    it.pop("content", None)
        return {"ok": True, "notebooks": items, "count": len(items)}
    if act == "get":
        if not notebook_id:
            return {"ok": False, "error": "notebook_id is required"}
        nb = db.get_notebook(int(notebook_id))
        if not nb:
            return {"ok": False, "error": f"Блокнот {notebook_id} не найден"}
        return {"ok": True, "notebook": nb}
    if act == "save":
        res = db.save_notebook(
            notebook_id=int(notebook_id) if notebook_id else None,
            title=title,
            topic=topic or "Заметки",
            content=content,
            append=append,
            doc_id=doc_id,
            pinned=pinned,
            created_by="external_agent",
        )
        if res.get("ok") and cfg.auto_export_obsidian:
            try:
                run_export_obsidian_vault(cfg, db, export_plain=False)
            except Exception:
                pass
        _seal_vault_if_needed(cfg)
        return res
    if act == "delete":
        if not notebook_id:
            return {"ok": False, "error": "notebook_id is required"}
        res = db.delete_notebook(int(notebook_id), actor="external_agent")
        _seal_vault_if_needed(cfg)
        return res
    return {"ok": False, "error": f"Unknown action: {action}"}


@mcp.tool()
def open_web_ui(doc_id: str = "", page_num: int = 0) -> dict[str, Any]:
    """Start DocVault server if needed and open the local Web UI (optionally focused on doc_id and page_num)."""
    try:
        cfg = _CFG or HarnessConfig.load()
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    cfg.ensure_directories()
    res = open_docvault_ui(
        cfg,
        doc_id=doc_id,
        page_num=page_num,
        force=True,
        respect_cooldown=False,
        start_server=True,
    )
    log_event(
        cfg.logs_dir,
        "mcp",
        "open_web_ui",
        {"doc_id": (doc_id or "")[:12], "page_num": int(page_num or 0), "opened": bool(res.get("opened"))},
    )
    return res


def main() -> None:
    mcp.run(show_banner=False)


if __name__ == "__main__":
    main()
