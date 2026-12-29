"""Document parser powered by LiteParse (OCRia-nano), native Office/EML parsers, and deterministic entity extraction."""

from __future__ import annotations

import codecs
import csv
import datetime as _dt
import email
import html
import io
import math
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field, is_dataclass
from email import policy
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

try:
    import re._parser as _re_parser
except ImportError:  # pragma: no cover - Python <3.11 fallback
    import sre_parse as _re_parser  # type: ignore[no-redef]

import yaml

from .doc_structure import (
    _coerce_norm_bbox,
    build_section_tree,
    build_structured_chunks,
    extract_pdf_exhibits,
)
from .hardware import get_resource_guard
from .logging_utils import log_stage
from .model_lifecycle import TTLLazyModel
from .ocr_quality import (
    choose_best_page_text,
    detect_ocr_repetition_loop,
    extract_pdf_native_text_and_blocks,
    run_apple_vision_ocr,
    run_apple_vision_ocr_frames,
    text_quality_score,
)
from .security_guard import scan_prompt_injection

_PDFIUM_LOCK = threading.Lock()

PARSE_PIPELINE_VERSION = 3
CHUNK_PIPELINE_VERSION = 3
TAG_RULES_VERSION = 3


def decode_text_bytes(raw: bytes) -> str:
    """Decode arbitrary text bytes cleanly supporting BOM, UTF-8, UTF-16, CP1251, and ISO-8859-15/CP1252."""
    if not raw:
        return ""
    if raw.startswith(codecs.BOM_UTF8):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16", errors="replace")
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return raw.decode("utf-32", errors="replace")

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass

    sample = raw[:1024]
    null_ratio = sample.count(0) / max(1, len(sample))
    if null_ratio > 0.20:
        for enc in ("utf-16-le", "utf-16-be"):
            try:
                txt = raw.decode(enc)
                if txt and sum(ch.isprintable() or ch in "\r\n\t" for ch in txt[:500]) / max(1, len(txt[:500])) >= 0.85:
                    return txt
            except UnicodeDecodeError:
                continue

    try:
        from charset_normalizer import from_bytes

        best = from_bytes(raw, cp_isolation=["cp1251", "cp1252", "iso-8859-15", "koi8_r"]).best()
        if best is not None:
            enc = (best.encoding or "").lower()
            txt = str(best)
            # Disambiguate ISO-8859-15 (€ at 0xA4) vs CP1252/CP1251 (¤ at 0xA4) when no 0x80..0x9F bytes exist
            has_cyr_bytes = any(b >= 0xC0 or b in {0xA8, 0xB8} for b in raw)
            if 0xA4 in raw and not any(0x80 <= b <= 0x9F for b in raw):
                if enc in {"cp1252", "windows-1252", "windows_1252", "latin_1", "iso8859_1", "iso-8859-1"} or (
                    enc in {"cp1251", "windows-1251", "koi8_r"} and not has_cyr_bytes
                ):
                    try:
                        return raw.decode("iso-8859-15")
                    except UnicodeDecodeError:
                        pass
            return txt
    except Exception:
        pass

    # Heuristic fallback between Cyrillic cp1251 and Western European iso-8859-15/cp1252
    high_bytes = [b for b in raw if b >= 0x80]
    if high_bytes:
        cyr_ratio = sum(1 for b in high_bytes if b >= 0xC0 or b in {0xA8, 0xB8}) / len(high_bytes)
        if cyr_ratio >= 0.85 and not any(b in {0x80, 0xA4, 0xDF} for b in high_bytes):
            return raw.decode("cp1251", errors="replace")
        if 0xA4 in raw and not any(0x80 <= b <= 0x9F for b in raw):
            return raw.decode("iso-8859-15", errors="replace")
        return raw.decode("cp1252", errors="replace")
    return raw.decode("utf-8", errors="replace")

SUPPORTED_EXTENSIONS = {
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".tiff",
    ".tif",
    ".webp",
    ".bmp",
    ".heic",
    ".heif",
    ".txt",
    ".md",
    ".csv",
    ".html",
    ".htm",
    ".epub",
    ".docx",
    ".doc",
    ".odt",
    ".pptx",
    ".odp",
    ".xlsx",
    ".xls",
    ".rtf",
    ".eml",
    ".msg",
    ".ics",
    ".mp3",
    ".wav",
    ".m4a",
    ".ogg",
    ".opus",
    ".flac",
    ".aac",
    ".webm",
    ".zip",
}

PARSE_FORMAT_VERSIONS: dict[str, int] = {
    ext: PARSE_PIPELINE_VERSION for ext in sorted(SUPPORTED_EXTENSIONS) if ext != ".zip"
}


def get_parse_version_for_ext(ext_or_name: str) -> int:
    """Return the required parse pipeline version for a file extension or filename."""
    raw = str(ext_or_name or "").strip().lower()
    if not raw:
        return int(PARSE_PIPELINE_VERSION)
    ext = raw if raw.startswith(".") else Path(raw).suffix.lower()
    return max(int(PARSE_PIPELINE_VERSION), int(PARSE_FORMAT_VERSIONS.get(ext, PARSE_PIPELINE_VERSION)))


VISUAL_OCR_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".tiff", ".tif", ".webp", ".bmp", ".heic", ".heif"}
_MAX_SHEET_ROWS = 5000
_MAX_SHEET_COLS = 100
_MAX_EMAIL_ATTACHMENTS = 50
_MAX_EMAIL_ATTACHMENT_BYTES = 25 * 1024 * 1024
_MAX_EMAIL_TOTAL_ATTACHMENT_BYTES = 100 * 1024 * 1024
_PAGE_SPLIT_RE = re.compile(r"\n---\s*Page\s+\d+\s*---\n|\f")

# Deterministic regex patterns for exact extraction (zero LLM hallucination)
PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:(?:\+?7|8)[\s\-\(\)]*(?:\d[\s\-\(\)]*){10}|\+\d{1,3}[\s\-\(\)]*(?:\d[\s\-\(\)]*){8,12})(?![A-Za-z0-9])"
)
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
INN_RE = re.compile(r"(?:ИНН|INN)(?:[ \t]{0,4}[:№#])?[ \t]{0,4}(\d{10}|\d{12})\b", re.IGNORECASE)
KPP_RE = re.compile(r"(?:КПП|KPP)(?:[ \t]{0,4}[:№#])?[ \t]{0,4}(\d{9})\b", re.IGNORECASE)
OGRN_RE = re.compile(r"(?:ОГРН|ОГРНИП|OGRN)(?:[ \t]{0,4}[:№#])?[ \t]{0,4}(\d{13}|\d{15})\b", re.IGNORECASE)
_MONTH_MAP: dict[str, int] = {
    # Russian
    "января": 1, "январь": 1, "янв": 1,
    "февраля": 2, "февраль": 2, "фев": 2,
    "марта": 3, "март": 3, "мар": 3,
    "апреля": 4, "апрель": 4, "апр": 4,
    "мая": 5, "май": 5,
    "июня": 6, "июнь": 6, "июн": 6,
    "июля": 7, "июль": 7, "июл": 7,
    "августа": 8, "август": 8, "авг": 8,
    "сентября": 9, "сентябрь": 9, "сен": 9, "сент": 9,
    "октября": 10, "октябрь": 10, "окт": 10,
    "ноября": 11, "ноябрь": 11, "ноя": 11,
    "декабря": 12, "декабрь": 12, "дек": 12,
    # German
    "januar": 1, "jan": 1, "jänner": 1,
    "februar": 2, "feb": 2,
    "märz": 3, "maerz": 3, "mär": 3,
    "april": 4, "apr": 4,
    "mai": 5,
    "juni": 6, "jun": 6,
    "juli": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "oktober": 10, "okt": 10,
    "november": 11, "nov": 11,
    "dezember": 12, "dez": 12,
    # English
    "january": 1, "february": 2, "march": 3, "may": 5,
    "june": 6, "july": 7, "october": 10, "december": 12, "dec": 12,
    # Spanish
    "enero": 1, "ene": 1, "febrero": 2, "marzo": 3, "abril": 4, "abr": 4,
    "mayo": 5, "junio": 6, "julio": 7, "agosto": 8, "ago": 8,
    "septiembre": 9, "setiembre": 9, "octubre": 10, "oct": 10,
    "noviembre": 11, "diciembre": 12, "dic": 12,
    # French
    "janvier": 1, "janv": 1, "février": 2, "fevrier": 2, "févr": 2,
    "mars": 3, "avril": 4, "avr": 4, "juin": 6, "juillet": 7, "juil": 7,
    "août": 8, "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11,
    "décembre": 12, "decembre": 12, "déc": 12,
    # Portuguese
    "janeiro": 1, "fevereiro": 2, "março": 3, "marco": 3, "maio": 5,
    "junho": 6, "julho": 7, "setembro": 9, "set": 9, "outubro": 10, "out": 10,
    "novembro": 11, "dezembro": 12, "dez": 12,
    # Italian
    "gennaio": 1, "gen": 1, "febbraio": 2, "marzo": 3, "aprile": 4,
    "maggio": 5, "mag": 5, "giugno": 6, "giu": 6, "luglio": 7, "lug": 7,
    "settembre": 9, "ottobre": 10, "ott": 10, "dicembre": 12,
}
_MONTH_WORDS = "|".join(sorted(_MONTH_MAP.keys(), key=len, reverse=True))
DATE_RE = re.compile(
    rf"(?:(?<!\d)(?<!\d[./\-])(?:\d{{1,2}}(?:\.\d{{1,2}}\.|/\d{{1,2}}/|-\d{{1,2}}-)(?:19|20)\d{{2}}|(?:19|20)\d{{2}}(?:-\d{{1,2}}-|/\d{{1,2}}/|\.\d{{1,2}}\.)\d{{1,2}})(?!(?:[./\-]\d|\d))"
    rf"|\b(?:«?\d{{1,2}}»?\s*\.?\s*(?:de\s+|del\s+)?(?:{_MONTH_WORDS})\s+(?:de\s+|del\s+)?(?:19|20)\d{{2}}"
    rf"|(?:{_MONTH_WORDS})\s+\d{{1,2}},?\s+(?:19|20)\d{{2}})\b"
    rf"|(?:19|20)\d{{2}}\s*年\s*\d{{1,2}}\s*月\s*\d{{1,2}}\s*日"
    rf"|(?:19|20)\d{{2}}\s*년\s*\d{{1,2}}\s*월\s*\d{{1,2}}\s*일)",
    re.IGNORECASE,
)
_SHORT_YEAR_DATE_RE = re.compile(
    r"(?<!\w)(?:от|до|дата|срок|к|по|date|dated|datum|vom|bis|due|du)[ \t]+(\d{1,2}[./]\d{1,2}[./]\d{2})(?!(?:[./\-]\d|\d))",
    re.IGNORECASE,
)


def _valid_iso_date(y: int, mo: int, d: int) -> str:
    if not (1900 <= y <= 2100):
        return ""
    try:
        return _dt.date(y, mo, d).isoformat()
    except ValueError:
        return ""


def normalize_multilingual_date(raw: str) -> str:
    """Normalize and calendar-validate dates across EN/RU/DE/ES/FR/PT/IT/ZH/JA/KO into YYYY-MM-DD."""
    s = (raw or "").strip().replace("«", "").replace("»", "")
    if not s:
        return ""
    m_cjk = re.match(r"^(\d{4})\s*[年년]\s*(\d{1,2})\s*[月월]\s*(\d{1,2})\s*[日일]?$", s)
    if m_cjk:
        return _valid_iso_date(int(m_cjk.group(1)), int(m_cjk.group(2)), int(m_cjk.group(3)))
    m_iso = re.match(r"^(\d{4})[-./](\d{1,2})[-./](\d{1,2})$", s)
    if m_iso:
        return _valid_iso_date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
    m_eu = re.match(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{4})$", s)
    if m_eu:
        return _valid_iso_date(int(m_eu.group(3)), int(m_eu.group(2)), int(m_eu.group(1)))
    m_eu2 = re.match(r"^(\d{1,2})[./](\d{1,2})[./](\d{2})$", s)
    if m_eu2:
        yy = int(m_eu2.group(3))
        y = (2000 + yy) if yy <= 69 else (1900 + yy)
        return _valid_iso_date(y, int(m_eu2.group(2)), int(m_eu2.group(1)))
    m_dmy = re.match(r"^(\d{1,2})\s*\.?\s*(?:de\s+|del\s+)?([A-Za-zÀ-ÖØ-öø-ÿА-Яа-яЁё]+)\s+(?:de\s+|del\s+)?(\d{4})$", s, re.IGNORECASE)
    if m_dmy:
        d, mword, y = int(m_dmy.group(1)), m_dmy.group(2).lower(), int(m_dmy.group(3))
        mo = _MONTH_MAP.get(mword)
        return _valid_iso_date(y, mo, d) if mo else ""
    m_mdy = re.match(r"^([A-Za-zÀ-ÖØ-öø-ÿА-Яа-яЁё]+)\s+(\d{1,2}),?\s+(\d{4})$", s, re.IGNORECASE)
    if m_mdy:
        mword, d, y = m_mdy.group(1).lower(), int(m_mdy.group(2)), int(m_mdy.group(3))
        mo = _MONTH_MAP.get(mword)
        return _valid_iso_date(y, mo, d) if mo else ""
    # Reject structurally numeric dates that already failed strict calendar validation (e.g. 31.02.2026)
    if re.fullmatch(r"\d{1,4}[./-]\d{1,2}[./-]\d{1,4}", s):
        return ""
    try:
        import dateparser  # type: ignore

        dt = dateparser.parse(s, languages=["en", "ru", "de", "es", "fr", "pt", "it", "zh", "ja", "ko"])
        if dt:
            return _valid_iso_date(dt.year, dt.month, dt.day)
    except Exception:
        pass
    return ""


DOC_NUM_RE = re.compile(
    r"(?:(?<!\w)(?:договор|контракт|сч[её]т|акт|упд|накладная|спецификация|приложение|приказ"
    r"|contract|invoice|agreement|vertrag|rechnung|factura|facture|fattura|fatura|合同|发票|契約|請求書|계약|청구서)|№)"
    r"(?:[ \t]{0,4}(?:№|N°|No\.?|Nr\.?|#|:))?[ \t]{0,4}([A-Za-zА-Яа-я0-9][A-Za-zА-Яа-я0-9\-/\.]{1,24})",
    re.IGNORECASE,
)
_MONEY_NUM = r"\d+(?:[\s\u00a0.,]\d{3})*(?:[.,]\d{1,2})?"
_MONEY_WORDS = (
    r"руб\.?|RUB|USD|EUR|Euro|евро|CHF|GBP|JPY|CNY|RMB|KRW|BRL\$?|PLN|zł|CZK|Kč|TRY|UAH|KZT|BYN"
    r"|SEK|NOK|DKK|CAD|AUD|AED|ILS|INR|R\$|원|円|元"
)
_MONEY_SYMBOLS = r"[₽$€£¥₩₺₴₸₪₹]"
MONEY_RE = re.compile(
    rf"(?:"
    rf"(?<!\w)(?P<num_post>{_MONEY_NUM})\s*(?:(?:{_MONEY_WORDS})(?!\w)|{_MONEY_SYMBOLS})"
    rf"|"
    rf"(?:(?<!\w)(?:{_MONEY_WORDS})(?!\w)|{_MONEY_SYMBOLS})\s*(?P<num_pre>{_MONEY_NUM})(?!\w)"
    rf")",
    re.IGNORECASE,
)
_CURRENCY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("EUR", re.compile(r"€|(?<!\w)(?:eur|euro|евро)(?!\w)", re.IGNORECASE)),
    ("USD", re.compile(r"(?<!R)(?<!BRL)\$|(?<!\w)usd(?!\w)", re.IGNORECASE)),
    ("RUB", re.compile(r"₽|(?<!\w)(?:rub|руб\.?)(?!\w)", re.IGNORECASE)),
    ("GBP", re.compile(r"£|(?<!\w)gbp(?!\w)", re.IGNORECASE)),
    ("CHF", re.compile(r"(?<!\w)chf(?!\w)", re.IGNORECASE)),
    ("PLN", re.compile(r"(?<!\w)(?:pln|zł)(?!\w)", re.IGNORECASE)),
    ("CZK", re.compile(r"(?<!\w)(?:czk|kč)(?!\w)", re.IGNORECASE)),
    ("TRY", re.compile(r"₺|(?<!\w)try(?!\w)", re.IGNORECASE)),
    ("UAH", re.compile(r"₴|(?<!\w)uah(?!\w)", re.IGNORECASE)),
    ("KZT", re.compile(r"₸|(?<!\w)kzt(?!\w)", re.IGNORECASE)),
    ("BYN", re.compile(r"(?<!\w)byn(?!\w)", re.IGNORECASE)),
    ("SEK", re.compile(r"(?<!\w)sek(?!\w)", re.IGNORECASE)),
    ("NOK", re.compile(r"(?<!\w)nok(?!\w)", re.IGNORECASE)),
    ("DKK", re.compile(r"(?<!\w)dkk(?!\w)", re.IGNORECASE)),
    ("CAD", re.compile(r"(?<!\w)cad(?!\w)", re.IGNORECASE)),
    ("AUD", re.compile(r"(?<!\w)aud(?!\w)", re.IGNORECASE)),
    ("AED", re.compile(r"(?<!\w)aed(?!\w)", re.IGNORECASE)),
    ("ILS", re.compile(r"₪|(?<!\w)ils(?!\w)", re.IGNORECASE)),
    ("INR", re.compile(r"₹|(?<!\w)inr(?!\w)", re.IGNORECASE)),
    ("BRL", re.compile(r"R\$|BRL\$?|(?<!\w)brl(?!\w)", re.IGNORECASE)),
    ("JPY", re.compile(r"円|(?<!\w)jpy(?!\w)", re.IGNORECASE)),
    ("CNY", re.compile(r"元|(?<!\w)(?:cny|rmb)(?!\w)", re.IGNORECASE)),
    ("KRW", re.compile(r"₩|원|(?<!\w)krw(?!\w)", re.IGNORECASE)),
    ("JPY", re.compile(r"¥")),
)


def extract_currency_code(raw: str) -> str:
    """Extract normalized ISO-4217 3-letter currency code from a monetary string (or '' if none)."""
    s = str(raw or "").strip()
    if not s:
        return ""
    for code, pat in _CURRENCY_PATTERNS:
        if pat.search(s):
            return code
    return ""
IBAN_RE = re.compile(r"\b([A-Z]{2}\d{2}(?:[\s\-]?[A-Z0-9]{4}){2,7}(?:[\s\-]?[A-Z0-9]{1,4})?)\b")
CASE_NUM_RE = re.compile(
    r"(?:BG-?Nr\.?|Aktenzeichen|Az\.|Kundennummer|Case[ \t]{0,4}(?:No\.?|#)|Expediente|Dossier|Дело[ \t]{0,4}№|Номер[ \t]{1,4}дела)(?:[ \t]{0,4}[:№#])?[ \t]{0,4}([A-Za-zА-Яа-я0-9][A-Za-zА-Яа-я0-9\-/\.]{3,32})",
    re.IGNORECASE,
)
TAX_ID_EU_RE = re.compile(
    r"(?:Steuer-?ID|Steueridentifikationsnummer|IdNr\.?|W-IdNr\.?|USt-IdNr\.?|VAT[ \t]{1,4}ID)(?:[ \t]{0,4}[:№#])?[ \t]{0,4}((?:[A-Z]{2}[ \t]{0,2})?\d[\d \t\-]{7,15}\d)",
    re.IGNORECASE,
)
HEADING_RE = re.compile(r"^[ \t]{0,3}(#{1,4})[ \t]+([^\r\n]+)$", re.MULTILINE)


