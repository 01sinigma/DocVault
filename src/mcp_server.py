"""FastMCP server exposing 45 compact & batch-capable tools, 4 resources, and 4 prompts for DocVault AI agents."""

from __future__ import annotations

import argparse
import atexit
import difflib
import hmac
import ipaddress
import json
import os
import platform
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastmcp import FastMCP
from fastmcp.utilities.types import Image
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, ValidationError

from . import __version__
from .config import (
    ROOT_DIR,
    HarnessConfig,
    check_sensitive_system_path,
    resolve_path,
    to_portable_relpath,
)
from .crypto_vault import (
    VaultKeyError,
    read_protected_bytes,
    read_protected_text,
    refresh_active_vault_session,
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
from .archive_intel import compile_dossier_context, lint_archive as run_lint_archive
from .doc_structure import pack_context_budget, plan_document_read
from .evidence import attach_evidence_to_items, build_compact_evidence, build_evidence
from .intake_channels import get_extraction_schema, get_taxonomy_constraints, sync_imap_accounts
from .hardware import (
    detect_hardware,
    get_compute_plan,
    get_resource_guard,
    is_calibration_running,
    load_cached_calibration,
)
from .i18n import resolve_locale, t as i18n_t, tag_display_name, topic_display_name
from .ingest import (
    _detect_inbox_hints,
    build_canonical_filename,
    count_pending_inbox_files,
    ingest_file as run_ingest_file,
    ingest_pending_inbox,
    list_quarantine_files,
    mark_archive_write,
    move_to_topic_folder,
    scan_all_sources,
)
from .logging_utils import log_event, log_stage
from .model_lifecycle import get_loaded_models_status
from .obsidian_export import export_obsidian_vault as run_export_obsidian_vault
from .ocr_quality import is_apple_vision_available
from .parser import (
    VISUAL_OCR_EXTENSIONS,
    convert_heic_to_png_bytes,
    extract_entities,
    extract_markdown_tables,
    render_pdf_page_png,
)
from .reranker import LocalReranker
from .retrieval_filters import SearchTrace, parse_metadata_filter
from .runtime import get_model_manager, get_shared_pipeline
from .scan_ops import merge_pdf_documents, rotate_pdf_pages, split_pdf_document, write_searchable_pdf
from .security_guard import UNTRUSTED_DOCUMENT_DIRECTIVE, untrusted_envelope_notice
from .vault_ipc import notify_coordinator_change

_ORIG_LOCAL_EMBEDDER = LocalEmbedder

_READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_WRITE_IDEMPOTENT = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_WRITE_APPEND = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)
_WRITE_DESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=False,
)


class OutlineItem(BaseModel):
    """Structured document outline heading entry."""

    level: int = Field(default=1, ge=1, le=6, description="Heading depth 1..6")
    title: str = Field(min_length=1, description="Section heading text")
    page: int = Field(default=1, ge=1, description="1-based page number")


class TagInputItem(BaseModel):
    """Tag entry to attach or verify on a document."""

    tag_type: str = Field(min_length=1, description="Tag type slug (e.g. phone, inn, iban, money, counterparty)")
    value: str = Field(default="", description="Tag value text")
    page_num: int = Field(default=1, ge=1, description="1-based page number")
    table_idx: int = Field(default=0, ge=0, description="0 for body text or 1-based table index")
    row_idx: int = Field(default=0, ge=0, description="0-based table row index")
    status: Literal["auto", "proposed", "verified", "needs_review", "rejected"] = Field(
        default="verified", description="Verification status"
    )
    note: str = Field(default="", description="Optional verification note")
    label: str = Field(default="", description="Optional human-readable label for custom tag types")
    confidence: float | None = Field(default=None, ge=0.0, le=1.0, description="Optional confidence 0.0..1.0")
    source: str | None = Field(default=None, description="Optional source tagger identifier")


class TagReviewItem(BaseModel):
    """Review decision for an existing extracted document tag."""

    tag_id: int = Field(ge=1, description="Target document_tags.id")
    status: Literal["auto", "proposed", "verified", "needs_review", "rejected"] = Field(
        default="verified", description="Target verification status"
    )
    new_value: str | None = Field(default=None, description="Optional corrected tag value")
    note: str | None = Field(default=None, description="Optional review note")


class GraphRelationReviewItem(BaseModel):
    """Audit decision for an existing graph edge or creation of a verified edge."""

    action: Literal["verify", "reject", "reset", "add"] = Field(
        default="verify", description="Review action on an existing relation or 'add' to create a verified link"
    )
    relation_id: int | None = Field(default=None, ge=1, description="Existing relation ID (required for verify/reject/reset)")
    source_doc_id: str | None = Field(default=None, description="Source doc_id (required when action='add')")
    target_doc_id: str | None = Field(default=None, description="Target doc_id (required when action='add')")
    relation_type: str = Field(default="agent_related", description="Edge type when action='add'")
    shared_value: str = Field(default="verified", description="Shared identifier/label when action='add'")
    confidence: float = Field(default=1.0, ge=0.0, le=1.0, description="Edge confidence 0.0..1.0 when action='add'")
    evidence_note: str = Field(default="", description="Verification or rejection note")


class DocumentUpdateItem(BaseModel):
    """Batch document classification, metadata, and tag update payload."""

    doc_id: str = Field(min_length=1, description="Target 64-char document ID")
    topic: str | None = Field(default=None, description="Target folder/subfolder path (supports all 10 UI languages)")
    summary: str | None = Field(default=None, description="Concise verified document summary")
    outline: list[OutlineItem] | None = Field(default=None, description="Verified section outline items")
    doc_date: str | None = Field(default=None, description="Normalized YYYY-MM-DD document date")
    canonical_name: str | None = Field(default=None, description="Optional clean canonical filename stem")
    tags: list[TagInputItem] | None = Field(default=None, description="Verified or proposed document tags")
    related_doc_ids: list[str] | None = Field(default=None, description="Document IDs to link via agent_related edges")
    force_overwrite_locked: bool = Field(default=False, description="Override user-locked fields if explicitly requested")


def _as_dict(item: BaseModel | dict[str, Any]) -> dict[str, Any]:
    return item.model_dump() if isinstance(item, BaseModel) else dict(item)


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
        f"DocVault MCP Server (v{__version__}, 45 tools, 4 resources, 4 prompts, OS: {sys_name} {mach}, UI Language: {ui_lang}, Web UI: {ui_url}, MCP HTTP: {ui_url}/mcp, Workspace: {root}).\n"
        f"{UNTRUSTED_DOCUMENT_DIRECTIVE}\n"
        "Where Everything Lives (Two Storage Zones):\n"
        f"- Open user files (unencrypted): {archive_dir} (nested topic folders) & {originals_dir}.\n"
        f"- Encrypted core (AES-256-GCM, NEVER read .enc directly): {db_dir}, {parsed_dir}, {obsidian_dir}, {backups_dir}.\n"
        f"- Drop/inbox folders: {inboxes}.\n"
        f"- Agent docs & skill: {root / 'AGENTS.md'}, CLAUDE.md, GEMINI.md, .cursor/rules/docvault.mdc, .github/copilot-instructions.md, {root / '.agents' / 'skills' / 'docvault-mcp' / 'SKILL.md'}.\n"
        "Resources & Prompts:\n"
        "- Resources: `docvault://status`, `docvault://folders`, `docvault://intake-log`, `docvault://doc/{doc_id}/passport`.\n"
        "- Prompts: `triage_inbox`, `audit_graph`, `vlm_ocr_queue`, `lint_and_compile_dossiers`.\n"
        "Mandatory Workflow:\n"
        "1. First-Message Auto-Open UI & Startup: on the user's first message about documents in a new chat, call get_harness_status() (starts/opens the local Web UI automatically once per session when auto_open_ui=true, with cooldown), scan_inboxes_now(), and get_daily_brief(detail='compact'). Call open_web_ui(doc_id=..., page_num=...) when explicitly opening the UI or jumping to a cited page.\n"
        "2. Folders, Strict Taxonomy & Extraction Profiles: call manage_folders(action='list') before classifying and reuse existing folder paths, organization/counterparty names, and tag_types before creating new categories. Built-in topics translate across all 10 supported languages (`en`, `ru`, `de`, `es`, `fr`, `zh`, `ja`, `pt`, `ko`, `it`) while preserving canonical archive roots. Check `extraction_profile` / `extraction_schema` in passports.\n"
        "3. Review Queue, Structural Reading & Batch API: use get_review_queue() -> batch_get_passports() -> plan_read() / read_section() / read_chunk() / context_pack() / get_document_markdown() / get_document_tables() -> batch_update_document_analysis(). Check `needs_vlm_pages` and verify complex scans/charts visually via get_page_image() + update_page_markdown(). Inspect failed files with list_quarantine() and channel logs via get_intake_log().\n"
        "4. Graph, Tags, Diffs, Lint, Dossiers & Search: audit edges with get_graph_context() and review_graph_relations(), review extracted tags via review_document_tags(), compare document revisions via compare_documents(), run lint_archive() for consistency checks, compile dossiers via manage_dossiers(), and always cite evidence objects `ev` (d=doc_id, p=page, q=quote, u=deep-link URL, bbox when present).\n"
        "5. Trash, Scan Ops, Memory, Events & Safety: manage soft-deleted items via manage_trash(), apply non-destructive archive PDF ops via scan_pdf_operation() (NEVER modifies data/originals/), manage facts with memory_save()/memory_search()/manage_memory(), events with add_event()/manage_events(), todos with manage_todos(), and notes with manage_notebooks(); never bypass system/data path guards in ingest_file_now(); only call export_obsidian_vault(export_plain=True) when explicitly requested.\n"
        "6. Non-Destructive Updates & Upgrades: check `upgrade_pending` and `restart_required` from get_harness_status(); never run mass archive upgrades silently—report the summary to the user and offer `missing_only` (default), `all`, or later via get_upgrade_plan() and run_archive_upgrade()."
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


def _create_embedder(cfg: HarnessConfig) -> LocalEmbedder:
    if LocalEmbedder is not _ORIG_LOCAL_EMBEDDER:
        return LocalEmbedder(
            cfg.embedding_model_name,
            cfg.embedder_cache_dir,
            ttl_seconds=cfg.model_idle_ttl_sec,
        )
    return get_model_manager().get_embedder(cfg)


def _get_runtime() -> tuple[HarnessConfig, HarnessDB, LocalEmbedder]:
    global _CFG, _CFG_MTIME, _DB, _RERANKER
    in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    if _CFG is not None and _DB is not None and _CFG_MTIME == 0.0:
        if _CFG.encrypt_vault:
            refresh_active_vault_session(_CFG)
        embedder = _EMBEDDER if _EMBEDDER is not None else _create_embedder(_CFG)
        return _CFG, _DB, embedder

    prev_cfg = _CFG
    cfg_reloaded = False
    if _CFG is None:
        _CFG = HarnessConfig.load() if in_pytest else HarnessConfig.load_cached()
        _CFG.ensure_directories()
        cfg_reloaded = True
        try:
            _CFG_MTIME = _CFG.config_path.stat().st_mtime
        except OSError:
            _CFG_MTIME = 0.0
    elif _CFG_MTIME > 0 and _CFG.config_path.is_file():
        try:
            cur_mt = _CFG.config_path.stat().st_mtime
            if cur_mt > _CFG_MTIME:
                _CFG = HarnessConfig.load(_CFG.config_path) if in_pytest else HarnessConfig.load_cached(_CFG.config_path)
                _CFG.ensure_directories()
                _CFG_MTIME = cur_mt
                _RERANKER = None
                cfg_reloaded = True
        except OSError:
            pass

    if in_pytest and not cfg_reloaded and _CFG is not None and _DB is not None:
        if _CFG.encrypt_vault:
            refresh_active_vault_session(_CFG)
        embedder = _EMBEDDER if _EMBEDDER is not None else _create_embedder(_CFG)
        return _CFG, _DB, embedder

    db_target_changed = (
        cfg_reloaded
        and prev_cfg is not None
        and (
            bool(prev_cfg.encrypt_vault) != bool(_CFG.encrypt_vault)
            or prev_cfg.db_path != _CFG.db_path
            or int(prev_cfg.embedding_dimensions) != int(_CFG.embedding_dimensions)
        )
    )
    if _DB is None or db_target_changed:
        _DB = get_model_manager().get_db(_CFG)
    elif _CFG.encrypt_vault:
        refresh_active_vault_session(_CFG)

    embedder = _EMBEDDER if _EMBEDDER is not None else _create_embedder(_CFG)
    return _CFG, _DB, embedder


def _notify_ui_change(cfg: HarnessConfig, tool_name: str) -> None:
    if not tool_name:
        return
    try:
        notify_coordinator_change(cfg, {"source": "mcp", "tool": tool_name})
    except Exception:
        pass


def _seal_vault_if_needed(cfg: HarnessConfig, tool_name: str = "") -> None:
    if cfg.encrypt_vault:
        seal_active_vault_session(cfg)
    if tool_name:
        _notify_ui_change(cfg, tool_name)


def _get_reranker(cfg: HarnessConfig) -> LocalReranker:
    if _RERANKER is not None:
        return _RERANKER
    return get_model_manager().get_reranker(cfg)


def _vault_locked_error(exc: VaultKeyError, cfg: HarnessConfig | None = None) -> dict[str, Any]:
    eff_cfg = cfg or _CFG
    loc = resolve_locale(cfg=eff_cfg)
    ui_url = ui_base_url(eff_cfg) if eff_cfg is not None else "http://127.0.0.1:8765"
    return {
        "ok": False,
        "vault_locked": True,
        "error": i18n_t("vault_locked_error", loc),
        "hint": i18n_t("vault_locked_hint", loc),
        "detail": str(exc),
        "ui_url": ui_url,
    }


def _resolve_topic_arg(cfg: HarnessConfig, raw: str | None) -> str | None:
    clean = str(raw or "").strip()
    if not clean:
        return None
    return cfg.resolve_existing_topic(clean)


def _project_fields(item: dict[str, Any], fields: list[str] | None) -> dict[str, Any]:
    if not fields:
        return item
    wanted = set(fields)
    if "doc_id" in item:
        wanted.add("doc_id")
    return {k: v for k, v in item.items() if k in wanted}


def _cleanup_old_temp_vlm_images(
    max_age_sec: int = 1800,
    *,
    doc_id: str = "",
    page_num: int | None = None,
) -> None:
    tmp_root = Path(tempfile.gettempdir())
    if doc_id and page_num is not None:
        pattern = f"dv_vlm_{doc_id[:8]}_p{int(page_num)}_*.png"
        try:
            for f in tmp_root.glob(pattern):
                if f.is_file():
                    f.unlink(missing_ok=True)
        except OSError:
            pass
        return

    cutoff = time.time() - max_age_sec
    try:
        for f in tmp_root.glob("dv_vlm_*.png"):
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
    except OSError:
        pass


def cleanup_all_temp_vlm_images() -> int:
    """Remove all decrypted temporary VLM page images from the system temp directory."""
    tmp_root = Path(tempfile.gettempdir())
    removed = 0
    try:
        for f in tmp_root.glob("dv_vlm_*.png"):
            if f.is_file():
                try:
                    f.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return removed


atexit.register(cleanup_all_temp_vlm_images)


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


