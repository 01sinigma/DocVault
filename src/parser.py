"""Document parser powered by LiteParse (OCRia-nano), native Office/EML parsers, and deterministic entity extraction."""

from __future__ import annotations

import codecs
import csv
import email
import html
import io
import os
import re
from dataclasses import asdict, dataclass, field, is_dataclass
from email import policy
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import yaml

from .model_lifecycle import TTLLazyModel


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
    ".txt",
    ".md",
    ".csv",
    ".docx",
    ".doc",
    ".odt",
    ".xlsx",
    ".xls",
    ".rtf",
    ".eml",
    ".msg",
    ".ics",
    ".zip",
}

VISUAL_OCR_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".tiff", ".tif", ".webp", ".bmp"}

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
    rf"(?:\b(?:\d{{2}}\.\d{{2}}\.\d{{4}}|\d{{4}}-\d{{2}}-\d{{2}}"
    rf"|«?\d{{1,2}}»?\s*\.?\s*(?:de\s+|del\s+)?(?:{_MONTH_WORDS})\s+(?:de\s+|del\s+)?\d{{4}}"
    rf"|(?:{_MONTH_WORDS})\s+\d{{1,2}},?\s+\d{{4}})\b"
    rf"|\d{{4}}\s*年\s*\d{{1,2}}\s*月\s*\d{{1,2}}\s*日"
    rf"|\d{{4}}\s*년\s*\d{{1,2}}\s*월\s*\d{{1,2}}\s*일)",
    re.IGNORECASE,
)


