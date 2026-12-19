"""Blind ground-truth stress benchmark (200-1000 multi-format files) with full cleanup."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import sys
import tempfile
import time
import tomllib
import zipfile
from email.message import EmailMessage
from pathlib import Path
from typing import Any

try:
    import resource
except ImportError:
    resource = None  # type: ignore[assignment]

import docx
import openpyxl
from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src import mcp_server  # noqa: E402
from src.config import HarnessConfig  # noqa: E402
from src.crypto_vault import close_vault_sessions, resolve_runtime_db_path, seal_active_vault_session  # noqa: E402
from src.db import HarnessDB  # noqa: E402
from src.embedder import LocalEmbedder  # noqa: E402
from src.ingest import ingest_file  # noqa: E402
from src.parser import DocumentParser  # noqa: E402
from src.runtime import get_model_manager  # noqa: E402


def _peak_rss_mb() -> float:
    """Return process peak RSS in MiB across macOS (bytes), Linux (KiB), and Windows."""
    if resource is not None:
        rss = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
        return round(rss / divisor, 1)
    if sys.platform == "win32":
        try:
            from ctypes import wintypes

            class _ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            pmc = _ProcessMemoryCounters()
            pmc.cb = ctypes.sizeof(pmc)
            proc = ctypes.windll.kernel32.GetCurrentProcess()  # type: ignore[attr-defined]
            if ctypes.windll.psapi.GetProcessMemoryInfo(proc, ctypes.byref(pmc), pmc.cb):  # type: ignore[attr-defined]
                return round(float(pmc.PeakWorkingSetSize) / (1024.0 * 1024.0), 1)
        except Exception:
            return 0.0
    return 0.0


def _make_image_or_pdf(path: Path, text_lines: list[str], *, as_pdf: bool = False) -> None:
    img = Image.new("RGB", (1100, 420), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.load_default(size=24)
    except Exception:
        font = ImageFont.load_default()
    y = 40
    for line in text_lines:
        draw.text((40, y), line, fill="black", font=font)
        y += 46
    img.save(path, format="PDF" if as_pdf else None)


def _make_odt(path: Path, title: str, body: str, rows: list[list[str]] | None = None) -> None:
    tbl_xml = ""
    if rows:
        tr_parts = []
        for r in rows:
            cells = "".join(f"<table:table-cell><text:p>{c}</text:p></table:table-cell>" for c in r)
            tr_parts.append(f"<table:table-row>{cells}</table:table-row>")
        tbl_xml = f"<table:table>{''.join(tr_parts)}</table:table>"
    content_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
        'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0">'
        f'<office:body><office:text><text:h text:outline-level="1">{title}</text:h>'
        f'<text:p>{body}</text:p>{tbl_xml}</office:text></office:body></office:document-content>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        zf.writestr("content.xml", content_xml)


def generate_corpus(corpus_dir: Path, count: int) -> dict[str, Any]:
    corpus_dir.mkdir(parents=True, exist_ok=True)
    gt: dict[str, Any] = {
        "files": [],
        "exact_probes": [],
        "date_probes": [],
        "table_probes": [],
        "semantic_probes": [],
        "graph_pairs": [],
        "multilingual_date_probes": [],
    }

    # Semantic scenarios planted in distinct formats without exact IDs in the query
    scenarios = [
        ("Регламент резервного копирования PostgreSQL и восстановления WAL сегментов", "Как восстановить базу PostgreSQL из WAL-логов?"),
        ("Инструкция по возврату авиабилетов и компенсации задержки рейса в аэропорту Мюнхена", "Возврат денег за задержанный перелёт в Мюнхен"),
        ("Технические требования к солнечным панелям на крыше склада и инвертору 15 кВт", "Мощность солнечной электростанции и инвертора на складе"),
        ("Договор аренды холодильного оборудования для хранения вакцин при температуре 2-8 градусов", "Холодильники для температурного режима хранения вакцин"),
        ("Политика отпусков и расчёт компенсации неиспользованных дней при увольнении", "Компенсация неиспользованного отпуска сотруднику"),
    ]

    formats = ["txt", "md", "csv", "docx", "xlsx", "odt", "doc", "rtf", "eml", "pdf", "png", "jpg"]
    multilingual_samples = [
        ("2026-08-21", "契約書 2026年8月21日 請求明細"),
        ("2026-09-14", "계약서 2026년 9월 14일 지급 내역"),
        ("2026-10-18", "Mietvertrag vom 18. Oktober 2026 Anlage"),
        ("2026-11-04", "Contrat du 4 novembre 2026 facture"),
        ("2026-07-12", "Contrato de 12 de julio de 2026 pago"),
    ]

    for idx in range(count):
        fmt = formats[idx % len(formats)]
        inn = f"77{10000000 + idx:08d}"
        phone = f"+7 (916) {100 + (idx % 899):03d}-{(idx * 7) % 90 + 10:02d}-{(idx * 13) % 90 + 10:02d}"
        iban = f"DE8937040044{1000000000 + idx:010d}"
        iso_date = f"2026-{(idx % 12) + 1:02d}-{(idx % 27) + 1:02d}"
        ru_date = f"{(idx % 27) + 1:02d}.{(idx % 12) + 1:02d}.2026"
        doc_num = f"DV-{idx:04d}"
        sku = f"SKU-{idx:04d}"
        email_addr = f"partner{idx}@bench-vault.example"

        extra_text = ""
        if idx < len(scenarios):
            extra_text = scenarios[idx][0]
        elif fmt == "txt" and (idx // len(formats)) < len(multilingual_samples):
            ml_iso, ml_snippet = multilingual_samples[idx // len(formats)]
            extra_text = ml_snippet
            gt["multilingual_date_probes"].append({"idx": idx, "exact_date": ml_iso})

        base_body = (
            f"Документ {doc_num} от {ru_date}. ИНН {inn}. Телефон {phone}. "
            f"Email: {email_addr}. IBAN {iban}. Артикул {sku}. {extra_text}"
        )

        # Share INN between pair (0, 12) and (1, 13) for graph relation testing
        if idx in (12, 13):
            pair_inn = f"77{10000000 + (idx - 12):08d}"
            base_body += f" Связанный ИНН партнёра: ИНН {pair_inn}."
            gt["graph_pairs"].append({"a_idx": idx - 12, "b_idx": idx, "inn": pair_inn})

        fname = f"doc_{idx:04d}.{fmt}"
        fpath = corpus_dir / fname

        if fmt in ("txt", "md"):
            fpath.write_text(f"# Отчёт {doc_num}\n\n{base_body}\n", encoding="utf-8")
        elif fmt == "csv":
            fpath.write_text(f"Артикул,ИНН,Сумма\n{sku},{inn},{1000 + idx} руб.\n", encoding="utf-8")
        elif fmt == "docx":
            d = docx.Document()
            d.add_heading(f"Договор {doc_num}", level=1)
            d.add_paragraph(base_body)
            tbl = d.add_table(rows=2, cols=3)
            for c_i, v in enumerate(["Артикул", "ИНН", "Сумма"]):
                tbl.rows[0].cells[c_i].text = v
            for c_i, v in enumerate([sku, inn, f"{2500 + idx} руб."]):
                tbl.rows[1].cells[c_i].text = v
            d.save(str(fpath))
        elif fmt == "xlsx":
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Данные"
            ws.append(["Артикул", "ИНН", "Дата", "Сумма"])
            ws.append([sku, inn, ru_date, f"{3000 + idx} руб."])
            wb.save(str(fpath))
        elif fmt == "odt":
            _make_odt(fpath, f"Документ {doc_num}", base_body, rows=[["Артикул", "Сумма"], [sku, f"{4000 + idx} руб."]])
        elif fmt == "doc":
            fpath.write_text(rf"{{\rtf1\ansi\deff0 {base_body}}}", encoding="utf-8")
        elif fmt == "rtf":
            fpath.write_text(rf"{{\rtf1\ansi\deff0 {base_body}}}", encoding="utf-8")
        elif fmt == "eml":
            msg = EmailMessage()
            msg["Subject"] = f"Переписка по {doc_num}"
            msg["From"] = email_addr
            msg["To"] = "archive@bench-vault.example"
            msg.set_content(base_body)
            msg.add_attachment(f"Вложение к {doc_num}: {sku} ИНН {inn}".encode("utf-8"), maintype="text", subtype="plain", filename=f"att_{idx:04d}.txt")
            fpath.write_bytes(msg.as_bytes())
        elif fmt == "pdf":
            _make_image_or_pdf(fpath, [f"Contract {doc_num}", f"INN {inn} Date {iso_date}", f"SKU {sku}"], as_pdf=True)
        elif fmt in ("png", "jpg"):
            _make_image_or_pdf(fpath, [f"SCAN {doc_num}", f"INN {inn}", f"SKU {sku}"], as_pdf=False)

        rec = {
            "idx": idx,
            "path": str(fpath),
            "filename": fname,
            "fmt": fmt,
            "inn": inn,
            "phone": phone,
            "iban": iban,
            "iso_date": iso_date,
            "doc_num": doc_num,
            "sku": sku,
            "email": email_addr,
        }
        gt["files"].append(rec)

        if fmt not in ("png", "jpg", "pdf") and idx % 5 == 0:
            gt["exact_probes"].append({"idx": idx, "query": inn, "fmt": fmt})
        if fmt in ("docx", "xlsx", "odt", "csv") and (idx // 12) % 2 == 0:
            gt["table_probes"].append({"idx": idx, "sku": sku, "fmt": fmt})
        if fmt in ("png", "jpg", "pdf") and (idx // 12) % 3 == 0:
            gt.setdefault("visual_probes", []).append({"idx": idx, "query": sku, "fmt": fmt})
        if fmt not in ("png", "jpg", "pdf") and idx % 15 == 0:
            gt["date_probes"].append({"idx": idx, "exact_date": iso_date})
        if idx < len(scenarios):
            gt["semantic_probes"].append({"idx": idx, "query": scenarios[idx][1]})

    return gt


def run_benchmark(count: int, *, encrypted: bool = False) -> dict[str, Any]:
    tmp_root = Path(tempfile.mkdtemp(prefix="docvault_bench_")).resolve()
    prev_disable_keyring = os.environ.get("HARNESS_DISABLE_KEYRING")
    prev_master_key = os.environ.get("HARNESS_MASTER_KEY")
    prev_mcp = (
        mcp_server._CFG,
        mcp_server._CFG_MTIME,
        mcp_server._DB,
        mcp_server._EMBEDDER,
        mcp_server._RERANKER,
    )
    cfg: HarnessConfig | None = None
    try:
        cfg_path = tmp_root / "config.toml"
        src_cfg = (REPO_ROOT / "config.toml") if (REPO_ROOT / "config.toml").is_file() else (REPO_ROOT / "config.default.toml")
        shutil.copy2(src_cfg, cfg_path)
        with cfg_path.open("rb") as fh:
            raw_cfg = tomllib.load(fh)
        raw_cfg.setdefault("paths", {})
        raw_cfg["paths"]["ocria_cache_dir"] = str(REPO_ROOT / "models" / "ocria-nano")
        raw_cfg["paths"]["embedder_cache_dir"] = str(REPO_ROOT / "models" / "embedder")
        raw_cfg["paths"]["reranker_cache_dir"] = str(REPO_ROOT / "models" / "reranker")
        sec_cfg = raw_cfg.setdefault("security", {})
        sec_cfg["encrypt_vault"] = bool(encrypted)
        if encrypted:
            os.environ["HARNESS_DISABLE_KEYRING"] = "1"
            if not os.environ.get("HARNESS_MASTER_KEY", "").strip():
                os.environ["HARNESS_MASTER_KEY"] = "docvault-benchmark-key-2026"
            sec_cfg["use_system_keyring"] = False
        cfg = HarnessConfig(raw=raw_cfg, config_path=cfg_path, root_dir=tmp_root)
        cfg.save()
        cfg.ensure_directories()

        db_path = resolve_runtime_db_path(cfg) if encrypted else cfg.db_path
        db = HarnessDB(db_path, embedding_dim=cfg.embedding_dimensions)
        parser = DocumentParser(
            backend=cfg.ocr_backend,
            cache_dir=cfg.ocria_cache_dir,
            max_pages=cfg.max_pages,
            min_chars_per_page=cfg.min_chars_per_page,
        )
        embedder = LocalEmbedder(cfg.embedding_model_name, cfg.embedder_cache_dir)

        # Bind MCP runtime to isolated temp environment
        mcp_server._CFG = cfg
        mcp_server._CFG_MTIME = 0.0
        mcp_server._DB = db
        mcp_server._EMBEDDER = embedder
        mcp_server._RERANKER = None

        corpus_dir = tmp_root / "corpus"
        gt = generate_corpus(corpus_dir, count)
        gt_path = tmp_root / "ground_truth.json"
        gt_path.write_text(json.dumps(gt, ensure_ascii=False, indent=2), encoding="utf-8")

        t0 = time.perf_counter()
        idx_to_doc_id: dict[int, str] = {}
        visual_ok = 0
        visual_total = 0

        for item in gt["files"]:
            res = ingest_file(
                Path(item["path"]),
                cfg,
                db,
                parser,
                embedder,
                move_from_inbox=False,
            )
            if res.get("doc_id"):
                idx_to_doc_id[item["idx"]] = res["doc_id"]
            if item["fmt"] in ("png", "jpg", "pdf"):
                visual_total += 1
                if res.get("status") == "ingested":
                    visual_ok += 1

        ingest_sec = round(time.perf_counter() - t0, 2)

        # Blind MCP verification (no hints!)
        t1 = time.perf_counter()

        # 1. Exact entity probes (digital formats -> must be 100% recall)
        exact_hits = 0
        for probe in gt["exact_probes"]:
            expected_did = idx_to_doc_id.get(probe["idx"])
            r = mcp_server.find_exact(probe["query"], limit=10)
            found_ids = {m["doc_id"] for m in (r.get("entity_matches", []) + r.get("text_matches", []))}
            if expected_did and expected_did in found_ids:
                exact_hits += 1

        # 2. Table probes (must be 100% intact)
        table_hits = 0
        for tp in gt["table_probes"]:
            did = idx_to_doc_id.get(tp["idx"])
            if did:
                tbls = mcp_server.get_document_tables(did)
                if tbls and any(tp["sku"] in (t.get("markdown", "") + t.get("csv_text", "")) for t in tbls):
                    table_hits += 1

        # 3. Date probes
        date_hits = 0
        for dp in gt["date_probes"]:
            did = idx_to_doc_id.get(dp["idx"])
            d_res = mcp_server.find_by_date(exact_date=dp["exact_date"], limit=20)
            found = {m["doc_id"] for m in d_res.get("date_mentions", [])} | {d["doc_id"] for d in d_res.get("documents", [])}
            if did and did in found:
                date_hits += 1

        # 4. Semantic search probes with CrossEncoder reranker & evidence check
        sem_hit1 = 0
        sem_hit3 = 0
        evidence_ok = 0
        for sp in gt["semantic_probes"]:
            did = idx_to_doc_id.get(sp["idx"])
            hits = mcp_server.search_documents(sp["query"], limit=5, use_reranker=True)
            top_ids = [h["doc_id"] for h in hits]
            if did and top_ids[:1] == [did]:
                sem_hit1 += 1
            if did and did in top_ids[:3]:
                sem_hit3 += 1
            ev_obj = (hits[0].get("ev") or hits[0].get("evidence") or {}) if hits else {}
            if ev_obj.get("u") or ev_obj.get("web_ui_url"):
                evidence_ok += 1

        # 5. Graph relation probes
        graph_hits = 0
        for gp in gt["graph_pairs"]:
            da = idx_to_doc_id.get(gp["a_idx"])
            db_id = idx_to_doc_id.get(gp["b_idx"])
            if da and db_id:
                gctx = mcp_server.get_graph_context(da, depth=2)
                node_ids = {n["doc_id"] for n in gctx.get("nodes", [])}
                if db_id in node_ids:
                    graph_hits += 1

        # 6. Multilingual date probes (CJK, DE, FR, ES)
        ml_date_hits = 0
        ml_probes = gt.get("multilingual_date_probes", [])
        for mp in ml_probes:
            did = idx_to_doc_id.get(mp["idx"])
            d_res = mcp_server.find_by_date(exact_date=mp["exact_date"], limit=20)
            found = {m["doc_id"] for m in d_res.get("date_mentions", [])} | {d["doc_id"] for d in d_res.get("documents", [])}
            if did and did in found:
                ml_date_hits += 1

        # 7. Real OCR extraction check on rendered PDF/PNG/JPG scans
        visual_exact_hits = 0
        visual_probes = gt.get("visual_probes", [])
        for vp in visual_probes:
            expected_did = idx_to_doc_id.get(vp["idx"])
            r = mcp_server.find_exact(vp["query"], limit=10)
            found_ids = {m["doc_id"] for m in (r.get("entity_matches", []) + r.get("text_matches", []))}
            if expected_did and expected_did in found_ids:
                visual_exact_hits += 1

        query_sec = round(time.perf_counter() - t1, 2)
        if encrypted:
            seal_active_vault_session(cfg, force=True)
        integrity = db.check_integrity(tmp_root, encrypt_vault=bool(encrypted))
        max_rss_mb = _peak_rss_mb()

        report = {
            "encrypted": bool(encrypted),
            "count_requested": count,
            "indexed_documents": db.get_stats()["documents"],
            "ingest_seconds": ingest_sec,
            "docs_per_sec": round(count / max(ingest_sec, 0.01), 2),
            "query_seconds": query_sec,
            "peak_rss_mb": max_rss_mb,
            "exact_recall": f"{exact_hits}/{len(gt['exact_probes'])}",
            "exact_recall_pct": round(100.0 * exact_hits / max(1, len(gt["exact_probes"])), 2),
            "table_recall": f"{table_hits}/{len(gt['table_probes'])}",
            "table_recall_pct": round(100.0 * table_hits / max(1, len(gt["table_probes"])), 2),
            "date_recall": f"{date_hits}/{len(gt['date_probes'])}",
            "date_recall_pct": round(100.0 * date_hits / max(1, len(gt["date_probes"])), 2),
            "semantic_hit1": f"{sem_hit1}/{len(gt['semantic_probes'])}",
            "semantic_hit3": f"{sem_hit3}/{len(gt['semantic_probes'])}",
            "evidence_present": f"{evidence_ok}/{len(gt['semantic_probes'])}",
            "multilingual_date_recall": f"{ml_date_hits}/{len(ml_probes)}",
            "multilingual_date_recall_pct": round(100.0 * ml_date_hits / max(1, len(ml_probes)), 2),
            "graph_recall": f"{graph_hits}/{len(gt['graph_pairs'])}",
            "visual_ocr_ingested": f"{visual_ok}/{visual_total}",
            "visual_ocr_exact_recall": f"{visual_exact_hits}/{len(visual_probes)}",
            "db_integrity_ok": bool(integrity["ok"]),
        }
    finally:
        if encrypted and cfg is not None:
            try:
                seal_active_vault_session(cfg, force=False)
            except Exception:
                pass
        close_vault_sessions(seal=False)
        get_model_manager().clear()
        mcp_server._CFG, mcp_server._CFG_MTIME, mcp_server._DB, mcp_server._EMBEDDER, mcp_server._RERANKER = prev_mcp
        if prev_disable_keyring is None:
            os.environ.pop("HARNESS_DISABLE_KEYRING", None)
        else:
            os.environ["HARNESS_DISABLE_KEYRING"] = prev_disable_keyring
        if prev_master_key is None:
            os.environ.pop("HARNESS_MASTER_KEY", None)
        else:
            os.environ["HARNESS_MASTER_KEY"] = prev_master_key
        shutil.rmtree(tmp_root, ignore_errors=True)

    assert not tmp_root.exists(), f"Temp benchmark dir was not cleaned up: {tmp_root}"
    report["temp_cleaned"] = True
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="DocVault blind stress benchmark")
    ap.add_argument("--count", type=int, default=200, help="Number of multi-format files to generate (default: 200)")
    ap.add_argument("--encrypted", action="store_true", help="Run benchmark with AES-256-GCM vault encryption enabled")
    args = ap.parse_args()
    rep = run_benchmark(max(20, int(args.count)), encrypted=bool(args.encrypted))
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    if (
        rep["exact_recall_pct"] < 100.0
        or rep["table_recall_pct"] < 100.0
        or rep["date_recall_pct"] < 100.0
        or rep["multilingual_date_recall_pct"] < 100.0
        or not rep["db_integrity_ok"]
    ):
        sys.exit(1)


if __name__ == "__main__":
    main()
