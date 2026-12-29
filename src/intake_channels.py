"""Multi-channel intake helpers: extraction profiles, taxonomy constraints, IMAP sync, QR SVG, and LAN mobile upload."""

from __future__ import annotations

import atexit
import copy
import email
import email.policy
import hmac
import html
import importlib
import json
import os
import re
import secrets
import socket
import ssl
import tempfile
import threading
import weakref
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
from xml.sax.saxutils import escape as xml_escape

from .logging_utils import log_stage, opaque_file_ref

EXTRACTION_PROFILES: dict[str, dict[str, Any]] = {
    "finance_invoice": {
        "label": "Finance / Invoice",
        "expected_tags": [
            "money",
            "doc_number",
            "doc_date",
            "due_date",
            "iban",
            "organization",
            "counterparty",
            "tax_id_eu",
            "inn",
        ],
        "required_fields": ["doc_date", "sender", "money", "doc_number"],
        "keywords": [
            "invoice",
            "receipt",
            "payment due",
            "amount due",
            "vat",
            "subtotal",
            "total due",
            "bill to",
            "счет",
            "счёт",
            "квитанция",
            "оплата",
            "итого к оплате",
            "ндс",
            "платеж",
            "rechnung",
            "rechnungsnummer",
            "zahlungsziel",
            "mwst",
            "gesamtbetrag",
            "quittung",
            "factura",
            "importe total",
            "iva",
            "vencimiento",
            "facture",
            "montant ttc",
            "tva",
            "échéance",
        ],
    },
    "contract_agreement": {
        "label": "Contract / Agreement",
        "expected_tags": [
            "doc_number",
            "doc_date",
            "expiry_date",
            "end_date",
            "money",
            "counterparty",
            "organization",
            "person",
            "iban",
        ],
        "required_fields": ["doc_date", "counterparty", "doc_number"],
        "keywords": [
            "contract",
            "agreement",
            "lease",
            "rental",
            "addendum",
            "terms and conditions",
            "effective date",
            "termination",
            "договор",
            "соглашение",
            "контракт",
            "аренда",
            "дополнительное соглашение",
            "срок действия",
            "vertrag",
            "mietvertrag",
            "vereinbarung",
            "laufzeit",
            "kündigung",
            "contrato",
            "arrendamiento",
            "acuerdo",
            "vigencia",
            "contrat",
            "bail",
            "avenant",
            "durée",
            "résiliation",
        ],
    },
    "government_notice": {
        "label": "Government / Official Notice",
        "expected_tags": [
            "case_number",
            "doc_number",
            "doc_date",
            "due_date",
            "organization",
            "person",
            "money",
        ],
        "required_fields": ["doc_date", "sender", "case_number"],
        "keywords": [
            "official notice",
            "tax office",
            "court",
            "summons",
            "permit",
            "visa",
            "residence",
            "ministry",
            "уведомление",
            "постановление",
            "суд",
            "налоговая",
            "госуслуги",
            "заявление",
            "дело №",
            "bescheid",
            "finanzamt",
            "jobcenter",
            "behörde",
            "aktenzeichen",
            "ausländerbehörde",
            "notificación",
            "agencia tributaria",
            "juzgado",
            "resolución",
            "expediente",
            "avis",
            "impôts",
            "préfecture",
            "tribunal",
            "décision",
        ],
    },
    "medical_record": {
        "label": "Medical Record / Lab Result",
        "expected_tags": [
            "doc_date",
            "person",
            "organization",
            "doc_number",
        ],
        "required_fields": ["doc_date", "sender", "summary"],
        "keywords": [
            "diagnosis",
            "prescription",
            "laboratory",
            "lab result",
            "blood test",
            "patient",
            "doctor",
            "clinic",
            "hospital",
            "диагноз",
            "анализ",
            "рецепт",
            "пациент",
            "клиника",
            "врач",
            "заключение",
            "лаборатория",
            "befund",
            "diagnose",
            "labor",
            "rezept",
            "arzt",
            "klinik",
            "patient",
            "diagnóstico",
            "receta",
            "análisis",
            "paciente",
            "clínica",
            "médico",
            "diagnostic",
            "ordonnance",
            "résultat",
            "laboratoire",
            "hôpital",
            "médecin",
        ],
    },
    "correspondence": {
        "label": "Correspondence / Letter",
        "expected_tags": [
            "doc_date",
            "email",
            "phone",
            "organization",
            "counterparty",
            "person",
            "doc_number",
        ],
        "required_fields": ["doc_date", "sender", "subject"],
        "keywords": [
            "dear ",
            "sincerely",
            "regards",
            "subject:",
            "from:",
            "to:",
            "correspondence",
            "letter",
            "уважаем",
            "с уважением",
            "письмо",
            "тема:",
            "от:",
            "кому:",
            "sehr geehrte",
            "mit freundlichen grüßen",
            "betreff:",
            "schreiben",
            "brief",
            "estimado",
            "atentamente",
            "asunto:",
            "carta",
            "madame",
            "monsieur",
            "cordialement",
            "objet:",
            "courrier",
        ],
    },
}

_PROFILE_PRIORITY = (
    "finance_invoice",
    "contract_agreement",
    "government_notice",
    "medical_record",
    "correspondence",
)


def _compile_profile_kw(kw: str) -> re.Pattern[str]:
    low = kw.casefold()
    start_b = r"(?<!\w)" if low and low[0].isalnum() else ""
    end_b = r"(?!\w)" if low and low[-1].isalnum() else ""
    return re.compile(rf"{start_b}{re.escape(low)}{end_b}", re.UNICODE)


_PROFILE_COMPILED_PATTERNS: dict[str, tuple[list[re.Pattern[str]], list[re.Pattern[str]]]] = {
    key: (
        [_compile_profile_kw(tok) for tok in key.split("_") if len(tok) >= 4],
        [_compile_profile_kw(kw) for kw in prof["keywords"]],
    )
    for key, prof in EXTRACTION_PROFILES.items()
}


def match_extraction_profile(topic: str = "", doc_type: str = "", text: str = "") -> str:
    """Deterministically match a document to an extraction profile key (or '' if none)."""
    dt_low = str(doc_type or "").strip().casefold()
    tp_low = str(topic or "").strip().casefold()
    tx_low = str(text or "")[:8000].casefold()

    if dt_low in EXTRACTION_PROFILES:
        return dt_low
    if tp_low in EXTRACTION_PROFILES:
        return tp_low

    best_key = ""
    best_score = 0
    for key in _PROFILE_PRIORITY:
        key_pats, kw_pats = _PROFILE_COMPILED_PATTERNS[key]
        score = 0
        # Direct word-boundary match on canonical profile key stem
        if dt_low and any(pat.search(dt_low) for pat in key_pats):
            score += 4
        if tp_low and any(pat.search(tp_low) for pat in key_pats):
            score += 3
        for pat in kw_pats:
            if dt_low and pat.search(dt_low):
                score += 4
            if tp_low and pat.search(tp_low):
                score += 3
            if tx_low and pat.search(tx_low):
                score += 1
        if score > best_score:
            best_score = score
            best_key = key
    return best_key


