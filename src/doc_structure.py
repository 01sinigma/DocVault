"""Document structure extraction, structure-aware chunking, context packing, read planning, and PDF exhibits."""

from __future__ import annotations

import ctypes
import math
import re
import statistics
import threading
from pathlib import Path
from typing import Any

from .evidence import build_compact_evidence

_FALLBACK_PDFIUM_LOCK = threading.Lock()

_NUM_HEADING_RE = re.compile(r"^(\d{1,2}(?:\.\d{1,3})*)\.?\s+([A-ZА-ЯЁÄÖÜ].+)$")
_KEYWORD_HEADING_RE = re.compile(
    r"^(Article|Section|Chapter|Part|Item|Раздел|Статья|Глава|Пункт|Abschnitt|Artikel|Kapitel)\s+[\w.]+",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?;\n])\s+")


def _parse_md_heading(line: str) -> tuple[int, str] | None:
    if not line or not line.startswith("#") or "\r" in line or "\n" in line:
        return None
    hashes = 0
    n = len(line)
    while hashes < n and hashes < 5 and line[hashes] == "#":
        hashes += 1
    if hashes == 0 or hashes > 4 or hashes >= n or line[hashes] not in (" ", "\t"):
        return None
    rest = line[hashes:].strip(" \t").rstrip("#").rstrip(" \t")
    if not rest:
        return None
    return hashes, rest


def _is_table_sep(line: str) -> bool:
    s = line.strip()
    if not s or "-" not in s:
        return False
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    cells = [c.strip() for c in s.split("|")]
    if len(cells) < 2:
        return False
    for c in cells:
        if not c:
            return False
        core = c.strip(":")
        if len(core) < 2 or any(ch != "-" for ch in core):
            return False
    return True


def _resolve_pdfium_lock(pdfium_lock: threading.Lock | None) -> threading.Lock:
    if pdfium_lock is not None:
        return pdfium_lock
    try:
        from .parser import _PDFIUM_LOCK

        return _PDFIUM_LOCK
    except Exception:
        return _FALLBACK_PDFIUM_LOCK


def _norm_bbox(x0: float, y0: float, x1: float, y1: float) -> list[float]:
    nx0 = max(0.0, min(1.0, min(float(x0), float(x1))))
    ny0 = max(0.0, min(1.0, min(float(y0), float(y1))))
    nx1 = max(0.0, min(1.0, max(float(x0), float(x1))))
    ny1 = max(0.0, min(1.0, max(float(y0), float(y1))))
    return [round(nx0, 4), round(ny0, 4), round(nx1, 4), round(ny1, 4)]


def _union_bboxes(bboxes: list[list[float]]) -> list[float]:
    valid = [b for b in bboxes if isinstance(b, (list, tuple)) and len(b) == 4]
    if not valid:
        return []
    return _norm_bbox(
        min(float(b[0]) for b in valid),
        min(float(b[1]) for b in valid),
        max(float(b[2]) for b in valid),
        max(float(b[3]) for b in valid),
    )


def _norm_text_tokens(text: str) -> set[str]:
    return {t for t in _TOKEN_RE.findall(str(text or "").casefold()) if len(t) >= 2}


def _estimate_tokens(text: str) -> int:
    return math.ceil(len(str(text or "")) / 4) if text else 0


def _build_chunk_header_safe(
    *,
    filename: str,
    doc_type: str = "document",
    topic: str = "",
    doc_date: str = "",
    counterparty: str = "",
    subject: str = "",
) -> str:
    try:
        from .parser import build_chunk_header

        return build_chunk_header(
            filename=filename,
            doc_type=doc_type,
            topic=topic,
            doc_date=doc_date,
            counterparty=counterparty,
            subject=subject,
        )
    except Exception:
        parts = [f"Файл: {filename}", f"Тип: {doc_type or 'document'}"]
        if topic:
            parts.append(f"Тема: {topic}")
        if doc_date:
            parts.append(f"Дата: {doc_date}")
        if counterparty:
            parts.append(f"Контрагент: {counterparty}")
        if subject:
            parts.append(f"Заголовок: {subject[:80]}")
        return "[" + " | ".join(parts) + "]"


def _clean_heading_title(raw: str) -> str:
    title = " ".join(str(raw or "").strip().split())
    title = title.lstrip("#").strip()
    return title[:160]


def _extract_pdf_bookmark_headings(
    pdf_path: Path,
    *,
    password: str = "",
    pdfium_lock: threading.Lock | None = None,
    max_page_num: int = 0,
) -> list[dict[str, Any]]:
    import pypdfium2 as pdfium

    entries: list[dict[str, Any]] = []
    lock = _resolve_pdfium_lock(pdfium_lock)
    with lock:
        doc = pdfium.PdfDocument(str(pdf_path), password=password or None)
        try:
            n_pages = len(doc)
            upper = max_page_num if max_page_num > 0 else n_pages
            for bm in doc.get_toc():
                try:
                    title = _clean_heading_title(bm.get_title() or "")
                    if not title:
                        continue
                    dest = bm.get_dest()
                    if dest is None:
                        continue
                    p_idx = dest.get_index()
                    if p_idx is None:
                        continue
                    page_num = int(p_idx) + 1
                    if page_num < 1 or page_num > max(n_pages, upper):
                        continue
                    level = max(1, min(6, int(getattr(bm, "level", 0)) + 1))
                    entries.append({"level": level, "title": title, "page_num": page_num, "bbox": []})
                except Exception:
                    continue
        finally:
            try:
                doc.close()
            except Exception:
                pass
    return entries


