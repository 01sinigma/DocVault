"""Self-contained multilingual retrieval quality evaluation harness for DocVault v1.4.

Runs entirely inside ``tempfile.TemporaryDirectory()`` with zero pollution of live
``data/`` or ``config.toml``. Evaluates Recall@5, MRR, nDCG@5, and SearchTrace
stage latencies across EN/RU/DE multi-format documents (PDF, DOCX, PPTX, HTML,
EPUB, EML), inherited folder context, and recursive metadata AST filters.

Usage:
    .venv-mac/bin/python tests/eval_retrieval.py
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sys
import tempfile
import zipfile
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import docx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.config import HarnessConfig  # noqa: E402
from src.crypto_vault import close_vault_sessions, resolve_runtime_db_path  # noqa: E402
from src.db import HarnessDB  # noqa: E402
from src.embedder import LocalEmbedder  # noqa: E402
from src.ingest import ingest_file  # noqa: E402
from src.parser import DocumentParser  # noqa: E402
from src.reranker import LocalReranker  # noqa: E402
from src.retrieval_filters import SearchTrace  # noqa: E402

STAGE_KEYS = (
    "fts_pages",
    "trigram_pages",
    "fts_chunks",
    "vec_chunks",
    "vec_pages",
    "hydrate",
    "rerank",
)


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _make_text_pdf(path: Path, pages_lines: list[list[str]]) -> Path:
    """Build a valid multi-page PDF 1.4 with selectable Helvetica text streams."""
    objects: list[bytes] = []

    def add_obj(body: bytes | str) -> int:
        objects.append(body.encode("latin-1", "replace") if isinstance(body, str) else body)
        return len(objects)

    catalog_id = add_obj("")
    pages_id = add_obj("")
    font_id = add_obj("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    bold_font_id = add_obj("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")

    page_ids: list[int] = []
    for lines in pages_lines:
        cmds: list[str] = ["BT"]
        y = 770
        for line in lines:
            if line.startswith("# "):
                cmds.append(f"/F2 16 Tf 1 0 0 1 50 {y} Tm ({_pdf_escape(line[2:])}) Tj")
                y -= 26
            elif line.startswith("## "):
                cmds.append(f"/F2 13 Tf 1 0 0 1 50 {y} Tm ({_pdf_escape(line[3:])}) Tj")
                y -= 22
            else:
                cmds.append(f"/F1 10 Tf 1 0 0 1 50 {y} Tm ({_pdf_escape(line)}) Tj")
                y -= 16
        cmds.append("ET")
        stream = "\n".join(cmds).encode("latin-1", "replace")
        content_id = add_obj(
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream"
        )
        page_id = add_obj(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R /F2 {bold_font_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        )
        page_ids.append(page_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")
    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")

    buf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, obj in enumerate(objects, start=1):
        offsets.append(len(buf))
        buf.extend(f"{idx} 0 obj\n".encode("ascii"))
        buf.extend(obj)
        buf.extend(b"\nendobj\n")
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(bytes(buf))
    return path


def _make_docx(path: Path) -> Path:
    doc = docx.Document()
    doc.add_heading("Договор аренды офиса в Берлине", level=1)
    doc.add_paragraph(
        "Арендатор ООО НордЛинк, ИНН 7707083893. Ежемесячная арендная плата составляет 3250 EUR. "
        "Договор действует с 2026-01-15 до 2027-01-15. Контакт для связи: lease-team@example.org."
    )
    doc.add_heading("Приложение: график депозита", level=2)
    tbl = doc.add_table(rows=2, cols=3)
    headers = ("Позиция", "Код", "Сумма")
    row_vals = ("Обеспечительный платёж", "DEP-BRN-2026", "9750 EUR")
    for idx, val in enumerate(headers):
        tbl.cell(0, idx).text = val
    for idx, val in enumerate(row_vals):
        tbl.cell(1, idx).text = val
    doc.save(str(path))
    return path


def _make_pptx(path: Path) -> Path:
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/ppt/slides/slide1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
        '<Override PartName="/ppt/slides/slide2.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
        "</Types>"
    )
    slide1 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>"
        "Quarterly Solar Battery Capacity Roadmap Q3 2026"
        "</a:t></a:r></a:p><a:p><a:r><a:t>"
        "Target grid storage deployment reaches 420 MWh across Bavaria substations."
        "</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    slide2 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>"
        "Vendor SKU LFP-CELL-884 costs 112 EUR per kWh with 12 year warranty."
        "</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("ppt/slides/slide1.xml", slide1)
        zf.writestr("ppt/slides/slide2.xml", slide2)
    return path


def _make_html(path: Path) -> Path:
    html = """<!doctype html>
