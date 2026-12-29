"""OCR text quality scoring, repetition-loop detection, native PDF block extraction, and macOS Vision OCR."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import json
from collections import Counter
from pathlib import Path
from typing import Any

from .logging_utils import log_stage

_FALLBACK_PDFIUM_LOCK = threading.Lock()
_VISION_COMPILE_LOCK = threading.Lock()

_MOJIBAKE_RE = re.compile(
    r"(?:Ã[\x80-\xbf]|Ä[\x80-\xbf]|Å[\x80-\xbf]|Ð[\x80-\xbf\s]|Ñ[\x80-\xbf\s]|â€[\x80-\xbf]|Â[\xa0-\xbf])"
)
_GARBLED_CHARS = frozenset("\ufffd□■▪▫")
_WORD_RE = re.compile(r"\w+", re.UNICODE)
_ALLOWED_SINGLE_ASCII = frozenset("aAiI0123456789")
_SINGLE_ASCII_LETTER_RE = re.compile(r"^[A-Za-z]$")

_DEFAULT_VISION_LANGS = ["en-US", "ru-RU", "de-DE", "fr-FR", "es-ES"]
_VISION_BINARY_NAME = "apple_vision_ocr_v2"
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")

_VISION_SWIFT_SOURCE = r"""
import Foundation
import Vision
import ImageIO

guard CommandLine.arguments.count >= 2 else {
    fputs("missing_args\n", stderr)
    exit(2)
}

let imgPath = CommandLine.arguments[1]
let langs: [String]
if CommandLine.arguments.count >= 3 && !CommandLine.arguments[2].isEmpty {
    langs = CommandLine.arguments[2]
        .split(separator: ",")
        .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
        .filter { !$0.isEmpty }
} else {
    langs = ["en-US", "ru-RU", "de-DE", "fr-FR", "es-ES"]
}

let allFrames = CommandLine.arguments.count >= 4 && CommandLine.arguments[3] == "--all-frames"
var maxFrames = 100
if allFrames && CommandLine.arguments.count >= 5, let parsedMax = Int(CommandLine.arguments[4]), parsedMax > 0 {
    maxFrames = parsedMax
}

func recognizeFrame(_ cgImage: CGImage, langs: [String]) throws -> [[String: Any]] {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    request.recognitionLanguages = langs

    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    try handler.perform([request])

    var blocks: [[String: Any]] = []
    if let observations = request.results {
        for obs in observations {
            guard let top = obs.topCandidates(1).first else { continue }
            let text = top.string.trimmingCharacters(in: .whitespacesAndNewlines)
            if text.isEmpty { continue }
            let bb = obs.boundingBox
            let x0 = max(0.0, min(1.0, Double(bb.minX)))
            let y0 = max(0.0, min(1.0, 1.0 - Double(bb.maxY)))
            let x1 = max(x0, min(1.0, Double(bb.maxX)))
            let y1 = max(y0, min(1.0, 1.0 - Double(bb.minY)))
            blocks.append([
                "text": text,
                "bbox": [
                    (x0 * 10000.0).rounded() / 10000.0,
                    (y0 * 10000.0).rounded() / 10000.0,
                    (x1 * 10000.0).rounded() / 10000.0,
                    (y1 * 10000.0).rounded() / 10000.0,
                ],
                "confidence": (Double(top.confidence) * 10000.0).rounded() / 10000.0,
            ])
        }
    }

    blocks.sort { a, b in
        let ab = a["bbox"] as! [Double]
        let bb = b["bbox"] as! [Double]
        let ay = ab[1]
        let by = bb[1]
        if abs(ay - by) < 0.015 {
            return ab[0] < bb[0]
        }
        return ay < by
    }
    return blocks
}

let url = URL(fileURLWithPath: imgPath)
guard let src = CGImageSourceCreateWithURL(url as CFURL, nil) else {
    fputs("image_load_failed\n", stderr)
    exit(3)
}