def _extract_font_headings(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sizes: list[float] = []
    for p in pages:
        for blk in p.get("blocks") or []:
            if not isinstance(blk, dict):
                continue
            fs = float(blk.get("font_size") or 0.0)
            if fs > 0.0:
                sizes.append(fs)
    if len(sizes) < 3:
        return []

    median_font = float(statistics.median(sizes))
    if median_font <= 0.0:
        return []

    threshold = median_font * 1.25
    big_sizes = sorted({round(fs * 2.0) / 2.0 for fs in sizes if fs > threshold}, reverse=True)[:2]
    if not big_sizes:
        return []

    size_to_level = {big_sizes[0]: 1}
    if len(big_sizes) > 1:
        size_to_level[big_sizes[1]] = 2

    entries: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    for p in pages:
        p_num = max(1, int(p.get("page_num", 1) or 1))
        for blk in p.get("blocks") or []:
            if not isinstance(blk, dict):
                continue
            fs = round(float(blk.get("font_size") or 0.0) * 2.0) / 2.0
            level = size_to_level.get(fs)
            if level is None:
                continue
            title = _clean_heading_title(str(blk.get("text") or "").replace("\n", " "))
            if not (2 <= len(title) <= 140):
                continue
            if not any(ch.isalpha() for ch in title):
                continue
            key = (p_num, title.casefold())
            if key in seen:
                continue
            seen.add(key)
            raw_bb = blk.get("bbox")
            bbox = (
                _norm_bbox(raw_bb[0], raw_bb[1], raw_bb[2], raw_bb[3])
                if isinstance(raw_bb, (list, tuple)) and len(raw_bb) == 4
                else []
            )
            entries.append({"level": level, "title": title, "page_num": p_num, "bbox": bbox})
    return entries


def _match_heading_line(line: str) -> tuple[int, str] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("|") or _is_table_sep(stripped):
        return None
    md_hit = _parse_md_heading(stripped)
    if md_hit is not None:
        lvl_md, raw_md_title = md_hit
        title = _clean_heading_title(raw_md_title)
        if len(title) >= 2:
            return lvl_md, title
    if len(stripped) > 140 or len(stripped) < 3:
        return None
    m_kw = _KEYWORD_HEADING_RE.match(stripped)
    if m_kw and any(ch.isalpha() for ch in stripped):
        kw = m_kw.group(1).casefold()
        if kw in {"chapter", "part", "глава", "раздел", "kapitel"}:
            lvl = 1
        elif kw in {"item", "пункт"}:
            lvl = 3
        else:
            lvl = 2
        return lvl, _clean_heading_title(stripped)
    m_num = _NUM_HEADING_RE.match(stripped)
    if m_num:
        # Exclude obvious prose lines that end like long sentences unless short numbered headings.
        if stripped.count(",") >= 3 or len(stripped) > 110:
            return None
        depth = m_num.group(1).count(".") + 1
        return max(1, min(4, depth)), _clean_heading_title(stripped)
    return None


def _infer_page_dims(raw_blocks: list[dict[str, Any]]) -> tuple[float, float]:
    max_x = 0.0
    max_y = 0.0
    for blk in raw_blocks:
        if not isinstance(blk, dict):
            continue
        bb = blk.get("bbox")
        if isinstance(bb, dict):
            if "x" in bb or "y" in bb or "width" in bb or "height" in bb:
                x1 = float(bb.get("x") or 0.0) + max(0.0, float(bb.get("width") or 0.0))
                y1 = float(bb.get("y") or 0.0) + max(0.0, float(bb.get("height") or 0.0))
            else:
                x1 = max(float(bb.get("x0") or 0.0), float(bb.get("x1") or 0.0))
                y1 = max(float(bb.get("y0") or 0.0), float(bb.get("y1") or 0.0))
        elif isinstance(bb, (list, tuple)) and len(bb) == 4:
            x1 = max(float(bb[0]), float(bb[2]))
            y1 = max(float(bb[1]), float(bb[3]))
        else:
            continue
        if x1 > max_x:
            max_x = x1
        if y1 > max_y:
            max_y = y1
    if max_x <= 1.01 and max_y <= 1.01:
        return 0.0, 0.0
    pw = 612.0 if 0 < max_x <= 612.0 else (max_x * 1.08 if max_x > 1.01 else 0.0)
    ph = 792.0 if 0 < max_y <= 792.0 else (842.0 if 0 < max_y <= 842.0 else (max_y * 1.05 if max_y > 1.01 else 0.0))
    return pw, ph


def _coerce_norm_bbox(raw_bb: Any, page_w: float = 0.0, page_h: float = 0.0) -> list[float]:
    if isinstance(raw_bb, dict):
        if "x" in raw_bb or "y" in raw_bb or "width" in raw_bb or "height" in raw_bb:
            x0 = float(raw_bb.get("x") or 0.0)
            y0 = float(raw_bb.get("y") or 0.0)
            x1 = x0 + max(0.0, float(raw_bb.get("width") or 0.0))
            y1 = y0 + max(0.0, float(raw_bb.get("height") or 0.0))
        elif "x0" in raw_bb and "y0" in raw_bb and "x1" in raw_bb and "y1" in raw_bb:
            x0 = float(raw_bb.get("x0") or 0.0)
            y0 = float(raw_bb.get("y0") or 0.0)
            x1 = float(raw_bb.get("x1") or 0.0)
            y1 = float(raw_bb.get("y1") or 0.0)
        else:
            return []
    elif isinstance(raw_bb, (list, tuple)) and len(raw_bb) == 4:
        x0, y0, x1, y1 = float(raw_bb[0]), float(raw_bb[1]), float(raw_bb[2]), float(raw_bb[3])
    else:
        return []
    if max(abs(x0), abs(y0), abs(x1), abs(y1)) > 1.01:
        if page_w <= 0.0 or page_h <= 0.0:
            return []
        x0, x1 = x0 / page_w, x1 / page_w
        y0, y1 = y0 / page_h, y1 / page_h
    return _norm_bbox(x0, y0, x1, y1)


_BBOX_STOP_TOKENS = frozenset(
    {
        "на", "по", "от", "из", "за", "не", "до", "об", "со", "во", "ко", "для", "при", "или", "что",
        "как", "это", "все", "его", "они", "без", "под", "над",
        "of", "in", "to", "on", "at", "by", "or", "an", "as", "is", "it", "be", "we", "the", "and",
        "for", "are", "not", "all", "can",
        "de", "la", "le", "du", "au", "en", "et", "un", "les", "des",
        "zu", "im", "am", "um", "von", "mit", "und", "der", "die", "das", "den", "dem",
        "por", "con", "del",
    }
)


def _match_block_bbox(
    text: str,
    page_blocks: list[dict[str, Any]],
    *,
    page_w: float = 0.0,
    page_h: float = 0.0,
) -> list[float]:
    target_tokens = _norm_text_tokens(text)
    if not target_tokens or not page_blocks:
        return []
    if page_w <= 0.0 or page_h <= 0.0:
        page_w, page_h = _infer_page_dims(page_blocks)

    content_tokens = {t for t in target_tokens if t not in _BBOX_STOP_TOKENS and len(t) >= 3} or target_tokens

    scored: list[tuple[list[float], set[str], int]] = []
    max_overlap = 0
    for blk in page_blocks:
        bb = _coerce_norm_bbox(blk.get("bbox"), page_w, page_h)
        if not bb:
            continue
        b_tokens = blk.get("_tokens")
        if b_tokens is None:
            b_tokens = _norm_text_tokens(blk.get("text", ""))
        hit_tokens = b_tokens & content_tokens
        overlap = len(hit_tokens)
        if overlap > 0:
            scored.append((bb, hit_tokens, overlap))
            if overlap > max_overlap:
                max_overlap = overlap

    if not scored:
        return []

    if max_overlap >= 2:
        min_ov = max(2, int(max_overlap * 0.4))
        anchors = [item for item in scored if item[2] >= min_ov]
        kept = list(anchors)
        for item in scored:
            if item in kept:
                continue
            bb = item[0]
            if any(
                (bb[1] - a[0][3] <= 0.04 and a[0][1] - bb[3] <= 0.04)
                for a in anchors
            ):
                kept.append(item)
    else:
        kept = scored

    kept.sort(key=lambda item: (item[0][1], item[0][0]))
    clusters: list[list[tuple[list[float], set[str], int]]] = []
    for item in kept:
        if not clusters:
            clusters.append([item])
            continue
        prev_cluster = clusters[-1]
        prev_y1 = max(x[0][3] for x in prev_cluster)
        if item[0][1] - prev_y1 <= 0.06:
            prev_cluster.append(item)
        else:
            clusters.append([item])

    best_cluster = max(
        clusters,
        key=lambda cl: (
            len(set().union(*(x[1] for x in cl))),
            sum(x[2] for x in cl),
            -len(cl),
        ),
    )
    return _union_bboxes([x[0] for x in best_cluster])


def _extract_text_headings(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for p in pages:
        p_num = max(1, int(p.get("page_num", 1) or 1))
        page_blocks = [b for b in (p.get("blocks") or []) if isinstance(b, dict)]
        text = str(p.get("text") or "")
        for line in text.splitlines():
            hit = _match_heading_line(line)
            if hit is None:
                continue
            level, title = hit
            bbox = _match_block_bbox(title, page_blocks)
            entries.append({"level": level, "title": title, "page_num": p_num, "bbox": bbox})
    return entries


def _finalize_sections(
    raw_entries: list[dict[str, Any]],
    max_page: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not raw_entries:
        return [], []
    sections: list[dict[str, Any]] = []
    outline: list[dict[str, Any]] = []
    stack: list[tuple[int, str, str]] = []

    for idx, entry in enumerate(raw_entries):
        sec_id = f"s{idx + 1}"
        lvl = max(1, min(6, int(entry["level"])))
        title = _clean_heading_title(entry["title"])
        p_start = max(1, int(entry["page_num"]))
        while stack and stack[-1][0] >= lvl:
            stack.pop()
        parent_id = stack[-1][1] if stack else ""
        path = " > ".join([item[2] for item in stack] + [title])
        stack.append((lvl, sec_id, title))
        raw_bb = entry.get("bbox")
        bbox = (
            _norm_bbox(raw_bb[0], raw_bb[1], raw_bb[2], raw_bb[3])
            if isinstance(raw_bb, (list, tuple)) and len(raw_bb) == 4
            else []
        )
        sections.append(
            {
                "id": sec_id,
                "parent_id": parent_id,
                "level": lvl,
                "title": title,
                "path": path,
                "page_start": p_start,
                "page_end": max(p_start, max_page),
                "bbox": bbox,
            }
        )
        outline.append(
            {
                "level": lvl,
                "title": title,
                "page": p_start,
                "section_id": sec_id,
            }
        )

    for i, sec in enumerate(sections):
        lvl = sec["level"]
        p_start = sec["page_start"]
        p_end = max(p_start, max_page)
        for later in sections[i + 1 :]:
            if later["level"] <= lvl:
                if later["page_start"] > p_start:
                    p_end = max(p_start, later["page_start"] - 1)
                else:
                    p_end = p_start
                break
        sec["page_end"] = p_end

    return sections, outline


def build_section_tree(
    pages: list[dict[str, Any]],
    *,
    pdf_path: Path | None = None,
    password: str = "",
    pdfium_lock: threading.Lock | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build hierarchical document sections and compatible outline using bookmarks, font sizes, or headings."""
    max_page = max((max(1, int(p.get("page_num", 1) or 1)) for p in pages), default=1)
    raw_entries: list[dict[str, Any]] = []

    if pdf_path is not None:
        p = Path(pdf_path)
        if p.is_file() and p.suffix.lower() == ".pdf":
            try:
                raw_entries = _extract_pdf_bookmark_headings(
                    p,
                    password=password,
                    pdfium_lock=pdfium_lock,
                    max_page_num=max_page,
                )
            except Exception:
                raw_entries = []

    if not raw_entries:
        raw_entries = _extract_font_headings(pages)

    if not raw_entries:
        raw_entries = _extract_text_headings(pages)

    return _finalize_sections(raw_entries, max_page=max_page)


def _is_table_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    if _is_table_sep(s):
        return True
    return s.startswith("|") and s.count("|") >= 2


def _split_oversized_table(table_lines: list[str], table_limit: int) -> list[str]:
    full = "\n".join(table_lines).strip()
    if len(full) <= table_limit:
        return [full]
    header_prefix: list[str] = []
    body_start = 0
    if len(table_lines) >= 2 and _is_table_sep(table_lines[1].strip()):
        header_prefix = table_lines[:2]
        body_start = 2
    parts: list[str] = []
    cur = list(header_prefix)
    cur_len = sum(len(x) + 1 for x in cur)
    for row in table_lines[body_start:]:
        row_len = len(row) + 1
        if cur and len(cur) > len(header_prefix) and cur_len + row_len > table_limit:
            parts.append("\n".join(cur).strip())
            cur = list(header_prefix)
            cur_len = sum(len(x) + 1 for x in cur)
        cur.append(row)
        cur_len += row_len
    if cur and len(cur) > len(header_prefix):
        parts.append("\n".join(cur).strip())
    elif cur and not parts:
        parts.append("\n".join(cur).strip())
    return parts


def _split_long_paragraph(text: str, max_chars: int, overlap_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    step = max(1, max_chars - max(0, min(overlap_chars, max_chars - 1)))

    def _char_window(raw: str) -> list[str]:
        parts: list[str] = []
        pos = 0
        n = len(raw)
        while pos < n:
            end = min(n, pos + max_chars)
            piece = raw[pos:end].strip()
            if piece:
                parts.append(piece)
            if end >= n:
                break
            pos += step
        return parts

    sentences = [s.strip() for s in _SENT_SPLIT_RE.split(text) if s.strip()]
    if len(sentences) <= 1:
        words = text.split()
        if len(words) <= 1:
            return _char_window(text)
        out: list[str] = []
        buf: list[str] = []
        buf_len = 0
        for w in words:
            if len(w) > max_chars:
                if buf:
                    out.append(" ".join(buf))
                    buf = []
                    buf_len = 0
                out.extend(_char_window(w))
                continue
            add = len(w) + (1 if buf else 0)
            if buf and buf_len + add > max_chars:
                out.append(" ".join(buf))
                overlap_words: list[str] = []
                ov_len = 0
                for ow in reversed(buf):
                    if ov_len + len(ow) + 1 > overlap_chars:
                        break
                    overlap_words.append(ow)
                    ov_len += len(ow) + 1
                buf = list(reversed(overlap_words))
                buf_len = sum(len(x) + 1 for x in buf) - (1 if buf else 0)
            buf.append(w)
            buf_len += len(w) + (1 if len(buf) > 1 else 0)
        if buf:
            out.append(" ".join(buf))
        return out

    out = []
    cur: list[str] = []
    cur_len = 0
    for sent in sentences:
        if len(sent) > max_chars:
            if cur:
                out.append(" ".join(cur))
                cur = []
                cur_len = 0
            out.extend(_split_long_paragraph(sent, max_chars, overlap_chars))
            continue
        add = len(sent) + (1 if cur else 0)
        if cur and cur_len + add > max_chars:
            out.append(" ".join(cur))
            ov: list[str] = []
            ov_len = 0
            for prev_s in reversed(cur):
                if ov_len + len(prev_s) + 1 > overlap_chars:
                    break
                ov.append(prev_s)
                ov_len += len(prev_s) + 1
            cur = list(reversed(ov))
            cur_len = sum(len(x) for x in cur) + max(0, len(cur) - 1)
        cur.append(sent)
        cur_len += len(sent) + (1 if len(cur) > 1 else 0)
    if cur:
        out.append(" ".join(cur))
    return out


def _split_page_into_units(
    text: str,
    page_num: int,
    section_lookup: dict[tuple[int, str], dict[str, Any]],
    table_limit: int,
) -> list[dict[str, Any]]:
    lines = text.splitlines()
    units: list[dict[str, Any]] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # Atomic Markdown table block (never split mid-row).
        if _is_table_line(stripped) or (
            "|" in stripped and i + 1 < n and _is_table_sep(lines[i + 1].strip())
        ):
            t_lines: list[str] = []
            while i < n and lines[i].strip() and (_is_table_line(lines[i]) or "|" in lines[i]):
                t_lines.append(lines[i].rstrip())
                i += 1
            for t_part in _split_oversized_table(t_lines, table_limit):
                units.append({"kind": "table", "text": t_part, "section": None})
            continue

        # Heading unit (either matching known section title on this page or heading pattern).
        clean_title = _clean_heading_title(stripped)
        matched_sec = section_lookup.get((page_num, clean_title.casefold()))
        if matched_sec is None:
            mh = _match_heading_line(stripped)
            if mh is not None:
                matched_sec = section_lookup.get((page_num, mh[1].casefold()))
                if matched_sec is not None or mh[0] <= 3:
                    units.append({"kind": "heading", "text": stripped, "section": matched_sec})
                    i += 1
                    continue
        else:
            units.append({"kind": "heading", "text": stripped, "section": matched_sec})
            i += 1
            continue

        # Paragraph unit.
        p_lines: list[str] = []
        while i < n:
            cur = lines[i]
            cur_s = cur.strip()
            if not cur_s:
                break
            if _is_table_line(cur_s) or (
                "|" in cur_s and i + 1 < n and _is_table_sep(lines[i + 1].strip())
            ):
                break
            if p_lines:
                c_title = _clean_heading_title(cur_s)
                if (page_num, c_title.casefold()) in section_lookup or _parse_md_heading(cur_s) is not None:
                    break
            p_lines.append(cur.rstrip())
            i += 1
        if p_lines:
            units.append({"kind": "para", "text": "\n".join(p_lines).strip(), "section": None})

    return units


def build_structured_chunks(
    pages: list[dict[str, Any]],
    sections: list[dict[str, Any]] | None = None,
    *,
    filename: str,
    doc_type: str = "document",
    topic: str = "",
    doc_date: str = "",
    counterparty: str = "",
    subject: str = "",
    max_chars: int = 1400,
    overlap_chars: int = 200,
) -> list[dict[str, Any]]:
    """Build structure-aware chunks keeping tables intact and attaching section paths and normalized bboxes."""
    header = _build_chunk_header_safe(
        filename=filename,
        doc_type=doc_type,
        topic=topic,
        doc_date=doc_date,
        counterparty=counterparty,
        subject=subject,
    )
    eff_max = max(200, int(max_chars or 1400))
    eff_overlap = max(0, min(eff_max // 2, int(overlap_chars or 200)))
    table_limit = max(eff_max * 2, 3200)

    sec_list = list(sections or [])
    section_lookup: dict[tuple[int, str], dict[str, Any]] = {}
    for sec in sec_list:
        if not isinstance(sec, dict):
            continue
        p_s = max(1, int(sec.get("page_start", 1) or 1))
        t_cf = _clean_heading_title(str(sec.get("title") or "")).casefold()
        if t_cf:
            section_lookup[(p_s, t_cf)] = sec

    cur_sec_id = ""
    cur_sec_path = ""
    drafts: list[dict[str, Any]] = []
    sec_texts: dict[str, list[str]] = {}
    page_texts: dict[int, str] = {}

    for p in pages:
        p_num = max(1, int(p.get("page_num", 1) or 1))
        raw_page = str(p.get("text") or "").strip()
        page_texts[p_num] = raw_page

        raw_page_blocks = list(p.get("blocks") or [])
        pw = float(p.get("page_width") or 0.0)
        ph = float(p.get("page_height") or 0.0)
        if pw <= 0.0 or ph <= 0.0:
            pw, ph = _infer_page_dims(raw_page_blocks)
        pre_blocks: list[dict[str, Any]] = []
        for blk in raw_page_blocks:
            if not isinstance(blk, dict):
                continue
            bb = _coerce_norm_bbox(blk.get("bbox"), pw, ph)
            if bb:
                pre_blocks.append(
                    {
                        "text": str(blk.get("text") or ""),
                        "bbox": bb,
                        "_tokens": _norm_text_tokens(str(blk.get("text") or "")),
                    }
                )

        if not raw_page:
            drafts.append(
                {
                    "page_num": p_num,
                    "chunk_idx": 1,
                    "text": "(пустая страница)",
                    "section_id": "",
                    "section_path": "",
                    "bbox": [],
                    "is_empty": True,
                }
            )
            continue

        # Advance active section if a bookmark/font-size section starts on this page without an explicit heading line match.
        page_sections = [
            s for s in sec_list if isinstance(s, dict) and int(s.get("page_start", 0) or 0) == p_num
        ]
        if page_sections and not cur_sec_id:
            first_s = page_sections[0]
            cur_sec_id = str(first_s.get("id") or "")
            cur_sec_path = str(first_s.get("path") or first_s.get("title") or "")

        units = _split_page_into_units(raw_page, p_num, section_lookup, table_limit)
        buf_parts: list[str] = []
        buf_len = 0
        c_idx = 1

        def _flush_buf() -> None:
            nonlocal buf_parts, buf_len, c_idx
            if not buf_parts:
                return
            chunk_txt = "\n\n".join(buf_parts).strip()
            if chunk_txt:
                bbox = _match_block_bbox(chunk_txt, pre_blocks)
                drafts.append(
                    {
                        "page_num": p_num,
                        "chunk_idx": c_idx,
                        "text": chunk_txt,
                        "section_id": cur_sec_id,
                        "section_path": cur_sec_path,
                        "bbox": bbox,
                        "is_empty": False,
                    }
                )
                if cur_sec_id:
                    sec_texts.setdefault(cur_sec_id, []).append(chunk_txt)
                c_idx += 1
            buf_parts = []
            buf_len = 0

        for unit in units:
            kind = unit["kind"]
            u_text = unit["text"]
            u_sec = unit.get("section")
            if kind == "heading" and u_sec is not None:
                _flush_buf()
                cur_sec_id = str(u_sec.get("id") or "")
                cur_sec_path = str(u_sec.get("path") or u_sec.get("title") or "")
                buf_parts.append(u_text)
                buf_len = len(u_text)
                continue

            if kind == "table":
                add_len = len(u_text) + (2 if buf_parts else 0)
                if buf_parts and buf_len + add_len > eff_max:
                    _flush_buf()
                if len(u_text) > eff_max:
                    _flush_buf()
                    bbox = _match_block_bbox(u_text, pre_blocks)
                    drafts.append(
                        {
                            "page_num": p_num,
                            "chunk_idx": c_idx,
                            "text": u_text,
                            "section_id": cur_sec_id,
                            "section_path": cur_sec_path,
                            "bbox": bbox,
                            "is_empty": False,
                        }
                    )
                    if cur_sec_id:
                        sec_texts.setdefault(cur_sec_id, []).append(u_text)
                    c_idx += 1
                else:
                    buf_parts.append(u_text)
                    buf_len += add_len
                continue

            # Regular heading (unmatched to section list) or paragraph.
            sub_parts = _split_long_paragraph(u_text, eff_max, eff_overlap) if len(u_text) > eff_max else [u_text]
            for sp in sub_parts:
                add_len = len(sp) + (2 if buf_parts else 0)
                if buf_parts and buf_len + add_len > eff_max:
                    _flush_buf()
                buf_parts.append(sp)
                buf_len += len(sp) + (2 if len(buf_parts) > 1 else 0)

        _flush_buf()

    # Finalize parent_text (logical section context up to 4000 chars) and embed_text.
    sec_joined = {sid: "\n\n".join(parts) for sid, parts in sec_texts.items()}
    chunks: list[dict[str, Any]] = []
    for d in drafts:
        txt = d["text"]
        sid = d["section_id"]
        spath = d["section_path"]
        p_num = d["page_num"]
        if d["is_empty"]:
            parent_text = "(пустая страница)"
        else:
            full_ctx = sec_joined.get(sid) if sid else ""
            if not full_ctx:
                full_ctx = page_texts.get(p_num, txt)
            if len(full_ctx) <= 4000:
                parent_text = full_ctx
            else:
                pos = full_ctx.find(txt[:80])
                if pos < 0:
                    parent_text = full_ctx[:4000]
                else:
                    start = max(0, pos - 1200)
                    end = min(len(full_ctx), start + 4000)
                    start = max(0, end - 4000)
                    parent_text = full_ctx[start:end].strip()

        embed_prefix = f"{header}\nРаздел: {spath}\n{txt}" if spath else f"{header}\n{txt}"
        chunks.append(
            {
                "page_num": p_num,
                "chunk_idx": d["chunk_idx"],
                "header": header,
                "text": txt,
                "parent_text": parent_text,
                "embed_text": embed_prefix,
                "section_id": sid,
                "section_path": spath,
                "bbox": d["bbox"],
            }
        )
    return chunks


def _looks_like_table_text(text: str) -> bool:
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    if len(lines) < 2:
        return False
    pipe_lines = sum(1 for ln in lines if ln.startswith("|") or ln.count("|") >= 2)
    return pipe_lines >= 2 and any(_is_table_sep(ln) for ln in lines)


def pack_context_budget(
    db: Any,
    hits: list[dict[str, Any]],
    *,
    budget_tokens: int = 3000,
) -> dict[str, Any]:
    """Deduplicate, budget-pack, expand matching tables, and attach folder/section/bbox citations."""
    budget = max(1, int(budget_tokens or 3000))
    doc_ids = [str(h.get("doc_id") or "").strip() for h in hits if isinstance(h, dict) and h.get("doc_id")]
    paths_map: dict[str, dict[str, Any]] = {}
    if db is not None and hasattr(db, "get_doc_paths_map") and doc_ids:
        try:
            paths_map = db.get_doc_paths_map(doc_ids) or {}
        except Exception:
            paths_map = {}

    folder_cache: dict[str, str] = {}
    tables_cache: dict[str, list[dict[str, Any]]] = {}
    seen_keys: set[tuple[str, str]] = set()
    packed: list[dict[str, Any]] = []
    used_tokens = 0
    truncated = False

    # Round-robin across distinct doc_ids (preserving rank order inside each pass) for multi-doc breadth.
    groups: dict[str, list[dict[str, Any]]] = {}
    doc_order: list[str] = []
    for h in hits:
        if not isinstance(h, dict):
            continue
        did = str(h.get("doc_id") or "").strip()
        if not did:
            continue
        if did not in groups:
            groups[did] = []
            doc_order.append(did)
        groups[did].append(h)
    ordered_hits: list[dict[str, Any]] = []
    round_idx = 0
    while True:
        added = False
        for did in doc_order:
            if round_idx < len(groups[did]):
                ordered_hits.append(groups[did][round_idx])
                added = True
        if not added:
            break
        round_idx += 1

    for h in ordered_hits:
        did = str(h.get("doc_id") or "").strip()
        p_num = max(1, int(h.get("page_num") or 1))
        sec_id = str(h.get("section_id") or "").strip()
        sec_path = str(h.get("section_path") or "").strip()
        dedup_key = (did, sec_id if sec_id else f"p:{p_num}")
        if dedup_key in seen_keys:
            continue

        raw_text = str(h.get("text") or h.get("chunk_text") or h.get("parent_text") or h.get("snippet") or "").strip()
        t_idx = max(0, int(h.get("table_idx") or 0))
        if (t_idx > 0 or _looks_like_table_text(raw_text)) and db is not None and hasattr(db, "get_tables"):
            if did not in tables_cache:
                try:
                    tables_cache[did] = list(db.get_tables(did) or [])
                except Exception:
                    tables_cache[did] = []
            page_tables = [t for t in tables_cache[did] if int(t.get("page_num") or 0) == p_num]
            matched_table = None
            if t_idx > 0:
                matched_table = next((t for t in page_tables if int(t.get("table_idx") or 0) == t_idx), None)
            elif page_tables:
                matched_table = page_tables[0]
            if matched_table:
                tbl_md = str(matched_table.get("markdown") or "").strip()
                if tbl_md and len(tbl_md) > len(raw_text):
                    candidate_toks = _estimate_tokens(tbl_md)
                    if used_tokens + candidate_toks <= budget:
                        raw_text = tbl_md
                        t_idx = max(t_idx, int(matched_table.get("table_idx") or 0))

        item_tokens = _estimate_tokens(raw_text)
        if used_tokens + item_tokens > budget:
            truncated = True
            if budget - used_tokens < 40:
                break
            continue

        meta = paths_map.get(did, {})
        topic = str(h.get("topic") or meta.get("topic") or "").strip()
        folder_ctx = str(h.get("folder_context") or "").strip()
        if not folder_ctx and topic and db is not None and hasattr(db, "get_folder_context_chain"):
            if topic not in folder_cache:
                try:
                    folder_cache[topic] = str(db.get_folder_context_chain(topic) or "")
                except Exception:
                    folder_cache[topic] = ""
            folder_ctx = folder_cache[topic]

        raw_bb = h.get("bbox")
        clean_bb = (
            _norm_bbox(raw_bb[0], raw_bb[1], raw_bb[2], raw_bb[3])
            if isinstance(raw_bb, (list, tuple)) and len(raw_bb) == 4
            else []
        )
        seen_keys.add(dedup_key)
        used_tokens += item_tokens
        packed.append(
            {
                "doc_id": did,
                "page_num": p_num,
                "table_idx": t_idx,
                "text": raw_text,
                "tokens": item_tokens,
                "folder_context": folder_ctx,
                "section_id": sec_id,
                "section_path": sec_path,
                "bbox": clean_bb,
                "ev": build_compact_evidence(
                    doc_id=did,
                    page_num=p_num,
                    table_idx=t_idx,
                    quote=raw_text,
                    bbox=clean_bb or None,
                ),
            }
        )

    return {
        "items": packed,
        "used_tokens": used_tokens,
        "budget_tokens": budget,
        "truncated": truncated,
    }


def plan_document_read(
    doc_id: str,
    sections: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    question: str,
    *,
    max_chunk_tokens: int = 2000,
) -> dict[str, Any]:
    """Group ordered chunks into section-aligned reading windows ranked by relevance to a question."""
    _ = sections
    limit_tok = max(100, int(max_chunk_tokens or 2000))
    q_tokens = _norm_text_tokens(question)

    windows: list[dict[str, Any]] = []
    cur_chunks: list[tuple[int, dict[str, Any]]] = []
    cur_toks = 0
    cur_sid = ""

    def _flush() -> None:
        nonlocal cur_chunks, cur_toks, cur_sid
        if not cur_chunks:
            return
        first_c = cur_chunks[0][1]
        p_start = min(max(1, int(c.get("page_num") or 1)) for _, c in cur_chunks)
        p_end = max(max(1, int(c.get("page_num") or 1)) for _, c in cur_chunks)
        sid = str(first_c.get("section_id") or "")
        spath = str(first_c.get("section_path") or "")
        joined = " ".join(str(c.get("text") or "") for _, c in cur_chunks)
        body_toks = _norm_text_tokens(joined)
        path_toks = _norm_text_tokens(spath)
        if q_tokens:
            overlap = len(q_tokens & body_toks)
            path_overlap = len(q_tokens & path_toks)
            rel = round((overlap + 0.5 * path_overlap) / len(q_tokens), 4)
        else:
            rel = 0.0
        windows.append(
            {
                "plan_idx": len(windows),
                "section_id": sid,
                "section_path": spath,
                "page_start": p_start,
                "page_end": p_end,
                "chunk_indices": [g_idx for g_idx, _ in cur_chunks],
                "tokens": cur_toks,
                "relevance_score": rel,
            }
        )
        cur_chunks = []
        cur_toks = 0
        cur_sid = ""

    for g_idx, ch in enumerate(chunks):
        if not isinstance(ch, dict):
            continue
        c_toks = _estimate_tokens(str(ch.get("text") or ""))
        sid = str(ch.get("section_id") or "")
        if cur_chunks and ((sid != cur_sid) or (cur_toks + c_toks > limit_tok)):
            _flush()
        cur_chunks.append((g_idx, ch))
        cur_toks += c_toks
        cur_sid = sid
    _flush()

    total_tokens = sum(w["tokens"] for w in windows)
    windows.sort(key=lambda w: (-w["relevance_score"], w["plan_idx"]))
    return {
        "doc_id": doc_id,
        "question": question,
        "total_windows": len(windows),
        "total_tokens": total_tokens,
        "windows": windows,
    }


def extract_pdf_exhibits(
    pdf_path: Path,
    *,
    max_pages: int = 50,
    max_exhibits: int = 30,
    min_px: int = 120,
    password: str = "",
    pdfium_lock: threading.Lock | None = None,
) -> list[dict[str, Any]]:
    """Extract non-backdrop embedded image exhibits from a PDF under _PDFIUM_LOCK."""
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_c

    exhibits: list[dict[str, Any]] = []
    lock = _resolve_pdfium_lock(pdfium_lock)
    with lock:
        doc = pdfium.PdfDocument(str(pdf_path), password=password or None)
        try:
            n_pages = min(len(doc), max(1, int(max_pages)))
            for p_idx in range(n_pages):
                if len(exhibits) >= max_exhibits:
                    break
                p_num = p_idx + 1
                page = doc[p_idx]
                tp = None
                try:
                    pw, ph = page.get_size()
                    pw = float(pw or 0.0)
                    ph = float(ph or 0.0)
                    if pw <= 0.0 or ph <= 0.0:
                        continue
                    tp = page.get_textpage()
                    native_len = len(str(tp.get_text_range() or "").strip())
                    img_idx = 0
                    for obj in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE]):
                        if len(exhibits) >= max_exhibits:
                            break
                        try:
                            w_c = ctypes.c_uint(0)
                            h_c = ctypes.c_uint(0)
                            width = 0
                            height = 0
                            if pdfium_c.FPDFImageObj_GetImagePixelSize(
                                obj.raw, ctypes.byref(w_c), ctypes.byref(h_c)
                            ):
                                width = int(w_c.value)
                                height = int(h_c.value)
                            else:
                                meta = pdfium_c.FPDF_IMAGEOBJ_METADATA()
                                if pdfium_c.FPDFImageObj_GetImageMetadata(
                                    obj.raw, page.raw, ctypes.byref(meta)
                                ):
                                    width = int(meta.width)
                                    height = int(meta.height)
                            if width < min_px or height < min_px:
                                continue
                            left, bottom, right, top = obj.get_bounds()
                            bbox = _norm_bbox(
                                left / pw,
                                (ph - top) / ph,
                                right / pw,
                                (ph - bottom) / ph,
                            )
                            area_ratio = max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])
                            if area_ratio > 0.92 and native_len < 30:
                                continue
                            img_idx += 1
                            exhibits.append(
                                {
                                    "exhibit_id": f"ex_{p_num}_{img_idx}",
                                    "page_num": p_num,
                                    "width": width,
                                    "height": height,
                                    "bbox": bbox,
                                }
                            )
                        except Exception:
                            continue
                finally:
                    if tp is not None:
                        try:
                            tp.close()
                        except Exception:
                            pass
                    try:
                        page.close()
                    except Exception:
                        pass
        finally:
            try:
                doc.close()
            except Exception:
                pass
    return exhibits