<html lang="de">
<head><meta charset="utf-8"><title>Steuerbescheid Einkommensteuer 2025</title></head>
<body>
  <h1>Finanzamt München Bescheid 2025</h1>
  <p>Aktenzeichen AZ-7741-BY. Die festgesetzte Einkommensteuer beträgt 4820,50 EUR.</p>
  <h2>Erstattung und Bankverbindung</h2>
  <p>Ein Guthaben von 615,20 EUR wird auf die IBAN DE89370400440532013000 überwiesen.</p>
  <table>
    <tr><th>Position</th><th>Betrag</th></tr>
    <tr><td>Vorauszahlungen</td><td>5435,70 EUR</td></tr>
    <tr><td>Steuererstattung</td><td>615,20 EUR</td></tr>
  </table>
</body>
</html>
"""
    path.write_text(html, encoding="utf-8")
    return path


def _make_epub(path: Path) -> Path:
    container = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    opf = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>Pediatric Allergy Care Handbook</dc:title>"
        "<dc:language>en</dc:language></metadata>"
        "<manifest>"
        '<item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
        "</manifest>"
        '<spine><itemref idref="ch1"/></spine></package>'
    )
    ch1 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Chapter 1</title></head>'
        "<body><h1>Epinephrine Auto-Injector Dosage Protocol</h1>"
        "<p>For pediatric patients weighing 15 to 30 kilograms, administer 0.15 mg intramuscular "
        "epinephrine into the anterolateral thigh during anaphylaxis emergency response.</p>"
        "</body></html>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", container)
        zf.writestr("OEBPS/content.opf", opf)
        zf.writestr("OEBPS/ch1.xhtml", ch1)
    return path


def _make_eml(path: Path) -> Path:
    msg = EmailMessage()
    msg["From"] = "billing@nordic-cloud.example"
    msg["To"] = "finance@example.org"
    msg["Subject"] = "Zahlungserinnerung Rechnung RE-2026-0912"
    msg["Date"] = "Mon, 15 Jun 2026 09:30:00 +0200"
    msg.set_content(
        "Sehr geehrte Damen und Herren,\n\n"
        "bitte begleichen Sie die offene Rechnung RE-2026-0912 über 1890.00 EUR "
        "für die GPU-Cluster Reservierung bis spätestens 2026-06-30.\n\n"
        "Mit freundlichen Grüßen\nNordic Cloud Billing"
    )
    path.write_bytes(msg.as_bytes())
    return path


def _ndcg_at_k(ranked_ids: list[str], relevant: set[str], k: int = 5) -> float:
    dcg = 0.0
    for idx, doc_id in enumerate(ranked_ids[:k], start=1):
        if doc_id in relevant:
            dcg += 1.0 / math.log2(idx + 1)
    ideal_hits = min(len(relevant), k)
    idcg = sum(1.0 / math.log2(i + 1) for i in range(1, ideal_hits + 1))
    return (dcg / idcg) if idcg > 0 else 0.0


def run_eval() -> dict[str, Any]:
    os.environ["HARNESS_DISABLE_KEYRING"] = "1"
    os.environ["HARNESS_MASTER_KEY"] = "eval-retrieval-ephemeral-key-2026"

    with tempfile.TemporaryDirectory(prefix="docvault_eval_") as tmp:
        root = Path(tmp)
        cfg_path = root / "config.toml"
        shutil.copy2(REPO_ROOT / "config.default.toml", cfg_path)
        cfg = HarnessConfig.load(cfg_path)
        cfg.raw["paths"]["ocria_cache_dir"] = str(REPO_ROOT / "models" / "ocria-nano")
        cfg.raw["paths"]["embedder_cache_dir"] = str(REPO_ROOT / "models" / "embedder")
        cfg.raw["paths"]["reranker_cache_dir"] = str(REPO_ROOT / "models" / "reranker")
        cfg.raw["security"]["encrypt_vault"] = False
        cfg.save()
        cfg.ensure_directories()

        db = HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions)
        parser = DocumentParser(
            backend=cfg.ocr_backend,
            cache_dir=cfg.ocria_cache_dir,
            max_pages=cfg.max_pages,
            min_chars_per_page=cfg.min_chars_per_page,
        )
        embedder = LocalEmbedder(
            model_name=cfg.embedding_model_name,
            cache_dir=cfg.embedder_cache_dir,
        )
        reranker = LocalReranker(
            backend=cfg.reranker_backend,
            model_name=cfg.reranker_model_name,
            cache_dir=cfg.reranker_cache_dir,
            enabled=cfg.reranker_enabled,
        )

        # Configure inherited folder context descriptions on canonical topics
        db.ensure_folder("Финансы", description="Invoices, taxes, banking, and payment records.")
        db.ensure_folder("Финансы/Taxes", description="Annual tax assessments and refunds from Finanzamt.")
        db.ensure_folder("Договоры", description="Binding commercial leases and vendor agreements.")
        db.ensure_folder("Engineering", description="Battery storage roadmaps and technical slides.")
        db.ensure_folder("Медицина", description="Clinical protocols, dosage handbooks, and patient guidance.")

        files_spec = [
            (
                "invoice_pdf",
                _make_text_pdf(
                    root / "acme_server_invoice.pdf",
                    [
                        [
                            "# Server Infrastructure Invoice INV-88421",
                            "Vendor: Acme Datacenter GmbH",
                            "Invoice Date: 2026-04-12",
                            "Total Amount Due: 2450.00 EUR",
                            "## Line Items",
                            "Rack Colocation 42U | QTY 2 | 1600.00 EUR",
                            "Redundant BGP Transit | QTY 1 | 850.00 EUR",
                        ],
                        [
                            "# Service Level Guarantees",
                            "Uptime target is 99.985 percent measured monthly.",
                            "Emergency NOC hotline: +49 30 5550199.",
                        ],
                    ],
                ),
                "Финансы",
                "2026-04-12",
                [{"tag_type": "money", "value": "2450.00 EUR"}],
            ),
            (
                "lease_docx",
                _make_docx(root / "berlin_office_lease.docx"),
                "Договоры",
                "2026-01-15",
                [{"tag_type": "money", "value": "3250 EUR"}],
            ),
            (
                "solar_pptx",
                _make_pptx(root / "solar_roadmap_q3.pptx"),
                "Engineering",
                "2026-07-01",
                [{"tag_type": "money", "value": "112 EUR"}],
            ),
            (
                "tax_html",
                _make_html(root / "finanzamt_bescheid_2025.html"),
                "Финансы/Taxes",
                "2026-03-20",
                [{"tag_type": "money", "value": "615.20 EUR"}],
            ),
            (
                "allergy_epub",
                _make_epub(root / "pediatric_allergy_handbook.epub"),
                "Медицина",
                "2025-11-10",
                [],
            ),
            (
                "reminder_eml",
                _make_eml(root / "gpu_payment_reminder.eml"),
                "Финансы",
                "2026-06-15",
                [{"tag_type": "money", "value": "1890.00 EUR"}],
            ),
        ]

        doc_ids: dict[str, str] = {}
        for key, fpath, topic, doc_date, extra_tags in files_spec:
            res = ingest_file(
                fpath,
                cfg,
                db,
                parser,
                embedder,
                forced_topic=topic,
                move_from_inbox=False,
            )
            assert res["status"] == "ingested", f"ingest failed for {key}: {res}"
            did = res["doc_id"]
            doc_ids[key] = did
            db.update_document_analysis(doc_id=did, doc_date=doc_date, actor="eval_harness")
            if extra_tags:
                db.upsert_manual_tags(did, extra_tags, actor="eval_harness")

        queries: list[dict[str, Any]] = [
            {
                "name": "en_exact_invoice_id",
                "lang": "en",
                "query": "INV-88421",
                "expected": ["invoice_pdf"],
                "filter": None,
            },
            {
                "name": "en_table_value",
                "lang": "en",
                "query": "Redundant BGP Transit 850.00 EUR",
                "expected": ["invoice_pdf"],
                "filter": None,
            },
            {
                "name": "en_semantic_uptime",
                "lang": "en",
                "query": "datacenter availability SLA guarantee percentage",
                "expected": ["invoice_pdf"],
                "filter": None,
            },
            {
                "name": "ru_lease_deposit_table",
                "lang": "ru",
                "query": "обеспечительный платёж DEP-BRN-2026",
                "expected": ["lease_docx"],
                "filter": None,
            },
            {
                "name": "ru_semantic_office_rent",
                "lang": "ru",
                "query": "сколько стоит ежемесячная аренда офиса в Берлине",
                "expected": ["lease_docx"],
                "filter": None,
            },
            {
                "name": "en_pptx_battery_capacity",
                "lang": "en",
                "query": "how many MWh grid storage planned in Bavaria",
                "expected": ["solar_pptx"],
                "filter": None,
            },
            {
                "name": "en_pptx_exact_sku",
                "lang": "en",
                "query": "LFP-CELL-884",
                "expected": ["solar_pptx"],
                "filter": None,
            },
            {
                "name": "de_tax_refund_iban",
                "lang": "de",
                "query": "Steuererstattung 615,20 EUR Finanzamt München",
                "expected": ["tax_html"],
                "filter": None,
            },
            {
                "name": "de_exact_aktenzeichen",
                "lang": "de",
                "query": "AZ-7741-BY",
                "expected": ["tax_html"],
                "filter": None,
            },
            {
                "name": "en_epub_medical_dosage",
                "lang": "en",
                "query": "epinephrine dose for 20 kg child anaphylaxis",
                "expected": ["allergy_epub"],
                "filter": None,
            },
            {
                "name": "de_eml_exact_ref",
                "lang": "de",
                "query": "RE-2026-0912 GPU-Cluster",
                "expected": ["reminder_eml"],
                "filter": None,
            },
            {
                "name": "ast_filter_finance_recent",
                "lang": "de",
                "query": "Rechnung EUR",
                "expected": ["reminder_eml"],
                "filter": {
                    "operator": "and",
                    "operands": [
                        {"field": "topic", "operator": "prefix", "value": "Финансы"},
                        {"field": "doc_date", "operator": "gte", "value": "2026-06-01"},
                        {"field": "tag:money", "operator": "exists", "value": True},
                    ],
                },
            },
        ]

        recalls: list[float] = []
        rrs: list[float] = []
        ndcgs: list[float] = []
        stage_totals: dict[str, list[float]] = {k: [] for k in STAGE_KEYS}
        per_query: list[dict[str, Any]] = []

        for qspec in queries:
            trace = SearchTrace()
            q_vec = embedder.embed_query(qspec["query"])
            hits = db.search_hybrid(
                qspec["query"],
                q_vec,
                limit=5,
                reranker=reranker,
                metadata_filter=qspec["filter"],
                trace=trace,
            )
            ranked_doc_ids: list[str] = []
            for h in hits:
                did = str(h.get("doc_id") or "")
                if did and did not in ranked_doc_ids:
                    ranked_doc_ids.append(did)

            relevant_ids = {doc_ids[k] for k in qspec["expected"]}
            found_count = sum(1 for rid in relevant_ids if rid in ranked_doc_ids[:5])
            recall5 = found_count / max(1, len(relevant_ids))
            rr = 0.0
            for idx, did in enumerate(ranked_doc_ids[:5], start=1):
                if did in relevant_ids:
                    rr = 1.0 / idx
                    break
            ndcg5 = _ndcg_at_k(ranked_doc_ids, relevant_ids, k=5)

            recalls.append(recall5)
            rrs.append(rr)
            ndcgs.append(ndcg5)

            td = trace.to_dict()
            timings = td.get("stages") or {}
            for sk in STAGE_KEYS:
                if sk in timings:
                    stage_totals[sk].append(float(timings[sk]))

            per_query.append(
                {
                    "name": qspec["name"],
                    "lang": qspec["lang"],
                    "recall@5": round(recall5, 4),
                    "rr": round(rr, 4),
                    "ndcg@5": round(ndcg5, 4),
                    "top1_match": bool(ranked_doc_ids and ranked_doc_ids[0] in relevant_ids),
                    "folder_context_present": any(bool(h.get("folder_context")) for h in hits),
                    "stages_ms": {k: round(float(v), 2) for k, v in timings.items()},
                    "counts": dict(td.get("counts") or {}),
                }
            )

        mean_recall = sum(recalls) / len(recalls)
        mean_mrr = sum(rrs) / len(rrs)
        mean_ndcg = sum(ndcgs) / len(ndcgs)
        avg_stage_ms = {
            k: round(sum(vals) / len(vals), 2) if vals else 0.0
            for k, vals in stage_totals.items()
        }

        summary = {
            "corpus_docs": len(files_spec),
            "queries": len(queries),
            "recall_at_5": round(mean_recall, 4),
            "mrr": round(mean_mrr, 4),
            "ndcg_at_5": round(mean_ndcg, 4),
            "avg_stage_ms": avg_stage_ms,
            "per_query": per_query,
        }

        close_vault_sessions(seal=False)

    print("Query                          Lang  R@5   RR    nDCG@5  Top1  FolderCtx")
    print("-" * 74)
    for row in per_query:
        print(
            f"{row['name']:<30} {row['lang']:<5} {row['recall@5']:<5.2f} "
            f"{row['rr']:<5.2f} {row['ndcg@5']:<7.2f} {str(row['top1_match']):<5} "
            f"{row['folder_context_present']}"
        )
    print("-" * 74)
    print(
        f"MEAN (n={len(queries)}): Recall@5={mean_recall:.4f}  MRR={mean_mrr:.4f}  "
        f"nDCG@5={mean_ndcg:.4f}"
    )
    print("AVG STAGE LATENCY (ms):", avg_stage_ms)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


if __name__ == "__main__":
    result = run_eval()
    if result["recall_at_5"] < 0.75:
        raise SystemExit(1)