@dataclass
class ParsedDocument:
    filename: str
    page_count: int
    pages: list[dict[str, Any]]
    tables: list[dict[str, Any]]
    entities: list[dict[str, Any]]
    outline: list[dict[str, Any]]
    full_markdown: str
    truncated: bool = False
    attachments: list[tuple[str, bytes]] = field(default_factory=list)
    doc_type: str = "document"
    sender: str = ""
    recipient: str = ""
    subject: str = ""
    parsed_events: list[dict[str, Any]] = field(default_factory=list)
    wikilinks: list[str] = field(default_factory=list)
    yaml_meta: dict[str, Any] = field(default_factory=dict)
    quality_warning: str = ""
    sections: list[dict[str, Any]] = field(default_factory=list)
    exhibits: list[dict[str, Any]] = field(default_factory=list)
    prompt_injection_risk: str = ""
    prompt_injection_signals: list[str] = field(default_factory=list)


_MOJIBAKE_RE = re.compile(r"(?:Ã[\x80-\xbf]|Ð[\x80-\xbf]|Ñ[\x80-\xbf]){2,}")


def _needs_vlm_ocr(
    text: str,
    is_visual_doc: bool,
    min_chars: int = 30,
    blocks: list[dict[str, Any]] | None = None,
) -> bool:
    """Heuristic detecting low-quality OCR, mojibake, sparse image-heavy pages, or blocks needing VLM."""
    if not is_visual_doc:
        return False
    stripped = text.strip()
    if len(stripped) < min_chars:
        return True
    garbled = sum(1 for ch in stripped if ch in "\ufffd□■▪▫" or (ord(ch) < 32 and ch not in "\n\r\t"))
    if (garbled / max(1, len(stripped))) > 0.10:
        return True

    # Detect UTF-8 mojibake (e.g., Ã¤ / Ð sequences)
    mojibake_chars = sum(len(m.group(0)) for m in _MOJIBAKE_RE.finditer(stripped))
    if (mojibake_chars / max(1, len(stripped))) > 0.15:
        return True

    # Detect OCR noise made mostly of isolated 1-char ASCII tokens or very low alphanumeric ratio
    tokens = stripped.split()
    if len(tokens) >= 12:
        single_noise = sum(1 for tok in tokens if len(tok) == 1 and ord(tok) < 128 and tok not in "|*-•")
        if (single_noise / len(tokens)) > 0.55:
            return True
    if len(stripped) >= 20 and (sum(1 for ch in stripped if ch.isalnum()) / len(stripped)) < 0.20:
        return True

    if blocks:
        confs: list[float] = []
        has_large_image = False
        for blk in blocks:
            if not isinstance(blk, dict):
                continue
            raw_conf = blk.get("confidence", blk.get("score"))
            if isinstance(raw_conf, (int, float)):
                confs.append(float(raw_conf))
            kind = str(blk.get("kind") or blk.get("type") or "").lower()
            if kind in {"figure", "image"}:
                bbox = blk.get("bbox")
                w, h = 0.0, 0.0
                if isinstance(bbox, dict):
                    if "width" in bbox or "height" in bbox:
                        w = float(bbox.get("width") or 0.0)
                        h = float(bbox.get("height") or 0.0)
                    elif "x1" in bbox and "x0" in bbox:
                        w = abs(float(bbox.get("x1") or 0.0) - float(bbox.get("x0") or 0.0))
                        h = abs(float(bbox.get("y1") or 0.0) - float(bbox.get("y0") or 0.0))
                elif isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
                    w = abs(float(bbox[2]) - float(bbox[0]))
                    h = abs(float(bbox[3]) - float(bbox[1]))
                if (w * h >= 20_000.0) or (w >= 150.0 and h >= 150.0) or (bbox is None and kind == "figure"):
                    has_large_image = True
        if confs and ((sum(confs) / len(confs)) < 0.55 or (min(confs) < 0.45 and len(stripped) < 250)):
            return True
        if has_large_image and len(stripped) < max(min_chars * 4, 150):
            return True

    return False


def _safe_pdf_render_scale(
    page: Any,
    requested_scale: float,
    *,
    max_dim: int = 4096,
    max_pixels: int = 16_000_000,
) -> float:
    """Clamp PDFium render scale so output dimensions and pixel count stay bounded."""
    scale = max(0.1, float(requested_scale))
    try:
        width, height = page.get_size()
        w = float(width)
        h = float(height)
    except Exception:
        return scale
    if not math.isfinite(w) or not math.isfinite(h) or w <= 0.0 or h <= 0.0:
        return scale
    dim_cap = min(max_dim / w, max_dim / h)
    area = w * h
    pixel_cap = math.sqrt(max_pixels / area) if math.isfinite(area) and area > 0.0 else dim_cap
    return min(scale, dim_cap, pixel_cap)


def render_pdf_page_png(
    pdf_path: Path,
    page_num: int,
    out_path: Path,
    scale: float = 2.0,
    password: str = "",
) -> bool:
    """Render a 1-indexed PDF page to PNG using pypdfium2 for external VLM inspection."""
    try:
        import pypdfium2 as pdfium

        out_path.parent.mkdir(parents=True, exist_ok=True)
        pil_image = None
        with _PDFIUM_LOCK:
            pdf = pdfium.PdfDocument(str(pdf_path), password=password or None)
            try:
                idx = page_num - 1
                if idx < 0 or idx >= len(pdf):
                    return False
                page = pdf[idx]
                bitmap = None
                try:
                    safe_scale = _safe_pdf_render_scale(page, scale)
                    bitmap = page.render(scale=safe_scale)
                    pil_image = bitmap.to_pil().copy()
                finally:
                    if bitmap is not None:
                        try:
                            bitmap.close()
                        except Exception:
                            pass
                    try:
                        page.close()
                    except Exception:
                        pass
            finally:
                pdf.close()
        if pil_image is None:
            return False
        try:
            pil_image.save(str(out_path), format="PNG")
            return True
        finally:
            try:
                pil_image.close()
            except Exception:
                pass
    except Exception:
        return False


def render_pdf_pages_to_bytes(
    pdf_path: Path,
    page_nums: list[int],
    *,
    password: str = "",
    dpi: int = 150,
) -> tuple[dict[int, bytes], dict[int, bool]]:
    """Open a PDF in bounded batches, render requested 1-indexed pages to PNG bytes, and flag blank pages."""
    images_by_page: dict[int, bytes] = {}
    blank_pages_map: dict[int, bool] = {}
    sorted_pages = sorted({int(p) for p in page_nums})
    if not sorted_pages:
        return images_by_page, blank_pages_map
    try:
        import numpy as np
        import pypdfium2 as pdfium

        scale = max(0.5, float(dpi) / 72.0)
        batch_size = 8

        def _encode_one(item: tuple[int, Any]) -> tuple[int, bytes, bool] | None:
            p_num, pil_image = item
            try:
                gray_arr = np.asarray(pil_image.convert("L"))
                if gray_arr.size == 0:
                    is_blank = True
                else:
                    is_blank = (int(gray_arr.max()) - int(gray_arr.min()) < 8) or (
                        int(np.count_nonzero(gray_arr < 245)) < 50
                    )
                buf = io.BytesIO()
                pil_image.save(buf, format="PNG", compress_level=3)
                return p_num, buf.getvalue(), bool(is_blank)
            except Exception:
                return None
            finally:
                try:
                    pil_image.close()
                except Exception:
                    pass

        total_pages: int | None = None
        for offset in range(0, len(sorted_pages), batch_size):
            batch_nums = sorted_pages[offset : offset + batch_size]
            if total_pages is not None:
                batch_nums = [p for p in batch_nums if 1 <= p <= total_pages]
                if not batch_nums:
                    break
            rendered: list[tuple[int, Any]] = []
            with _PDFIUM_LOCK:
                pdf = pdfium.PdfDocument(str(pdf_path), password=password or None)
                try:
                    total_pages = len(pdf)
                    for p_num in batch_nums:
                        idx = p_num - 1
                        if idx < 0 or idx >= total_pages:
                            continue
                        page = None
                        bitmap = None
                        try:
                            page = pdf[idx]
                            safe_scale = _safe_pdf_render_scale(page, scale)
                            bitmap = page.render(scale=safe_scale)
                            rendered.append((p_num, bitmap.to_pil().copy()))
                        except Exception:
                            continue
                        finally:
                            if bitmap is not None:
                                try:
                                    bitmap.close()
                                except Exception:
                                    pass
                            if page is not None:
                                try:
                                    page.close()
                                except Exception:
                                    pass
                finally:
                    pdf.close()

            if not rendered:
                continue
            if len(rendered) >= 3:
                with ThreadPoolExecutor(max_workers=min(4, len(rendered))) as ex:
                    encoded = list(ex.map(_encode_one, rendered))
            else:
                encoded = [_encode_one(item) for item in rendered]
            rendered.clear()
            for item in encoded:
                if item is None:
                    continue
                p_num, png_bytes, is_blank = item
                blank_pages_map[p_num] = is_blank
                images_by_page[p_num] = png_bytes
    except Exception:
        pass
    return images_by_page, blank_pages_map


