"""Evidence citation builders linking MCP results directly to source files, pages, quotes, and Web UI."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from .config import HarnessConfig, resolve_path

_VISUAL_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp", ".heic", ".heif"}


def _normalize_bbox(bbox: list[float] | tuple[float, ...] | None) -> list[float] | None:
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return None
    vals: list[float] = []
    for v in bbox:
        if isinstance(v, bool):
            return None
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(fv):
            return None
        vals.append(max(0.0, min(1.0, fv)))
    x0, y0, x1, y1 = vals
    return [round(min(x0, x1), 4), round(min(y0, y1), 4), round(max(x0, x1), 4), round(max(y0, y1), 4)]


def _format_bbox_param(bbox: list[float]) -> str:
    return ",".join(f"{v:.4f}".rstrip("0").rstrip(".") or "0" for v in bbox)


def _safe_file_uri(rel_or_abs: str, root_dir: Path) -> str:
    raw = str(rel_or_abs or "").strip()
    if not raw:
        return ""
    try:
        return resolve_path(raw, root_dir).as_uri()
    except Exception:
        return ""


def _public_web_host(raw_host: str) -> str:
    h = str(raw_host or "").strip()
    return "127.0.0.1" if h in {"0.0.0.0", "::", ""} else h


def _truncate_word_boundary(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    cut = text[: max_len + 1]
    ws = cut.rfind(" ")
    if ws >= max_len // 2:
        return cut[:ws].rstrip()
    return text[:max_len].rstrip()


def build_compact_evidence(
    *,
    doc_id: str,
    page_num: int | None = 1,
    table_idx: int = 0,
    quote: str = "",
    bbox: list[float] | tuple[float, ...] | None = None,
) -> dict[str, Any]:
    """Construct compact token-efficient citation object (~180-210 bytes) keeping full 64-char doc_id."""
    pg = max(1, int(page_num or 1))
    t_idx = max(0, int(table_idx or 0))
    raw_q = str(quote or "").replace("[", "").replace("]", "")
    clean_quote = _truncate_word_boundary(" ".join(raw_q.split()), 140)
    clean_bbox = _normalize_bbox(bbox)
    url = f"/?doc={doc_id}&page={pg}"
    if clean_bbox is not None:
        url = f"{url}&bbox={_format_bbox_param(clean_bbox)}"
    out: dict[str, Any] = {
        "d": doc_id,
        "p": pg,
        "q": clean_quote,
        "u": url,
    }
    if t_idx > 0:
        out["t"] = t_idx
    if clean_bbox is not None:
        out["b"] = clean_bbox
    return out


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
    bbox: list[float] | tuple[float, ...] | None = None,
) -> dict[str, Any]:
    """Construct a verifiable citation block for an extracted fact, hit, table, tag, or node."""
    pg = max(1, int(page_num or 1))
    t_idx = max(0, int(table_idx or 0))
    clean_quote = " ".join(str(quote or "").split())[:280]
    clean_bbox = _normalize_bbox(bbox)
    probe_name = (archive_path or original_path or filename or "").lower()
    ext = Path(probe_name).suffix.lower()
    if ext in _VISUAL_EXTENSIONS:
        verify_tool = f"get_page_image(doc_id='{doc_id}', page_num={pg})"
    else:
        verify_tool = f"get_document_markdown(doc_id='{doc_id}', start_page={pg}, end_page={pg})"

    host = _public_web_host(cfg.web_host)
    web_ui_url = f"http://{host}:{cfg.web_port}/?doc={doc_id}&page={pg}"
    if clean_bbox is not None:
        web_ui_url = f"{web_ui_url}&bbox={_format_bbox_param(clean_bbox)}"
    out: dict[str, Any] = {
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
        "web_ui_url": web_ui_url,
        "verify_tool": verify_tool,
    }
    if clean_bbox is not None:
        out["bbox"] = clean_bbox
    return out


def attach_evidence_to_items(
    cfg: HarnessConfig,
    db: Any,
    items: list[dict[str, Any]],
    *,
    quote_fields: tuple[str, ...] = ("snippet", "parent_text", "value", "fact", "summary", "text", "notes"),
    default_page: int = 1,
    forced_doc_id: str = "",
    detail: str = "full",
    doc_refs: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Attach full or compact 'ev' citation dicts using a single batched path lookup."""
    if not items:
        return items
    doc_ids = [
        str(item.get("doc_id") or forced_doc_id or "").strip()
        for item in items
        if isinstance(item, dict) and not item.get("error")
    ]
    compact_mode = str(detail or "full").lower() != "full"
    need_paths = (not compact_mode) or (doc_refs is not None)
    paths_map = db.get_doc_paths_map(doc_ids) if (need_paths and any(doc_ids)) else {}
    for item in items:
        if not isinstance(item, dict) or item.get("error"):
            continue
        did = str(item.get("doc_id") or forced_doc_id or "").strip()
        if not did:
            continue
        meta = paths_map.get(did, {})
        fn = str(item.get("filename") or meta.get("filename") or "")
        orig_fn = str(item.get("original_filename") or meta.get("original_filename") or "")
        arch_p = str(item.get("archive_path") or meta.get("archive_path") or "")
        orig_p = str(item.get("original_path") or meta.get("original_path") or "")
        quote = ""
        for field in quote_fields:
            raw_q = str(item.get(field) or "").strip()
            if raw_q:
                quote = raw_q
                break
        pg = int(item.get("page_num") or default_page or 1)
        t_idx = int(item.get("table_idx") or 0)
        raw_bbox = item.get("bbox")
        item_bbox = raw_bbox if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4 else None
        if compact_mode:
            item["ev"] = build_compact_evidence(
                doc_id=did,
                page_num=pg,
                table_idx=t_idx,
                quote=quote,
                bbox=item_bbox,
            )
            if doc_refs is not None and did not in doc_refs:
                doc_refs[did] = {"f": fn, "a": arch_p, "o": orig_fn or fn}
        else:
            item["evidence"] = build_evidence(
                cfg,
                doc_id=did,
                filename=fn,
                original_filename=orig_fn,
                archive_path=arch_p,
                original_path=orig_p,
                page_num=pg,
                table_idx=t_idx,
                quote=quote,
                bbox=item_bbox,
            )
    return items