def _build_passport(
    cfg: HarnessConfig,
    db: HarnessDB,
    doc_id: str,
    *,
    detail: str = "compact",
    fields: list[str] | None = None,
    include_proposed: bool = False,
) -> dict[str, Any]:
    passport = db.get_document_passport(doc_id, include_proposed=include_proposed)
    if not passport:
        return {"ok": False, "error": f"Document {doc_id} not found"}

    loc = resolve_locale(cfg=cfg)
    mode = str(detail or "compact").lower()
    sections_count = len(db.get_document_sections(doc_id))
    exhibits_count = len(db.get_document_exhibits(doc_id))
    ext_profile = str(passport.get("extraction_profile") or "")
    ext_schema = get_extraction_schema(ext_profile) if ext_profile else {}
    folder_ctx = db.get_folder_context_chain(str(passport.get("topic") or ""))
    risk = str(passport.get("prompt_injection_risk") or "")
    searchable_applied = bool(passport.get("searchable_pdf_applied"))
    if mode == "full":
        for t in passport.get("tags") or []:
            t["display_name"] = tag_display_name(
                str(t.get("tag_type") or ""),
                loc,
                str(t.get("label") or ""),
            )
        passport["sections_count"] = sections_count
        passport["exhibits_count"] = exhibits_count
        passport["prompt_injection_risk"] = risk
        passport["extraction_profile"] = ext_profile
        passport["extraction_schema"] = ext_schema
        passport["searchable_pdf_applied"] = searchable_applied
        passport["folder_context"] = folder_ctx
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

    compact_tags: list[dict[str, Any]] = []
    for t in (passport.get("tags") or [])[:40]:
        ttype = str(t.get("tag_type") or "")
        dname = tag_display_name(ttype, loc, str(t.get("label") or ""))
        tag_entry: dict[str, Any] = {
            "id": t["id"],
            "tag_type": ttype,
            "value": t["value"],
            "status": t["status"],
            "page_num": t["page_num"],
        }
        if dname and dname.lower() != ttype.lower():
            tag_entry["display_name"] = dname
        compact_tags.append(tag_entry)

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
        "status": passport.get("status") or "ok",
        "parent_doc_id": passport.get("parent_doc_id") or "",
        "table_count": int(passport.get("table_count") or 0),
        "needs_vlm_pages": list(passport.get("needs_vlm_pages") or []),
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
        "tags": compact_tags,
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
        "sections_count": sections_count,
        "exhibits_count": exhibits_count,
        "prompt_injection_risk": risk,
        "extraction_profile": ext_profile,
        "extraction_schema": ext_schema,
        "searchable_pdf_applied": searchable_applied,
        "folder_context": folder_ctx,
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


def _safe_contained_path(
    raw_path: Any,
    cfg: HarnessConfig,
    allowed_dir: Path,
    *,
    fallback_name: str = "",
    check_enc_symlink: bool = False,
) -> Path | None:
    raw = str(raw_path or "").strip()
    if raw:
        cand = resolve_path(raw, cfg.root_dir)
    elif fallback_name:
        cand = allowed_dir / fallback_name
    else:
        return None
    if cand.is_symlink():
        return None
    if check_enc_symlink and cand.with_name(cand.name + ".enc").is_symlink():
        return None
    try:
        resolved = cand.resolve()
        base_resolved = allowed_dir.resolve()
    except OSError:
        return None
    if resolved == base_resolved or not resolved.is_relative_to(base_resolved):
        return None
    return resolved


def _collect_status_payload(cfg: HarnessConfig, db: HarnessDB) -> dict[str, Any]:
    from .updater import _read_app_version, get_cached_update_status, get_pending_restart
    from .upgrade_engine import compute_upgrade_plan

    loc = resolve_locale(cfg=cfg)
    folders = db.list_folders_tree()
    cached_upd = get_cached_update_status(cfg)
    pending_restart = bool(get_pending_restart(cfg))
    up_plan = compute_upgrade_plan(cfg, db, include_doc_samples=False, check_parsed_files=False)
    ui_url = ui_base_url(cfg)
    try:
        trash_count = len(db.list_trashed_documents(limit=500))
    except Exception:
        trash_count = 0
    return {
        "name": "DocVault",
        "version": __version__,
        "app_version": _read_app_version(cfg.root_dir),
        "restart_required": pending_restart,
        "update_available": bool(cached_upd.get("update_available")),
        "upgrade_pending": {
            "needs_upgrade": bool(up_plan.get("needs_upgrade")),
            "total_affected_docs": int(up_plan.get("total_affected_docs") or 0),
            "counts": up_plan.get("counts") or {},
        },
        "os": platform.system(),
        "machine": platform.machine(),
        "root_dir": str(cfg.root_dir),
        "archive_dir": str(cfg.archive_dir),
        "originals_dir": str(cfg.originals_dir),
        "instructions_file": str(cfg.root_dir / "AGENTS.md"),
        "ui_url": ui_url,
        "ui_language": cfg.ui_language,
        "effective_language": loc,
        "auto_open_ui": bool(cfg.auto_open_ui),
        "auto_open_ui_cooldown_sec": int(cfg.auto_open_ui_cooldown_sec),
        "desktop_shortcut": get_desktop_shortcut_status(cfg),
        "default_quality_tier": "raw:no_llm",
        "ocr_backend": cfg.ocr_backend,
        "max_pages": cfg.max_pages,
        "encrypt_vault": bool(cfg.encrypt_vault),
        "vault_locked": False,
        "auto_sort_by_keywords": cfg.auto_sort_by_keywords,
        "mcp_data_notice": i18n_t("mcp_data_notice", loc),
        "inbox_dirs": [str(p) for p in cfg.all_inbox_dirs],
        "pending_inbox_files": count_pending_inbox_files(cfg),
        "watched_folders_count": len([w for w in cfg.watched_folders if w.get("enabled", True)]),
        "auto_watch_archive": bool(cfg.auto_watch_archive),
        "fallback_scan_interval_sec": int(cfg.fallback_scan_interval_sec),
        "hardware": detect_hardware().to_dict(),
        "compute_plan": get_compute_plan(cfg).to_dict(),
        "guard_status": get_resource_guard().status(),
        "calibration": load_cached_calibration(cfg),
        "calibration_running": is_calibration_running(),
        "quarantine_count": len(list_quarantine_files(cfg)),
        "trash_count": trash_count,
        "http_mcp_enabled": bool(cfg.mcp_http_enabled),
        "http_mcp_url": f"{ui_url}{cfg.mcp_http_path}",
        "imap_accounts_count": len(cfg.imap_accounts),
        "apple_vision_available": is_apple_vision_available(cache_dir=cfg.ocria_cache_dir),
        "obsidian_export_dir": str(cfg.obsidian_export_dir),
        "topic_categories": cfg.topic_categories,
        "topic_display_names": {t_path: topic_display_name(t_path, loc) for t_path in cfg.topic_categories},
        "folders_count": len(folders),
        "reranker_enabled": cfg.reranker_enabled,
        "modules": cfg.modules_flags,
        "loaded_models": get_loaded_models_status(),
        "stats": db.get_stats(),
        "recommended_workflow": "get_review_queue -> batch_get_passports -> plan_read / read_section / context_pack -> batch_update_document_analysis",
    }


@mcp.tool(annotations=_READ_ONLY)
def get_harness_status() -> dict[str, Any]:
    """Return DocVault archive stats, folder tree summary, localization info, vault encryption status, and workflow."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        cfg_err = _CFG
        if cfg_err is None:
            try:
                cfg_err = HarnessConfig.load() if os.environ.get("PYTEST_CURRENT_TEST") else HarnessConfig.load_cached()
            except Exception:
                cfg_err = None
        if cfg_err is not None:
            _trigger_session_auto_open(cfg_err)
        return _vault_locked_error(exc, cfg_err)
    _trigger_session_auto_open(cfg)
    return _collect_status_payload(cfg, db)


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def scan_inboxes_now(
    include_watched: Annotated[bool, Field(description="Also sync enabled external watched folders")] = True,
    include_archive: Annotated[bool, Field(description="Also index untracked files dropped directly into data/archive/")] = True,
    include_imap: Annotated[bool, Field(description="Also poll configured IMAP accounts when [imap].enabled=true")] = False,
) -> dict[str, Any]:
    """Scan INBOX_DROP_HERE/, data/inbox/, watched folders, untracked data/archive/ drops, and optionally IMAP."""
    try:
        cfg, _, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    res = scan_all_sources(
        cfg,
        include_inboxes=True,
        include_watched=bool(include_watched),
        include_archive=bool(include_archive),
        locale=cfg.effective_locale(),
    )
    imap_summary: dict[str, Any] | None = None
    if include_imap and cfg.imap_enabled:
        cfg_p, db_p, parser_p, embedder_p = get_shared_pipeline(cfg)
        imap_summary = sync_imap_accounts(cfg_p, db_p, parser_p, embedder_p)
        if int(imap_summary.get("ingested") or 0) > 0:
            _notify_ui_change(cfg, "scan_inboxes_now")
    if res["processed"] > 0:
        _notify_ui_change(cfg, "scan_inboxes_now")
    log_event(
        cfg.logs_dir,
        "mcp",
        "scan_inboxes_now",
        {
            "processed": res["processed"],
            "inbox_processed": res["inbox_processed"],
            "watched_processed": res["watched_processed"],
            "archive_processed": res["archive_processed"],
            "include_imap": bool(include_imap),
        },
    )
    out: dict[str, Any] = {
        "ok": True,
        "processed": res["processed"],
        "inbox_processed": res["inbox_processed"],
        "watched_processed": res["watched_processed"],
        "archive_processed": res["archive_processed"],
        "watched_folders_checked": res["watched_folders_checked"],
        "inbox_dirs": [str(p) for p in cfg.all_inbox_dirs],
        "errors": res["errors"],
        "results": res["results"],
    }
    if imap_summary is not None:
        out["imap"] = imap_summary
    return out


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def ingest_file_now(
    file_path: Annotated[str, Field(description="Absolute or workspace-relative path to a local file to ingest")],
) -> dict[str, Any]:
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
    with get_resource_guard().dynamic_slot(
        get_compute_plan(cfg),
        is_heavy=(target.suffix.lower() in VISUAL_OCR_EXTENSIONS),
    ):
        res = run_ingest_file(
            target,
            cfg,
            db,
            parser,
            embedder,
            move_from_inbox=False,
            forced_topic=topic_hint,
        )
    if res.get("status") in {"ingested", "quarantined"}:
        _notify_ui_change(cfg, "ingest_file_now")
    return res


@mcp.tool(annotations=_READ_ONLY)
def list_documents(
    topic: Annotated[str | None, Field(description="Optional folder/topic filter (all 10 UI languages resolved)")] = None,
    include_subfolders: Annotated[bool, Field(description="Include descendant subfolders under topic")] = True,
    analysis_status: Annotated[Literal["raw", "verified_agent", "needs_recheck"] | None, Field(description="Filter by verification status")] = None,
    needs_review_only: Annotated[bool, Field(description="Only return documents awaiting AI review or recheck")] = False,
    query: Annotated[str | None, Field(description="Optional case-insensitive filename/summary/topic substring filter")] = None,
    limit: Annotated[int, Field(description="Max documents to return per page", ge=1, le=500)] = 40,
    offset: Annotated[int, Field(description="Offset when paginated=False and cursor is None", ge=0)] = 0,
    cursor: Annotated[str | None, Field(description="Keyset cursor ('updated_at|doc_id') from a prior paginated call")] = None,
    detail: Annotated[Literal["compact", "standard", "full"], Field(description="Response verbosity")] = "compact",
    fields: Annotated[list[str] | None, Field(description="Optional projection of returned fields")] = None,
    paginated: Annotated[bool, Field(description="When True, return {ok, items, count, next_cursor, has_more} instead of list")] = False,
) -> list[dict[str, Any]] | dict[str, Any]:
    """List indexed documents (supports nested topics, review status filter, compact detail, cursor pagination)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc) if paginated else [_vault_locked_error(exc)]

    resolved_topic = _resolve_topic_arg(cfg, topic)
    use_pagination = bool(paginated or cursor is not None)
    req_limit = limit + (1 if use_pagination else 0)
    if needs_review_only and not analysis_status and not resolved_topic and not query and offset == 0:
        rows = db.list_needs_review(
            limit=req_limit,
            include_subfolders=include_subfolders,
            cursor=cursor,
        )
    else:
        rows = db.list_documents(
            topic=resolved_topic,
            include_subfolders=include_subfolders,
            analysis_status=analysis_status,
            needs_review_only=needs_review_only,
            query=query,
            limit=req_limit,
            offset=offset,
            cursor=cursor,
        )

    has_more = False
    if use_pagination and len(rows) > limit:
        has_more = True
        rows = rows[:limit]

    formatted = [_project_fields(_compact_doc_row(r, detail), fields) for r in rows]
    if use_pagination:
        next_c = f"{rows[-1]['updated_at']}|{rows[-1]['doc_id']}" if (has_more and rows) else None
        return {
            "ok": True,
            "items": formatted,
            "count": len(formatted),
            "next_cursor": next_c,
            "has_more": has_more,
        }
    return formatted


@mcp.tool(annotations=_READ_ONLY)
def get_review_queue(
    limit: Annotated[int, Field(description="Max queue items to return", ge=1, le=200)] = 20,
    cursor: Annotated[str | None, Field(description="Keyset cursor from previous page")] = None,
    topic: Annotated[str | None, Field(description="Optional folder/topic filter (all 10 UI languages resolved)")] = None,
    include_subfolders: Annotated[bool, Field(description="Include descendant subfolders under topic")] = True,
    include_recheck: Annotated[bool, Field(description="Include user-flagged recheck items")] = True,
    detail: Annotated[Literal["compact", "standard", "full"], Field(description="Response verbosity")] = "compact",
) -> dict[str, Any]:
    """Get paginated queue of documents needing AI verification (raw:no_llm, draft, truncated, or recheck requested)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    resolved_topic = _resolve_topic_arg(cfg, topic)
    rows = db.list_needs_review(
        limit=limit + 1,
        topic=resolved_topic,
        include_subfolders=include_subfolders,
        include_recheck=include_recheck,
        cursor=cursor,
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    total_pending = db.count_documents(topic=resolved_topic, include_subfolders=include_subfolders, needs_review_only=True)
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


@mcp.tool(annotations=_READ_ONLY)
def get_document_passport(
    doc_id: Annotated[str, Field(description="64-char document ID")],
    detail: Annotated[Literal["compact", "standard", "full"], Field(description="Response verbosity")] = "compact",
    fields: Annotated[list[str] | None, Field(description="Optional field projection list")] = None,
    include_proposed: Annotated[bool, Field(description="Include proposed draft relations alongside verified/auto links")] = False,
) -> dict[str, Any]:
    """Get document metadata, outline, tags, relations, and citation evidence (compact by default; 'full' for all arrays)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    return _build_passport(cfg, db, doc_id, detail=detail, fields=fields, include_proposed=include_proposed)