def normalize_multilingual_date(raw: str) -> str:
    """Normalize dates across EN/RU/DE/ES/FR/PT/IT/ZH/JA/KO into YYYY-MM-DD."""
    s = (raw or "").strip().replace("«", "").replace("»", "")
    if not s:
        return ""
    m_cjk = re.match(r"^(\d{4})\s*[年년]\s*(\d{1,2})\s*[月월]\s*(\d{1,2})\s*[日일]?$", s)
    if m_cjk:
        y, mo, d = int(m_cjk.group(1)), int(m_cjk.group(2)), int(m_cjk.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m_iso = re.match(r"^(\d{4})[-./](\d{2})[-./](\d{2})", s)
    if m_iso:
        return f"{m_iso.group(1)}-{m_iso.group(2)}-{m_iso.group(3)}"
    m_eu = re.match(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{4})$", s)
    if m_eu:
        d, mo, y = int(m_eu.group(1)), int(m_eu.group(2)), int(m_eu.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m_dmy = re.match(r"^(\d{1,2})\s*\.?\s*(?:de\s+|del\s+)?([A-Za-zÀ-ÖØ-öø-ÿА-Яа-яЁё]+)\s+(?:de\s+|del\s+)?(\d{4})$", s, re.IGNORECASE)
    if m_dmy:
        d, mword, y = int(m_dmy.group(1)), m_dmy.group(2).lower(), int(m_dmy.group(3))
        mo = _MONTH_MAP.get(mword)
        if mo and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m_mdy = re.match(r"^([A-Za-zÀ-ÖØ-öø-ÿА-Яа-яЁё]+)\s+(\d{1,2}),?\s+(\d{4})$", s, re.IGNORECASE)
    if m_mdy:
        mword, d, y = m_mdy.group(1).lower(), int(m_mdy.group(2)), int(m_mdy.group(3))
        mo = _MONTH_MAP.get(mword)
        if mo and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    try:
        import dateparser  # type: ignore

        dt = dateparser.parse(s, languages=["en", "ru", "de", "es", "fr", "pt", "it", "zh", "ja", "ko"])
        if dt:
            return dt.strftime("%Y-%m-%d")
    except Exception:
        pass
    return ""
DOC_NUM_RE = re.compile(
    r"(?:договор|контракт|сч[её]т|акт|упд|накладная|спецификация|приложение|приказ|№"
    r"|contract|invoice|agreement|vertrag|rechnung|factura|facture|fattura|fatura|合同|发票|契約|請求書|계약|청구서)"
    r"(?:[ \t]{0,4}(?:№|N°|No\.?|Nr\.?|#|:))?[ \t]{0,4}([A-Za-zА-Яа-я0-9][A-Za-zА-Яа-я0-9\-/\.]{1,24})",
    re.IGNORECASE,
)
_MONEY_NUM = r"\d+(?:[\s\u00a0.,]\d{3})*(?:[.,]\d{1,2})?"
MONEY_RE = re.compile(
    rf"(?:"
    rf"(?<!\w)(?P<num_post>{_MONEY_NUM})\s*(?:(?:руб\.?|RUB|USD|EUR|Euro|евро|CHF|GBP|JPY|CNY|RMB|KRW|BRL|BRL\$|원|円|元)(?!\w)|[₽$€£¥₩])"
    rf"|"
    rf"(?:(?<!\w)(?:EUR|USD|CHF|GBP|JPY|CNY|RMB|KRW|BRL|R\$)(?!\w)|[₽$€£¥₩])\s*(?P<num_pre>{_MONEY_NUM})(?!\w)"
    rf")",
    re.IGNORECASE,
)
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


def _needs_vlm_ocr(text: str, is_visual_doc: bool, min_chars: int = 30) -> bool:
    """Heuristic detecting low-quality OCR or handwritten/formula pages needing VLM inspection."""
    if not is_visual_doc:
        return False
    stripped = text.strip()
    if len(stripped) < min_chars:
        return True
    garbled = sum(1 for ch in stripped if ch in "\ufffd□■▪▫" or (ord(ch) < 32 and ch not in "\n\r\t"))
    return (garbled / max(1, len(stripped))) > 0.10


def render_pdf_page_png(pdf_path: Path, page_num: int, out_path: Path, scale: float = 2.0) -> bool:
    """Render a 1-indexed PDF page to PNG using pypdfium2 for external VLM inspection."""
    try:
        import pypdfium2 as pdfium

        out_path.parent.mkdir(parents=True, exist_ok=True)
        pdf = pdfium.PdfDocument(str(pdf_path))
        try:
            idx = page_num - 1
            if idx < 0 or idx >= len(pdf):
                return False
            page = pdf[idx]
            bitmap = page.render(scale=scale)
            pil_image = bitmap.to_pil()
            pil_image.save(str(out_path), format="PNG")
            return True
        finally:
            pdf.close()
    except Exception:
        return False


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
                    cells = [c.strip() for c in raw_row.strip().strip("|").split("|")]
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


def extract_entities(text: str, page_num: int) -> list[dict[str, Any]]:
    """Deterministic extraction of phones, emails, INN/KPP/OGRN, IBAN, dates, contract numbers, and sums."""
    entities: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    mask_chars = list(text)

    def _mask_span(start: int, end: int) -> None:
        for idx in range(max(0, start), min(len(mask_chars), end)):
            mask_chars[idx] = " "

    def _add(etype: str, val: str, norm: str) -> None:
        key = (etype, norm)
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
        norm = normalize_multilingual_date(val) or val.lower()
        _add("date", val, norm)

    for m in DOC_NUM_RE.finditer(text):
        val = m.group(1).strip(".,;:")
        if val.isdigit() and len(val) == 4 and 1900 <= int(val) <= 2100:
            continue
        if any(ch.isdigit() for ch in val):
            _add("doc_number", val, val.lower())

    for m in MONEY_RE.finditer(text):
        raw_num = (m.group("num_post") or m.group("num_pre") or "").replace("\u00a0", "").replace(" ", "")
        if "." in raw_num and "," in raw_num:
            if raw_num.rfind(",") > raw_num.rfind("."):
                norm = raw_num.replace(".", "").replace(",", ".")
            else:
                norm = raw_num.replace(",", "")
        else:
            norm = raw_num.replace(",", ".")
        _add("money", m.group(0).strip(), norm)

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
    {"tag_type": "person", "label": "Персона / ФИО", "description": "Имена сотрудников, руководителей и контактных лиц", "regex_pattern": "", "table_column_hints": ["фио", "сотрудник", "руководитель", "контакт", "клиент", "получатель", "name"], "link_documents": True, "is_builtin": True},
    {"tag_type": "project", "label": "Проект / тема", "description": "Названия проектов, объектов и направлений", "regex_pattern": "", "table_column_hints": ["проект", "объект", "направление", "project"], "link_documents": True, "is_builtin": True},
    {"tag_type": "deadline", "label": "Срок / дедлайн", "description": "Крайние сроки исполнения и подачи документов", "regex_pattern": "", "table_column_hints": ["срок", "дедлайн", "до", "frist", "deadline"], "link_documents": False, "is_builtin": True},
    {"tag_type": "doctor", "label": "Врач / специалист", "description": "Лечащие врачи, профильные специалисты", "regex_pattern": "", "table_column_hints": ["врач", "доктор", "терапевт", "специалист", "arzt", "dr.", "doctor"], "link_documents": True, "is_builtin": True},
    {"tag_type": "clinic", "label": "Клиника / праксис", "description": "Медицинские клиники, больницы, лаборатории и праксисы", "regex_pattern": "", "table_column_hints": ["клиника", "поликлиника", "больница", "лаборатория", "praxis", "klinik", "krankenhaus", "mvz"], "link_documents": True, "is_builtin": True},
    {"tag_type": "medication", "label": "Назначение / препарат", "description": "Лекарства, рецепты, схемы и дозировки", "regex_pattern": "", "table_column_hints": ["препарат", "лекарство", "рецепт", "дозировка", "medikament", "rezept", "wirkstoff"], "link_documents": False, "is_builtin": True},
    {"tag_type": "address", "label": "Адрес", "description": "Адреса встреч, клиник, приёмов и организаций", "regex_pattern": "", "table_column_hints": ["адрес", "улица", "кабинет", "adresse", "anschrift", "straße"], "link_documents": False, "is_builtin": True},
    {"tag_type": "insurance_number", "label": "Страховой полис", "description": "Номер полиса ОМС/ДМС или Versichertennummer", "regex_pattern": r"(?:Versichertennummer|Krankenkassennummer|Полис\s*ОМС|Страховой\s*полис)\s*[:№#]?\s*([A-ZА-Я0-9][A-ZА-Я0-9\-]{6,20})", "table_column_hints": ["полис", "омс", "дмс", "versichertennummer", "krankenkasse"], "link_documents": True, "is_builtin": True},
]


def validate_tag_regex(pattern: str) -> re.Pattern[str] | None:
    """Compile and validate a tag regex, rejecting invalid syntax or empty-string matches."""
    cleaned = (pattern or "").strip()
    if not cleaned:
        return None
    if len(cleaned) > 512:
        raise ValueError("Regex pattern exceeds 512 characters limit.")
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
    if tag_type == "money":
        m = re.search(r"(\d[\d\s\u00a0]*(?:[.,]\d{1,2})?)", val)
        if m:
            return m.group(1).replace("\u00a0", "").replace(" ", "").replace(",", ".")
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
        key = (page_num, table_idx, tag_type, norm)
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
            matched_cols = [c_i for c_i, hdr in enumerate(headers) if hdr and any(h in hdr for h in hints)]
            if not matched_cols:
                continue
            for r_idx, row in enumerate(rows[1:], start=1):
                for c_i in matched_cols:
                    if c_i >= len(row):
                        continue
                    cell_val = row[c_i].strip()
                    if not cell_val or cell_val.lower() in skip_cell_vals:
                        continue
                    # For numeric identifier types, avoid grabbing non-numeric header/label prose
                    if ttype in {"inn", "kpp", "ogrn", "bik", "bank_account"} and not any(ch.isdigit() for ch in cell_val):
                        continue
                    norm = normalize_tag_value(ttype, cell_val)
                    _add(t_idx, r_idx, ttype, cell_val, norm, "table_header")
                    table_added += 1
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
            return f"*[Иллюстрация: {alt}]*"
        return f"*[Иллюстрация в оригинале: {filename}]*"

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


class DocumentParser:
    """Local CPU document parser using LiteParse (OCRia-nano) plus native Office/EML parsers."""

    def __init__(
        self,
        backend: str = "ocria-nano",
        cache_dir: Path | None = None,
        max_pages: int = 100,
        min_chars_per_page: int = 30,
        ttl_seconds: float = 180.0,
    ) -> None:
        self.backend = backend
        self.cache_dir = cache_dir
        self.max_pages = max_pages
        self.min_chars_per_page = min_chars_per_page
        self._lazy_parser = TTLLazyModel(
            name=f"ocr:{backend}",
            loader=self._load_liteparse,
            ttl_seconds=ttl_seconds,
        )

    def _load_liteparse(self) -> Any:
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            os.environ["LITEPARSE_MODEL_DIR"] = str(self.cache_dir)
        from liteparse import LiteParse

        try:
            return LiteParse(
                ocr_backend=self.backend,
                ocr_enabled=True,
                max_pages=self.max_pages,
                output_format="markdown",
                extract_blocks=True,
                quiet=True,
            )
        except TypeError:
            return LiteParse(ocr_backend=self.backend)

    def _get_liteparse(self) -> Any:
        return self._lazy_parser.get()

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
                raw_text = self._csv_to_markdown(raw_text)
            elif ext == ".md":
                doc_type = "note"
                yaml_meta, wikilinks, raw_text_clean = self._extract_markdown_meta(raw_text)
                if raw_text_clean.strip():
                    raw_text = raw_text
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
            for idx, txt in enumerate(chunks, start=1):
                pages.append({"page_num": idx, "text": txt, "blocks": [], "needs_vlm_ocr": False})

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

        elif ext == ".xls":
            pages, truncated = self._parse_xls(file_path)

        elif ext == ".eml":
            doc_type = "email"
            eml_md, attachments, meta = self._parse_eml(file_path)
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
            temp_pw_parser = None
            try:
                if password:
                    if self.cache_dir is not None:
                        self.cache_dir.mkdir(parents=True, exist_ok=True)
                        os.environ["LITEPARSE_MODEL_DIR"] = str(self.cache_dir)
                    from liteparse import LiteParse

                    temp_pw_parser = LiteParse(
                        ocr_backend=self.backend,
                        ocr_enabled=True,
                        max_pages=self.max_pages,
                        output_format="markdown",
                        extract_blocks=True,
                        quiet=True,
                        password=password,
                    )
                    parser = temp_pw_parser
                else:
                    parser = self._get_liteparse()
                res = parser.parse(file_path)
            finally:
                if temp_pw_parser is not None:
                    del temp_pw_parser
            raw_pages = getattr(res, "pages", None)
            total_pages = int(getattr(res, "total_pages", 0) or 0)
            if total_pages > self.max_pages:
                truncated = True
            if raw_pages is not None:
                if len(raw_pages) > self.max_pages:
                    raw_pages = raw_pages[: self.max_pages]
                    truncated = True
                for idx, p in enumerate(raw_pages, start=1):
                    p_num = int(getattr(p, "page_num", None) or getattr(p, "page", None) or idx)
                    p_text = _sanitize_broken_md_images(str(getattr(p, "markdown", None) or getattr(p, "text", None) or ""))
                    p_blocks = self._serialize_blocks(getattr(p, "blocks", None))
                    pages.append(
                        {
                            "page_num": p_num,
                            "text": p_text,
                            "blocks": p_blocks,
                            "needs_vlm_ocr": _needs_vlm_ocr(p_text, is_visual, self.min_chars_per_page),
                        }
                    )
            else:
                full_text = str(getattr(res, "markdown", None) or getattr(res, "text", None) or "")
                blocks = self._serialize_blocks(getattr(res, "blocks", None))
                split_pages = re.split(r"\n---\s*Page\s+\d+\s*---\n|\f", full_text)
                split_pages = [s for s in split_pages if s.strip()] or [full_text]
                if len(split_pages) > self.max_pages:
                    split_pages = split_pages[: self.max_pages]
                    truncated = True
                for idx, p_text in enumerate(split_pages, start=1):
                    cleaned = _sanitize_broken_md_images(p_text.strip())
                    pages.append(
                        {
                            "page_num": idx,
                            "text": cleaned,
                            "blocks": blocks if idx == 1 else [],
                            "needs_vlm_ocr": _needs_vlm_ocr(cleaned, is_visual, self.min_chars_per_page),
                        }
                    )

        all_tables: list[dict[str, Any]] = []
        all_entities: list[dict[str, Any]] = []
        md_parts: list[str] = []

        for p in pages:
            p_num = p["page_num"]
            p_text = p["text"]
            all_tables.extend(extract_markdown_tables(p_text, p_num))
            all_entities.extend(extract_entities(p_text, p_num))
            md_parts.append(f"<!-- Page {p_num} -->\n{p_text}")

        outline = _extract_outline(pages)
        return ParsedDocument(
            filename=file_path.name,
            page_count=len(pages),
            pages=pages,
            tables=all_tables,
            entities=all_entities,
            outline=outline,
            full_markdown="\n\n".join(md_parts),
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
        )

    @staticmethod
    def _parse_docx(file_path: Path) -> str:
        from docx import Document
        from docx.oxml.table import CT_Tbl
        from docx.oxml.text.paragraph import CT_P
        from docx.table import Table
        from docx.text.paragraph import Paragraph

        doc = Document(str(file_path))
        blocks_md: list[str] = []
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
                rows = [[cell.text.strip() for cell in row.cells] for row in tbl.rows]
                md_tbl = _rows_to_markdown_table(rows)
                if md_tbl:
                    blocks_md.append(md_tbl)
        return "\n\n".join(blocks_md)

    @staticmethod
    def _parse_odt(file_path: Path) -> str:
        """Parse OpenDocument (.odt) paragraphs, headings, and tables via native ZIP/XML."""
        import xml.etree.ElementTree as ET
        import zipfile

        with zipfile.ZipFile(file_path, "r") as zf:
            if "content.xml" not in zf.namelist():
                raise ValueError(f"Invalid ODT archive (missing content.xml): {file_path.name}")
            root = ET.fromstring(zf.read("content.xml"))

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
        for child in body:
            lt = _local_tag(child.tag)
            if lt == "h":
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
                        cell_txt = " ".join("".join(tc.itertext()).split()).strip()
                        row_cells.append(cell_txt)
                    if any(row_cells):
                        rows.append(row_cells)
                md_tbl = _rows_to_markdown_table(rows)
                if md_tbl:
                    blocks_md.append(md_tbl)
            elif lt == "list":
                for item in child:
                    txt = " ".join("".join(item.itertext()).split()).strip()
                    if txt:
                        blocks_md.append(f"- {txt}")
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

        # 1. macOS built-in textutil
        textutil_bin = shutil.which("textutil")
        if textutil_bin and is_ole2:
            proc = subprocess.run(
                [textutil_bin, "-convert", "txt", "-stdout", str(file_path)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip(), ""

        # 2. antiword / catdoc (Linux/macOS)
        for tool in ("antiword", "catdoc"):
            tbin = shutil.which(tool)
            if tbin and is_ole2:
                proc = subprocess.run(
                    [tbin, str(file_path)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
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
                    [lo_bin, "--headless", "--convert-to", "txt:Text", "--outdir", td, str(file_path)],
                    capture_output=True,
                    text=True,
                    timeout=45,
                    check=False,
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

    def _parse_xlsx(self, file_path: Path) -> tuple[list[dict[str, Any]], bool]:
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
                for r in ws.iter_rows(values_only=True):
                    if any(v is not None and str(v).strip() != "" for v in r):
                        rows.append(["" if v is None else str(v) for v in r])
                md_tbl = _rows_to_markdown_table(rows) if rows else "_Пустой лист_"
                txt = f"# Лист: {sheet_name}\n\n{md_tbl}"
                pages.append({"page_num": idx, "text": txt, "blocks": [], "needs_vlm_ocr": False})
        finally:
            wb.close()
        if not pages:
            pages.append({"page_num": 1, "text": "_Пустая книга Excel_", "blocks": [], "needs_vlm_ocr": False})
        return pages, truncated

    def _parse_xls(self, file_path: Path) -> tuple[list[dict[str, Any]], bool]:
        import datetime as _dt
        import xlrd

        wb = xlrd.open_workbook(str(file_path))
        pages: list[dict[str, Any]] = []
        truncated = False
        for idx, sheet_name in enumerate(wb.sheet_names(), start=1):
            if idx > self.max_pages:
                truncated = True
                break
            sh = wb.sheet_by_name(sheet_name)
            rows: list[list[str]] = []
            for r_i in range(sh.nrows):
                row_vals: list[str] = []
                for c_i in range(sh.ncols):
                    cell = sh.cell(r_i, c_i)
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        dt = xlrd.xldate_as_datetime(cell.value, wb.datemode)
                        sval = dt.strftime("%d.%m.%Y") if isinstance(dt, _dt.datetime) else str(dt)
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
    def _parse_eml(file_path: Path) -> tuple[str, list[tuple[str, bytes]], dict[str, Any]]:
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
        attachments: list[tuple[str, bytes]] = []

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
                disp = part.get_content_disposition()
                ctype = part.get_content_type()
                fname = part.get_filename()
                if ctype == "message/rfc822":
                    sub_payload = part.get_payload()
                    sub_msgs = sub_payload if isinstance(sub_payload, list) else [sub_payload]
                    for sub in sub_msgs:
                        if hasattr(sub, "as_bytes"):
                            nested_count += 1
                            sub_name = Path(fname).name if fname else f"forwarded_{nested_count}.eml"
                            if not sub_name.lower().endswith(".eml"):
                                sub_name += ".eml"
                            sub_subj = str(sub.get("Subject", "") or "").strip()
                            sub_from = str(sub.get("From", "") or "").strip()
                            if sub_subj or sub_from:
                                meta_hdr = " | ".join(x for x in (sub_subj, sub_from) if x)
                                plain_parts.append(f"--- Вложенное письмо ({sub_name}): {meta_hdr} ---")
                            attachments.append((sub_name, sub.as_bytes()))
                    continue
                if disp == "attachment" or fname:
                    payload = part.get_payload(decode=True)
                    if payload and fname:
                        attachments.append((Path(fname).name, payload))
                elif ctype == "text/plain":
                    plain_parts.append(_safe_part_text(part))
                elif ctype == "text/html":
                    html_parts.append(_safe_part_text(part))
        else:
            ctype = msg.get_content_type()
            content = _safe_part_text(msg)
            if ctype == "text/html":
                html_parts.append(content)
            else:
                plain_parts.append(content)

        body = "\n\n".join(p.strip() for p in plain_parts if p and p.strip())
        if not body and html_parts:
            raw_html = "\n".join(html_parts)
            stripped = re.sub(r"<[^>]+>", " ", raw_html)
            body = html.unescape(re.sub(r"\s+", " ", stripped)).strip()

        if attachments:
            att_list = ", ".join(name for name, _ in attachments)
            headers.append(f"- **Вложения:** {att_list}")

        full_md = "\n".join(headers) + "\n\n" + (body or "_Пустое письмо_")
        return (
            full_md,
            attachments,
            {
                "sender": sender,
                "recipient": recipient,
                "cc": cc,
                "subject": subject,
                "email_date": iso_date,
                "message_id": message_id,
                "in_reply_to": in_reply_to,
                "references": refs,
            },
        )

    @staticmethod
    def _parse_msg(file_path: Path) -> tuple[str, list[tuple[str, bytes]], dict[str, Any]]:
        """Parse Outlook .msg via optional extract_msg or built-in OLE/UTF-16LE header & body extractor."""
        try:
            import extract_msg  # type: ignore

            m = extract_msg.Message(str(file_path))
            subject = str(getattr(m, "subject", "") or "").strip()
            sender = str(getattr(m, "sender", "") or "").strip()
            recipient = str(getattr(m, "to", "") or "").strip()
            raw_date = str(getattr(m, "date", "") or "").strip()
            body = str(getattr(m, "body", "") or "").strip()
            atts: list[tuple[str, bytes]] = []
            for att in getattr(m, "attachments", []) or []:
                aname = getattr(att, "longFilename", None) or getattr(att, "shortFilename", None)
                adata = getattr(att, "data", None)
                if aname and isinstance(adata, (bytes, bytearray)):
                    atts.append((Path(aname).name, bytes(adata)))
            iso_date = normalize_multilingual_date(raw_date)
            md = f"# {subject or '(без темы)'}\n- **От:** {sender}\n- **Кому:** {recipient}\n- **Дата:** {raw_date}\n\n{body or '_Пустое письмо_'}"
            return md, atts, {"sender": sender, "recipient": recipient, "subject": subject, "email_date": iso_date}
        except Exception:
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
            return md, [], {"sender": sender, "recipient": recipient, "subject": subject, "email_date": iso_date}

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
        pages: list[str] = []
        lines = text.splitlines(keepends=True)
        buf: list[str] = []
        cur_len = 0
        for line in lines:
            buf.append(line)
            cur_len += len(line)
            if cur_len >= chars_per_page:
                pages.append("".join(buf).strip())
                buf = []
                cur_len = 0
        if buf:
            pages.append("".join(buf).strip())
        return pages

    @staticmethod
    def _csv_to_markdown(raw_csv: str) -> str:
        sample = raw_csv[:4096]
        dialect = None
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=";,\t|")
        except csv.Error:
            dialect = None
        reader = csv.reader(io.StringIO(raw_csv), dialect=dialect) if dialect else csv.reader(io.StringIO(raw_csv))
        rows = list(reader)
        if not rows:
            return raw_csv
        return _rows_to_markdown_table(rows)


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
    filename: str,
    doc_type: str = "document",
    topic: str = "",
    doc_date: str = "",
    counterparty: str = "",
    subject: str = "",
    max_chars: int = 1400,
    overlap_chars: int = 200,
) -> list[dict[str, Any]]:
    """Split pages into overlapping child chunks paired with full parent page context and header."""
    header = build_chunk_header(
        filename=filename,
        doc_type=doc_type,
        topic=topic,
        doc_date=doc_date,
        counterparty=counterparty,
        subject=subject,
    )
    chunks: list[dict[str, Any]] = []
    step = max(200, int(max_chars) - max(0, int(overlap_chars)))
    for p in pages:
        p_num = int(p.get("page_num", 1))
        raw_page = str(p.get("text") or "").strip()
        if not raw_page:
            chunks.append(
                {
                    "page_num": p_num,
                    "chunk_idx": 1,
                    "header": header,
                    "text": "(пустая страница)",
                    "parent_text": "(пустая страница)",
                    "embed_text": f"{header}\n(пустая страница)",
                }
            )
            continue
        parent_text = raw_page[:4000]
        if len(raw_page) <= max_chars:
            chunks.append(
                {
                    "page_num": p_num,
                    "chunk_idx": 1,
                    "header": header,
                    "text": raw_page,
                    "parent_text": parent_text,
                    "embed_text": f"{header}\n{raw_page}",
                }
            )
            continue
        pos = 0
        c_idx = 1
        while pos < len(raw_page):
            slice_txt = raw_page[pos : pos + max_chars].strip()
            if slice_txt:
                chunks.append(
                    {
                        "page_num": p_num,
                        "chunk_idx": c_idx,
                        "header": header,
                        "text": slice_txt,
                        "parent_text": parent_text,
                        "embed_text": f"{header}\n{slice_txt}",
                    }
                )
                c_idx += 1
            if pos + max_chars >= len(raw_page):
                break
            pos += step
    return chunks
