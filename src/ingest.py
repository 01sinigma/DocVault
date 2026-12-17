"""Document ingestion pipeline, ZIP/EML unpacker, quarantine handler, and folder watcher."""

from __future__ import annotations

import argparse
import hashlib
import json
import queue
import re
import shutil
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from .config import HarnessConfig
from .crypto_vault import refresh_active_vault_session, resolve_runtime_db_path, seal_active_vault_session, write_protected_text
from .db import HarnessDB
from .embedder import LocalEmbedder
from .llm_router import LLMRouter
from .logging_utils import log_event
from .ner_extractor import OptionalGLiNER
from .parser import (
    SUPPORTED_EXTENSIONS,
    DocumentParser,
    build_chunk_header,
    build_parent_child_chunks,
    compute_image_dhash,
    extract_dynamic_tags_from_page_and_tables,
    normalize_multilingual_date,
    render_pdf_page_png,
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_topic_folder(archive_dir: Path, topic: str) -> Path:
    raw_parts = [p.strip() for p in str(topic or "").replace("\\", "/").split("/") if p.strip() and p.strip() not in {".", ".."}]
    clean_parts = ["".join(c if c.isalnum() or c in "-_ " else "_" for c in p).strip() for p in raw_parts]
    clean_parts = [p for p in clean_parts if p] or ["Без_темы"]
    target = archive_dir.joinpath(*clean_parts)
    target.mkdir(parents=True, exist_ok=True)
    return target


def extract_best_doc_date(entities: list[dict[str, Any]], fallback_path: Path) -> str:
    """Extract normalized YYYY-MM-DD document date from entities or fallback to file mtime."""
    for ent in entities:
        if ent.get("entity_type") == "date":
            norm = str(ent.get("normalized_value") or "").strip()
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", norm):
                return norm
            m = re.match(r"^(\d{2})[./-](\d{2})[./-](\d{4})$", str(ent.get("value") or "").strip())
            if m:
                return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    try:
        ts = fallback_path.stat().st_mtime
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def build_canonical_filename(
    original_name: str,
    topic: str,
    doc_date: str | None = None,
    custom_stem: str | None = None,
) -> str:
    """Build canonical portable filename YYYY-MM-DD_<Topic>_<CleanStem>.ext without duplicating prefixes."""
    p = Path(original_name)
    ext = p.suffix.lower()
    stem = (custom_stem or p.stem).strip()
    stem = re.sub(r"^\d{4}[-_.]\d{2}[-_.]\d{2}[_\s-]+", "", stem)
    clean_topic = re.sub(r"[^\w\-]+", "_", (topic or "Без_темы").strip(), flags=re.UNICODE).strip("_") or "Без_темы"
    if stem.lower().startswith(clean_topic.lower() + "_"):
        stem = stem[len(clean_topic) + 1 :]
    clean_stem = re.sub(r"[^\w\-]+", "_", stem, flags=re.UNICODE)
    clean_stem = re.sub(r"_+", "_", clean_stem).strip("_")[:90] or "document"
    date_part = doc_date if (doc_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", doc_date)) else datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return f"{date_part}_{clean_topic}_{clean_stem}{ext}"


def preserve_original_file(src: Path, originals_dir: Path, doc_id: str, doc_date: str) -> Path:
    """Save an untouched copy of the original file under data/originals/<YYYY>/<doc_id8>_<orig>."""
    year = doc_date[:4] if len(doc_date) >= 4 and doc_date[:4].isdigit() else datetime.now(timezone.utc).strftime("%Y")
    dest_dir = originals_dir / year
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(src.name).name
    dest = dest_dir / f"{doc_id[:8]}_{safe_name}"
    if not dest.exists():
        shutil.copy2(str(src), str(dest))
    return dest


def move_to_topic_folder(
    current_path: Path,
    archive_dir: Path,
    topic: str,
    doc_id: str,
    target_name: str | None = None,
) -> Path:
    dest_dir = _safe_topic_folder(archive_dir, topic)
    dest = dest_dir / (target_name or current_path.name)
    if dest.exists() and dest.resolve() != current_path.resolve():
        p = Path(target_name or current_path.name)
        dest = dest_dir / f"{p.stem}_{doc_id[:8]}{p.suffix}"
    if current_path.resolve() != dest.resolve():
        shutil.move(str(current_path), str(dest))
    return dest


def _quarantine_file(
    file_path: Path,
    cfg: HarnessConfig,
    db: HarnessDB,
    reason: str,
    *,
    move_from_inbox: bool,
) -> dict[str, Any]:
    cfg.quarantine_dir.mkdir(parents=True, exist_ok=True)
    dest = cfg.quarantine_dir / file_path.name
    if dest.exists():
        dest = cfg.quarantine_dir / f"{int(time.time())}_{file_path.name}"
    if move_from_inbox:
        shutil.move(str(file_path), str(dest))
    else:
        shutil.copy2(str(file_path), str(dest))
    err_note = dest.with_name(f"{dest.name}.error.txt")
    err_note.write_text(f"File: {file_path.name}\nError: {reason}\n", encoding="utf-8")
    db.log_history(
        event_type="quarantined",
        doc_id="",
        actor="ingest",
        details={"filename": file_path.name, "quarantine_path": str(dest), "reason": reason},
    )
    log_event(
        cfg.logs_dir,
        "ingest",
        "quarantined",
        {"filename": file_path.name, "quarantine_path": str(dest), "reason": reason},
        level="WARNING",
    )
    return {"status": "quarantined", "filename": file_path.name, "reason": reason, "quarantine_path": str(dest)}


def _extract_zip_safely(zip_path: Path, dest_dir: Path, *, logs_dir: Path | None = None) -> list[Path]:
    """Safely extract ZIP contents into dest_dir, strictly rejecting any zip-slip traversal or absolute paths."""
    extracted: list[Path] = []
    dest_root = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            raw_posix = info.filename.replace("\\", "/")
            posix_parts = PurePosixPath(raw_posix).parts
            if (
                raw_posix.startswith("/")
                or (posix_parts and ":" in posix_parts[0])
                or ".." in posix_parts
            ):
                log_event(
                    logs_dir,
                    "ingest",
                    "zip_slip_blocked",
                    {"zip": zip_path.name, "member": info.filename},
                    level="WARNING",
                )
                continue
            member_name = posix_parts[-1] if posix_parts else ""
            if not member_name or member_name.startswith("."):
                continue
            rel_parts = [p for p in posix_parts if p not in ("", ".", "/")]
            if not rel_parts:
                continue
            target = (dest_root / Path(*rel_parts)).resolve()
            if not target.is_relative_to(dest_root):
                log_event(
                    logs_dir,
                    "ingest",
                    "zip_slip_blocked",
                    {"zip": zip_path.name, "member": info.filename},
                    level="WARNING",
                )
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            extracted.append(target)
    return extracted


def _is_ignored_inbox_file(path: Path) -> bool:
    name = path.name
    return name.startswith(".") or name.startswith("_")


def _detect_inbox_hints(file_path: Path, cfg: HarnessConfig) -> tuple[str | None, str]:
    """Return (topic_hint, privacy_level) based on inbox subfolder path (supports _PRIVATE/ and _PRIVATE/<Topic>/)."""
    resolved = file_path.resolve()
    by_lower = {t.lower(): t for t in cfg.topic_categories}
    for root in cfg.all_inbox_dirs:
        root_res = root.resolve()
        if resolved.is_relative_to(root_res):
            rel = resolved.relative_to(root_res)
            dir_parts = [p.strip() for p in rel.parts[:-1] if p.strip()]
            privacy = "standard"
            if any(p.lower() == "_private" for p in dir_parts):
                privacy = "local_only"
                dir_parts = [p for p in dir_parts if p.lower() != "_private"]
            if dir_parts:
                raw_topic = "/".join(dir_parts)
                matched = by_lower.get(raw_topic.lower())
                return (matched or raw_topic), privacy
            return None, privacy
    return None, "standard"


def _detect_inbox_topic_hint(file_path: Path, cfg: HarnessConfig) -> str | None:
    """Return canonical topic if file sits inside a topic-named subfolder of any inbox dir."""
    topic_hint, _ = _detect_inbox_hints(file_path, cfg)
    return topic_hint


def _is_inside_any_inbox(file_path: Path, cfg: HarnessConfig) -> bool:
    resolved = file_path.resolve()
    return any(resolved.is_relative_to(d.resolve()) for d in cfg.all_inbox_dirs)


def count_pending_inbox_files(cfg: HarnessConfig) -> int:
    seen: set[Path] = set()
    count = 0
    for inbox_dir in cfg.all_inbox_dirs:
        if not inbox_dir.exists():
            continue
        for item in inbox_dir.rglob("*"):
            if item.is_file() and not _is_ignored_inbox_file(item):
                rp = item.resolve()
                if rp not in seen:
                    seen.add(rp)
                    count += 1
    return count


def _ingest_zip(
    zip_path: Path,
    cfg: HarnessConfig,
    db: HarnessDB,
    parser: DocumentParser,
    embedder: LocalEmbedder,
    llm: LLMRouter,
    *,
    move_from_inbox: bool,
    forced_topic: str | None = None,
    privacy_level: str = "standard",
) -> dict[str, Any]:
    zip_id = sha256_file(zip_path)
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="harness_zip_") as tmpdir:
        try:
            files = _extract_zip_safely(zip_path, Path(tmpdir), logs_dir=cfg.logs_dir)
        except Exception as exc:
            return _quarantine_file(zip_path, cfg, db, f"ZIP extraction failed: {exc}", move_from_inbox=move_from_inbox)

        for item in files:
            if item.suffix.lower() in SUPPORTED_EXTENSIONS and item.suffix.lower() != ".zip":
                res = ingest_file(
                    item,
                    cfg,
                    db,
                    parser,
                    embedder,
                    llm,
                    move_from_inbox=True,
                    parent_doc_id=zip_id,
                    forced_topic=forced_topic,
                    privacy_level=privacy_level,
                )
                results.append(res)

    arch_zip_dir = cfg.archive_dir / "_archives"
    arch_zip_dir.mkdir(parents=True, exist_ok=True)
    dest_zip = arch_zip_dir / f"{zip_id[:8]}_{zip_path.name}"
    if move_from_inbox:
        shutil.move(str(zip_path), str(dest_zip))
    elif not dest_zip.exists():
        shutil.copy2(str(zip_path), str(dest_zip))

    db.log_history(
        event_type="zip_unpacked",
        doc_id=zip_id,
        actor="ingest",
        details={"filename": zip_path.name, "children_count": len(results)},
    )
    log_event(
        cfg.logs_dir,
        "ingest",
        "zip_unpacked",
        {"filename": zip_path.name, "zip_id": zip_id[:12], "children_count": len(results)},
    )
    return {"status": "zip_unpacked", "filename": zip_path.name, "children": results}


def ingest_file(
    file_path: Path,
    cfg: HarnessConfig,
    db: HarnessDB,
    parser: DocumentParser,
    embedder: LocalEmbedder,
    llm: LLMRouter,
    *,
    move_from_inbox: bool = True,
    force: bool = False,
    parent_doc_id: str = "",
    password: str | None = None,
    forced_topic: str | None = None,
    privacy_level: str = "standard",
) -> dict[str, Any]:
    """Ingest a single file: unpack ZIP/EML if needed, deduplicate, parse, render VLM PNGs, index, archive."""
    if not file_path.exists() or not file_path.is_file():
        return {"status": "skipped", "reason": "not_found", "path": str(file_path)}
    ext = file_path.suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        return {"status": "skipped", "reason": f"unsupported_ext:{ext}", "path": str(file_path)}
    final_privacy = "local_only" if privacy_level == "local_only" else "standard"

    if ext == ".zip":
        return _ingest_zip(
            file_path,
            cfg,
            db,
            parser,
            embedder,
            llm,
            move_from_inbox=move_from_inbox,
            forced_topic=forced_topic,
            privacy_level=final_privacy,
        )

    t_start = time.monotonic()
    doc_id = sha256_file(file_path)
    if db.document_exists(doc_id) and not force:
        if move_from_inbox and _is_inside_any_inbox(file_path, cfg):
            dup_dir = cfg.archive_dir / "_duplicates"
            dup_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(file_path), str(dup_dir / f"{doc_id[:8]}_{file_path.name}"))
        log_event(cfg.logs_dir, "ingest", "duplicate_skipped", {"doc_id": doc_id[:12], "filename": file_path.name})
        return {"status": "duplicate", "doc_id": doc_id, "filename": file_path.name}

    log_event(
        cfg.logs_dir,
        "ingest",
        "ingest_started",
        {"doc_id": doc_id[:12], "filename": file_path.name, "ext": ext, "forced_topic": forced_topic or ""},
    )
    try:
        parsed = parser.parse(file_path, password=password)
    except Exception as exc:
        return _quarantine_file(file_path, cfg, db, str(exc), move_from_inbox=move_from_inbox)

    # Render PNG screenshots for low-OCR/complex PDF pages before moving the original file
    if ext == ".pdf" and cfg.enable_vlm_page_screenshots:
        for p in parsed.pages:
            if p.get("needs_vlm_ocr"):
                shot_file = cfg.parsed_dir / f"{doc_id}_p{p['page_num']}.png"
                if render_pdf_page_png(file_path, int(p["page_num"]), shot_file):
                    p["screenshot_path"] = str(shot_file.relative_to(cfg.root_dir))

    visual_hash = ""
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}:
        visual_hash = compute_image_dhash(file_path)
    elif ext == ".pdf":
        try:
            import pypdfium2 as pdfium

            pdf_doc = pdfium.PdfDocument(str(file_path))
            if len(pdf_doc) > 0:
                pil_p1 = pdf_doc[0].render(scale=1.0).to_pil()
                visual_hash = compute_image_dhash(pil_p1)
        except Exception:
            visual_hash = ""

    page_texts = [p["text"] for p in parsed.pages]
    preview = "\n\n".join(page_texts[:3])
    analysis = llm.classify_and_summarize(file_path.name, preview)

    resolved_topic = analysis.topic
    topic_source = "llm" if resolved_topic != cfg.default_topic else "default"
    if forced_topic and forced_topic.strip():
        resolved_topic = forced_topic.strip()
        topic_source = "folder_hint"
    elif resolved_topic == cfg.default_topic and cfg.auto_sort_by_keywords:
        rule_topic = cfg.classify_topic_by_rules(file_path.name, preview)
        if rule_topic:
            resolved_topic = rule_topic
            topic_source = "keyword_rule"

    resolved_topic = cfg.ensure_topic_registered(resolved_topic)

    orig_name = file_path.name
    yaml_date = ""
    if parsed.yaml_meta:
        yaml_date = normalize_multilingual_date(str(parsed.yaml_meta.get("email_date") or parsed.yaml_meta.get("date") or ""))
    doc_date = yaml_date or extract_best_doc_date(parsed.entities, file_path)
    counterparty = parsed.sender or next(
        (e["value"] for e in parsed.entities if e.get("entity_type") in {"email", "inn", "iban"}),
        "",
    )
    chunk_header = build_chunk_header(
        filename=orig_name,
        doc_type=parsed.doc_type,
        topic=resolved_topic,
        doc_date=doc_date,
        counterparty=counterparty,
        subject=parsed.subject,
    )
    embeddings = embedder.embed_passages([f"{chunk_header}\n{t}" for t in page_texts]) if page_texts else []
    child_chunks = build_parent_child_chunks(
        parsed.pages,
        filename=orig_name,
        doc_type=parsed.doc_type,
        topic=resolved_topic,
        doc_date=doc_date,
        counterparty=counterparty,
        subject=parsed.subject,
        max_chars=cfg.chunk_max_chars,
        overlap_chars=cfg.chunk_overlap_chars,
    )
    chunk_embeddings = embedder.embed_passages([ch["embed_text"] for ch in child_chunks]) if child_chunks else []
    rel_original = ""
    if cfg.keep_original_copy:
        orig_copy = preserve_original_file(file_path, cfg.originals_dir, doc_id, doc_date)
        rel_original = str(orig_copy.relative_to(cfg.root_dir)) if orig_copy.is_relative_to(cfg.root_dir) else str(orig_copy)

    target_filename = (
        build_canonical_filename(orig_name, resolved_topic, doc_date)
        if cfg.canonical_rename
        else orig_name
    )

    if move_from_inbox:
        archived_path = move_to_topic_folder(file_path, cfg.archive_dir, resolved_topic, doc_id, target_name=target_filename)
    else:
        dest_dir = _safe_topic_folder(cfg.archive_dir, resolved_topic)
        archived_path = dest_dir / target_filename
        if archived_path.exists() and archived_path.resolve() != file_path.resolve():
            tp = Path(target_filename)
            archived_path = dest_dir / f"{tp.stem}_{doc_id[:8]}{tp.suffix}"
        if archived_path.resolve() != file_path.resolve():
            shutil.copy2(str(file_path), str(archived_path))
    final_filename = archived_path.name

    cfg.parsed_dir.mkdir(parents=True, exist_ok=True)
    md_path = cfg.parsed_dir / f"{doc_id}.md"
    json_path = cfg.parsed_dir / f"{doc_id}.json"
    vault_pass = cfg.resolve_master_key() if cfg.encrypt_vault else ""
    write_protected_text(md_path, parsed.full_markdown, encrypt=cfg.encrypt_vault, passphrase=vault_pass)
    write_protected_text(
        json_path,
        json.dumps(
            {
                "doc_id": doc_id,
                "filename": parsed.filename,
                "page_count": parsed.page_count,
                "truncated": parsed.truncated,
                "outline": parsed.outline,
                "tables": parsed.tables,
                "entities": parsed.entities,
                "pages": parsed.pages,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encrypt=cfg.encrypt_vault,
        passphrase=vault_pass,
    )

    rel_archive = str(archived_path.relative_to(cfg.root_dir)) if archived_path.is_relative_to(cfg.root_dir) else str(archived_path)
    rel_md = str(md_path.relative_to(cfg.root_dir))
    rel_json = str(json_path.relative_to(cfg.root_dir))

    db.upsert_document(
        doc_id=doc_id,
        filename=final_filename,
        source_path=str(file_path),
        archive_path=rel_archive,
        md_path=rel_md,
        json_path=rel_json,
        topic=resolved_topic,
        summary=analysis.summary,
        outline=parsed.outline,
        page_count=parsed.page_count,
        parser_backend=cfg.ocr_backend,
        llm_profile=cfg.active_llm_profile_name,
        quality_tier=analysis.quality_tier,
        quality_warning=analysis.quality_warning,
        status="truncated" if parsed.truncated else "indexed",
        parent_doc_id=parent_doc_id,
        privacy_level=final_privacy,
        original_filename=orig_name,
        original_path=rel_original,
        doc_date=doc_date,
        visual_hash=visual_hash,
        doc_type=parsed.doc_type,
        sender=parsed.sender,
        recipient=parsed.recipient,
        subject=parsed.subject,
    )
    db.add_pages_and_tables(
        doc_id=doc_id,
        filename=final_filename,
        topic=resolved_topic,
        pages=parsed.pages,
        embeddings=embeddings,
        tables=parsed.tables,
    )
    if child_chunks and chunk_embeddings:
        db.add_chunks(doc_id=doc_id, chunks=child_chunks, embeddings=chunk_embeddings)
    new_relations = db.add_entities_and_build_relations(doc_id, parsed.entities)

    tag_defs = db.list_tag_definitions()
    tables_by_page: dict[int, list[dict[str, Any]]] = {}
    for tbl in parsed.tables:
        tables_by_page.setdefault(int(tbl["page_num"]), []).append(tbl)
    ents_by_page: dict[int, list[dict[str, Any]]] = {}
    for ent in parsed.entities:
        ents_by_page.setdefault(int(ent["page_num"]), []).append(ent)
    dynamic_tags: list[dict[str, Any]] = []
    for p in parsed.pages:
        p_num = int(p["page_num"])
        dynamic_tags.extend(
            extract_dynamic_tags_from_page_and_tables(
                p_num,
                p["text"],
                tables_by_page.get(p_num, []),
                tag_defs,
                base_entities=ents_by_page.get(p_num, []),
            )
        )
    tag_sync = db.sync_extracted_tags(doc_id, dynamic_tags)
    new_relations += tag_sync["new_relations"]
    if cfg.ner_enabled:
        ner = OptionalGLiNER(
            enabled=cfg.ner_enabled,
            model_name=cfg.ner_model_name,
            threshold=cfg.ner_threshold,
            labels=cfg.ner_labels,
            ttl_seconds=cfg.model_idle_ttl_sec,
        )
        ner_tags, _ = ner.extract_tags_and_type(preview)
        if ner_tags:
            ner_res = db.upsert_manual_tags(doc_id, ner_tags, actor="ner:gliner")
            new_relations += int(ner_res.get("new_relations", 0))

    event_dates_for_link: list[str] = [doc_date] if doc_date else []
    for ev in parsed.parsed_events:
        try:
            db.add_event(
                title=ev["title"],
                event_date=ev["event_date"],
                event_time=ev.get("event_time", ""),
                category=ev.get("category", "calendar"),
                location=ev.get("location", ""),
                person_or_org=ev.get("person_or_org", ""),
                notes=ev.get("notes", ""),
                doc_id=doc_id,
                privacy_level=final_privacy,
                created_by="parser:ics",
            )
            event_dates_for_link.append(ev["event_date"])
        except Exception:
            pass

    new_relations += db.link_wikilinks(doc_id, parsed.wikilinks)
    new_relations += db.link_shared_event_dates(doc_id, event_dates_for_link)
    new_relations += db.build_semantic_relations(
        doc_id,
        threshold=cfg.semantic_link_threshold,
        top_k=cfg.semantic_link_top_k,
    )
    near_dups = db.link_near_duplicate_scans(doc_id, visual_hash)
    new_relations += len(near_dups) * 2

    if parent_doc_id and db.document_exists(parent_doc_id):
        new_relations += db.add_relation(
            source_doc_id=doc_id,
            target_doc_id=parent_doc_id,
            relation_type="attachment_of",
            shared_value=parent_doc_id[:12],
        )
        new_relations += db.add_relation(
            source_doc_id=parent_doc_id,
            target_doc_id=doc_id,
            relation_type="has_attachment",
            shared_value=parsed.filename,
        )

    vlm_pages = sum(1 for p in parsed.pages if p.get("needs_vlm_ocr"))
    duration_ms = round((time.monotonic() - t_start) * 1000, 1)
    db.log_history(
        event_type="document_ingested",
        doc_id=doc_id,
        actor=f"ingest:{cfg.active_llm_profile_name}",
        details={
            "filename": parsed.filename,
            "topic": resolved_topic,
            "topic_source": topic_source,
            "privacy_level": final_privacy,
            "pages": parsed.page_count,
            "tables": len(parsed.tables),
            "entities": len(parsed.entities),
            "tags_added": tag_sync["added"],
            "new_relations": new_relations,
            "needs_vlm_pages": vlm_pages,
            "quality_tier": analysis.quality_tier,
            "duration_ms": duration_ms,
        },
        privacy_level=final_privacy,
    )
    log_event(
        cfg.logs_dir,
        "ingest",
        "ingest_completed",
        {
            "doc_id": doc_id[:12],
            "filename": parsed.filename,
            "topic": resolved_topic,
            "topic_source": topic_source,
            "pages": parsed.page_count,
            "truncated": parsed.truncated,
            "tables": len(parsed.tables),
            "entities": len(parsed.entities),
            "tags_added": tag_sync["added"],
            "new_relations": new_relations,
            "needs_vlm_pages": vlm_pages,
            "duration_ms": duration_ms,
        },
    )

    # Ingest email attachments automatically and link them to this EML document
    child_results: list[dict[str, Any]] = []
    if parsed.attachments:
        with tempfile.TemporaryDirectory(prefix="harness_eml_") as tmpdir:
            for att_name, att_bytes in parsed.attachments:
                att_path = Path(tmpdir) / Path(att_name).name
                if att_path.suffix.lower() in SUPPORTED_EXTENSIONS:
                    att_path.write_bytes(att_bytes)
                    child_results.append(
                        ingest_file(
                            att_path,
                            cfg,
                            db,
                            parser,
                            embedder,
                            llm,
                            move_from_inbox=True,
                            parent_doc_id=doc_id,
                            forced_topic=forced_topic,
                            privacy_level=final_privacy,
                        )
                    )

    if cfg.auto_export_obsidian:
        try:
            from .obsidian_export import export_obsidian_vault

            export_obsidian_vault(cfg, db, allow_local_only=cfg.export_local_only_to_obsidian)
        except Exception:
            pass
    if cfg.encrypt_vault:
        seal_active_vault_session(cfg)

    return {
        "status": "ingested",
        "doc_id": doc_id,
        "filename": final_filename,
        "original_filename": orig_name,
        "original_path": rel_original,
        "doc_date": doc_date,
        "topic": resolved_topic,
        "topic_source": topic_source,
        "privacy_level": final_privacy,
        "page_count": parsed.page_count,
        "tables": len(parsed.tables),
        "entities": len(parsed.entities),
        "tags_added": tag_sync["added"],
        "new_relations": new_relations,
        "needs_vlm_pages": vlm_pages,
        "quality_tier": analysis.quality_tier,
        "quality_warning": analysis.quality_warning,
        "archive_path": rel_archive,
        "attachments_ingested": len(child_results),
        "near_duplicates": near_dups,
    }


def list_quarantine_files(cfg: HarnessConfig) -> list[dict[str, Any]]:
    """List files currently in data/quarantine/ along with their error descriptions."""
    cfg.quarantine_dir.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    for p in sorted(cfg.quarantine_dir.iterdir()):
        if not p.is_file() or p.name.startswith(".") or p.name.endswith(".error.txt"):
            continue
        err_file = p.with_name(f"{p.name}.error.txt")
        err_text = err_file.read_text(encoding="utf-8", errors="replace").strip() if err_file.exists() else ""
        items.append({"filename": p.name, "size_bytes": p.stat().st_size, "error": err_text})
    return items


def retry_quarantine_file(
    filename: str,
    cfg: HarnessConfig,
    db: HarnessDB,
    parser: DocumentParser,
    embedder: LocalEmbedder,
    llm: LLMRouter,
    *,
    password: str | None = None,
) -> dict[str, Any]:
    """Retry ingesting a quarantined file (optionally supplying a PDF password)."""
    safe_name = Path(filename).name
    q_dir = cfg.quarantine_dir.resolve()
    q_path = (q_dir / safe_name).resolve()
    if not q_path.is_relative_to(q_dir) or not q_path.is_file() or safe_name.endswith(".error.txt"):
        return {"status": "error", "error": f"Файл в карантине не найден: {safe_name}"}

    err_file = q_path.with_name(f"{q_path.name}.error.txt")
    res = ingest_file(
        q_path,
        cfg,
        db,
        parser,
        embedder,
        llm,
        move_from_inbox=True,
        force=True,
        password=password or None,
    )
    if res.get("status") != "quarantined" and err_file.exists():
        err_file.unlink(missing_ok=True)
    return res


def build_pipeline(cfg: HarnessConfig | None = None) -> tuple[HarnessConfig, HarnessDB, DocumentParser, LocalEmbedder, LLMRouter]:
    c = cfg or HarnessConfig.load()
    c.ensure_directories()
    if c.encrypt_vault:
        refresh_active_vault_session(c)
    db = HarnessDB(resolve_runtime_db_path(c), embedding_dim=c.embedding_dimensions)
    parser = DocumentParser(
        backend=c.ocr_backend,
        cache_dir=c.ocria_cache_dir,
        max_pages=c.max_pages,
        min_chars_per_page=c.min_chars_per_page,
        ttl_seconds=c.model_idle_ttl_sec,
    )
    embedder = LocalEmbedder(
        model_name=c.embedding_model_name,
        cache_dir=c.embedder_cache_dir,
        ttl_seconds=c.model_idle_ttl_sec,
    )
    llm = LLMRouter(c)
    return c, db, parser, embedder, llm


def ingest_pending_inbox(cfg: HarnessConfig | None = None) -> list[dict[str, Any]]:
    t0 = time.monotonic()
    c, db, parser, embedder, llm = build_pipeline(cfg)
    results: list[dict[str, Any]] = []
    seen_paths: set[Path] = set()
    for inbox_dir in c.all_inbox_dirs:
        if not inbox_dir.exists():
            continue
        for item in sorted(inbox_dir.rglob("*")):
            if not item.is_file() or _is_ignored_inbox_file(item):
                continue
            rp = item.resolve()
            if rp in seen_paths:
                continue
            seen_paths.add(rp)
            topic_hint, priv_hint = _detect_inbox_hints(item, c)
            try:
                res = ingest_file(
                    item,
                    c,
                    db,
                    parser,
                    embedder,
                    llm,
                    move_from_inbox=True,
                    forced_topic=topic_hint,
                    privacy_level=priv_hint,
                )
                results.append(res)
                print(f"[ingest] {res.get('status')}: {item.name} -> {res.get('topic', '')}")
            except Exception as exc:
                print(f"[ingest:error] {item.name}: {exc}")
                results.append(_quarantine_file(item, c, db, str(exc), move_from_inbox=True))
    log_event(
        c.logs_dir,
        "ingest",
        "inbox_scan_completed",
        {"processed": len(results), "duration_ms": round((time.monotonic() - t0) * 1000, 1)},
    )
    return results


def _wait_until_file_stable(path: Path, checks: int = 2, interval: float = 0.5, max_wait: float = 10.0) -> bool:
    """Wait until a dropped/copied file stops changing size (protects large files on slow USB drives)."""
    deadline = time.monotonic() + max_wait
    last_size: int | None = None
    stable = 0
    while time.monotonic() < deadline:
        if not path.exists() or not path.is_file():
            return False
        try:
            cur_size = path.stat().st_size
        except OSError:
            return False
        if last_size is not None and cur_size == last_size and cur_size >= 0:
            stable += 1
            if stable >= checks:
                return True
        else:
            stable = 0
            last_size = cur_size
        time.sleep(interval)
    return path.exists() and path.is_file()


def watch_inbox(cfg: HarnessConfig | None = None) -> None:
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    c, db, parser, embedder, llm = build_pipeline(cfg)
    ingest_pending_inbox(c)

    work_q: queue.Queue[Path] = queue.Queue()
    pending_lock = threading.Lock()
    pending_paths: set[str] = set()
    stop_event = threading.Event()

    def _process_path(p: Path) -> None:
        if _is_ignored_inbox_file(p) or p.suffix.lower() not in SUPPORTED_EXTENSIONS:
            return
        if not _wait_until_file_stable(p):
            return
        topic_hint, priv_hint = _detect_inbox_hints(p, c)
        try:
            res = ingest_file(
                p,
                c,
                db,
                parser,
                embedder,
                llm,
                move_from_inbox=True,
                forced_topic=topic_hint,
                privacy_level=priv_hint,
            )
            print(f"[watch] {res.get('status')}: {p.name} -> {res.get('topic', '')}")
        except Exception as exc:
            print(f"[watch:error] {p.name}: {exc}")
            _quarantine_file(p, c, db, str(exc), move_from_inbox=True)

    def _worker() -> None:
        while not stop_event.is_set():
            try:
                p = work_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                _process_path(p)
            finally:
                with pending_lock:
                    pending_paths.discard(str(p))
                work_q.task_done()

    worker_thread = threading.Thread(target=_worker, name="pdh-sequential-ingest-worker", daemon=True)
    worker_thread.start()

    class _Handler(FileSystemEventHandler):
        def _enqueue(self, p: Path) -> None:
            if _is_ignored_inbox_file(p) or p.suffix.lower() not in SUPPORTED_EXTENSIONS:
                return
            if not c.ingest_sequential:
                _process_path(p)
                return
            key = str(p)
            with pending_lock:
                if key in pending_paths:
                    return
                pending_paths.add(key)
            work_q.put(p)

        def on_created(self, event):
            if event.is_directory:
                return
            self._enqueue(Path(event.src_path))

        def on_moved(self, event):
            if event.is_directory or not getattr(event, "dest_path", ""):
                return
            self._enqueue(Path(event.dest_path))

    observer = Observer()
    watched: list[str] = []
    for inbox_dir in c.all_inbox_dirs:
        inbox_dir.mkdir(parents=True, exist_ok=True)
        observer.schedule(_Handler(), str(inbox_dir), recursive=True)
        watched.append(str(inbox_dir))
    observer.start()
    print(f"[watch] Monitoring inboxes (sequential={c.ingest_sequential}): {', '.join(watched)}")
    try:
        while True:
            time.sleep(float(c.raw.get("server", {}).get("watch_interval_sec", 2)))
    except KeyboardInterrupt:
        stop_event.set()
        observer.stop()
    observer.join()


def main() -> None:
    ap = argparse.ArgumentParser(description="Portable Document Harness Ingest & Maintenance")
    ap.add_argument("--once", action="store_true", help="Process current files in all inbox folders and exit")
    ap.add_argument("--watch", action="store_true", help="Continuously watch data/inbox and INBOX_DROP_HERE")
    ap.add_argument("--file", type=str, help="Ingest a specific file path (copy into archive)")
    ap.add_argument("--backup", action="store_true", help="Run SQLite WAL checkpoint and rotated hot backup")
    ap.add_argument("--quarantine", action="store_true", help="List files currently in data/quarantine")
    ap.add_argument("--export-obsidian", action="store_true", help="Export clean Obsidian knowledge graph to data/obsidian_vault")
    args = ap.parse_args()

    if args.backup:
        cfg = HarnessConfig.load()
        cfg.ensure_directories()
        db = HarnessDB(cfg.db_path, embedding_dim=cfg.embedding_dimensions)
        bpath = db.checkpoint_and_backup(cfg.backups_dir, keep_count=cfg.backup_keep_count)
        log_event(cfg.logs_dir, "db", "backup_completed", {"backup_path": str(bpath)})
        print(f"[backup] WAL checkpointed and backup saved: {bpath}")
    elif args.export_obsidian:
        from .obsidian_export import export_obsidian_vault

        cfg = HarnessConfig.load()
        cfg.ensure_directories()
        db = HarnessDB(cfg.db_path, embedding_dim=cfg.embedding_dimensions)
        res = export_obsidian_vault(cfg, db, allow_local_only=True)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.quarantine:
        cfg = HarnessConfig.load()
        cfg.ensure_directories()
        items = [p.name for p in sorted(cfg.quarantine_dir.iterdir()) if not p.name.startswith(".")]
        print(json.dumps({"quarantine_dir": str(cfg.quarantine_dir), "files": items}, ensure_ascii=False, indent=2))
    elif args.file:
        c, db, parser, embedder, llm = build_pipeline()
        res = ingest_file(Path(args.file), c, db, parser, embedder, llm, move_from_inbox=False)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.once:
        results = ingest_pending_inbox()
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        watch_inbox()


if __name__ == "__main__":
    main()
