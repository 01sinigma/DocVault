"""FastMCP server exposing 22 clean tools for DocVault to external AI agents."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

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
from .evidence import attach_evidence_to_items, build_evidence
from .ingest import (
    _detect_inbox_hints,
    build_canonical_filename,
    build_pipeline,
    count_pending_inbox_files,
    ingest_file as run_ingest_file,
    ingest_pending_inbox,
    list_quarantine_files,
    move_to_topic_folder,
)
from .logging_utils import log_event
from .model_lifecycle import get_loaded_models_status
from .obsidian_export import export_obsidian_vault as run_export_obsidian_vault
from .parser import extract_entities, extract_markdown_tables, render_pdf_page_png
from .reranker import LocalReranker

mcp = FastMCP("portable-doc-harness")

_CFG: HarnessConfig | None = None
_DB: HarnessDB | None = None
_EMBEDDER: LocalEmbedder | None = None
_RERANKER: LocalReranker | None = None
_TRUSTED_OFFLINE_MCP: bool = False

_SENSITIVE_DIR_PARTS = {".ssh", ".aws", ".gnupg", ".kube", ".docker"}
_SENSITIVE_FILENAMES = {
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "mcp_config.json",
    "credentials.json",
    "secrets.json",
}
_SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".kdbx"}
_SENSITIVE_PREFIXES = ("/etc", "/private/etc", "/var/db", "/system", "c:\\windows\\system32")


def _is_sensitive_system_path(path: Path) -> str | None:
    try:
        resolved = path.expanduser().resolve()
    except Exception:
        resolved = path
    raw_lower = str(path).replace("\\", "/").lower()
    res_lower = str(resolved).replace("\\", "/").lower()
    parts_lower = {p.lower() for p in (*path.parts, *resolved.parts)}
    hit_dir = parts_lower & _SENSITIVE_DIR_PARTS
    if hit_dir:
        return f"Заблокирован системный секретный каталог ({sorted(hit_dir)[0]})"
    for pfx in _SENSITIVE_PREFIXES:
        norm_pfx = pfx.replace("\\", "/")
        if res_lower == norm_pfx or res_lower.startswith(norm_pfx + "/"):
            return f"Заблокирован системный путь ({pfx})"
    fname = resolved.name.lower()
    if fname == ".env" or fname.startswith(".env.") or fname in _SENSITIVE_FILENAMES or resolved.suffix.lower() in _SENSITIVE_SUFFIXES:
        return f"Заблокирован секретный/конфигурационный файл ({resolved.name})"
    if "/keychain" in raw_lower or "/keychain" in res_lower:
        return "Заблокирован системный keychain"
    return None


def _get_runtime() -> tuple[HarnessConfig, HarnessDB, LocalEmbedder]:
    global _CFG, _DB, _EMBEDDER
    if _CFG is None:
        _CFG = HarnessConfig.load()
        _CFG.ensure_directories()
    if _DB is None:
        _DB = HarnessDB(resolve_runtime_db_path(_CFG), embedding_dim=_CFG.embedding_dimensions)
    elif _CFG.encrypt_vault and _DB.db_path != _CFG.db_path:
        refresh_active_vault_session(_CFG)
    if _EMBEDDER is None:
        _EMBEDDER = LocalEmbedder(
            _CFG.embedding_model_name,
            _CFG.embedder_cache_dir,
            ttl_seconds=_CFG.model_idle_ttl_sec,
        )
    return _CFG, _DB, _EMBEDDER


def _seal_vault_if_needed(cfg: HarnessConfig) -> None:
    if cfg.encrypt_vault and (_DB is None or _DB.db_path != cfg.db_path):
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


def _allow_local_only(cfg: HarnessConfig) -> bool:
    return (not cfg.enforce_local_only_in_mcp) or (_TRUSTED_OFFLINE_MCP and cfg.allow_offline_mcp_override)


@mcp.tool()
def get_harness_status() -> dict[str, Any]:
    """Return DocVault archive stats, topic categories, privacy policy, and inbox/export paths."""
    cfg, db, _ = _get_runtime()
    allow_local = _allow_local_only(cfg)
    return {
        "name": "DocVault",
        "root_dir": str(cfg.root_dir),
        "default_quality_tier": "raw:no_llm",
        "ocr_backend": cfg.ocr_backend,
        "max_pages": cfg.max_pages,
        "enforce_local_only_in_mcp": cfg.enforce_local_only_in_mcp,
        "allow_offline_mcp_override": cfg.allow_offline_mcp_override,
        "export_local_only_to_obsidian": cfg.export_local_only_to_obsidian,
        "auto_sort_by_keywords": cfg.auto_sort_by_keywords,
        "mcp_access_mode": "trusted_offline_local_only_enabled" if allow_local else "cloud_safe_local_only_blocked",
        "privacy_notice": (
            "Приватные файлы (INBOX_DROP_HERE/_PRIVATE/ или local_only) скрыты в cloud-safe режиме "
            "и доступны только локально в Web UI или через доверенный оффлайн-MCP (--allow-local-only)."
        ),
        "inbox_dirs": [str(p) for p in cfg.all_inbox_dirs],
        "pending_inbox_files": count_pending_inbox_files(cfg),
        "quarantine_count": len(list_quarantine_files(cfg)),
        "obsidian_export_dir": str(cfg.obsidian_export_dir),
        "topic_categories": cfg.topic_categories,
        "reranker_enabled": cfg.reranker_enabled,
        "loaded_models": get_loaded_models_status(),
        "stats": db.get_stats(),
    }


@mcp.tool()
def scan_inboxes_now() -> dict[str, Any]:
    """Scan INBOX_DROP_HERE/ and data/inbox/, auto-sort and index all pending files."""
    cfg, _, _ = _get_runtime()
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
    cfg_rt, _, _ = _get_runtime()
    target = Path(file_path)
    if cfg_rt.restrict_ingest_sensitive_paths:
        reason = _is_sensitive_system_path(target)
        if reason:
            log_event(
                cfg_rt.logs_dir,
                "mcp",
                "ingest_blocked_sensitive_path",
                {"path": str(target.name), "reason": reason},
                level="WARNING",
            )
            return {"ok": False, "status": "blocked", "error": reason}
    cfg, db, parser, embedder = build_pipeline(cfg_rt)
    topic_hint, priv_hint = _detect_inbox_hints(target, cfg)
    return run_ingest_file(
        target,
        cfg,
        db,
        parser,
        embedder,
        move_from_inbox=False,
        forced_topic=topic_hint,
        privacy_level=priv_hint,
    )


@mcp.tool()
def list_documents(topic: str | None = None, needs_review_only: bool = False, limit: int = 100) -> list[dict[str, Any]]:
    """List indexed documents (optionally filtered by topic or needs_review_only=True)."""
    cfg, db, _ = _get_runtime()
    allow = _allow_local_only(cfg)
    if needs_review_only:
        return db.list_needs_review(limit=limit, allow_local_only=allow)
    return db.list_documents(topic=topic, limit=limit, allow_local_only=allow)


@mcp.tool()
def get_document_passport(doc_id: str) -> dict[str, Any]:
    """Get full passport for a document: outline, summary, extracted entities, tables, relations, and evidence."""
    cfg, db, _ = _get_runtime()
    passport = db.get_document_passport(doc_id, allow_local_only=_allow_local_only(cfg))
    if not passport:
        return {"error": f"Document {doc_id} not found"}
    if not passport.get("blocked"):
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
    return passport


@mcp.tool()
def get_document_markdown(
    doc_id: str,
    start_page: int = 1,
    end_page: int | None = None,
    max_chars: int = 100000,
) -> dict[str, Any]:
    """Read extracted Markdown for a document (full file by default, or specific start_page..end_page range)."""
    cfg, db, _ = _get_runtime()
    allow = _allow_local_only(cfg)
    passport = db.get_document_passport(doc_id, allow_local_only=allow)
    if not passport:
        return {"ok": False, "error": f"Document {doc_id} not found"}
    if passport.get("blocked"):
        return {"ok": False, "blocked": True, "error": passport.get("error", "Blocked by local_only policy")}

    if end_page is not None or start_page > 1:
        hi = end_page if end_page is not None else max(start_page, int(passport.get("page_count") or start_page))
        pages = db.read_pages(doc_id, start_page=start_page, end_page=hi, allow_local_only=allow)
        attach_evidence_to_items(cfg, db, pages, quote_fields=("text",), forced_doc_id=doc_id)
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
        pages = db.read_pages(doc_id, start_page=1, end_page=max(1, int(passport.get("page_count") or 100)), allow_local_only=True)
        full_md = "\n\n".join(f"<!-- Page {p['page_num']} -->\n{p['text']}" for p in pages)

    total_chars = len(full_md)
    limit = max(1000, int(max_chars))
    return {
        "ok": True,
        "doc_id": doc_id,
        "filename": passport["filename"],
        "md_path": md_rel,
        "abs_md_path": str(abs_md),
        "total_chars": total_chars,
        "truncated": total_chars > limit,
        "markdown": full_md[:limit],
    }


@mcp.tool()
def get_document_tables(doc_id: str) -> list[dict[str, Any]]:
    """Retrieve all extracted tables from a document intact in both Markdown and CSV formats."""
    cfg, db, _ = _get_runtime()
    tables = db.get_tables(doc_id=doc_id, allow_local_only=_allow_local_only(cfg))
    return attach_evidence_to_items(cfg, db, tables, quote_fields=("markdown", "csv_text"), forced_doc_id=doc_id)


@mcp.tool()
def get_page_image(doc_id: str, page_num: int = 1) -> dict[str, Any]:
    """Render any PDF page (or return image path) for visual inspection when OCR missed stamps or complex tables."""
    cfg, db, _ = _get_runtime()
    allow = _allow_local_only(cfg)
    passport = db.get_document_passport(doc_id, allow_local_only=allow)
    if not passport:
        return {"ok": False, "error": f"Document {doc_id} not found"}
    if passport.get("blocked"):
        return {"ok": False, "blocked": True, "error": passport.get("error", "Blocked by local_only policy")}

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

    existing_rel = db.get_page_screenshot(doc_id, page_num, allow_local_only=allow)
    if existing_rel:
        existing_abs = resolve_path(existing_rel, cfg.root_dir)
        if existing_abs.is_file():
            return {"ok": True, "doc_id": doc_id, "page_num": page_num, "image_path": str(existing_abs), "evidence": ev}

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

    shot_path = cfg.parsed_dir / f"{doc_id}_p{int(page_num)}.png"
    if not render_pdf_page_png(src_abs, int(page_num), shot_path):
        return {"ok": False, "error": f"Failed to render page {page_num} of {src_abs.name}"}

    rel_shot = str(shot_path.relative_to(cfg.root_dir)) if shot_path.is_relative_to(cfg.root_dir) else str(shot_path)
    with db._connect() as conn:
        conn.execute(
            "UPDATE pages SET screenshot_path = ? WHERE doc_id = ? AND page_num = ?",
            (rel_shot, doc_id, int(page_num)),
        )
        conn.commit()
    _seal_vault_if_needed(cfg)
    return {"ok": True, "doc_id": doc_id, "page_num": page_num, "image_path": str(shot_path), "evidence": ev}


@mcp.tool()
def find_exact(query: str, limit: int = 20) -> dict[str, Any]:
    """Exact search for phone numbers, contract/invoice numbers, INN/KPP, dates, emails, or Russian trigram substrings."""
    cfg, db, _ = _get_runtime()
    res = db.find_exact(query=query, limit=limit, allow_local_only=_allow_local_only(cfg))
    attach_evidence_to_items(cfg, db, res.get("entity_matches", []), quote_fields=("value",))
    attach_evidence_to_items(cfg, db, res.get("text_matches", []), quote_fields=("snippet",))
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
) -> dict[str, Any]:
    """Search normalized YYYY-MM-DD timeline across events, documents.doc_date, and extracted date entities."""
    cfg, db, _ = _get_runtime()
    res = db.find_by_date(
        date_from=date_from,
        date_to=date_to,
        exact_date=exact_date,
        include_events=include_events,
        include_documents=include_documents,
        allow_local_only=_allow_local_only(cfg),
    )
    for k in ("documents", "date_mentions", "events"):
        if isinstance(res.get(k), list):
            res[k] = res[k][:limit]
    attach_evidence_to_items(cfg, db, res.get("documents", []), quote_fields=("summary", "subject", "filename"))
    attach_evidence_to_items(cfg, db, res.get("date_mentions", []), quote_fields=("value",))
    attach_evidence_to_items(cfg, db, res.get("events", []), quote_fields=("notes", "title"))
    return res


@mcp.tool()
def search_documents(
    query: str,
    topic: str | None = None,
    limit: int = 10,
    include_inactive: bool = False,
    use_reranker: bool = True,
) -> list[dict[str, Any]]:
    """Full hybrid pipeline: FTS5 + trigram + sqlite-vec over child chunks -> RRF -> optional CrossEncoder reranker -> parent context & evidence."""
    cfg, db, embedder = _get_runtime()
    q_vec = embedder.embed_query(query)
    reranker = _get_reranker(cfg) if use_reranker else None
    hits = db.search_hybrid(
        query=query,
        query_embedding=q_vec,
        topic=topic,
        limit=limit,
        include_inactive=include_inactive,
        allow_local_only=_allow_local_only(cfg),
        reranker=reranker,
        candidate_pool=cfg.reranker_candidate_pool,
    )
    attach_evidence_to_items(cfg, db, hits, quote_fields=("snippet", "parent_text"))
    log_event(
        cfg.logs_dir,
        "mcp",
        "search_documents",
        {"query": query[:64], "topic": topic or "", "hits": len(hits), "reranked": any(h.get("reranked") for h in hits)},
    )
    return hits


@mcp.tool()
def get_graph_context(doc_id: str, depth: int = 2) -> dict[str, Any]:
    """Return 1-2 hop neighborhood around doc_id across Obsidian [[wikilinks]], entity links, events, and tags."""
    cfg, db, _ = _get_runtime()
    ctx = db.get_graph_context(doc_id=doc_id, depth=depth, allow_local_only=_allow_local_only(cfg))
    if ctx.get("ok"):
        center = ctx.get("center") or {}
        paths_map = db.get_doc_paths_map([doc_id])
        cmeta = paths_map.get(doc_id, {})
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
        attach_evidence_to_items(cfg, db, ctx.get("nodes", []), quote_fields=("summary", "subject", "filename"))
        attach_evidence_to_items(cfg, db, ctx.get("events", []), quote_fields=("notes", "title"))
    return ctx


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
    actor: str = "external_agent",
) -> dict[str, Any]:
    """Save verified topic/summary/outline/date/tags/relations, canonically rename/move archived file, and upgrade quality_tier to high:external_agent."""
    cfg, db, _ = _get_runtime()
    passport = db.get_document_passport(doc_id, allow_local_only=_allow_local_only(cfg))
    if not passport or passport.get("blocked"):
        return {"ok": False, "error": f"Document {doc_id} not found or blocked by local_only policy"}

    target_topic = cfg.ensure_topic_registered(topic) if topic else passport["topic"]
    if topic:
        topic = target_topic
    target_date = doc_date or passport.get("doc_date") or ""
    new_rel_archive: str | None = None
    new_filename: str | None = None

    should_relocate = bool(
        (topic and topic != passport["topic"])
        or canonical_name
        or (doc_date and doc_date != passport.get("doc_date"))
    )
    if should_relocate:
        cur_arch = resolve_path(passport["archive_path"], cfg.root_dir)
        if cur_arch.exists():
            base_name = passport.get("original_filename") or passport["filename"]
            target_name = (
                build_canonical_filename(base_name, target_topic, target_date or None, custom_stem=canonical_name)
                if (cfg.canonical_rename or canonical_name)
                else cur_arch.name
            )
            moved = move_to_topic_folder(cur_arch, cfg.archive_dir, target_topic, doc_id, target_name=target_name)
            new_rel_archive = str(moved.relative_to(cfg.root_dir)) if moved.is_relative_to(cfg.root_dir) else str(moved)
            new_filename = moved.name

    ok = db.update_document_analysis(
        doc_id=doc_id,
        topic=topic,
        summary=summary,
        outline=outline,
        quality_tier="high:external_agent",
        quality_warning="",
        actor=actor,
        new_archive_path=new_rel_archive,
        new_filename=new_filename,
        doc_date=doc_date,
    )

    tags_saved = 0
    new_relations = 0
    if ok and tags:
        tag_res = db.upsert_manual_tags(doc_id, tags, actor=actor, allow_local_only=_allow_local_only(cfg))
        tags_saved = len(tag_res.get("saved", []))
        new_relations += int(tag_res.get("new_relations", 0))

    if ok and related_doc_ids:
        for other_id in related_doc_ids:
            if other_id and other_id != doc_id and db.document_exists(other_id):
                new_relations += db.add_relation(doc_id, other_id, "agent_related", doc_id[:12], confidence=0.95)
                new_relations += db.add_relation(other_id, doc_id, "agent_related", other_id[:12], confidence=0.95)

    if ok and cfg.auto_export_obsidian:
        try:
            run_export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian)
        except Exception:
            pass
    _seal_vault_if_needed(cfg)

    log_event(
        cfg.logs_dir,
        "mcp",
        "update_document_analysis",
        {"doc_id": doc_id[:12], "topic": target_topic, "tags_saved": tags_saved, "new_relations": new_relations, "ok": ok},
    )
    return {
        "ok": ok,
        "doc_id": doc_id,
        "quality_tier": "high:external_agent",
        "topic": target_topic,
        "filename": new_filename or passport["filename"],
        "archive_path": new_rel_archive or passport["archive_path"],
        "tags_saved": tags_saved,
        "new_relations": new_relations,
    }


@mcp.tool()
def update_page_markdown(
    doc_id: str,
    page_num: int,
    markdown_text: str,
    clear_vlm_flag: bool = True,
    actor: str = "external_agent",
) -> dict[str, Any]:
    """Save VLM-transcribed or corrected Markdown for a page, re-index FTS5/vectors/tables/tags, and clear needs_vlm_ocr."""
    cfg, db, embedder = _get_runtime()
    allow = _allow_local_only(cfg)
    passport = db.get_document_passport(doc_id, allow_local_only=allow)
    if not passport:
        return {"ok": False, "error": f"Document {doc_id} not found"}
    if passport.get("blocked"):
        return {"ok": False, "blocked": True, "error": passport.get("error", "Blocked by local_only policy")}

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
        allow_local_only=allow,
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
    """Mark an older draft/version document as superseded by a newer document so search prioritizes the active version."""
    cfg, db, _ = _get_runtime()
    allow = _allow_local_only(cfg)
    old_p = db.get_document_passport(old_doc_id, allow_local_only=allow)
    new_p = db.get_document_passport(new_doc_id, allow_local_only=allow)
    if not old_p or not new_p or old_p.get("blocked") or new_p.get("blocked"):
        return {"ok": False, "error": "One or both documents not found or blocked"}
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
    """Save a research conclusion, user decision, deadline, or contact into shared agent memory (and Obsidian)."""
    cfg, db, embedder = _get_runtime()
    if doc_id:
        passport = db.get_document_passport(doc_id, allow_local_only=_allow_local_only(cfg))
        if passport and passport.get("blocked"):
            return {"ok": False, "blocked": True, "error": passport.get("error", "Blocked by local_only policy")}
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
            run_export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian)
        except Exception:
            pass
    _seal_vault_if_needed(cfg)
    log_event(cfg.logs_dir, "mcp", "memory_save", {"memory_id": mem_id, "topic": topic, "doc_id": doc_id[:12]})
    return {"ok": True, "memory_id": mem_id, "quality_tier": "high:external_agent"}


@mcp.tool()
def memory_search(query: str = "", topic: str | None = None, limit: int = 15) -> list[dict[str, Any]]:
    """Search shared cross-agent memory and prior research notes."""
    cfg, db, embedder = _get_runtime()
    q_vec = embedder.embed_query(query) if query.strip() else None
    hits = db.memory_search(
        query=query,
        query_embedding=q_vec,
        topic=topic,
        limit=limit,
        allow_local_only=_allow_local_only(cfg),
    )
    return attach_evidence_to_items(cfg, db, hits, quote_fields=("fact",))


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
    cfg, db, _ = _get_runtime()
    if doc_id:
        passport = db.get_document_passport(doc_id, allow_local_only=_allow_local_only(cfg))
        if passport and passport.get("blocked"):
            return {"ok": False, "blocked": True, "error": passport.get("error", "Blocked by local_only policy")}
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
def get_daily_brief(days_ahead: int = 14) -> dict[str, Any]:
    """Return operational brief: upcoming events/doctor visits/deadlines, pending review docs, VLM pages, and stats."""
    cfg, db, _ = _get_runtime()
    brief = db.get_daily_brief(days_ahead=days_ahead, allow_local_only=_allow_local_only(cfg))
    attach_evidence_to_items(cfg, db, brief.get("upcoming_events", []), quote_fields=("notes", "title"))
    attach_evidence_to_items(cfg, db, brief.get("recent_memories", []), quote_fields=("fact",))
    return brief


@mcp.tool()
def export_obsidian_vault() -> dict[str, Any]:
    """Export clean Obsidian Knowledge Graph (index, topic hubs, document notes, [[wikilinks]]) to data/obsidian_vault/."""
    cfg, db, _ = _get_runtime()
    allow_vault_local = cfg.export_local_only_to_obsidian and _allow_local_only(cfg)
    return run_export_obsidian_vault(cfg, db, allow_local_only=allow_vault_local)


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
    limit: int = 50,
) -> dict[str, Any]:
    """Manage To-Do checklists (action: list|add|toggle|update|delete) with optional doc/notebook links and local_only privacy."""
    cfg, db, _ = _get_runtime()
    allow = _allow_local_only(cfg)
    act = (action or "list").strip().lower()
    if act == "list":
        items = db.list_todos(
            done=done,
            topic=topic if (topic and topic != "Задачи") else None,
            doc_id=doc_id or None,
            notebook_id=notebook_id or None,
            allow_local_only=allow,
            limit=limit,
        )
        attach_evidence_to_items(cfg, db, items, quote_fields=("title", "notes"))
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
            allow_local_only=allow,
        )
        _seal_vault_if_needed(cfg)
        return {"ok": not bool(item.get("blocked")), "todo": item}
    if act in {"toggle", "update"}:
        if not todo_id:
            return {"ok": False, "error": "todo_id is required"}
        next_done = done
        if act == "toggle" and next_done is None:
            cur_list = db.list_todos(allow_local_only=allow, limit=500)
            found = next((t for t in cur_list if int(t["id"]) == int(todo_id)), None)
            if not found:
                return {"ok": False, "error": f"Задача {todo_id} не найдена или заблокирована local_only"}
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
            allow_local_only=allow,
        )
        _seal_vault_if_needed(cfg)
        return res
    if act == "delete":
        if not todo_id:
            return {"ok": False, "error": "todo_id is required"}
        res = db.delete_todo(int(todo_id), actor="external_agent", allow_local_only=allow)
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
) -> dict[str, Any]:
    """Manage Markdown notebooks (action: list|get|save|delete, supports append=True and local_only isolation)."""
    cfg, db, _ = _get_runtime()
    allow = _allow_local_only(cfg)
    act = (action or "list").strip().lower()
    if act == "list":
        items = db.list_notebooks(
            topic=topic if (topic and topic != "Заметки") else None,
            doc_id=doc_id or None,
            query=query or None,
            allow_local_only=allow,
            limit=limit,
        )
        attach_evidence_to_items(cfg, db, items, quote_fields=("title", "content"))
        return {"ok": True, "notebooks": items, "count": len(items)}
    if act == "get":
        if not notebook_id:
            return {"ok": False, "error": "notebook_id is required"}
        nb = db.get_notebook(int(notebook_id), allow_local_only=allow)
        if not nb:
            return {"ok": False, "error": f"Блокнот {notebook_id} не найден"}
        if nb.get("blocked"):
            return {"ok": False, "blocked": True, "error": nb.get("error")}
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
            allow_local_only=allow,
        )
        if res.get("ok") and cfg.auto_export_obsidian:
            try:
                run_export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian and allow)
            except Exception:
                pass
        _seal_vault_if_needed(cfg)
        return res
    if act == "delete":
        if not notebook_id:
            return {"ok": False, "error": "notebook_id is required"}
        res = db.delete_notebook(int(notebook_id), actor="external_agent", allow_local_only=allow)
        _seal_vault_if_needed(cfg)
        return res
    return {"ok": False, "error": f"Unknown action: {action}"}


def main() -> None:
    global _TRUSTED_OFFLINE_MCP
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--allow-local-only", action="store_true", help="Allow trusted local offline MCP harness to read local_only docs")
    ns, _ = ap.parse_known_args()
    _TRUSTED_OFFLINE_MCP = bool(ns.allow_local_only)
    mcp.run(show_banner=False)


if __name__ == "__main__":
    main()