if allFrames {
    let totalCount = CGImageSourceGetCount(src)
    if totalCount <= 0 {
        fputs("image_load_failed\n", stderr)
        exit(3)
    }
    let limit = min(totalCount, maxFrames)
    var framesArray: [[[String: Any]]] = []
    for idx in 0..<limit {
        guard let cgImage = CGImageSourceCreateImageAtIndex(src, idx, nil) else {
            framesArray.append([])
            continue
        }
        do {
            let blocks = try recognizeFrame(cgImage, langs: langs)
            framesArray.append(blocks)
        } catch {
            fputs("vision_perform_failed\n", stderr)
            exit(4)
        }
    }
    let payload: [String: Any] = [
        "total_frames": totalCount,
        "frames": framesArray,
    ]
    do {
        let data = try JSONSerialization.data(withJSONObject: payload, options: [])
        if let jsonStr = String(data: data, encoding: .utf8) {
            print(jsonStr)
        } else {
            print("{\"total_frames\":0,\"frames\":[]}")
        }
    } catch {
        fputs("json_encode_failed\n", stderr)
        exit(5)
    }
} else {
    guard let cgImage = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
        fputs("image_load_failed\n", stderr)
        exit(3)
    }
    let blocks: [[String: Any]]
    do {
        blocks = try recognizeFrame(cgImage, langs: langs)
    } catch {
        fputs("vision_perform_failed\n", stderr)
        exit(4)
    }
    do {
        let data = try JSONSerialization.data(withJSONObject: blocks, options: [])
        if let jsonStr = String(data: data, encoding: .utf8) {
            print(jsonStr)
        } else {
            print("[]")
        }
    } catch {
        fputs("json_encode_failed\n", stderr)
        exit(5)
    }
}
"""


def _resolve_pdfium_lock(pdfium_lock: threading.Lock | None) -> threading.Lock:
    if pdfium_lock is not None:
        return pdfium_lock
    try:
        from .parser import _PDFIUM_LOCK

        return _PDFIUM_LOCK
    except Exception:
        return _FALLBACK_PDFIUM_LOCK


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _norm_bbox(x0: float, y0: float, x1: float, y1: float) -> list[float]:
    nx0 = _clamp01(min(x0, x1))
    ny0 = _clamp01(min(y0, y1))
    nx1 = _clamp01(max(x0, x1))
    ny1 = _clamp01(max(y0, y1))
    return [round(nx0, 4), round(ny0, 4), round(nx1, 4), round(ny1, 4)]


def _default_vision_cache_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "models" / "vision_cache"


def detect_ocr_repetition_loop(text: str) -> tuple[bool, str]:
    """Detect degenerate OCR repetition loops (repeated lines or consecutive n-grams)."""
    raw = str(text or "")
    if not raw.strip():
        return False, ""

    all_norm_lines: list[str] = []
    consec_count = 0
    prev_line = ""
    for line in raw.splitlines():
        norm = " ".join(line.casefold().split())
        if not norm:
            continue
        all_norm_lines.append(norm)
        if len(norm) >= 4:
            if norm == prev_line:
                consec_count += 1
                if consec_count >= 5:
                    return True, "repeated_line_loop"
            else:
                prev_line = norm
                consec_count = 1
        else:
            prev_line = ""
            consec_count = 0

    if len(all_norm_lines) >= 8:
        counts = Counter(ln for ln in all_norm_lines if len(ln) >= 4)
        if counts:
            max_count = max(counts.values())
            if (max_count / len(all_norm_lines)) > 0.40:
                return True, "repeated_line_loop"

    tokens = _WORD_RE.findall(raw.casefold())
    n_tok = len(tokens)
    for n in (3, 4, 5, 6):
        span = 8 * n
        if n_tok < span:
            continue
        limit = n_tok - span
        i = 0
        while i <= limit:
            if tokens[i] == tokens[i + n]:
                gram = tokens[i : i + n]
                matched = 1
                pos = i + n
                while pos + n <= n_tok and tokens[pos : pos + n] == gram:
                    matched += 1
                    if matched >= 8:
                        return True, "repeated_ngram_loop"
                    pos += n
                i = pos if matched > 1 else i + 1
            else:
                i += 1

    return False, ""


def has_markdown_pipe_table(text: str) -> bool:
    """Return True if text contains a valid Markdown pipe table (header, >=2-col separator, >=1 data row)."""
    raw = str(text or "")
    if "|" not in raw or "-" not in raw:
        return False
    lines = raw.splitlines()
    n = len(lines)
    for i in range(n - 2):
        hdr = lines[i].strip()
        if "|" not in hdr:
            continue
        sep = lines[i + 1]
        if not _MD_TABLE_SEP_RE.match(sep):
            continue
        sep_cells = [c.strip() for c in sep.strip().strip("|").split("|") if c.strip()]
        if len(sep_cells) < 2:
            continue
        data = lines[i + 2].strip()
        if "|" in data and not _MD_TABLE_SEP_RE.match(data):
            return True
    return False


def _strip_markdown_table_syntax(text: str) -> str:
    """Strip Markdown pipe-table separator rows and replace pipe delimiters with spaces."""
    out_lines: list[str] = []
    for ln in str(text or "").splitlines():
        if _MD_TABLE_SEP_RE.match(ln):
            continue
        out_lines.append(ln.replace("|", " "))
    return "\n".join(out_lines)


def text_quality_score(text: str) -> float:
    """Return a deterministic 0.0..100.0 quality score for extracted or OCR text."""
    raw = str(text or "")
    if not raw.strip():
        return 0.0

    scored_text = _strip_markdown_table_syntax(raw) if has_markdown_pipe_table(raw) else raw
    non_ws = [ch for ch in scored_text if not ch.isspace()]
    n_nws = len(non_ws)
    if n_nws == 0:
        return 0.0

    alnum_count = sum(1 for ch in non_ws if ch.isalnum())
    alnum_ratio = alnum_count / n_nws

    # Valid alphanumeric base (0..65)
    score = min(1.0, alnum_ratio / 0.80) * 65.0

    # Word structure density (0..35)
    words = _WORD_RE.findall(scored_text)
    ws_tokens = [tok for tok in scored_text.split() if tok]
    if ws_tokens:
        multi_words = sum(1 for w in words if len(w) >= 2)
        word_density = min(1.0, (multi_words / max(1, len(ws_tokens))) / 0.70)
        score += word_density * 35.0
    elif words:
        score += 15.0

    # Mojibake penalty
    raw_nws_count = max(1, sum(1 for ch in raw if not ch.isspace()))
    mojibake_hits = len(_MOJIBAKE_RE.findall(raw))
    if mojibake_hits:
        mojibake_ratio = mojibake_hits / max(1.0, raw_nws_count / 2.0)
        score -= min(55.0, mojibake_hits * 4.5 + mojibake_ratio * 45.0)

    # Garbled / control-character penalty
    garbled = sum(1 for ch in raw if ch in _GARBLED_CHARS)
    ctrl = sum(1 for ch in raw if ord(ch) < 32 and ch not in "\n\r\t")
    if garbled or ctrl:
        bad_ratio = (garbled + ctrl) / max(1, raw_nws_count)
        score -= min(65.0, (garbled + ctrl) * 3.0 + bad_ratio * 80.0)

    # Isolated 1-char ASCII noise penalty (ignore digits, a/A/I, punctuation-only tokens)
    if len(ws_tokens) >= 4:
        noise_singles = sum(
            1
            for tok in ws_tokens
            if len(tok) == 1
            and tok not in _ALLOWED_SINGLE_ASCII
            and (_SINGLE_ASCII_LETTER_RE.match(tok) or (ord(tok) < 128 and not tok.isalnum() and tok not in "-–—•·|/=+*:%$€£"))
        )
        noise_ratio = noise_singles / len(ws_tokens)
        if noise_ratio > 0.08:
            score -= min(35.0, (noise_ratio - 0.05) * 90.0)

    # Repetition penalty
    non_empty_lines = [" ".join(ln.casefold().split()) for ln in raw.splitlines() if ln.strip()]
    if len(non_empty_lines) >= 4:
        long_lines = [ln for ln in non_empty_lines if len(ln) >= 4]
        if long_lines:
            unique_ratio = len(set(long_lines)) / len(long_lines)
            if unique_ratio < 0.70:
                score -= min(35.0, (0.70 - unique_ratio) * 65.0)

    looped, _ = detect_ocr_repetition_loop(raw)
    if looped:
        score -= 35.0

    return round(max(0.0, min(100.0, score)), 2)


def _merge_page_blocks(raw_blocks: list[dict[str, Any]], max_blocks: int = 300) -> list[dict[str, Any]]:
    if not raw_blocks:
        return []

    # Order roughly top-to-bottom, left-to-right.
    ordered = sorted(raw_blocks, key=lambda b: (round(b["bbox"][1], 3), b["bbox"][0]))

    # Pass 1: merge contiguous fragments on the same visual line.
    merged: list[dict[str, Any]] = []
    for blk in ordered:
        txt = blk["text"]
        x0, y0, x1, y1 = blk["bbox"]
        fs = float(blk.get("font_size") or 0.0)
        if merged:
            prev = merged[-1]
            px0, py0, px1, py1 = prev["bbox"]
            p_h = max(0.005, py1 - py0)
            c_h = max(0.005, y1 - y0)
            p_mid = (py0 + py1) * 0.5
            c_mid = (y0 + y1) * 0.5
            gap_x = x0 - px1
            if abs(c_mid - p_mid) <= max(p_h, c_h) * 0.55 and -0.02 <= gap_x <= 0.12:
                sep = " " if gap_x > 0.002 else ""
                prev["text"] = f"{prev['text']}{sep}{txt}".strip()
                prev["bbox"] = _norm_bbox(min(px0, x0), min(py0, y0), max(px1, x1), max(py1, y1))
                p_fs = float(prev.get("font_size") or 0.0)
                if fs > 0 and p_fs > 0:
                    prev["font_size"] = round(max(p_fs, fs), 2)
                elif fs > 0:
                    prev["font_size"] = round(fs, 2)
                continue
        merged.append({"text": txt, "bbox": [x0, y0, x1, y1], "font_size": round(fs, 2)})

    # Pass 2: if still exceeding bound, merge adjacent similar-font-size lines.
    if len(merged) > max_blocks:
        compact: list[dict[str, Any]] = []
        for blk in merged:
            if compact:
                prev = compact[-1]
                px0, py0, px1, py1 = prev["bbox"]
                x0, y0, x1, y1 = blk["bbox"]
                p_fs = float(prev.get("font_size") or 0.0)
                c_fs = float(blk.get("font_size") or 0.0)
                line_gap = y0 - py1
                if (
                    abs(p_fs - c_fs) <= 1.0
                    and -0.01 <= line_gap <= 0.03
                    and len(prev["text"]) + len(blk["text"]) <= 600
                ):
                    prev["text"] = f"{prev['text']}\n{blk['text']}".strip()
                    prev["bbox"] = _norm_bbox(min(px0, x0), min(py0, y0), max(px1, x1), max(py1, y1))
                    continue
            compact.append(blk)
        merged = compact

    # Hard cap guarantee while preserving coverage.
    while len(merged) > max_blocks:
        step = max(2, (len(merged) + max_blocks - 1) // max_blocks)
        reduced: list[dict[str, Any]] = []
        for idx in range(0, len(merged), step):
            group = merged[idx : idx + step]
            gx0 = min(b["bbox"][0] for b in group)
            gy0 = min(b["bbox"][1] for b in group)
            gx1 = max(b["bbox"][2] for b in group)
            gy1 = max(b["bbox"][3] for b in group)
            gfs = max((float(b.get("font_size") or 0.0) for b in group), default=0.0)
            reduced.append(
                {
                    "text": "\n".join(b["text"] for b in group).strip(),
                    "bbox": _norm_bbox(gx0, gy0, gx1, gy1),
                    "font_size": round(gfs, 2),
                }
            )
        merged = reduced

    return merged


def extract_pdf_native_text_and_blocks(
    pdf_path: Path,
    page_nums: list[int] | None = None,
    password: str = "",
    *,
    pdfium_lock: threading.Lock | None = None,
) -> dict[int, dict[str, Any]]:
    """Extract native PDF text and normalized top-left text blocks (<= 300/page) under _PDFIUM_LOCK."""
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_c

    target_path = Path(pdf_path)
    out: dict[int, dict[str, Any]] = {}
    lock = _resolve_pdfium_lock(pdfium_lock)
    with lock:
        doc = pdfium.PdfDocument(str(target_path), password=password or None)
        try:
            n_pages = len(doc)
            if page_nums is None:
                wanted = list(range(1, n_pages + 1))
            else:
                wanted = sorted({int(p) for p in page_nums if 1 <= int(p) <= n_pages})
            for p_num in wanted:
                page = doc[p_num - 1]
                tp = None
                try:
                    pw, ph = page.get_size()
                    pw = float(pw or 0.0)
                    ph = float(ph or 0.0)
                    rot = int(page.get_rotation() or 0) % 360
                    uw, uh = (ph, pw) if rot in {90, 270} else (pw, ph)
                    tp = page.get_textpage()
                    full_text = str(tp.get_text_range() or "")
                    raw_blocks: list[dict[str, Any]] = []
                    if uw > 0.0 and uh > 0.0:
                        n_rects = int(tp.count_rects() or 0)
                        for r_idx in range(n_rects):
                            try:
                                left, bottom, right, top = tp.get_rect(r_idx)
                                seg = str(
                                    tp.get_text_bounded(left=left, bottom=bottom, right=right, top=top) or ""
                                )
                                clean_seg = " ".join(seg.split())
                                if not clean_seg:
                                    continue
                                fs = 0.0
                                try:
                                    tol_x = max(4.0, abs(right - left) * 0.5)
                                    tol_y = max(4.0, abs(top - bottom) * 0.5)
                                    c_idx = int(
                                        pdfium_c.FPDFText_GetCharIndexAtPos(
                                            tp.raw,
                                            (left + right) * 0.5,
                                            (bottom + top) * 0.5,
                                            tol_x,
                                            tol_y,
                                        )
                                    )
                                    if c_idx >= 0:
                                        fs = float(pdfium_c.FPDFText_GetFontSize(tp.raw, c_idx) or 0.0)
                                        if fs <= 0.0:
                                            tobj = pdfium_c.FPDFText_GetTextObject(tp.raw, c_idx)
                                            if tobj:
                                                import ctypes

                                                fs_out = ctypes.c_float(0.0)
                                                if pdfium_c.FPDFTextObj_GetFontSize(tobj, ctypes.byref(fs_out)):
                                                    fs = float(fs_out.value or 0.0)
                                except Exception:
                                    fs = 0.0
                                u_x0 = left / uw
                                u_y0 = (uh - top) / uh
                                u_x1 = right / uw
                                u_y1 = (uh - bottom) / uh
                                if rot == 90:
                                    bbox = _norm_bbox(1.0 - u_y1, u_x0, 1.0 - u_y0, u_x1)
                                elif rot == 180:
                                    bbox = _norm_bbox(1.0 - u_x1, 1.0 - u_y1, 1.0 - u_x0, 1.0 - u_y0)
                                elif rot == 270:
                                    bbox = _norm_bbox(u_y0, 1.0 - u_x1, u_y1, 1.0 - u_x0)
                                else:
                                    bbox = _norm_bbox(u_x0, u_y0, u_x1, u_y1)
                                raw_blocks.append({"text": clean_seg, "bbox": bbox, "font_size": round(max(0.0, fs), 2)})
                            except Exception:
                                continue
                    blocks = _merge_page_blocks(raw_blocks, max_blocks=300)
                    out[p_num] = {
                        "text": full_text,
                        "blocks": blocks,
                        "width": round(pw, 2),
                        "height": round(ph, 2),
                    }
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
    return out


def choose_best_page_text(
    native_text: str,
    ocr_text: str,
    *,
    preserve_better_native: bool = True,
    detect_loops: bool = True,
    min_chars: int = 30,
) -> dict[str, Any]:
    """Compare native PDF text vs OCR text and select the higher-quality non-looped output."""
    nat = str(native_text or "")
    ocr = str(ocr_text or "")
    nat_score = text_quality_score(nat)
    ocr_score = text_quality_score(ocr)
    ocr_looped, loop_reason = detect_ocr_repetition_loop(ocr)
    nat_looped, _ = detect_ocr_repetition_loop(nat)

    if detect_loops and ocr_looped:
        if nat_score >= 45.0 and len(nat.strip()) >= min_chars and not nat_looped:
            return {
                "text": nat,
                "source": "native_fallback_on_loop",
                "quality_score": nat_score,
                "native_score": nat_score,
                "ocr_score": ocr_score,
                "ocr_loop_detected": True,
                "loop_reason": loop_reason,
                "needs_vlm_ocr_override": False,
            }
        return {
            "text": ocr,
            "source": "ocr_loop_flagged",
            "quality_score": ocr_score,
            "native_score": nat_score,
            "ocr_score": ocr_score,
            "ocr_loop_detected": True,
            "loop_reason": loop_reason,
            "needs_vlm_ocr_override": True,
        }

    if (
        not ocr_looped
        and has_markdown_pipe_table(ocr)
        and not has_markdown_pipe_table(nat)
        and ocr_score >= 55.0
    ):
        return {
            "text": ocr,
            "source": "ocr",
            "quality_score": ocr_score,
            "native_score": nat_score,
            "ocr_score": ocr_score,
            "ocr_loop_detected": False,
            "loop_reason": loop_reason,
            "needs_vlm_ocr_override": None,
        }

    if (
        preserve_better_native
        and len(nat.strip()) >= min_chars
        and not nat_looped
        and nat_score >= ocr_score + 5.0
    ):
        return {
            "text": nat,
            "source": "native_preferred",
            "quality_score": nat_score,
            "native_score": nat_score,
            "ocr_score": ocr_score,
            "ocr_loop_detected": bool(ocr_looped),
            "loop_reason": loop_reason,
            "needs_vlm_ocr_override": False,
        }

    return {
        "text": ocr,
        "source": "ocr",
        "quality_score": ocr_score,
        "native_score": nat_score,
        "ocr_score": ocr_score,
        "ocr_loop_detected": bool(ocr_looped),
        "loop_reason": loop_reason,
        "needs_vlm_ocr_override": None,
    }


def is_apple_vision_available(*, cache_dir: Path | None = None) -> bool:
    """Return True on macOS when swiftc is available or the compiled Vision helper is cached."""
    if sys.platform != "darwin":
        return False
    bin_path = (cache_dir or _default_vision_cache_dir()) / _VISION_BINARY_NAME
    if bin_path.is_file() and os.access(bin_path, os.X_OK):
        return True
    return shutil.which("swiftc") is not None


def _ensure_apple_vision_binary(cache_dir: Path, timeout_sec: float = 60.0) -> tuple[Path | None, str]:
    target = cache_dir / _VISION_BINARY_NAME
    if target.is_file() and os.access(target, os.X_OK):
        return target, ""
    swiftc = shutil.which("swiftc")
    if not swiftc:
        return None, "swiftc_missing"

    with _VISION_COMPILE_LOCK:
        if target.is_file() and os.access(target, os.X_OK):
            return target, ""
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None, "cache_dir_error"

        with tempfile.TemporaryDirectory(dir=str(cache_dir)) as td:
            src_file = Path(td) / "vision_ocr.swift"
            tmp_bin = cache_dir / f".{_VISION_BINARY_NAME}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                src_file.write_text(_VISION_SWIFT_SOURCE, encoding="utf-8")
                proc = subprocess.run(
                    [swiftc, "-O", str(src_file), "-o", str(tmp_bin)],
                    capture_output=True,
                    text=True,
                    timeout=max(15.0, float(timeout_sec)),
                    check=False,
                )
                if proc.returncode != 0 or not tmp_bin.is_file():
                    if tmp_bin.exists():
                        tmp_bin.unlink(missing_ok=True)
                    return None, "swiftc_compile_failed"
                os.chmod(tmp_bin, 0o755)
                os.replace(tmp_bin, target)
                return target, ""
            except subprocess.TimeoutExpired:
                if tmp_bin.exists():
                    tmp_bin.unlink(missing_ok=True)
                return None, "swiftc_timeout"
            except Exception:
                if tmp_bin.exists():
                    tmp_bin.unlink(missing_ok=True)
                return None, "swiftc_error"


def _parse_vision_blocks(raw_list: Any) -> tuple[str, list[dict[str, Any]]]:
    blocks: list[dict[str, Any]] = []
    lines: list[str] = []
    if not isinstance(raw_list, list):
        return "", blocks
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        txt = str(item.get("text") or "").strip()
        if not txt:
            continue
        raw_bb = item.get("bbox")
        if isinstance(raw_bb, list) and len(raw_bb) == 4:
            bb = _norm_bbox(float(raw_bb[0]), float(raw_bb[1]), float(raw_bb[2]), float(raw_bb[3]))
        else:
            bb = []
        conf = round(_clamp01(float(item.get("confidence") or 0.0)), 4)
        blocks.append({"text": txt, "bbox": bb, "confidence": conf})
        lines.append(txt)
    return "\n".join(lines).strip(), blocks


def run_apple_vision_ocr(
    image_bytes: bytes,
    *,
    cache_dir: Path | None = None,
    languages: list[str] | None = None,
    timeout_sec: float = 20.0,
    logs_dir: Path | None = None,
) -> dict[str, Any]:
    """Run macOS Apple Vision VNRecognizeTextRequest on PNG/image bytes using a cached compiled helper."""
    t0 = time.perf_counter()
    if sys.platform != "darwin":
        log_stage(logs_dir, "ocr", "apple_vision_ocr", "fallback", details={"reason_code": "unsupported_os"})
        return {"ok": False, "reason": "unsupported_os"}
    if not image_bytes:
        log_stage(logs_dir, "ocr", "apple_vision_ocr", "fallback", details={"reason_code": "empty_image"})
        return {"ok": False, "reason": "empty_image"}

    eff_cache = Path(cache_dir) if cache_dir is not None else _default_vision_cache_dir()
    bin_path, err_code = _ensure_apple_vision_binary(eff_cache)
    if bin_path is None:
        log_stage(logs_dir, "ocr", "apple_vision_ocr", "fallback", details={"reason_code": err_code or "helper_unavailable"})
        return {"ok": False, "reason": err_code or "helper_unavailable"}

    langs = [str(x).strip() for x in (languages or _DEFAULT_VISION_LANGS) if str(x).strip()]
    langs_csv = ",".join(langs) if langs else ",".join(_DEFAULT_VISION_LANGS)

    try:
        with tempfile.TemporaryDirectory() as td:
            img_path = Path(td) / "input.png"
            img_path.write_bytes(image_bytes)
            proc = subprocess.run(
                [str(bin_path), str(img_path), langs_csv],
                capture_output=True,
                text=True,
                timeout=max(1.0, float(timeout_sec)),
                check=False,
            )
    except subprocess.TimeoutExpired:
        dur_ms = (time.perf_counter() - t0) * 1000.0
        log_stage(
            logs_dir,
            "ocr",
            "apple_vision_ocr",
            "fallback",
            duration_ms=dur_ms,
            details={"reason_code": "vision_timeout"},
        )
        return {"ok": False, "reason": "vision_timeout"}
    except Exception:
        dur_ms = (time.perf_counter() - t0) * 1000.0
        log_stage(
            logs_dir,
            "ocr",
            "apple_vision_ocr",
            "fallback",
            duration_ms=dur_ms,
            details={"reason_code": "vision_exec_error"},
        )
        return {"ok": False, "reason": "vision_exec_error"}

    dur_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        rc_reason = f"vision_rc_{proc.returncode}"
        log_stage(
            logs_dir,
            "ocr",
            "apple_vision_ocr",
            "fallback",
            duration_ms=dur_ms,
            details={"reason_code": rc_reason},
        )
        return {"ok": False, "reason": rc_reason}

    try:
        parsed = json.loads(proc.stdout or "[]")
        if not isinstance(parsed, list):
            raise ValueError("invalid_json")
    except Exception:
        log_stage(
            logs_dir,
            "ocr",
            "apple_vision_ocr",
            "fallback",
            duration_ms=dur_ms,
            details={"reason_code": "vision_bad_json"},
        )
        return {"ok": False, "reason": "vision_bad_json"}

    text_out, blocks = _parse_vision_blocks(parsed)
    log_stage(
        logs_dir,
        "ocr",
        "apple_vision_ocr",
        "ok",
        duration_ms=dur_ms,
        details={"blocks": len(blocks), "chars": len(text_out)},
    )
    return {
        "ok": True,
        "text": text_out,
        "blocks": blocks,
        "duration_ms": round(dur_ms, 2),
    }


def run_apple_vision_ocr_frames(
    image_bytes: bytes,
    *,
    max_frames: int = 100,
    cache_dir: Path | None = None,
    languages: list[str] | None = None,
    timeout_sec: float = 45.0,
    logs_dir: Path | None = None,
) -> dict[str, Any]:
    """Run macOS Apple Vision OCR across all frames of a multi-page image (e.g. multi-page TIFF)."""
    t0 = time.perf_counter()
    if sys.platform != "darwin":
        log_stage(logs_dir, "ocr", "apple_vision_ocr_frames", "fallback", details={"reason_code": "unsupported_os"})
        return {"ok": False, "reason": "unsupported_os"}
    if not image_bytes:
        log_stage(logs_dir, "ocr", "apple_vision_ocr_frames", "fallback", details={"reason_code": "empty_image"})
        return {"ok": False, "reason": "empty_image"}

    eff_cache = Path(cache_dir) if cache_dir is not None else _default_vision_cache_dir()
    bin_path, err_code = _ensure_apple_vision_binary(eff_cache)
    if bin_path is None:
        log_stage(
            logs_dir,
            "ocr",
            "apple_vision_ocr_frames",
            "fallback",
            details={"reason_code": err_code or "helper_unavailable"},
        )
        return {"ok": False, "reason": err_code or "helper_unavailable"}

    langs = [str(x).strip() for x in (languages or _DEFAULT_VISION_LANGS) if str(x).strip()]
    langs_csv = ",".join(langs) if langs else ",".join(_DEFAULT_VISION_LANGS)
    eff_max = max(1, int(max_frames or 100))

    try:
        with tempfile.TemporaryDirectory() as td:
            img_path = Path(td) / "input.tiff"
            img_path.write_bytes(image_bytes)
            proc = subprocess.run(
                [str(bin_path), str(img_path), langs_csv, "--all-frames", str(eff_max)],
                capture_output=True,
                text=True,
                timeout=max(2.0, float(timeout_sec)),
                check=False,
            )
    except subprocess.TimeoutExpired:
        dur_ms = (time.perf_counter() - t0) * 1000.0
        log_stage(
            logs_dir,
            "ocr",
            "apple_vision_ocr_frames",
            "fallback",
            duration_ms=dur_ms,
            details={"reason_code": "vision_timeout"},
        )
        return {"ok": False, "reason": "vision_timeout"}
    except Exception:
        dur_ms = (time.perf_counter() - t0) * 1000.0
        log_stage(
            logs_dir,
            "ocr",
            "apple_vision_ocr_frames",
            "fallback",
            duration_ms=dur_ms,
            details={"reason_code": "vision_exec_error"},
        )
        return {"ok": False, "reason": "vision_exec_error"}

    dur_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        rc_reason = f"vision_rc_{proc.returncode}"
        log_stage(
            logs_dir,
            "ocr",
            "apple_vision_ocr_frames",
            "fallback",
            duration_ms=dur_ms,
            details={"reason_code": rc_reason},
        )
        return {"ok": False, "reason": rc_reason}

    try:
        parsed = json.loads(proc.stdout or "{}")
        if not isinstance(parsed, dict) or not isinstance(parsed.get("frames"), list):
            raise ValueError("invalid_json")
    except Exception:
        log_stage(
            logs_dir,
            "ocr",
            "apple_vision_ocr_frames",
            "fallback",
            duration_ms=dur_ms,
            details={"reason_code": "vision_bad_json"},
        )
        return {"ok": False, "reason": "vision_bad_json"}

    raw_frames = parsed.get("frames") or []
    total_frames = int(parsed.get("total_frames") or len(raw_frames))
    frames_out: list[dict[str, Any]] = []
    for idx, frame_blocks in enumerate(raw_frames, start=1):
        txt, blocks = _parse_vision_blocks(frame_blocks)
        frames_out.append({"page_num": idx, "text": txt, "blocks": blocks})

    log_stage(
        logs_dir,
        "ocr",
        "apple_vision_ocr_frames",
        "ok",
        duration_ms=dur_ms,
        details={"frames": len(frames_out), "total_frames": total_frames},
    )
    return {
        "ok": True,
        "total_frames": total_frames,
        "truncated": total_frames > eff_max,
        "frames": frames_out,
        "duration_ms": round(dur_ms, 2),
    }