def _split_pdf_bytes_chunks(
    pdf_path: Path,
    max_pages: int,
    num_chunks: int,
) -> tuple[int, list[tuple[int, bytes]]]:
    """Split up to max_pages of a PDF into balanced in-memory byte chunks with 0-based page offsets."""
    import pypdfium2 as pdfium

    max_input_bytes = 50 * 1024 * 1024
    max_total_chunk_bytes = 100 * 1024 * 1024
    try:
        if pdf_path.stat().st_size > max_input_bytes:
            return 0, []
    except OSError:
        return 0, []

    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(str(pdf_path))
        try:
            total_pages = len(pdf)
            eff_pages = min(total_pages, max_pages)
            if eff_pages < 12 or num_chunks < 2:
                return total_pages, []
            k = min(num_chunks, eff_pages // 4)
            q, r = divmod(eff_pages, k)
            chunks: list[tuple[int, bytes]] = []
            total_chunk_bytes = 0
            start = 0
            for i in range(k):
                end = start + q + (1 if i < r else 0)
                sub = pdfium.PdfDocument.new()
                try:
                    sub.import_pages(pdf, list(range(start, end)))
                    buf = io.BytesIO()
                    sub.save(buf)
                    chunk_bytes = buf.getvalue()
                finally:
                    sub.close()
                total_chunk_bytes += len(chunk_bytes)
                if total_chunk_bytes > max_total_chunk_bytes:
                    return total_pages, []
                chunks.append((start, chunk_bytes))
                start = end
            return total_pages, chunks
        finally:
            pdf.close()


def _validate_ooxml_zip(
    file_path: Path,
    *,
    max_uncompressed_bytes: int = 256 * 1024 * 1024,
    max_entries: int = 5000,
    max_ratio: int = 100,
) -> None:
    """Reject ZIP-bomb or overly dense OOXML archives before loading them into DOM parsers."""
    import zipfile

    with zipfile.ZipFile(file_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise ValueError(
                f"OOXML archive exceeds max entry count ({len(infos)} > {max_entries}): {file_path.name}"
            )
        total_uncompressed = 0
        for info in infos:
            total_uncompressed += info.file_size
            if total_uncompressed > max_uncompressed_bytes:
                raise ValueError(
                    f"OOXML archive exceeds max uncompressed size ({total_uncompressed} > {max_uncompressed_bytes}): {file_path.name}"
                )
            if info.compress_size > 0 and info.file_size > 1024 * 1024:
                ratio = info.file_size / info.compress_size
                if ratio > max_ratio:
                    raise ValueError(
                        f"OOXML entry exceeds max compression ratio ({info.filename}: {ratio:.1f}x > {max_ratio}x): {file_path.name}"
                    )


def _rows_to_markdown_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    col_count = max((len(r) for r in rows), default=0)
    if col_count == 0:
        return ""
    norm_rows = []
    for r in rows:
        padded = [str(c or "").replace("\n", " ").replace("|", "\\|").strip() for c in r]
        padded += [""] * (col_count - len(padded))
        norm_rows.append(padded[:col_count])
    header = "| " + " | ".join(norm_rows[0]) + " |"
    sep = "| " + " | ".join(["---"] * col_count) + " |"
    body = ["| " + " | ".join(r) + " |" for r in norm_rows[1:]]
    return "\n".join([header, sep, *body])


def extract_markdown_tables(text: str, page_num: int) -> list[dict[str, Any]]:
    """Extract intact Markdown pipe tables from a page and serialize each also to CSV."""
    lines = text.splitlines()
    tables: list[dict[str, Any]] = []
    i = 0
    tbl_idx = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("|") and "|" in line[1:] and i + 1 < len(lines):
            sep = lines[i + 1].strip()
            if re.match(r"^\|[\s:\-\|]+\|$", sep):
                block_lines = [lines[i], lines[i + 1]]
                j = i + 2
                while j < len(lines) and lines[j].strip().startswith("|"):
                    block_lines.append(lines[j])
                    j += 1
                md = "\n".join(block_lines)
                rows: list[list[str]] = []
                for idx, raw_row in enumerate(block_lines):
                    if idx == 1:
                        continue
                    inner = raw_row.strip()
                    if inner.startswith("|"):
                        inner = inner[1:]
                    if inner.endswith("|") and not inner.endswith("\\|"):
                        inner = inner[:-1]
                    cells = [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", inner)]
                    rows.append(cells)
                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerows(rows)
                tbl_idx += 1
                tables.append(
                    {
                        "page_num": page_num,
                        "table_idx": tbl_idx,
                        "markdown": md,
                        "csv_text": buf.getvalue().strip(),
                        "row_count": len(rows),
                        "col_count": max((len(r) for r in rows), default=0),
                    }
                )
                i = j
                continue
        i += 1
    return tables


_ENTITY_CHUNK_SIZE = 200_000
_ENTITY_CHUNK_OVERLAP = 1_000


def _normalize_money_number(raw_num: str) -> str:
    """Normalize monetary numbers across EU/US thousands and decimal separators."""
    s = (raw_num or "").replace("\u00a0", "").replace(" ", "").strip()
    if not s:
        return ""
    if "." in s and "," in s:
        if s.rfind(",") > s.rfind("."):
            return s.replace(".", "").replace(",", ".")
        return s.replace(",", "")
    if "," in s:
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+", s):
            return s.replace(",", "")
        return s.replace(",", ".")
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", s):
        return s.replace(".", "")
    return s


def _extract_entities_chunk(
    text: str,
    page_num: int,
    entities: list[dict[str, Any]],
    seen: set[tuple[str, str]],
) -> None:
    mask_chars = list(text)

    def _mask_span(start: int, end: int) -> None:
        for idx in range(max(0, start), min(len(mask_chars), end)):
            mask_chars[idx] = " "

    def _add(etype: str, val: str, norm: str) -> None:
        dedup_norm = f"{norm}:{extract_currency_code(val)}" if etype == "money" else norm
        key = (etype, dedup_norm)
        if norm and key not in seen:
            seen.add(key)
            entities.append(
                {
                    "page_num": page_num,
                    "entity_type": etype,
                    "value": val.strip(),
                    "normalized_value": norm,
                }
            )

    # 1. Extract long structured IDs first and mask them so PHONE_RE cannot slice substrings out of IBAN/INN/accounts
    for m in IBAN_RE.finditer(text):
        raw = " ".join(m.group(1).split())
        compact = re.sub(r"[\s\-]+", "", raw)
        if 15 <= len(compact) <= 34 and sum(ch.isdigit() for ch in compact) >= 10:
            _add("iban", raw, compact.lower())
            _mask_span(m.start(), m.end())

    for m in re.finditer(r"\b\d{20}\b", text):
        _mask_span(m.start(), m.end())

    for m in re.finditer(r"\b\d{2}:\d{2}:\d{6,7}:\d{1,6}\b", text):
        _mask_span(m.start(), m.end())

    for m in INN_RE.finditer(text):
        _add("inn", m.group(1), m.group(1))
        _mask_span(m.start(1), m.end(1))

    for m in KPP_RE.finditer(text):
        _add("kpp", m.group(1), m.group(1))
        _mask_span(m.start(1), m.end(1))

    for m in OGRN_RE.finditer(text):
        _add("ogrn", m.group(1), m.group(1))
        _mask_span(m.start(1), m.end(1))

    for m in TAX_ID_EU_RE.finditer(text):
        raw = " ".join(m.group(1).strip(".,;:").split())
        compact = re.sub(r"[\s\-]+", "", raw)
        if sum(ch.isdigit() for ch in compact) >= 8:
            _add("tax_id_eu", raw, compact.lower())
            _mask_span(m.start(1), m.end(1))

    for m in CASE_NUM_RE.finditer(text):
        raw = m.group(1).strip(".,;:")
        if sum(ch.isdigit() for ch in raw) >= 2:
            _add("case_number", raw, raw.lower())
            _mask_span(m.start(1), m.end(1))

    masked_text = "".join(mask_chars)
    for m in PHONE_RE.finditer(masked_text):
        raw = m.group(0).strip()
        digits = "".join(ch for ch in raw if ch.isdigit())
        if len(digits) == 11 and digits.startswith("8"):
            digits = "7" + digits[1:]
        if 10 <= len(digits) <= 15:
            _add("phone", raw, digits)

    for m in EMAIL_RE.finditer(text):
        val = m.group(0)
        _add("email", val, val.lower())

    for m in DATE_RE.finditer(text):
        val = m.group(0)
        norm = normalize_multilingual_date(val)
        if norm:
            _add("date", val, norm)

    for m in _SHORT_YEAR_DATE_RE.finditer(text):
        val = m.group(1)
        norm = normalize_multilingual_date(val)
        if norm:
            _add("date", val, norm)

    for m in DOC_NUM_RE.finditer(text):
        val = m.group(1).strip(".,;:")
        if val.isdigit() and len(val) == 4 and 1900 <= int(val) <= 2100:
            continue
        if val.isdigit() and len(val) == 20:
            continue
        if normalize_multilingual_date(val):
            continue
        if any(ch.isdigit() for ch in val):
            _add("doc_number", val, val.lower())

    for m in MONEY_RE.finditer(text):
        raw_num = m.group("num_post") or m.group("num_pre") or ""
        norm = _normalize_money_number(raw_num)
        _add("money", m.group(0).strip(), norm)


def extract_entities(text: str, page_num: int) -> list[dict[str, Any]]:
    """Deterministic extraction of phones, emails, INN/KPP/OGRN, IBAN, dates, contract numbers, and sums."""
    if not text:
        return []
    entities: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    if len(text) <= _ENTITY_CHUNK_SIZE:
        _extract_entities_chunk(text, page_num, entities, seen)
        return entities
    step = _ENTITY_CHUNK_SIZE - _ENTITY_CHUNK_OVERLAP
    pos = 0
    while pos < len(text):
        chunk = text[pos : pos + _ENTITY_CHUNK_SIZE]
        _extract_entities_chunk(chunk, page_num, entities, seen)
        if pos + _ENTITY_CHUNK_SIZE >= len(text):
            break
        pos += step
    return entities


CORE_ENTITY_TAG_TYPES = {
    "phone",
    "email",
    "inn",
    "kpp",
    "ogrn",
    "date",
    "doc_number",
    "money",
    "iban",
    "case_number",
    "tax_id_eu",
}

DEFAULT_TAG_DEFINITIONS: list[dict[str, Any]] = [
    {"tag_type": "phone", "label": "Телефон", "description": "Контактные телефоны (+7 / 8 / международные)", "regex_pattern": "", "table_column_hints": ["телефон", "тел.", "моб.", "phone", "контакт"], "link_documents": True, "is_builtin": True},
    {"tag_type": "inn", "label": "ИНН", "description": "Идентификационный номер налогоплательщика (10 или 12 цифр)", "regex_pattern": "", "table_column_hints": ["инн", "inn"], "link_documents": True, "is_builtin": True},
    {"tag_type": "kpp", "label": "КПП", "description": "Код причины постановки на учёт (9 цифр)", "regex_pattern": "", "table_column_hints": ["кпп", "kpp"], "link_documents": True, "is_builtin": True},
    {"tag_type": "ogrn", "label": "ОГРН/ОГРНИП", "description": "Основной государственный регистрационный номер (13 или 15 цифр)", "regex_pattern": "", "table_column_hints": ["огрн", "огрнип", "ogrn"], "link_documents": True, "is_builtin": True},
    {"tag_type": "email", "label": "Email", "description": "Адреса электронной почты", "regex_pattern": "", "table_column_hints": ["email", "e-mail", "почта"], "link_documents": True, "is_builtin": True},
    {"tag_type": "date", "label": "Дата", "description": "Даты документов, операций и сроков", "regex_pattern": "", "table_column_hints": ["дата", "срок", "период", "date", "datum", "fecha", "data", "日付", "날짜", "日期"], "link_documents": False, "is_builtin": True},
    {"tag_type": "doc_number", "label": "Номер документа", "description": "Номера договоров, счетов, актов, УПД, приказов", "regex_pattern": "", "table_column_hints": ["№ документа", "номер договора", "номер счета", "номер счёта", "упд", "invoice no", "contract no", "rechnungsnummer", "factura", "facture"], "link_documents": True, "is_builtin": True},
    {"tag_type": "money", "label": "Сумма", "description": "Денежные суммы в рублях и валюте", "regex_pattern": "", "table_column_hints": ["сумма", "итого", "стоимость", "цена", "оплата", "к оплате", "amount", "total", "betrag", "importe", "montant", "valor", "importo", "金额", "金額", "금액"], "link_documents": False, "is_builtin": True},
    {"tag_type": "iban", "label": "IBAN", "description": "Международный банковский счёт IBAN", "regex_pattern": "", "table_column_hints": ["iban", "банковский счет", "konto", "bankverbindung"], "link_documents": True, "is_builtin": True},
    {"tag_type": "case_number", "label": "Номер дела (BG-Nr / Az.)", "description": "Номера дел ведомств (BG-Nr, Aktenzeichen, Kundennummer, Дело №)", "regex_pattern": "", "table_column_hints": ["bg-nr", "aktenzeichen", "kundennummer", "номер дела", "дело"], "link_documents": True, "is_builtin": True},
    {"tag_type": "tax_id_eu", "label": "Налоговый ID (Steuer-ID / VAT)", "description": "Европейский/немецкий налоговый или VAT номер (Steuer-ID, W-IdNr, USt-IdNr)", "regex_pattern": "", "table_column_hints": ["steuer-id", "steuerid", "w-idnr", "ust-idnr", "vat"], "link_documents": True, "is_builtin": True},
    {"tag_type": "bik", "label": "БИК", "description": "Банковский идентификационный код (9 цифр)", "regex_pattern": r"(?:БИК|BIK)\s*[:№#]?\s*(\d{9})\b", "table_column_hints": ["бик", "bik"], "link_documents": True, "is_builtin": True},
    {"tag_type": "bank_account", "label": "Расчётный / корр. счёт", "description": "20-значный банковский счёт (р/с, к/с)", "regex_pattern": r"(?:р/с|р\.с\.|к/с|к\.с\.|расч[её]тный\s+сч[её]т|корр\.?\s+сч[её]т)\s*[:№#]?\s*(\d{20})\b", "table_column_hints": ["р/с", "расчетный счет", "расчётный счёт", "счет получателя"], "link_documents": True, "is_builtin": True},
    {"tag_type": "cadastral_number", "label": "Кадастровый номер", "description": "Кадастровый номер объекта недвижимости", "regex_pattern": r"\b(\d{2}:\d{2}:\d{6,7}:\d{1,6})\b", "table_column_hints": ["кадастровый", "кадастр"], "link_documents": True, "is_builtin": True},
    {"tag_type": "sku", "label": "Артикул / SKU", "description": "Товарные артикулы и коды позиций в тексте и таблицах", "regex_pattern": r"(?:артикул|арт\.|sku)\s*[:№#]?\s*([A-Za-zА-Яа-я0-9][A-Za-zА-Яа-я0-9\-_/\.]{1,30})", "table_column_hints": ["артикул", "sku", "код товара", "код позиции", "part no", "artikel", "código", "référence"], "link_documents": True, "is_builtin": True},
    {"tag_type": "counterparty", "label": "Контрагент", "description": "Поставщики, заказчики, покупатели из таблиц", "regex_pattern": "", "table_column_hints": ["контрагент", "поставщик", "заказчик", "покупатель", "плательщик", "получатель", "vendor", "client", "supplier", "cliente", "fournisseur"], "link_documents": True, "is_builtin": True},
    {"tag_type": "vat", "label": "НДС", "description": "Ставка или сумма НДС", "regex_pattern": r"(?:НДС|без\s+НДС)\s*[:\-]?\s*(\d{1,2}\s*%|\d[\d\s\u00a0]*(?:[.,]\d{2})?|не\s+облагается)", "table_column_hints": ["ндс", "ставка ндс", "сумма ндс"], "link_documents": False, "is_builtin": True},
    {"tag_type": "organization", "label": "Организация / ведомство", "description": "Компании, ведомства, учреждения и отправители", "regex_pattern": "", "table_column_hints": ["организация", "компания", "контрагент", "ведомство", "отправитель", "получатель", "behörde", "firma"], "link_documents": True, "is_builtin": True},
    {"tag_type": "person", "label": "Персона / ФИО", "description": "Имена сотрудников, руководителей и контактных лиц", "regex_pattern": "", "table_column_hints": ["фио", "полное имя", "сотрудник", "руководитель", "контакт", "клиент", "получатель", "full name", "person name", "contact name"], "link_documents": True, "is_builtin": True},
    {"tag_type": "project", "label": "Проект / тема", "description": "Названия проектов, объектов и направлений", "regex_pattern": "", "table_column_hints": ["проект", "объект", "направление", "project"], "link_documents": True, "is_builtin": True},
    {"tag_type": "deadline", "label": "Срок / дедлайн", "description": "Крайние сроки исполнения и подачи документов", "regex_pattern": "", "table_column_hints": ["срок", "дедлайн", "frist", "deadline"], "link_documents": False, "is_builtin": True},
    {"tag_type": "due_date", "label": "Срок оплаты", "description": "Крайняя дата оплаты счёта (Due date / Zahlbar bis / Срок оплаты)", "regex_pattern": r"(?<!\w)(?:срок\s+оплаты|оплатить\s+до|due\s+date|payment\s+due|payable\s+by|zahlbar\s+bis|fällig\s+am|zahlungsziel|échéance|vencimiento)\s*[:\-]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}[./-]\d{1,2}[./-]\d{2,4})", "table_column_hints": ["срок оплаты", "due date", "zahlbar bis", "zahlungsziel"], "link_documents": False, "is_builtin": True},
    {"tag_type": "expiry_date", "label": "Срок действия", "description": "Дата окончания действия договора/документа (Valid until / Gültig bis / Действует до)", "regex_pattern": r"(?<!\w)(?:действует\s+до|срок\s+действия\s+до|valid\s+until|expires\s+on|expiry\s+date|expiration\s+date|gültig\s+bis|vertragsende|laufzeit\s+bis)\s*[:\-]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}[./-]\d{1,2}[./-]\d{2,4})", "table_column_hints": ["действует до", "valid until", "expiry date", "gültig bis"], "link_documents": False, "is_builtin": True},
    {"tag_type": "doctor", "label": "Врач / специалист", "description": "Лечащие врачи, профильные специалисты", "regex_pattern": "", "table_column_hints": ["врач", "доктор", "терапевт", "специалист", "arzt", "dr.", "doctor"], "link_documents": True, "is_builtin": True},
    {"tag_type": "clinic", "label": "Клиника / праксис", "description": "Медицинские клиники, больницы, лаборатории и праксисы", "regex_pattern": "", "table_column_hints": ["клиника", "поликлиника", "больница", "лаборатория", "praxis", "klinik", "krankenhaus", "mvz"], "link_documents": True, "is_builtin": True},
    {"tag_type": "medication", "label": "Назначение / препарат", "description": "Лекарства, рецепты, схемы и дозировки", "regex_pattern": "", "table_column_hints": ["препарат", "лекарство", "рецепт", "дозировка", "medikament", "rezept", "wirkstoff"], "link_documents": False, "is_builtin": True},
    {"tag_type": "address", "label": "Адрес", "description": "Адреса встреч, клиник, приёмов и организаций", "regex_pattern": "", "table_column_hints": ["адрес", "улица", "кабинет", "adresse", "anschrift", "straße"], "link_documents": False, "is_builtin": True},
    {"tag_type": "insurance_number", "label": "Страховой полис", "description": "Номер полиса ОМС/ДМС или Versichertennummer", "regex_pattern": r"(?:Versichertennummer|Krankenkassennummer|Полис\s*ОМС|Страховой\s*полис)\s*[:№#]?\s*([A-ZА-Я0-9][A-ZА-Я0-9\-]{6,20})", "table_column_hints": ["полис", "омс", "дмс", "versichertennummer", "krankenkasse"], "link_documents": True, "is_builtin": True},
]


_CAT_MAP: dict[Any, str] = {
    _re_parser.CATEGORY_DIGIT: "d",
    _re_parser.CATEGORY_NOT_DIGIT: "D",
    _re_parser.CATEGORY_WORD: "w",
    _re_parser.CATEGORY_NOT_WORD: "W",
    _re_parser.CATEGORY_SPACE: "s",
    _re_parser.CATEGORY_NOT_SPACE: "S",
}
_CAT_RE: dict[str, re.Pattern[str]] = {k: re.compile(rf"\{k}") for k in "dwsDWS"}
_CAT_DISJOINT_PAIRS = frozenset(
    {
        ("d", "D"), ("D", "d"),
        ("w", "W"), ("W", "w"),
        ("s", "S"), ("S", "s"),
        ("d", "s"), ("s", "d"),
        ("w", "s"), ("s", "w"),
        ("d", "W"), ("W", "d"),
    }
)
_CAT_COVERS = frozenset(
    {
        ("d", "d"), ("d", "w"), ("d", "S"),
        ("w", "w"), ("w", "S"),
        ("s", "s"), ("s", "D"), ("s", "W"),
        ("D", "D"), ("W", "W"), ("S", "S"),
    }
)


@dataclass(frozen=True)
class _CharSet:
    is_any: bool = False
    negated: bool = False
    intervals: tuple[tuple[int, int], ...] = ()
    cats: frozenset[str] = frozenset()


def _merge_intervals(ranges: list[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    if not ranges:
        return ()
    ordered = sorted(ranges)
    merged: list[tuple[int, int]] = [ordered[0]]
    for lo, hi in ordered[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi + 1:
            if hi > prev_hi:
                merged[-1] = (prev_lo, hi)
        else:
            merged.append((lo, hi))
    return tuple(merged)


def _fold_range(lo: int, hi: int) -> list[tuple[int, int]]:
    if hi - lo > 256:
        return [(lo, hi)]
    out: list[tuple[int, int]] = [(lo, hi)]
    for cp in range(lo, hi + 1):
        ch = chr(cp)
        lc = ch.lower()
        if len(lc) == 1 and ord(lc) != cp:
            out.append((ord(lc), ord(lc)))
        uc = ch.upper()
        if len(uc) == 1 and ord(uc) != cp:
            out.append((ord(uc), ord(uc)))
    return out


def _intervals_intersect(a: tuple[tuple[int, int], ...], b: tuple[tuple[int, int], ...]) -> bool:
    i = j = 0
    while i < len(a) and j < len(b):
        if a[i][1] < b[j][0]:
            i += 1
        elif b[j][1] < a[i][0]:
            j += 1
        else:
            return True
    return False


def _intervals_subtract(
    src: tuple[tuple[int, int], ...],
    excl: tuple[tuple[int, int], ...],
) -> list[tuple[int, int]]:
    if not src or not excl:
        return list(src)
    out: list[tuple[int, int]] = []
    j = 0
    for lo, hi in src:
        cur = lo
        while j < len(excl) and excl[j][1] < cur:
            j += 1
        k = j
        while k < len(excl) and excl[k][0] <= hi:
            ex_lo, ex_hi = excl[k]
            if ex_lo > cur:
                out.append((cur, ex_lo - 1))
            if ex_hi >= hi:
                cur = hi + 1
                break
            cur = ex_hi + 1
            k += 1
        if cur <= hi:
            out.append((cur, hi))
    return out


def _interval_matches_cat(intervals: tuple[tuple[int, int], ...], cat: str) -> bool:
    cre = _CAT_RE[cat]
    for lo, hi in intervals:
        if hi - lo > 512:
            return True
        for cp in range(lo, hi + 1):
            if cre.match(chr(cp)):
                return True
    return False


def _charset_overlaps(a: _CharSet, b: _CharSet) -> bool:
    if a.is_any or b.is_any:
        return True
    if a.negated and b.negated:
        return True
    if a.negated or b.negated:
        neg, pos = (a, b) if a.negated else (b, a)
        for pc in pos.cats:
            if not any((pc, nc) in _CAT_COVERS for nc in neg.cats):
                return True
        rem = _intervals_subtract(pos.intervals, neg.intervals)
        if not rem:
            return False
        if not neg.cats:
            return True
        for lo, hi in rem:
            if hi - lo > 512:
                return True
            for cp in range(lo, hi + 1):
                ch = chr(cp)
                if not any(_CAT_RE[nc].match(ch) for nc in neg.cats):
                    return True
        return False
    if _intervals_intersect(a.intervals, b.intervals):
        return True
    for ca in a.cats:
        for cb in b.cats:
            if (ca, cb) not in _CAT_DISJOINT_PAIRS:
                return True
    if any(_interval_matches_cat(a.intervals, cb) for cb in b.cats):
        return True
    if any(_interval_matches_cat(b.intervals, ca) for ca in a.cats):
        return True
    return False


def _strip_group_prefix(body: str) -> str:
    if body.startswith(("?:", "?>", "?=", "?!", "?<=", "?<!")):
        if body.startswith(("?<=", "?<!")):
            return body[3:]
        return body[2:]
    if body.startswith("?P<"):
        end_gt = body.find(">")
        if end_gt != -1:
            return body[end_gt + 1 :]
    m_flag = re.match(r"^\?[aiLmsux]+(?:-[imsx]+)?:", body)
    if m_flag:
        return body[len(m_flag.group(0)) :]
    return body


def _split_top_level_alternations(body: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    in_class = False
    class_start = -1
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == "\\":
            i += 2
            continue
        if in_class:
            if ch == "]" and i > class_start and not (i == class_start + 1 and body[class_start] == "^"):
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            class_start = i + 1
            i += 1
            continue
        if ch == "(":
            if body.startswith("(?#", i):
                end_c = body.find(")", i + 3)
                if end_c != -1:
                    i = end_c + 1
                    continue
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if ch == "|" and depth == 0:
            parts.append(body[start:i])
            start = i + 1
        i += 1
    parts.append(body[start:])
    return parts


def _node_to_charset(op: Any, av: Any) -> _CharSet | None:
    if op == _re_parser.ANY:
        return _CharSet(is_any=True)
    if op == _re_parser.LITERAL:
        return _CharSet(intervals=_merge_intervals(_fold_range(av, av)))
    if op == _re_parser.NOT_LITERAL:
        return _CharSet(negated=True, intervals=_merge_intervals(_fold_range(av, av)))
    if op == _re_parser.IN:
        negated = False
        ranges: list[tuple[int, int]] = []
        cats: set[str] = set()
        for sub_op, sub_av in av:
            if sub_op == _re_parser.NEGATE:
                negated = True
            elif sub_op == _re_parser.LITERAL:
                ranges.extend(_fold_range(sub_av, sub_av))
            elif sub_op == _re_parser.RANGE:
                ranges.extend(_fold_range(sub_av[0], sub_av[1]))
            elif sub_op == _re_parser.CATEGORY:
                mapped = _CAT_MAP.get(sub_av)
                if mapped is None:
                    return _CharSet(is_any=True)
                cats.add(mapped)
        return _CharSet(negated=negated, intervals=_merge_intervals(ranges), cats=frozenset(cats))
    return None


def _ast_prefixes(subpattern: Any, max_len: int = 8, max_paths: int = 16) -> list[tuple[_CharSet, ...]] | None:
    paths: list[tuple[_CharSet, ...]] = [()]
    for op, av in subpattern:
        if op in (_re_parser.AT, _re_parser.ASSERT, _re_parser.ASSERT_NOT):
            continue
        if op == _re_parser.SUBPATTERN:
            inner = _ast_prefixes(av[3], max_len=max_len, max_paths=max_paths)
            if inner is None:
                return None
            next_paths = [(p + s)[:max_len] for p in paths for s in inner]
        elif op == _re_parser.BRANCH:
            next_paths = []
            for alt in av[1]:
                inner = _ast_prefixes(alt, max_len=max_len, max_paths=max_paths)
                if inner is None:
                    return None
                next_paths.extend((p + s)[:max_len] for p in paths for s in inner)
        elif op in (_re_parser.MAX_REPEAT, _re_parser.MIN_REPEAT):
            lo, hi, inner_pat = av
            inner = _ast_prefixes(inner_pat, max_len=max_len, max_paths=max_paths)
            if inner is None:
                return None
            next_paths = list(paths) if lo == 0 else []
            cur_reps = list(paths) if lo > 0 else list(paths)
            if lo > 0:
                for _ in range(min(lo, max_len)):
                    cur_reps = [(p + s)[:max_len] for p in cur_reps for s in inner]
                    if len(cur_reps) > max_paths:
                        return None
                next_paths = cur_reps
            else:
                one_reps = [(p + s)[:max_len] for p in paths for s in inner]
                next_paths.extend(one_reps)
            if hi != lo and len(next_paths) > max_paths:
                return None
        elif op == _re_parser.GROUPREF:
            return None
        else:
            cs = _node_to_charset(op, av)
            if cs is None:
                return None
            next_paths = [(p + (cs,))[:max_len] for p in paths]
        if len(next_paths) > max_paths:
            return None
        paths = next_paths
        if all(len(p) >= max_len for p in paths):
            break
    return paths


def _prefixes_overlap(a: tuple[_CharSet, ...], b: tuple[_CharSet, ...]) -> bool:
    for idx in range(min(len(a), len(b))):
        if not _charset_overlaps(a[idx], b[idx]):
            return False
    return True


def _has_overlapping_quantified_alternation(group_body: str) -> bool:
    body = _strip_group_prefix(group_body)
    branches = _split_top_level_alternations(body)
    unwrap_depth = 0
    while len(branches) == 1 and unwrap_depth < 8:
        cand = branches[0].strip()
        if not (cand.startswith("(") and cand.endswith(")")):
            return False
        inner_depth = 0
        in_class = False
        class_start = -1
        wraps_whole = True
        idx = 0
        while idx < len(cand):
            ch = cand[idx]
            if ch == "\\":
                idx += 2
                continue
            if in_class:
                if ch == "]" and idx > class_start and not (idx == class_start + 1 and cand[class_start] == "^"):
                    in_class = False
                idx += 1
                continue
            if ch == "[":
                in_class = True
                class_start = idx + 1
                idx += 1
                continue
            if ch == "(":
                if cand.startswith("(?#", idx):
                    end_c = cand.find(")", idx + 3)
                    if end_c != -1:
                        idx = end_c + 1
                        continue
                inner_depth += 1
            elif ch == ")":
                inner_depth -= 1
                if inner_depth == 0 and idx != len(cand) - 1:
                    wraps_whole = False
                    break
            idx += 1
        if not wraps_whole:
            return False
        body = _strip_group_prefix(cand[1:-1])
        branches = _split_top_level_alternations(body)
        unwrap_depth += 1
    if len(branches) < 2:
        return False

    branch_prefix_sets: list[list[tuple[_CharSet, ...]]] = []
    for br in branches:
        try:
            ast = _re_parser.parse(br, re.IGNORECASE)
        except re.error:
            return True
        prefixes = _ast_prefixes(ast)
        if prefixes is None or any(len(p) == 0 for p in prefixes):
            return True
        branch_prefix_sets.append(prefixes)

    comparisons = 0
    for i in range(len(branch_prefix_sets)):
        for j in range(i + 1, len(branch_prefix_sets)):
            for pa in branch_prefix_sets[i]:
                for pb in branch_prefix_sets[j]:
                    comparisons += 1
                    if comparisons > 2048:
                        return True
                    if _prefixes_overlap(pa, pb):
                        return True
    return False


def _has_nested_redos_quantifier(pattern: str) -> bool:
    """Detect nested quantifiers and overlapping quantified alternations (catastrophic backtracking)."""
    try:
        _re_parser.parse(pattern, re.IGNORECASE)
    except re.error:
        return False

    stack: list[dict[str, Any]] = []
    in_class = False
    class_start = -1
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if in_class:
            if ch == "]" and i > class_start and not (i == class_start + 1 and pattern[class_start] == "^"):
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            class_start = i + 1
            i += 1
            continue
        if ch == "(":
            # Skip inline comments (?#...)
            if pattern.startswith("(?#", i):
                end_c = pattern.find(")", i + 3)
                if end_c != -1:
                    i = end_c + 1
                    continue
            stack.append({"has_unfixed": False, "unfixed_count": 0, "body_start": i + 1})
            i += 1
            continue
        if ch == ")":
            frame = stack.pop() if stack else {"has_unfixed": False, "unfixed_count": 0, "body_start": None}
            j = i + 1
            has_outer_quant = False
            outer_unbounded = False
            if j < n and pattern[j] in "+*?{":
                if pattern[j] == "{":
                    m_q = re.match(r"\{(\d+)(?:,(\d*))?\}", pattern[j:])
                    if m_q:
                        has_outer_quant = True
                        lo, hi = int(m_q.group(1)), m_q.group(2)
                        outer_unbounded = (hi == "") or (hi is not None and int(hi) != lo)
                        j += len(m_q.group(0))
                else:
                    has_outer_quant = True
                    outer_unbounded = pattern[j] in "+*"
                    j += 1
                if j < n and pattern[j] in "?+":
                    j += 1
            if has_outer_quant and (frame["has_unfixed"] or (outer_unbounded and frame["unfixed_count"] >= 1)):
                return True
            if outer_unbounded and frame["body_start"] is not None:
                group_body = pattern[frame["body_start"] : i]
                if "|" in group_body and _has_overlapping_quantified_alternation(group_body):
                    return True
            if stack:
                if frame["has_unfixed"] or outer_unbounded:
                    stack[-1]["has_unfixed"] = True
                stack[-1]["unfixed_count"] += frame["unfixed_count"] + (1 if outer_unbounded else 0)
            i = j
            continue
        if ch in "+*":
            if stack:
                stack[-1]["has_unfixed"] = True
                stack[-1]["unfixed_count"] += 1
            i += 1
            if i < n and pattern[i] in "?+":
                i += 1
            continue
        if ch == "{":
            m_q = re.match(r"\{(\d+)(?:,(\d*))?\}", pattern[i:])
            if m_q:
                lo, hi = int(m_q.group(1)), m_q.group(2)
                if (hi == "") or (hi is not None and int(hi) != lo):
                    if stack:
                        stack[-1]["has_unfixed"] = True
                        stack[-1]["unfixed_count"] += 1
                i += len(m_q.group(0))
                if i < n and pattern[i] in "?+":
                    i += 1
                continue
        i += 1
    return False


def validate_tag_regex(pattern: str) -> re.Pattern[str] | None:
    """Compile and validate a tag regex, rejecting invalid syntax, empty-string matches, or ReDoS."""
    cleaned = (pattern or "").strip()
    if not cleaned:
        return None
    if len(cleaned) > 512:
        raise ValueError("Regex pattern exceeds 512 characters limit.")
    if _has_nested_redos_quantifier(cleaned):
        raise ValueError("Регулярное выражение содержит небезопасные вложенные квантификаторы (риск ReDoS).")
    try:
        compiled = re.compile(cleaned, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"Некорректное регулярное выражение: {exc}") from exc
    if compiled.search("") is not None:
        raise ValueError("Регулярное выражение не должно совпадать с пустой строкой.")
    return compiled


def build_regex_from_example(example: str) -> str:
    """Generate a safe, anchored pattern from a human example such as 'КД-2026/15' or 'PRJ-9042'."""
    sample = " ".join((example or "").strip().split())
    if not sample:
        raise ValueError("Укажите непустой пример для генерации правила.")
    tokens = re.findall(r"[A-Za-zА-Яа-яЁё]+|\d+|[^A-Za-zА-Яа-яЁё\d]+", sample)
    parts: list[str] = []
    seen_prefix = False
    for tok in tokens:
        if tok.isalpha():
            if not seen_prefix and len(tok) <= 8:
                parts.append(re.escape(tok))
                seen_prefix = True
            else:
                parts.append(r"[A-Za-zА-Яа-яЁё]{1,16}")
        elif tok.isdigit():
            parts.append(r"\d{1,12}")
            seen_prefix = True
        else:
            parts.append(r"\s*" if tok.isspace() else re.escape(tok))
    pattern = "(" + "".join(parts) + ")"
    validate_tag_regex(pattern)
    return pattern


def normalize_tag_value(tag_type: str, raw_val: str) -> str:
    """Normalize extracted tag values consistently across documents and tables."""
    val = " ".join(str(raw_val or "").strip().split())
    if not val:
        return ""
    if tag_type == "phone":
        digits = "".join(ch for ch in val if ch.isdigit())
        if len(digits) == 11 and digits.startswith("8"):
            digits = "7" + digits[1:]
        return digits if 7 <= len(digits) <= 15 else val.lower()
    if tag_type in {"date", "due_date", "expiry_date", "deadline"}:
        return normalize_multilingual_date(val) or val.lower()
    if tag_type == "money":
        m = re.search(rf"({_MONEY_NUM})", val)
        if m:
            return _normalize_money_number(m.group(1))
    if tag_type in {"inn", "kpp", "ogrn", "bik", "bank_account"}:
        digits = "".join(ch for ch in val if ch.isdigit())
        if digits:
            return digits
    if tag_type in {"iban", "tax_id_eu"}:
        return re.sub(r"[\s\-]+", "", val).lower()
    if tag_type == "case_number":
        return val.strip(".,;:").lower()
    if tag_type in {"organization", "counterparty"}:
        cleaned = re.sub(r'[«»"“”„\']+', " ", val)
        cleaned = " ".join(cleaned.split()).lower()
        return cleaned
    return val.lower()


def extract_dynamic_tags_from_page_and_tables(
    page_num: int,
    page_text: str,
    page_tables: list[dict[str, Any]],
    tag_defs: list[dict[str, Any]],
    base_entities: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Extract built-in and dynamic tags from both page text and parsed tables."""
    results: list[dict[str, Any]] = []
    seen: set[tuple[int, int, str, str]] = set()

    def _add(table_idx: int, row_idx: int, tag_type: str, value: str, norm: str, source: str) -> None:
        clean_val = " ".join(str(value or "").strip().split())
        if not clean_val or not norm or len(clean_val) > 200:
            return
        if tag_type == "doc_number" and norm.isdigit() and len(norm) == 4 and 1900 <= int(norm) <= 2100:
            return
        dedup_norm = f"{norm}:{extract_currency_code(clean_val)}" if tag_type == "money" else norm
        key = (page_num, table_idx, tag_type, dedup_norm)
        if key not in seen:
            seen.add(key)
            results.append(
                {
                    "page_num": page_num,
                    "table_idx": table_idx,
                    "row_idx": row_idx,
                    "tag_type": tag_type,
                    "value": clean_val,
                    "normalized_value": norm,
                    "source": source,
                }
            )

    ents = base_entities if base_entities is not None else extract_entities(page_text, page_num)
    for e in ents:
        _add(0, 0, e["entity_type"], e["value"], e["normalized_value"], "parser")

    compiled_rules: list[tuple[dict[str, Any], re.Pattern[str]]] = []
    for td in tag_defs:
        pat = str(td.get("regex_pattern") or "").strip()
        if not pat:
            continue
        try:
            comp = validate_tag_regex(pat)
        except ValueError:
            continue
        if comp is not None:
            compiled_rules.append((td, comp))

    # Apply regex-based rules to page text
    for td, comp in compiled_rules:
        ttype = str(td["tag_type"])
        src = "parser" if td.get("is_builtin") else "custom_rule"
        for m in comp.finditer(page_text):
            raw = m.group(1) if (m.lastindex and m.lastindex >= 1 and m.group(1) is not None) else m.group(0)
            norm = normalize_tag_value(ttype, raw)
            _add(0, 0, ttype, raw, norm, src)

    # Extract entities, regex rules, and column-hint tags from each table on this page
    skip_cell_vals = {
        "-", "—", "–", "нет", "да", "ок", "ok", "н/д", "n/a", "null", "none",
        "итого", "всего", "0", "0.00", "ооо", "ип", "зао", "оао", "gmbh", "ag",
        "ug", "kg", "москва", "санкт-петербург", "berlin", "münchen", "россия",
        "deutschland", "germany",
    }
    for tbl in page_tables:
        t_idx = int(tbl.get("table_idx", 1) or 1)
        t_md = str(tbl.get("markdown") or "")
        if t_md:
            for e in extract_entities(t_md, page_num):
                _add(t_idx, 0, e["entity_type"], e["value"], e["normalized_value"], "table_parser")
            for td, comp in compiled_rules:
                ttype = str(td["tag_type"])
                src = "table_parser" if td.get("is_builtin") else "custom_rule"
                for m in comp.finditer(t_md):
                    raw = m.group(1) if (m.lastindex and m.lastindex >= 1 and m.group(1) is not None) else m.group(0)
                    norm = normalize_tag_value(ttype, raw)
                    _add(t_idx, 0, ttype, raw, norm, src)

        csv_txt = str(tbl.get("csv_text") or "").strip()
        if not csv_txt:
            continue
        rows = list(csv.reader(io.StringIO(csv_txt)))
        if len(rows) < 2:
            continue
        headers = [h.strip().lower() for h in rows[0]]
        table_added = 0
        for td in tag_defs:
            hints = [str(h).strip().lower() for h in (td.get("table_column_hints") or []) if str(h).strip()]
            if not hints:
                continue
            ttype = str(td["tag_type"])
            hint_patterns = [re.compile(rf"(?<!\w){re.escape(h)}(?!\w)") for h in hints]
            matched_cols = [c_i for c_i, hdr in enumerate(headers) if hdr and any(hp.search(hdr) for hp in hint_patterns)]
            if not matched_cols:
                continue
            for r_idx, row in enumerate(rows[1:], start=1):
                for c_i in matched_cols:
                    if c_i >= len(row):
                        continue
                    cell_val = row[c_i].strip()
                    if not cell_val or cell_val.lower() in skip_cell_vals:
                        continue
                    # For numeric identifier/money types, avoid grabbing non-numeric header prose or bare years
                    if ttype in {"inn", "kpp", "ogrn", "bik", "bank_account", "money"} and not any(ch.isdigit() for ch in cell_val):
                        continue
                    if ttype == "money" and cell_val.isdigit() and len(cell_val) == 4 and 1900 <= int(cell_val) <= 2100:
                        continue
                    norm = normalize_tag_value(ttype, cell_val)
                    _add(t_idx, r_idx, ttype, cell_val, norm, "table_header")
                    table_added += 1
                    if table_added >= 100:
                        break
                if table_added >= 100:
                    break
            if table_added >= 100:
                break

    return results


_UNRESOLVED_MD_IMG_RE = re.compile(
    r"!\[([^\]]*)\]\((?!https?://|/api/|data:)([^)\s]+?\.(?:png|jpe?g|webp|gif|bmp|svg))\)",
    re.IGNORECASE,
)


def _sanitize_broken_md_images(text: str) -> str:
    """Replace unresolved relative image tags from PDF/OCR output with readable Markdown notes."""
    if not text or "![" not in text:
        return text

    def _repl(match: re.Match[str]) -> str:
        alt = (match.group(1) or "").strip()
        filename = Path((match.group(2) or "").strip()).name or "image"
        if alt:
            return f"*[Image: {alt}]*"
        return f"*[Image in original: {filename}]*"

    return _UNRESOLVED_MD_IMG_RE.sub(_repl, text)


def extract_markdown_headings(text: str) -> list[tuple[int, str]]:
    """Extract Markdown headings (#..####) deterministically line-by-line (zero backtracking)."""
    headings: list[tuple[int, str]] = []
    for raw_line in (text or "").splitlines():
        if not raw_line or raw_line.startswith(("    ", "\t")):
            continue
        stripped = raw_line.lstrip(" ")
        if not stripped.startswith("#"):
            continue
        level = len(stripped) - len(stripped.lstrip("#"))
        if not (1 <= level <= 4):
            continue
        rest = stripped[level:]
        if not rest or rest[0] not in (" ", "\t"):
            continue
        title = rest.strip()
        if title:
            headings.append((level, title))
    return headings


def _extract_outline(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    outline: list[dict[str, Any]] = []
    for p in pages:
        for level, title in extract_markdown_headings(p["text"]):
            outline.append(
                {
                    "level": level,
                    "title": title,
                    "page": p["page_num"],
                }
            )
    return outline


def _is_parse_timeout_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return (
        isinstance(exc, TimeoutError)
        or type(exc).__name__ == "ParseTimeoutError"
        or "timed out" in msg
        or ("exceeded" in msg and "worker process was killed" in msg)
    )


def _format_attachment_cap_warning(
    skipped_count: int,
    skipped_oversized: int,
    skipped_total: int,
) -> str:
    parts: list[str] = []
    if skipped_oversized:
        parts.append(
            f"{skipped_oversized} oversized (>{_MAX_EMAIL_ATTACHMENT_BYTES // (1024 * 1024)} MB)"
        )
    if skipped_total:
        parts.append(
            f"{skipped_total} over total limit ({_MAX_EMAIL_TOTAL_ATTACHMENT_BYTES // (1024 * 1024)} MB)"
        )
    if skipped_count:
        parts.append(f"{skipped_count} over count limit ({_MAX_EMAIL_ATTACHMENTS})")
    if not parts:
        return ""
    return "Skipped email attachments: " + ", ".join(parts) + "."


def _append_capped_email_attachment(
    attachments: list[tuple[str, bytes]],
    name: str,
    payload: bytes,
    total_bytes: int,
    skipped: list[int],
) -> int:
    if len(attachments) >= _MAX_EMAIL_ATTACHMENTS:
        skipped[0] += 1
        return total_bytes
    size = len(payload)
    if size > _MAX_EMAIL_ATTACHMENT_BYTES:
        skipped[1] += 1
        return total_bytes
    if total_bytes + size > _MAX_EMAIL_TOTAL_ATTACHMENT_BYTES:
        skipped[2] += 1
        return total_bytes
    attachments.append((name, payload))
    return total_bytes + size


class _CleanHTMLMarkdownParser(HTMLParser):
    """Lightweight stdlib HTML -> Markdown converter stripping scripts, styles, nav, noscript, and svg."""

    _SKIP_TAGS = frozenset({"script", "style", "nav", "noscript", "svg"})
    _HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4}
    _BLOCK_TAGS = frozenset({"p", "div", "section", "article", "header", "footer", "blockquote", "pre"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._title_parts: list[str] = []
        self._cur_heading_lvl = 0
        self._in_li = False
        self._in_table = False
        self._in_cell = False
        self._cur_row: list[str] = []
        self._cur_cell: list[str] = []
        self._table_rows: list[list[str]] = []
        self._out: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        _ = attrs
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "title":
            self._in_title = True
        elif t == "br":
            if self._in_cell:
                self._cur_cell.append(" ")
            else:
                self._out.append("\n")
        elif t in self._HEADING_TAGS:
            self._cur_heading_lvl = self._HEADING_TAGS[t]
            self._out.append(f"\n\n{'#' * self._cur_heading_lvl} ")
        elif t == "li":
            self._in_li = True
            self._out.append("\n- ")
        elif t == "table":
            self._in_table = True
            self._table_rows = []
            self._cur_row = []
        elif t == "tr" and self._in_table:
            self._cur_row = []
        elif t in {"th", "td"} and self._in_table:
            self._in_cell = True
            self._cur_cell = []
        elif t in self._BLOCK_TAGS:
            self._out.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t == "title":
            self._in_title = False
        elif t in self._HEADING_TAGS:
            self._cur_heading_lvl = 0
            self._out.append("\n\n")
        elif t == "li":
            self._in_li = False
            self._out.append("\n")
        elif t in {"th", "td"} and self._in_table:
            self._in_cell = False
            cell_txt = " ".join("".join(self._cur_cell).split())
            self._cur_row.append(cell_txt)
            self._cur_cell = []
        elif t == "tr" and self._in_table:
            if any(c for c in self._cur_row):
                self._table_rows.append(self._cur_row)
            self._cur_row = []
        elif t == "table" and self._in_table:
            self._in_table = False
            md_tbl = _rows_to_markdown_table(self._table_rows)
            if md_tbl:
                self._out.append(f"\n\n{md_tbl}\n\n")
            self._table_rows = []
        elif t in self._BLOCK_TAGS:
            self._out.append("\n\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self._title_parts.append(data)
            return
        if self._in_cell:
            self._cur_cell.append(data)
            return
        self._out.append(data)

    def get_result(self) -> tuple[str, str]:
        title = " ".join("".join(self._title_parts).split()).strip()
        raw = "".join(self._out)
        lines: list[str] = []
        blank_run = 0
        for ln in raw.splitlines():
            clean = " ".join(ln.split()) if not ln.lstrip().startswith("|") else ln.strip()
            if not clean:
                blank_run += 1
                if blank_run <= 1 and lines:
                    lines.append("")
            else:
                blank_run = 0
                lines.append(clean)
        return "\n".join(lines).strip(), title


def _html_to_markdown(raw_html: str) -> tuple[str, str]:
    conv = _CleanHTMLMarkdownParser()
    conv.feed(raw_html or "")
    conv.close()
    return conv.get_result()


def normalize_image_orientation_bytes(raw_bytes: bytes) -> bytes:
    """Apply EXIF orientation transpose when tag 0x0112 != 1 and return lossless PNG bytes."""
    if not raw_bytes:
        return raw_bytes
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(raw_bytes)) as img:
            exif = img.getexif()
            orient = exif.get(0x0112) if exif else None
            if orient in (None, 1):
                return raw_bytes
            transposed = ImageOps.exif_transpose(img)
            buf = io.BytesIO()
            transposed.convert("RGB").save(buf, format="PNG")
            return buf.getvalue()
    except Exception:
        return raw_bytes


def convert_heic_to_png_bytes(file_path: Path) -> bytes | None:
    """Convert HEIC/HEIF to EXIF-oriented RGB PNG bytes via pillow_heif or macOS sips."""
    try:
        import pillow_heif  # type: ignore[import-not-found]
        from PIL import Image, ImageOps

        pillow_heif.register_heif_opener()
        with Image.open(file_path) as img:
            oriented = ImageOps.exif_transpose(img)
            buf = io.BytesIO()
            oriented.convert("RGB").save(buf, format="PNG")
            data = buf.getvalue()
            if data:
                return data
    except Exception:
        pass

    if sys.platform == "darwin":
        sips = Path("/usr/bin/sips")
        if sips.is_file():
            with tempfile.TemporaryDirectory(prefix="docvault_heic_") as td:
                tmp_png = Path(td) / "converted.png"
                try:
                    proc = subprocess.run(
                        [str(sips), "-s", "format", "png", str(file_path), "--out", str(tmp_png)],
                        capture_output=True,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    if proc.returncode == 0 and tmp_png.is_file():
                        return normalize_image_orientation_bytes(tmp_png.read_bytes())
                except Exception:
                    return None
    return None


class DocumentParser:
    """Local CPU document parser using LiteParse (OCRia-nano) plus native Office/EML parsers."""

    def __init__(
        self,
        backend: str = "ocria-nano",
        cache_dir: Path | None = None,
        max_pages: int = 100,
        min_chars_per_page: int = 30,
        ttl_seconds: float = 180.0,
        num_workers: int | None = None,
        pool_size: int | None = None,
        parse_timeout: float | None = None,
        apple_vision_enabled: bool = False,
        preserve_better_native_text: bool = True,
        detect_repetition_loops: bool = True,
        extract_pdf_exhibits_enabled: bool = True,
        logs_dir: Path | None = None,
        audio_cfg: Any = None,
    ) -> None:
        self.backend = backend
        self.cache_dir = cache_dir
        self.max_pages = max_pages
        self.min_chars_per_page = min_chars_per_page
        self.num_workers = int(num_workers) if (num_workers is not None and int(num_workers) > 0) else None
        self.pool_size = int(pool_size) if (pool_size is not None and int(pool_size) > 0) else None
        self._pool_supported: bool = self.pool_size is not None and self.pool_size >= 2
        self.parse_timeout = float(parse_timeout) if (parse_timeout is not None and float(parse_timeout) > 0) else None
        self.apple_vision_enabled = bool(apple_vision_enabled)
        self.preserve_better_native_text = bool(preserve_better_native_text)
        self.detect_repetition_loops = bool(detect_repetition_loops)
        self.extract_pdf_exhibits_enabled = bool(extract_pdf_exhibits_enabled)
        self.logs_dir = logs_dir
        self.audio_cfg = audio_cfg
        self._lazy_parser = TTLLazyModel(
            name=f"ocr:{backend}",
            loader=self._load_liteparse,
            ttl_seconds=ttl_seconds,
            on_unload=lambda inst: inst.close() if hasattr(inst, "close") else None,
        )

    def _effective_liteparse_backend(self) -> str:
        return "ocria-nano" if str(self.backend or "").strip().lower() == "apple-vision" else self.backend

    def _load_liteparse(self) -> Any:
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            os.environ["LITEPARSE_MODEL_DIR"] = str(self.cache_dir)
        from liteparse import LiteParse

        lp_backend = self._effective_liteparse_backend()
        kwargs: dict[str, Any] = {
            "ocr_backend": lp_backend,
            "ocr_enabled": True,
            "max_pages": self.max_pages,
            "output_format": "markdown",
            "extract_blocks": True,
            "quiet": True,
        }
        if self.num_workers is not None:
            kwargs["num_workers"] = self.num_workers
        if self.pool_size is not None:
            kwargs["pool_size"] = self.pool_size
            if self.parse_timeout is not None:
                kwargs["parse_timeout"] = self.parse_timeout
        try:
            return LiteParse(**kwargs)
        except TypeError:
            if "pool_size" in kwargs:
                self._pool_supported = False
            kwargs.pop("parse_timeout", None)
            kwargs.pop("pool_size", None)
            try:
                return LiteParse(**kwargs)
            except TypeError:
                kwargs.pop("num_workers", None)
                try:
                    return LiteParse(**kwargs)
                except TypeError:
                    return LiteParse(ocr_backend=lp_backend)

    def unload(self) -> bool:
        return self._lazy_parser.unload_if_idle(force=True)

    def close(self) -> None:
        self._lazy_parser.unload_if_idle(force=True)

    def _run_with_parse_timeout(self, fn: Callable[[], Any]) -> Any:
        if self.parse_timeout is None or self._pool_supported:
            return fn()
        timeout_sec = max(0.05, float(self.parse_timeout))
        result_box: list[Any] = []
        error_box: list[BaseException] = []

        def _worker() -> None:
            try:
                result_box.append(fn())
            except BaseException as exc:
                error_box.append(exc)

        th = threading.Thread(target=_worker, daemon=True)
        th.start()
        th.join(timeout_sec)
        if th.is_alive():
            get_resource_guard().record_parse_timeout()
            raise TimeoutError(f"Parse timeout exceeded ({self.parse_timeout}s)")
        if error_box:
            raise error_box[0]
        return result_box[0] if result_box else None

    @staticmethod
    def _serialize_blocks(raw_blocks: Any) -> list[dict[str, Any]]:
        if not raw_blocks:
            return []
        out: list[dict[str, Any]] = []
        for b in raw_blocks:
            if isinstance(b, dict):
                out.append(b)
            elif is_dataclass(b):
                out.append(asdict(b))
            else:
                out.append({"value": str(b)})
        return out

    def _extract_liteparse_pages(
        self,
        res: Any,
        *,
        offset: int = 0,
        is_visual: bool = True,
        expected_pages: int | None = None,
    ) -> list[dict[str, Any]] | None:
        pages: list[dict[str, Any]] = []
        raw_pages = getattr(res, "pages", None)
        if raw_pages is not None:
            if expected_pages is not None and len(raw_pages) != expected_pages:
                return None
            if expected_pages is None and len(raw_pages) > self.max_pages:
                raw_pages = raw_pages[: self.max_pages]
            for local_idx, p in enumerate(raw_pages, start=1):
                p_num = (
                    offset + local_idx
                    if (offset or expected_pages is not None)
                    else int(getattr(p, "page_num", None) or getattr(p, "page", None) or local_idx)
                )
                p_text = _sanitize_broken_md_images(
                    str(getattr(p, "markdown", None) or getattr(p, "text", None) or "")
                )
                p_blocks = self._serialize_blocks(getattr(p, "blocks", None))
                pages.append(
                    {
                        "page_num": p_num,
                        "text": p_text,
                        "blocks": p_blocks,
                        "needs_vlm_ocr": _needs_vlm_ocr(
                            p_text, is_visual, self.min_chars_per_page, blocks=p_blocks
                        ),
                    }
                )
            return pages

        full_text = str(getattr(res, "markdown", None) or getattr(res, "text", None) or "")
        blocks = self._serialize_blocks(getattr(res, "blocks", None))
        split_pages = _PAGE_SPLIT_RE.split(full_text)
        if expected_pages is not None:
            if len(split_pages) == expected_pages + 1 and not split_pages[-1].strip():
                split_pages = split_pages[:-1]
            if len(split_pages) != expected_pages:
                return None
        elif len(split_pages) > self.max_pages:
            if len(split_pages) == self.max_pages + 1 and not split_pages[-1].strip():
                split_pages = split_pages[:-1]
            else:
                split_pages = split_pages[: self.max_pages]
        for local_idx, p_text in enumerate(split_pages, start=1):
            cleaned = _sanitize_broken_md_images(p_text.strip())
            p_blocks = blocks if local_idx == 1 else []
            pages.append(
                {
                    "page_num": offset + local_idx,
                    "text": cleaned,
                    "blocks": p_blocks,
                    "needs_vlm_ocr": _needs_vlm_ocr(
                        cleaned, is_visual, self.min_chars_per_page, blocks=p_blocks
                    ),
                }
            )
        return pages

    def _parse_pdf_parallel_chunks(self, file_path: Path) -> tuple[list[dict[str, Any]], bool] | None:
        if not self._pool_supported:
            return None
        guard = get_resource_guard()
        if int(getattr(guard, "active_ingest_slots", 0) or 0) > 1:
            return None
        if guard.status().get("pressure_level", "normal") != "normal":
            return None
        try:
            total_pages, chunks = _split_pdf_bytes_chunks(file_path, self.max_pages, min(self.pool_size or 0, 4))
        except Exception:
            return None
        if not chunks:
            return None

        eff_pages = min(total_pages, self.max_pages)
        ordered_chunks = sorted(chunks, key=lambda item: item[0])
        chunk_specs: list[tuple[int, bytes, int]] = []
        for idx, (offset, chunk_bytes) in enumerate(ordered_chunks):
            next_offset = ordered_chunks[idx + 1][0] if idx + 1 < len(ordered_chunks) else eff_pages
            expected_len = next_offset - offset
            if expected_len <= 0:
                return None
            chunk_specs.append((offset, chunk_bytes, expected_len))

        def _run_chunk(offset: int, chunk_bytes: bytes) -> tuple[int, Any]:
            with self._lazy_parser.acquire() as lp:
                return offset, lp.parse(chunk_bytes)

        results: list[tuple[int, Any, int]] = []
        ex = ThreadPoolExecutor(max_workers=len(chunk_specs))
        try:
            future_map = {
                ex.submit(_run_chunk, offset, chunk_bytes): expected_len
                for offset, chunk_bytes, expected_len in chunk_specs
            }
            for fut in as_completed(future_map):
                expected_len = future_map[fut]
                try:
                    offset, res = fut.result()
                except Exception as exc:
                    for f in future_map:
                        f.cancel()
                    if _is_parse_timeout_error(exc):
                        guard.record_parse_timeout()
                        raise TimeoutError(f"Parse timeout exceeded ({self.parse_timeout or 180}s)") from exc
                    return None
                results.append((offset, res, expected_len))
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

        results.sort(key=lambda item: item[0])
        pages: list[dict[str, Any]] = []
        for offset, res, expected_len in results:
            chunk_pages = self._extract_liteparse_pages(
                res,
                offset=offset,
                is_visual=True,
                expected_pages=expected_len,
            )
            if chunk_pages is None or len(chunk_pages) != expected_len:
                return None
            pages.extend(chunk_pages)
        if [p["page_num"] for p in pages] != list(range(1, eff_pages + 1)):
            return None
        return pages, total_pages > self.max_pages

    def parse(self, file_path: Path, password: str | None = None) -> ParsedDocument:
        ext = file_path.suffix.lower()
        pages: list[dict[str, Any]] = []
        attachments: list[tuple[str, bytes]] = []
        parsed_events: list[dict[str, Any]] = []
        wikilinks: list[str] = []
        yaml_meta: dict[str, Any] = {}
        doc_type = "document"
        sender = ""
        recipient = ""
        subject = ""
        quality_warning = ""
        truncated = False
        is_visual = ext in VISUAL_OCR_EXTENSIONS

        if ext in {".txt", ".md", ".csv"}:
            raw_text = decode_text_bytes(file_path.read_bytes())
            if ext == ".csv":
                raw_text, truncated = self._csv_to_markdown_bounded(raw_text)
                if truncated:
                    quality_warning = f"CSV обрезан по лимиту ({_MAX_SHEET_ROWS} строк / {_MAX_SHEET_COLS} колонок)."
            elif ext == ".md":
                doc_type = "note"
                yaml_meta, wikilinks, raw_text_clean = self._extract_markdown_meta(raw_text)
                if raw_text_clean.strip():
                    raw_text = raw_text_clean
            chunks = self._split_text_pages(raw_text, chars_per_page=3500)
            if len(chunks) > self.max_pages:
                chunks = chunks[: self.max_pages]
                truncated = True
            for idx, txt in enumerate(chunks, start=1):
                pages.append({"page_num": idx, "text": txt, "blocks": [], "needs_vlm_ocr": False})

        elif ext == ".ics":
            doc_type = "calendar"
            ics_md, parsed_events = self._parse_ics(file_path)
            chunks = self._split_text_pages(ics_md, chars_per_page=3500)
            if len(chunks) > self.max_pages:
                chunks = chunks[: self.max_pages]
                truncated = True
            for idx, txt in enumerate(chunks, start=1):
                pages.append({"page_num": idx, "text": txt, "blocks": [], "needs_vlm_ocr": False})

        elif ext in {".mp3", ".wav", ".m4a", ".ogg", ".opus", ".flac", ".aac", ".webm"}:
            doc_type = "audio"
            from .modules.audio_transcriber import transcribe_audio_file

            audio_res = transcribe_audio_file(file_path, cfg=self.audio_cfg)
            audio_md = str(audio_res.get("markdown") or "")
            quality_warning = str(audio_res.get("warning") or "")
            yaml_meta["audio_backend"] = str(audio_res.get("backend") or "metadata_only")
            yaml_meta["audio_duration_sec"] = float(audio_res.get("duration_sec") or 0.0)
            yaml_meta["audio_language"] = str(audio_res.get("language") or "")
            chunks = self._split_text_pages(audio_md, chars_per_page=3500)
            if len(chunks) > self.max_pages:
                chunks = chunks[: self.max_pages]
                truncated = True
            for idx, txt in enumerate(chunks, start=1):
                pages.append({"page_num": idx, "text": txt, "blocks": [], "needs_vlm_ocr": False})

        elif ext in {".html", ".htm"}:
            doc_type = "webpage"
            html_md, html_title = self._parse_html(file_path)
            if html_title:
                subject = html_title
                yaml_meta["title"] = html_title
            chunks = self._split_text_pages(html_md, chars_per_page=3500)
            if len(chunks) > self.max_pages:
                chunks = chunks[: self.max_pages]
                truncated = True
            for idx, txt in enumerate(chunks, start=1):
                pages.append({"page_num": idx, "text": txt, "blocks": [], "needs_vlm_ocr": False})

        elif ext == ".epub":
            doc_type = "ebook"
            pages, truncated, epub_meta = self._parse_epub(file_path)
            if epub_meta:
                yaml_meta.update(epub_meta)
                if epub_meta.get("title"):
                    subject = str(epub_meta["title"])
                if epub_meta.get("creator"):
                    sender = str(epub_meta["creator"])

        elif ext == ".pptx":
            doc_type = "presentation"
            pages, truncated = self._parse_pptx(file_path)
            if truncated:
                quality_warning = f"Презентация PPTX обрезана по лимиту ({self.max_pages} слайдов)."

        elif ext == ".odp":
            doc_type = "presentation"
            pages, truncated = self._parse_odp(file_path)
            if truncated:
                quality_warning = f"Презентация ODP обрезана по лимиту ({self.max_pages} слайдов)."

        elif ext in {".heic", ".heif"}:
            doc_type = "image"
            pages, quality_warning = self._parse_heic(file_path)

        elif ext == ".rtf":
            raw_text = self._parse_rtf(file_path)
            chunks = self._split_text_pages(raw_text, chars_per_page=3500)
            if len(chunks) > self.max_pages:
                chunks = chunks[: self.max_pages]
                truncated = True
            for idx, txt in enumerate(chunks, start=1):
                pages.append({"page_num": idx, "text": txt, "blocks": [], "needs_vlm_ocr": False})

        elif ext == ".docx":
            md_text = self._parse_docx(file_path)
            chunks = self._split_text_pages(md_text, chars_per_page=3500)
            if len(chunks) > self.max_pages:
                chunks = chunks[: self.max_pages]
                truncated = True
            for idx, txt in enumerate(chunks, start=1):
                pages.append({"page_num": idx, "text": txt, "blocks": [], "needs_vlm_ocr": False})

        elif ext == ".odt":
            md_text = self._parse_odt(file_path)
            chunks = self._split_text_pages(md_text, chars_per_page=3500)
            if len(chunks) > self.max_pages:
                chunks = chunks[: self.max_pages]
                truncated = True
            for idx, txt in enumerate(chunks, start=1):
                pages.append({"page_num": idx, "text": txt, "blocks": [], "needs_vlm_ocr": False})

        elif ext == ".doc":
            md_text, quality_warning = self._parse_doc_with_warning(file_path)
            chunks = self._split_text_pages(md_text, chars_per_page=3500)
            if len(chunks) > self.max_pages:
                chunks = chunks[: self.max_pages]
                truncated = True
            for idx, txt in enumerate(chunks, start=1):
                pages.append({"page_num": idx, "text": txt, "blocks": [], "needs_vlm_ocr": False})

        elif ext == ".xlsx":
            pages, truncated = self._parse_xlsx(file_path)
            if truncated:
                quality_warning = f"Таблица Excel обрезана по лимиту ({self.max_pages} листов / {_MAX_SHEET_ROWS} строк / {_MAX_SHEET_COLS} колонок)."

        elif ext == ".xls":
            pages, truncated = self._parse_xls(file_path)
            if truncated:
                quality_warning = f"Таблица Excel обрезана по лимиту ({self.max_pages} листов / {_MAX_SHEET_ROWS} строк / {_MAX_SHEET_COLS} колонок)."

        elif ext == ".eml":
            doc_type = "email"
            eml_md, attachments, meta = self._parse_eml(file_path)
            quality_warning = str(meta.pop("quality_warning", "") or "")
            sender = meta.get("sender", "")
            recipient = meta.get("recipient", "")
            subject = meta.get("subject", "")
            yaml_meta.update(meta)
            chunks = self._split_text_pages(eml_md, chars_per_page=3500)
            if len(chunks) > self.max_pages:
                chunks = chunks[: self.max_pages]
                truncated = True
            for idx, txt in enumerate(chunks, start=1):
                pages.append({"page_num": idx, "text": txt, "blocks": [], "needs_vlm_ocr": False})

        elif ext == ".msg":
            doc_type = "email"
            msg_md, attachments, meta = self._parse_msg(file_path)
            quality_warning = str(meta.pop("quality_warning", "") or "")
            sender = meta.get("sender", "")
            recipient = meta.get("recipient", "")
            subject = meta.get("subject", "")
            yaml_meta.update(meta)
            chunks = self._split_text_pages(msg_md, chars_per_page=3500)
            if len(chunks) > self.max_pages:
                chunks = chunks[: self.max_pages]
                truncated = True
            for idx, txt in enumerate(chunks, start=1):
                pages.append({"page_num": idx, "text": txt, "blocks": [], "needs_vlm_ocr": False})

        else:
            use_vision = self.apple_vision_enabled or str(self.backend or "").strip().lower() == "apple-vision"
            if ext in {".tif", ".tiff"} and use_vision:
                try:
                    vres_multi = run_apple_vision_ocr_frames(
                        file_path.read_bytes(),
                        max_frames=self.max_pages,
                        cache_dir=self.cache_dir,
                        logs_dir=self.logs_dir,
                    )
                    if vres_multi.get("ok") and vres_multi.get("frames"):
                        pages = []
                        for frame in vres_multi["frames"]:
                            v_text = str(frame.get("text") or "")
                            v_blocks = list(frame.get("blocks") or [])
                            v_score = text_quality_score(v_text)
                            v_loop, _ = detect_ocr_repetition_loop(v_text)
                            pages.append(
                                {
                                    "page_num": int(frame.get("page_num") or (len(pages) + 1)),
                                    "text": v_text,
                                    "blocks": v_blocks,
                                    "native_text": "",
                                    "ocr_quality_score": v_score,
                                    "ocr_loop_detected": bool(v_loop),
                                    "needs_vlm_ocr": bool(v_loop)
                                    or _needs_vlm_ocr(v_text, True, self.min_chars_per_page, blocks=v_blocks),
                                }
                            )
                        truncated = bool(vres_multi.get("truncated"))
                        doc_type = "image"
                except Exception:
                    pages = []
            elif ext != ".pdf" and ext in VISUAL_OCR_EXTENSIONS and use_vision:
                try:
                    img_bytes = normalize_image_orientation_bytes(file_path.read_bytes())
                    vres = run_apple_vision_ocr(
                        img_bytes,
                        cache_dir=self.cache_dir,
                        logs_dir=self.logs_dir,
                    )
                    if vres.get("ok"):
                        v_text = str(vres.get("text") or "")
                        v_blocks = list(vres.get("blocks") or [])
                        v_score = text_quality_score(v_text)
                        v_loop, _ = detect_ocr_repetition_loop(v_text)
                        pages = [
                            {
                                "page_num": 1,
                                "text": v_text,
                                "blocks": v_blocks,
                                "native_text": "",
                                "ocr_quality_score": v_score,
                                "ocr_loop_detected": bool(v_loop),
                                "needs_vlm_ocr": bool(v_loop)
                                or _needs_vlm_ocr(v_text, True, self.min_chars_per_page, blocks=v_blocks),
                            }
                        ]
                        if ext in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}:
                            doc_type = "image"
                except Exception:
                    pages = []

            if not pages:
                parallel_out: tuple[list[dict[str, Any]], bool] | None = None
                if not password and ext == ".pdf":
                    parallel_out = self._parse_pdf_parallel_chunks(file_path)
                if parallel_out is not None:
                    pages, truncated = parallel_out
                else:
                    temp_pw_parser = None
                    try:
                        if password:
                            if self.cache_dir is not None:
                                self.cache_dir.mkdir(parents=True, exist_ok=True)
                                os.environ["LITEPARSE_MODEL_DIR"] = str(self.cache_dir)
                            from liteparse import LiteParse

                            pw_kwargs: dict[str, Any] = {
                                "ocr_backend": self._effective_liteparse_backend(),
                                "ocr_enabled": True,
                                "max_pages": self.max_pages,
                                "output_format": "markdown",
                                "extract_blocks": True,
                                "quiet": True,
                                "password": password,
                            }
                            if self.num_workers is not None:
                                pw_kwargs["num_workers"] = self.num_workers
                            try:
                                temp_pw_parser = LiteParse(**pw_kwargs)
                            except TypeError:
                                pw_kwargs.pop("num_workers", None)
                                temp_pw_parser = LiteParse(**pw_kwargs)
                            res = self._run_with_parse_timeout(lambda: temp_pw_parser.parse(file_path))
                        else:
                            with self._lazy_parser.acquire() as parser:
                                res = self._run_with_parse_timeout(lambda: parser.parse(file_path))
                    except Exception as exc:
                        if _is_parse_timeout_error(exc):
                            if not isinstance(exc, TimeoutError):
                                get_resource_guard().record_parse_timeout()
                            raise TimeoutError(f"Parse timeout exceeded ({self.parse_timeout or 180}s)") from exc
                        raise
                    finally:
                        if temp_pw_parser is not None:
                            if hasattr(temp_pw_parser, "close"):
                                try:
                                    temp_pw_parser.close()
                                except Exception:
                                    pass
                            del temp_pw_parser
                    raw_pages = getattr(res, "pages", None)
                    total_pages = int(getattr(res, "total_pages", 0) or 0)
                    if total_pages > self.max_pages:
                        truncated = True
                    elif raw_pages is not None and len(raw_pages) > self.max_pages:
                        truncated = True
                    elif raw_pages is None:
                        full_text = str(getattr(res, "markdown", None) or getattr(res, "text", None) or "")
                        split_pages = _PAGE_SPLIT_RE.split(full_text)
                        if len(split_pages) == self.max_pages + 1 and not split_pages[-1].strip():
                            split_pages = split_pages[:-1]
                        if len(split_pages) > self.max_pages:
                            truncated = True
                    pages = self._extract_liteparse_pages(res, offset=0, is_visual=is_visual) or []

                if ext != ".pdf" and ext in VISUAL_OCR_EXTENSIONS:
                    doc_type = "image"
                    for p in pages:
                        p_txt = str(p.get("text") or "")
                        p["native_text"] = ""
                        p["ocr_quality_score"] = text_quality_score(p_txt)
                        p_loop, _ = detect_ocr_repetition_loop(p_txt)
                        p["ocr_loop_detected"] = bool(p_loop)
                        if p_loop:
                            p["needs_vlm_ocr"] = True

            if ext == ".pdf" and pages:
                p_nums = [int(p["page_num"]) for p in pages]
                try:
                    native_map = extract_pdf_native_text_and_blocks(
                        file_path,
                        p_nums,
                        password=password or "",
                        pdfium_lock=_PDFIUM_LOCK,
                    )
                except Exception:
                    native_map = {}

                vision_map: dict[int, dict[str, Any]] = {}
                if use_vision:
                    cand_pages = [
                        int(p["page_num"])
                        for p in pages
                        if len(str((native_map.get(int(p["page_num"])) or {}).get("text") or "").strip())
                        < self.min_chars_per_page
                        or bool(p.get("needs_vlm_ocr"))
                    ]
                    if cand_pages:
                        try:
                            imgs_by_p, blank_map = render_pdf_pages_to_bytes(
                                file_path,
                                cand_pages,
                                password=password or "",
                            )
                            for cp in cand_pages:
                                if blank_map.get(cp) or cp not in imgs_by_p:
                                    continue
                                vr = run_apple_vision_ocr(
                                    imgs_by_p[cp],
                                    cache_dir=self.cache_dir,
                                    logs_dir=self.logs_dir,
                                )
                                if vr.get("ok"):
                                    vision_map[cp] = vr
                        except Exception:
                            vision_map = {}

                for p in pages:
                    p_num = int(p["page_num"])
                    nat_entry = native_map.get(p_num) or {}
                    nat_text = str(nat_entry.get("text") or "")
                    nat_blocks = list(nat_entry.get("blocks") or [])
                    ocr_text = str(p.get("text") or "")
                    ocr_blocks = list(p.get("blocks") or [])
                    if p_num in vision_map:
                        ocr_text = str(vision_map[p_num].get("text") or "")
                        ocr_blocks = list(vision_map[p_num].get("blocks") or [])
                    best = choose_best_page_text(
                        nat_text,
                        ocr_text,
                        preserve_better_native=self.preserve_better_native_text,
                        detect_loops=self.detect_repetition_loops,
                        min_chars=self.min_chars_per_page,
                    )
                    p["native_text"] = nat_text
                    p["ocr_quality_score"] = best["quality_score"]
                    p["ocr_loop_detected"] = bool(best["ocr_loop_detected"])
                    if best["source"] in {"native_fallback_on_loop", "native_preferred"}:
                        p["text"] = best["text"]
                        if nat_blocks and (
                            not ocr_blocks
                            or not any(isinstance(b, dict) and float(b.get("font_size") or 0.0) > 0 for b in ocr_blocks)
                        ):
                            p["blocks"] = nat_blocks
                    else:
                        if p_num in vision_map:
                            p["text"] = ocr_text
                            p["blocks"] = ocr_blocks
                        elif not ocr_blocks and nat_blocks and best["native_score"] >= 45.0:
                            p["blocks"] = nat_blocks
                    if best["needs_vlm_ocr_override"] is not None:
                        p["needs_vlm_ocr"] = bool(best["needs_vlm_ocr_override"])
                    pw = float(nat_entry.get("width") or 0.0)
                    ph = float(nat_entry.get("height") or 0.0)
                    if pw > 0.0 and ph > 0.0:
                        p["page_width"] = pw
                        p["page_height"] = ph
                        norm_blocks: list[dict[str, Any]] = []
                        for blk in p.get("blocks") or []:
                            if isinstance(blk, dict) and blk.get("bbox") is not None:
                                nbb = _coerce_norm_bbox(blk.get("bbox"), pw, ph)
                                norm_blocks.append({**blk, "bbox": nbb} if nbb else blk)
                            else:
                                norm_blocks.append(blk)
                        p["blocks"] = norm_blocks

        all_tables: list[dict[str, Any]] = []
        all_entities: list[dict[str, Any]] = []
        md_parts: list[str] = []

        for p in pages:
            p_num = p["page_num"]
            p_text = p["text"]
            all_tables.extend(extract_markdown_tables(p_text, p_num))
            all_entities.extend(extract_entities(p_text, p_num))
            md_parts.append(f"<!-- Page {p_num} -->\n{p_text}")

        full_markdown = "\n\n".join(md_parts)
        try:
            sections, enhanced_outline = build_section_tree(
                pages,
                pdf_path=(file_path if ext == ".pdf" else None),
                password=password or "",
                pdfium_lock=_PDFIUM_LOCK,
            )
        except Exception:
            sections, enhanced_outline = [], []
        outline = enhanced_outline or _extract_outline(pages)

        exhibits: list[dict[str, Any]] = []
        if ext == ".pdf" and self.extract_pdf_exhibits_enabled:
            try:
                exhibits = extract_pdf_exhibits(
                    file_path,
                    max_pages=min(self.max_pages, 50),
                    password=password or "",
                    pdfium_lock=_PDFIUM_LOCK,
                )
            except Exception:
                exhibits = []

        pi_scan = scan_prompt_injection(full_markdown)
        if pi_scan.get("risk"):
            log_stage(
                self.logs_dir,
                "parser",
                "prompt_injection_scan",
                "fallback",
                ext=ext,
                details={"risk": pi_scan["risk"], "signal_count": len(pi_scan.get("signals") or [])},
            )

        return ParsedDocument(
            filename=file_path.name,
            page_count=len(pages),
            pages=pages,
            tables=all_tables,
            entities=all_entities,
            outline=outline,
            full_markdown=full_markdown,
            truncated=truncated,
            attachments=attachments,
            doc_type=doc_type,
            sender=sender,
            recipient=recipient,
            subject=subject,
            parsed_events=parsed_events,
            wikilinks=wikilinks,
            yaml_meta=yaml_meta,
            quality_warning=quality_warning,
            sections=sections,
            exhibits=exhibits,
            prompt_injection_risk=str(pi_scan.get("risk") or ""),
            prompt_injection_signals=list(pi_scan.get("signals") or []),
        )

    @staticmethod
    def _docx_table_to_markdown(tbl: Any) -> str:
        rows: list[list[str]] = []
        for row in tbl.rows:
            row_vals: list[str] = []
            seen_tcs: set[Any] = set()
            for cell in row.cells:
                tc = getattr(cell, "_tc", None)
                if tc is not None:
                    if tc in seen_tcs:
                        continue
                    seen_tcs.add(tc)
                row_vals.append(cell.text.strip())
            if any(row_vals):
                rows.append(row_vals)
        return _rows_to_markdown_table(rows)

    @staticmethod
    def _parse_html(file_path: Path) -> tuple[str, str]:
        raw_html = decode_text_bytes(file_path.read_bytes())
        return _html_to_markdown(raw_html)

    def _parse_heic(self, file_path: Path) -> tuple[list[dict[str, Any]], str]:
        """Convert HEIC/HEIF to EXIF-oriented PNG bytes and run Apple Vision or LiteParse."""
        png_bytes = convert_heic_to_png_bytes(file_path)
        if not png_bytes:
            raise RuntimeError("HEIC/HEIF conversion requires pillow_heif or macOS /usr/bin/sips")

        use_vision = self.apple_vision_enabled or str(self.backend or "").strip().lower() == "apple-vision"
        if use_vision:
            vres = run_apple_vision_ocr(
                png_bytes,
                cache_dir=self.cache_dir,
                logs_dir=self.logs_dir,
            )
            if vres.get("ok"):
                v_text = str(vres.get("text") or "")
                v_blocks = list(vres.get("blocks") or [])
                v_score = text_quality_score(v_text)
                v_loop, _ = detect_ocr_repetition_loop(v_text)
                return (
                    [
                        {
                            "page_num": 1,
                            "text": v_text,
                            "blocks": v_blocks,
                            "native_text": "",
                            "ocr_quality_score": v_score,
                            "ocr_loop_detected": bool(v_loop),
                            "needs_vlm_ocr": bool(v_loop)
                            or _needs_vlm_ocr(v_text, True, self.min_chars_per_page, blocks=v_blocks),
                        }
                    ],
                    "",
                )

        with tempfile.TemporaryDirectory(prefix="docvault_heic_") as td:
            tmp_png = Path(td) / "converted.png"
            tmp_png.write_bytes(png_bytes)
            with self._lazy_parser.acquire() as parser:
                res = self._run_with_parse_timeout(lambda: parser.parse(tmp_png))
            extracted = self._extract_liteparse_pages(res, offset=0, is_visual=True) or []
            for p in extracted:
                p_txt = str(p.get("text") or "")
                p["native_text"] = ""
                p["ocr_quality_score"] = text_quality_score(p_txt)
                p_loop, _ = detect_ocr_repetition_loop(p_txt)
                p["ocr_loop_detected"] = bool(p_loop)
                if p_loop:
                    p["needs_vlm_ocr"] = True
            return extracted, ""

    def _parse_pptx(self, file_path: Path) -> tuple[list[dict[str, Any]], bool]:
        """Parse OOXML PowerPoint (.pptx) slides, tables, and speaker notes via ZIP + lxml."""
        from lxml import etree

        _validate_ooxml_zip(file_path)
        max_xml_bytes = 32 * 1024 * 1024
        xml_parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)

        def _lt(tag: Any) -> str:
            t = str(tag)
            return t.split("}", 1)[1] if "}" in t else t

        def _read_xml(zf: zipfile.ZipFile, name: str) -> Any | None:
            try:
                info = zf.getinfo(name)
            except KeyError:
                return None
            if info.file_size > max_xml_bytes:
                raise ValueError(f"PPTX XML entry exceeds 32 MB limit ({info.file_size} bytes)")
            with zf.open(info, "r") as fh:
                data = fh.read(max_xml_bytes + 1)
            if len(data) > max_xml_bytes:
                raise ValueError("PPTX XML entry exceeds 32 MB limit")
            return etree.fromstring(data, parser=xml_parser)

        slide_re = re.compile(r"^ppt/slides/slide(\d+)\.xml$")
        pages: list[dict[str, Any]] = []
        truncated = False
        with zipfile.ZipFile(file_path, "r") as zf:
            names = set(zf.namelist())
            slides: list[tuple[int, str]] = []
            for nm in names:
                m = slide_re.match(nm)
                if m:
                    slides.append((int(m.group(1)), nm))
            slides.sort(key=lambda item: item[0])
            if len(slides) > self.max_pages:
                slides = slides[: self.max_pages]
                truncated = True

            for out_idx, (slide_num, slide_name) in enumerate(slides, start=1):
                root = _read_xml(zf, slide_name)
                if root is None:
                    continue
                md_blocks: list[str] = []
                for el in root.iter():
                    lt = _lt(el.tag)
                    if lt == "sp":
                        is_title = False
                        for ph in el.iter():
                            if _lt(ph.tag) == "ph":
                                ph_type = str(ph.attrib.get("type") or "").lower()
                                if ph_type in {"title", "ctrtitle", "subtitle"}:
                                    is_title = ph_type != "subtitle"
                                break
                        paras: list[str] = []
                        for p_el in el.iter():
                            if _lt(p_el.tag) == "p":
                                p_txt = "".join(t.text or "" for t in p_el.iter() if _lt(t.tag) == "t").strip()
                                if p_txt:
                                    paras.append(p_txt)
                        if paras:
                            if is_title:
                                md_blocks.append(f"# {paras[0]}")
                                for rest in paras[1:]:
                                    md_blocks.append(rest)
                            else:
                                for p_txt in paras:
                                    md_blocks.append(p_txt)
                    elif lt == "tbl":
                        rows: list[list[str]] = []
                        for tr in el:
                            if _lt(tr.tag) != "tr":
                                continue
                            row_cells: list[str] = []
                            for tc in tr:
                                if _lt(tc.tag) != "tc":
                                    continue
                                cell_txt = " ".join(
                                    "".join(t.text or "" for t in tc.iter() if _lt(t.tag) == "t").split()
                                ).strip()
                                row_cells.append(cell_txt)
                            if any(row_cells):
                                rows.append(row_cells)
                        md_tbl = _rows_to_markdown_table(rows)
                        if md_tbl:
                            md_blocks.append(md_tbl)

                notes_path = ""
                rels_name = f"ppt/slides/_rels/slide{slide_num}.xml.rels"
                if rels_name in names:
                    rels_root = _read_xml(zf, rels_name)
                    if rels_root is not None:
                        for rel in rels_root.iter():
                            if _lt(rel.tag) != "Relationship":
                                continue
                            r_type = str(rel.attrib.get("Type") or "")
                            target = str(rel.attrib.get("Target") or "")
                            if "notesSlide" in r_type and target:
                                norm_t = posixpath.normpath(posixpath.join("ppt/slides", target))
                                if norm_t.startswith("ppt/") and norm_t in names:
                                    notes_path = norm_t
                                    break
                if not notes_path:
                    cand = f"ppt/notesSlides/notesSlide{slide_num}.xml"
                    if cand in names:
                        notes_path = cand
                if notes_path:
                    n_root = _read_xml(zf, notes_path)
                    if n_root is not None:
                        note_paras: list[str] = []
                        for sp in n_root.iter():
                            if _lt(sp.tag) != "sp":
                                continue
                            skip_ph = False
                            for ph in sp.iter():
                                if _lt(ph.tag) == "ph" and str(ph.attrib.get("type") or "").lower() in {"sldnum", "hdr", "ftr", "dt"}:
                                    skip_ph = True
                                    break
                            if skip_ph:
                                continue
                            for p_el in sp.iter():
                                if _lt(p_el.tag) == "p":
                                    nt = "".join(t.text or "" for t in p_el.iter() if _lt(t.tag) == "t").strip()
                                    if nt:
                                        note_paras.append(nt)
                        if note_paras:
                            md_blocks.append("### Notes\n" + "\n".join(note_paras))

                pages.append(
                    {
                        "page_num": out_idx,
                        "text": "\n\n".join(md_blocks).strip(),
                        "blocks": [],
                        "needs_vlm_ocr": False,
                    }
                )
        return pages, truncated

    def _parse_odp(self, file_path: Path) -> tuple[list[dict[str, Any]], bool]:
        """Parse OpenDocument Presentation (.odp) slides, tables, and notes via ZIP + lxml."""
        from lxml import etree

        _validate_ooxml_zip(file_path)
        max_xml_bytes = 32 * 1024 * 1024
        max_col_repeat = 64
        xml_parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)

        def _lt(tag: Any) -> str:
            t = str(tag)
            return t.split("}", 1)[1] if "}" in t else t

        with zipfile.ZipFile(file_path, "r") as zf:
            try:
                info = zf.getinfo("content.xml")
            except KeyError as exc:
                raise ValueError(f"Invalid ODP archive (missing content.xml): {file_path.name}") from exc
            if info.file_size > max_xml_bytes:
                raise ValueError(f"ODP content.xml exceeds 32 MB limit ({info.file_size} bytes)")
            with zf.open(info, "r") as fh:
                data = fh.read(max_xml_bytes + 1)
            if len(data) > max_xml_bytes:
                raise ValueError("ODP content.xml exceeds 32 MB limit")
            root = etree.fromstring(data, parser=xml_parser)

        draw_pages = [el for el in root.iter() if _lt(el.tag) == "page"]
        truncated = len(draw_pages) > self.max_pages
        draw_pages = draw_pages[: self.max_pages]

        def _collect_odp_node(node: Any, out: list[str]) -> None:
            for child in node:
                lt = _lt(child.tag)
                if lt in {"frame", "text-box", "group"}:
                    _collect_odp_node(child, out)
                elif lt == "h":
                    txt = " ".join("".join(child.itertext()).split()).strip()
                    if txt:
                        out.append(f"# {txt}")
                elif lt == "p":
                    txt = " ".join("".join(child.itertext()).split()).strip()
                    if txt:
                        out.append(txt)
                elif lt == "list":
                    for item in child:
                        it_txt = " ".join("".join(item.itertext()).split()).strip()
                        if it_txt:
                            out.append(f"- {it_txt}")
                elif lt == "table":
                    rows: list[list[str]] = []
                    for tr in child:
                        if _lt(tr.tag) != "table-row":
                            continue
                        row_cells: list[str] = []
                        for tc in tr:
                            if _lt(tc.tag) != "table-cell":
                                continue
                            rep_raw = next(
                                (v for k, v in tc.attrib.items() if _lt(k) == "number-columns-repeated"),
                                "1",
                            )
                            try:
                                rep = min(max_col_repeat, max(1, int(rep_raw)))
                            except ValueError:
                                rep = 1
                            c_txt = " ".join("".join(tc.itertext()).split()).strip()
                            row_cells.extend([c_txt] * rep)
                        while row_cells and row_cells[-1] == "":
                            row_cells.pop()
                        if row_cells:
                            rows.append(row_cells)
                    md_tbl = _rows_to_markdown_table(rows)
                    if md_tbl:
                        out.append(md_tbl)
                elif lt == "notes":
                    n_blocks: list[str] = []
                    _collect_odp_node(child, n_blocks)
                    if n_blocks:
                        out.append("### Notes\n" + "\n".join(n_blocks))

        pages: list[dict[str, Any]] = []
        for idx, dp in enumerate(draw_pages, start=1):
            blocks: list[str] = []
            _collect_odp_node(dp, blocks)
            pages.append(
                {
                    "page_num": idx,
                    "text": "\n\n".join(blocks).strip(),
                    "blocks": [],
                    "needs_vlm_ocr": False,
                }
            )
        return pages, truncated

    def _parse_epub(self, file_path: Path) -> tuple[list[dict[str, Any]], bool, dict[str, Any]]:
        """Parse EPUB chapters in OPF spine order using stdlib zipfile + lxml + HTML-to-Markdown."""
        from lxml import etree

        _validate_ooxml_zip(file_path)
        max_xml_bytes = 32 * 1024 * 1024
        xml_parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)

        def _lt(tag: Any) -> str:
            t = str(tag)
            return t.split("}", 1)[1] if "}" in t else t

        def _read_entry(zf: zipfile.ZipFile, name: str) -> bytes | None:
            try:
                info = zf.getinfo(name)
            except KeyError:
                return None
            if info.file_size > max_xml_bytes:
                raise ValueError(f"EPUB entry exceeds 32 MB limit ({info.file_size} bytes)")
            with zf.open(info, "r") as fh:
                data = fh.read(max_xml_bytes + 1)
            if len(data) > max_xml_bytes:
                raise ValueError("EPUB entry exceeds 32 MB limit")
            return data

        meta: dict[str, Any] = {}
        pages: list[dict[str, Any]] = []
        truncated = False
        with zipfile.ZipFile(file_path, "r") as zf:
            cont_bytes = _read_entry(zf, "META-INF/container.xml")
            if not cont_bytes:
                raise ValueError("Invalid EPUB archive (missing META-INF/container.xml)")
            cont_root = etree.fromstring(cont_bytes, parser=xml_parser)
            opf_path = ""
            for el in cont_root.iter():
                if _lt(el.tag) == "rootfile" and el.attrib.get("full-path"):
                    opf_path = str(el.attrib["full-path"]).strip()
                    break
            if not opf_path:
                raise ValueError("Invalid EPUB archive (missing OPF rootfile)")
            opf_bytes = _read_entry(zf, opf_path)
            if not opf_bytes:
                raise ValueError("Invalid EPUB archive (missing OPF document)")
            opf_root = etree.fromstring(opf_bytes, parser=xml_parser)
            opf_dir = posixpath.dirname(opf_path)

            manifest: dict[str, tuple[str, str]] = {}
            spine_ids: list[str] = []
            creators: list[str] = []
            for el in opf_root.iter():
                lt = _lt(el.tag)
                if lt == "title" and not meta.get("title"):
                    t_txt = " ".join("".join(el.itertext()).split()).strip()
                    if t_txt:
                        meta["title"] = t_txt
                elif lt == "creator":
                    c_txt = " ".join("".join(el.itertext()).split()).strip()
                    if c_txt:
                        creators.append(c_txt)
                elif lt == "item":
                    iid = str(el.attrib.get("id") or "").strip()
                    href = str(el.attrib.get("href") or "").strip()
                    mtype = str(el.attrib.get("media-type") or "").strip().lower()
                    if iid and href:
                        manifest[iid] = (href, mtype)
                elif lt == "itemref":
                    idref = str(el.attrib.get("idref") or "").strip()
                    if idref:
                        spine_ids.append(idref)
            if creators:
                meta["creator"] = ", ".join(creators[:5])

            for idref in spine_ids:
                entry = manifest.get(idref)
                if not entry:
                    continue
                href, mtype = entry
                if mtype and "html" not in mtype and "xml" not in mtype:
                    continue
                joined = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else posixpath.normpath(href)
                if joined.startswith("../") or joined == ".." or joined.startswith("/"):
                    continue
                ch_bytes = _read_entry(zf, joined)
                if not ch_bytes:
                    continue
                ch_md, _ch_title = _html_to_markdown(decode_text_bytes(ch_bytes))
                if not ch_md.strip():
                    continue
                for ch_slice in self._split_text_pages(ch_md, chars_per_page=3500):
                    if len(pages) >= self.max_pages:
                        truncated = True
                        break
                    pages.append(
                        {
                            "page_num": len(pages) + 1,
                            "text": ch_slice,
                            "blocks": [],
                            "needs_vlm_ocr": False,
                        }
                    )
                if truncated:
                    break
        return pages, truncated, meta

    @classmethod
    def _parse_docx(cls, file_path: Path) -> str:
        _validate_ooxml_zip(file_path)
        from docx import Document
        from docx.oxml.table import CT_Tbl
        from docx.oxml.text.paragraph import CT_P
        from docx.table import Table
        from docx.text.paragraph import Paragraph

        doc = Document(str(file_path))
        header_blocks: list[str] = []
        footer_blocks: list[str] = []
        seen_hf_elements: set[Any] = set()

        def _collect_hf(hf: Any, target: list[str]) -> None:
            if hf is None or getattr(hf, "is_linked_to_previous", False):
                return
            el = getattr(hf, "_element", None)
            if el is not None:
                if el in seen_hf_elements:
                    return
                seen_hf_elements.add(el)
            for para in getattr(hf, "paragraphs", []) or []:
                txt = para.text.strip()
                if txt:
                    target.append(txt)
            for tbl in getattr(hf, "tables", []) or []:
                md_tbl = cls._docx_table_to_markdown(tbl)
                if md_tbl:
                    target.append(md_tbl)

        for section in doc.sections:
            _collect_hf(section.header, header_blocks)
            _collect_hf(section.footer, footer_blocks)
            if getattr(section, "different_first_page_header_footer", False):
                _collect_hf(section.first_page_header, header_blocks)
                _collect_hf(section.first_page_footer, footer_blocks)

        blocks_md: list[str] = list(header_blocks)
        for child in doc.element.body.iterchildren():
            if isinstance(child, CT_P):
                para = Paragraph(child, doc)
                txt = para.text.strip()
                if not txt:
                    continue
                style_name = (para.style.name or "").lower() if para.style else ""
                if style_name.startswith("heading"):
                    digits = "".join(ch for ch in style_name if ch.isdigit())
                    level = min(4, max(1, int(digits))) if digits else 2
                    blocks_md.append(f"{'#' * level} {txt}")
                else:
                    blocks_md.append(txt)
            elif isinstance(child, CT_Tbl):
                tbl = Table(child, doc)
                md_tbl = cls._docx_table_to_markdown(tbl)
                if md_tbl:
                    blocks_md.append(md_tbl)
        blocks_md.extend(footer_blocks)
        return "\n\n".join(blocks_md)

    @staticmethod
    def _parse_odt(file_path: Path) -> str:
        """Parse OpenDocument (.odt) paragraphs, headings, nested sections, and tables via hardened ZIP/XML."""
        import xml.etree.ElementTree as ET
        import zipfile

        _validate_ooxml_zip(file_path)
        max_xml_bytes = 32 * 1024 * 1024
        max_col_repeat = 64
        with zipfile.ZipFile(file_path, "r") as zf:
            try:
                info = zf.getinfo("content.xml")
            except KeyError as exc:
                raise ValueError(f"Invalid ODT archive (missing content.xml): {file_path.name}") from exc
            if info.file_size > max_xml_bytes:
                raise ValueError(f"ODT content.xml exceeds 32 MB limit ({info.file_size} bytes): {file_path.name}")
            with zf.open(info, "r") as xfh:
                xml_bytes = xfh.read(max_xml_bytes + 1)
            if len(xml_bytes) > max_xml_bytes:
                raise ValueError(f"ODT content.xml exceeds 32 MB limit: {file_path.name}")
            if re.search(rb"<!(?:ENTITY|DOCTYPE)\b", xml_bytes, re.IGNORECASE):
                raise ValueError(f"ODT XML DTD/entity declarations are blocked for security: {file_path.name}")
            try:
                from lxml import etree as lxml_etree  # type: ignore[import-untyped]

                safe_parser = lxml_etree.XMLParser(
                    resolve_entities=False,
                    no_network=True,
                    dtd_validation=False,
                    load_dtd=False,
                    huge_tree=False,
                )
                root: Any = lxml_etree.fromstring(xml_bytes, parser=safe_parser)
            except ImportError:
                root = ET.fromstring(xml_bytes)

        def _local_tag(tag: str) -> str:
            return tag.split("}", 1)[1] if "}" in tag else tag

        body = None
        for el in root.iter():
            if _local_tag(el.tag) == "text":
                body = el
                break
        if body is None:
            return ""

        blocks_md: list[str] = []

        def _walk_odt(node: ET.Element) -> None:
            for child in node:
                lt = _local_tag(child.tag)
                if lt == "section":
                    _walk_odt(child)
                elif lt == "h":
                    txt = " ".join("".join(child.itertext()).split()).strip()
                    if txt:
                        lvl_raw = next((v for k, v in child.attrib.items() if k.endswith("outline-level")), "1")
                        lvl = min(4, max(1, int(lvl_raw))) if str(lvl_raw).isdigit() else 1
                        blocks_md.append(f"{'#' * lvl} {txt}")
                elif lt == "p":
                    txt = " ".join("".join(child.itertext()).split()).strip()
                    if txt:
                        blocks_md.append(txt)
                elif lt == "table":
                    rows: list[list[str]] = []
                    for tr in child:
                        if _local_tag(tr.tag) != "table-row":
                            continue
                        row_cells: list[str] = []
                        for tc in tr:
                            if _local_tag(tc.tag) != "table-cell":
                                continue
                            rep_raw = next(
                                (v for k, v in tc.attrib.items() if _local_tag(k) == "number-columns-repeated"),
                                "1",
                            )
                            try:
                                rep = min(max_col_repeat, max(1, int(rep_raw)))
                            except ValueError:
                                rep = 1
                            cell_txt = " ".join("".join(tc.itertext()).split()).strip()
                            row_cells.extend([cell_txt] * rep)
                        while row_cells and row_cells[-1] == "":
                            row_cells.pop()
                        if row_cells:
                            rows.append(row_cells)
                    md_tbl = _rows_to_markdown_table(rows)
                    if md_tbl:
                        blocks_md.append(md_tbl)
                elif lt == "list":
                    for item in child:
                        txt = " ".join("".join(item.itertext()).split()).strip()
                        if txt:
                            blocks_md.append(f"- {txt}")

        _walk_odt(body)
        return "\n\n".join(blocks_md)

    @classmethod
    def _parse_doc(cls, file_path: Path) -> str:
        text, _ = cls._parse_doc_with_warning(file_path)
        return text

    @classmethod
    def _parse_doc_with_warning(cls, file_path: Path) -> tuple[str, str]:
        """Parse legacy .doc via RTF/ZIP signature check, macOS textutil, antiword/LibreOffice, or filtered OLE2 fallback."""
        import shutil
        import subprocess
        import tempfile

        head = file_path.read_bytes()
        if not head:
            raise ValueError(f"Empty .doc file: {file_path.name}")
        if head.lstrip().startswith(b"{\\rtf"):
            return cls._parse_rtf(file_path), ""
        if head.startswith(b"PK\x03\x04"):
            return cls._parse_docx(file_path), ""

        is_ole2 = head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
        resolved_path = str(file_path.resolve())

        # 1. macOS built-in textutil
        textutil_bin = shutil.which("textutil")
        if textutil_bin and is_ole2:
            proc = subprocess.run(
                [textutil_bin, "-convert", "txt", "-stdout", resolved_path],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip(), ""

        # 2. antiword / catdoc (Linux/macOS)
        for tool in ("antiword", "catdoc"):
            tbin = shutil.which(tool)
            if tbin and is_ole2:
                proc = subprocess.run(
                    [tbin, resolved_path],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout.strip(), ""

        # 3. LibreOffice headless fallback (including standard Windows installation paths)
        lo_bin = shutil.which("libreoffice") or shutil.which("soffice")
        if not lo_bin and os.name == "nt":
            for cand in (
                Path(r"C:\Program Files\LibreOffice\program\soffice.exe"),
                Path(r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"),
            ):
                if cand.is_file():
                    lo_bin = str(cand)
                    break
        if lo_bin and is_ole2:
            with tempfile.TemporaryDirectory(prefix="docvault_doc_") as td:
                proc = subprocess.run(
                    [lo_bin, "--headless", "--convert-to", "txt:Text", "--outdir", td, resolved_path],
                    capture_output=True,
                    text=True,
                    timeout=45,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                out_txt = Path(td) / f"{file_path.stem}.txt"
                if proc.returncode == 0 and out_txt.is_file():
                    content = decode_text_bytes(out_txt.read_bytes()).strip()
                    if content:
                        return content, ""

        # 4. Filtered pure-Python OLE2 readable segment extractor (UTF-16LE + CP1251/Latin-1)
        if not is_ole2:
            raise ValueError(f"Unsupported or corrupted .doc binary file: {file_path.name}")
        u16_chunks = re.findall(rb"(?:[\x20-\x7e\r\n\t\xe4\xf6\xfc\xdf\xc4\xd6\xdc]\x00|[\x10-\x4f]\x04){8,}", head)
        parts: list[str] = []
        for c in u16_chunks:
            decoded = c.decode("utf-16-le", errors="ignore").strip()
            if len(decoded) < 4:
                continue
            valid = sum(
                1
                for ch in decoded
                if ch.isalnum() or ch in " \r\n\t.,!?;:-()[]«»\"'№/€$₽%@"
            )
            if (valid / max(1, len(decoded))) >= 0.78:
                parts.append(decoded)
        if not parts:
            parts = [
                s.decode("cp1251", errors="ignore").strip()
                for s in re.findall(rb"[\x20-\x7e\xc0-\xff]{12,}", head)
            ]
        text = "\n\n".join(p for p in parts if p)
        if not text.strip():
            raise ValueError(f"No readable text extracted from .doc: {file_path.name}")
        return text, "Извлечён черновой текст .doc (установите LibreOffice/antiword для точного разбора)."

    @staticmethod
    def _format_excel_cell(val: Any) -> str:
        if val is None:
            return ""
        if isinstance(val, _dt.datetime):
            if val.hour == 0 and val.minute == 0 and val.second == 0:
                return val.strftime("%d.%m.%Y")
            return val.strftime("%d.%m.%Y %H:%M")
        if isinstance(val, _dt.date):
            return val.strftime("%d.%m.%Y")
        if isinstance(val, _dt.time):
            return val.strftime("%H:%M:%S")
        if isinstance(val, bool):
            return str(val)
        if isinstance(val, float):
            if math.isnan(val) or math.isinf(val):
                return ""
            if val.is_integer():
                return str(int(val))
            return str(val)
        return str(val).strip()

    def _parse_xlsx(self, file_path: Path) -> tuple[list[dict[str, Any]], bool]:
        _validate_ooxml_zip(file_path)
        import openpyxl

        wb = openpyxl.load_workbook(str(file_path), data_only=True, read_only=True)
        pages: list[dict[str, Any]] = []
        truncated = False
        try:
            for idx, sheet_name in enumerate(wb.sheetnames, start=1):
                if idx > self.max_pages:
                    truncated = True
                    break
                ws = wb[sheet_name]
                rows: list[list[str]] = []
                for r_idx, r in enumerate(ws.iter_rows(values_only=True)):
                    if r_idx >= _MAX_SHEET_ROWS:
                        truncated = True
                        break
                    if len(r) > _MAX_SHEET_COLS:
                        if any(v is not None and str(v).strip() != "" for v in r[_MAX_SHEET_COLS:]):
                            truncated = True
                        r = r[:_MAX_SHEET_COLS]
                    formatted = [self._format_excel_cell(v) for v in r]
                    if any(v != "" for v in formatted):
                        rows.append(formatted)
                md_tbl = _rows_to_markdown_table(rows) if rows else "_Пустой лист_"
                txt = f"# Лист: {sheet_name}\n\n{md_tbl}"
                pages.append({"page_num": idx, "text": txt, "blocks": [], "needs_vlm_ocr": False})
        finally:
            wb.close()
        if not pages:
            pages.append({"page_num": 1, "text": "_Пустая книга Excel_", "blocks": [], "needs_vlm_ocr": False})
        return pages, truncated

    def _parse_xls(self, file_path: Path) -> tuple[list[dict[str, Any]], bool]:
        import xlrd

        wb = xlrd.open_workbook(str(file_path))
        pages: list[dict[str, Any]] = []
        truncated = False
        try:
            for idx, sheet_name in enumerate(wb.sheet_names(), start=1):
                if idx > self.max_pages:
                    truncated = True
                    break
                sh = wb.sheet_by_name(sheet_name)
                if sh.nrows > _MAX_SHEET_ROWS or sh.ncols > _MAX_SHEET_COLS:
                    truncated = True
                max_r = min(sh.nrows, _MAX_SHEET_ROWS)
                max_c = min(sh.ncols, _MAX_SHEET_COLS)
                rows: list[list[str]] = []
                for r_i in range(max_r):
                    row_vals: list[str] = []
                    for c_i in range(max_c):
                        cell = sh.cell(r_i, c_i)
                        if cell.ctype == xlrd.XL_CELL_DATE:
                            try:
                                dt = xlrd.xldate_as_datetime(cell.value, wb.datemode)
                                sval = dt.strftime("%d.%m.%Y") if isinstance(dt, _dt.datetime) else str(dt)
                            except Exception:
                                sval = str(cell.value).strip()
                        elif cell.ctype == xlrd.XL_CELL_NUMBER and isinstance(cell.value, float) and cell.value.is_integer():
                            sval = str(int(cell.value))
                        elif cell.ctype == xlrd.XL_CELL_EMPTY:
                            sval = ""
                        else:
                            sval = str(cell.value).strip()
                        row_vals.append(sval)
                    if any(v != "" for v in row_vals):
                        rows.append(row_vals)
                md_tbl = _rows_to_markdown_table(rows) if rows else "_Пустой лист_"
                txt = f"# Лист: {sheet_name}\n\n{md_tbl}"
                pages.append({"page_num": idx, "text": txt, "blocks": [], "needs_vlm_ocr": False})
        finally:
            try:
                wb.release_resources()
            except Exception:
                pass
        if not pages:
            pages.append({"page_num": 1, "text": "_Пустая книга Excel (.xls)_", "blocks": [], "needs_vlm_ocr": False})
        return pages, truncated

    @staticmethod
    def _parse_rtf(file_path: Path) -> str:
        from striprtf.striprtf import rtf_to_text

        raw_bytes = file_path.read_bytes()
        raw_str = decode_text_bytes(raw_bytes)
        return rtf_to_text(raw_str).strip()

    @staticmethod
    def _html_to_text(raw_html: str) -> str:
        cleaned = re.sub(r"<(style|script|head)\b[^>]*>.*?</\1>", "", raw_html or "", flags=re.IGNORECASE | re.DOTALL)
        cleaned = re.sub(r"</t[dh]\s*>", " | ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"<br\s*/?>|</(?:p|tr|div)\s*>", "\n", cleaned, flags=re.IGNORECASE)
        stripped = re.sub(r"<[^>]+>", " ", cleaned)
        unescaped = html.unescape(stripped)
        lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in unescaped.splitlines()]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()

    @classmethod
    def _parse_eml(cls, file_path: Path) -> tuple[str, list[tuple[str, bytes]], dict[str, Any]]:
        msg = email.message_from_bytes(file_path.read_bytes(), policy=policy.default)
        subject = str(msg.get("Subject", "") or "").strip()
        sender = str(msg.get("From", "") or "").strip()
        recipient = str(msg.get("To", "") or "").strip()
        cc = str(msg.get("Cc", "") or "").strip()
        message_id = str(msg.get("Message-ID", "") or "").strip("<> ")
        in_reply_to = str(msg.get("In-Reply-To", "") or "").strip("<> ")
        references_raw = str(msg.get("References", "") or "").strip()
        refs = [r.strip("<> ") for r in references_raw.split() if r.strip("<> ")]
        raw_date = str(msg.get("Date", "") or "").strip()
        iso_date = ""
        if raw_date:
            try:
                iso_date = parsedate_to_datetime(raw_date).strftime("%Y-%m-%d")
            except Exception:
                iso_date = normalize_multilingual_date(raw_date)
        headers = [
            f"# {subject or '(без темы)'}",
            f"- **От:** {sender}",
            f"- **Кому:** {recipient}",
            f"- **Дата:** {raw_date}",
        ]
        if cc:
            headers.append(f"- **Копия:** {cc}")
        plain_parts: list[str] = []
        html_parts: list[str] = []
        rfc822_parts: list[str] = []
        rfc822_part_ids: set[int] = set()
        attachments: list[tuple[str, bytes]] = []
        total_att_bytes = 0
        skipped_att = [0, 0, 0]
        _img_exts = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg", ".ico"}

        def _safe_part_text(part_obj: Any) -> str:
            try:
                c = part_obj.get_content()
                if isinstance(c, bytes):
                    return decode_text_bytes(c)
                if isinstance(c, str):
                    return c
            except Exception:
                pass
            raw_pl = part_obj.get_payload(decode=True)
            if isinstance(raw_pl, (bytes, bytearray)):
                return decode_text_bytes(bytes(raw_pl))
            return str(part_obj.get_payload() or "")

        if msg.is_multipart():
            nested_count = 0
            for part in msg.walk():
                if part is msg:
                    continue
                ctype = (part.get_content_type() or "").lower()
                if id(part) in rfc822_part_ids:
                    if ctype == "text/plain":
                        rfc822_parts.append(_safe_part_text(part))
                    continue
                disp = (part.get_content_disposition() or "").lower()
                fname = part.get_filename()
                cid = str(part.get("Content-ID") or "").strip()
                if ctype == "message/rfc822":
                    sub_payload = part.get_payload()
                    sub_msgs = sub_payload if isinstance(sub_payload, list) else [sub_payload]
                    for sub in sub_msgs:
                        if hasattr(sub, "walk"):
                            for sub_p in sub.walk():
                                rfc822_part_ids.add(id(sub_p))
                        if hasattr(sub, "as_bytes"):
                            nested_count += 1
                            sub_name = Path(fname).name if fname else f"forwarded_{nested_count}.eml"
                            if not sub_name.lower().endswith(".eml"):
                                sub_name += ".eml"
                            sub_subj = str(sub.get("Subject", "") or "").strip()
                            sub_from = str(sub.get("From", "") or "").strip()
                            if sub_subj or sub_from:
                                meta_hdr = " | ".join(x for x in (sub_subj, sub_from) if x)
                                rfc822_parts.append(f"--- Вложенное письмо ({sub_name}): {meta_hdr} ---")
                            total_att_bytes = _append_capped_email_attachment(
                                attachments, sub_name, sub.as_bytes(), total_att_bytes, skipped_att
                            )
                    continue
                if disp == "attachment" or fname:
                    payload = part.get_payload(decode=True)
                    if payload and fname:
                        is_img = ctype.startswith("image/") or Path(fname).suffix.lower() in _img_exts
                        is_inline = (disp == "inline") or bool(cid)
                        if is_img and is_inline and len(payload) < 15360:
                            continue
                        total_att_bytes = _append_capped_email_attachment(
                            attachments, Path(fname).name, payload, total_att_bytes, skipped_att
                        )
                elif ctype == "text/plain":
                    plain_parts.append(_safe_part_text(part))
                elif ctype == "text/html":
                    html_parts.append(_safe_part_text(part))
        else:
            ctype = (msg.get_content_type() or "").lower()
            content = _safe_part_text(msg)
            if ctype == "text/html":
                html_parts.append(content)
            else:
                plain_parts.append(content)

        body = "\n\n".join(p.strip() for p in plain_parts if p and p.strip())
        if not body and html_parts:
            body = cls._html_to_text("\n".join(html_parts))
        if rfc822_parts:
            rfc_block = "\n\n".join(p.strip() for p in rfc822_parts if p and p.strip())
            body = f"{body}\n\n{rfc_block}".strip() if body else rfc_block

        if attachments:
            att_list = ", ".join(name for name, _ in attachments)
            headers.append(f"- **Вложения:** {att_list}")

        full_md = "\n".join(headers) + "\n\n" + (body or "_Пустое письмо_")
        meta_out: dict[str, Any] = {
            "sender": sender,
            "recipient": recipient,
            "cc": cc,
            "subject": subject,
            "email_date": iso_date,
            "message_id": message_id,
            "in_reply_to": in_reply_to,
            "references": refs,
        }
        att_warning = _format_attachment_cap_warning(*skipped_att)
        if att_warning:
            meta_out["quality_warning"] = att_warning
        return full_md, attachments, meta_out

    @classmethod
    def _parse_msg(cls, file_path: Path) -> tuple[str, list[tuple[str, bytes]], dict[str, Any]]:
        """Parse Outlook .msg via optional extract_msg or built-in OLE/UTF-16LE header & body extractor."""
        try:
            import extract_msg  # type: ignore
        except ImportError:
            raw = file_path.read_bytes()
            # Fallback extraction over UTF-16LE and UTF-8 readable segments inside OLE2 .msg
            u16_chunks = re.findall(rb"(?:[\x20-\x7e\x0a\x0d]\x00|[\x00-\xff][\x04\x20]){6,}", raw)
            decoded_parts: list[str] = []
            for chunk in u16_chunks:
                try:
                    txt = chunk.decode("utf-16-le", errors="ignore").strip()
                    if txt:
                        decoded_parts.append(txt)
                except Exception:
                    continue
            if not decoded_parts:
                decoded_parts = [s.decode("utf-8", errors="ignore").strip() for s in re.findall(rb"[^\x00]{8,}", raw)]
            combined = "\n".join(decoded_parts)
            m_from = re.search(r"From:\s*([^\r\n]+)", combined, re.IGNORECASE)
            m_to = re.search(r"To:\s*([^\r\n]+)", combined, re.IGNORECASE)
            m_subj = re.search(r"Subject:\s*([^\r\n]+)", combined, re.IGNORECASE)
            m_date = re.search(r"Date:\s*([^\r\n]+)", combined, re.IGNORECASE)
            sender = m_from.group(1).strip() if m_from else ""
            recipient = m_to.group(1).strip() if m_to else ""
            subject = m_subj.group(1).strip() if m_subj else file_path.stem
            raw_date = m_date.group(1).strip() if m_date else ""
            iso_date = normalize_multilingual_date(raw_date)
            md = f"# {subject}\n- **От:** {sender}\n- **Кому:** {recipient}\n- **Дата:** {raw_date}\n\n{combined}"
            return (
                md,
                [],
                {
                    "sender": sender,
                    "recipient": recipient,
                    "subject": subject,
                    "email_date": iso_date,
                    "quality_warning": "Извлечён черновой текст .msg (установите extract-msg для точного разбора и вложений).",
                },
            )

        m = extract_msg.Message(str(file_path))
        try:
            subject = str(getattr(m, "subject", "") or "").strip()
            sender = str(getattr(m, "sender", "") or "").strip()
            recipient = str(getattr(m, "to", "") or "").strip()
            raw_date = str(getattr(m, "date", "") or "").strip()
            body = str(getattr(m, "body", "") or "").strip()
            if not body:
                html_body = getattr(m, "htmlBody", None)
                if isinstance(html_body, bytes):
                    html_body = decode_text_bytes(html_body)
                if isinstance(html_body, str) and html_body.strip():
                    body = cls._html_to_text(html_body)
            atts: list[tuple[str, bytes]] = []
            total_att_bytes = 0
            skipped_att = [0, 0, 0]
            for att in getattr(m, "attachments", []) or []:
                aname = getattr(att, "longFilename", None) or getattr(att, "shortFilename", None)
                adata = getattr(att, "data", None)
                if aname and isinstance(adata, (bytes, bytearray)):
                    total_att_bytes = _append_capped_email_attachment(
                        atts, Path(aname).name, bytes(adata), total_att_bytes, skipped_att
                    )
            iso_date = normalize_multilingual_date(raw_date)
            md = f"# {subject or '(без темы)'}\n- **От:** {sender}\n- **Кому:** {recipient}\n- **Дата:** {raw_date}\n\n{body or '_Пустое письмо_'}"
            meta_out: dict[str, Any] = {
                "sender": sender,
                "recipient": recipient,
                "subject": subject,
                "email_date": iso_date,
            }
            att_warning = _format_attachment_cap_warning(*skipped_att)
            if att_warning:
                meta_out["quality_warning"] = att_warning
            return md, atts, meta_out
        finally:
            try:
                m.close()
            except Exception:
                pass

    @staticmethod
    def _parse_ics(file_path: Path) -> tuple[str, list[dict[str, Any]]]:
        """Parse iCalendar (.ics) VEVENT blocks into readable Markdown and structured events."""
        raw = decode_text_bytes(file_path.read_bytes())
        # Unfold RFC 5545 folded lines
        unfolded = re.sub(r"\r?\n[ \t]", "", raw)
        events: list[dict[str, Any]] = []
        blocks = re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", unfolded, flags=re.DOTALL | re.IGNORECASE)
        md_lines = [f"# Календарь: {file_path.name}", ""]
        for blk in blocks:
            fields: dict[str, str] = {}
            for line in blk.splitlines():
                if ":" not in line:
                    continue
                k_raw, val = line.split(":", 1)
                k = k_raw.split(";", 1)[0].strip().upper()
                fields[k] = val.replace("\\n", "\n").replace("\\,", ",").strip()
            dt_raw = fields.get("DTSTART", "")
            ev_date = ""
            ev_time = ""
            m_dt = re.match(r"(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2}))?", dt_raw)
            if m_dt:
                ev_date = f"{m_dt.group(1)}-{m_dt.group(2)}-{m_dt.group(3)}"
                if m_dt.group(4) and m_dt.group(5):
                    ev_time = f"{m_dt.group(4)}:{m_dt.group(5)}"
            summary = fields.get("SUMMARY", "").strip()
            location = fields.get("LOCATION", "").strip()
            desc = fields.get("DESCRIPTION", "").strip()
            org = fields.get("ORGANIZER", "").replace("mailto:", "").strip()
            if summary and ev_date:
                events.append(
                    {
                        "title": summary,
                        "event_date": ev_date,
                        "event_time": ev_time,
                        "category": "calendar",
                        "location": location,
                        "person_or_org": org,
                        "notes": desc,
                    }
                )
            md_lines.append(f"## {ev_date} {ev_time} — {summary or '(событие)'}")
            if location:
                md_lines.append(f"- **Место:** {location}")
            if org:
                md_lines.append(f"- **Организатор:** {org}")
            if desc:
                md_lines.append(f"\n{desc}\n")
        return "\n".join(md_lines), events

    @staticmethod
    def _extract_markdown_meta(raw_text: str) -> tuple[dict[str, Any], list[str], str]:
        """Extract Obsidian YAML frontmatter, [[wikilinks]], and body from Markdown notes."""
        meta: dict[str, Any] = {}
        body = raw_text
        if raw_text.startswith("---\n") or raw_text.startswith("---\r\n"):
            m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n(.*)$", raw_text, flags=re.DOTALL)
            if m:
                try:
                    loaded = yaml.safe_load(m.group(1))
                    if isinstance(loaded, dict):
                        meta = loaded
                except Exception:
                    pass
                body = m.group(2)
        links: list[str] = []
        seen: set[str] = set()
        for wl in re.findall(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]", raw_text):
            target = wl.strip()
            if target and target.lower() not in seen:
                seen.add(target.lower())
                links.append(target)
        return meta, links, body

    @staticmethod
    def _split_text_pages(text: str, chars_per_page: int = 3500) -> list[str]:
        if len(text) <= chars_per_page:
            return [text]

        raw_lines = text.splitlines(keepends=True)
        # Force-split overly long lines without \n so pages stay bounded
        lines: list[str] = []
        for ln in raw_lines:
            if len(ln) <= chars_per_page:
                lines.append(ln)
            else:
                for pos in range(0, len(ln), chars_per_page):
                    lines.append(ln[pos : pos + chars_per_page])

        pages: list[str] = []
        buf: list[str] = []
        cur_len = 0
        active_tbl_hdr: tuple[str, str] | None = None
        i = 0
        n = len(lines)
        while i < n:
            line = lines[i]
            s_line = line.strip()
            # Detect start of Markdown table (header + | --- | separator)
            if (
                s_line.startswith("|")
                and "|" in s_line[1:]
                and i + 1 < n
                and re.match(r"^\|[\s:\-\|]+\|$", lines[i + 1].strip())
            ):
                hdr_line = line if line.endswith("\n") else line + "\n"
                sep_line = lines[i + 1] if lines[i + 1].endswith("\n") else lines[i + 1] + "\n"
                hdr_len = len(hdr_line) + len(sep_line)
                if buf and cur_len + hdr_len >= chars_per_page:
                    pages.append("".join(buf).strip())
                    buf = []
                    cur_len = 0
                active_tbl_hdr = (hdr_line, sep_line)
                buf.extend([hdr_line, sep_line])
                cur_len += hdr_len
                i += 2
                continue

            if active_tbl_hdr is not None and not s_line.startswith("|"):
                active_tbl_hdr = None

            buf.append(line)
            cur_len += len(line)
            if cur_len >= chars_per_page:
                pages.append("".join(buf).strip())
                buf = []
                cur_len = 0
                if (
                    active_tbl_hdr is not None
                    and i + 1 < n
                    and lines[i + 1].strip().startswith("|")
                ):
                    buf.extend([active_tbl_hdr[0], active_tbl_hdr[1]])
                    cur_len = len(active_tbl_hdr[0]) + len(active_tbl_hdr[1])
            i += 1
        if buf:
            pages.append("".join(buf).strip())
        return pages

    @staticmethod
    def _csv_to_markdown_bounded(raw_csv: str) -> tuple[str, bool]:
        sample = raw_csv[:4096]
        dialect = None
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=";,\t|")
        except csv.Error:
            dialect = None
        reader = csv.reader(io.StringIO(raw_csv), dialect=dialect) if dialect else csv.reader(io.StringIO(raw_csv))
        rows: list[list[str]] = []
        truncated = False
        for r_idx, row in enumerate(reader):
            if r_idx >= _MAX_SHEET_ROWS:
                truncated = True
                break
            if len(row) > _MAX_SHEET_COLS:
                if any(str(c).strip() != "" for c in row[_MAX_SHEET_COLS:]):
                    truncated = True
                row = row[:_MAX_SHEET_COLS]
            rows.append(row)
        if not rows:
            return raw_csv, truncated
        return _rows_to_markdown_table(rows), truncated

    @classmethod
    def _csv_to_markdown(cls, raw_csv: str) -> str:
        md, _ = cls._csv_to_markdown_bounded(raw_csv)
        return md


def compute_image_dhash(image_or_path: Any, hash_size: int = 8) -> str:
    """Compute a 64-bit perceptual difference hash (dHash) as a 16-char hex string."""
    try:
        from PIL import Image

        if isinstance(image_or_path, (str, Path)):
            with Image.open(image_or_path) as im:
                gray = im.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
        else:
            gray = image_or_path.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
        pixels = list(gray.get_flattened_data()) if hasattr(gray, "get_flattened_data") else list(gray.getdata())
        bits = 0
        for row in range(hash_size):
            row_start = row * (hash_size + 1)
            for col in range(hash_size):
                bits = (bits << 1) | (1 if pixels[row_start + col] > pixels[row_start + col + 1] else 0)
        return f"{bits:0{(hash_size * hash_size) // 4}x}"
    except Exception:
        return ""


def hamming_distance_hex(h1: str, h2: str) -> int:
    """Compute Hamming distance between two equal-length hex hashes."""
    if not h1 or not h2 or len(h1) != len(h2):
        return 999
    return (int(h1, 16) ^ int(h2, 16)).bit_count()


def build_chunk_header(
    *,
    filename: str,
    doc_type: str = "document",
    topic: str = "",
    doc_date: str = "",
    counterparty: str = "",
    subject: str = "",
) -> str:
    """Build compact contextual metadata header prepended to chunks before embedding."""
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


def build_parent_child_chunks(
    pages: list[dict[str, Any]],
    *,
    sections: list[dict[str, Any]] | None = None,
    filename: str,
    doc_type: str = "document",
    topic: str = "",
    doc_date: str = "",
    counterparty: str = "",
    subject: str = "",
    max_chars: int = 1400,
    overlap_chars: int = 200,
) -> list[dict[str, Any]]:
    """Split pages into structure-aware chunks keeping tables intact and attaching section/bbox metadata."""
    return build_structured_chunks(
        pages,
        sections=sections,
        filename=filename,
        doc_type=doc_type,
        topic=topic,
        doc_date=doc_date,
        counterparty=counterparty,
        subject=subject,
        max_chars=max_chars,
        overlap_chars=overlap_chars,
    )
