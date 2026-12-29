"""Archive intelligence: deterministic dossier compilation and multi-check consistency linting."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Any

from .evidence import build_compact_evidence
from .logging_utils import log_stage
from .parser import extract_currency_code
from .security_guard import scan_prompt_injection

ALL_LINT_CHECKS: tuple[str, ...] = (
    "contradicting_amounts",
    "expired_active_contracts",
    "overdue_invoices",
    "orphan_documents",
    "stale_memories",
    "stale_dossiers",
    "prompt_injection_flagged",
)

_EXPIRY_TAG_TYPES = frozenset({"expiry_date", "end_date", "valid_until", "renewal_date", "contract_end"})
_DUE_TAG_TYPES = frozenset({"due_date", "payment_due", "zahlungsziel"})
_PAID_MARKERS = ("paid", "bezahlt", "оплачен", "оплачено", "payé", "paye", "pagado", "settled")
_CONTRACT_MARKERS = ("contract", "agreement", "lease", "vertrag", "договор", "контракт", "аренд", "contrat", "contrato")
_INVOICE_MARKERS = ("invoice", "receipt", "rechnung", "счет", "счёт", "facture", "factura", "bill")
_ISO_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_DMY_DATE_RE = re.compile(r"\b(\d{1,2})[./\-](\d{1,2})[./\-](\d{4})\b")
_NUM_RE = re.compile(r"-?\d[\d.,\s\u00a0]*")
_LABELED_EXPIRY_RE = re.compile(
    r"(?i)(?<!\w)(?:действует\s+до|срок\s+действия\s+до|valid\s+until|expires\s+on|expiry\s+date|expiration\s+date|gültig\s+bis|vertragsende|laufzeit\s+bis)\s*[:\-]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}[./\-]\d{1,2}[./\-]\d{4})"
)
_LABELED_DUE_RE = re.compile(
    r"(?i)(?<!\w)(?:срок\s+оплаты|оплатить\s+до|due\s+date|payment\s+due|payable\s+by|zahlbar\s+bis|fällig\s+am|zahlungsziel|échéance|vencimiento)\s*[:\-]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}[./\-]\d{1,2}[./\-]\d{4})"
)


def _compute_source_hash(docs: list[dict[str, Any]]) -> str:
    tokens = sorted(f"{d.get('doc_id', '')}:{d.get('updated_at', '')}" for d in docs if d.get("doc_id"))
    return hashlib.sha256("|".join(tokens).encode("utf-8")).hexdigest()


def _parse_iso_date(raw: str) -> str:
    s = str(raw or "").strip()
    m_iso = _ISO_DATE_RE.search(s)
    if m_iso:
        y, mo, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return ""
    m_dmy = _DMY_DATE_RE.search(s)
    if m_dmy:
        d, mo, y = int(m_dmy.group(1)), int(m_dmy.group(2)), int(m_dmy.group(3))
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return ""
    return ""


def _parse_amount(raw: str) -> float | None:
    s = str(raw or "").replace("\u00a0", " ").strip()
    m = _NUM_RE.search(s)
    if not m:
        return None
    token = m.group(0).replace(" ", "")
    if not token:
        return None
    if "," in token and "." in token:
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(",", ".")
        else:
            token = token.replace(",", "")
    elif "," in token:
        parts = token.split(",")
        if len(parts) == 2 and len(parts[1]) <= 2:
            token = f"{parts[0]}.{parts[1]}"
        else:
            token = token.replace(",", "")
    elif token.count(".") > 1:
        token = token.replace(".", "")
    elif "." in token:
        parts = token.split(".")
        if len(parts) == 2 and len(parts[1]) == 3 and len(parts[0]) <= 3:
            # Ambiguous thousands separator like "1.250" -> keep numeric parse consistent
            token = "".join(parts)
    try:
        return round(float(token), 2)
    except ValueError:
        return None


def _get_dossier_safe(db: Any, entity_key: str) -> dict[str, Any] | None:
    fn = getattr(db, "get_dossier", None)
    if callable(fn):
        try:
            res = fn(entity_key)
            return dict(res) if isinstance(res, dict) else None
        except Exception:
            pass
    try:
        with db._connect() as conn:
            row = conn.execute(
                """
                SELECT id, title, topic, content, doc_id, kind, entity_key, source_doc_ids_json, source_hash, updated_at
                FROM notebooks
                WHERE kind = 'dossier' AND u_lower(entity_key) = u_lower(?)
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (entity_key,),
            ).fetchone()
            return dict(row) if row else None
    except Exception:
        return None


