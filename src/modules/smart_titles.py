"""Module: smart_titles — human-friendly display titles ('what is this') and safe archive copy renaming."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..config import HarnessConfig, to_portable_relpath
from ..ingest import build_canonical_filename, mark_archive_write, move_to_topic_folder
from ..logging_utils import log_stage

_LEADING_DATE_RE = re.compile(r"^\d{4}[-_.]\d{2}[-_.]\d{2}[_\s-]+")
_GENERIC_STEM_RE = re.compile(
    r"^(?:img|dsc|scan|doc|document|file|photo|image|screenshot|snap|untitled|page|recording|audio|voice|record|memo)[_\-\s]*\d*$",
    re.IGNORECASE,
)
_UUID_OR_HEX_RE = re.compile(r"^[0-9a-f]{12,}$", re.IGNORECASE)
_EMAIL_PREFIX_RE = re.compile(r"^(?:re|fwd?|aw|wg|ответ|пересл)\s*:\s*", re.IGNORECASE)

_DOC_TYPE_LABELS: dict[str, str] = {
    "invoice": "Invoice",
    "contract": "Contract",
    "agreement": "Contract",
    "notice": "Notice",
    "medical": "Medical",
    "audio": "Audio",
    "email": "Email",
    "calendar": "Event",
    "note": "Note",
    "spec": "Spec",
    "receipt": "Receipt",
}


def _truncate_title(text: str, max_len: int = 64) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip(" ·-_,;:")
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip(" ·-_,;:") + "…"


def _is_junk_stem(stem: str) -> bool:
    s = stem.strip()
    if not s or len(s) < 3:
        return True
    if _GENERIC_STEM_RE.match(s):
        return True
    if _UUID_OR_HEX_RE.match(s.replace("-", "")):
        return True
    if re.fullmatch(r"[\d_\-\s]+", s):
        return True
    return False


def _pick_first_value(items: list[dict[str, Any]] | None, types: tuple[str, ...], key_type: str) -> str:
    if not items:
        return ""
    wanted = set(types)
    for it in items:
        t = str(it.get(key_type) or "").strip().lower()
        if t in wanted:
            val = re.sub(r"\s+", " ", str(it.get("value") or "")).strip()
            if len(val) >= 2:
                return val
    return ""


def generate_display_title(
    *,
    filename: str,
    original_filename: str = "",
    doc_type: str = "",
    topic: str = "",
    summary: str = "",
    subject: str = "",
    doc_date: str = "",
    entities: list[dict[str, Any]] | None = None,
    tags: list[dict[str, Any]] | None = None,
    max_len: int = 64,
) -> str:
    """Build a concise, human-readable label explaining what the document actually is."""
    _ = doc_date
    raw_subj = _EMAIL_PREFIX_RE.sub("", str(subject or "").strip()).strip()
    if raw_subj and len(raw_subj) >= 4:
        return _truncate_title(raw_subj, max_len=max_len)

    dtype_low = str(doc_type or "").strip().lower()
    dtype_lbl = _DOC_TYPE_LABELS.get(dtype_low, "")
    org = _pick_first_value(tags, ("counterparty", "organization", "clinic"), "tag_type") or _pick_first_value(
        entities, ("organization", "clinic", "person"), "entity_type"
    )
    doc_no = _pick_first_value(tags, ("doc_number", "invoice_number", "case_number"), "tag_type")
    amount = _pick_first_value(tags, ("amount", "total"), "tag_type")

    if dtype_lbl and (org or doc_no or amount):
        parts = [dtype_lbl]
        if doc_no and len(doc_no) <= 22:
            parts[0] = f"{dtype_lbl} #{doc_no.lstrip('#')}"
        if org:
            parts.append(org[:28])
        elif amount:
            parts.append(amount[:20])
        return _truncate_title(" · ".join(parts), max_len=max_len)

    # Clean filename stem (strip leading date, extension, underscores, and optional topic prefix)
    source_name = str(original_filename or filename or "").strip()
    stem = Path(source_name).stem if source_name else ""
    stem = _LEADING_DATE_RE.sub("", stem)
    if topic:
        leaf = topic.replace("\\", "/").split("/")[-1].strip()
        if leaf and stem.lower().startswith(leaf.lower() + "_"):
            stem = stem[len(leaf) + 1 :]
    stem_clean = re.sub(r"[_\s]+", " ", stem).strip(" -_")

    if _is_junk_stem(stem_clean) or _is_junk_stem(stem):
        sum_clean = re.sub(r"\s+", " ", str(summary or "")).strip()
        if sum_clean:
            first_sent = re.split(r"[.!?\n]", sum_clean, maxsplit=1)[0].strip()
            if len(first_sent) >= 4:
                return _truncate_title(first_sent, max_len=max_len)
        if dtype_lbl:
            leaf = topic.replace("\\", "/").split("/")[-1].replace("_", " ").strip() if topic else ""
            return _truncate_title(f"{dtype_lbl} · {leaf}" if leaf else dtype_lbl, max_len=max_len)

    if dtype_low == "audio" and stem_clean and not stem_clean.lower().startswith("audio"):
        return _truncate_title(f"Audio · {stem_clean}", max_len=max_len)

    return _truncate_title(stem_clean or source_name or "Document", max_len=max_len)


def rename_archive_copy(
    cfg: HarnessConfig,
    db: Any,
    doc_id: str,
    *,
    display_title: str | None = None,
    new_stem: str | None = None,
    rename_file: bool = False,
    actor: str = "web_ui_user",
) -> dict[str, Any]:
    """Update display_title and optionally rename ONLY the data/archive/ copy (never data/originals/)."""
    passport = db.get_document_passport(doc_id)
    if not passport:
        return {"ok": False, "error": "Document not found"}

    prev_title = str(passport.get("display_title") or "")
    prev_filename = str(passport.get("filename") or "")
    prev_archive = str(passport.get("archive_path") or "")

    eff_title = _truncate_title(display_title if display_title is not None else prev_title, max_len=80)
    if display_title is not None:
        db.update_document_display_title(doc_id, eff_title, actor=actor)

    renamed = False
    new_filename = prev_filename
    new_archive_rel = prev_archive
    if rename_file:
        stem_src = (new_stem or eff_title or Path(prev_filename).stem).strip()
        if not stem_src:
            return {"ok": False, "error": "Empty rename stem"}
        arch_root = cfg.archive_dir.resolve()
        cur_arch = (cfg.root_dir / prev_archive.replace("\\", "/")).resolve()
        if not cur_arch.is_relative_to(arch_root) or not cur_arch.is_file():
            return {"ok": False, "error": "Archive file not found"}
        target_name = build_canonical_filename(
            prev_filename or cur_arch.name,
            str(passport.get("topic") or "Без_темы"),
            str(passport.get("doc_date") or "") or None,
            custom_stem=stem_src,
            topic_mode=cfg.filename_topic_mode,
            max_rel_path_len=cfg.max_archive_rel_path_len,
        )
        if target_name != cur_arch.name:
            with mark_archive_write(cur_arch):
                moved = move_to_topic_folder(
                    cur_arch,
                    cfg.archive_dir,
                    str(passport.get("topic") or "Без_темы"),
                    doc_id,
                    target_name=target_name,
                )
            new_filename = moved.name
            new_archive_rel = to_portable_relpath(moved, cfg.root_dir)
            db.update_document_analysis(
                doc_id=doc_id,
                new_filename=new_filename,
                new_archive_path=new_archive_rel,
                display_title=eff_title if display_title is not None else None,
                actor=actor,
                force_overwrite_locked=True,
                locked_fields=["filename", "display_title"] if display_title is not None else ["filename"],
            )
            renamed = True
            log_stage(cfg.logs_dir, "smart_titles", "rename_archive_copy", "ok", doc_id=doc_id, ext=moved.suffix.lower())

    return {
        "ok": True,
        "doc_id": doc_id,
        "prev_title": prev_title,
        "display_title": eff_title,
        "prev_filename": prev_filename,
        "filename": new_filename,
        "archive_path": new_archive_rel,
        "renamed": renamed,
    }


def backfill_missing_display_titles(cfg: HarnessConfig, db: Any, *, limit: int = 500) -> dict[str, Any]:
    """Fill missing display_title values non-destructively across active documents."""
    _ = cfg
    updated = 0
    with db._connect() as conn:
        rows = conn.execute(
            """
            SELECT doc_id, filename, original_filename, doc_type, topic, summary, subject, doc_date
            FROM documents
            WHERE COALESCE(deleted_at, '') = '' AND TRIM(COALESCE(display_title, '')) = ''
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        for r in rows:
            did = str(r["doc_id"])
            tag_rows = conn.execute(
                "SELECT tag_type, value FROM document_tags WHERE doc_id = ? AND status != 'rejected' LIMIT 20",
                (did,),
            ).fetchall()
            ent_rows = conn.execute(
                "SELECT entity_type, value FROM entities WHERE doc_id = ? LIMIT 20",
                (did,),
            ).fetchall()
            title = generate_display_title(
                filename=str(r["filename"] or ""),
                original_filename=str(r["original_filename"] or ""),
                doc_type=str(r["doc_type"] or ""),
                topic=str(r["topic"] or ""),
                summary=str(r["summary"] or ""),
                subject=str(r["subject"] or ""),
                doc_date=str(r["doc_date"] or ""),
                entities=[dict(e) for e in ent_rows],
                tags=[dict(t) for t in tag_rows],
            )
            if title:
                conn.execute("UPDATE documents SET display_title = ? WHERE doc_id = ?", (title, did))
                updated += 1
        conn.commit()
    return {"ok": True, "updated_count": updated}