def get_extraction_schema(profile: str) -> dict[str, Any]:
    """Return a copy of the requested extraction profile definition, or {} if unknown."""
    key = str(profile or "").strip().casefold()
    prof = EXTRACTION_PROFILES.get(key)
    return copy.deepcopy(prof) if prof is not None else {}


def get_taxonomy_constraints(db: Any, cfg: Any, *, max_items: int = 100) -> dict[str, Any]:
    """Return taxonomy reuse hints (strict flag, existing folders, top org/counterparty/tag types)."""
    cap = max(1, min(500, int(max_items)))
    strict = bool(getattr(cfg, "mcp_strict_taxonomy", True))

    folders: list[str] = []
    try:
        raw_folders = db.list_folders_tree()
        seen_f: set[str] = set()
        for item in raw_folders:
            path = str(item.get("path") or "").strip() if isinstance(item, dict) else str(item or "").strip()
            if path and path not in seen_f:
                seen_f.add(path)
                folders.append(path)
                if len(folders) >= cap:
                    break
    except Exception:
        try:
            with db._connect() as conn:
                rows = conn.execute("SELECT path FROM folders ORDER BY path LIMIT ?", (cap,)).fetchall()
                folders = [str(r[0]) for r in rows if r[0]]
        except Exception:
            folders = []

    organizations: list[str] = []
    counterparties: list[str] = []
    tag_types: list[str] = []
    try:
        with db._connect() as conn:
            for tag_name, target in (("organization", organizations), ("counterparty", counterparties)):
                rows = conn.execute(
                    """
                    SELECT t.value, COUNT(*) AS cnt
                    FROM document_tags t
                    JOIN documents d ON d.doc_id = t.doc_id
                    WHERE t.tag_type = ?
                      AND COALESCE(t.status, 'auto') != 'rejected'
                      AND COALESCE(d.deleted_at, '') = ''
                      AND COALESCE(d.is_active, 1) = 1
                      AND TRIM(t.value) != ''
                    GROUP BY u_lower(TRIM(t.normalized_value))
                    ORDER BY cnt DESC, t.value ASC
                    LIMIT ?
                    """,
                    (tag_name, cap),
                ).fetchall()
                target.extend(str(r[0]) for r in rows if r[0])

            t_rows = conn.execute(
                """
                SELECT tag_type FROM tag_definitions
                ORDER BY is_builtin DESC, tag_type ASC
                LIMIT ?
                """,
                (cap,),
            ).fetchall()
            tag_types = [str(r[0]) for r in t_rows if r[0]]
            if len(tag_types) < cap:
                seen_t = set(tag_types)
                extra_rows = conn.execute(
                    """
                    SELECT DISTINCT tag_type
                    FROM document_tags
                    WHERE TRIM(tag_type) != ''
                    ORDER BY tag_type ASC
                    LIMIT ?
                    """,
                    (cap,),
                ).fetchall()
                for r in extra_rows:
                    tv = str(r[0])
                    if tv not in seen_t:
                        seen_t.add(tv)
                        tag_types.append(tv)
                        if len(tag_types) >= cap:
                            break
    except Exception:
        pass

    guidance = (
        "Strict taxonomy mode: reuse existing folder paths, organization/counterparty names, and tag_types "
        "before creating new categories."
        if strict
        else "Prefer reusing existing folder paths, organization/counterparty names, and tag_types for consistency."
    )
    return {
        "strict_taxonomy": strict,
        "folders": folders,
        "organization": organizations,
        "counterparty": counterparties,
        "tag_types": tag_types,
        "guidance": guidance,
    }


_REF_STOP_WORDS = (
    r"от|до|на|по|за|из|для|при|без|или|и|в|к|с|о"
    r"|vom|von|zum|zur|für|fur|bis|am|im|mit|und"
    r"|for|from|dated|due|of|on|to|in|at|by|and|the"
    r"|du|au|aux|des|les|par|sur|avec|pour"
    r"|del|de|al|con|por|para"
)
_REF_VALUE_TAIL = (
    r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9/\-_.]*"
    rf"(?:[ \t]+(?!(?:{_REF_STOP_WORDS})(?!\w))[A-Za-zА-Яа-яЁё]{{1,4}}[ \t]+\d{{1,6}}(?:[/\-]\d{{2,4}})?)?"
)
_REF_SEP = r"[ \t]*(?:[:\-][ \t]*)?"

