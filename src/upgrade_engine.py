"""Non-destructive archive upgrade engine: plan detection and selective backfill/reparse."""

from __future__ import annotations

import json
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any, Callable

import numpy as np

from .config import HarnessConfig, to_portable_relpath
from .crypto_vault import (
    seal_active_vault_session,
    write_protected_text,
)
from .db import SCHEMA_VERSION, HarnessDB, _norm_centroid, deserialize_f32, serialize_f32
from .embedder import LocalEmbedder
from .hardware import get_compute_plan, get_resource_guard
from .ingest import (
    _INGEST_THREAD_LOCK,
    list_quarantine_files,
    retry_quarantine_file,
)
from .logging_utils import log_event, log_stage
from .parser import (
    CHUNK_PIPELINE_VERSION,
    PARSE_FORMAT_VERSIONS,
    PARSE_PIPELINE_VERSION,
    SUPPORTED_EXTENSIONS,
    TAG_RULES_VERSION,
    VISUAL_OCR_EXTENSIONS,
    DocumentParser,
    build_chunk_header,
    build_parent_child_chunks,
    extract_entities,
    extract_markdown_headings,
    get_parse_version_for_ext,
)

_SEAL_EVERY_DOCS = 20
_SAMPLE_LIMIT = 10
_UPGRADE_LOCK = threading.Lock()


def _portable_rel_str(val: Any) -> str:
    s = str(val or "").strip()
    return s.replace("\\", "/") if s else ""


def _has_symlink_below(base: Path, target: Path) -> bool:
    try:
        rel = target.relative_to(base)
    except ValueError:
        return target.is_symlink()
    cur = base
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _resolve_safe_path(
    root_res: Path,
    raw_path: Any,
    *,
    cfg_root: Path | None = None,
    reject_symlink: bool = True,
) -> Path | None:
    rel = _portable_rel_str(raw_path)
    if not rel:
        return None
    p = Path(rel)
    if p.is_absolute():
        if reject_symlink:
            if p.is_symlink():
                return None
            if cfg_root is not None and _has_symlink_below(cfg_root, p):
                return None
            if _has_symlink_below(root_res, p):
                return None
        candidate = p
    else:
        candidate = root_res / p
        if reject_symlink and _has_symlink_below(root_res, candidate):
            return None
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root_res):
        return None
    return resolved


def _locate_source_file(
    root_res: Path,
    cfg_root: Path,
    original_path: Any,
    archive_path: Any,
) -> Path | None:
    for raw in (original_path, archive_path):
        resolved = _resolve_safe_path(root_res, raw, cfg_root=cfg_root, reject_symlink=True)
        if resolved is not None and resolved.is_file():
            return resolved
    return None