def _fetch_docs_for_dossier(db: Any, entity_key: str, doc_ids: list[str] | None) -> list[dict[str, Any]]:
    wanted = [str(x).strip() for x in (doc_ids or []) if str(x).strip()]
    with db._connect() as conn:
        if wanted:
            placeholders = ",".join("?" for _ in wanted)
            rows = conn.execute(
                f"""
                SELECT doc_id, filename, original_filename, topic, doc_type, doc_date, sender, recipient,
                       subject, summary, superseded_by, is_active, analysis_status, extraction_profile,
                       prompt_injection_risk, archive_path, updated_at
                FROM documents
                WHERE doc_id IN ({placeholders})
                  AND COALESCE(deleted_at, '') = ''
                  AND COALESCE(is_active, 1) = 1
                """,
                tuple(wanted),
            ).fetchall()
            return [dict(r) for r in rows]

        ek = str(entity_key or "").strip()
        if not ek:
            return []
        like = f"%{ek.casefold()}%"
        rows = conn.execute(
            """
            SELECT DISTINCT d.doc_id, d.filename, d.original_filename, d.topic, d.doc_type, d.doc_date,
                   d.sender, d.recipient, d.subject, d.summary, d.superseded_by, d.is_active,
                   d.analysis_status, d.extraction_profile, d.prompt_injection_risk, d.archive_path, d.updated_at
            FROM documents d
            WHERE COALESCE(d.deleted_at, '') = ''
              AND COALESCE(d.is_active, 1) = 1
              AND (
                    u_lower(COALESCE(d.sender, '')) LIKE ?
                 OR u_lower(COALESCE(d.recipient, '')) LIKE ?
                 OR u_lower(COALESCE(d.subject, '')) LIKE ?
                 OR EXISTS (
                        SELECT 1 FROM document_tags t
                        WHERE t.doc_id = d.doc_id
                          AND COALESCE(t.status, 'auto') != 'rejected'
                          AND (u_lower(COALESCE(t.normalized_value, '')) LIKE ? OR u_lower(COALESCE(t.value, '')) LIKE ?)
                    )
                 OR EXISTS (
                        SELECT 1 FROM entities e
                        WHERE e.doc_id = d.doc_id
                          AND (u_lower(COALESCE(e.normalized_value, '')) LIKE ? OR u_lower(COALESCE(e.value, '')) LIKE ?)
                    )
              )
            """,
            (like, like, like, like, like, like, like),
        ).fetchall()
        return [dict(r) for r in rows]