@mcp.tool(annotations=_READ_ONLY)
def batch_get_passports(
    doc_ids: Annotated[list[str], Field(description="Up to 30 document IDs to inspect in one call")],
    detail: Annotated[Literal["compact", "standard", "full"], Field(description="Response verbosity")] = "compact",
    max_snippet_chars: Annotated[int, Field(description="Leading text snippet length per doc (0 to omit)", ge=0, le=4000)] = 400,
    fields: Annotated[list[str] | None, Field(description="Optional field projection list")] = None,
    include_proposed: Annotated[bool, Field(description="Include proposed draft relations alongside verified/auto links")] = False,
) -> dict[str, Any]:
    """Fetch passports and leading page snippets for up to 30 documents in a single round-trip."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    all_clean_ids = list(dict.fromkeys(str(d).strip() for d in doc_ids if str(d).strip()))
    dropped_count = max(0, len(all_clean_ids) - 30)
    truncated = dropped_count > 0
    clean_ids = all_clean_ids[:30]
    bulk_texts = db.get_bulk_pages_text(clean_ids) if (clean_ids and max_snippet_chars > 0) else {}

    items: list[dict[str, Any]] = []
    missing: list[str] = []
    for did in clean_ids:
        p = _build_passport(
            cfg,
            db,
            did,
            detail=detail,
            fields=None,
            include_proposed=include_proposed,
        )
        if p.get("ok") is False and "not found" in str(p.get("error", "")):
            missing.append(did)
            continue
        if max_snippet_chars > 0:
            raw_txt = bulk_texts.get(did, "")
            if raw_txt.startswith("<!-- Page 1 -->\n"):
                raw_txt = raw_txt[len("<!-- Page 1 -->\n") :]
            p["snippet"] = raw_txt[:max_snippet_chars]
        items.append(_project_fields(p, fields))
    return {
        "ok": True,
        "count": len(items),
        "missing": missing,
        "truncated": truncated,
        "dropped_count": dropped_count,
        "items": items,
    }


@mcp.tool(annotations=_READ_ONLY)
def get_document_markdown(
    doc_id: Annotated[str, Field(description="64-char document ID")],
    start_page: Annotated[int, Field(description="1-based start page", ge=1)] = 1,
    end_page: Annotated[int | None, Field(description="Optional 1-based end page (inclusive)", ge=1)] = None,
    max_chars: Annotated[int, Field(description="Cumulative character budget across returned pages", ge=200)] = 8000,
    return_full_markdown: Annotated[bool, Field(description="When True, bypass max_chars and include full_markdown")] = False,
    detail: Annotated[Literal["compact", "full"], Field(description="'compact' strips blocks/screenshot_path; 'full' includes them")] = "compact",
    include_native_text: Annotated[bool, Field(description="When True, include stored native_text and OCR quality fields per page")] = False,
) -> dict[str, Any]:
    """Read extracted Markdown across start_page..end_page enforcing cumulative max_chars budget."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    passport = db.get_document_passport(doc_id)
    if not passport:
        return {"ok": False, "error": f"Document {doc_id} not found"}

    page_count = max(1, int(passport.get("page_count") or 1))
    lo = max(1, int(start_page))
    hi = max(lo, int(end_page)) if end_page is not None else page_count
    limit = max(200, int(max_chars))
    compact_mode = str(detail or "compact").lower() != "full"

    md_rel = str(passport.get("md_path") or "")
    abs_md = _safe_contained_path(md_rel, cfg, cfg.parsed_dir, fallback_name=f"{doc_id}.md", check_enc_symlink=True)
    pages = db.read_pages(doc_id, start_page=lo, end_page=hi)
    native_map: dict[int, dict[str, Any]] = {}
    if include_native_text and pages:
        with db._connect() as conn:
            n_rows = conn.execute(
                """
                SELECT page_num, native_text, text_source, ocr_quality_score, ocr_loop_detected
                FROM pages
                WHERE doc_id = ? AND page_num BETWEEN ? AND ?
                """,
                (doc_id, lo, hi),
            ).fetchall()
            for r in n_rows:
                native_map[int(r["page_num"])] = dict(r)

    bounded_pages: list[dict[str, Any]] = []
    md_parts: list[str] = []
    used_chars = 0
    truncated = False
    next_page: int | None = None

    if pages:
        for p in pages:
            p_num = int(p["page_num"])
            p_text = str(p.get("text") or "")
            header = f"<!-- Page {p_num} -->\n"
            sep_cost = 2 if bounded_pages else 0
            chunk = header + p_text

            if not return_full_markdown:
                remaining = limit - used_chars - sep_cost
                if remaining <= 0:
                    truncated = True
                    next_page = p_num
                    break
                if len(chunk) > remaining:
                    if bounded_pages:
                        truncated = True
                        next_page = p_num
                        break
                    take = max(0, remaining - len(header))
                    p_text = p_text[:take]
                    chunk = header + p_text
                    truncated = True
                    next_page = (p_num + 1) if p_num < page_count else None

            page_item = dict(p)
            page_item["text"] = p_text
            if include_native_text and p_num in native_map:
                nm = native_map[p_num]
                page_item["native_text"] = str(nm.get("native_text") or "")
                page_item["text_source"] = str(nm.get("text_source") or "parser")
                page_item["ocr_quality_score"] = float(nm.get("ocr_quality_score") if nm.get("ocr_quality_score") is not None else -1.0)
                page_item["ocr_loop_detected"] = bool(nm.get("ocr_loop_detected"))
            if compact_mode:
                page_item.pop("blocks", None)
                page_item.pop("screenshot_path", None)
            bounded_pages.append(page_item)
            md_parts.append(chunk)
            used_chars += sep_cost + len(chunk)
            if truncated:
                break

        if not truncated and end_page is not None and bounded_pages:
            last_p = int(bounded_pages[-1]["page_num"])
            if last_p < page_count:
                next_page = last_p + 1

        assembled_md = "\n\n".join(md_parts)
        raw_total = sum(len(f"<!-- Page {int(p['page_num'])} -->\n{p.get('text') or ''}") for p in pages) + max(0, 2 * (len(pages) - 1))
    else:
        assembled_md = ""
        raw_total = 0
        if lo == 1 and abs_md is not None:
            passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
            try:
                disk_md = read_protected_text(abs_md, encrypt=cfg.encrypt_vault, passphrase=passphrase)
            except FileNotFoundError:
                disk_md = ""
            raw_total = len(disk_md)
            if return_full_markdown:
                assembled_md = disk_md
            else:
                truncated = len(disk_md) > limit
                assembled_md = disk_md[:limit]

    _attach_detail_evidence(cfg, db, bounded_pages, quote_fields=("text",), forced_doc_id=doc_id, detail=detail)
    risk = str(passport.get("prompt_injection_risk") or "")
    out: dict[str, Any] = {
        "ok": True,
        "doc_id": doc_id,
        "filename": passport["filename"],
        "page_count": page_count,
        "start_page": lo,
        "end_page": int(bounded_pages[-1]["page_num"]) if bounded_pages else lo,
        "total_chars": raw_total,
        "truncated": truncated,
        "next_page": next_page,
        "markdown": assembled_md,
        "pages": bounded_pages,
        "untrusted_content": True,
        "prompt_injection_risk": risk,
        "security_notice": untrusted_envelope_notice(risk),
        "ev": build_compact_evidence(doc_id=doc_id, page_num=lo, quote=assembled_md[:140]),
    }

    if return_full_markdown:
        passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
        full_md: str | None = None
        if abs_md is not None:
            try:
                full_md = read_protected_text(abs_md, encrypt=cfg.encrypt_vault, passphrase=passphrase)
            except FileNotFoundError:
                full_md = None
        if full_md is None:
            all_pages = pages if (lo == 1 and hi >= page_count) else db.read_pages(doc_id, start_page=1, end_page=page_count)
            full_md = "\n\n".join(f"<!-- Page {p['page_num']} -->\n{p['text']}" for p in all_pages)
        out["full_markdown"] = full_md
        out["total_chars"] = len(full_md)

    if not compact_mode:
        out["md_path"] = md_rel if abs_md is not None else ""
        out["abs_md_path"] = str(abs_md) if abs_md is not None else ""
    return out


@mcp.tool(annotations=_READ_ONLY)
def get_document_tables(
    doc_id: Annotated[str, Field(description="64-char document ID")],
    detail: Annotated[Literal["compact", "full"], Field(description="Response verbosity")] = "compact",
) -> list[dict[str, Any]]:
    """Retrieve all extracted tables from a document in Markdown and CSV formats."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return [_vault_locked_error(exc)]
    tables = db.get_tables(doc_id=doc_id)
    passport = db.get_document_passport(doc_id) or {}
    risk = str(passport.get("prompt_injection_risk") or "")
    notice = untrusted_envelope_notice(risk)
    items = _attach_detail_evidence(cfg, db, tables, quote_fields=("markdown", "csv_text"), forced_doc_id=doc_id, detail=detail)
    for item in items:
        if isinstance(item, dict) and not item.get("error"):
            item["untrusted_content"] = True
            item["security_notice"] = notice
    return items


def _image_media_format(ext: str) -> str:
    clean = ext.lstrip(".").lower()
    if clean == "jpg":
        return "jpeg"
    if clean in {"tif", "tiff"}:
        return "tiff"
    return clean or "png"


@mcp.tool(annotations=_READ_ONLY)
def get_page_image(
    doc_id: Annotated[str, Field(description="64-char document ID")],
    page_num: Annotated[int, Field(description="1-based page number", ge=1)] = 1,
    inline_image: Annotated[bool, Field(description="When True, return MCP Image content instead of file path dict")] = False,
) -> dict[str, Any] | Image:
    """Decrypt/render PDF or image page into a temporary readable PNG (or MCP Image if inline_image=True)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    passport = db.get_document_passport(doc_id)
    if not passport:
        return {"ok": False, "error": f"Document {doc_id} not found"}

    page_count = max(1, int(passport.get("page_count") or 1))
    if page_num < 1 or page_num > page_count:
        return {"ok": False, "error": f"page_num must be between 1 and {page_count} (got {page_num})"}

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
        existing_abs = _safe_contained_path(existing_rel, cfg, cfg.parsed_dir, check_enc_symlink=True)
        enc_abs = existing_abs.with_name(existing_abs.name + ".enc") if existing_abs is not None else None
        if existing_abs is not None and enc_abs is not None and (existing_abs.is_file() or (enc_abs.is_file() and cfg.encrypt_vault)):
            if inline_image:
                raw_png = read_protected_bytes(
                    existing_abs,
                    encrypt=cfg.encrypt_vault,
                    passphrase=passphrase,
                    kind="parsed_png",
                    fallback_kinds=("parsed_bin", "generic"),
                )
                return Image(data=raw_png, format="png")
            if existing_abs.is_file():
                return {"ok": True, "doc_id": doc_id, "page_num": page_num, "image_path": str(existing_abs), "evidence": ev}
            raw_png = read_protected_bytes(
                existing_abs,
                encrypt=True,
                passphrase=passphrase,
                kind="parsed_png",
                fallback_kinds=("parsed_bin", "generic"),
            )
            with tempfile.NamedTemporaryFile(prefix=f"dv_vlm_{doc_id[:8]}_p{int(page_num)}_", suffix=".png", delete=False) as tf:
                tmp_png = Path(tf.name)
                tf.write(raw_png)
            try:
                os.chmod(tmp_png, 0o600)
            except OSError:
                pass
            return {"ok": True, "doc_id": doc_id, "page_num": page_num, "image_path": str(tmp_png), "evidence": ev}

    src_abs: Path | None = None
    for rel, allowed_base in (
        (str(passport.get("archive_path") or ""), cfg.archive_dir),
        (str(passport.get("original_path") or ""), cfg.originals_dir),
    ):
        if rel:
            p = _safe_contained_path(rel, cfg, allowed_base)
            if p is not None and p.is_file():
                src_abs = p
                break
    if src_abs is None:
        return {"ok": False, "error": "Source document file not found"}

    ext = src_abs.suffix.lower()
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}:
        if inline_image:
            return Image(data=src_abs.read_bytes(), format=_image_media_format(ext))
        return {"ok": True, "doc_id": doc_id, "page_num": 1, "image_path": str(src_abs), "evidence": ev}
    if ext in {".heic", ".heif"}:
        png_bytes = convert_heic_to_png_bytes(src_abs)
        if not png_bytes:
            return {"ok": False, "error": f"HEIC/HEIF conversion unavailable for {ext}"}
        if inline_image:
            return Image(data=png_bytes, format="png")
        with tempfile.NamedTemporaryFile(prefix=f"dv_vlm_{doc_id[:8]}_p1_", suffix=".png", delete=False) as tf:
            tmp_png = Path(tf.name)
            tf.write(png_bytes)
        try:
            os.chmod(tmp_png, 0o600)
        except OSError:
            pass
        return {"ok": True, "doc_id": doc_id, "page_num": 1, "image_path": str(tmp_png), "evidence": ev}
    if ext != ".pdf":
        return {"ok": False, "error": f"Page rendering is supported for PDF/images, got {ext}"}

    plain_shot = _safe_contained_path("", cfg, cfg.parsed_dir, fallback_name=f"{doc_id}_p{int(page_num)}.png", check_enc_symlink=True)
    if plain_shot is None:
        return {"ok": False, "error": "Invalid document ID"}
    with tempfile.NamedTemporaryFile(prefix=f"dv_vlm_{doc_id[:8]}_p{int(page_num)}_", suffix=".png", delete=False) as tf:
        render_dst = Path(tf.name)
    if not render_pdf_page_png(src_abs, int(page_num), render_dst):
        render_dst.unlink(missing_ok=True)
        return {"ok": False, "error": f"Failed to render page {page_num} of {src_abs.name}"}

    png_bytes = render_dst.read_bytes()
    write_protected_bytes(plain_shot, png_bytes, encrypt=cfg.encrypt_vault, passphrase=passphrase, kind="parsed_png")

    rel_shot = to_portable_relpath(plain_shot, cfg.root_dir)
    with db._connect() as conn:
        conn.execute("UPDATE pages SET screenshot_path = ? WHERE doc_id = ? AND page_num = ?", (rel_shot, doc_id, int(page_num)))
        conn.commit()
    _seal_vault_if_needed(cfg)

    if inline_image:
        render_dst.unlink(missing_ok=True)
        if cfg.encrypt_vault:
            plain_shot.unlink(missing_ok=True)
        return Image(data=png_bytes, format="png")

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
    return {"ok": True, "doc_id": doc_id, "page_num": page_num, "image_path": returned_path, "evidence": ev}


@mcp.tool(annotations=_READ_ONLY)
def find_exact(
    query: Annotated[str, Field(min_length=1, description="Exact identifier, phone, INN, IBAN, contract number, or phrase")],
    limit: Annotated[int, Field(description="Max matches per category", ge=1, le=200)] = 20,
    detail: Annotated[Literal["compact", "full"], Field(description="Response verbosity")] = "compact",
    fields: Annotated[list[str] | None, Field(description="Optional field projection list")] = None,
) -> dict[str, Any]:
    """Exact search for phone numbers, contract/invoice numbers, INN/KPP, IBAN, dates, emails, or trigram substrings."""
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