def _parse_json_safe(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(str(raw))
    except (ValueError, TypeError):
        return default


def _parse_locked_fields(raw: Any) -> set[str]:
    parsed = _parse_json_safe(raw, [])
    if isinstance(parsed, dict):
        return {str(k) for k, v in parsed.items() if v}
    if isinstance(parsed, list):
        return {str(x) for x in parsed if x}
    return set()


def _extract_outline_from_pages(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    outline: list[dict[str, Any]] = []
    for p in pages:
        p_num = int(p.get("page_num", 1))
        for level, title in extract_markdown_headings(str(p.get("text") or "")):
            outline.append({"level": level, "title": title, "page": p_num})
    return outline


def _build_full_markdown(pages: list[dict[str, Any]]) -> str:
    return "\n\n".join(f"<!-- Page {int(p['page_num'])} -->\n{p['text']}" for p in pages)


def _write_parsed_cache(
    cfg: HarnessConfig,
    root_res: Path,
    *,
    doc_id: str,
    filename: str,
    md_path_raw: Any,
    json_path_raw: Any,
    pages: list[dict[str, Any]],
    tables: list[dict[str, Any]],
    entities: list[dict[str, Any]],
    outline: list[dict[str, Any]],
    truncated: bool,
) -> tuple[str | None, str | None]:
    """Write md/json parsed cache files safely inside cfg.root_dir; return fallback relpaths if DB paths were invalid."""
    md_abs = _resolve_safe_path(root_res, md_path_raw, cfg_root=cfg.root_dir, reject_symlink=True)
    json_abs = _resolve_safe_path(root_res, json_path_raw, cfg_root=cfg.root_dir, reject_symlink=True)
    new_md_rel: str | None = None
    new_json_rel: str | None = None
    if md_abs is None:
        md_abs = cfg.parsed_dir / f"{doc_id}.md"
        new_md_rel = to_portable_relpath(md_abs, cfg.root_dir)
    if json_abs is None:
        json_abs = cfg.parsed_dir / f"{doc_id}.json"
        new_json_rel = to_portable_relpath(json_abs, cfg.root_dir)

    vault_pass = cfg.resolve_master_key() if cfg.encrypt_vault else ""
    write_protected_text(
        md_abs,
        _build_full_markdown(pages),
        encrypt=cfg.encrypt_vault,
        passphrase=vault_pass,
        kind="parsed_text",
    )
    payload = {
        "doc_id": doc_id,
        "filename": filename,
        "page_count": len(pages),
        "truncated": bool(truncated),
        "outline": outline,
        "tables": tables,
        "entities": entities,
        "pages": pages,
    }
    write_protected_text(
        json_abs,
        json.dumps(payload, ensure_ascii=False, indent=2),
        encrypt=cfg.encrypt_vault,
        passphrase=vault_pass,
        kind="parsed_json",
    )
    return new_md_rel, new_json_rel


def _load_doc_artifacts(conn: Any, doc_id: str) -> tuple[list[Any], list[Any], list[Any]]:
    """Load persisted page, table, and entity rows for one document."""
    page_rows = conn.execute(
        """
        SELECT page_num, text, blocks_json, embedding_blob,
               needs_vlm_ocr, screenshot_path, text_source
        FROM pages
        WHERE doc_id = ?
        ORDER BY page_num ASC
        """,
        (doc_id,),
    ).fetchall()
    table_rows = conn.execute(
        """
        SELECT page_num, table_idx, markdown, csv_text, row_count, col_count
        FROM tables_data
        WHERE doc_id = ?
        ORDER BY page_num ASC, table_idx ASC
        """,
        (doc_id,),
    ).fetchall()
    entity_rows = conn.execute(
        """
        SELECT page_num, entity_type, value, normalized_value
        FROM entities
        WHERE doc_id = ?
        ORDER BY page_num ASC, id ASC
        """,
        (doc_id,),
    ).fetchall()
    return page_rows, table_rows, entity_rows


def _rows_to_cache_payload(
    page_rows: list[Any],
    table_rows: list[Any],
    entity_rows: list[Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Convert SQLite rows into the dict structures expected by _write_parsed_cache."""
    db_pages: list[dict[str, Any]] = [
        {
            "page_num": int(pr["page_num"]),
            "text": str(pr["text"] or ""),
            "blocks": _parse_json_safe(pr["blocks_json"], []),
            "needs_vlm_ocr": bool(pr["needs_vlm_ocr"]),
            "screenshot_path": str(pr["screenshot_path"] or ""),
            "text_source": str(pr["text_source"] or "parser"),
        }
        for pr in page_rows
    ]
    return db_pages, [dict(tr) for tr in table_rows], [dict(er) for er in entity_rows]


def _update_parsed_cache_paths(
    db: HarnessDB,
    doc_id: str,
    new_md_rel: str | None,
    new_json_rel: str | None,
) -> None:
    """Update md_path/json_path columns when fallback cache paths were used."""
    if new_md_rel is None and new_json_rel is None:
        return
    with db._connect() as conn:
        updates: list[str] = []
        u_params: list[Any] = []
        if new_md_rel is not None:
            updates.append("md_path = ?")
            u_params.append(new_md_rel)
        if new_json_rel is not None:
            updates.append("json_path = ?")
            u_params.append(new_json_rel)
        u_params.append(doc_id)
        conn.execute(f"UPDATE documents SET {', '.join(updates)} WHERE doc_id = ?", u_params)
        conn.commit()


def _merge_protected_pages(
    parsed_pages: list[dict[str, Any]],
    parsed_tables: list[dict[str, Any]],
    protected: dict[int, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    merged_pages: list[dict[str, Any]] = []
    seen_page_nums: set[int] = set()
    preserved_count = 0

    for p in parsed_pages:
        p_num = int(p["page_num"])
        seen_page_nums.add(p_num)
        if p_num in protected:
            prot = protected[p_num]
            item: dict[str, Any] = {
                "page_num": p_num,
                "text": str(prot.get("text") or ""),
                "text_source": str(prot.get("text_source") or "vlm_agent"),
                "needs_vlm_ocr": bool(prot.get("needs_vlm_ocr", False)),
                "screenshot_path": str(prot.get("screenshot_path") or ""),
                "blocks": list(prot.get("blocks") or []),
            }
            for meta_key in ("ocr_quality_score", "native_text", "ocr_loop_detected"):
                if meta_key in prot:
                    item[meta_key] = prot[meta_key]
            merged_pages.append(item)
            preserved_count += 1
        else:
            item = {
                "page_num": p_num,
                "text": str(p.get("text") or ""),
                "text_source": str(p.get("text_source") or "parser"),
                "needs_vlm_ocr": bool(p.get("needs_vlm_ocr", False)),
                "screenshot_path": str(p.get("screenshot_path") or ""),
                "blocks": list(p.get("blocks") or []),
            }
            for meta_key in ("ocr_quality_score", "native_text", "ocr_loop_detected"):
                if meta_key in p:
                    item[meta_key] = p[meta_key]
            merged_pages.append(item)

    for p_num, prot in protected.items():
        if p_num not in seen_page_nums:
            item = {
                "page_num": p_num,
                "text": str(prot.get("text") or ""),
                "text_source": str(prot.get("text_source") or "vlm_agent"),
                "needs_vlm_ocr": bool(prot.get("needs_vlm_ocr", False)),
                "screenshot_path": str(prot.get("screenshot_path") or ""),
                "blocks": list(prot.get("blocks") or []),
            }
            for meta_key in ("ocr_quality_score", "native_text", "ocr_loop_detected"):
                if meta_key in prot:
                    item[meta_key] = prot[meta_key]
            merged_pages.append(item)
            preserved_count += 1

    merged_pages.sort(key=lambda item: int(item["page_num"]))

    merged_tables = [dict(t) for t in parsed_tables if int(t.get("page_num", 0)) not in protected]
    for p_num in sorted(protected):
        for tbl in protected[p_num].get("tables") or []:
            merged_tables.append(dict(tbl))
    merged_tables.sort(key=lambda t: (int(t.get("page_num", 0)), int(t.get("table_idx", 0))))
    return merged_pages, merged_tables, preserved_count


def _retryable_quarantine_files(cfg: HarnessConfig) -> list[str]:
    items: list[str] = []
    for q in list_quarantine_files(cfg):
        fname = str(q.get("filename") or "")
        if int(q.get("size_bytes") or 0) > 0 and Path(fname).suffix.lower() in SUPPORTED_EXTENSIONS:
            items.append(fname)
    return items


def _clean_centroid(vecs: list[np.ndarray]) -> np.ndarray | None:
    if not vecs:
        return None
    return _norm_centroid(vecs)


def get_pipeline_versions(cfg: HarnessConfig) -> dict[str, Any]:
    """Return current pipeline, schema, and embedding signature versions."""
    return {
        "schema_version": SCHEMA_VERSION,
        "parse_version": PARSE_PIPELINE_VERSION,
        "parse_format_versions": dict(PARSE_FORMAT_VERSIONS),
        "chunk_version": CHUNK_PIPELINE_VERSION,
        "tag_version": TAG_RULES_VERSION,
        "embed_signature": cfg.embed_signature,
        "embedding_model": cfg.embedding_model_name,
        "embedding_dim": cfg.embedding_dimensions,
    }


def compute_upgrade_plan(
    cfg: HarnessConfig,
    db: HarnessDB,
    *,
    include_doc_samples: bool = True,
    check_parsed_files: bool = True,
) -> dict[str, Any]:
    """Detect documents and quarantine files needing non-destructive upgrade via batch SQL."""
    expected_blob_bytes = int(cfg.embedding_dimensions) * 4
    root_res = cfg.root_dir.resolve()
    quarantine_retryable_files = _retryable_quarantine_files(cfg)

    with db._connect() as conn:
        docs_rows = conn.execute(
            """
            SELECT doc_id, filename, original_filename, topic, status, md_path, json_path,
                   parse_version, chunk_version, tag_version, embed_signature,
                   centroid_blob, page_count, original_path, archive_path
            FROM documents
            ORDER BY doc_id ASC
            """
        ).fetchall()
        page_stats: dict[str, tuple[int, int, int]] = {}
        for pr in conn.execute(
            """
            SELECT doc_id,
                   COUNT(*) AS page_total,
                   SUM(CASE WHEN TRIM(COALESCE(text, '')) != '' THEN 1 ELSE 0 END) AS nonempty_pages,
                   SUM(CASE WHEN embedding_blob IS NULL OR length(embedding_blob) != ? THEN 1 ELSE 0 END) AS bad_emb_count
            FROM pages
            GROUP BY doc_id
            """,
            (expected_blob_bytes,),
        ).fetchall():
            page_stats[str(pr["doc_id"])] = (
                int(pr["page_total"] or 0),
                int(pr["nonempty_pages"] or 0),
                int(pr["bad_emb_count"] or 0),
            )
        chunk_stats: dict[str, tuple[int, int]] = {}
        for cr in conn.execute(
            """
            SELECT doc_id,
                   COUNT(*) AS chunk_count,
                   SUM(CASE WHEN embedding_blob IS NOT NULL AND length(embedding_blob) != ? THEN 1 ELSE 0 END) AS bad_chunk_emb_count
            FROM chunks
            GROUP BY doc_id
            """,
            (expected_blob_bytes,),
        ).fetchall():
            chunk_stats[str(cr["doc_id"])] = (
                int(cr["chunk_count"] or 0),
                int(cr["bad_chunk_emb_count"] or 0),
            )

    stale_parse: list[str] = []
    stale_parse_by_format_raw: dict[str, int] = {}
    missing_chunks: list[str] = []
    stale_tags: list[str] = []
    stale_embeddings: list[str] = []
    missing_parsed_files: list[str] = []
    affected_union: set[str] = set()
    sample_docs: list[dict[str, Any]] = []
    truncated_docs = 0

    for row in docs_rows:
        did = str(row["doc_id"])
        reasons: list[str] = []
        if str(row["status"] or "") == "truncated":
            truncated_docs += 1

        page_total, nonempty_pages, bad_emb_count = page_stats.get(did, (0, 0, 0))
        chunk_count, mismatched_chunk_emb_count = chunk_stats.get(did, (0, 0))
        parse_ver = int(row["parse_version"] or 0)
        chunk_ver = int(row["chunk_version"] or 0)
        tag_ver = int(row["tag_version"] or 0)
        doc_embed_sig = str(row["embed_signature"] or "")
        centroid_blob = row["centroid_blob"]
        doc_ext = Path(str(row["original_filename"] or row["filename"] or row["archive_path"] or "")).suffix.lower() or "unknown"
        expected_parse_ver = get_parse_version_for_ext("" if doc_ext == "unknown" else doc_ext)
        sig_mismatch = doc_embed_sig != "" and doc_embed_sig != cfg.embed_signature

        if parse_ver < expected_parse_ver:
            stale_parse.append(did)
            reasons.append("stale_parse")
            stale_parse_by_format_raw[doc_ext] = stale_parse_by_format_raw.get(doc_ext, 0) + 1
        if page_total > 0 and (
            chunk_ver < CHUNK_PIPELINE_VERSION
            or (nonempty_pages > 0 and chunk_count == 0)
            or mismatched_chunk_emb_count > 0
            or sig_mismatch
        ):
            missing_chunks.append(did)
            reasons.append("missing_chunks")
        if tag_ver < TAG_RULES_VERSION:
            stale_tags.append(did)
            reasons.append("stale_tags")
        if page_total > 0 and (
            centroid_blob is None
            or len(centroid_blob) != expected_blob_bytes
            or bad_emb_count > 0
            or mismatched_chunk_emb_count > 0
            or sig_mismatch
        ):
            stale_embeddings.append(did)
            reasons.append("stale_embeddings")
        if check_parsed_files:
            md_abs = _resolve_safe_path(root_res, row["md_path"], cfg_root=cfg.root_dir, reject_symlink=True)
            json_abs = _resolve_safe_path(root_res, row["json_path"], cfg_root=cfg.root_dir, reject_symlink=True)
            md_ok = md_abs is not None and db._artifact_exists(md_abs, may_be_encrypted=True)
            json_ok = json_abs is not None and db._artifact_exists(json_abs, may_be_encrypted=True)
            if not (md_ok and json_ok):
                missing_parsed_files.append(did)
                reasons.append("missing_parsed_files")

        if reasons:
            affected_union.add(did)
            if include_doc_samples and len(sample_docs) < _SAMPLE_LIMIT:
                sample_docs.append(
                    {
                        "doc_id": did,
                        "filename": str(row["filename"] or ""),
                        "topic": str(row["topic"] or ""),
                        "reasons": reasons,
                    }
                )

    stale_parse_by_format = {k: stale_parse_by_format_raw[k] for k in sorted(stale_parse_by_format_raw)}
    quarantine_retryable_by_format_raw: dict[str, int] = {}
    for fn in quarantine_retryable_files:
        q_ext = Path(fn).suffix.lower() or "unknown"
        quarantine_retryable_by_format_raw[q_ext] = quarantine_retryable_by_format_raw.get(q_ext, 0) + 1
    quarantine_retryable_by_format = {
        k: quarantine_retryable_by_format_raw[k] for k in sorted(quarantine_retryable_by_format_raw)
    }

    total_affected_docs = len(affected_union)
    quarantine_retryable = len(quarantine_retryable_files)
    needs_upgrade = total_affected_docs > 0 or quarantine_retryable > 0

    return {
        "ok": True,
        "needs_upgrade": needs_upgrade,
        "total_documents": len(docs_rows),
        "total_affected_docs": total_affected_docs,
        "recommended_mode": "missing_only" if needs_upgrade else "none",
        "current_versions": get_pipeline_versions(cfg),
        "counts": {
            "stale_parse": len(stale_parse),
            "missing_chunks": len(missing_chunks),
            "stale_tags": len(stale_tags),
            "stale_embeddings": len(stale_embeddings),
            "missing_parsed_files": len(missing_parsed_files),
            "truncated_docs": truncated_docs,
            "quarantine_retryable": quarantine_retryable,
        },
        "stale_parse_by_format": stale_parse_by_format,
        "quarantine_retryable_by_format": quarantine_retryable_by_format,
        "affected_doc_ids": {
            "stale_parse": stale_parse,
            "missing_chunks": missing_chunks,
            "stale_tags": stale_tags,
            "stale_embeddings": stale_embeddings,
            "missing_parsed_files": missing_parsed_files,
        },
        "quarantine_retryable_files": quarantine_retryable_files,
        "sample_docs": sample_docs,
        "guarantees": {
            "preserves_archive_paths": True,
            "preserves_filenames": True,
            "preserves_folders_and_topics": True,
            "preserves_locked_fields": True,
            "preserves_vlm_pages": True,
            "preserves_verified_tags_and_relations": True,
        },
    }


def run_archive_upgrade(
    cfg: HarnessConfig,
    db: HarnessDB,
    parser: DocumentParser,
    embedder: LocalEmbedder,
    *,
    scope: str = "missing_only",
    include_reparse: bool = True,
    include_embeddings: bool = True,
    include_chunks: bool = True,
    include_tags_relations: bool = True,
    include_quarantine: bool = False,
    doc_ids: list[str] | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    actor: str = "upgrade_engine",
) -> dict[str, Any]:
    """Upgrade stale/missing derived archive artifacts non-destructively in place."""
    if scope not in {"missing_only", "all"}:
        raise ValueError(f"Unsupported upgrade scope: {scope}")
    if not _UPGRADE_LOCK.acquire(blocking=False):
        return {
            "ok": False,
            "busy": True,
            "error": "upgrade_already_running",
            "scope": scope,
            "cancelled": False,
        }
    try:
        return _run_archive_upgrade_locked(
            cfg,
            db,
            parser,
            embedder,
            scope=scope,
            include_reparse=include_reparse,
            include_embeddings=include_embeddings,
            include_chunks=include_chunks,
            include_tags_relations=include_tags_relations,
            include_quarantine=include_quarantine,
            doc_ids=doc_ids,
            progress_cb=progress_cb,
            cancel_check=cancel_check,
            actor=actor,
        )
    finally:
        _UPGRADE_LOCK.release()


def _run_archive_upgrade_locked(
    cfg: HarnessConfig,
    db: HarnessDB,
    parser: DocumentParser,
    embedder: LocalEmbedder,
    *,
    scope: str = "missing_only",
    include_reparse: bool = True,
    include_embeddings: bool = True,
    include_chunks: bool = True,
    include_tags_relations: bool = True,
    include_quarantine: bool = False,
    doc_ids: list[str] | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    actor: str = "upgrade_engine",
) -> dict[str, Any]:
    plan = compute_upgrade_plan(cfg, db, include_doc_samples=False, check_parsed_files=True)
    stale_parse_set = set(plan["affected_doc_ids"]["stale_parse"])
    missing_chunks_set = set(plan["affected_doc_ids"]["missing_chunks"])
    stale_embeddings_set = set(plan["affected_doc_ids"]["stale_embeddings"])
    missing_parsed_set = set(plan["affected_doc_ids"]["missing_parsed_files"])

    if scope == "all":
        with db._connect() as conn:
            candidate_ids = [str(r["doc_id"]) for r in conn.execute("SELECT doc_id FROM documents ORDER BY doc_id ASC").fetchall()]
    else:
        wanted: set[str] = set(missing_parsed_set)
        if include_reparse:
            wanted.update(stale_parse_set)
        if include_embeddings:
            wanted.update(stale_embeddings_set)
        if include_chunks:
            wanted.update(missing_chunks_set)
        candidate_ids = sorted(wanted)

    filter_set: set[str] | None = None
    if doc_ids is not None:
        filter_set = set(doc_ids)
        candidate_ids = [did for did in candidate_ids if did in filter_set]

    hw_plan = get_compute_plan(cfg)
    guard = get_resource_guard()
    workers = max(1, int(hw_plan.ingest_workers))

    root_res = cfg.root_dir.resolve()
    visual_reparse_map: dict[str, bool] = {}
    if candidate_ids:
        candidate_set = set(candidate_ids)
        with db._connect() as conn:
            meta_rows = conn.execute(
                "SELECT doc_id, original_filename, filename, archive_path, original_path FROM documents"
            ).fetchall()
        ext_by_id: dict[str, str] = {}
        size_by_id: dict[str, int] = {}
        for r in meta_rows:
            r_did = str(r["doc_id"])
            if r_did not in candidate_set:
                continue
            ext_by_id[r_did] = Path(
                str(r["original_filename"] or r["filename"] or r["archive_path"] or "")
            ).suffix.lower()
            src_p = _locate_source_file(root_res, cfg.root_dir, r["original_path"], r["archive_path"])
            try:
                size_by_id[r_did] = int(src_p.stat().st_size) if src_p is not None else 0
            except OSError:
                size_by_id[r_did] = 0
        for did in candidate_ids:
            do_reparse_hint = (
                bool(include_reparse)
                if scope == "all"
                else (bool(include_reparse) and did in stale_parse_set)
            )
            visual_reparse_map[did] = do_reparse_hint and (
                ext_by_id.get(did, "") in VISUAL_OCR_EXTENSIONS
            )
        candidate_ids.sort(key=lambda did: (visual_reparse_map.get(did, False), size_by_id.get(did, 0), did))

    expected_blob_bytes = int(cfg.embedding_dimensions) * 4
    total_docs = len(candidate_ids)
    documents_updated = 0
    reparsed = 0
    embeddings_updated = 0
    chunks_updated = 0
    parsed_cache_rebuilt = 0
    preserved_vlm_pages = 0
    quarantine_retried = 0
    quarantine_succeeded = 0
    errors: list[dict[str, Any]] = []
    tags_res: dict[str, Any] = {}
    rel_res: dict[str, Any] = {}
    cancelled = False
    since_seal = 0
    completed_count = 0

    def _process_one_upgrade_doc(doc_id: str) -> None:
        nonlocal documents_updated, reparsed, embeddings_updated, chunks_updated
        nonlocal parsed_cache_rebuilt, preserved_vlm_pages, cancelled, since_seal, completed_count

        is_visual_reparse = visual_reparse_map.get(doc_id, False)
        filename = ""
        pending_errors: list[dict[str, Any]] = []
        early_error: dict[str, Any] | None = None
        commit_mode = "none"
        reparse_payload: dict[str, Any] | None = None
        patch_payload: dict[str, Any] | None = None

        with _INGEST_THREAD_LOCK:
            if cancelled:
                return
        if cancel_check is not None and cancel_check():
            with _INGEST_THREAD_LOCK:
                cancelled = True
            return
        guard.wait_for_ram_headroom(hw_plan.min_free_ram_mb)
        with _INGEST_THREAD_LOCK:
            if cancelled:
                return
        if cancel_check is not None and cancel_check():
            with _INGEST_THREAD_LOCK:
                cancelled = True
            return

        # Stage 1: parallel read/parse/chunk/embed outside _INGEST_THREAD_LOCK.
        with guard.dynamic_slot(hw_plan, is_heavy=is_visual_reparse):

            with db._connect() as conn:
                row = conn.execute(
                    """
                    SELECT doc_id, filename, original_filename, topic, archive_path, original_path,
                           md_path, json_path, doc_date, doc_type, subject,
                           sender, recipient, outline_json, locked_fields_json,
                           status, parse_version, chunk_version, tag_version,
                           embed_signature, centroid_blob
                    FROM documents
                    WHERE doc_id = ?
                    """,
                    (doc_id,),
                ).fetchone()
                if row is None:
                    return
                existing_page_rows, existing_table_rows, existing_entity_rows = _load_doc_artifacts(conn, doc_id)

            filename = str(row["filename"] or "")
            doc_ext = Path(str(row["original_filename"] or row["filename"] or row["archive_path"] or "")).suffix.lower()
            topic = str(row["topic"] or "")
            doc_date = str(row["doc_date"] or "")
            doc_type = str(row["doc_type"] or "document")
            subject = str(row["subject"] or "")
            sender = str(row["sender"] or "")
            doc_embed_sig = str(row["embed_signature"] or "")
            locked_fields = _parse_locked_fields(row["locked_fields_json"])
            existing_outline = _parse_json_safe(row["outline_json"], [])
            if not isinstance(existing_outline, list):
                existing_outline = []

            if scope == "all":
                do_reparse = bool(include_reparse)
                do_embeddings = bool(include_embeddings)
                do_chunks = bool(include_chunks)
                do_parsed_cache = True
            else:
                do_reparse = bool(include_reparse) and doc_id in stale_parse_set
                do_embeddings = bool(include_embeddings) and doc_id in stale_embeddings_set
                do_chunks = bool(include_chunks) and doc_id in missing_chunks_set
                do_parsed_cache = doc_id in missing_parsed_set

            src_path = (
                _locate_source_file(root_res, cfg.root_dir, row["original_path"], row["archive_path"])
                if do_reparse
                else None
            )

            try:
                reparse_failed = False
                if do_reparse and src_path is not None:
                    try:
                        fsize = int(src_path.stat().st_size)
                    except OSError:
                        fsize = 0
                    protected_raw = db.get_protected_pages(doc_id)
                    protected = {int(k): v for k, v in (protected_raw or {}).items()}
                    try:
                        with guard.large_file_gate(fsize, hw_plan.large_file_mb, hw_plan.large_file_concurrency):
                            parsed = parser.parse(src_path)
                    except Exception as exc:
                        pending_errors.append(
                            {"doc_id": doc_id, "filename": filename, "step": "reparse", "error": type(exc).__name__}
                        )
                        reparse_failed = True
                    else:
                        merged_pages, merged_tables, kept_vlm = _merge_protected_pages(
                            parsed.pages, parsed.tables, protected
                        )
                        if doc_ext == ".pdf":
                            prior_by_page = {int(pr["page_num"]): pr for pr in existing_page_rows}
                            for p in merged_pages:
                                if str(p.get("text_source") or "parser") != "parser":
                                    continue
                                prior = prior_by_page.get(int(p["page_num"]))
                                if prior is None:
                                    continue
                                if not p.get("screenshot_path"):
                                    prior_shot = str(prior["screenshot_path"] or "")
                                    if prior_shot:
                                        p["screenshot_path"] = prior_shot
                                if (
                                    p.get("needs_vlm_ocr")
                                    and not bool(prior["needs_vlm_ocr"])
                                    and str(p.get("text") or "").strip() == str(prior["text"] or "").strip()
                                ):
                                    p["needs_vlm_ocr"] = False

                        merged_entities: list[dict[str, Any]] = []
                        for p in merged_pages:
                            merged_entities.extend(extract_entities(str(p["text"]), int(p["page_num"])))

                        counterparty = sender or parsed.sender or next(
                            (e["value"] for e in merged_entities if e.get("entity_type") in {"email", "inn", "iban"}),
                            "",
                        )
                        eff_doc_type = doc_type or parsed.doc_type
                        eff_subject = subject or parsed.subject
                        header = build_chunk_header(
                            filename=filename,
                            doc_type=eff_doc_type,
                            topic=topic,
                            doc_date=doc_date,
                            counterparty=counterparty,
                            subject=eff_subject,
                        )

                        existing_emb_by_page: dict[int, tuple[np.ndarray, str]] = {}
                        for pr in existing_page_rows:
                            blob = pr["embedding_blob"]
                            if blob is not None and len(blob) == expected_blob_bytes:
                                existing_emb_by_page[int(pr["page_num"])] = (
                                    deserialize_f32(blob),
                                    str(pr["text"] or ""),
                                )

                        sig_mismatch = doc_embed_sig != "" and doc_embed_sig != cfg.embed_signature
                        need_embed_all = do_embeddings or sig_mismatch
                        pages_to_embed_idx: list[int] = []
                        page_vecs: list[np.ndarray | None] = [None] * len(merged_pages)
                        for p_idx, p in enumerate(merged_pages):
                            p_num = int(p["page_num"])
                            cached = existing_emb_by_page.get(p_num)
                            if not need_embed_all and cached is not None and cached[1] == p["text"]:
                                page_vecs[p_idx] = cached[0]
                            else:
                                pages_to_embed_idx.append(p_idx)

                        compute_chunks = bool(include_chunks or do_chunks)
                        child_chunks: list[dict[str, Any]] = []
                        if compute_chunks and merged_pages:
                            child_chunks = build_parent_child_chunks(
                                merged_pages,
                                sections=parsed.sections,
                                filename=filename,
                                doc_type=eff_doc_type,
                                topic=topic,
                                doc_date=doc_date,
                                counterparty=counterparty,
                                subject=eff_subject,
                                max_chars=cfg.chunk_max_chars,
                                overlap_chars=cfg.chunk_overlap_chars,
                            )

                        embed_page_texts = [f"{header}\n{merged_pages[i]['text']}" for i in pages_to_embed_idx]
                        chunk_embed_texts = [ch["embed_text"] for ch in child_chunks]
                        clean_samples = (
                            [str(p["text"])[:2000] for p in merged_pages[:5] if str(p["text"]).strip()]
                            if need_embed_all
                            else []
                        )
                        batch_texts = embed_page_texts + chunk_embed_texts + clean_samples
                        batch_vecs = embedder.embed_passages(batch_texts) if batch_texts else []

                        n_p = len(embed_page_texts)
                        n_c = len(chunk_embed_texts)
                        new_p_vecs = batch_vecs[:n_p]
                        chunk_vecs = batch_vecs[n_p : n_p + n_c]
                        clean_vecs = batch_vecs[n_p + n_c :]
                        for slot_i, vec in zip(pages_to_embed_idx, new_p_vecs):
                            page_vecs[slot_i] = vec
                        final_page_vecs = [v for v in page_vecs if v is not None]
                        clean_centroid = _clean_centroid(clean_vecs)

                        if merged_pages and len(final_page_vecs) != len(merged_pages):
                            early_error = {
                                "doc_id": doc_id,
                                "filename": filename,
                                "step": "embed",
                                "error": f"embedding_count_mismatch:{len(final_page_vecs)}!={len(merged_pages)}",
                            }
                        else:
                            merged_outline = _extract_outline_from_pages(merged_pages)
                            eff_outline = existing_outline if "outline" in locked_fields else merged_outline
                            new_status = "truncated" if parsed.truncated else "indexed"
                            chunks_ok = compute_chunks and (
                                (bool(child_chunks) and len(chunk_vecs) == len(child_chunks))
                                or not any(str(p["text"]).strip() for p in merged_pages)
                            )
                            embedded_all_now = bool(merged_pages) and (
                                need_embed_all or len(pages_to_embed_idx) == len(merged_pages)
                            )
                            commit_mode = "reparse"
                            reparse_payload = {
                                "doc_ext": doc_ext,
                                "topic": topic,
                                "header": header,
                                "locked_fields": locked_fields,
                                "md_path_raw": row["md_path"],
                                "json_path_raw": row["json_path"],
                                "merged_pages": merged_pages,
                                "merged_tables": merged_tables,
                                "merged_entities": merged_entities,
                                "kept_vlm": kept_vlm,
                                "final_page_vecs": final_page_vecs,
                                "clean_centroid": clean_centroid,
                                "child_chunks": child_chunks,
                                "chunk_vecs": chunk_vecs,
                                "merged_outline": merged_outline,
                                "eff_outline": eff_outline,
                                "sections": list(parsed.sections or []),
                                "exhibits": list(parsed.exhibits or []),
                                "prompt_injection_risk": str(parsed.prompt_injection_risk or ""),
                                "new_status": new_status,
                                "truncated": bool(parsed.truncated),
                                "chunks_ok": chunks_ok,
                                "embedded_all_now": embedded_all_now,
                                "any_pages_embedded": bool(pages_to_embed_idx),
                            }
                if (
                    commit_mode != "reparse"
                    and early_error is None
                    and (
                        not reparse_failed
                        or (bool(existing_page_rows) and (do_embeddings or do_chunks or do_parsed_cache))
                    )
                ):
                    if do_reparse and src_path is None:
                        pending_errors.append(
                            {
                                "doc_id": doc_id,
                                "filename": filename,
                                "step": "reparse",
                                "error": "source_file_missing",
                            }
                        )

                    db_pages, db_tables, db_entities = _rows_to_cache_payload(
                        existing_page_rows,
                        existing_table_rows,
                        existing_entity_rows,
                    )

                    counterparty = sender or next(
                        (e["value"] for e in db_entities if e.get("entity_type") in {"email", "inn", "iban"}),
                        "",
                    )
                    header = build_chunk_header(
                        filename=filename,
                        doc_type=doc_type,
                        topic=topic,
                        doc_date=doc_date,
                        counterparty=counterparty,
                        subject=subject,
                    )

                    embed_page_texts = [f"{header}\n{p['text']}" for p in db_pages] if (do_embeddings and db_pages) else []
                    clean_samples = (
                        [p["text"][:2000] for p in db_pages[:5] if p["text"].strip()]
                        if (do_embeddings and db_pages)
                        else []
                    )
                    want_chunks = do_chunks or (do_embeddings and bool(include_chunks))
                    child_chunks: list[dict[str, Any]] = []
                    if want_chunks and db_pages:
                        child_chunks = build_parent_child_chunks(
                            db_pages,
                            filename=filename,
                            doc_type=doc_type,
                            topic=topic,
                            doc_date=doc_date,
                            counterparty=counterparty,
                            subject=subject,
                            max_chars=cfg.chunk_max_chars,
                            overlap_chars=cfg.chunk_overlap_chars,
                        )
                    chunk_embed_texts = [ch["embed_text"] for ch in child_chunks]
                    batch_texts = embed_page_texts + chunk_embed_texts + clean_samples
                    batch_vecs = embedder.embed_passages(batch_texts) if batch_texts else []

                    n_p = len(embed_page_texts)
                    n_c = len(chunk_embed_texts)
                    p_vecs = batch_vecs[:n_p]
                    c_vecs = batch_vecs[n_p : n_p + n_c]
                    clean_vecs = batch_vecs[n_p + n_c :]

                    did_write_embs = do_embeddings and bool(db_pages) and len(p_vecs) == len(db_pages)
                    did_write_chunks = want_chunks and bool(db_pages) and (
                        (bool(child_chunks) and len(c_vecs) == len(child_chunks))
                        or not any(p["text"].strip() for p in db_pages)
                    )

                    md_abs = _resolve_safe_path(root_res, row["md_path"], cfg_root=cfg.root_dir, reject_symlink=True)
                    json_abs = _resolve_safe_path(root_res, row["json_path"], cfg_root=cfg.root_dir, reject_symlink=True)
                    cache_missing = not (
                        md_abs is not None
                        and db._artifact_exists(md_abs, may_be_encrypted=True)
                        and json_abs is not None
                        and db._artifact_exists(json_abs, may_be_encrypted=True)
                    )
                    need_cache = do_parsed_cache or cache_missing

                    if did_write_embs or did_write_chunks or need_cache:
                        centroid_vec = _clean_centroid(clean_vecs)
                        if centroid_vec is None:
                            centroid_vec = _clean_centroid(p_vecs)
                        commit_mode = "patch"
                        patch_payload = {
                            "md_path_raw": row["md_path"],
                            "json_path_raw": row["json_path"],
                            "status": str(row["status"] or ""),
                            "existing_outline": existing_outline,
                            "db_pages": db_pages,
                            "db_tables": db_tables,
                            "db_entities": db_entities,
                            "p_vecs": p_vecs,
                            "centroid_vec": centroid_vec,
                            "child_chunks": child_chunks,
                            "c_vecs": c_vecs,
                            "want_chunks": want_chunks,
                            "did_write_embs": did_write_embs,
                            "did_write_chunks": did_write_chunks,
                            "need_cache": need_cache,
                        }
            except Exception as exc:
                early_error = {"doc_id": doc_id, "filename": filename, "step": "upgrade", "error": type(exc).__name__}

        # Stage 2: serialized DB/cache commit and counter updates inside _INGEST_THREAD_LOCK.
        with _INGEST_THREAD_LOCK:
            if cancelled or (cancel_check is not None and cancel_check()):
                cancelled = True
                return

            if pending_errors:
                errors.extend(pending_errors)

            doc_changed = False
            if early_error is not None:
                errors.append(early_error)
            elif commit_mode == "reparse" and reparse_payload is not None:
                did_commit = False
                live_kept_vlm = 0
                live_chunks_ok = False
                live_embedded_all_now = False
                any_live_reembedded = False
                try:
                    with db.batch_write():
                        with db._connect() as conn:
                            live_row = conn.execute(
                                """
                                SELECT doc_id, filename, topic, md_path, json_path,
                                       locked_fields_json, outline_json, status
                                FROM documents
                                WHERE doc_id = ?
                                """,
                                (doc_id,),
                            ).fetchone()
                        if live_row is not None:
                            live_filename = str(live_row["filename"] or filename)
                            live_topic = str(live_row["topic"] or reparse_payload["topic"])
                            live_locked = _parse_locked_fields(live_row["locked_fields_json"])
                            live_outline = _parse_json_safe(live_row["outline_json"], [])
                            if not isinstance(live_outline, list):
                                live_outline = []

                            live_prot_raw = db.get_protected_pages(doc_id)
                            live_prot = {int(k): v for k, v in (live_prot_raw or {}).items()}
                            stage1_pages = reparse_payload["merged_pages"]
                            stage1_tables = reparse_payload["merged_tables"]
                            stage1_vecs = reparse_payload["final_page_vecs"]
                            live_pages, live_tables, live_kept_vlm = _merge_protected_pages(
                                stage1_pages, stage1_tables, live_prot
                            )

                            stage1_vec_by_page = {
                                int(p["page_num"]): (str(p.get("text") or ""), vec)
                                for p, vec in zip(stage1_pages, stage1_vecs)
                            }
                            live_vecs_opt: list[np.ndarray | None] = [None] * len(live_pages)
                            reembed_idx: list[int] = []
                            for idx, p in enumerate(live_pages):
                                p_num = int(p["page_num"])
                                prev_entry = stage1_vec_by_page.get(p_num)
                                if prev_entry is not None and prev_entry[0] == str(p.get("text") or ""):
                                    live_vecs_opt[idx] = prev_entry[1]
                                else:
                                    reembed_idx.append(idx)

                            live_entities = reparse_payload["merged_entities"]
                            live_chunks_ok = bool(reparse_payload["chunks_ok"])
                            live_embedded_all_now = bool(reparse_payload["embedded_all_now"])
                            any_live_reembedded = bool(reembed_idx)
                            if reembed_idx:
                                hdr = str(reparse_payload["header"] or "")
                                re_vecs = embedder.embed_passages(
                                    [f"{hdr}\n{live_pages[i]['text']}" for i in reembed_idx]
                                )
                                for slot_i, vec in zip(reembed_idx, re_vecs):
                                    live_vecs_opt[slot_i] = vec
                                live_entities = []
                                for p in live_pages:
                                    live_entities.extend(extract_entities(str(p["text"]), int(p["page_num"])))
                                live_chunks_ok = False
                            live_final_vecs = [v for v in live_vecs_opt if v is not None]
                            if len(live_final_vecs) != len(live_pages):
                                raise RuntimeError(
                                    f"embedding_count_mismatch:{len(live_final_vecs)}!={len(live_pages)}"
                                )

                            live_merged_outline = (
                                _extract_outline_from_pages(live_pages)
                                if reembed_idx
                                else reparse_payload["merged_outline"]
                            )
                            eff_outline = live_outline if "outline" in live_locked else live_merged_outline

                            db.add_pages_and_tables(
                                doc_id=doc_id,
                                filename=live_filename,
                                topic=live_topic,
                                pages=live_pages,
                                embeddings=live_final_vecs,
                                tables=live_tables,
                                update_centroid=True,
                            )
                            with db._connect() as conn:
                                set_parts = ["page_count = ?", "status = ?", "exhibits_json = ?", "prompt_injection_risk = ?"]
                                params: list[Any] = [
                                    len(live_pages),
                                    reparse_payload["new_status"],
                                    json.dumps(reparse_payload.get("exhibits") or [], ensure_ascii=False),
                                    str(reparse_payload.get("prompt_injection_risk") or ""),
                                ]
                                if "outline" not in live_locked:
                                    set_parts.append("outline_json = ?")
                                    params.append(json.dumps(live_merged_outline, ensure_ascii=False))
                                    set_parts.append("sections_json = ?")
                                    params.append(json.dumps(reparse_payload.get("sections") or [], ensure_ascii=False))
                                if reparse_payload["clean_centroid"] is not None and not reembed_idx:
                                    set_parts.append("centroid_blob = ?")
                                    params.append(serialize_f32(reparse_payload["clean_centroid"]))
                                params.append(doc_id)
                                conn.execute(f"UPDATE documents SET {', '.join(set_parts)} WHERE doc_id = ?", params)
                                conn.commit()
                            log_stage(
                                cfg.logs_dir,
                                "upgrade",
                                "reparse_commit",
                                "ok",
                                doc_id=doc_id,
                                ext=reparse_payload["doc_ext"],
                                details={
                                    "pages": len(live_pages),
                                    "kept_vlm": live_kept_vlm,
                                    "sections": len(reparse_payload.get("sections") or []),
                                    "exhibits": len(reparse_payload.get("exhibits") or []),
                                    "prompt_injection_risk": reparse_payload.get("prompt_injection_risk") or "none",
                                },
                            )
                            if live_chunks_ok and reparse_payload["child_chunks"]:
                                db.add_chunks(
                                    doc_id=doc_id,
                                    chunks=reparse_payload["child_chunks"],
                                    embeddings=reparse_payload["chunk_vecs"],
                                )
                            db.add_entities_and_build_relations(doc_id, live_entities)
                            db.stamp_document_pipeline_versions(
                                doc_id,
                                parse_version=get_parse_version_for_ext(reparse_payload["doc_ext"]),
                                chunk_version=CHUNK_PIPELINE_VERSION if live_chunks_ok else 0,
                                tag_version=None if include_tags_relations else 0,
                                embed_signature=cfg.embed_signature if live_embedded_all_now else None,
                            )
                            new_md_rel, new_json_rel = _write_parsed_cache(
                                cfg,
                                root_res,
                                doc_id=doc_id,
                                filename=live_filename,
                                md_path_raw=live_row["md_path"],
                                json_path_raw=live_row["json_path"],
                                pages=live_pages,
                                tables=live_tables,
                                entities=live_entities,
                                outline=eff_outline,
                                truncated=reparse_payload["truncated"],
                            )
                            _update_parsed_cache_paths(db, doc_id, new_md_rel, new_json_rel)
                            did_commit = True

                    if did_commit:
                        preserved_vlm_pages += int(live_kept_vlm)
                        reparsed += 1
                        if live_embedded_all_now or reparse_payload["any_pages_embedded"] or any_live_reembedded:
                            embeddings_updated += 1
                        if live_chunks_ok and reparse_payload["child_chunks"]:
                            chunks_updated += 1
                        if doc_id in missing_parsed_set:
                            parsed_cache_rebuilt += 1
                        doc_changed = True
                except Exception as exc:
                    errors.append({"doc_id": doc_id, "filename": filename, "step": "upgrade", "error": type(exc).__name__})
            elif commit_mode == "patch" and patch_payload is not None:
                did_emb = False
                did_chk = False
                did_cache = False
                try:
                    with db.batch_write():
                        with db._connect() as conn:
                            live_row = conn.execute(
                                """
                                SELECT doc_id, filename, topic, md_path, json_path,
                                       outline_json, status
                                FROM documents
                                WHERE doc_id = ?
                                """,
                                (doc_id,),
                            ).fetchone()
                            if live_row is not None:
                                live_page_rows, live_table_rows, live_entity_rows = _load_doc_artifacts(conn, doc_id)
                        if live_row is not None:
                            live_filename = str(live_row["filename"] or filename)
                            live_text_by_page = {int(pr["page_num"]): str(pr["text"] or "") for pr in live_page_rows}
                            stage1_text_by_page = {
                                int(p["page_num"]): str(p["text"] or "") for p in patch_payload["db_pages"]
                            }
                            unchanged_page_nums = {
                                p_num
                                for p_num, s1_txt in stage1_text_by_page.items()
                                if live_text_by_page.get(p_num) == s1_txt
                            }
                            any_page_changed = (
                                set(live_text_by_page.keys()) != set(stage1_text_by_page.keys())
                                or len(unchanged_page_nums) != len(stage1_text_by_page)
                            )

                            chunks_ready_for_sig = not patch_payload["want_chunks"]
                            if patch_payload["did_write_chunks"] and not any_page_changed:
                                if patch_payload["child_chunks"]:
                                    db.add_chunks(
                                        doc_id=doc_id,
                                        chunks=patch_payload["child_chunks"],
                                        embeddings=patch_payload["c_vecs"],
                                    )
                                db.stamp_document_pipeline_versions(doc_id, chunk_version=CHUNK_PIPELINE_VERSION)
                                chunks_ready_for_sig = True
                                did_chk = True

                            if patch_payload["did_write_embs"]:
                                page_emb_map = {
                                    int(p["page_num"]): vec
                                    for p, vec in zip(patch_payload["db_pages"], patch_payload["p_vecs"])
                                    if int(p["page_num"]) in unchanged_page_nums
                                }
                                if page_emb_map:
                                    stamp_sig = (
                                        cfg.embed_signature
                                        if (not any_page_changed and chunks_ready_for_sig)
                                        else None
                                    )
                                    db.update_page_embeddings(
                                        doc_id,
                                        page_emb_map,
                                        centroid=patch_payload["centroid_vec"] if not any_page_changed else None,
                                        embed_signature=stamp_sig,
                                    )
                                    did_emb = True

                            if patch_payload["need_cache"]:
                                live_db_pages, live_db_tables, live_db_entities = _rows_to_cache_payload(
                                    live_page_rows,
                                    live_table_rows,
                                    live_entity_rows,
                                )
                                live_outline = _parse_json_safe(live_row["outline_json"], [])
                                if not isinstance(live_outline, list):
                                    live_outline = []
                                eff_outline = live_outline or _extract_outline_from_pages(live_db_pages)
                                new_md_rel, new_json_rel = _write_parsed_cache(
                                    cfg,
                                    root_res,
                                    doc_id=doc_id,
                                    filename=live_filename,
                                    md_path_raw=live_row["md_path"],
                                    json_path_raw=live_row["json_path"],
                                    pages=live_db_pages,
                                    tables=live_db_tables,
                                    entities=live_db_entities,
                                    outline=eff_outline,
                                    truncated=(str(live_row["status"] or "") == "truncated"),
                                )
                                _update_parsed_cache_paths(db, doc_id, new_md_rel, new_json_rel)
                                did_cache = True

                    if did_emb:
                        embeddings_updated += 1
                    if did_chk:
                        chunks_updated += 1
                    if did_cache:
                        parsed_cache_rebuilt += 1
                    doc_changed = did_emb or did_chk or did_cache
                except Exception as exc:
                    errors.append({"doc_id": doc_id, "filename": filename, "step": "upgrade", "error": type(exc).__name__})

            if doc_changed:
                documents_updated += 1
                since_seal += 1
                if cfg.encrypt_vault and since_seal >= _SEAL_EVERY_DOCS:
                    since_seal = 0
                    try:
                        seal_active_vault_session(cfg, force=False)
                    except Exception:
                        pass

            completed_count += 1
            if progress_cb is not None:
                progress_cb(
                    {"phase": "upgrading", "current": completed_count, "total": total_docs, "detail": filename}
                )

    if workers <= 1 or total_docs <= 1:
        for doc_id in candidate_ids:
            _process_one_upgrade_doc(doc_id)
            if cancelled:
                break
    else:
        max_in_flight = workers * 2
        doc_iter = iter(candidate_ids)
        in_flight: set[Any] = set()
        exhausted = False
        with ThreadPoolExecutor(
            max_workers=workers,
            thread_name_prefix="pdh-upgrade-worker",
        ) as executor:
            while True:
                with _INGEST_THREAD_LOCK:
                    stop = cancelled
                if not stop and cancel_check is not None and cancel_check():
                    with _INGEST_THREAD_LOCK:
                        cancelled = True
                    stop = True

                if not stop and not exhausted:
                    while len(in_flight) < max_in_flight:
                        next_id = next(doc_iter, None)
                        if next_id is None:
                            exhausted = True
                            break
                        in_flight.add(executor.submit(_process_one_upgrade_doc, next_id))

                if not in_flight:
                    break

                done, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)
                for fut in done:
                    fut.result()

    if not cancelled:
        if include_tags_relations:
            try:
                if filter_set is not None:
                    checked_total = 0
                    added_total = 0
                    flagged_total = 0
                    rels_total = 0
                    with db._connect() as conn:
                        existing_tag_ids = [
                            str(r["doc_id"])
                            for r in conn.execute("SELECT doc_id FROM documents ORDER BY doc_id ASC").fetchall()
                            if str(r["doc_id"]) in filter_set
                        ]
                    for did in existing_tag_ids:
                        if cancel_check is not None and cancel_check():
                            cancelled = True
                            break
                        res = db.recheck_tags(doc_id=did, mark_stale_needs_review=False, actor=actor)
                        db.stamp_document_pipeline_versions(did, tag_version=TAG_RULES_VERSION)
                        checked_total += int(res.get("documents_checked", 0))
                        added_total += int(res.get("added", 0))
                        flagged_total += int(res.get("flagged_needs_review", 0))
                        rels_total += int(res.get("new_relations", 0))
                    tags_res = {
                        "ok": True,
                        "documents_checked": checked_total,
                        "added": added_total,
                        "flagged_needs_review": flagged_total,
                        "new_relations": rels_total,
                    }
                else:
                    tags_res = db.recheck_tags(mark_stale_needs_review=False, actor=actor)
                    with db._connect() as conn:
                        conn.execute("UPDATE documents SET tag_version = ?", (int(TAG_RULES_VERSION),))
                        conn.commit()
            except Exception as exc:
                errors.append({"doc_id": "", "filename": "", "step": "recheck_tags", "error": type(exc).__name__})
                tags_res = {"ok": False, "error": type(exc).__name__}

            if not cancelled and cancel_check is not None and cancel_check():
                cancelled = True
            if not cancelled:
                try:
                    rel_res = db.rebuild_all_semantic_relations(
                        threshold=cfg.semantic_link_threshold,
                        top_k=cfg.semantic_link_top_k,
                    )
                except Exception as exc:
                    errors.append({"doc_id": "", "filename": "", "step": "rebuild_relations", "error": type(exc).__name__})
                    rel_res = {"ok": False, "error": type(exc).__name__}

        if not cancelled and include_quarantine and plan["quarantine_retryable_files"]:
            for fn in plan["quarantine_retryable_files"]:
                if cancel_check is not None and cancel_check():
                    cancelled = True
                    break
                quarantine_retried += 1
                try:
                    q_res = retry_quarantine_file(fn, cfg, db, parser, embedder, force=False)
                    status = str(q_res.get("status") or "")
                    if status in {"ingested", "duplicate", "zip_unpacked"}:
                        quarantine_succeeded += 1
                    else:
                        errors.append(
                            {
                                "doc_id": str(q_res.get("doc_id") or ""),
                                "filename": fn,
                                "step": "quarantine_retry",
                                "error": str(q_res.get("error") or status or "quarantine_retry_failed"),
                            }
                        )
                except Exception as exc:
                    errors.append({"doc_id": "", "filename": fn, "step": "quarantine_retry", "error": type(exc).__name__})

    summary = {
        "scope": scope,
        "cancelled": cancelled,
        "documents_total": total_docs,
        "documents_updated": documents_updated,
        "reparsed": reparsed,
        "embeddings_updated": embeddings_updated,
        "chunks_updated": chunks_updated,
        "parsed_cache_rebuilt": parsed_cache_rebuilt,
        "preserved_vlm_pages": preserved_vlm_pages,
        "quarantine_retried": quarantine_retried,
        "quarantine_succeeded": quarantine_succeeded,
        "error_count": len(errors),
    }
    try:
        db.log_history(event_type="archive_upgrade", actor=actor, details=summary)
    except Exception:
        pass
    log_event(cfg.logs_dir, "upgrade", "archive_upgrade", summary)

    if cfg.encrypt_vault and (documents_updated > 0 or quarantine_succeeded > 0 or include_tags_relations):
        try:
            seal_active_vault_session(cfg, force=False)
        except Exception:
            pass

    try:
        from .web_events import schedule_obsidian_export

        schedule_obsidian_export(cfg)
    except Exception:
        pass

    return {
        "ok": True,
        "scope": scope,
        "cancelled": cancelled,
        "documents_total": total_docs,
        "documents_updated": documents_updated,
        "reparsed": reparsed,
        "embeddings_updated": embeddings_updated,
        "chunks_updated": chunks_updated,
        "parsed_cache_rebuilt": parsed_cache_rebuilt,
        "preserved_vlm_pages": preserved_vlm_pages,
        "quarantine_retried": quarantine_retried,
        "quarantine_succeeded": quarantine_succeeded,
        "tags": tags_res,
        "relations": rel_res,
        "errors": errors,
        "plan_after": compute_upgrade_plan(cfg, db, include_doc_samples=False, check_parsed_files=True),
    }


def run_lightweight_upgrade_if_enabled(
    cfg: HarnessConfig,
    db: HarnessDB,
    *,
    actor: str = "auto_lightweight",
) -> dict[str, Any]:
    """Rebuild missing parsed caches and recheck stale tags without running OCR, ML embeddings, or quarantine retries."""
    if not cfg.updates_auto_apply_lightweight:
        return {"ok": True, "ran": False, "reason": "disabled"}

    plan = compute_upgrade_plan(cfg, db, include_doc_samples=False, check_parsed_files=True)
    missing_cache_ids = list(plan.get("affected_doc_ids", {}).get("missing_parsed_files") or [])
    stale_tags_count = int(plan.get("counts", {}).get("stale_tags") or 0)
    if not missing_cache_ids and stale_tags_count == 0:
        return {"ok": True, "ran": False, "reason": "up_to_date"}

    root_res = cfg.root_dir.resolve()
    parsed_cache_rebuilt = 0
    tags_res: dict[str, Any] = {}

    with _INGEST_THREAD_LOCK:
        with db.batch_write():
            for did in missing_cache_ids:
                with db._connect() as conn:
                    row = conn.execute(
                        """
                        SELECT doc_id, filename, md_path, json_path, outline_json, status
                        FROM documents
                        WHERE doc_id = ?
                        """,
                        (did,),
                    ).fetchone()
                    if row is None:
                        continue
                    page_rows, table_rows, entity_rows = _load_doc_artifacts(conn, did)

                db_pages, db_tables, db_entities = _rows_to_cache_payload(page_rows, table_rows, entity_rows)
                existing_outline = _parse_json_safe(row["outline_json"], [])
                if not isinstance(existing_outline, list):
                    existing_outline = []
                eff_outline = existing_outline or _extract_outline_from_pages(db_pages)
                new_md_rel, new_json_rel = _write_parsed_cache(
                    cfg,
                    root_res,
                    doc_id=did,
                    filename=str(row["filename"] or ""),
                    md_path_raw=row["md_path"],
                    json_path_raw=row["json_path"],
                    pages=db_pages,
                    tables=db_tables,
                    entities=db_entities,
                    outline=eff_outline,
                    truncated=(str(row["status"] or "") == "truncated"),
                )
                _update_parsed_cache_paths(db, did, new_md_rel, new_json_rel)
                parsed_cache_rebuilt += 1

            if stale_tags_count > 0:
                tags_res = db.recheck_tags(mark_stale_needs_review=False, actor=actor)
                with db._connect() as conn:
                    conn.execute("UPDATE documents SET tag_version = ?", (int(TAG_RULES_VERSION),))
                    conn.commit()

    summary = {
        "parsed_cache_rebuilt": parsed_cache_rebuilt,
        "tags_checked": int(tags_res.get("documents_checked", 0)),
        "tags_added": int(tags_res.get("added", 0)),
    }
    try:
        db.log_history(event_type="lightweight_auto_upgrade", actor=actor, details=summary)
    except Exception:
        pass
    log_event(cfg.logs_dir, "upgrade", "lightweight_auto_upgrade", summary)

    if cfg.encrypt_vault:
        try:
            seal_active_vault_session(cfg, force=False)
        except Exception:
            pass

    return {
        "ok": True,
        "ran": True,
        "parsed_cache_rebuilt": parsed_cache_rebuilt,
        "tags_checked": int(tags_res.get("documents_checked", 0)),
        "tags": tags_res,
    }