_REF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "invoice_no",
        re.compile(rf"\bRechnung(?:s)?[- ]?(?:Nr\.?|Nummer){_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "invoice_no",
        re.compile(rf"\bInvoice[ \t]*(?:#|No\.?|Number){_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "invoice_no",
        re.compile(rf"\bFacture[ \t]*n[°º]{_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "invoice_no",
        re.compile(rf"\bFactura[ \t]*n[°º]{_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "invoice_no",
        re.compile(rf"Сч[её]т[ \t]*№{_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "case_no",
        re.compile(rf"\bAktenzeichen{_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "case_no",
        re.compile(rf"\bAz\.?{_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "case_no",
        re.compile(rf"\bBG-?Nr\.?{_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "case_no",
        re.compile(rf"Дело[ \t]*№{_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "contract_no",
        re.compile(rf"\bVertrags?(?:nr\.?|nummer){_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "contract_no",
        re.compile(rf"\bContract[ \t]*(?:#|No\.?){_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "contract_no",
        re.compile(rf"Договор[ \t]*№{_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "order_no",
        re.compile(rf"\bOrder[ \t]*(?:#|No\.?){_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "order_no",
        re.compile(rf"\bPO[ \t]*(?:#|No\.?){_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "order_no",
        re.compile(rf"Заказ[ \t]*№{_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "policy_no",
        re.compile(rf"\bPolicy[ \t]*(?:#|No\.?){_REF_SEP}(?P<val>{_REF_VALUE_TAIL})", re.IGNORECASE),
    ),
    (
        "rfc_no",
        re.compile(r"\b(?P<val>RFC[ \t\-]?\d{3,5})\b", re.IGNORECASE),
    ),
    (
        "iso_no",
        re.compile(r"\b(?P<val>ISO(?:/IEC)?[ \t\-]?\d{4,5}(?:-\d{1,3})?)\b", re.IGNORECASE),
    ),
    (
        "arxiv_no",
        re.compile(r"\b(?P<val>arXiv:[ \t]*\d{4}\.\d{4,5})\b", re.IGNORECASE),
    ),
)

_SURROUND_PUNCT = " \t\r\n.,;:!?()[]{}'\"-_/"
_DATE_STR_RE = re.compile(
    r"^(?:\d{1,2}[.\-/]\d{1,2}[.\-/]\d{2,4}|\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2})$"
)


def extract_reference_numbers(text: str, page_num: int = 1) -> list[dict[str, Any]]:
    """Extract strict labeled reference numbers across EN/DE/RU/FR/ES, deduplicated on normalized_value."""
    raw_text = str(text or "")
    if not raw_text:
        return []
    pg = max(1, int(page_num or 1))
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for ref_type, pattern in _REF_PATTERNS:
        for match in pattern.finditer(raw_text):
            raw_val = match.group("val").strip(_SURROUND_PUNCT)
            if not raw_val:
                continue
            if _DATE_STR_RE.fullmatch(raw_val):
                continue
            if ref_type == "rfc_no":
                norm = re.sub(r"[\s\-]+", "", raw_val).upper()
            elif ref_type == "iso_no":
                norm = re.sub(r"(ISO(?:/IEC)?)[ \t\-]+", r"\1", raw_val, flags=re.IGNORECASE)
                norm = re.sub(r"\s+", "", norm).upper().strip(_SURROUND_PUNCT)
            elif ref_type == "arxiv_no":
                norm = re.sub(r"\s+", "", raw_val).upper().strip(_SURROUND_PUNCT)
            else:
                norm = re.sub(r"\s+", "", raw_val).upper().strip(_SURROUND_PUNCT)
            if not norm or _DATE_STR_RE.fullmatch(norm):
                continue
            if re.fullmatch(r"\d{4}", norm) and 1900 <= int(norm) <= 2100:
                continue
            alnum_count = sum(1 for ch in norm if ch.isalnum())
            digit_count = sum(1 for ch in norm if ch.isdigit())
            if alnum_count < 4 or digit_count < 2:
                continue
            if norm in seen:
                continue
            seen.add(norm)
            out.append(
                {
                    "ref_type": ref_type,
                    "value": raw_val,
                    "normalized_value": norm,
                    "page_num": pg,
                }
            )
    return out


def _resolve_imap_password(acct: dict[str, Any]) -> str:
    """Resolve IMAP secret strictly from OS keyring or env var (never plaintext config.toml)."""
    username = str(acct.get("username") or "").strip()
    keyring_service = str(acct.get("keyring_service") or "docvault-imap").strip()
    if username and keyring_service and os.environ.get("HARNESS_DISABLE_KEYRING") != "1":
        try:
            kr = importlib.import_module("keyring")
            val = kr.get_password(keyring_service, username)
            if val:
                return str(val)
        except Exception:
            pass
    env_name = str(acct.get("password_env") or "").strip()
    if env_name:
        env_val = os.environ.get(env_name, "")
        if env_val:
            return env_val
    return ""


def _record_intake_safe(
    db: Any,
    channel: str,
    status: str,
    file_ref: str,
    *,
    ext: str = "",
    doc_id: str = "",
    reason_code: str = "",
    details: dict[str, Any] | None = None,
) -> None:
    fn = getattr(db, "record_intake_event", None)
    if not callable(fn):
        return
    try:
        fn(
            channel,
            status,
            file_ref,
            ext=ext,
            doc_id=doc_id,
            reason_code=reason_code,
            details=details or {},
        )
    except TypeError:
        try:
            fn(channel, status, file_ref, ext, doc_id, reason_code, details or {})
        except Exception:
            pass
    except Exception:
        pass


def _extract_raw_rfc822(fetch_data: Any) -> bytes | None:
    if not isinstance(fetch_data, (list, tuple)):
        return None
    for part in fetch_data:
        if isinstance(part, (tuple, list)) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
            return bytes(part[1])
    return None


def sync_imap_accounts(
    cfg: Any,
    db: Any,
    parser: Any,
    embedder: Any,
    *,
    account_id: str = "",
    limit: int = 25,
    imap_factory: Any = None,
) -> dict[str, Any]:
    """Poll configured IMAP accounts using keyring/env secrets and ingest RFC822 messages as .eml."""
    import imaplib

    from .ingest import ingest_file

    logs_dir = getattr(cfg, "logs_dir", None)
    imap_enabled = bool(getattr(cfg, "imap_enabled", False))
    accounts = list(getattr(cfg, "imap_accounts", []) or [])
    req_acct = str(account_id or "").strip()

    if not req_acct and not imap_enabled:
        log_stage(logs_dir, "imap", "imap_sync", "skipped", details={"reason_code": "imap_disabled"})
        return {
            "ok": True,
            "enabled": False,
            "accounts": [],
            "fetched": 0,
            "ingested": 0,
            "duplicates": 0,
            "skipped": 0,
            "errors": 0,
        }

    max_msgs = max(1, min(500, int(limit or 25)))
    totals = {"fetched": 0, "ingested": 0, "duplicates": 0, "skipped": 0, "errors": 0}
    acct_results: list[dict[str, Any]] = []

    for idx, acct in enumerate(accounts):
        if not isinstance(acct, dict):
            continue
        cur_id = str(acct.get("id") or f"acct_{idx + 1}").strip()
        if req_acct and cur_id != req_acct:
            continue
        if not req_acct and not bool(acct.get("enabled", True)):
            continue

        acct_stats = {
            "account_id": cur_id,
            "status": "ok",
            "fetched": 0,
            "ingested": 0,
            "duplicates": 0,
            "skipped": 0,
            "errors": 0,
        }
        host = str(acct.get("host") or "").strip()
        use_ssl = bool(acct.get("use_ssl", True))
        try:
            port = int(acct.get("port") or (993 if use_ssl else 143))
        except Exception:
            port = 993 if use_ssl else 143
        username = str(acct.get("username") or "").strip()
        mailbox = str(acct.get("mailbox") or "INBOX").strip() or "INBOX"
        target_topic = str(acct.get("target_topic") or "").strip()
        sender_filter = str(acct.get("sender_filter") or "").strip().casefold()
        subject_filter = str(acct.get("subject_filter") or "").strip().casefold()
        mark_seen = bool(acct.get("mark_seen", False))
        search_criteria = str(acct.get("search_criteria") or "UNSEEN").strip() or "UNSEEN"

        if not host or not username:
            acct_stats["status"] = "skipped"
            acct_stats["reason_code"] = "incomplete_account"
            log_stage(logs_dir, "imap", "imap_sync", "skipped", details={"reason_code": "incomplete_account"})
            acct_results.append(acct_stats)
            continue

        secret = _resolve_imap_password(acct)
        if not secret:
            acct_stats["status"] = "skipped"
            acct_stats["reason_code"] = "missing_credential"
            log_stage(logs_dir, "imap", "imap_sync", "skipped", details={"reason_code": "missing_credential"})
            acct_results.append(acct_stats)
            continue

        allow_insecure_plain = bool(acct.get("allow_insecure_plain", False))
        try:
            max_msg_bytes = max(1, int(acct.get("max_message_mb", 50) or 50)) * 1024 * 1024
        except Exception:
            max_msg_bytes = 50 * 1024 * 1024

        conn = None
        try:
            if callable(imap_factory):
                conn = imap_factory(host, port, use_ssl)
            elif use_ssl:
                try:
                    conn = imaplib.IMAP4_SSL(host, port, timeout=15.0)
                except TypeError:
                    conn = imaplib.IMAP4_SSL(host, port)
            else:
                try:
                    conn = imaplib.IMAP4(host, port, timeout=15.0)
                except TypeError:
                    conn = imaplib.IMAP4(host, port)

            if not use_ssl and not allow_insecure_plain:
                starttls_fn = getattr(conn, "starttls", None)
                if not callable(starttls_fn):
                    raise RuntimeError("imap_starttls_required")
                try:
                    starttls_fn(ssl_context=ssl.create_default_context())
                except TypeError:
                    starttls_fn()

            conn.login(username, secret)
            sel_status, _ = conn.select(mailbox)
            if sel_status not in ("OK", b"OK"):
                raise RuntimeError("mailbox_select_failed")

            criteria_parts = search_criteria.split() or ["UNSEEN"]
            srch_status, data = conn.search(None, *criteria_parts)
            if srch_status not in ("OK", b"OK") or not data or not data[0]:
                acct_results.append(acct_stats)
                continue

            msg_ids = list(data[0].split())[-max_msgs:]
            with tempfile.TemporaryDirectory(prefix="docvault_imap_") as tmp_dir:
                for m_idx, mid in enumerate(msg_ids):
                    mid_str = mid.decode("ascii", "replace") if isinstance(mid, (bytes, bytearray)) else str(mid)
                    file_ref = opaque_file_ref(f"{cur_id}:{mid_str}.eml")
                    try:
                        # Pre-check RFC822.SIZE without altering \Seen flag
                        try:
                            sz_status, sz_data = conn.fetch(mid, "(RFC822.SIZE)")
                            if sz_status in ("OK", b"OK") and isinstance(sz_data, (list, tuple)):
                                meta_blob = b" ".join(
                                    (p[0] if isinstance(p, (tuple, list)) and p else p)
                                    for p in sz_data
                                    if isinstance(p, (bytes, bytearray))
                                    or (isinstance(p, (tuple, list)) and p and isinstance(p[0], (bytes, bytearray)))
                                )
                                sz_m = re.search(rb"RFC822\.SIZE\s+(\d+)", meta_blob, re.IGNORECASE)
                                if sz_m and int(sz_m.group(1)) > max_msg_bytes:
                                    acct_stats["skipped"] += 1
                                    _record_intake_safe(
                                        db, "imap", "skipped", file_ref, ext=".eml", reason_code="message_too_large"
                                    )
                                    continue
                        except Exception:
                            pass

                        # BODY.PEEK[] fetches message bytes WITHOUT setting \Seen flag on the mailbox
                        f_status, f_data = conn.fetch(mid, "(BODY.PEEK[])")
                        raw_bytes = _extract_raw_rfc822(f_data) if f_status in ("OK", b"OK") else None
                        if not raw_bytes:
                            acct_stats["errors"] += 1
                            _record_intake_safe(db, "imap", "error", file_ref, ext=".eml", reason_code="fetch_empty")
                            continue
                        if len(raw_bytes) > max_msg_bytes:
                            acct_stats["skipped"] += 1
                            _record_intake_safe(
                                db, "imap", "skipped", file_ref, ext=".eml", reason_code="message_too_large"
                            )
                            continue

                        acct_stats["fetched"] += 1
                        msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
                        if sender_filter:
                            hdr_from = str(msg.get("From", "")).casefold()
                            if sender_filter not in hdr_from:
                                acct_stats["skipped"] += 1
                                _record_intake_safe(
                                    db, "imap", "skipped", file_ref, ext=".eml", reason_code="sender_filter"
                                )
                                continue
                        if subject_filter:
                            hdr_subj = str(msg.get("Subject", "")).casefold()
                            if subject_filter not in hdr_subj:
                                acct_stats["skipped"] += 1
                                _record_intake_safe(
                                    db, "imap", "skipped", file_ref, ext=".eml", reason_code="subject_filter"
                                )
                                continue

                        eml_path = Path(tmp_dir) / f"msg_{m_idx}.eml"
                        eml_path.write_bytes(raw_bytes)
                        try:
                            res = ingest_file(
                                eml_path,
                                cfg,
                                db,
                                parser,
                                embedder,
                                move_from_inbox=False,
                                forced_topic=target_topic or None,
                                channel="imap",
                            )
                        except TypeError as exc:
                            if "channel" not in str(exc):
                                raise
                            res = ingest_file(
                                eml_path,
                                cfg,
                                db,
                                parser,
                                embedder,
                                move_from_inbox=False,
                                forced_topic=target_topic or None,
                            )

                        r_status = str((res or {}).get("status") or "").lower()
                        doc_id = str((res or {}).get("doc_id") or "")
                        if r_status == "ingested":
                            acct_stats["ingested"] += 1
                            _record_intake_safe(db, "imap", "ingested", file_ref, ext=".eml", doc_id=doc_id)
                            if mark_seen:
                                try:
                                    conn.store(mid, "+FLAGS", "\\Seen")
                                except Exception:
                                    pass
                        elif r_status == "duplicate":
                            acct_stats["duplicates"] += 1
                            _record_intake_safe(
                                db, "imap", "duplicate", file_ref, ext=".eml", doc_id=doc_id, reason_code="duplicate"
                            )
                        elif r_status in {"skipped", "blocked"}:
                            acct_stats["skipped"] += 1
                            _record_intake_safe(
                                db,
                                "imap",
                                "skipped",
                                file_ref,
                                ext=".eml",
                                reason_code=str((res or {}).get("reason") or r_status)[:40],
                            )
                        else:
                            acct_stats["errors"] += 1
                            _record_intake_safe(
                                db,
                                "imap",
                                "error",
                                file_ref,
                                ext=".eml",
                                reason_code=r_status or "ingest_error",
                            )
                    except Exception:
                        acct_stats["errors"] += 1
                        _record_intake_safe(db, "imap", "error", file_ref, ext=".eml", reason_code="message_error")
        except Exception:
            acct_stats["status"] = "error"
            acct_stats["errors"] += 1
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
                try:
                    conn.logout()
                except Exception:
                    pass

        for k in totals:
            totals[k] += int(acct_stats[k])
        acct_results.append(acct_stats)

    stage_status = "error" if totals["errors"] and not (totals["ingested"] or totals["duplicates"]) else "ok"
    if not acct_results:
        stage_status = "skipped"
    elif all(a.get("status") == "skipped" for a in acct_results):
        stage_status = "skipped"
    log_stage(
        logs_dir,
        "imap",
        "imap_sync",
        stage_status,
        details={
            "fetched": totals["fetched"],
            "ingested": totals["ingested"],
            "duplicates": totals["duplicates"],
            "skipped": totals["skipped"],
            "errors": totals["errors"],
        },
    )
    return {
        "ok": True,
        "enabled": imap_enabled,
        "accounts": acct_results,
        **totals,
    }


# ---------------------------------------------------------------------------
# Pure-Python ISO/IEC 18004 QR Code Version 1-6 ECC-L Encoder (SVG output)
# ---------------------------------------------------------------------------

_QR_VERSION_SPECS: dict[int, tuple[int, int, int, tuple[int, ...]]] = {
    # version: (total_data_cw, ec_cw_per_block, num_blocks, alignment_centers)
    1: (19, 7, 1, ()),
    2: (34, 10, 1, (6, 18)),
    3: (55, 15, 1, (6, 22)),
    4: (80, 20, 1, (6, 26)),
    5: (108, 26, 1, (6, 30)),
    6: (136, 18, 2, (6, 34)),
}


def _init_gf256() -> tuple[list[int], list[int]]:
    exp = [0] * 512
    log = [0] * 256
    val = 1
    for i in range(255):
        exp[i] = val
        log[val] = i
        val <<= 1
        if val & 0x100:
            val ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, log


_GF_EXP, _GF_LOG = _init_gf256()


def _gf_mul(a: int, b: int) -> int:
    return 0 if (a == 0 or b == 0) else _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(ec_len: int) -> list[int]:
    poly = [1]
    for i in range(ec_len):
        factor = [1, _GF_EXP[i]]
        nxt = [0] * (len(poly) + 1)
        for j, a in enumerate(poly):
            nxt[j] ^= _gf_mul(a, factor[0])
            nxt[j + 1] ^= _gf_mul(a, factor[1])
        poly = nxt
    return poly


def _rs_encode(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    buf = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = buf[i]
        if coef != 0:
            for j in range(1, len(gen)):
                buf[i + j] ^= _gf_mul(gen[j], coef)
    return buf[len(data) :]


def _qr_encode_codewords(payload: bytes, version: int) -> list[int]:
    data_cw, ec_len, num_blocks, _ = _QR_VERSION_SPECS[version]
    bits: list[int] = []

    def _push(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    _push(0b0100, 4)  # Byte mode indicator
    _push(len(payload), 8)  # Character count (8 bits for V1-V9 Byte mode)
    for b in payload:
        _push(b, 8)
    max_bits = data_cw * 8
    term_len = min(4, max_bits - len(bits))
    _push(0, term_len)
    if len(bits) % 8:
        _push(0, 8 - (len(bits) % 8))

    codewords = [
        sum(bits[i + j] << (7 - j) for j in range(8)) for i in range(0, len(bits), 8)
    ]
    pad_idx = 0
    while len(codewords) < data_cw:
        codewords.append(0xEC if pad_idx % 2 == 0 else 0x11)
        pad_idx += 1

    blk_size = data_cw // num_blocks
    data_blocks = [codewords[i * blk_size : (i + 1) * blk_size] for i in range(num_blocks)]
    ec_blocks = [_rs_encode(blk, ec_len) for blk in data_blocks]

    interleaved: list[int] = []
    for i in range(blk_size):
        for blk in data_blocks:
            interleaved.append(blk[i])
    for i in range(ec_len):
        for blk in ec_blocks:
            interleaved.append(blk[i])
    return interleaved


def _qr_format_bits(mask_id: int) -> int:
    data = (0b01 << 3) | (mask_id & 7)  # ECC-L indicator = 01
    rem = data << 10
    for i in range(14, 9, -1):
        if (rem >> i) & 1:
            rem ^= 0x537 << (i - 10)
    return ((data << 10) | rem) ^ 0x5412


def _qr_mask_bit(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _qr_place_format(mat: list[list[bool]], size: int, mask_id: int) -> None:
    fmt = _qr_format_bits(mask_id)
    for i in range(6):
        mat[8][i] = bool((fmt >> (14 - i)) & 1)
    mat[8][7] = bool((fmt >> 8) & 1)
    mat[8][8] = bool((fmt >> 7) & 1)
    mat[7][8] = bool((fmt >> 6) & 1)
    for i in range(6):
        mat[5 - i][8] = bool((fmt >> (5 - i)) & 1)
    for i in range(7):
        mat[size - 1 - i][8] = bool((fmt >> (14 - i)) & 1)
    for i in range(8):
        mat[8][size - 8 + i] = bool((fmt >> (7 - i)) & 1)


def _qr_penalty(mat: list[list[bool]], size: int) -> int:
    penalty = 0
    # Rule 1: runs of 5+ identical modules
    for line_iter in (
        (mat[r] for r in range(size)),
        ([mat[r][c] for r in range(size)] for c in range(size)),
    ):
        for line in line_iter:
            run = 1
            for i in range(1, size):
                if line[i] == line[i - 1]:
                    run += 1
                    if run == 5:
                        penalty += 3
                    elif run > 5:
                        penalty += 1
                else:
                    run = 1
    # Rule 2: 2x2 solid blocks
    for r in range(size - 1):
        for c in range(size - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                penalty += 3
    # Rule 3: finder-like 1:1:3:1:1 patterns
    p1 = (True, False, True, True, True, False, True, False, False, False, False)
    p2 = (False, False, False, False, True, False, True, True, True, False, True)
    for line_iter in (
        (tuple(mat[r]) for r in range(size)),
        (tuple(mat[r][c] for r in range(size)) for c in range(size)),
    ):
        for line in line_iter:
            for i in range(size - 10):
                seg = line[i : i + 11]
                if seg == p1 or seg == p2:
                    penalty += 40
    # Rule 4: dark module balance
    dark = sum(1 for r in range(size) for c in range(size) if mat[r][c])
    pct = (dark * 100) / (size * size)
    penalty += int(abs(pct - 50) // 5) * 10
    return penalty


def _build_qr_matrix(payload: bytes) -> list[list[bool]]:
    version = 0
    for ver, (data_cw, _, _, _) in _QR_VERSION_SPECS.items():
        if len(payload) <= data_cw - 2:
            version = ver
            break
    if version == 0:
        raise ValueError(f"QR payload exceeds Version 6 ECC-L capacity ({len(payload)} > 134 bytes)")

    size = 17 + 4 * version
    base = [[False] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, val: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            base[r][c] = val
            is_func[r][c] = True

    def _draw_finder(tr: int, tc: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = tr + dr, tc + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    dark = in_outer and (
                        dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                    _set_func(r, c, dark)

    _draw_finder(0, 0)
    _draw_finder(0, size - 7)
    _draw_finder(size - 7, 0)

    centers = _QR_VERSION_SPECS[version][3]
    for ar in centers:
        for ac in centers:
            if (ar < 9 and ac < 9) or (ar < 9 and ac > size - 10) or (ar > size - 10 and ac < 9):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    _set_func(ar + dr, ac + dc, max(abs(dr), abs(dc)) != 1)

    for i in range(8, size - 8):
        _set_func(6, i, i % 2 == 0)
        _set_func(i, 6, i % 2 == 0)

    # Reserve format info modules and dark module
    for i in range(9):
        if i != 6:
            _set_func(8, i, False)
            _set_func(i, 8, False)
    for i in range(8):
        _set_func(8, size - 1 - i, False)
    for i in range(7):
        _set_func(size - 1 - i, 8, False)
    _set_func(size - 8, 8, True)

    codewords = _qr_encode_codewords(payload, version)
    bit_stream = [(cw >> shift) & 1 for cw in codewords for shift in range(7, -1, -1)]
    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for c in (col, col - 1):
                if not is_func[r][c]:
                    base[r][c] = bool(bit_stream[bit_idx]) if bit_idx < len(bit_stream) else False
                    bit_idx += 1
        upward = not upward
        col -= 2

    best_mat: list[list[bool]] | None = None
    best_pen = 10**9
    for mask_id in range(8):
        cand = [
            [
                (not base[r][c]) if (not is_func[r][c] and _qr_mask_bit(mask_id, r, c)) else base[r][c]
                for c in range(size)
            ]
            for r in range(size)
        ]
        _qr_place_format(cand, size, mask_id)
        pen = _qr_penalty(cand, size)
        if pen < best_pen:
            best_pen = pen
            best_mat = cand
    return best_mat if best_mat is not None else base


def generate_qr_svg(data: str, *, box_size: int = 6, border: int = 2) -> str:
    """Encode UTF-8 data into a scannable ISO/IEC 18004 QR Code (V1-V6 ECC-L) inline SVG."""
    payload = str(data or "").encode("utf-8")
    matrix = _build_qr_matrix(payload)
    n = len(matrix)
    scale = max(1, int(box_size))
    pad = max(0, int(border))
    dim = (n + 2 * pad) * scale
    cmds: list[str] = []
    for r, row in enumerate(matrix):
        y = (r + pad) * scale
        for c, dark in enumerate(row):
            if dark:
                x = (c + pad) * scale
                cmds.append(f"M{x},{y}h{scale}v{scale}h-{scale}z")
    path_d = xml_escape("".join(cmds))
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="{dim}" height="{dim}" role="img" aria-label="QR Code" shape-rendering="crispEdges">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f'<path d="{path_d}" fill="#000000"/></svg>'
    )


def _detect_lan_ipv4() -> str:
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.5)
        sock.connect(("192.0.2.1", 80))
        ip = str(sock.getsockname()[0] or "").strip()
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
    return "127.0.0.1"


_MOBILE_MAX_UPLOAD_BYTES = 200 * 1024 * 1024
_MOBILE_PATH_RE = re.compile(r"^/mobile-upload/([^/?#]+)$")


def _parse_multipart_file_uploads(content_type: str, body: bytes) -> list[tuple[str, bytes]]:
    if "multipart/form-data" not in (content_type or "").lower():
        return []
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", errors="ignore")
    msg = email.message_from_bytes(header + body, policy=email.policy.HTTP)
    if not msg.is_multipart():
        return []
    primary: list[tuple[str, bytes]] = []
    fallback: list[tuple[str, bytes]] = []
    for part in msg.iter_parts():
        disp_name = str(part.get_param("name", header="content-disposition") or "").strip().lower()
        fname = part.get_filename()
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        if disp_name == "file" or fname:
            safe_name = os.path.basename(str(fname or "scan.jpg").replace("\\", "/")).strip() or "scan.jpg"
            if disp_name == "file":
                primary.append((safe_name, bytes(payload)))
            else:
                fallback.append((safe_name, bytes(payload)))
    return primary if primary else fallback


def _parse_multipart_file_upload(content_type: str, body: bytes) -> tuple[str, bytes] | None:
    uploads = _parse_multipart_file_uploads(content_type, body)
    return uploads[0] if uploads else None


class _IsolatedMobileHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 16


def _render_mobile_upload_html(token: str, sess: dict[str, Any], *, notice: str = "") -> bytes:
    from .parser import SUPPORTED_EXTENSIONS

    remaining = max(0, int(sess.get("max_files", 0)) - int(sess.get("used_count", 0)))
    topic_label = html.escape(str(sess.get("target_topic") or "Auto"))
    accept_attr = html.escape(",".join(sorted(SUPPORTED_EXTENSIONS)))
    safe_tok = html.escape(token)
    notice_html = (
        f"<div style='background:#ecfdf5;border:1px solid #10b981;color:#065f46;border-radius:8px;padding:10px 12px;margin:12px 0;font-weight:600'>"
        f"{html.escape(notice)}</div>"
        if notice
        else ""
    )
    form_html = (
        f"<form method='post' action='/mobile-upload/{safe_tok}' enctype='multipart/form-data'>"
        f"<input type='file' name='file' accept='{accept_attr}' multiple required>"
        f"<button type='submit'>{'Upload more files' if notice else 'Upload to DocVault'}</button></form>"
        if remaining > 0
        else "<p>Upload slot limit reached for this QR session.</p>"
    )
    body = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>DocVault Mobile Upload</title>"
        "<style>body{font-family:system-ui,-apple-system,sans-serif;max-width:480px;margin:24px auto;padding:16px;"
        "background:#f8fafc;color:#0f172a}.card{background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:20px}"
        "button{background:#0f766e;color:#fff;border:0;border-radius:8px;padding:12px 18px;font-size:16px;width:100%;margin-top:12px}"
        "input[type=file]{width:100%;margin-top:8px}</style></head><body><div class='card'>"
        f"<h1>DocVault Upload</h1>{notice_html}"
        f"<p>Folder: <strong>{topic_label}</strong><br>Remaining slots: {remaining}</p>"
        f"{form_html}</div></body></html>"
    )
    return body.encode("utf-8")


class MobileUploadManager:
    """Thread-safe ephemeral LAN upload session manager with isolated single-route HTTP server & QR SVG."""

    def __init__(
        self,
        logs_dir: Path | None = None,
        upload_callback: Callable[[str, str, bytes, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._session: dict[str, Any] | None = None
        self._logs_dir = logs_dir
        self._upload_callback = upload_callback
        self._lan_server: _IsolatedMobileHTTPServer | None = None
        self._lan_thread: threading.Thread | None = None
        self._expiry_timer: threading.Timer | None = None
        weak_self = weakref.ref(self)

        def _atexit_cleanup() -> None:
            inst = weak_self()
            if inst is not None:
                inst.shutdown()

        atexit.register(_atexit_cleanup)

    def set_upload_callback(
        self,
        callback: Callable[[str, str, bytes, dict[str, Any]], dict[str, Any]] | None,
    ) -> None:
        with self._lock:
            self._upload_callback = callback

    def _is_expired(self, session: dict[str, Any], now: datetime) -> bool:
        return now >= session["_expires_dt"]

    def _public_copy(self, session: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in session.items() if not k.startswith("_")}

    def _detach_lan_server_locked(self) -> tuple[_IsolatedMobileHTTPServer | None, threading.Timer | None]:
        srv = self._lan_server
        timer = self._expiry_timer
        self._lan_server = None
        self._lan_thread = None
        self._expiry_timer = None
        return srv, timer

    @staticmethod
    def _close_server_async_safe(srv: _IsolatedMobileHTTPServer | None, timer: threading.Timer | None) -> None:
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass

    def _start_isolated_lan_server(self) -> tuple[_IsolatedMobileHTTPServer, threading.Thread, int]:
        manager = self

        class _MobileOnlyHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _write_response(self, status: int, content_type: str, payload: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'",
                )
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)

            def _write_json(self, status: int, data: dict[str, Any]) -> None:
                self._write_response(
                    status,
                    "application/json; charset=utf-8",
                    json.dumps(data, ensure_ascii=False).encode("utf-8"),
                )

            def _extract_token(self) -> str | None:
                path_only = urlsplit(self.path).path
                m = _MOBILE_PATH_RE.match(path_only)
                return m.group(1) if m else None

            def do_GET(self) -> None:  # noqa: N802
                tok = self._extract_token()
                if tok is None:
                    self._write_json(404, {"detail": "Not found"})
                    return
                sess = manager.validate_token(tok)
                if sess is None:
                    self._write_json(403, {"detail": "Invalid or expired mobile upload session"})
                    return
                self._write_response(200, "text/html; charset=utf-8", _render_mobile_upload_html(tok, sess))

            def do_POST(self) -> None:  # noqa: N802
                from .crypto_vault import VaultKeyError
                from .parser import SUPPORTED_EXTENSIONS

                tok = self._extract_token()
                if tok is None:
                    self._write_json(404, {"detail": "Not found"})
                    return
                sess = manager.validate_token(tok)
                if sess is None:
                    self._write_json(403, {"detail": "Invalid or expired mobile upload session"})
                    return

                raw_cl = self.headers.get("Content-Length", "")
                try:
                    content_length = int(raw_cl)
                except (TypeError, ValueError):
                    self._write_json(400, {"detail": "Missing or invalid Content-Length"})
                    return
                if content_length <= 0:
                    self._write_json(400, {"detail": "Empty upload body"})
                    return
                if content_length > _MOBILE_MAX_UPLOAD_BYTES:
                    self._write_json(413, {"detail": "Uploaded file exceeds 200 MB limit"})
                    return

                try:
                    self.connection.settimeout(30.0)
                    chunks: list[bytes] = []
                    remaining = content_length
                    while remaining > 0:
                        chunk = self.rfile.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        remaining -= len(chunk)
                    body = b"".join(chunks)
                except Exception:
                    self._write_json(400, {"detail": "Failed reading upload body"})
                    return

                uploads = _parse_multipart_file_uploads(self.headers.get("Content-Type", ""), body)
                if not uploads:
                    self._write_json(400, {"detail": "Expected multipart/form-data file upload"})
                    return
                for safe_name, file_bytes in uploads:
                    if len(file_bytes) > _MOBILE_MAX_UPLOAD_BYTES:
                        self._write_json(413, {"detail": "Uploaded file exceeds 200 MB limit"})
                        return
                    ext = Path(safe_name).suffix.lower()
                    if ext not in SUPPORTED_EXTENSIONS:
                        self._write_json(400, {"detail": f"Unsupported extension: {ext}"})
                        return

                with manager._lock:
                    cb = manager._upload_callback
                if cb is None:
                    self._write_json(503, {"detail": "Mobile upload ingestion callback is not configured"})
                    return

                results: list[dict[str, Any]] = []
                for safe_name, file_bytes in uploads:
                    if not manager.consume_upload_slot(tok):
                        if not results:
                            self._write_json(429, {"detail": "Mobile upload session limit reached"})
                            return
                        break
                    try:
                        results.append(cb(tok, safe_name, file_bytes, sess))
                    except VaultKeyError:
                        self._write_json(423, {"detail": "Vault is locked"})
                        return
                    except Exception as exc:
                        self._write_json(500, {"detail": f"Upload failed: {type(exc).__name__}"})
                        return

                last_res = results[-1]
                payload_out = (
                    {**last_res, "uploaded_count": len(results)}
                    if len(results) == 1
                    else {**last_res, "uploaded_count": len(results), "results": results}
                )
                accept = str(self.headers.get("Accept") or "").lower()
                if "application/json" in accept or "text/html" not in accept:
                    self._write_json(200, payload_out)
                    return
                updated = manager.validate_token(tok) or sess
                notice_msg = (
                    f"Uploaded {len(results)} file(s) to DocVault."
                    if len(results) > 1
                    else f"Uploaded: {last_res.get('status', 'ok')}"
                )
                self._write_response(
                    200,
                    "text/html; charset=utf-8",
                    _render_mobile_upload_html(tok, updated, notice=notice_msg),
                )

            def do_PUT(self) -> None:  # noqa: N802
                self._write_json(404, {"detail": "Not found"})

            def do_PATCH(self) -> None:  # noqa: N802
                self._write_json(404, {"detail": "Not found"})

            def do_DELETE(self) -> None:  # noqa: N802
                self._write_json(404, {"detail": "Not found"})

            def do_HEAD(self) -> None:  # noqa: N802
                self._write_json(404, {"detail": "Not found"})

        srv = _IsolatedMobileHTTPServer(("0.0.0.0", 0), _MobileOnlyHandler)
        lan_port = int(srv.server_address[1])
        thr = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.25}, name="dv-mobile-lan", daemon=True)
        thr.start()
        return srv, thr, lan_port

    def create_session(
        self,
        target_topic: str = "",
        ttl_sec: int = 600,
        max_files: int = 20,
        port: int = 8765,
        *,
        start_lan_server: bool = True,
    ) -> dict[str, Any]:
        eff_ttl = max(30, min(86400, int(ttl_sec or 600)))
        eff_max = max(1, min(200, int(max_files or 20)))
        eff_port = max(1, min(65535, int(port or 8765)))
        token = secrets.token_urlsafe(24)
        lan_ip = _detect_lan_ipv4()

        with self._lock:
            old_srv, old_timer = self._detach_lan_server_locked()
        self._close_server_async_safe(old_srv, old_timer)

        new_srv: _IsolatedMobileHTTPServer | None = None
        new_thr: threading.Thread | None = None
        lan_port = eff_port
        if start_lan_server:
            try:
                new_srv, new_thr, lan_port = self._start_isolated_lan_server()
            except OSError:
                new_srv = None
                new_thr = None
                lan_port = eff_port

        url = f"http://{lan_ip}:{lan_port}/mobile-upload/{token}"
        now = datetime.now(timezone.utc)
        expires_dt = now + timedelta(seconds=eff_ttl)
        qr_svg = generate_qr_svg(url)
        session = {
            "token": token,
            "url": url,
            "lan_ip": lan_ip,
            "lan_port": lan_port,
            "isolated_lan_server": new_srv is not None,
            "expires_at": expires_dt.isoformat(timespec="seconds"),
            "ttl_sec": eff_ttl,
            "target_topic": str(target_topic or "").strip(),
            "max_files": eff_max,
            "used_count": 0,
            "qr_svg": qr_svg,
            "_expires_dt": expires_dt,
        }
        timer: threading.Timer | None = None
        if new_srv is not None:
            def _on_expire(exp_tok: str = token) -> None:
                self.revoke_session(token=exp_tok)

            timer = threading.Timer(eff_ttl + 1.0, _on_expire)
            timer.daemon = True
            timer.start()

        with self._lock:
            self._session = session
            self._lan_server = new_srv
            self._lan_thread = new_thr
            self._expiry_timer = timer
            out = self._public_copy(session)
        log_stage(
            self._logs_dir,
            "mobile_upload",
            "session_create",
            "ok",
            details={"ttl_sec": eff_ttl, "max_files": eff_max, "isolated": new_srv is not None},
        )
        return out

    def validate_token(self, token: str) -> dict[str, Any] | None:
        raw_tok = str(token or "").strip()
        if not raw_tok:
            return None
        now = datetime.now(timezone.utc)
        old_srv: _IsolatedMobileHTTPServer | None = None
        old_timer: threading.Timer | None = None
        with self._lock:
            sess = self._session
            if sess is None:
                return None
            if self._is_expired(sess, now):
                self._session = None
                old_srv, old_timer = self._detach_lan_server_locked()
                result = None
            elif not hmac.compare_digest(sess["token"], raw_tok):
                return None
            else:
                return self._public_copy(sess)
        if old_srv is not None or old_timer is not None:
            threading.Thread(
                target=self._close_server_async_safe,
                args=(old_srv, old_timer),
                daemon=True,
            ).start()
        return result

    def consume_upload_slot(self, token: str) -> bool:
        raw_tok = str(token or "").strip()
        if not raw_tok:
            return False
        now = datetime.now(timezone.utc)
        old_srv: _IsolatedMobileHTTPServer | None = None
        old_timer: threading.Timer | None = None
        with self._lock:
            sess = self._session
            if sess is None:
                return False
            if self._is_expired(sess, now):
                self._session = None
                old_srv, old_timer = self._detach_lan_server_locked()
                ok = False
            elif not hmac.compare_digest(sess["token"], raw_tok):
                return False
            elif int(sess["used_count"]) >= int(sess["max_files"]):
                return False
            else:
                sess["used_count"] = int(sess["used_count"]) + 1
                return True
        if old_srv is not None or old_timer is not None:
            threading.Thread(
                target=self._close_server_async_safe,
                args=(old_srv, old_timer),
                daemon=True,
            ).start()
        return ok

    def revoke_session(self, token: str = "") -> bool:
        raw_tok = str(token or "").strip()
        old_srv: _IsolatedMobileHTTPServer | None = None
        old_timer: threading.Timer | None = None
        with self._lock:
            sess = self._session
            if sess is None:
                return False
            if raw_tok and not hmac.compare_digest(sess["token"], raw_tok):
                return False
            self._session = None
            old_srv, old_timer = self._detach_lan_server_locked()
        self._close_server_async_safe(old_srv, old_timer)
        log_stage(self._logs_dir, "mobile_upload", "session_revoke", "ok")
        return True

    def shutdown(self) -> None:
        with self._lock:
            self._session = None
            old_srv, old_timer = self._detach_lan_server_locked()
        self._close_server_async_safe(old_srv, old_timer)

    def get_active_session(self) -> dict[str, Any] | None:
        now = datetime.now(timezone.utc)
        old_srv: _IsolatedMobileHTTPServer | None = None
        old_timer: threading.Timer | None = None
        with self._lock:
            sess = self._session
            if sess is None:
                return None
            if self._is_expired(sess, now):
                self._session = None
                old_srv, old_timer = self._detach_lan_server_locked()
                result = None
            else:
                return self._public_copy(sess)
        if old_srv is not None or old_timer is not None:
            threading.Thread(
                target=self._close_server_async_safe,
                args=(old_srv, old_timer),
                daemon=True,
            ).start()
        return result
