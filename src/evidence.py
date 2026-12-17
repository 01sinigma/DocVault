"""Evidence citation builders linking MCP results directly to source files, pages, quotes, and Web UI."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import HarnessConfig, resolve_path

_VISUAL_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}


def _safe_file_uri(rel_or_abs: str, root_dir: Path) -> str:
    raw = str(rel_or_abs or "").strip()
    if not raw:
        return ""
    try:
        return resolve_path(raw, root_dir).as_uri()
    except Exception:
        return ""


def build_evidence(
    cfg: HarnessConfig,
    *,
    doc_id: str,
    filename: str = "",
    original_filename: str = "",
    archive_path: str = "",
    original_path: str = "",
    page_num: int | None = 1,
    table_idx: int = 0,
    quote: str = "",
) -> dict[str, Any]:
    """Construct a verifiable citation block for an extracted fact, hit, table, tag, or node."""
    pg = max(1, int(page_num or 1))
    t_idx = max(0, int(table_idx or 0))
    clean_quote = " ".join(str(quote or "").split())[:280]
    probe_name = (archive_path or original_path or filename or "").lower()
    ext = Path(probe_name).suffix.lower()
    if ext in _VISUAL_EXTENSIONS:
        verify_tool = f"get_page_image(doc_id='{doc_id}', page_num={pg})"
    else:
        verify_tool = f"read_document_pages(doc_id='{doc_id}', start_page={pg}, end_page={pg})"

    return {
        "doc_id": doc_id,
        "filename": filename,
        "original_filename": original_filename or filename,
        "page_num": pg,
        "table_idx": t_idx,
        "quote": clean_quote,
        "archive_path": archive_path,
        "archive_uri": _safe_file_uri(archive_path, cfg.root_dir),
        "original_path": original_path,
        "original_uri": _safe_file_uri(original_path, cfg.root_dir),
        "web_ui_url": f"http://{cfg.web_host}:{cfg.web_port}/?doc={doc_id}&page={pg}",
        "verify_tool": verify_tool,
    }


def attach_evidence_to_items(
    cfg: HarnessConfig,
    db: Any,
    items: list[dict[str, Any]],
    *,
    quote_fields: tuple[str, ...] = ("snippet", "parent_text", "value", "fact", "summary", "text", "notes"),
    default_page: int = 1,
    forced_doc_id: str = "",
) -> list[dict[str, Any]]:
    """Attach additive 'evidence' dicts to a list of result items using a single batched path lookup."""
    if not items:
        return items
    doc_ids = [
        str(item.get("doc_id") or forced_doc_id or "").strip()
        for item in items
        if isinstance(item, dict) and not item.get("error")
    ]
    paths_map = db.get_doc_paths_map(doc_ids) if any(doc_ids) else {}
    for item in items:
        if not isinstance(item, dict) or item.get("error"):
            continue
        did = str(item.get("doc_id") or forced_doc_id or "").strip()
        if not did:
            continue
        meta = paths_map.get(did, {})
        quote = ""
        for field in quote_fields:
            raw_q = str(item.get(field) or "").strip()
            if raw_q:
                quote = raw_q
                break
        item["evidence"] = build_evidence(
            cfg,
            doc_id=did,
            filename=str(item.get("filename") or meta.get("filename") or ""),
            original_filename=str(item.get("original_filename") or meta.get("original_filename") or ""),
            archive_path=str(item.get("archive_path") or meta.get("archive_path") or ""),
            original_path=str(item.get("original_path") or meta.get("original_path") or ""),
            page_num=int(item.get("page_num") or default_page or 1),
            table_idx=int(item.get("table_idx") or 0),
            quote=quote,
        )
    return items
