"""PDF page operations (rotate, split, merge/duplex interleave) and searchable PDF text-layer writeback.

IMPORTANT: Never pass paths inside ``data/originals/`` to mutating calls. Callers must operate on
``data/archive/`` copies (or explicit temporary output paths) only.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

_FALLBACK_PDFIUM_LOCK = threading.Lock()
_VALID_ROTATIONS = frozenset({90, 180, 270})

_COMPACT_FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Verdana.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "C:/Windows/Fonts/verdana.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/calibri.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
)
_UNICODE_WIDE_FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
    "C:/Windows/Fonts/arialuni.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/malgun.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)


def _resolve_pdfium_lock(pdfium_lock: threading.Lock | None) -> threading.Lock:
    if pdfium_lock is not None:
        return pdfium_lock
    try:
        from .parser import _PDFIUM_LOCK

        return _PDFIUM_LOCK
    except Exception:
        return _FALLBACK_PDFIUM_LOCK


def _make_temp_pdf_path(dst_path: Path) -> Path:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst_path.stem}.", suffix=".tmp.pdf", dir=str(dst_path.parent))
    os.close(fd)
    return Path(tmp_name)


def _save_and_close_atomic(doc: Any, dst_path: Path) -> None:
    tmp_path = _make_temp_pdf_path(dst_path)
    try:
        doc.save(str(tmp_path))
    except Exception:
        try:
            doc.close()
        except Exception:
            pass
        tmp_path.unlink(missing_ok=True)
        raise
    try:
        doc.close()
    except Exception:
        pass
    os.replace(tmp_path, dst_path)


def _needs_wide_unicode_font(text: str) -> bool:
    for ch in text:
        cp = ord(ch)
        if cp <= 0x052F:
            continue
        # Only use wide Arial Unicode for non-Latin/non-Cyrillic/non-Greek scripts
        # (Hebrew/Arabic/Syriac, Indic/SE-Asian, Hangul, CJK); never math/arrow symbols (e.g. '∞').
        if (
            0x0590 <= cp <= 0x077F
            or 0x0900 <= cp <= 0x17FF
            or 0x3040 <= cp <= 0x30FF
            or 0x3400 <= cp <= 0x4DBF
            or 0x4E00 <= cp <= 0x9FFF
            or 0xAC00 <= cp <= 0xD7AF
            or 0xF900 <= cp <= 0xFAFF
            or 0x20000 <= cp <= 0x2FFFF
        ):
            return True
    return False


def _pick_ttf_font(all_text: str) -> tuple[str | None, bool]:
    """Return (ttf_path, needs_wide_unicode). None means fall back to Type1 Helvetica."""
    wide = _needs_wide_unicode_font(all_text)
    if wide:
        for cand in _UNICODE_WIDE_FONT_CANDIDATES:
            if Path(cand).is_file():
                return cand, True
    for cand in _COMPACT_FONT_CANDIDATES:
        if Path(cand).is_file():
            return cand, wide
    for cand in _UNICODE_WIDE_FONT_CANDIDATES:
        if Path(cand).is_file():
            return cand, True
    return None, wide


def _clean_layer_text(raw: str) -> str:
    txt = str(raw or "").replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    cleaned = "".join(ch if (ord(ch) >= 32 or ch == "\t") else " " for ch in txt)
    return " ".join(cleaned.split())


def rotate_pdf_pages(
    pdf_path: Path,
    rotations: dict[int, int],
    out_path: Path | None = None,
    *,
    pdfium_lock: threading.Lock | None = None,
) -> dict[str, Any]:
    """Rotate 1-indexed pages by angles in {90, 180, 270} and save atomically.

    Pass only ``data/archive/`` (or explicit scratch) paths — never ``data/originals/``.
    """
    import pypdfium2 as pdfium

    src = Path(pdf_path)
    target = Path(out_path) if out_path is not None else src
    if not rotations:
        raise ValueError("rotations must be non-empty")

    norm_rot: dict[int, int] = {}
    for k, v in rotations.items():
        p_num = int(k)
        angle = int(v)
        if angle not in _VALID_ROTATIONS:
            raise ValueError(f"Invalid rotation angle {angle}; expected one of 90, 180, 270")
        norm_rot[p_num] = angle

    lock = _resolve_pdfium_lock(pdfium_lock)
    with lock:
        doc = pdfium.PdfDocument(str(src))
        n_pages = len(doc)
        applied: list[int] = []
        closed = False
        try:
            for p_num, angle in norm_rot.items():
                if p_num < 1 or p_num > n_pages:
                    raise ValueError(f"Page {p_num} out of range 1..{n_pages}")
            for p_num, angle in norm_rot.items():
                page = doc[p_num - 1]
                try:
                    cur = int(page.get_rotation() or 0)
                    page.set_rotation((cur + angle) % 360)
                    applied.append(p_num)
                finally:
                    try:
                        page.close()
                    except Exception:
                        pass
            closed = True
            _save_and_close_atomic(doc, target)
        finally:
            if not closed:
                try:
                    doc.close()
                except Exception:
                    pass

    return {
        "ok": True,
        "rotated_pages": sorted(applied),
        "page_count": n_pages,
        "out_path": str(target),
    }


def _is_blank_page(page: Any) -> bool:
    bitmap = page.render(scale=0.5, grayscale=True)
    pil_img = bitmap.to_pil()
    try:
        gray = pil_img.convert("L")
        lo, hi = gray.getextrema()
        if (hi - lo) < 8:
            return True
        hist = gray.histogram()
        dark_pixels = sum(hist[:200])
        return dark_pixels < 50
    finally:
        try:
            pil_img.close()
        except Exception:
            pass


def split_pdf_document(
    pdf_path: Path,
    out_dir: Path,
    *,
    ranges: list[tuple[int, int]] | None = None,
    auto_blank_split: bool = False,
    pdfium_lock: threading.Lock | None = None,
) -> list[Path]:
    """Split a PDF by explicit 1-indexed inclusive ranges or blank separator pages."""
    import pypdfium2 as pdfium

    src_path = Path(pdf_path)
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []

    lock = _resolve_pdfium_lock(pdfium_lock)
    with lock:
        src = pdfium.PdfDocument(str(src_path))
        try:
            n_pages = len(src)
            groups: list[list[int]] = []
            if ranges:
                for start, end in ranges:
                    s_i = int(start)
                    e_i = int(end)
                    if s_i < 1 or e_i > n_pages or s_i > e_i:
                        raise ValueError(f"Invalid page range ({s_i}, {e_i}) for {n_pages}-page PDF")
                    groups.append(list(range(s_i - 1, e_i)))
            elif auto_blank_split:
                cur_group: list[int] = []
                for idx in range(n_pages):
                    page = src[idx]
                    try:
                        blank = _is_blank_page(page)
                    finally:
                        try:
                            page.close()
                        except Exception:
                            pass
                    if blank:
                        if cur_group:
                            groups.append(cur_group)
                            cur_group = []
                    else:
                        cur_group.append(idx)
                if cur_group:
                    groups.append(cur_group)
            else:
                raise ValueError("Provide either ranges or auto_blank_split=True")

            for part_idx, page_indices in enumerate(groups, start=1):
                dst_path = target_dir / f"part_{part_idx:02d}.pdf"
                dst = pdfium.PdfDocument.new()
                dst.import_pages(src, pages=page_indices)
                _save_and_close_atomic(dst, dst_path)
                outputs.append(dst_path)
        finally:
            try:
                src.close()
            except Exception:
                pass
    return outputs


def merge_pdf_documents(
    pdf_paths: list[Path],
    out_path: Path,
    *,
    duplex_interleave: bool = False,
    reverse_back: bool = False,
    pdfium_lock: threading.Lock | None = None,
) -> dict[str, Any]:
    """Merge PDFs sequentially or interleave front/back duplex scans into out_path atomically."""
    import pypdfium2 as pdfium

    inputs = [Path(p) for p in pdf_paths]
    if not inputs:
        raise ValueError("pdf_paths must be non-empty")
    if duplex_interleave and len(inputs) != 2:
        raise ValueError("duplex_interleave requires exactly 2 PDF paths (front, back)")

    target = Path(out_path)
    total_pages = 0
    lock = _resolve_pdfium_lock(pdfium_lock)
    with lock:
        dst = pdfium.PdfDocument.new()
        closed_dst = False
        try:
            if duplex_interleave:
                front = pdfium.PdfDocument(str(inputs[0]))
                back = pdfium.PdfDocument(str(inputs[1]))
                try:
                    f_idxs = list(range(len(front)))
                    b_idxs = list(reversed(range(len(back)))) if reverse_back else list(range(len(back)))
                    n_max = max(len(f_idxs), len(b_idxs))
                    for i in range(n_max):
                        if i < len(f_idxs):
                            dst.import_pages(front, pages=[f_idxs[i]])
                        if i < len(b_idxs):
                            dst.import_pages(back, pages=[b_idxs[i]])
                finally:
                    try:
                        front.close()
                    except Exception:
                        pass
                    try:
                        back.close()
                    except Exception:
                        pass
            else:
                for p in inputs:
                    src = pdfium.PdfDocument(str(p))
                    try:
                        dst.import_pages(src)
                    finally:
                        try:
                            src.close()
                        except Exception:
                            pass
            total_pages = len(dst)
            closed_dst = True
            _save_and_close_atomic(dst, target)
        finally:
            if not closed_dst:
                try:
                    dst.close()
                except Exception:
                    pass

    return {
        "ok": True,
        "out_path": str(target),
        "page_count": total_pages,
        "input_count": len(inputs),
        "duplex_interleave": bool(duplex_interleave),
    }


def _count_pdf_chars_locked(pdf_path: Path) -> int:
    import pypdfium2 as pdfium

    total = 0
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        for idx in range(len(doc)):
            page = doc[idx]
            tp = None
            try:
                tp = page.get_textpage()
                total += len(str(tp.get_text_range() or "").strip())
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
    return total


def _add_invisible_text_obj(
    pdfium_c: Any,
    doc_raw: Any,
    page_raw: Any,
    font: Any,
    text: str,
    x: float,
    y: float,
    font_size: float,
) -> bool:
    clean = _clean_layer_text(text)
    if not clean:
        return False
    obj = pdfium_c.FPDFPageObj_CreateTextObj(doc_raw, font, float(font_size))
    if not obj:
        return False
    raw_u16 = (clean + "\x00").encode("utf-16le")
    u16_buf = (ctypes.c_ushort * (len(raw_u16) // 2)).from_buffer_copy(raw_u16)
    if not pdfium_c.FPDFText_SetText(obj, u16_buf):
        pdfium_c.FPDFPageObj_Destroy(obj)
        return False
    pdfium_c.FPDFTextObj_SetTextRenderMode(obj, pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE)
    pdfium_c.FPDFPageObj_Transform(obj, 1.0, 0.0, 0.0, 1.0, float(x), float(y))
    pdfium_c.FPDFPage_InsertObject(page_raw, obj)
    return True


def write_searchable_pdf(
    src_pdf: Path,
    pages_data: list[dict[str, Any]],
    dst_pdf: Path,
    *,
    use_ocrmypdf: bool = True,
    pdfium_lock: threading.Lock | None = None,
) -> dict[str, Any]:
    """Write an invisible searchable text layer to dst_pdf (never pass data/originals/ as dst_pdf)."""
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_c

    src = Path(src_pdf)
    dst = Path(dst_pdf)
    dst.parent.mkdir(parents=True, exist_ok=True)
    lock = _resolve_pdfium_lock(pdfium_lock)

    # Skip ocrmypdf when pages already carry curated VLM or user transcriptions so they are embedded verbatim.
    has_curated_text = any(
        isinstance(p, dict)
        and str(p.get("text_source") or "") in {"vlm_agent", "user_edit"}
        and str(p.get("text") or "").strip()
        for p in pages_data
    )

    # Prefer ocrmypdf when installed, enabled, and no curated VLM/user text would be overwritten.
    if use_ocrmypdf and not has_curated_text and shutil.which("ocrmypdf"):
        tmp_out = _make_temp_pdf_path(dst)
        try:
            proc = subprocess.run(
                ["ocrmypdf", "--skip-text", "--output-type", "pdf", str(src), str(tmp_out)],
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
            if proc.returncode == 0 and tmp_out.is_file():
                with lock:
                    verified = _count_pdf_chars_locked(tmp_out)
                if verified > 0:
                    os.replace(tmp_out, dst)
                    return {
                        "ok": True,
                        "backend": "ocrmypdf",
                        "pages_layered": len(pages_data),
                        "verified_chars": verified,
                        "size_bytes": dst.stat().st_size,
                    }
        except Exception:
            pass
        finally:
            if tmp_out.exists():
                tmp_out.unlink(missing_ok=True)

    # Pure pypdfium2 invisible text-layer injection.
    pages_by_num: dict[int, dict[str, Any]] = {}
    all_text_parts: list[str] = []
    for idx, pdata in enumerate(pages_data):
        if not isinstance(pdata, dict):
            continue
        p_num = int(pdata.get("page_num", idx + 1) or (idx + 1))
        pages_by_num[p_num] = pdata
        blocks = pdata.get("blocks") or []
        if blocks:
            for b in blocks:
                if isinstance(b, dict) and b.get("text"):
                    all_text_parts.append(str(b["text"]))
        elif pdata.get("text"):
            all_text_parts.append(str(pdata["text"]))

    font_path, _wide = _pick_ttf_font("\n".join(all_text_parts))
    pages_layered = 0
    font_label = Path(font_path).name if font_path else "Helvetica"

    with lock:
        doc = pdfium.PdfDocument(str(src))
        font = None
        font_buf = None
        closed_doc = False
        try:
            if font_path:
                raw_font = Path(font_path).read_bytes()
                font_buf = (ctypes.c_ubyte * len(raw_font)).from_buffer_copy(raw_font)
                font = pdfium_c.FPDFText_LoadFont(
                    doc.raw,
                    font_buf,
                    len(raw_font),
                    pdfium_c.FPDF_FONT_TRUETYPE,
                    True,
                )
            if not font:
                font = pdfium_c.FPDFText_LoadStandardFont(doc.raw, b"Helvetica")
                font_label = "Helvetica"
            if not font:
                raise RuntimeError("Failed to load PDF font for invisible text layer")

            n_pages = len(doc)
            for p_idx in range(n_pages):
                p_num = p_idx + 1
                pdata = pages_by_num.get(p_num)
                if not pdata:
                    continue
                page = doc[p_idx]
                added_any = False
                try:
                    pw, ph = page.get_size()
                    pw = max(1.0, float(pw or 595.0))
                    ph = max(1.0, float(ph or 842.0))
                    blocks = [b for b in (pdata.get("blocks") or []) if isinstance(b, dict) and str(b.get("text") or "").strip()]
                    if blocks:
                        for b in blocks:
                            txt = str(b.get("text") or "").strip()
                            raw_bb = b.get("bbox")
                            if isinstance(raw_bb, (list, tuple)) and len(raw_bb) == 4:
                                x0 = max(0.0, min(1.0, float(raw_bb[0])))
                                y0 = max(0.0, min(1.0, float(raw_bb[1])))
                                y1 = max(y0, min(1.0, float(raw_bb[3])))
                                x = max(2.0, min(pw - 4.0, x0 * pw))
                                y = max(2.0, min(ph - 4.0, (1.0 - y1) * ph))
                                h_pt = max(4.0, (y1 - y0) * ph * 0.8)
                                fs = max(4.0, min(72.0, h_pt))
                            else:
                                x = 18.0
                                y = ph * 0.5
                                fs = 10.0
                            if _add_invisible_text_obj(pdfium_c, doc.raw, page.raw, font, txt, x, y, fs):
                                added_any = True
                    else:
                        lines = [ln.strip() for ln in str(pdata.get("text") or "").splitlines() if ln.strip()]
                        if lines:
                            top_y = ph * 0.96
                            bottom_y = ph * 0.04
                            step = (top_y - bottom_y) / max(1, len(lines))
                            fs = max(4.0, min(12.0, step * 0.85))
                            for l_idx, ln in enumerate(lines):
                                y = max(2.0, min(ph - 4.0, top_y - (l_idx + 1) * step))
                                if _add_invisible_text_obj(pdfium_c, doc.raw, page.raw, font, ln, 18.0, y, fs):
                                    added_any = True
                    if added_any:
                        pdfium_c.FPDFPage_GenerateContent(page.raw)
                        pages_layered += 1
                finally:
                    try:
                        page.close()
                    except Exception:
                        pass

            if font:
                pdfium_c.FPDFFont_Close(font)
                font = None
            closed_doc = True
            _save_and_close_atomic(doc, dst)
        finally:
            if font:
                try:
                    pdfium_c.FPDFFont_Close(font)
                except Exception:
                    pass
            if not closed_doc:
                try:
                    doc.close()
                except Exception:
                    pass
            _ = font_buf

        verified_chars = _count_pdf_chars_locked(dst)

    return {
        "ok": verified_chars > 0 or pages_layered == 0,
        "backend": "pypdfium2",
        "font_used": font_label,
        "pages_layered": pages_layered,
        "verified_chars": verified_chars,
        "size_bytes": dst.stat().st_size,
    }