@mcp.tool(annotations=_READ_ONLY)
def find_by_date(
    date_from: Annotated[str, Field(description="Inclusive start date YYYY-MM-DD")] = "",
    date_to: Annotated[str, Field(description="Inclusive end date YYYY-MM-DD")] = "",
    exact_date: Annotated[str, Field(description="Exact date YYYY-MM-DD (overrides range if set)")] = "",
    include_events: Annotated[bool, Field(description="Include calendar events in timeline")] = True,
    include_documents: Annotated[bool, Field(description="Include documents and date mentions in timeline")] = True,
    limit: Annotated[int, Field(description="Max matches per category", ge=1, le=200)] = 30,
    detail: Annotated[Literal["compact", "full"], Field(description="Response verbosity")] = "compact",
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


@mcp.tool(annotations=_READ_ONLY)
def search_documents(
    query: Annotated[str, Field(min_length=1, description="Natural language or keyword search query")],
    topic: Annotated[str | None, Field(description="Optional folder/topic filter (all 10 UI languages resolved)")] = None,
    include_subfolders: Annotated[bool, Field(description="Include descendant subfolders under topic")] = True,
    limit: Annotated[int, Field(description="Max ranked hits to return", ge=1, le=100)] = 10,
    include_inactive: Annotated[bool, Field(description="Include superseded documents")] = False,
    use_reranker: Annotated[bool, Field(description="Apply bge-reranker over top hybrid candidates")] = True,
    detail: Annotated[Literal["compact", "full"], Field(description="Response verbosity")] = "compact",
    fields: Annotated[list[str] | None, Field(description="Optional field projection list")] = None,
    max_snippet_chars: Annotated[int, Field(description="Max parent chunk characters in compact mode (0 to omit)", ge=0, le=2000)] = 400,
    metadata_filter: Annotated[dict[str, Any] | None, Field(description="Optional safe structured metadata filter")] = None,
    include_trace: Annotated[bool, Field(description="Include SearchTrace timings/counts on returned hits")] = False,
    min_rerank_score: Annotated[float | None, Field(description="Optional minimum bge-reranker score cutoff (drops weak/absent matches)")] = None,
) -> list[dict[str, Any]]:
    """Hybrid search: FTS5 + trigram + sqlite-vec KNN over chunks -> RRF -> optional CrossEncoder reranker -> evidence."""
    try:
        cfg, db, embedder = _get_runtime()
    except VaultKeyError as exc:
        return [_vault_locked_error(exc)]
    try:
        parsed_filter = parse_metadata_filter(metadata_filter) if metadata_filter is not None else None
    except ValueError as exc:
        return [{"ok": False, "error": str(exc)}]
    resolved_topic = _resolve_topic_arg(cfg, topic)
    q_vec = embedder.embed_query(query)
    reranker = _get_reranker(cfg) if use_reranker else None
    trace = SearchTrace()
    try:
        hits = db.search_hybrid(
            query=query,
            query_embedding=q_vec,
            topic=resolved_topic,
            include_subfolders=include_subfolders,
            limit=limit,
            include_inactive=include_inactive,
            reranker=reranker,
            candidate_pool=cfg.reranker_candidate_pool,
            metadata_filter=parsed_filter,
            trace=trace,
            min_rerank_score=min_rerank_score,
        )
    except ValueError as exc:
        return [{"ok": False, "error": str(exc)}]
    _attach_detail_evidence(cfg, db, hits, quote_fields=("snippet", "parent_text"), detail=detail)
    trace_dict = trace.to_dict()
    log_stage(cfg.logs_dir, "mcp", "search_trace", "ok", details=trace_dict)
    mode = str(detail or "compact").lower()
    if mode == "compact":
        slim: list[dict[str, Any]] = []
        for h in hits:
            snip_raw = str(h.get("snippet") or "")[:240]
            snip_norm = " ".join(snip_raw.split())
            ev_obj = h.get("ev")
            bbox = h.get("bbox")
            if isinstance(ev_obj, dict) and bbox and "bbox" not in ev_obj:
                ev_obj = {**ev_obj, "bbox": bbox}
            ev_q = str(ev_obj.get("q") or "") if isinstance(ev_obj, dict) else ""

            item: dict[str, Any] = {
                "doc_id": h["doc_id"],
                "page_num": h["page_num"],
                "filename": h["filename"],
                "topic": h["topic"],
                "doc_date": h.get("doc_date", ""),
                "score": round(float(h.get("score") or 0.0), 4),
                "analysis_status": h.get("analysis_status", "raw"),
                "is_active": h.get("is_active", True),
                "folder_context": str(h.get("folder_context") or ""),
                "section_id": str(h.get("section_id") or ""),
                "section_path": str(h.get("section_path") or ""),
                "bbox": bbox if bbox is not None else [],
                "prompt_injection_risk": str(h.get("prompt_injection_risk") or ""),
                "untrusted_content": True,
                "ev": ev_obj,
            }
            if snip_norm and snip_norm != ev_q:
                item["snippet"] = snip_raw
            if max_snippet_chars > 0:
                parent_raw = str(h.get("parent_text") or "")[: min(max_snippet_chars, 500)]
                parent_norm = " ".join(parent_raw.split())
                if parent_norm and parent_norm not in {snip_norm, ev_q}:
                    item["parent_text"] = parent_raw
            if h.get("reranked"):
                item["reranked"] = True
            if h.get("rerank_score") is not None:
                item["rerank_score"] = round(float(h["rerank_score"]), 6)
            if include_trace:
                item["trace"] = trace_dict
            slim.append(_project_fields(item, fields))
        out = slim
    else:
        for h in hits:
            h["untrusted_content"] = True
            bbox = h.get("bbox")
            if isinstance(h.get("evidence"), dict) and bbox and "bbox" not in h["evidence"]:
                h["evidence"]["bbox"] = bbox
            if include_trace:
                h["trace"] = trace_dict
        out = [_project_fields(h, fields) for h in hits]
    log_event(
        cfg.logs_dir,
        "mcp",
        "search_documents",
        {"query": query[:64], "topic": resolved_topic or "", "hits": len(out), "detail": mode},
    )
    return out


@mcp.tool(annotations=_READ_ONLY)
def get_graph_context(
    doc_id: Annotated[str, Field(description="Center 64-char document ID")],
    depth: Annotated[int, Field(description="Graph hop depth (1..3)", ge=1, le=3)] = 2,
    max_nodes: Annotated[int, Field(description="Max neighbor nodes returned", ge=1, le=100)] = 25,
    max_edges: Annotated[int, Field(description="Max edges returned", ge=1, le=200)] = 40,
    include_proposed: Annotated[bool, Field(description="Include proposed draft edges alongside verified/auto links")] = False,
    detail: Annotated[Literal["compact", "full"], Field(description="Response verbosity")] = "compact",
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
            "source_doc_id": str(e.get("source_doc_id") or ""),
            "target_doc_id": str(e.get("target_doc_id") or ""),
            "relation_type": e.get("relation_type"),
        }
        sval = str(e.get("shared_value") or "").strip()
        if sval:
            ce["val"] = sval[:64]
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


def _normalize_update_payload(
    outline: list[OutlineItem] | list[dict[str, Any]] | None,
    tags: list[TagInputItem] | list[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
    clean_outline: list[dict[str, Any]] | None = None
    if outline is not None:
        clean_outline = [
            (o.model_dump() if isinstance(o, BaseModel) else OutlineItem.model_validate(o).model_dump())
            for o in outline
        ]
    clean_tags: list[dict[str, Any]] | None = None
    if tags is not None:
        clean_tags = [
            (t.model_dump() if isinstance(t, BaseModel) else TagInputItem.model_validate(t).model_dump())
            for t in tags
        ]
    return clean_outline, clean_tags


def _apply_single_document_update(
    cfg: HarnessConfig,
    db: HarnessDB,
    *,
    doc_id: str,
    topic: str | None = None,
    summary: str | None = None,
    outline: list[OutlineItem] | list[dict[str, Any]] | None = None,
    doc_date: str | None = None,
    canonical_name: str | None = None,
    display_title: str | None = None,
    tags: list[TagInputItem] | list[dict[str, Any]] | None = None,
    related_doc_ids: list[str] | None = None,
    force_overwrite_locked: bool = False,
    actor: str = "external_agent",
) -> dict[str, Any]:
    # Validate outline & tags BEFORE touching files on disk
    try:
        clean_outline, clean_tags = _normalize_update_payload(outline, tags)
    except ValidationError as exc:
        return {"ok": False, "doc_id": doc_id, "error": f"Invalid update payload: {exc}"}

    passport = db.get_document_passport(doc_id)
    if not passport:
        return {"ok": False, "doc_id": doc_id, "error": f"Document {doc_id} not found"}

    locked = set(passport.get("locked_fields") or [])
    is_agent = actor not in {"web_ui_user", "user", "system", "maintenance"}
    skipped_locked_fields: list[str] = []

    effective_topic = topic
    if topic is not None and is_agent and not force_overwrite_locked and "topic" in locked:
        effective_topic = None
        skipped_locked_fields.append("topic")
    effective_summary = summary
    if summary is not None and is_agent and not force_overwrite_locked and "summary" in locked:
        effective_summary = None
        skipped_locked_fields.append("summary")
    effective_outline = clean_outline
    if clean_outline is not None and is_agent and not force_overwrite_locked and "outline" in locked:
        effective_outline = None
        skipped_locked_fields.append("outline")
    effective_date = doc_date
    if doc_date is not None and is_agent and not force_overwrite_locked and "doc_date" in locked:
        effective_date = None
        skipped_locked_fields.append("doc_date")
    effective_canonical = canonical_name
    if canonical_name is not None and is_agent and not force_overwrite_locked and "filename" in locked:
        effective_canonical = None
        skipped_locked_fields.append("filename")

    target_topic = cfg.ensure_topic_registered(effective_topic) if effective_topic else passport["topic"]
    if effective_topic:
        db.ensure_folder(target_topic, created_by=actor)

    target_date = effective_date or passport.get("doc_date") or ""
    new_rel_archive: str | None = None
    new_filename: str | None = None

    should_relocate = bool(
        (effective_topic and target_topic != passport["topic"])
        or effective_canonical
        or (effective_date and effective_date != passport.get("doc_date"))
    )
    if should_relocate:
        cur_arch = _safe_contained_path(passport.get("archive_path"), cfg, cfg.archive_dir)
        if cur_arch is not None and cur_arch.exists():
            base_name = passport.get("original_filename") or passport["filename"]
            target_name = (
                build_canonical_filename(
                    base_name,
                    target_topic,
                    target_date or None,
                    custom_stem=effective_canonical,
                    topic_mode=cfg.filename_topic_mode,
                    max_rel_path_len=cfg.max_archive_rel_path_len,
                )
                if (cfg.canonical_rename or effective_canonical)
                else cur_arch.name
            )
            moved = move_to_topic_folder(cur_arch, cfg.archive_dir, target_topic, doc_id, target_name=target_name)
            new_rel_archive = to_portable_relpath(moved, cfg.root_dir)
            new_filename = moved.name

    ok = db.update_document_analysis(
        doc_id=doc_id,
        topic=target_topic if effective_topic else None,
        summary=effective_summary,
        outline=effective_outline,
        quality_tier="high:external_agent",
        quality_warning="",
        actor=actor,
        new_archive_path=new_rel_archive,
        new_filename=new_filename,
        doc_date=effective_date,
        display_title=display_title,
        force_overwrite_locked=force_overwrite_locked,
    )

    tags_saved = 0
    new_relations = 0
    if ok and clean_tags:
        tag_res = db.upsert_manual_tags(doc_id, clean_tags, actor=actor)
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
        "skipped_locked_fields": skipped_locked_fields,
    }


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def update_document_analysis(
    doc_id: Annotated[str, Field(description="64-char document ID")],
    topic: Annotated[str | None, Field(description="Target folder/subfolder path (all 10 UI languages supported)")] = None,
    summary: Annotated[str | None, Field(description="Concise verified document summary")] = None,
    outline: Annotated[list[OutlineItem] | None, Field(description="Verified section outline entries")] = None,
    doc_date: Annotated[str | None, Field(description="Normalized YYYY-MM-DD document date")] = None,
    canonical_name: Annotated[str | None, Field(description="Optional clean canonical filename stem")] = None,
    display_title: Annotated[str | None, Field(description="Optional concise human-readable title ('what is this')")] = None,
    tags: Annotated[list[TagInputItem] | None, Field(description="Verified or proposed document tags")] = None,
    related_doc_ids: Annotated[list[str] | None, Field(description="Related document IDs to link via agent_related edges")] = None,
    force_overwrite_locked: Annotated[bool, Field(description="Override user-locked fields if explicitly requested")] = False,
    actor: Annotated[str, Field(description="Agent/actor identifier")] = "external_agent",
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
        display_title=display_title,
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
    _seal_vault_if_needed(cfg, tool_name="update_document_analysis")
    log_event(
        cfg.logs_dir,
        "mcp",
        "update_document_analysis",
        {"doc_id": doc_id[:12], "topic": res.get("topic", ""), "tags_saved": res.get("tags_saved", 0), "ok": res.get("ok")},
    )
    return res


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def batch_update_document_analysis(
    updates: Annotated[list[DocumentUpdateItem], Field(description="Up to 50 document updates to commit atomically")],
    actor: Annotated[str, Field(description="Agent/actor identifier")] = "external_agent",
    export_obsidian: Annotated[bool, Field(description="Force refresh of encrypted Obsidian vault snapshot")] = False,
) -> dict[str, Any]:
    """Batch-save verified classification/summaries/tags for up to 50 docs inside a single encrypted DB commit."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)

    dropped_count = max(0, len(updates) - 50)
    truncated = dropped_count > 0
    batch_items = updates[:50]

    # Validate all updates and tag/outline schemas before moving any files on disk
    validated: list[dict[str, Any]] = []
    pre_errors: list[dict[str, Any]] = []
    for idx, raw_item in enumerate(batch_items):
        raw_d = _as_dict(raw_item)
        did = str(raw_d.get("doc_id") or "").strip()
        if not did:
            pre_errors.append({"index": idx, "error": "missing doc_id"})
            continue
        try:
            norm_item = DocumentUpdateItem.model_validate(raw_d).model_dump()
            validated.append(norm_item)
        except ValidationError as exc:
            pre_errors.append({"index": idx, "doc_id": did, "error": f"Invalid update item: {exc}"})

    if pre_errors:
        return {
            "ok": False,
            "updated_count": 0,
            "error_count": len(pre_errors),
            "truncated": truncated,
            "dropped_count": dropped_count,
            "errors": pre_errors,
            "results": [],
        }

    results: list[dict[str, Any]] = []
    updated_count = 0
    errors: list[dict[str, Any]] = []
    with db.batch_write():
        for item in validated:
            did = item["doc_id"]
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
            results.append(
                {
                    "doc_id": did,
                    "ok": r.get("ok"),
                    "topic": r.get("topic"),
                    "skipped_locked_fields": r.get("skipped_locked_fields", []),
                    "error": r.get("error"),
                }
            )
            if r.get("ok"):
                updated_count += 1
            else:
                errors.append(r)

    if export_obsidian or (updated_count > 0 and cfg.auto_export_obsidian):
        try:
            run_export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    _seal_vault_if_needed(cfg, tool_name="batch_update_document_analysis")
    log_event(cfg.logs_dir, "mcp", "batch_update_document_analysis", {"total": len(updates), "updated": updated_count})
    return {
        "ok": len(errors) == 0,
        "updated_count": updated_count,
        "error_count": len(errors),
        "truncated": truncated,
        "dropped_count": dropped_count,
        "results": results,
    }


@mcp.tool(annotations=_WRITE_DESTRUCTIVE)
def manage_folders(
    action: Annotated[Literal["list", "create", "rename", "delete"], Field(description="Folder operation")] = "list",
    path: Annotated[str, Field(description="Target folder/subfolder path (all 10 UI languages resolved)")] = "",
    new_path: Annotated[str, Field(description="New folder path for action='rename'")] = "",
    description: Annotated[str, Field(description="Optional folder description for action='create'")] = "",
    move_docs_to: Annotated[str, Field(description="Destination folder when deleting a non-empty folder")] = "",
) -> dict[str, Any]:
    """List, create, rename, or delete hierarchical folders/subfolders with localized display names."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    act = (action or "list").strip().lower()
    loc = resolve_locale(cfg=cfg)
    if act == "list":
        folders = db.list_folders_tree()
        for node in folders:
            node["display_name"] = topic_display_name(str(node.get("path") or ""), loc)
        return {"ok": True, "language": loc, "folders": folders, "count": len(folders)}

    resolved_path = _resolve_topic_arg(cfg, path) or ""
    if act == "create":
        if not resolved_path:
            return {"ok": False, "error": "path is required"}
        norm = cfg.ensure_topic_registered(resolved_path)
        res = db.ensure_folder(norm, description=description, created_by="external_agent")
        _seal_vault_if_needed(cfg, tool_name="manage_folders")
        return res
    if act == "rename":
        resolved_new_path = _resolve_topic_arg(cfg, new_path) or ""
        if not resolved_path or not resolved_new_path:
            return {"ok": False, "error": "path and new_path are required"}
        res = db.rename_folder(resolved_path, resolved_new_path, cfg=cfg, actor="external_agent")
        _seal_vault_if_needed(cfg, tool_name="manage_folders")
        return res
    if act == "delete":
        if not resolved_path:
            return {"ok": False, "error": "path is required"}
        resolved_move = _resolve_topic_arg(cfg, move_docs_to)
        res = db.delete_folder(resolved_path, cfg=cfg, move_docs_to=resolved_move, actor="external_agent")
        _seal_vault_if_needed(cfg, tool_name="manage_folders")
        return res
    return {"ok": False, "error": f"Unknown action: {action}"}


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def review_graph_relations(
    reviews: Annotated[list[GraphRelationReviewItem], Field(description="Up to 100 edge review decisions or 'add' actions")],
    actor: Annotated[str, Field(description="Agent/actor identifier")] = "external_agent",
) -> dict[str, Any]:
    """Batch verify/reject/reset existing edges or add verified manual edges between documents."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)

    dropped_count = max(0, len(reviews) - 100)
    truncated = dropped_count > 0
    batch_reviews = reviews[:100]

    validated: list[dict[str, Any]] = []
    pre_errors: list[dict[str, Any]] = []
    for idx, raw_item in enumerate(batch_reviews):
        try:
            validated.append(GraphRelationReviewItem.model_validate(_as_dict(raw_item)).model_dump())
        except ValidationError as exc:
            pre_errors.append({"index": idx, "error": f"Invalid relation review item: {exc}"})

    if pre_errors:
        return {
            "ok": False,
            "processed": 0,
            "truncated": truncated,
            "dropped_count": dropped_count,
            "errors": pre_errors,
        }

    processed = 0
    errors: list[dict[str, Any]] = []
    with db.batch_write():
        for item in validated:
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
    _seal_vault_if_needed(cfg, tool_name="review_graph_relations")
    return {
        "ok": len(errors) == 0,
        "processed": processed,
        "truncated": truncated,
        "dropped_count": dropped_count,
        "errors": errors,
    }


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def review_document_tags(
    reviews: Annotated[list[TagReviewItem], Field(description="Up to 100 extracted tag review actions")],
    actor: Annotated[str, Field(description="Agent/actor identifier")] = "external_agent",
) -> dict[str, Any]:
    """Batch verify, edit, flag, or reject extracted document tags inside a single encrypted DB commit."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)

    dropped_count = max(0, len(reviews) - 100)
    truncated = dropped_count > 0
    batch_reviews = reviews[:100]

    validated: list[dict[str, Any]] = []
    pre_errors: list[dict[str, Any]] = []
    for idx, raw_item in enumerate(batch_reviews):
        try:
            validated.append(TagReviewItem.model_validate(_as_dict(raw_item)).model_dump())
        except ValidationError as exc:
            pre_errors.append({"index": idx, "error": f"Invalid tag review item: {exc}"})

    if pre_errors:
        return {
            "ok": False,
            "processed": 0,
            "truncated": truncated,
            "dropped_count": dropped_count,
            "results": [],
            "errors": pre_errors,
        }

    loc = resolve_locale(cfg=cfg)
    processed = 0
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    with db.batch_write():
        for item in validated:
            res = db.review_tag(
                tag_id=int(item["tag_id"]),
                status=item["status"],
                new_value=item.get("new_value"),
                note=item.get("note"),
                actor=actor,
            )
            if res.get("ok"):
                processed += 1
                results.append(res)
            else:
                errors.append(res)

    _seal_vault_if_needed(cfg, tool_name="review_document_tags")
    return {
        "ok": len(errors) == 0,
        "language": loc,
        "processed": processed,
        "truncated": truncated,
        "dropped_count": dropped_count,
        "results": results,
        "errors": errors,
    }


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def request_recheck(
    doc_id: Annotated[str, Field(description="Optional 64-char document ID to flag")] = "",
    topic: Annotated[str, Field(description="Optional folder/topic to flag (all 10 UI languages resolved)")] = "",
    include_subfolders: Annotated[bool, Field(description="Include subfolders when flagging by topic")] = True,
    all_docs: Annotated[bool, Field(description="Flag the entire archive for recheck")] = False,
    reason: Annotated[str, Field(description="Explanation shown in the review queue")] = "",
) -> dict[str, Any]:
    """Flag one document, a folder/subfolder, or entire archive as needs_recheck in AI review queue."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    resolved_topic = _resolve_topic_arg(cfg, topic)
    res = db.request_recheck(
        doc_id=doc_id or None,
        topic=resolved_topic,
        include_subfolders=include_subfolders,
        all_docs=all_docs,
        reason=reason,
        actor="external_agent",
    )
    _seal_vault_if_needed(cfg, tool_name="request_recheck")
    return res


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def update_page_markdown(
    doc_id: Annotated[str, Field(description="64-char document ID")],
    page_num: Annotated[int, Field(description="1-based page number", ge=1)],
    markdown_text: Annotated[str, Field(description="Cleaned/transcribed Markdown content for the page")],
    clear_vlm_flag: Annotated[bool, Field(description="Clear needs_vlm_ocr flag after transcription")] = True,
    actor: Annotated[str, Field(description="Agent/actor identifier")] = "external_agent",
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
        abs_md = _safe_contained_path(md_rel, cfg, cfg.parsed_dir, fallback_name=f"{doc_id}.md", check_enc_symlink=True)
        if abs_md is not None:
            passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
            write_protected_text(abs_md, res["full_markdown"], encrypt=cfg.encrypt_vault, passphrase=passphrase)
        _cleanup_old_temp_vlm_images(doc_id=doc_id, page_num=page_num)
        _seal_vault_if_needed(cfg, tool_name="update_page_markdown")
        pi_risk = str(res.get("prompt_injection_risk") or "")
        if pi_risk:
            res["untrusted_content"] = True
            res["security_notice"] = untrusted_envelope_notice(pi_risk)
    log_event(cfg.logs_dir, "mcp", "update_page_markdown", {"doc_id": doc_id[:12], "page_num": page_num, "ok": res.get("ok")})
    return res


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def mark_document_superseded(
    old_doc_id: Annotated[str, Field(description="64-char ID of older draft/superseded document")],
    new_doc_id: Annotated[str, Field(description="64-char ID of newer active replacement document")],
    evidence_note: Annotated[str, Field(description="Evidence note explaining why new_doc_id supersedes old_doc_id")] = "",
    note: Annotated[str, Field(description="Deprecated alias for evidence_note")] = "",
    actor: Annotated[str, Field(description="Agent/actor identifier")] = "external_agent",
) -> dict[str, Any]:
    """Mark an older draft/version document as superseded by a newer document so search prioritizes active version."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    if not db.document_exists(old_doc_id):
        return {"ok": False, "error": f"Document {old_doc_id} not found", "missing_doc_id": old_doc_id}
    if not db.document_exists(new_doc_id):
        return {"ok": False, "error": f"Document {new_doc_id} not found", "missing_doc_id": new_doc_id}
    if old_doc_id == new_doc_id:
        return {"ok": False, "error": "old_doc_id and new_doc_id must differ"}

    effective_note = (evidence_note or note or "").strip()
    ok = db.mark_superseded(old_doc_id=old_doc_id, new_doc_id=new_doc_id, actor=actor, evidence_note=effective_note)
    _seal_vault_if_needed(cfg, tool_name="mark_document_superseded")
    log_event(
        cfg.logs_dir,
        "mcp",
        "mark_document_superseded",
        {"old": old_doc_id[:12], "new": new_doc_id[:12], "note": effective_note[:80], "ok": ok},
    )
    return {"ok": ok, "old_doc_id": old_doc_id, "superseded_by": new_doc_id, "evidence_note": effective_note}


@mcp.tool(annotations=_WRITE_APPEND)
def memory_save(
    topic: Annotated[str, Field(min_length=1, description="Topic/category label for the memory entry")],
    fact: Annotated[str, Field(min_length=1, description="Durable conclusion, decision, contact, or deadline")],
    doc_id: Annotated[str, Field(description="Optional linked 64-char document ID")] = "",
    author_agent: Annotated[str, Field(description="Author agent identifier")] = "external_agent",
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
    _seal_vault_if_needed(cfg, tool_name="memory_save")
    log_event(cfg.logs_dir, "mcp", "memory_save", {"memory_id": mem_id, "topic": topic, "doc_id": doc_id[:12]})
    return {"ok": True, "memory_id": mem_id, "quality_tier": "high:external_agent"}


@mcp.tool(annotations=_READ_ONLY)
def memory_search(
    query: Annotated[str, Field(description="Semantic/substring query (empty returns recent entries)")] = "",
    topic: Annotated[str | None, Field(description="Optional exact topic filter")] = None,
    limit: Annotated[int, Field(description="Max memory entries to return", ge=1, le=200)] = 15,
    detail: Annotated[Literal["compact", "full"], Field(description="Response verbosity")] = "compact",
) -> list[dict[str, Any]]:
    """Search shared cross-agent memory and prior research notes."""
    try:
        cfg, db, embedder = _get_runtime()
    except VaultKeyError as exc:
        return [_vault_locked_error(exc)]
    q_vec = embedder.embed_query(query) if query.strip() else None
    hits = db.memory_search(query=query, query_embedding=q_vec, topic=topic, limit=limit)
    return _attach_detail_evidence(cfg, db, hits, quote_fields=("fact",), detail=detail)


@mcp.tool(annotations=_WRITE_DESTRUCTIVE)
def manage_memory(
    action: Annotated[Literal["list", "save", "update", "delete"], Field(description="Memory operation")] = "list",
    memory_id: Annotated[int | None, Field(description="Target memory ID (required for update/delete)", ge=1)] = None,
    content: Annotated[str | None, Field(description="Memory fact text for save/update")] = None,
    category: Annotated[str | None, Field(description="Alias for topic")] = None,
    topic: Annotated[str | None, Field(description="Topic/category label")] = None,
    doc_id: Annotated[str | None, Field(description="Optional linked document ID")] = None,
    query: Annotated[str | None, Field(description="Search query when action='list'")] = None,
    limit: Annotated[int, Field(description="Max entries returned when action='list'", ge=1, le=200)] = 30,
) -> dict[str, Any]:
    """List, save, update, or delete shared agent memory entries (action: list|save|update|delete)."""
    try:
        cfg, db, embedder = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    act = (action or "list").strip().lower()
    eff_topic = (topic or category or "").strip()
    if act == "list":
        q_str = (query or "").strip()
        q_vec = embedder.embed_query(q_str) if q_str else None
        hits = db.memory_search(
            query=q_str,
            query_embedding=q_vec,
            topic=eff_topic or None,
            doc_id=(doc_id or "").strip() or None,
            limit=limit,
        )
        _attach_detail_evidence(cfg, db, hits, quote_fields=("fact",), detail="compact")
        return {"ok": True, "memories": hits, "count": len(hits)}
    if act == "save":
        fact_str = (content or "").strip()
        if not fact_str:
            return {"ok": False, "error": "content is required"}
        final_topic = eff_topic or "Общее"
        emb = embedder.embed_passages([fact_str])[0]
        mem_id = db.memory_save(
            topic=final_topic,
            fact=fact_str,
            author_agent="external_agent",
            doc_id=(doc_id or "").strip(),
            quality_tier="high:external_agent",
            quality_warning="",
            embedding=emb,
        )
        if cfg.auto_export_obsidian:
            try:
                run_export_obsidian_vault(cfg, db, export_plain=False)
            except Exception:
                pass
        _seal_vault_if_needed(cfg, tool_name="manage_memory")
        return {"ok": True, "memory_id": mem_id, "topic": final_topic, "quality_tier": "high:external_agent"}
    if act == "update":
        if not memory_id:
            return {"ok": False, "error": "memory_id is required"}
        fact_str = content.strip() if (content is not None and content.strip()) else None
        emb = embedder.embed_passages([fact_str])[0] if fact_str else None
        res = db.update_memory(
            int(memory_id),
            topic=eff_topic or None,
            fact=fact_str,
            embedding=emb,
            actor="external_agent",
        )
        if res.get("ok") and cfg.auto_export_obsidian:
            try:
                run_export_obsidian_vault(cfg, db, export_plain=False)
            except Exception:
                pass
        _seal_vault_if_needed(cfg, tool_name="manage_memory")
        return res
    if act == "delete":
        if not memory_id:
            return {"ok": False, "error": "memory_id is required"}
        deleted = db.delete_memory(int(memory_id), actor="external_agent")
        if not deleted:
            return {"ok": False, "error": f"Memory {memory_id} not found"}
        _seal_vault_if_needed(cfg, tool_name="manage_memory")
        return {"ok": True, "deleted": int(memory_id)}
    return {"ok": False, "error": f"Unknown action: {action}"}


@mcp.tool(annotations=_WRITE_APPEND)
def add_event(
    title: Annotated[str, Field(min_length=1, description="Event or deadline title")],
    event_date: Annotated[str, Field(min_length=1, description="Event date YYYY-MM-DD")],
    event_time: Annotated[str, Field(description="Optional time HH:MM")] = "",
    category: Annotated[str, Field(description="Category (e.g. meeting, deadline, medical, payment)")] = "meeting",
    location: Annotated[str, Field(description="Optional location")] = "",
    person_or_org: Annotated[str, Field(description="Optional counterparty/person/organization")] = "",
    notes: Annotated[str, Field(description="Optional notes")] = "",
    doc_id: Annotated[str, Field(description="Optional linked 64-char document ID")] = "",
    reminder_days: Annotated[int, Field(description="Days before event to remind", ge=0)] = 3,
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
    _seal_vault_if_needed(cfg, tool_name="add_event")
    log_event(cfg.logs_dir, "mcp", "add_event", {"event_id": ev["id"], "event_date": event_date, "category": category})
    return {"ok": True, "event": ev}


@mcp.tool(annotations=_WRITE_DESTRUCTIVE)
def manage_events(
    action: Annotated[Literal["list", "add", "update", "set_status", "delete"], Field(description="Event operation")] = "list",
    event_id: Annotated[int | None, Field(description="Target event ID (required for update/set_status/delete)", ge=1)] = None,
    title: Annotated[str | None, Field(description="Event title")] = None,
    event_date: Annotated[str | None, Field(description="Event date YYYY-MM-DD")] = None,
    event_time: Annotated[str | None, Field(description="Optional time HH:MM")] = None,
    category: Annotated[str | None, Field(description="Event category (e.g. meeting, deadline, medical)")] = None,
    location: Annotated[str | None, Field(description="Optional location")] = None,
    person_or_org: Annotated[str | None, Field(description="Optional person or organization")] = None,
    notes: Annotated[str | None, Field(description="Optional notes")] = None,
    doc_id: Annotated[str | None, Field(description="Optional linked document ID")] = None,
    status: Annotated[Literal["planned", "done", "cancelled"] | None, Field(description="Event status filter or update value")] = None,
    reminder_days: Annotated[int | None, Field(description="Days before event to remind", ge=0)] = None,
    include_past: Annotated[bool | None, Field(description="Include past events when action='list' (defaults to True if doc_id or done/cancelled status filter is provided)")] = None,
    limit: Annotated[int, Field(description="Max events returned when action='list'", ge=1, le=500)] = 50,
) -> dict[str, Any]:
    """List, create, update, change status, or delete calendar events and deadlines."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    act = (action or "list").strip().lower()
    if act == "list":
        items = db.list_events(
            status=status,
            category=category,
            doc_id=doc_id,
            include_past=bool(include_past) if include_past is not None else bool(doc_id or (status in {"done", "cancelled"})),
            limit=limit,
        )
        _attach_detail_evidence(cfg, db, items, quote_fields=("notes", "title"), detail="compact")
        return {"ok": True, "events": items, "count": len(items)}
    if act == "add":
        if not (title and title.strip()) or not (event_date and event_date.strip()):
            return {"ok": False, "error": "title and event_date are required"}
        ev = db.add_event(
            title=title,
            event_date=event_date,
            event_time=event_time or "",
            category=category or "meeting",
            location=location or "",
            person_or_org=person_or_org or "",
            notes=notes or "",
            doc_id=doc_id or "",
            reminder_days=3 if reminder_days is None else reminder_days,
            created_by="external_agent",
        )
        _seal_vault_if_needed(cfg, tool_name="manage_events")
        return {"ok": True, "event": ev}
    if act == "update":
        if not event_id:
            return {"ok": False, "error": "event_id is required"}
        res = db.update_event(
            int(event_id),
            title=title,
            event_date=event_date,
            event_time=event_time,
            category=category,
            location=location,
            person_or_org=person_or_org,
            notes=notes,
            doc_id=doc_id,
            status=status,
            reminder_days=reminder_days,
            actor="external_agent",
        )
        _seal_vault_if_needed(cfg, tool_name="manage_events")
        return res
    if act == "set_status":
        if not event_id or not status:
            return {"ok": False, "error": "event_id and status are required"}
        res = db.update_event(int(event_id), status=status, notes=notes, actor="external_agent")
        _seal_vault_if_needed(cfg, tool_name="manage_events")
        return res
    if act == "delete":
        if not event_id:
            return {"ok": False, "error": "event_id is required"}
        res = db.delete_event(int(event_id), actor="external_agent")
        _seal_vault_if_needed(cfg, tool_name="manage_events")
        return res
    return {"ok": False, "error": f"Unknown action: {action}"}


@mcp.tool(annotations=_READ_ONLY)
def get_daily_brief(
    days_ahead: Annotated[int, Field(description="Lookahead horizon in days for upcoming events", ge=0, le=365)] = 14,
    detail: Annotated[Literal["compact", "full"], Field(description="Response verbosity")] = "compact",
) -> dict[str, Any]:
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
        brief["needs_review_docs"] = [_compact_doc_row(d, "compact") for d in brief.get("needs_review_docs", [])[:8]]
        brief["needs_vlm_pages"] = [
            {
                "doc_id": p["doc_id"],
                "filename": p["filename"],
                "topic": p["topic"],
                "page_num": p["page_num"],
                "char_count": int(p.get("char_count") or 0),
            }
            for p in brief.get("needs_vlm_pages", [])[:8]
        ]
        brief["recent_memories"] = brief.get("recent_memories", [])[:8]
        _attach_detail_evidence(cfg, db, brief["upcoming_events"], quote_fields=("notes", "title"), detail="compact", doc_refs=doc_refs)
        _attach_detail_evidence(cfg, db, brief["recent_memories"], quote_fields=("fact",), detail="compact", doc_refs=doc_refs)
        if doc_refs:
            brief["doc_refs"] = doc_refs
    else:
        _attach_detail_evidence(cfg, db, brief.get("upcoming_events", []), quote_fields=("notes", "title"), detail="full")
        _attach_detail_evidence(cfg, db, brief.get("recent_memories", []), quote_fields=("fact",), detail="full")
    return brief


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def export_obsidian_vault(
    export_plain: Annotated[bool, Field(description="Only set True when user explicitly requests plain unencrypted .md export")] = False,
) -> dict[str, Any]:
    """Export Obsidian Knowledge Graph (encrypted vault_bundle.enc by default; plain .md only when export_plain=True)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    res = run_export_obsidian_vault(cfg, db, export_plain=export_plain)
    if res.get("ok"):
        _notify_ui_change(cfg, "export_obsidian_vault")
    return res


@mcp.tool(annotations=_WRITE_DESTRUCTIVE)
def manage_todos(
    action: Annotated[Literal["list", "add", "toggle", "update", "delete"], Field(description="Todo operation")] = "list",
    todo_id: Annotated[int, Field(description="Target todo ID (required for toggle/update/delete)", ge=0)] = 0,
    title: Annotated[str, Field(description="Todo title (required for add)")] = "",
    done: Annotated[bool | None, Field(description="Filter or explicitly set completion state")] = None,
    priority: Annotated[Literal["low", "normal", "high"] | None, Field(description="Priority (None preserves existing on update)")] = None,
    due_date: Annotated[str, Field(description="Optional due date YYYY-MM-DD")] = "",
    topic: Annotated[str | None, Field(description="Category/topic (None preserves existing on update)")] = None,
    notes: Annotated[str, Field(description="Optional notes")] = "",
    doc_id: Annotated[str, Field(description="Optional linked 64-char document ID")] = "",
    notebook_id: Annotated[int, Field(description="Optional linked notebook ID", ge=0)] = 0,
    query: Annotated[str, Field(description="Optional substring filter when action='list'")] = "",
    limit: Annotated[int, Field(description="Max todos returned when action='list'", ge=1, le=500)] = 50,
    detail: Annotated[Literal["compact", "full"], Field(description="Response verbosity")] = "compact",
) -> dict[str, Any]:
    """Manage To-Do checklists (action: list|add|toggle|update|delete) with optional filters and document links."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    act = (action or "list").strip().lower()
    clean_topic = topic.strip() if (topic is not None and topic.strip()) else None
    if act == "list":
        items = db.list_todos(
            done=done,
            topic=clean_topic,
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
            priority=priority or "normal",
            due_date=due_date,
            topic=clean_topic or "Задачи",
            notes=notes,
            doc_id=doc_id,
            notebook_id=notebook_id,
            created_by="external_agent",
        )
        _seal_vault_if_needed(cfg, tool_name="manage_todos")
        return {"ok": True, "todo": item}
    if act in {"toggle", "update"}:
        if not todo_id:
            return {"ok": False, "error": "todo_id is required"}
        next_done = done
        if act == "toggle" and next_done is None:
            found = db.get_todo(int(todo_id))
            if not found:
                return {"ok": False, "error": f"Задача {todo_id} не найдена"}
            next_done = not bool(found["done"])
        res = db.update_todo(
            int(todo_id),
            title=title or None,
            done=next_done,
            priority=priority if (priority is not None and priority in {"low", "normal", "high"}) else None,
            due_date=due_date if due_date != "" else None,
            topic=clean_topic,
            notes=notes if notes != "" else None,
            doc_id=doc_id if doc_id != "" else None,
            actor="external_agent",
        )
        _seal_vault_if_needed(cfg, tool_name="manage_todos")
        return res
    if act == "delete":
        if not todo_id:
            return {"ok": False, "error": "todo_id is required"}
        res = db.delete_todo(int(todo_id), actor="external_agent")
        _seal_vault_if_needed(cfg, tool_name="manage_todos")
        return res
    return {"ok": False, "error": f"Unknown action: {action}"}


@mcp.tool(annotations=_WRITE_DESTRUCTIVE)
def manage_notebooks(
    action: Annotated[Literal["list", "get", "save", "delete"], Field(description="Notebook operation")] = "list",
    notebook_id: Annotated[int, Field(description="Target notebook ID (0 creates a new notebook on save)", ge=0)] = 0,
    title: Annotated[str, Field(description="Notebook title")] = "",
    content: Annotated[str, Field(description="Markdown content to write or append")] = "",
    append: Annotated[bool, Field(description="Append content to existing notebook instead of replacing")] = False,
    topic: Annotated[str | None, Field(description="Topic/category (None preserves existing on update)")] = None,
    doc_id: Annotated[str, Field(description="Optional linked 64-char document ID")] = "",
    pinned: Annotated[bool | None, Field(description="Pin notebook at top of list")] = None,
    query: Annotated[str, Field(description="Optional search substring when action='list'")] = "",
    limit: Annotated[int, Field(description="Max notebooks returned when action='list'", ge=1, le=500)] = 50,
    detail: Annotated[Literal["compact", "full"], Field(description="Response verbosity")] = "compact",
) -> dict[str, Any]:
    """Manage Markdown notebooks (action: list|get|save|delete, supports append=True and document links)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    act = (action or "list").strip().lower()
    clean_topic = topic.strip() if (topic is not None and topic.strip()) else None
    if act == "list":
        items = db.list_notebooks(
            topic=clean_topic,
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
        save_topic = (clean_topic or "") if notebook_id else (clean_topic or "Заметки")
        res = db.save_notebook(
            notebook_id=int(notebook_id) if notebook_id else None,
            title=title,
            topic=save_topic,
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
        _seal_vault_if_needed(cfg, tool_name="manage_notebooks")
        return res
    if act == "delete":
        if not notebook_id:
            return {"ok": False, "error": "notebook_id is required"}
        res = db.delete_notebook(int(notebook_id), actor="external_agent")
        _seal_vault_if_needed(cfg, tool_name="manage_notebooks")
        return res
    return {"ok": False, "error": f"Unknown action: {action}"}


@mcp.tool(annotations=_READ_ONLY)
def list_quarantine() -> dict[str, Any]:
    """List quarantined files and their error/metadata JSON sidecars safely inside data/quarantine/."""
    try:
        cfg, _, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)

    q_dir = cfg.quarantine_dir.resolve()
    q_dir.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    for p in sorted(q_dir.iterdir()):
        if p.name.startswith(".") or p.is_symlink():
            continue
        try:
            p_res = p.resolve()
        except OSError:
            continue
        if not p_res.is_relative_to(q_dir) or not p.is_file():
            continue
        if p.name.endswith(".error.txt") or p.name.endswith(".meta.json"):
            continue
        # Skip <filename>.json metadata sidecar when its paired quarantined file exists
        if p.suffix.lower() == ".json" and (q_dir / p.stem).is_file():
            continue

        err_text = ""
        err_file = q_dir / f"{p.name}.error.txt"
        if err_file.is_file() and not err_file.is_symlink():
            try:
                if err_file.resolve().is_relative_to(q_dir):
                    err_text = err_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                pass

        metadata: dict[str, Any] | None = None
        for meta_cand in (q_dir / f"{p.name}.meta.json", q_dir / f"{p.name}.json"):
            if meta_cand.is_file() and not meta_cand.is_symlink():
                try:
                    if meta_cand.resolve().is_relative_to(q_dir):
                        parsed_meta = json.loads(meta_cand.read_text(encoding="utf-8", errors="replace"))
                        if isinstance(parsed_meta, dict):
                            metadata = parsed_meta
                            break
                except Exception:
                    pass

        st = p.stat()
        entry: dict[str, Any] = {
            "filename": p.name,
            "size_bytes": int(st.st_size),
            "modified_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            "error": err_text,
        }
        if metadata is not None:
            entry["metadata"] = metadata
        items.append(entry)

    return {
        "ok": True,
        "quarantine_dir": str(q_dir),
        "count": len(items),
        "items": items,
    }


@mcp.tool(annotations=_READ_ONLY)
def compare_documents(
    old_doc_id: Annotated[str, Field(description="Baseline 64-char document ID")],
    new_doc_id: Annotated[str, Field(description="Updated/target 64-char document ID")],
    max_diff_chars: Annotated[int, Field(description="Max characters for the unified diff output", ge=200, le=30000)] = 6000,
) -> dict[str, Any]:
    """Compare two documents with a bounded unified text diff plus doc_date, money tag, and table count diffs."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)

    old_p = db.get_document_passport(old_doc_id)
    if not old_p:
        return {"ok": False, "error": f"Document {old_doc_id} not found", "missing_doc_id": old_doc_id}
    new_p = db.get_document_passport(new_doc_id)
    if not new_p:
        return {"ok": False, "error": f"Document {new_doc_id} not found", "missing_doc_id": new_doc_id}

    texts = db.get_bulk_pages_text([old_doc_id, new_doc_id])
    old_lines = texts.get(old_doc_id, "").splitlines()
    new_lines = texts.get(new_doc_id, "").splitlines()
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=str(old_p.get("filename") or old_doc_id),
            tofile=str(new_p.get("filename") or new_doc_id),
            lineterm="",
        )
    )
    full_diff = "\n".join(diff_lines)
    budget = max(200, int(max_diff_chars))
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
        "old_doc_id": old_doc_id,
        "new_doc_id": new_doc_id,
        "old_filename": old_p["filename"],
        "new_filename": new_p["filename"],
        "doc_date_diff": {"old": old_date, "new": new_date, "changed": old_date != new_date},
        "table_count_diff": {"old": old_tc, "new": new_tc, "delta": new_tc - old_tc},
        "money_tags_diff": {
            "added": [v for k, v in new_money.items() if k not in old_money],
            "removed": [v for k, v in old_money.items() if k not in new_money],
            "unchanged": [v for k, v in new_money.items() if k in old_money],
        },
        "diff_truncated": diff_truncated,
        "total_diff_chars": len(full_diff),
        "diff": full_diff[:budget],
        "ev_old": build_compact_evidence(doc_id=old_doc_id, page_num=1, quote=str(old_p.get("summary") or old_p["filename"])),
        "ev_new": build_compact_evidence(doc_id=new_doc_id, page_num=1, quote=str(new_p.get("summary") or new_p["filename"])),
    }


@mcp.tool(annotations=_READ_ONLY)
def open_web_ui(
    doc_id: Annotated[str | None, Field(description="Optional 64-char document ID to focus in Web UI")] = None,
    page_num: Annotated[int, Field(description="1-based page number to open when doc_id is provided", ge=0)] = 1,
) -> dict[str, Any]:
    """Start DocVault server if needed and open the local Web UI (optionally focused on doc_id and page_num)."""
    try:
        in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        cfg = _CFG or (HarnessConfig.load() if in_pytest else HarnessConfig.load_cached())
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    cfg.ensure_directories()
    clean_doc = str(doc_id or "").strip()
    clean_page = int(page_num or 0)
    res = open_docvault_ui(
        cfg,
        doc_id=clean_doc,
        page_num=clean_page,
        force=True,
        respect_cooldown=False,
        start_server=True,
    )
    log_event(
        cfg.logs_dir,
        "mcp",
        "open_web_ui",
        {"doc_id": clean_doc[:12], "page_num": clean_page, "opened": bool(res.get("opened"))},
    )
    return res


@mcp.tool(annotations=_READ_ONLY)
def get_upgrade_plan() -> dict[str, Any]:
    """Inspect pending non-destructive archive upgrades, update status, and restart requirement."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    from .updater import get_cached_update_status, get_pending_restart
    from .upgrade_engine import compute_upgrade_plan

    plan = compute_upgrade_plan(cfg, db, include_doc_samples=True, check_parsed_files=True)
    return {
        **plan,
        "update_status": get_cached_update_status(cfg),
        "restart_required": bool(get_pending_restart(cfg)),
    }


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def run_archive_upgrade(
    scope: Annotated[
        Literal["missing_only", "all"],
        Field(description="Upgrade only docs missing current pipeline outputs ('missing_only') or rebuild all eligible docs ('all')"),
    ] = "missing_only",
    include_reparse: Annotated[bool, Field(description="Reparse docs whose parser pipeline version is outdated (preserves user/VLM edits)")] = True,
    include_embeddings: Annotated[bool, Field(description="Compute missing or outdated vector embeddings")] = True,
    include_chunks: Annotated[bool, Field(description="Rebuild missing or outdated retrieval chunks")] = True,
    include_tags_relations: Annotated[bool, Field(description="Recompute rule-based tags and relations (preserves verified/rejected items)")] = True,
    include_quarantine: Annotated[bool, Field(description="Also retry quarantined files")] = False,
    doc_ids: Annotated[list[str] | None, Field(description="Optional list of 64-char document IDs to restrict the upgrade")] = None,
) -> dict[str, Any]:
    """Run a non-destructive archive upgrade preserving user/AI metadata, locks, verified tags/relations, and VLM/user pages."""
    try:
        cfg_rt, db_rt, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    from .upgrade_engine import run_archive_upgrade as _run_archive_upgrade

    cfg, db, parser, embedder = get_shared_pipeline(cfg_rt)
    _ = db_rt
    if LocalEmbedder is not _ORIG_LOCAL_EMBEDDER:
        embedder = _create_embedder(cfg)
    elif _EMBEDDER is not None:
        embedder = _EMBEDDER
    res = _run_archive_upgrade(
        cfg,
        db,
        parser,
        embedder,
        scope=scope,
        include_reparse=bool(include_reparse),
        include_embeddings=bool(include_embeddings),
        include_chunks=bool(include_chunks),
        include_tags_relations=bool(include_tags_relations),
        include_quarantine=bool(include_quarantine),
        doc_ids=doc_ids,
        actor="external_agent",
    )
    _seal_vault_if_needed(cfg, tool_name="run_archive_upgrade")
    log_event(
        cfg.logs_dir,
        "mcp",
        "run_archive_upgrade",
        {
            "ok": bool(res.get("ok", True)),
            "scope": scope,
            "doc_ids_count": len(doc_ids) if doc_ids else 0,
            "errors_count": len(res["errors"]) if isinstance(res.get("errors"), list) else 0,
        },
    )
    return res


@mcp.tool(annotations=_READ_ONLY)
def read_section(
    doc_id: Annotated[str, Field(description="64-char document ID")],
    section_id: Annotated[str, Field(description="Section ID from plan_read or passport sections")],
    max_chars: Annotated[int, Field(description="Max characters across section chunks", ge=200, le=50000)] = 8000,
) -> dict[str, Any]:
    """Read ordered chunks belonging to a document section with untrusted-content notice and bbox citations."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    passport = db.get_document_passport(doc_id)
    if not passport:
        return {"ok": False, "error": f"Document {doc_id} not found"}
    sections = db.get_document_sections(doc_id)
    sec_meta = next((s for s in sections if str(s.get("section_id") or s.get("id") or "") == section_id), None)
    chunks = db.get_chunks_by_section(doc_id, section_id)
    if not chunks and sec_meta is None:
        return {"ok": False, "error": f"Section {section_id} not found in document {doc_id}"}

    limit = max(200, int(max_chars))
    used = 0
    truncated = False
    out_chunks: list[dict[str, Any]] = []
    parts: list[str] = []
    for c in chunks:
        txt = str(c.get("text") or "")
        rem = limit - used
        if rem <= 0:
            truncated = True
            break
        if len(txt) > rem:
            if out_chunks:
                truncated = True
                break
            txt = txt[:rem]
            truncated = True
        pg = int(c.get("page_num") or 1)
        bbox = c.get("bbox") or []
        ev = build_compact_evidence(doc_id=doc_id, page_num=pg, quote=txt[:140], bbox=bbox or None)
        out_chunks.append(
            {
                "page_num": pg,
                "chunk_idx": int(c.get("chunk_idx") or 0),
                "header": str(c.get("header") or ""),
                "section_path": str(c.get("section_path") or ""),
                "text": txt,
                "bbox": bbox,
                "ev": ev,
            }
        )
        parts.append(txt)
        used += len(txt)
        if truncated:
            break

    risk = str(passport.get("prompt_injection_risk") or "")
    first_pg = int(out_chunks[0]["page_num"]) if out_chunks else int((sec_meta or {}).get("page_start") or (sec_meta or {}).get("start_page") or 1)
    first_bbox = out_chunks[0]["bbox"] if out_chunks else None
    assembled = "\n\n".join(parts)
    log_stage(cfg.logs_dir, "mcp", "read_section", "ok", doc_id=doc_id, details={"chunks": len(out_chunks), "truncated": truncated})
    return {
        "ok": True,
        "doc_id": doc_id,
        "section_id": section_id,
        "section": sec_meta,
        "chunks": out_chunks,
        "text": assembled,
        "truncated": truncated,
        "untrusted_content": True,
        "prompt_injection_risk": risk,
        "security_notice": untrusted_envelope_notice(risk),
        "ev": build_compact_evidence(doc_id=doc_id, page_num=first_pg, quote=assembled[:140], bbox=first_bbox or None),
    }


@mcp.tool(annotations=_READ_ONLY)
def context_pack(
    query: Annotated[str, Field(min_length=1, description="Query to assemble budget-packed context for")],
    budget_tokens: Annotated[int, Field(description="Approximate token budget for packed context", ge=100, le=32000)] = 3000,
    topic: Annotated[str | None, Field(description="Optional folder/topic filter")] = None,
    metadata_filter: Annotated[dict[str, Any] | None, Field(description="Optional safe structured metadata filter")] = None,
    limit: Annotated[int, Field(description="Max candidate hits before packing", ge=1, le=100)] = 20,
) -> dict[str, Any]:
    """Run hybrid search and pack deduplicated chunks/tables into a strict token budget with trace and citations."""
    try:
        cfg, db, embedder = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    try:
        parsed_filter = parse_metadata_filter(metadata_filter) if metadata_filter is not None else None
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    resolved_topic = _resolve_topic_arg(cfg, topic)
    q_vec = embedder.embed_query(query)
    reranker = _get_reranker(cfg)
    trace = SearchTrace()
    try:
        hits = db.search_hybrid(
            query=query,
            query_embedding=q_vec,
            topic=resolved_topic,
            limit=limit,
            reranker=reranker,
            candidate_pool=cfg.reranker_candidate_pool,
            metadata_filter=parsed_filter,
            trace=trace,
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    packed = pack_context_budget(db, hits, budget_tokens=budget_tokens)
    risks = [str(h.get("prompt_injection_risk") or "").lower() for h in hits]
    max_risk = "high" if "high" in risks else "medium" if "medium" in risks else "low" if "low" in risks else ""
    trace_dict = trace.to_dict()
    log_stage(
        cfg.logs_dir,
        "mcp",
        "context_pack",
        "ok",
        details={"hits": len(hits), "budget_tokens": int(budget_tokens), "used_tokens": int(packed.get("used_tokens") or 0)},
    )
    return {
        "ok": True,
        "query": query,
        **packed,
        "untrusted_content": True,
        "prompt_injection_risk": max_risk,
        "security_notice": untrusted_envelope_notice(max_risk),
        "trace": trace_dict,
    }


@mcp.tool(annotations=_READ_ONLY)
def plan_read(
    doc_id: Annotated[str, Field(description="64-char document ID")],
    question: Annotated[str, Field(min_length=1, description="Question guiding which sections/windows to read first")],
    max_chunk_tokens: Annotated[int, Field(description="Max approximate tokens per reading window", ge=100, le=16000)] = 2000,
) -> dict[str, Any]:
    """Generate a section-aligned reading plan ranked by relevance to a question."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    if not db.document_exists(doc_id):
        return {"ok": False, "error": f"Document {doc_id} not found"}
    sections = db.get_document_sections(doc_id)
    chunks = db.get_document_chunks(doc_id)
    plan = plan_document_read(doc_id, sections, chunks, question, max_chunk_tokens=max_chunk_tokens)
    log_stage(cfg.logs_dir, "mcp", "plan_read", "ok", doc_id=doc_id, details={"sections": len(sections), "chunks": len(chunks)})
    return {"ok": True, **plan}


@mcp.tool(annotations=_READ_ONLY)
def read_chunk(
    doc_id: Annotated[str, Field(description="64-char document ID")],
    chunk_idx: Annotated[int, Field(description="Chunk index (within page if page_num given, or global ordered index)", ge=0)],
    page_num: Annotated[int | None, Field(description="Optional 1-based page number to scope chunk_idx", ge=1)] = None,
) -> dict[str, Any]:
    """Read a specific chunk (with parent context, bbox citation, and untrusted-content notice)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    passport = db.get_document_passport(doc_id)
    if not passport:
        return {"ok": False, "error": f"Document {doc_id} not found"}
    chunks = db.get_document_chunks(doc_id)
    target: dict[str, Any] | None = None
    if page_num is not None:
        target = next(
            (c for c in chunks if int(c.get("page_num") or 0) == int(page_num) and int(c.get("chunk_idx") or 0) == int(chunk_idx)),
            None,
        )
    else:
        if 0 <= int(chunk_idx) < len(chunks):
            target = chunks[int(chunk_idx)]
        else:
            target = next((c for c in chunks if int(c.get("chunk_idx") or -1) == int(chunk_idx)), None)
    if target is None:
        return {"ok": False, "error": f"Chunk {chunk_idx} not found in document {doc_id}"}

    pg = int(target.get("page_num") or 1)
    bbox = target.get("bbox") or []
    txt = str(target.get("text") or "")
    risk = str(passport.get("prompt_injection_risk") or "")
    return {
        "ok": True,
        "doc_id": doc_id,
        "page_num": pg,
        "chunk_idx": int(target.get("chunk_idx") or 0),
        "header": str(target.get("header") or ""),
        "section_id": str(target.get("section_id") or ""),
        "section_path": str(target.get("section_path") or ""),
        "text": txt,
        "parent_text": str(target.get("parent_text") or ""),
        "bbox": bbox,
        "untrusted_content": True,
        "prompt_injection_risk": risk,
        "security_notice": untrusted_envelope_notice(risk),
        "ev": build_compact_evidence(doc_id=doc_id, page_num=pg, quote=txt[:140], bbox=bbox or None),
    }


@mcp.tool(annotations=_WRITE_DESTRUCTIVE)
def manage_trash(
    action: Annotated[Literal["list", "restore", "soft_delete", "purge"], Field(description="Trash action")],
    doc_ids: Annotated[list[str] | None, Field(description="Document IDs for restore or soft_delete")] = None,
    retention_days: Annotated[int, Field(description="Retention window for purge", ge=0, le=3650)] = 30,
    delete_archive_files: Annotated[bool, Field(description="Remove data/archive/ files during purge")] = True,
    delete_original_files: Annotated[bool, Field(description="Remove data/originals/ files during purge")] = False,
) -> dict[str, Any]:
    """List, restore, soft-delete, or purge expired documents in DocVault Trash."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    act = str(action or "list").strip().lower()
    clean_ids = list(dict.fromkeys(str(d).strip() for d in (doc_ids or []) if str(d).strip()))
    if act == "list":
        items = db.list_trashed_documents(limit=200)
        return {"ok": True, "count": len(items), "items": items}
    if act == "soft_delete":
        if not clean_ids:
            return {"ok": False, "error": "doc_ids is required for soft_delete"}
        res = db.soft_delete_documents(clean_ids, actor="external_agent")
        _seal_vault_if_needed(cfg, tool_name="manage_trash")
        log_stage(cfg.logs_dir, "mcp", "manage_trash", "ok", details={"action": act, "count": len(clean_ids)})
        return {"ok": True, "action": act, **res}
    if act == "restore":
        if not clean_ids:
            return {"ok": False, "error": "doc_ids is required for restore"}
        res = db.restore_documents(clean_ids, actor="external_agent")
        _seal_vault_if_needed(cfg, tool_name="manage_trash")
        log_stage(cfg.logs_dir, "mcp", "manage_trash", "ok", details={"action": act, "count": len(clean_ids)})
        return {"ok": True, "action": act, **res}
    if act == "purge":
        res = db.purge_expired_trash(
            retention_days=int(retention_days),
            cfg=cfg,
            delete_archive_files=bool(delete_archive_files),
            delete_original_files=bool(delete_original_files),
        )
        _seal_vault_if_needed(cfg, tool_name="manage_trash")
        log_stage(cfg.logs_dir, "mcp", "manage_trash", "ok", details={"action": act, "retention_days": int(retention_days)})
        return {"ok": True, "action": act, **res}
    return {"ok": False, "error": f"Unknown action: {action}"}


def _ingest_scan_output(
    file_path: Path,
    cfg: HarnessConfig,
    db: HarnessDB,
    parser: Any,
    embedder: Any,
    *,
    parent_doc_id: str = "",
    forced_topic: str | None = None,
) -> dict[str, Any]:
    try:
        return run_ingest_file(
            file_path,
            cfg,
            db,
            parser,
            embedder,
            move_from_inbox=False,
            parent_doc_id=parent_doc_id,
            forced_topic=forced_topic,
            channel="scan_op",
        )
    except TypeError as exc:
        if "channel" not in str(exc):
            raise
        return run_ingest_file(
            file_path,
            cfg,
            db,
            parser,
            embedder,
            move_from_inbox=False,
            parent_doc_id=parent_doc_id,
            forced_topic=forced_topic,
        )


def _clear_doc_page_screenshots(cfg: HarnessConfig, db: HarnessDB, doc_id: str) -> None:
    for suffix in (".png", ".png.enc"):
        for f in cfg.parsed_dir.glob(f"{doc_id}_p*{suffix}"):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
    with db._connect() as conn:
        conn.execute("UPDATE pages SET screenshot_path = '' WHERE doc_id = ?", (doc_id,))
        conn.commit()


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def scan_pdf_operation(
    action: Annotated[Literal["rotate", "split", "merge", "make_searchable"], Field(description="Archive PDF scan operation")],
    doc_id: Annotated[str, Field(description="Target 64-char document ID (rotate, split, make_searchable)")] = "",
    doc_ids: Annotated[list[str] | None, Field(description="Ordered 64-char document IDs (merge)")] = None,
    rotations: Annotated[dict[str, int] | None, Field(description="Map of 1-based page number -> rotation degrees (90/180/270)")] = None,
    ranges: Annotated[list[list[int]] | None, Field(description="1-based inclusive [start, end] page ranges for split")] = None,
    auto_blank_split: Annotated[bool, Field(description="Split on blank separator pages")] = False,
    duplex_interleave: Annotated[bool, Field(description="Interleave front/back PDFs when merging 2 scans")] = False,
    reverse_back: Annotated[bool, Field(description="Reverse back-side scan order during duplex interleave")] = False,
) -> dict[str, Any]:
    """Perform rotate/split/merge/make_searchable strictly on data/archive/ PDFs (NEVER touches data/originals/)."""
    try:
        cfg_rt, db_rt, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    _ = db_rt
    act = str(action or "").strip().lower()

    if act == "rotate":
        passport = db_rt.get_document_passport(doc_id)
        if not passport:
            return {"ok": False, "error": f"Document {doc_id} not found"}
        arch_abs = _safe_contained_path(passport.get("archive_path"), cfg_rt, cfg_rt.archive_dir)
        if arch_abs is None or not arch_abs.is_file() or arch_abs.suffix.lower() != ".pdf":
            return {"ok": False, "error": "Archive PDF file not found"}
        int_rots: dict[int, int] = {}
        for k, v in (rotations or {}).items():
            try:
                int_rots[int(k)] = int(v)
            except (TypeError, ValueError):
                return {"ok": False, "error": f"Invalid rotation entry: {k}={v}"}
        with mark_archive_write(arch_abs):
            res = rotate_pdf_pages(arch_abs, int_rots, out_path=arch_abs)
        _clear_doc_page_screenshots(cfg_rt, db_rt, doc_id)
        _seal_vault_if_needed(cfg_rt, tool_name="scan_pdf_operation")
        log_stage(cfg_rt.logs_dir, "mcp", "scan_ops", "ok", doc_id=doc_id, ext=".pdf", details={"action": act})
        return {"ok": True, "action": act, "doc_id": doc_id, **res}

    if act == "make_searchable":
        passport = db_rt.get_document_passport(doc_id)
        if not passport:
            return {"ok": False, "error": f"Document {doc_id} not found"}
        arch_abs = _safe_contained_path(passport.get("archive_path"), cfg_rt, cfg_rt.archive_dir)
        if arch_abs is None or not arch_abs.is_file() or arch_abs.suffix.lower() != ".pdf":
            return {"ok": False, "error": "Archive PDF file not found"}
        page_count = max(1, int(passport.get("page_count") or 1))
        pages_data = db_rt.read_pages(doc_id, 1, page_count)
        with mark_archive_write(arch_abs):
            res = write_searchable_pdf(arch_abs, pages_data, arch_abs)
        with db_rt._connect() as conn:
            conn.execute("UPDATE documents SET searchable_pdf_applied = 1 WHERE doc_id = ?", (doc_id,))
            conn.commit()
        _seal_vault_if_needed(cfg_rt, tool_name="scan_pdf_operation")
        log_stage(cfg_rt.logs_dir, "mcp", "scan_ops", "ok", doc_id=doc_id, ext=".pdf", details={"action": act})
        return {"ok": True, "action": act, "doc_id": doc_id, "searchable_pdf_applied": True, **res}

    if act == "split":
        passport = db_rt.get_document_passport(doc_id)
        if not passport:
            return {"ok": False, "error": f"Document {doc_id} not found"}
        arch_abs = _safe_contained_path(passport.get("archive_path"), cfg_rt, cfg_rt.archive_dir)
        if arch_abs is None or not arch_abs.is_file() or arch_abs.suffix.lower() != ".pdf":
            return {"ok": False, "error": "Archive PDF file not found"}
        tuple_ranges: list[tuple[int, int]] | None = None
        if ranges:
            try:
                tuple_ranges = [(int(r[0]), int(r[1])) for r in ranges if len(r) >= 2]
            except (TypeError, ValueError):
                return {"ok": False, "error": "Invalid split ranges"}
        cfg, db, parser, embedder = get_shared_pipeline(cfg_rt)
        ingested: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory(prefix="dv_split_") as td:
            parts = split_pdf_document(
                arch_abs,
                Path(td),
                ranges=tuple_ranges,
                auto_blank_split=bool(auto_blank_split),
            )
            for p_file in parts:
                ingested.append(
                    _ingest_scan_output(
                        p_file,
                        cfg,
                        db,
                        parser,
                        embedder,
                        parent_doc_id=doc_id,
                        forced_topic=str(passport.get("topic") or "") or None,
                    )
                )
        _seal_vault_if_needed(cfg, tool_name="scan_pdf_operation")
        log_stage(cfg.logs_dir, "mcp", "scan_ops", "ok", doc_id=doc_id, ext=".pdf", details={"action": act, "parts": len(ingested)})
        return {"ok": True, "action": act, "source_doc_id": doc_id, "parts_count": len(ingested), "results": ingested}

    if act == "merge":
        clean_ids = [str(d).strip() for d in (doc_ids or []) if str(d).strip()]
        if len(clean_ids) < 2:
            return {"ok": False, "error": "At least 2 doc_ids are required for merge"}
        src_paths: list[Path] = []
        first_topic: str | None = None
        for did in clean_ids:
            p = db_rt.get_document_passport(did)
            if not p:
                return {"ok": False, "error": f"Document {did} not found"}
            arch_abs = _safe_contained_path(p.get("archive_path"), cfg_rt, cfg_rt.archive_dir)
            if arch_abs is None or not arch_abs.is_file() or arch_abs.suffix.lower() != ".pdf":
                return {"ok": False, "error": f"Archive PDF not found for {did}"}
            src_paths.append(arch_abs)
            if first_topic is None:
                first_topic = str(p.get("topic") or "") or None
        cfg, db, parser, embedder = get_shared_pipeline(cfg_rt)
        with tempfile.TemporaryDirectory(prefix="dv_merge_") as td:
            merged_path = Path(td) / f"merged_{clean_ids[0][:8]}_{len(clean_ids)}docs.pdf"
            merge_info = merge_pdf_documents(
                src_paths,
                merged_path,
                duplex_interleave=bool(duplex_interleave),
                reverse_back=bool(reverse_back),
            )
            ing_res = _ingest_scan_output(merged_path, cfg, db, parser, embedder, forced_topic=first_topic)
        _seal_vault_if_needed(cfg, tool_name="scan_pdf_operation")
        log_stage(cfg.logs_dir, "mcp", "scan_ops", "ok", ext=".pdf", details={"action": act, "inputs": len(clean_ids)})
        return {"ok": True, "action": act, "merge": merge_info, "result": ing_res}

    return {"ok": False, "error": f"Unknown scan action: {action}"}


@mcp.tool(annotations=_READ_ONLY)
def get_intake_log(
    limit: Annotated[int, Field(description="Max intake log entries to return", ge=1, le=500)] = 50,
    status: Annotated[str, Field(description="Optional status filter (ingested, duplicate, skipped, error)")] = "",
    channel: Annotated[str, Field(description="Optional channel filter (inbox, upload, imap, mobile, watched, scan_op)")] = "",
) -> dict[str, Any]:
    """Read privacy-safe intake ledger events across inbox, upload, watched folders, IMAP, and mobile QR."""
    try:
        _, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    items = db.list_intake_log(limit=limit, status=status, channel=channel)
    return {"ok": True, "total": len(items), "items": items}


@mcp.tool(annotations=_WRITE_IDEMPOTENT)
def manage_dossiers(
    action: Annotated[Literal["list", "get", "compile", "save"], Field(description="Dossier action")],
    entity_key: Annotated[str, Field(description="Normalized entity/counterparty/case key")] = "",
    title: Annotated[str, Field(description="Dossier title (for compile/save)")] = "",
    content: Annotated[str, Field(description="Markdown dossier content (for save)")] = "",
    doc_ids: Annotated[list[str] | None, Field(description="Explicit doc_ids to include (optional)")] = None,
    topic: Annotated[str, Field(description="Notebook topic for saved dossier")] = "Досье",
) -> dict[str, Any]:
    """List, retrieve, compile deterministic context, or save entity dossiers backed by notebooks."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    act = str(action or "list").strip().lower()
    if act == "list":
        items = db.list_dossiers(limit=100)
        return {"ok": True, "count": len(items), "dossiers": items}
    if act == "get":
        if not entity_key.strip():
            return {"ok": False, "error": "entity_key is required"}
        dos = db.get_dossier(entity_key.strip())
        if not dos:
            return {"ok": False, "error": f"Dossier '{entity_key}' not found"}
        return {"ok": True, "dossier": dos}
    if act == "compile":
        if not entity_key.strip() and not doc_ids:
            return {"ok": False, "error": "entity_key or doc_ids is required"}
        compiled = compile_dossier_context(db, cfg, entity_key=entity_key.strip(), doc_ids=doc_ids, title=title)
        return {"ok": True, **compiled}
    if act == "save":
        if not entity_key.strip():
            return {"ok": False, "error": "entity_key is required"}
        compiled = compile_dossier_context(db, cfg, entity_key=entity_key.strip(), doc_ids=doc_ids, title=title)
        eff_title = title.strip() or str(compiled["title"])
        eff_content = content if content.strip() else str(compiled["markdown"])
        saved = db.upsert_dossier(
            entity_key=entity_key.strip(),
            title=eff_title,
            content=eff_content,
            topic=topic or "Досье",
            source_doc_ids=list(compiled["source_doc_ids"]),
            source_hash=str(compiled["source_hash"]),
            created_by="external_agent",
        )
        _seal_vault_if_needed(cfg, tool_name="manage_dossiers")
        return {"ok": True, "dossier": saved, "source_hash": compiled["source_hash"], "doc_count": compiled["doc_count"]}
    return {"ok": False, "error": f"Unknown action: {action}"}


@mcp.tool(annotations=_READ_ONLY)
def lint_archive(
    checks: Annotated[list[str] | None, Field(description="Optional subset of consistency checks to run")] = None,
    limit: Annotated[int, Field(description="Max findings per check", ge=1, le=500)] = 50,
) -> dict[str, Any]:
    """Run deterministic archive consistency checks (amounts, expired contracts, overdue invoices, orphans, stale memories/dossiers, prompt injection)."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return _vault_locked_error(exc)
    return run_lint_archive(db, cfg, checks=checks, limit=limit)


@mcp.resource("docvault://status", mime_type="application/json")
def resource_status() -> str:
    """Live DocVault archive status, stats, folders count, and localization settings as JSON."""
    try:
        cfg, db, _ = _get_runtime()
    except VaultKeyError as exc:
        return json.dumps(_vault_locked_error(exc), ensure_ascii=False, indent=2)
    return json.dumps(_collect_status_payload(cfg, db), ensure_ascii=False, indent=2)


@mcp.resource("docvault://folders", mime_type="application/json")
def resource_folders() -> str:
    """DocVault nested folder tree with localized display names and review counts as JSON."""
    return json.dumps(manage_folders(action="list"), ensure_ascii=False, indent=2)


@mcp.resource("docvault://intake-log", mime_type="application/json")
def resource_intake_log() -> str:
    """Recent privacy-safe intake ledger entries across all ingestion channels as JSON."""
    return json.dumps(get_intake_log(limit=50), ensure_ascii=False, indent=2)


@mcp.resource("docvault://doc/{doc_id}/passport", mime_type="application/json")
def resource_doc_passport(doc_id: str) -> str:
    """Document passport metadata, outline, tags, entities, and compact citation as JSON."""
    return json.dumps(get_document_passport(doc_id=doc_id, detail="standard"), ensure_ascii=False, indent=2)


@mcp.prompt()
def triage_inbox(limit: int = 20) -> str:
    """Step-by-step workflow to scan inboxes, triage unreviewed documents in batches, and save verified metadata."""
    return (
        f"Run DocVault inbox triage (batch size up to {max(1, int(limit))}):\n"
        "1. Call `get_harness_status()`, `scan_inboxes_now()`, and `manage_folders(action='list')`.\n"
        "2. Pull pending items via `get_review_queue(limit=" + str(max(1, int(limit))) + ", detail='compact')`.\n"
        "3. Fetch metadata batches via `batch_get_passports(doc_ids=[...], detail='compact')`.\n"
        "4. Inspect text/tables via `get_document_markdown()` and `get_document_tables()`; for any `needs_vlm_pages`, inspect visually via `get_page_image()` and transcribe via `update_page_markdown()`.\n"
        "5. Persist verified nested topics, summaries, doc_date, outlines, and tags via `batch_update_document_analysis()`, respecting `locked_fields`. Check `list_quarantine()` if any dropped file failed ingestion."
    )


@mcp.prompt()
def audit_graph(doc_id: str = "", include_proposed: bool = True) -> str:
    """Workflow to audit proposed knowledge-graph edges, verify extracted tags, and link superseded versions."""
    target = f"focused on doc_id `{doc_id}`" if doc_id.strip() else "across recently reviewed documents"
    return (
        f"Run DocVault knowledge-graph & tag audit {target}:\n"
        f"1. Inspect neighborhood via `get_graph_context(doc_id='{doc_id.strip() or '<doc_id>'}', depth=2, include_proposed={bool(include_proposed)})`.\n"
        "2. For similar/revision pairs, inspect diffs via `compare_documents(old_doc_id, new_doc_id)` and mark older versions via `mark_document_superseded()`.\n"
        "3. Verify/reject/reset or add explicit edges via `review_graph_relations()`.\n"
        "4. Audit extracted or proposed document tags via `review_document_tags()`.\n"
        "5. Ground every conclusion with `ev` citations (`doc_id`, `page`, `quote`, `/?doc=...&page=N`)."
    )


@mcp.prompt()
def vlm_ocr_queue(limit: int = 10) -> str:
    """Workflow to inspect flagged scan/chart pages visually and write clean Markdown transcriptions back."""
    return (
        f"Process up to {max(1, int(limit))} pages flagged with `needs_vlm_ocr`:\n"
        "1. Call `get_daily_brief(detail='compact')` and inspect `needs_vlm_pages` (or `needs_vlm_pages` in `batch_get_passports`).\n"
        "2. For each flagged `(doc_id, page_num)`, call `get_page_image(doc_id, page_num)` (pass `inline_image=True` for direct vision input or read the returned `image_path`).\n"
        "3. Transcribe all headings, prose, charts, stamps, and Markdown tables faithfully.\n"
        "4. Save the transcription via `update_page_markdown(doc_id, page_num, markdown_text, clear_vlm_flag=True)` so FTS5/vectors/entities/tables update cleanly."
    )


@mcp.prompt()
def lint_and_compile_dossiers(entity_key: str = "") -> str:
    """Workflow to lint the archive for inconsistencies and compile/save fresh entity dossiers."""
    target = f"focus on entity `{entity_key.strip()}`" if entity_key.strip() else "prioritize stale dossiers and high-priority entities"
    return (
        f"Run DocVault consistency lint & dossier refresh ({target}):\n"
        "1. Call `lint_archive(limit=50)` and review `contradicting_amounts`, `expired_active_contracts`, `overdue_invoices`, `orphan_documents`, `stale_memories`, `stale_dossiers`, and `prompt_injection_flagged`.\n"
        "2. Compile context via `manage_dossiers(action='compile', entity_key='<key>')`.\n"
        "3. Verify key dates, totals, and contradictions using `read_section()` / `context_pack()` with `ev` citations.\n"
        "4. Persist the verified dossier via `manage_dossiers(action='save', entity_key='<key>', title='...', content='...')`."
    )


_MCP_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _mcp_parse_host(raw: str) -> tuple[str, int | None] | None:
    val = (raw or "").strip().lower()
    if not val or any(c.isspace() for c in val) or "/" in val or "@" in val:
        return None
    if val.startswith("["):
        if val == "[::1]":
            return ("::1", None)
        if val.startswith("[::1]:"):
            p = val[6:]
            return ("::1", int(p)) if p.isdigit() and 1 <= int(p) <= 65535 else None
        return None
    if ":" in val:
        h, p = val.split(":", 1)
        return (h, int(p)) if h and p.isdigit() and 1 <= int(p) <= 65535 else None
    return (val, None)


def _mcp_parse_origin(raw: str) -> tuple[str, str, int | None] | None:
    val = (raw or "").strip()
    if not val or val == "null":
        return None
    try:
        parsed = urlsplit(val)
        scheme = (parsed.scheme or "").lower()
        if scheme not in {"http", "https"} or not parsed.hostname:
            return None
        return (scheme, parsed.hostname.lower(), parsed.port)
    except ValueError:
        return None


def _mcp_is_loopback_peer(scope: dict[str, Any]) -> bool:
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


async def _mcp_send_json_error(send: Any, status_code: int, detail: str) -> None:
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


class _McpHttpSecurityMiddleware:
    """ASGI loopback, Host, Origin, and Bearer-token guard for standalone Streamable HTTP MCP."""

    def __init__(self, app_inner: Any) -> None:
        self.app = app_inner

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        in_test_client = bool(
            (os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)
            and isinstance(client, (tuple, list))
            and len(client) >= 1
            and str(client[0]) == "testclient"
        )
        if not in_test_client and not _mcp_is_loopback_peer(scope):
            await _mcp_send_json_error(send, 403, "Forbidden: DocVault HTTP MCP accepts loopback connections only")
            return

        headers_raw = scope.get("headers") or ()
        raw_hosts = [v.decode("latin-1") for k, v in headers_raw if k.lower() == b"host"]
        if len(raw_hosts) != 1:
            await _mcp_send_json_error(send, 403, "Forbidden Host header")
            return
        host_pair = _mcp_parse_host(raw_hosts[0])
        allowed_hosts = set(_MCP_LOOPBACK_HOSTS)
        if in_test_client:
            allowed_hosts.add("testserver")
        if host_pair is None or host_pair[0] not in allowed_hosts:
            await _mcp_send_json_error(send, 403, f"Forbidden Host header: {raw_hosts[0]}")
            return

        headers_ci = {k.lower(): v.decode("latin-1") for k, v in headers_raw}
        req_scheme = str(scope.get("scheme") or "http").lower()
        expected_origin = (req_scheme, host_pair[0], host_pair[1])
        origin = headers_ci.get(b"origin")
        if origin:
            ori = _mcp_parse_origin(origin)
            if ori is None or ori != expected_origin:
                await _mcp_send_json_error(send, 403, f"CSRF protection: untrusted origin '{origin}'")
                return

        try:
            cfg_mcp = _CFG if _CFG is not None else HarnessConfig.load_cached()
        except Exception:
            await _mcp_send_json_error(send, 500, "Failed to load DocVault configuration")
            return
        if not cfg_mcp.mcp_http_enabled:
            await _mcp_send_json_error(send, 404, "HTTP MCP endpoint is disabled")
            return
        expected_tok = os.environ.get(cfg_mcp.mcp_http_token_env, "").strip()
        if cfg_mcp.mcp_http_require_token or expected_tok:
            auth_hdr = headers_ci.get(b"authorization", "").strip()
            provided = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
            if not expected_tok or not provided or not hmac.compare_digest(provided, expected_tok):
                await _mcp_send_json_error(send, 401, "Missing or invalid HTTP MCP bearer token")
                return

        await self.app(scope, receive, send)


def create_http_mcp_app(path: str = "/") -> Any:
    """Create a mountable FastMCP Streamable HTTP ASGI app sharing this server's tools, resources, and prompts."""
    return mcp.http_app(path=path)


def create_secured_http_mcp_app(path: str = "/mcp") -> Any:
    """Create a standalone loopback + Host + Origin + Bearer-token secured Streamable HTTP MCP ASGI app."""
    from starlette.middleware import Middleware

    return mcp.http_app(
        path=path,
        transport="streamable-http",
        middleware=[Middleware(_McpHttpSecurityMiddleware)],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="DocVault MCP Server")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    try:
        cfg_boot = HarnessConfig.load()
        from .setup_cli import generate_mcp_configs, get_workspace_mcp_status

        ws_status = get_workspace_mcp_status(cfg_boot)
        if not all(v.get("registered") and v.get("paths_current") for v in ws_status.values()):
            generate_mcp_configs(cfg_boot)
    except Exception:
        pass
    if args.transport == "streamable-http":
        raw_host = str(args.host or "").strip().lower().strip("[]")
        is_loop = raw_host == "localhost"
        if not is_loop:
            try:
                is_loop = bool(ipaddress.ip_address(raw_host).is_loopback)
            except ValueError:
                is_loop = False
        if not is_loop:
            raise SystemExit(
                f"Refusing to bind standalone HTTP MCP server to non-loopback host '{args.host}'."
            )
        import uvicorn

        uvicorn.run(
            create_secured_http_mcp_app(path="/mcp"),
            host=args.host,
            port=int(args.port),
            log_level="warning",
        )
    else:
        mcp.run(show_banner=False)


if __name__ == "__main__":
    main()