def _fetch_tags_map(db: Any, doc_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    if not doc_ids:
        return {}
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    placeholders = ",".join("?" for _ in doc_ids)
    with db._connect() as conn:
        rows = conn.execute(
            f"""
            SELECT doc_id, page_num, tag_type, value, normalized_value, status
            FROM document_tags
            WHERE doc_id IN ({placeholders})
              AND COALESCE(status, 'auto') != 'rejected'
            ORDER BY doc_id, tag_type, page_num
            """,
            tuple(doc_ids),
        ).fetchall()
        for r in rows:
            out[str(r["doc_id"])].append(dict(r))
    return out


def compile_dossier_context(
    db: Any,
    cfg: Any,
    *,
    entity_key: str,
    doc_ids: list[str] | None = None,
    title: str = "",
) -> dict[str, Any]:
    """Compile a deterministic Markdown dossier skeleton and staleness hash for an entity or doc set."""
    ek = str(entity_key or "").strip()
    docs = _fetch_docs_for_dossier(db, ek, doc_ids)
    docs.sort(key=lambda d: (str(d.get("doc_date") or "9999-99-99"), str(d.get("doc_id") or "")))
    source_doc_ids = [str(d["doc_id"]) for d in docs]
    source_hash = _compute_source_hash(docs)
    existing = _get_dossier_safe(db, ek) if ek else None
    is_stale = bool(existing) and str(existing.get("source_hash") or "") != source_hash
    tags_map = _fetch_tags_map(db, source_doc_ids)

    eff_title = str(title or "").strip() or (f"Dossier: {ek}" if ek else "Dossier")
    timeline: list[dict[str, Any]] = []
    evidence_refs: list[dict[str, Any]] = []
    totals_lines: list[str] = []
    conflict_lines: list[str] = []
    money_by_ref: dict[tuple[str, str], dict[str, float]] = defaultdict(dict)

    for d in docs:
        did = str(d["doc_id"])
        label = str(d.get("subject") or d.get("original_filename") or d.get("filename") or did).strip()
        d_date = str(d.get("doc_date") or "undated").strip() or "undated"
        ev = build_compact_evidence(doc_id=did, page_num=1, quote=str(d.get("summary") or label))
        evidence_refs.append(ev)
        timeline.append(
            {
                "doc_id": did,
                "doc_date": d_date if d_date != "undated" else "",
                "title": label,
                "topic": str(d.get("topic") or ""),
                "doc_type": str(d.get("doc_type") or ""),
                "ev": ev,
            }
        )
        d_tags = tags_map.get(did, [])
        doc_refs = [
            str(t.get("normalized_value") or t.get("value") or "").strip()
            for t in d_tags
            if str(t.get("tag_type") or "") in {"doc_number", "invoice_no", "contract_no", "case_number", "ref_number"}
            and len(str(t.get("normalized_value") or t.get("value") or "").strip()) >= 4
        ]
        doc_money = [
            t for t in d_tags if str(t.get("tag_type") or "") == "money" and str(t.get("value") or "").strip()
        ]
        doc_max_by_curr: dict[str, float] = {}
        for mt in doc_money:
            val_s = str(mt.get("value") or "").strip()
            amt = _parse_amount(str(mt.get("normalized_value") or val_s))
            if amt is not None:
                curr = extract_currency_code(val_s)
                if curr not in doc_max_by_curr or amt > doc_max_by_curr[curr]:
                    doc_max_by_curr[curr] = amt
        for mt in doc_money[:3]:
            val_s = str(mt.get("value") or "").strip()
            totals_lines.append(f"- Money `{val_s}` — `{label}` ([ev]({ev['u']}))")
        for rf in sorted(set(doc_refs)):
            for curr, max_amt in doc_max_by_curr.items():
                money_by_ref[(rf, curr)][did] = max_amt
        for rf in sorted(set(doc_refs))[:3]:
            totals_lines.append(f"- Ref `{rf}` — `{label}` ([ev]({ev['u']}))")
        if str(d.get("prompt_injection_risk") or "").lower() in {"medium", "high"}:
            conflict_lines.append(
                f"- Prompt-injection risk `{d['prompt_injection_risk']}` flagged on `{label}` ([ev]({ev['u']}))"
            )
        if str(d.get("superseded_by") or ""):
            conflict_lines.append(f"- Superseded by `{d['superseded_by']}`: `{label}` ([ev]({ev['u']}))")

    for (rf, curr), doc_amts in sorted(money_by_ref.items()):
        uniq_amts = sorted(set(doc_amts.values()))
        if len(uniq_amts) > 1:
            curr_sfx = f" ({curr})" if curr else ""
            conflict_lines.append(f"- Differing amounts for ref `{rf}`{curr_sfx}: {uniq_amts}")

    md_lines = [
        f"# {eff_title}",
        "",
        "## Overview",
        f"- Entity key: `{ek}`",
        f"- Active linked documents: {len(docs)}",
        f"- Source hash: `{source_hash[:12]}`",
        f"- Existing dossier stale: `{'yes' if is_stale else 'no'}`",
        "",
        "## Key Timeline",
    ]
    if timeline:
        for item in timeline:
            md_lines.append(f"- **{item['doc_date'] or 'undated'}** — {item['title']} ([ev]({item['ev']['u']}))")
    else:
        md_lines.append("- No active matching documents.")

    md_lines.extend(["", "## Linked Documents"])
    if docs:
        for d, ev in zip(docs, evidence_refs):
            fn = str(d.get("original_filename") or d.get("filename") or d["doc_id"])
            topic = str(d.get("topic") or "")
            summary = " ".join(str(d.get("summary") or "").split())[:160]
            line = f"- `{fn}` (`{topic}`) — [/?doc={d['doc_id']}&page=1]({ev['u']})"
            if summary:
                line += f": {summary}"
            md_lines.append(line)
    else:
        md_lines.append("- None.")

    md_lines.extend(["", "## Extracted Totals/References"])
    md_lines.extend(totals_lines[:40] if totals_lines else ["- None extracted."])

    md_lines.extend(["", "## Open Conflicts/Notes"])
    md_lines.extend(conflict_lines[:20] if conflict_lines else ["- No open conflicts detected."])

    log_stage(
        getattr(cfg, "logs_dir", None),
        "intel",
        "dossier_compile",
        "ok",
        details={"docs": len(docs), "is_stale": is_stale},
    )
    return {
        "entity_key": ek,
        "title": eff_title,
        "source_doc_ids": source_doc_ids,
        "source_hash": source_hash,
        "is_stale": is_stale,
        "markdown": "\n".join(md_lines),
        "doc_count": len(docs),
        "timeline": timeline,
        "evidence_refs": evidence_refs,
    }


def _doc_matches_markers(doc: dict[str, Any], target_profile: str, markers: tuple[str, ...]) -> bool:
    if str(doc.get("extraction_profile") or "").strip().casefold() == target_profile:
        return True
    hay = " ".join(
        [
            str(doc.get("doc_type") or ""),
            str(doc.get("topic") or ""),
            str(doc.get("archive_path") or ""),
        ]
    ).casefold()
    return any(m in hay for m in markers)


def lint_archive(
    db: Any,
    cfg: Any,
    *,
    checks: list[str] | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Run deterministic archive consistency checks and return capped findings with compact citations."""
    cap = max(1, min(500, int(limit or 50)))
    if checks:
        active_checks = [c for c in checks if c in ALL_LINT_CHECKS]
    else:
        active_checks = list(ALL_LINT_CHECKS)

    today_iso = date.today().isoformat()
    summary: dict[str, int] = {c: 0 for c in active_checks}
    findings: list[dict[str, Any]] = []

    def _add_finding(check_name: str, severity: str, message: str, doc_id: str = "", page_num: int = 1, **extra: Any) -> None:
        if summary[check_name] >= cap:
            return
        entry: dict[str, Any] = {
            "check": check_name,
            "severity": severity,
            "message": message,
        }
        if doc_id:
            entry["doc_id"] = doc_id
            entry["ev"] = build_compact_evidence(doc_id=doc_id, page_num=page_num, quote=message)
        entry.update(extra)
        findings.append(entry)
        summary[check_name] += 1

    with db._connect() as conn:
        active_rows = conn.execute(
            """
            SELECT doc_id, filename, original_filename, topic, doc_type, doc_date, superseded_by,
                   is_active, deleted_at, analysis_status, extraction_profile, prompt_injection_risk,
                   archive_path, updated_at,
                   COALESCE(is_standalone, 0) AS is_standalone,
                   COALESCE(summary, '') AS summary
            FROM documents
            WHERE COALESCE(deleted_at, '') = ''
              AND COALESCE(is_active, 1) = 1
            """
        ).fetchall()
        active_docs = {str(r["doc_id"]): dict(r) for r in active_rows}

        tags_by_doc: dict[str, list[dict[str, Any]]] = defaultdict(list)
        if active_docs and any(
            c in active_checks for c in ("contradicting_amounts", "expired_active_contracts", "overdue_invoices")
        ):
            t_rows = conn.execute(
                """
                SELECT t.doc_id, t.page_num, t.tag_type, t.value, t.normalized_value, t.status
                FROM document_tags t
                JOIN documents d ON d.doc_id = t.doc_id
                WHERE COALESCE(d.deleted_at, '') = ''
                  AND COALESCE(d.is_active, 1) = 1
                  AND COALESCE(t.status, 'auto') != 'rejected'
                """
            ).fetchall()
            for r in t_rows:
                tags_by_doc[str(r["doc_id"])].append(dict(r))

        page1_text_cache: dict[str, str] = {}

        def _get_page1_text(did: str) -> str:
            if did not in page1_text_cache:
                pr = conn.execute(
                    "SELECT text FROM pages WHERE doc_id = ? AND page_num = 1 LIMIT 1",
                    (did,),
                ).fetchone()
                page1_text_cache[did] = str(pr["text"] or "") if pr else ""
            return page1_text_cache[did]

        # 1. contradicting_amounts (currency- and total-aware)
        if "contradicting_amounts" in active_checks:
            money_by_doc_curr: dict[str, dict[str, tuple[float, str, int]]] = defaultdict(dict)
            ref_groups: dict[str, set[str]] = defaultdict(set)
            for did, tags in tags_by_doc.items():
                for t in tags:
                    tt = str(t.get("tag_type") or "")
                    raw_val = str(t.get("value") or "").strip()
                    val = str(t.get("normalized_value") or raw_val).strip()
                    if tt == "money":
                        amt = _parse_amount(val)
                        if amt is not None:
                            curr = extract_currency_code(raw_val)
                            prev = money_by_doc_curr[did].get(curr)
                            if prev is None or amt > prev[0]:
                                money_by_doc_curr[did][curr] = (amt, raw_val or val, int(t.get("page_num") or 1))
                    elif tt in {"doc_number", "invoice_no", "contract_no"} and len(val) >= 4:
                        ref_groups[val.upper()].add(did)

            checked_pairs: set[tuple[str, str]] = set()
            # Pairs linked via ref_link relation
            rel_rows = conn.execute(
                """
                SELECT source_doc_id, target_doc_id, shared_value
                FROM relations
                WHERE relation_type = 'ref_link'
                  AND COALESCE(status, 'auto') != 'rejected'
                """
            ).fetchall()
            candidate_pairs: list[tuple[str, str, str]] = [
                (str(r["source_doc_id"]), str(r["target_doc_id"]), str(r["shared_value"] or "ref_link"))
                for r in rel_rows
            ]
            for ref_val, dids in sorted(ref_groups.items()):
                sorted_ids = sorted(dids)
                for i in range(len(sorted_ids)):
                    for j in range(i + 1, len(sorted_ids)):
                        candidate_pairs.append((sorted_ids[i], sorted_ids[j], ref_val))

            for d1, d2, reason in candidate_pairs:
                if d1 not in active_docs or d2 not in active_docs or d1 == d2:
                    continue
                pair = (d1, d2) if d1 < d2 else (d2, d1)
                if pair in checked_pairs:
                    continue
                checked_pairs.add(pair)
                map1 = money_by_doc_curr.get(pair[0]) or {}
                map2 = money_by_doc_curr.get(pair[1]) or {}
                if not map1 or not map2:
                    continue
                shared_currs = sorted(set(map1.keys()) & set(map2.keys()))
                comp_pairs: list[tuple[tuple[float, str, int], tuple[float, str, int]]] = [
                    (map1[c], map2[c]) for c in shared_currs
                ]
                if not comp_pairs and len(map1) == 1 and len(map2) == 1:
                    c1 = next(iter(map1.keys()))
                    c2 = next(iter(map2.keys()))
                    if not c1 or not c2:
                        comp_pairs.append((map1[c1], map2[c2]))
                for m1, m2 in comp_pairs:
                    if abs(m1[0] - m2[0]) > 0.01:
                        _add_finding(
                            "contradicting_amounts",
                            "warning",
                            f"Conflicting amounts for ref {reason}: {m1[1]} vs {m2[1]}",
                            doc_id=pair[0],
                            page_num=m1[2],
                            related_doc_id=pair[1],
                            shared_ref=reason,
                        )
                        break

        # 2. expired_active_contracts
        if "expired_active_contracts" in active_checks:
            for did, doc in sorted(active_docs.items()):
                if str(doc.get("superseded_by") or ""):
                    continue
                if not _doc_matches_markers(doc, "contract_agreement", _CONTRACT_MARKERS):
                    continue
                found_expiry = False
                for t in tags_by_doc.get(did, []):
                    if str(t.get("tag_type") or "") not in _EXPIRY_TAG_TYPES:
                        continue
                    iso = _parse_iso_date(str(t.get("normalized_value") or t.get("value") or ""))
                    if iso and iso < today_iso:
                        _add_finding(
                            "expired_active_contracts",
                            "warning",
                            f"Active contract expired on {iso} ({doc.get('filename', did)})",
                            doc_id=did,
                            page_num=int(t.get("page_num") or 1),
                            expiry_date=iso,
                        )
                        found_expiry = True
                        break
                if not found_expiry:
                    blob = f"{doc.get('summary') or ''}\n{_get_page1_text(did)}"
                    m_exp = _LABELED_EXPIRY_RE.search(blob)
                    if m_exp:
                        iso = _parse_iso_date(m_exp.group(1))
                        if iso and iso < today_iso:
                            _add_finding(
                                "expired_active_contracts",
                                "warning",
                                f"Active contract expired on {iso} ({doc.get('filename', did)})",
                                doc_id=did,
                                page_num=1,
                                expiry_date=iso,
                            )

        # 3. overdue_invoices
        if "overdue_invoices" in active_checks:
            paid_event_docs: set[str] = set()
            ev_rows = conn.execute(
                """
                SELECT doc_id, status, title, notes
                FROM events
                WHERE COALESCE(doc_id, '') != ''
                """
            ).fetchall()
            for r in ev_rows:
                blob = f"{r['status']} {r['title']} {r['notes']}".casefold()
                if any(pm in blob for pm in _PAID_MARKERS):
                    paid_event_docs.add(str(r["doc_id"]))

            for did, doc in sorted(active_docs.items()):
                if not _doc_matches_markers(doc, "finance_invoice", _INVOICE_MARKERS):
                    continue
                d_tags = tags_by_doc.get(did, [])
                is_paid = did in paid_event_docs
                if not is_paid:
                    for t in d_tags:
                        tt = str(t.get("tag_type") or "").casefold()
                        tv = f"{t.get('value', '')} {t.get('normalized_value', '')}".casefold()
                        if tt == "paid" or (tt in {"status", "payment_status"} and any(pm in tv for pm in _PAID_MARKERS)):
                            is_paid = True
                            break
                if is_paid:
                    continue
                found_due = False
                for t in d_tags:
                    if str(t.get("tag_type") or "") not in _DUE_TAG_TYPES:
                        continue
                    iso = _parse_iso_date(str(t.get("normalized_value") or t.get("value") or ""))
                    if iso and iso < today_iso:
                        _add_finding(
                            "overdue_invoices",
                            "warning",
                            f"Invoice due date {iso} has passed without paid marker",
                            doc_id=did,
                            page_num=int(t.get("page_num") or 1),
                            due_date=iso,
                        )
                        found_due = True
                        break
                if not found_due:
                    blob = f"{doc.get('summary') or ''}\n{_get_page1_text(did)}"
                    m_due = _LABELED_DUE_RE.search(blob)
                    if m_due:
                        iso = _parse_iso_date(m_due.group(1))
                        if iso and iso < today_iso:
                            _add_finding(
                                "overdue_invoices",
                                "warning",
                                f"Invoice due date {iso} has passed without paid marker",
                                doc_id=did,
                                page_num=1,
                                due_date=iso,
                            )

        # 4. orphan_documents
        if "orphan_documents" in active_checks:
            linked_ids: set[str] = set()
            r_rows = conn.execute(
                """
                SELECT source_doc_id, target_doc_id
                FROM relations
                WHERE COALESCE(status, 'auto') IN ('verified', 'auto')
                """
            ).fetchall()
            for r in r_rows:
                linked_ids.add(str(r["source_doc_id"]))
                linked_ids.add(str(r["target_doc_id"]))
            for did, doc in sorted(active_docs.items()):
                if str(doc.get("analysis_status") or "") != "verified_agent":
                    continue
                if int(doc.get("is_standalone") or 0) == 1:
                    continue
                arch_low = str(doc.get("archive_path") or "").casefold()
                topic_low = str(doc.get("topic") or "").casefold()
                if "_duplicates" in arch_low or "_duplicates" in topic_low:
                    continue
                if did not in linked_ids:
                    _add_finding(
                        "orphan_documents",
                        "info",
                        f"Reviewed document has no verified or auto graph relations ({doc.get('filename', did)})",
                        doc_id=did,
                        page_num=1,
                    )

        # 5. stale_memories
        if "stale_memories" in active_checks:
            m_rows = conn.execute(
                """
                SELECT m.id, m.topic, m.doc_id, d.doc_id AS found_id, d.deleted_at, d.is_active, d.superseded_by
                FROM memory_log m
                LEFT JOIN documents d ON d.doc_id = m.doc_id
                WHERE TRIM(COALESCE(m.doc_id, '')) != ''
                """
            ).fetchall()
            for r in m_rows:
                did = str(r["doc_id"])
                reason = ""
                if not r["found_id"]:
                    reason = "missing"
                elif str(r["deleted_at"] or ""):
                    reason = "trashed"
                elif int(r["is_active"] if r["is_active"] is not None else 1) == 0:
                    reason = "inactive"
                elif str(r["superseded_by"] or ""):
                    reason = "superseded"
                if reason:
                    _add_finding(
                        "stale_memories",
                        "info",
                        f"Memory #{r['id']} references {reason} document",
                        doc_id=did,
                        page_num=1,
                        memory_id=int(r["id"]),
                        reason=reason,
                    )

        # 6. stale_dossiers
        if "stale_dossiers" in active_checks:
            d_rows = conn.execute(
                """
                SELECT id, title, entity_key, source_doc_ids_json, source_hash
                FROM notebooks
                WHERE COALESCE(kind, 'note') = 'dossier'
                """
            ).fetchall()
            for r in d_rows:
                stored_hash = str(r["source_hash"] or "")
                try:
                    raw_ids = json.loads(str(r["source_doc_ids_json"] or "[]"))
                    s_ids = [str(x) for x in raw_ids if str(x).strip()] if isinstance(raw_ids, list) else []
                except Exception:
                    s_ids = []
                cur_docs = [active_docs[x] for x in s_ids if x in active_docs]
                cur_hash = _compute_source_hash(cur_docs)
                if cur_hash != stored_hash or len(cur_docs) != len(s_ids):
                    _add_finding(
                        "stale_dossiers",
                        "info",
                        f"Dossier #{r['id']} ({r['title']}) source hash is stale",
                        notebook_id=int(r["id"]),
                        entity_key=str(r["entity_key"] or ""),
                        stored_hash=stored_hash[:12],
                        current_hash=cur_hash[:12],
                    )

        # 7. prompt_injection_flagged
        if "prompt_injection_flagged" in active_checks:
            for did, doc in sorted(active_docs.items()):
                risk = str(doc.get("prompt_injection_risk") or "").strip().casefold()
                if risk in {"medium", "high"}:
                    hit_page = 1
                    hit_signals: list[str] = []
                    fallback_page = 0
                    fallback_signals: list[str] = []
                    p_rows = conn.execute(
                        "SELECT page_num, text FROM pages WHERE doc_id = ? ORDER BY page_num ASC",
                        (did,),
                    ).fetchall()
                    for pr in p_rows:
                        scan = scan_prompt_injection(str(pr["text"] or ""))
                        p_risk = str(scan.get("risk") or "").strip().casefold()
                        if not p_risk:
                            continue
                        if p_risk in {"medium", "high"}:
                            hit_page = int(pr["page_num"] or 1)
                            hit_signals = list(scan.get("signals") or [])
                            break
                        if not fallback_page:
                            fallback_page = int(pr["page_num"] or 1)
                            fallback_signals = list(scan.get("signals") or [])
                    else:
                        if fallback_page:
                            hit_page = fallback_page
                            hit_signals = fallback_signals
                    _add_finding(
                        "prompt_injection_flagged",
                        "high" if risk == "high" else "warning",
                        f"Document flagged for prompt-injection risk ({risk})",
                        doc_id=did,
                        page_num=hit_page,
                        risk=risk,
                        signals=hit_signals,
                    )

    total_findings = sum(summary.values())
    log_stage(
        getattr(cfg, "logs_dir", None),
        "intel",
        "lint_archive",
        "ok",
        details={"findings": total_findings, "checks": len(active_checks)},
    )
    return {
        "ok": True,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "summary": summary,
        "total_findings": total_findings,
        "findings": findings,
    }
