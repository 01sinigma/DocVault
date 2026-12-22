"""Comprehensive end-to-end tests for Portable Document & Shared Memory Harness."""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import docx
import httpx
import openpyxl
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from src import mcp_server, web_ui
from src.config import HarnessConfig
from src.db import HarnessDB
from src.embedder import LocalEmbedder
from src.ingest import _extract_zip_safely, build_pipeline, ingest_file
from src.parser import DocumentParser

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def shared_embedder() -> LocalEmbedder:
    """Share the ONNX embedder across the test session to keep tests fast."""
    return LocalEmbedder(
        model_name="intfloat/multilingual-e5-small",
        cache_dir=REPO_ROOT / "models" / "embedder",
    )


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_embedder: LocalEmbedder):
    """Create an isolated HarnessConfig + encrypted VaultSession + DB + Parser + Embedder inside tmp_path."""
    from src.crypto_vault import close_vault_sessions, resolve_runtime_db_path
    from src.runtime import get_model_manager

    monkeypatch.setenv("HARNESS_DISABLE_KEYRING", "1")
    monkeypatch.setenv("HARNESS_MASTER_KEY", "pytest-docvault-key-2026")
    get_model_manager().clear()

    cfg_path = tmp_path / "config.toml"
    shutil.copy2(REPO_ROOT / "config.default.toml", cfg_path)
    cfg = HarnessConfig.load(cfg_path)
    cfg.raw["paths"]["ocria_cache_dir"] = str(REPO_ROOT / "models" / "ocria-nano")
    cfg.raw["paths"]["embedder_cache_dir"] = str(REPO_ROOT / "models" / "embedder")
    cfg.save()
    cfg.ensure_directories()

    db = HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions)
    parser = DocumentParser(
        backend=cfg.ocr_backend,
        cache_dir=cfg.ocria_cache_dir,
        max_pages=cfg.max_pages,
        min_chars_per_page=cfg.min_chars_per_page,
    )

    import tomllib

    def _load_isolated(cls, path: Path | None = None) -> HarnessConfig:
        target = path or cfg_path
        with target.open("rb") as fh:
            raw = tomllib.load(fh)
        return cls(raw=raw, config_path=target, root_dir=target.resolve().parent)

    monkeypatch.setenv("HARNESS_SKIP_AUTO_REGISTER", "1")
    monkeypatch.setattr(HarnessConfig, "load", classmethod(_load_isolated))
    monkeypatch.setattr(mcp_server, "_CFG", cfg)
    monkeypatch.setattr(mcp_server, "_CFG_MTIME", 0.0)
    monkeypatch.setattr(mcp_server, "_DB", db)
    monkeypatch.setattr(mcp_server, "_EMBEDDER", shared_embedder)
    monkeypatch.setattr("src.runtime.LocalEmbedder", lambda *a, **kw: shared_embedder)
    monkeypatch.setattr("src.ingest.LocalEmbedder", lambda *a, **kw: shared_embedder)
    monkeypatch.setattr("src.web_ui.LocalEmbedder", lambda *a, **kw: shared_embedder)

    try:
        yield SimpleNamespace(
            cfg=cfg,
            db=db,
            parser=parser,
            embedder=shared_embedder,
            tmp_path=tmp_path,
        )
    finally:
        close_vault_sessions(seal=False)
        get_model_manager().clear()


def _make_sample_pdf(path: Path, page_texts: list[str]) -> Path:
    images: list[Image.Image] = []
    for txt in page_texts:
        img = Image.new("RGB", (900, 450), "white")
        draw = ImageDraw.Draw(img)
        if txt:
            y = 40
            for line in txt.splitlines():
                draw.text((40, y), line, fill="black")
                y += 24
        else:
            # Draw a tiny stroke so the page is visually non-empty but has ~0 OCR chars
            draw.line([(20, 20), (80, 80)], fill="black", width=2)
        images.append(img)
    images[0].save(path, save_all=True, append_images=images[1:])
    return path


def _make_sample_docx(path: Path) -> Path:
    doc = docx.Document()
    doc.add_heading("Договор поставки оборудования", level=1)
    doc.add_heading("Реквизиты и контакты", level=2)
    doc.add_paragraph("Поставщик ООО Альфа, ИНН 7707083893, телефон +7 (999) 123-45-67.")
    tbl = doc.add_table(rows=3, cols=3)
    headers = ["Товар", "Кол-во", "Цена"]
    row1 = ["Сервер", "2", "150000"]
    row2 = ["Коммутатор", "5", "40000"]
    for idx, row_vals in enumerate((headers, row1, row2)):
        for c_idx, val in enumerate(row_vals):
            tbl.rows[idx].cells[c_idx].text = val
    doc.save(str(path))
    return path


def _make_sample_xlsx(path: Path) -> Path:
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Продажи"
    ws1.append(["Дата", "Товар", "Сумма"])
    ws1.append(["10.05.2026", "Лицензия", "50000"])

    ws2 = wb.create_sheet("Остатки")
    ws2.append(["Склад", "Позиция", "Количество"])
    ws2.append(["Москва", "Роутер", "12"])
    wb.save(str(path))
    return path


def _make_sample_eml(
    path: Path,
    attachment_name: str,
    attachment_bytes: bytes,
    *,
    subject: str = "Согласование договора поставки № 777-ЭМЛ",
    body: str = "Добрый день! Направляем спецификацию во вложении. Контакт: +7 (999) 123-45-67.",
) -> Path:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = "sender@example.ru"
    msg["To"] = "legal@example.ru"
    msg["Date"] = "Mon, 15 Dec 2026 10:00:00 +0300"
    msg.set_content(body)
    msg.add_attachment(attachment_bytes, maintype="text", subtype="plain", filename=attachment_name)
    path.write_bytes(msg.as_bytes())
    return path


# ---------------------------------------------------------------------------
# a) Parsing & ingestion: PDF (VLM + max_pages), DOCX, XLSX, EML, ZIP, quarantine, duplicates
# ---------------------------------------------------------------------------


def test_pdf_vlm_screenshot_and_max_pages_limit(env):
    pdf_path = _make_sample_pdf(
        env.tmp_path / "scan_vlm.pdf",
        [
            "Contract No 441/2026\nINN 7707083893\nPhone +7 999 111-22-33\nEquipment delivery terms.",
            "",
        ],
    )
    res = ingest_file(pdf_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert res["status"] == "ingested"
    assert res["page_count"] == 2
    assert res["needs_vlm_pages"] >= 1

    doc_id = res["doc_id"]
    from src.crypto_vault import read_protected_bytes

    shot = env.cfg.parsed_dir / f"{doc_id}_p2.png"
    shot_enc = env.cfg.parsed_dir / f"{doc_id}_p2.png.enc"
    assert not shot.exists() and shot_enc.is_file()
    raw_png = read_protected_bytes(shot, encrypt=env.cfg.encrypt_vault, passphrase=env.cfg.resolve_master_key(), kind="parsed_png")
    assert len(raw_png) > 0 and raw_png.startswith(b"\x89PNG")
    vlm_list = env.db.list_needs_vlm_pages()
    assert any(p["doc_id"] == doc_id and p["page_num"] == 2 for p in vlm_list)

    # Verify max_pages truncation
    big_pdf = _make_sample_pdf(
        env.tmp_path / "four_pages.pdf",
        ["Page 1 text enough characters for OCR test", "Page 2 text enough characters", "Page 3 text", "Page 4 text"],
    )
    capped_parser = DocumentParser(
        backend=env.cfg.ocr_backend,
        cache_dir=env.cfg.ocria_cache_dir,
        max_pages=2,
        min_chars_per_page=env.cfg.min_chars_per_page,
    )
    res_cap = ingest_file(big_pdf, env.cfg, env.db, capped_parser, env.embedder, move_from_inbox=False)
    assert res_cap["page_count"] == 2
    passport = env.db.get_document_passport(res_cap["doc_id"])
    assert passport is not None
    assert passport["status"] == "truncated"


def test_docx_xlsx_eml_zip_quarantine_and_duplicates(env):
    # 1. DOCX: headings + full table (Markdown & CSV)
    docx_path = _make_sample_docx(env.tmp_path / "contract.docx")
    res_docx = ingest_file(docx_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert res_docx["status"] == "ingested"
    assert res_docx["tables"] == 1
    p_docx = env.db.get_document_passport(res_docx["doc_id"])
    assert p_docx is not None
    assert [o["title"] for o in p_docx["outline"]] == ["Договор поставки оборудования", "Реквизиты и контакты"]
    tables = env.db.get_tables(res_docx["doc_id"])
    assert len(tables) == 1
    assert "Сервер" in tables[0]["markdown"] and "Коммутатор" in tables[0]["csv_text"]

    # 2. XLSX: 2 sheets -> 2 tables
    xlsx_path = _make_sample_xlsx(env.tmp_path / "report.xlsx")
    res_xlsx = ingest_file(xlsx_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert res_xlsx["status"] == "ingested"
    assert res_xlsx["page_count"] == 2
    assert res_xlsx["tables"] == 2
    xlsx_tables = env.db.get_tables(res_xlsx["doc_id"])
    assert len(xlsx_tables) == 2
    assert any("Лицензия" in t["markdown"] for t in xlsx_tables)
    assert any("Роутер" in t["csv_text"] for t in xlsx_tables)

    # 3. EML: body + attachment auto-ingested & linked
    eml_path = _make_sample_eml(
        env.tmp_path / "mail.eml",
        "spec_attachment.txt",
        "Спецификация к договору № 777-ЭМЛ.\nИНН 7707083893\nСумма 120 000 руб.".encode("utf-8"),
    )
    res_eml = ingest_file(eml_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert res_eml["status"] == "ingested"
    assert res_eml["attachments_ingested"] == 1
    eml_rels = env.db.get_related_documents(res_eml["doc_id"])
    assert any(r["relation_type"] == "has_attachment" and "spec_attachment" in r["filename"] for r in eml_rels)
    att_id = next(r["doc_id"] for r in eml_rels if r["relation_type"] == "has_attachment")
    att_rels = env.db.get_related_documents(att_id)
    assert any(r["relation_type"] == "attachment_of" and r["doc_id"] == res_eml["doc_id"] for r in att_rels)

    # 4. ZIP: normal extraction + zip-slip traversal protection
    good_zip = env.tmp_path / "bundle.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("inside_note.txt", "Вложенная заметка из архива, договор № 901/2026.")
    res_zip = ingest_file(good_zip, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert res_zip["status"] == "zip_unpacked"
    assert len(res_zip["children"]) == 1
    assert res_zip["children"][0]["status"] == "ingested"

    evil_zip = env.tmp_path / "evil_slip.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../../escaped_secret.txt", "pwned")
        zf.writestr("safe_dir/safe.txt", "safe content")
    extract_dest = env.tmp_path / "zip_extract_box" / "inner"
    extract_dest.mkdir(parents=True)
    extracted = _extract_zip_safely(evil_zip, extract_dest, logs_dir=env.cfg.logs_dir)
    assert not (env.tmp_path / "escaped_secret.txt").exists()
    assert not (extract_dest.parent / "escaped_secret.txt").exists()
    assert not any(p.name == "escaped_secret.txt" for p in extracted)
    assert any(p.name == "safe.txt" for p in extracted)
    assert all(p.resolve().is_relative_to(extract_dest.resolve()) for p in extracted)

    # 5. Corrupt file -> quarantine/ with .error.txt
    broken = env.cfg.inbox_dir / "broken.docx"
    broken.write_bytes(b"THIS IS NOT A VALID DOCX ZIP STREAM")
    res_q = ingest_file(broken, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=True)
    assert res_q["status"] == "quarantined"
    q_file = Path(res_q["quarantine_path"])
    assert q_file.exists()
    assert q_file.with_name(f"{q_file.name}.error.txt").exists()
    assert not broken.exists()

    # 6. Duplicate file -> _duplicates/
    orig = env.cfg.inbox_dir / "dup_orig.txt"
    orig.write_text("Уникальный текст для проверки дубликатов 555666.", encoding="utf-8")
    r1 = ingest_file(orig, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=True)
    assert r1["status"] == "ingested"
    docs_before = env.db.get_stats()["documents"]

    copy_f = env.cfg.inbox_dir / "dup_copy.txt"
    copy_f.write_text("Уникальный текст для проверки дубликатов 555666.", encoding="utf-8")
    r2 = ingest_file(copy_f, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=True)
    assert r2["status"] == "duplicate"
    assert not copy_f.exists()
    assert (env.cfg.archive_dir / "_duplicates" / f"{r1['doc_id'][:8]}_dup_copy.txt").exists()
    assert env.db.get_stats()["documents"] == docs_before


# ---------------------------------------------------------------------------
# b) Exact search: phones (+7/8), INN, contract numbers, Russian trigram inflections
# ---------------------------------------------------------------------------


def test_find_exact_phones_inn_contract_and_russian_trigrams(env):
    doc1 = env.tmp_path / "exact_1.txt"
    doc1.write_text(
        "ООО Ромашка, ИНН 7707083893. Контактный телефон: +7 (999) 123-45-67.\n"
        "Договор № 123/2026-А на обслуживание серверной инфраструктуры.\n"
        "Условия поставки оборудования согласованы сторонами.",
        encoding="utf-8",
    )
    doc2 = env.tmp_path / "exact_2.txt"
    doc2.write_text(
        "Менеджер Петров, тел. 8-916-555-44-33. Счёт № 88-Ф от 12.04.2026.",
        encoding="utf-8",
    )
    ingest_file(doc1, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    ingest_file(doc2, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)

    # +7 vs 8 phone normalization
    hit_p1 = env.db.find_exact("8 (999) 123-45-67")
    assert any(e["entity_type"] == "phone" and e["normalized_value"] == "79991234567" for e in hit_p1["entity_matches"])

    hit_p2 = env.db.find_exact("+7 916 555 44 33")
    assert any(e["entity_type"] == "phone" and e["normalized_value"] == "79165554433" for e in hit_p2["entity_matches"])

    # INN & contract number
    hit_inn = env.db.find_exact("7707083893")
    assert any(e["entity_type"] == "inn" and e["normalized_value"] == "7707083893" for e in hit_inn["entity_matches"])

    hit_contract = env.db.find_exact("123/2026-А")
    assert any(e["entity_type"] == "doc_number" and "123/2026" in e["value"] for e in hit_contract["entity_matches"])

    # Russian morphology / substring via pages_fts_trigram ("поставк" -> "поставки", "серверн" -> "серверной")
    assert env.db.trigram_enabled is True
    hit_trigram = env.db.find_exact("поставк")
    assert any("поставк" in m["snippet"].lower() for m in hit_trigram["text_matches"])
    hit_trigram2 = env.db.find_exact("серверн")
    assert any("серверн" in m["snippet"].lower() for m in hit_trigram2["text_matches"])


# ---------------------------------------------------------------------------
# c) Hybrid search with sqlite-vec + active version filtering
# ---------------------------------------------------------------------------


def test_search_hybrid_sqlite_vec_and_superseded_filter(env):
    stats = env.db.get_stats()
    assert stats["sqlite_vec_enabled"] is True

    f_old = env.tmp_path / "policy_v1.txt"
    f_old.write_text("Регламент резервного копирования баз данных на съёмный носитель (версия 1).", encoding="utf-8")
    f_new = env.tmp_path / "policy_v2.txt"
    f_new.write_text("Обновлённый регламент резервного копирования баз данных и сброса SQLite WAL (версия 2).", encoding="utf-8")

    r_old = ingest_file(f_old, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    r_new = ingest_file(f_new, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    old_id, new_id = r_old["doc_id"], r_new["doc_id"]

    assert env.db.mark_superseded(old_id, new_id, actor="tester") is True

    q_vec = env.embedder.embed_query("резервное копирование баз данных")
    active_only = env.db.search_hybrid("резервное копирование", q_vec, limit=10, include_inactive=False)
    active_ids = {h["doc_id"] for h in active_only}
    assert new_id in active_ids
    assert old_id not in active_ids

    with_inactive = env.db.search_hybrid("резервное копирование", q_vec, limit=10, include_inactive=True)
    all_ids = {h["doc_id"] for h in with_inactive}
    assert new_id in all_ids and old_id in all_ids


# ---------------------------------------------------------------------------
# d) Auto-relations between documents sharing phone / INN
# ---------------------------------------------------------------------------


def test_auto_relations_shared_phone_and_inn(env):
    d1 = env.tmp_path / "rel_a.txt"
    d1.write_text("Акт сверки с ООО Вектор, ИНН 7736050003, тел. +7 (903) 222-33-44.", encoding="utf-8")
    d2 = env.tmp_path / "rel_b.txt"
    d2.write_text("Дополнительное соглашение, ИНН 7736050003, менеджер 8 903 222 33 44.", encoding="utf-8")

    r1 = ingest_file(d1, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    r2 = ingest_file(d2, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)

    rels1 = env.db.get_related_documents(r1["doc_id"])
    rel_types1 = {r["relation_type"] for r in rels1 if r["doc_id"] == r2["doc_id"]}
    assert "shared_inn" in rel_types1
    assert "shared_phone" in rel_types1


# ---------------------------------------------------------------------------
# e) Quality profiles (external_agent vs local_gguf) & update_document_analysis()
# ---------------------------------------------------------------------------


def test_quality_profiles_and_update_document_analysis(env):
    # 1. Default ingest -> raw:no_llm (neutral text without sorting keywords -> Без_темы)
    f_raw = env.tmp_path / "raw_doc.txt"
    f_raw.write_text("Заметка без указания категории.", encoding="utf-8")
    r_raw = ingest_file(f_raw, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert r_raw["quality_tier"] == "raw:no_llm"
    assert r_raw["topic"] == "Без_темы"

    # 2. External agent upgrades raw_doc via MCP update_document_analysis -> high:external_agent + moved to topic folder
    up = mcp_server.update_document_analysis(
        doc_id=r_raw["doc_id"],
        topic="Договоры",
        summary="Проверенный договор аренды.",
        outline=[{"level": 1, "title": "Предмет договора", "page": 1}],
        actor="claude_opus",
    )
    assert up["ok"] is True
    assert up["quality_tier"] == "high:external_agent"

    passport = env.db.get_document_passport(r_raw["doc_id"])
    assert passport is not None
    assert passport["topic"] == "Договоры"
    assert passport["quality_tier"] == "high:external_agent"
    assert passport["quality_warning"] == ""
    assert Path(env.cfg.root_dir / passport["archive_path"]).exists()
    assert "Договоры" in passport["archive_path"]


# ---------------------------------------------------------------------------
# f & g) Privacy, memory, history, backup rotation, FastMCP tools & FastAPI TestClient
# ---------------------------------------------------------------------------


def test_privacy_memory_history_backup_mcp_and_webui(env):
    client = TestClient(web_ui.app)

    # Web UI index & status
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "DocVault" in r_home.text

    r_status = client.get("/api/status")
    assert r_status.status_code == 200
    assert r_status.json()["brand"] == "DocVault"

    # Upload a document with a table + entities via Web UI
    docx_bytes_path = _make_sample_docx(env.tmp_path / "web_upload.docx")
    with docx_bytes_path.open("rb") as fh:
        r_up = client.post(
            "/api/upload",
            files={"file": ("web_upload.docx", fh, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
    assert r_up.status_code == 200
    up_data = r_up.json()
    assert up_data["status"] == "ingested"
    doc_id = up_data["doc_id"]

    # FastMCP tools check
    mcp_status = mcp_server.get_harness_status()
    assert mcp_status["stats"]["documents"] >= 1
    assert any(d["doc_id"] == doc_id for d in mcp_server.list_documents())
    assert any(d["doc_id"] == doc_id for d in mcp_server.list_documents(needs_review_only=True))
    passport_up = mcp_server.get_document_passport(doc_id)
    assert passport_up["original_filename"] == "web_upload.docx"
    assert passport_up["filename"].endswith(".docx") and "web_upload" in passport_up["filename"]
    assert len(mcp_server.get_document_markdown(doc_id, start_page=1, end_page=5)["pages"]) == 1
    assert len(mcp_server.get_document_tables(doc_id)) == 1
    assert len(mcp_server.find_exact("7707083893")["entity_matches"]) >= 1
    assert len(mcp_server.search_documents("поставка оборудования Сервер")) >= 1

    # Also exercise ingest_file_now, get_graph_context, mark_document_superseded, get_page_image
    vlm_pdf = _make_sample_pdf(env.tmp_path / "mcp_vlm.pdf", ["", "Second page text enough characters for OCR."])
    ing_now = mcp_server.ingest_file_now(str(vlm_pdf))
    assert ing_now["status"] == "ingested"
    shot_info = mcp_server.get_page_image(ing_now["doc_id"], 1)
    assert shot_info["ok"] is True and Path(shot_info["image_path"]).exists()

    extra_txt = env.tmp_path / "mcp_related.txt"
    extra_txt.write_text("Связанный документ ООО Альфа ИНН 7707083893.", encoding="utf-8")
    ing_rel = mcp_server.ingest_file_now(str(extra_txt))
    ctx_rel = mcp_server.get_graph_context(ing_rel["doc_id"])
    assert any(n["doc_id"] == doc_id for n in ctx_rel.get("nodes", []))
    assert mcp_server.mark_document_superseded(ing_rel["doc_id"], doc_id)["ok"] is True

    assert mcp_server.get_document_passport(doc_id).get("blocked") is None
    assert client.get(f"/api/documents/{doc_id}/privacy").status_code in {404, 405}

    # Shared memory via MCP & Web UI
    m_save = mcp_server.memory_save(
        topic="Договоры",
        fact="Поставщик ООО Альфа подтвердил гарантийный срок 36 месяцев на серверы.",
        doc_id=doc_id,
    )
    assert m_save["ok"] is True
    m_hits = mcp_server.memory_search(query="гарантийный срок серверы")
    assert any("36 месяцев" in m["fact"] for m in m_hits)

    r_mem_post = client.post("/api/memory", json={"topic": "Финансы", "fact": "Оплата по счёту в течение 5 дней.", "doc_id": doc_id})
    assert r_mem_post.status_code == 200
    r_mem_get = client.get("/api/memory", params={"q": "оплата"})
    assert r_mem_get.status_code == 200
    assert any("5 дней" in m["fact"] for m in r_mem_get.json())

    # Audit history via DB & Web UI
    hist_db = env.db.get_history(limit=30)
    event_types = {h["event_type"] for h in hist_db}
    assert {"document_ingested", "memory_saved"} <= event_types
    assert client.get("/api/history").status_code == 200
    assert client.get("/api/vlm-pages").status_code == 200

    # Encrypted backup rotation (keep_count=2) + verify decryptable SQLite header
    from src.crypto_vault import decrypt_bytes

    b1 = env.db.checkpoint_and_backup(env.cfg.backups_dir, keep_count=2)
    b2 = env.db.checkpoint_and_backup(env.cfg.backups_dir, keep_count=2)
    b3 = env.db.checkpoint_and_backup(env.cfg.backups_dir, keep_count=2)
    assert b3.exists() and b3.name.endswith(".db.enc")
    backups = list(env.cfg.backups_dir.glob("harness_*.db.enc"))
    assert len(backups) == 2
    assert decrypt_bytes(b3.read_bytes(), "pytest-docvault-key-2026", kind="sqlite_backup").startswith(b"SQLite format 3\x00")
    assert client.post("/api/backup").json()["ok"] is True
    assert b1 != b2


def test_rules_mcp_configs_and_tool_inventory(env):
    import asyncio
    import json
    import setup as harness_setup

    tools = asyncio.run(mcp_server.mcp.list_tools())
    tool_names = {t.name for t in tools}
    expected_tools = {
        "add_event",
        "batch_get_passports",
        "batch_update_document_analysis",
        "compare_documents",
        "context_pack",
        "export_obsidian_vault",
        "find_by_date",
        "find_exact",
        "get_daily_brief",
        "get_document_markdown",
        "get_document_passport",
        "get_document_tables",
        "get_graph_context",
        "get_harness_status",
        "get_intake_log",
        "get_page_image",
        "get_review_queue",
        "get_upgrade_plan",
        "ingest_file_now",
        "lint_archive",
        "list_documents",
        "list_quarantine",
        "manage_dossiers",
        "manage_events",
        "manage_folders",
        "manage_memory",
        "manage_notebooks",
        "manage_todos",
        "manage_trash",
        "mark_document_superseded",
        "memory_save",
        "memory_search",
        "open_web_ui",
        "plan_read",
        "read_chunk",
        "read_section",
        "request_recheck",
        "review_document_tags",
        "review_graph_relations",
        "run_archive_upgrade",
        "scan_inboxes_now",
        "scan_pdf_operation",
        "search_documents",
        "update_document_analysis",
        "update_page_markdown",
    }
    assert tool_names == expected_tools

    resources = asyncio.run(mcp_server.mcp.list_resources())
    assert {str(r.uri) for r in resources} == {
        "docvault://status",
        "docvault://folders",
        "docvault://intake-log",
    }

    templates = asyncio.run(mcp_server.mcp.list_resource_templates())
    assert {str(t.uri_template) for t in templates} == {"docvault://doc/{doc_id}/passport"}

    prompts = asyncio.run(mcp_server.mcp.list_prompts())
    assert {p.name for p in prompts} == {
        "triage_inbox",
        "audit_graph",
        "vlm_ocr_queue",
        "lint_and_compile_dossiers",
    }

    out_dir = harness_setup.generate_mcp_configs(env.cfg)
    agy_cfg = json.loads((out_dir / "antigravity_mcp.json").read_text(encoding="utf-8"))
    srv = agy_cfg["mcpServers"]["portable-doc-harness"]
    assert Path(srv["command"]).name.startswith("python")
    assert srv["args"] == ["-m", "src.mcp_server"]
    assert "cwd" not in srv
    assert srv["env"]["PYTHONUTF8"] == "1"
    assert srv["env"]["PYTHONPATH"] == str(env.cfg.root_dir)
    assert srv["env"]["LITEPARSE_MODEL_DIR"] == str(env.cfg.ocria_cache_dir)

    cursor_cfg = json.loads((out_dir / "cursor_mcp.json").read_text(encoding="utf-8"))
    assert cursor_cfg["mcpServers"]["portable-doc-harness"]["cwd"] == str(env.cfg.root_dir)
    assert (out_dir / "PASTE_TO_AGENT_PROMPT.txt").exists()
    assert (out_dir / "CONNECT_HERE.md").exists()
    assert (out_dir / "codex_config.toml").exists()
    assert not (out_dir / "OFFLINE_MCP_WARNING.txt").exists()

    from src import setup_cli

    stale_generic = out_dir / "generic_mcp_stdio.json"
    stale_generic.write_text('{"stale": true}\n', encoding="utf-8")
    setup_cli.generate_mcp_configs(env.cfg)
    assert not stale_generic.exists()

    assert mcp_server.mcp.instructions and "Two Storage Zones" in mcp_server.mcp.instructions
    assert "get_harness_status" in mcp_server.mcp.instructions
    assert "open_web_ui" in mcp_server.mcp.instructions
    live_instr = mcp_server._build_mcp_instructions()
    assert "Where Everything Lives" in live_instr
    assert "10 supported languages" in live_instr
    assert "open_web_ui" in live_instr

    for rule_rel in (
        "AGENTS.md",
        "CLAUDE.md",
        "GEMINI.md",
        "README.md",
        ".cursor/rules/docvault.mdc",
        ".github/copilot-instructions.md",
        ".agents/rules/mcp-agent-protocol.md",
        ".agents/skills/docvault-mcp/SKILL.md",
    ):
        rule_file = REPO_ROOT / rule_rel
        assert rule_file.exists(), f"Missing rule file: {rule_rel}"
        raw_bytes = rule_file.read_bytes()
        assert 100 < len(raw_bytes) < 24_000

    # Codex TOML registration preserves existing [mcp_servers.*] entries
    codex_toml = env.tmp_path / "codex_config.toml"
    codex_toml.write_text('[mcp_servers.existing]\ncommand = "echo"\n', encoding="utf-8")
    cwd_entry = harness_setup._build_mcp_server_entry(env.cfg, include_cwd=True)
    harness_setup.register_mcp_in_file(codex_toml, cwd_entry)
    assert harness_setup.is_mcp_registered_in_file(codex_toml) is True
    assert "[mcp_servers.existing]" in codex_toml.read_text(encoding="utf-8")
    assert harness_setup.unregister_mcp_in_file(codex_toml) is True
    assert harness_setup.is_mcp_registered_in_file(codex_toml) is False
    assert "[mcp_servers.existing]" in codex_toml.read_text(encoding="utf-8")


def test_dynamic_tags_tables_backfill_and_review(env):
    # 1. Create a DOCX with rich table columns (Артикул, Контрагент, НДС) + body cadastral + custom project code
    doc_path = env.tmp_path / "supply_table.docx"
    d = docx.Document()
    d.add_heading("Спецификация поставки", level=1)
    d.add_paragraph("Кадастровый номер 77:01:0004012:45. Код проекта: PRJ-2026-X. БИК 044525225.")
    tbl = d.add_table(rows=3, cols=4)
    rows_data = [
        ["Артикул", "Контрагент", "НДС", "Сумма"],
        ["SKU-9001", "ООО ТехноСнаб", "20%", "150 000 руб."],
        ["SKU-9002", "ООО АльфаПром", "20%", "80 000 руб."],
    ]
    for r_i, vals in enumerate(rows_data):
        for c_i, v in enumerate(vals):
            tbl.rows[r_i].cells[c_i].text = v
    d.save(str(doc_path))

    r1 = ingest_file(doc_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert r1["status"] == "ingested"
    doc1_id = r1["doc_id"]

    # Built-in table-column & regex tags should exist automatically
    tags_tbl = env.db.list_tags(doc_id=doc1_id, only_tables=True)
    tbl_types = {(t["tag_type"], t["value"]) for t in tags_tbl}
    assert ("sku", "SKU-9001") in tbl_types
    assert ("sku", "SKU-9002") in tbl_types
    assert ("counterparty", "ООО ТехноСнаб") in tbl_types
    assert ("vat", "20%") in tbl_types
    assert all(t["table_idx"] >= 1 for t in tags_tbl)

    all_doc1_tags = env.db.list_tags(doc_id=doc1_id)
    assert any(t["tag_type"] == "cadastral_number" and t["value"] == "77:01:0004012:45" for t in all_doc1_tags)
    assert any(t["tag_type"] == "bik" and t["value"] == "044525225" for t in all_doc1_tags)

    client = TestClient(web_ui.app)

    # 2. Bad regex (matches empty string) must be rejected cleanly
    bad_def = client.post("/api/tag-definitions", json={"tag_type": "bad_rule", "label": "Bad", "regex_pattern": ".*"})
    assert bad_def.status_code == 400

    # 3. Dynamically define a new tag rule AFTER ingestion -> retroactive backfill on doc1
    def_resp = client.post(
        "/api/tag-definitions",
        json={
            "tag_type": "project_code",
            "label": "Код проекта",
            "description": "Идентификатор проекта",
            "regex_pattern": r"Код проекта:\s*([A-Z0-9\-]+)",
            "table_column_hints": ["проект"],
            "link_documents": True,
            "rescan_existing": True,
        },
    )
    assert def_resp.status_code == 200
    def_res = def_resp.json()
    assert def_res["ok"] is True
    assert def_res["added"] >= 1
    proj_tags = env.db.list_tags(doc_id=doc1_id, tag_type="project_code")
    assert len(proj_tags) == 1 and proj_tags[0]["value"] == "PRJ-2026-X"

    # 4. Ingest a second document mentioning the same project_code -> auto-linked via shared_project_code
    doc2_path = env.tmp_path / "act_proj.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Акты"
    ws.append(["Проект", "Статус"])
    ws.append(["PRJ-2026-X", "Принят"])
    wb.save(str(doc2_path))
    r2 = ingest_file(doc2_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    rels = env.db.get_related_documents(r2["doc_id"])
    assert any(rel["doc_id"] == doc1_id and rel["relation_type"] == "shared_project_code" for rel in rels)

    # 5. Old-tag verification lifecycle: verify one tag, reject another, and recheck stale auto tags
    sku_tag = next(t for t in tags_tbl if t["tag_type"] == "sku" and t["value"] == "SKU-9001")
    vat_tag = next(t for t in tags_tbl if t["tag_type"] == "vat")
    assert client.post(f"/api/tags/{sku_tag['id']}/review", json={"status": "verified", "note": "Сверено по спецификации"}).json()["ok"] is True
    assert client.post(f"/api/tags/{vat_tag['id']}/review", json={"status": "rejected", "note": "Не нужен как тег"}).json()["ok"] is True

    # Rejected tag must stay rejected after recheck
    recheck_res = client.post("/api/tags/recheck", json={"doc_id": doc1_id, "mark_stale_needs_review": False}).json()
    assert recheck_res["documents_checked"] == 1
    vat_after = next(t for t in env.db.list_tags(doc_id=doc1_id) if t["id"] == vat_tag["id"])
    assert vat_after["status"] == "rejected"
    sku_after = next(t for t in env.db.list_tags(doc_id=doc1_id) if t["id"] == sku_tag["id"])
    assert sku_after["status"] == "verified"

    # Insert an orphaned 'auto' parser tag -> recheck_tags(mark_stale_needs_review=True) must flag it needs_review
    env.db.upsert_manual_tags(
        doc1_id,
        [{"tag_type": "legacy_ref", "value": "OLD-999", "status": "auto"}],
        actor="test",
    )
    with env.db._connect() as conn:
        conn.execute("UPDATE document_tags SET source = 'custom_rule' WHERE tag_type = 'legacy_ref' AND doc_id = ?", (doc1_id,))
        conn.commit()
    stale_res = env.db.recheck_tags(doc_id=doc1_id, mark_stale_needs_review=True, actor="auditor")
    assert stale_res["flagged_needs_review"] >= 1
    flagged = env.db.list_tags(doc_id=doc1_id, status="needs_review")
    assert any(t["tag_type"] == "legacy_ref" and t["value"] == "OLD-999" for t in flagged)


def test_markdown_viewer_and_webui_tags_and_connect(env):
    client = TestClient(web_ui.app)

    # Ingest DOCX + VLM PDF
    docx_path = _make_sample_docx(env.tmp_path / "md_view_doc.docx")
    r_docx = ingest_file(docx_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    doc_id = r_docx["doc_id"]

    vlm_pdf = _make_sample_pdf(env.tmp_path / "md_vlm_scan.pdf", ["", "Enough text on second page for OCR test."])
    r_pdf = ingest_file(vlm_pdf, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    pdf_id = r_pdf["doc_id"]

    # MCP get_document_markdown
    md_mcp = mcp_server.get_document_markdown(doc_id)
    assert md_mcp["ok"] is True
    assert "Договор поставки оборудования" in md_mcp["markdown"]
    assert "| Товар | Кол-во | Цена |" in md_mcp["markdown"]

    # Web UI Markdown endpoints & CSV download & VLM PNG screenshot
    r_md = client.get(f"/api/documents/{doc_id}/markdown")
    assert r_md.status_code == 200
    assert "Сервер" in r_md.json()["full_markdown"]

    r_md_raw = client.get(f"/api/documents/{doc_id}/markdown/raw")
    assert r_md_raw.status_code == 200
    assert "text/markdown" in r_md_raw.headers["content-type"]
    assert "Договор поставки оборудования" in r_md_raw.text

    r_csv = client.get(f"/api/documents/{doc_id}/tables/1/csv")
    assert r_csv.status_code == 200
    assert "Товар,Кол-во,Цена" in r_csv.text

    r_shot = client.get(f"/api/documents/{pdf_id}/pages/1/screenshot")
    assert r_shot.status_code == 200
    assert r_shot.headers["content-type"] == "image/png"

    # Web UI Tag Definition + Add Tag + Review + Recheck
    r_defs = client.get("/api/tag-definitions")
    assert r_defs.status_code == 200 and len(r_defs.json()) >= 14

    r_new_def = client.post(
        "/api/tag-definitions",
        json={"tag_type": "city_tag", "label": "Город", "regex_pattern": r"\b(Москва|Казань)\b", "rescan_existing": True},
    )
    assert r_new_def.status_code == 200 and r_new_def.json()["ok"] is True

    r_add_tag = client.post(
        f"/api/documents/{doc_id}/tags",
        json={"tag_type": "deal_owner", "value": "Иванов И.И.", "label": "Ответственный", "table_idx": 0},
    )
    assert r_add_tag.status_code == 200 and r_add_tag.json()["ok"] is True
    tag_id = r_add_tag.json()["saved"][0]["id"]

    r_rev = client.post(f"/api/tags/{tag_id}/review", json={"status": "verified", "new_value": "Иванов Иван"})
    assert r_rev.status_code == 200 and r_rev.json()["value"] == "Иванов Иван"

    r_tags = client.get("/api/tags", params={"doc_id": doc_id})
    assert r_tags.status_code == 200 and any(t["value"] == "Иванов Иван" for t in r_tags.json())

    r_recheck = client.post("/api/tags/recheck", json={"doc_id": doc_id, "mark_stale_needs_review": True})
    assert r_recheck.status_code == 200 and r_recheck.json()["ok"] is True

    # Web UI Connect Info endpoint
    r_conn = client.get("/api/connect-info")
    assert r_conn.status_code == 200
    conn_data = r_conn.json()
    assert "portable-doc-harness" in conn_data["antigravity_json"]
    assert "get_harness_status" in conn_data["agent_prompt"]


def test_installer_verify_and_mcp_registration(env):
    import json
    import os
    import setup as harness_setup

    out_dir = harness_setup.generate_mcp_configs(env.cfg)
    report = harness_setup.verify_installation(env.cfg)
    assert report["ok"] is True, f"Verify failed: {report}"
    assert report["ocria_nano_ok"] is True
    assert report["embedder_dim"] == 384
    assert report["mcp_config_ok"] is True
    assert report["project_mcp_ok"] is True
    assert report["frontend_dist_ok"] is True
    assert (env.cfg.root_dir / ".mcp.json").is_file()
    assert (env.cfg.root_dir / ".cursor" / "mcp.json").is_file()
    assert (env.cfg.root_dir / ".vscode" / "mcp.json").is_file()
    for doc_file in ("AGENTS.md", "README.md", ".agents/rules/mcp-agent-protocol.md"):
        assert (REPO_ROOT / doc_file).is_file(), f"Missing doc file: {doc_file}"
    assert report["db_stats"]["tag_types"] >= 14

    # Offline _pull_ocria_nano on an empty cache dir must NOT pull from network or create model files
    empty_ocria = env.tmp_path / "empty_ocria_offline"
    prev_ocria_dir = os.environ.get("LITEPARSE_MODEL_DIR")
    try:
        with pytest.raises(RuntimeError):
            harness_setup._pull_ocria_nano(empty_ocria, offline=True)
        assert not (empty_ocria / "ocria-nano" / "manifest.json").exists()
    finally:
        if prev_ocria_dir is not None:
            os.environ["LITEPARSE_MODEL_DIR"] = prev_ocria_dir
        else:
            os.environ.pop("LITEPARSE_MODEL_DIR", None)

    # Test safe merge into existing MCP config (preserving existing servers and creating .bak)
    target_cfg = env.tmp_path / "client_mcp.json"
    target_cfg.write_text(
        json.dumps({"mcpServers": {"existing-tool": {"command": "echo", "args": ["hi"]}}}, indent=2),
        encoding="utf-8",
    )
    entry = json.loads((out_dir / "antigravity_mcp.json").read_text(encoding="utf-8"))["mcpServers"]["portable-doc-harness"]
    harness_setup.register_mcp_in_file(target_cfg, entry)

    merged = json.loads(target_cfg.read_text(encoding="utf-8"))
    assert "existing-tool" in merged["mcpServers"]
    assert "portable-doc-harness" in merged["mcpServers"]
    assert target_cfg.with_name("client_mcp.json.bak").exists()


def test_vlm_page_markdown_writeback_xls_rtf_quarantine_and_registry(env, monkeypatch: pytest.MonkeyPatch):
    import setup as harness_setup
    import io
    import json
    import xlwt

    client = TestClient(web_ui.app)

    # 1. VLM PDF page write-back via MCP & Web UI
    vlm_pdf = _make_sample_pdf(env.tmp_path / "vlm_wb.pdf", ["", "Second page text for OCR verification."])
    r_pdf = ingest_file(vlm_pdf, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    pdf_id = r_pdf["doc_id"]
    assert any(p["doc_id"] == pdf_id and p["page_num"] == 1 for p in env.db.list_needs_vlm_pages())

    transcribed_md = (
        "# Расшифрованная рукопись\n\n"
        "Договор № 888-VLM от 15.12.2026, ИНН 7707083893.\n\n"
        "| Артикул | Контрагент | Сумма |\n"
        "| --- | --- | --- |\n"
        "| VLM-01 | ООО Восход | 95000 |\n"
    )
    wb_res = mcp_server.update_page_markdown(pdf_id, 1, transcribed_md, clear_vlm_flag=True, actor="vlm_agent")
    assert wb_res["ok"] is True
    assert wb_res["tables_on_page"] == 1
    assert not any(p["doc_id"] == pdf_id and p["page_num"] == 1 for p in env.db.list_needs_vlm_pages())
    assert "888-VLM" in mcp_server.get_document_markdown(pdf_id)["markdown"]
    assert any(e["normalized_value"] == "vlm-01" for e in mcp_server.find_exact("VLM-01")["entity_matches"])
    assert any(t["tag_type"] == "counterparty" and t["value"] == "ООО Восход" for t in env.db.list_tags(doc_id=pdf_id, only_tables=True))

    # Also test Web UI page markdown update endpoint
    r_ui_pg = client.post(
        f"/api/documents/{pdf_id}/pages/2/markdown",
        json={"markdown_text": "Обновлённый текст второй страницы: КД-2026-15.", "clear_vlm_flag": True},
    )
    assert r_ui_pg.status_code == 200 and r_ui_pg.json()["ok"] is True

    # 2. Legacy .xls (2 sheets) & .rtf ingestion
    xls_path = env.tmp_path / "legacy_prices.xls"
    wb = xlwt.Workbook()
    sh1 = wb.add_sheet("Прайс")
    sh1.write(0, 0, "Артикул")
    sh1.write(0, 1, "Цена")
    sh1.write(1, 0, "LEG-100")
    sh1.write(1, 1, 12500)
    sh2 = wb.add_sheet("Поставщики")
    sh2.write(0, 0, "Контрагент")
    sh2.write(1, 0, "ЗАО СтарыйФормат")
    wb.save(str(xls_path))

    r_xls = ingest_file(xls_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert r_xls["status"] == "ingested"
    assert r_xls["page_count"] == 2
    assert r_xls["tables"] == 2
    xls_tags = env.db.list_tags(doc_id=r_xls["doc_id"], only_tables=True)
    assert any(t["tag_type"] == "sku" and t["value"] == "LEG-100" for t in xls_tags)
    assert any(t["tag_type"] == "counterparty" and t["value"] == "ЗАО СтарыйФормат" for t in xls_tags)

    rtf_path = env.tmp_path / "notice.rtf"
    rtf_path.write_text(
        r"{\rtf1\ansi {\pard Agreement 77-RTF from 15.12.2026 phone +7 (916) 444-55-66.\par}}",
        encoding="utf-8",
    )
    r_rtf = ingest_file(rtf_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert r_rtf["status"] == "ingested"
    assert any(t["tag_type"] == "phone" and t["normalized_value"] == "79164445566" for t in env.db.list_tags(doc_id=r_rtf["doc_id"]))

    # 3. Quarantine listing & retry via Web UI
    bad_file = env.cfg.inbox_dir / "fixable_later.xlsx"
    bad_file.write_bytes(b"CORRUPT_BYTES")
    r_q = ingest_file(bad_file, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=True)
    assert r_q["status"] == "quarantined"
    q_items = client.get("/api/quarantine").json()
    assert any(item["filename"] == "fixable_later.xlsx" for item in q_items)
    # Fix file bytes in quarantine and retry via Web UI endpoint
    _make_sample_xlsx(env.cfg.quarantine_dir / "fixable_later.xlsx")
    r_retry = client.post("/api/quarantine/retry", json={"filename": "fixable_later.xlsx", "password": ""})
    assert r_retry.status_code == 200 and r_retry.json()["status"] == "ingested"
    assert not any(item["filename"] == "fixable_later.xlsx" for item in client.get("/api/quarantine").json())

    # 4. Original file download, metadata edit, batch tag verify, by-example preview, CSV/XLSX registry, connect-register & eject
    r_orig = client.get(f"/api/documents/{pdf_id}/original")
    assert r_orig.status_code == 200 and len(r_orig.content) > 100

    r_meta = client.post(
        f"/api/documents/{pdf_id}/metadata",
        json={"topic": "Договоры", "summary": "Подтверждённый скан 888-VLM"},
    )
    assert r_meta.status_code == 200 and r_meta.json()["topic"] == "Договоры"

    r_vall = client.post(f"/api/documents/{pdf_id}/tags/verify-all")
    assert r_vall.status_code == 200 and r_vall.json()["verified_count"] >= 1

    r_prev = client.post("/api/tag-definitions/preview", json={"example": "КД-2026-15"})
    assert r_prev.status_code == 200
    prev_data = r_prev.json()
    assert prev_data["ok"] is True
    assert prev_data["match_count"] >= 1
    assert any(m["value"] == "КД-2026-15" for m in prev_data["sample_matches"])

    r_reg_csv = client.get("/api/export/registry.csv")
    assert r_reg_csv.status_code == 200
    assert "888-VLM" in r_reg_csv.text

    r_reg_xlsx = client.get("/api/export/registry.xlsx")
    assert r_reg_xlsx.status_code == 200
    wb_out = openpyxl.load_workbook(io.BytesIO(r_reg_xlsx.content))
    sheet_text = "\n".join(str(cell) for row in wb_out.active.iter_rows(values_only=True) for cell in row if cell is not None)
    assert "vlm_wb.pdf" in sheet_text

    custom_mcp_target = env.tmp_path / "ui_reg_mcp.json"
    monkeypatch.setattr(harness_setup, "client_mcp_paths", lambda: {"antigravity": custom_mcp_target})
    r_creg = client.post("/api/connect-register", json={"client": "antigravity", "target_file": str(custom_mcp_target)})
    assert r_creg.status_code == 200 and r_creg.json()["ok"] is True
    assert "portable-doc-harness" in json.loads(custom_mcp_target.read_text(encoding="utf-8"))["mcpServers"]

    r_bkp = client.post("/api/backup")
    assert r_bkp.status_code == 200 and r_bkp.json()["ok"] is True


def test_multi_inbox_autosort_intl_tags_and_obsidian_export(env):
    drop_dir = env.cfg.extra_inbox_dirs[0]
    assert drop_dir.is_dir()
    assert any((drop_dir / n).is_file() for n in ("_HOW_TO_UPLOAD.txt", "_КАК_ЗАГРУЖАТЬ.txt"))
    assert (drop_dir / "Госорганы_и_Справки").is_dir()

    # 1. File in root of INBOX_DROP_HERE -> keyword auto-sorting + international bureaucratic tags
    f_gov = drop_dir / "jobcenter_bescheid.txt"
    f_gov.write_text(
        "Jobcenter Bescheid\n"
        "BG-Nr: 12345BG0098765\n"
        "Steuer-ID: 86 095 742 719\n"
        "IBAN: DE89 3704 0044 0532 0130 00\n"
        "Regelsatz: 420 €, Nachzahlung: 442,50 €, Zuschuss: 500 Euro, Gesamt: 1.250,50 €\n"
        "Аванс: 120 000 руб., Доплата: 1500 ₽, Пошлина: € 99,90, Комиссия: $1,200.00\n",
        encoding="utf-8",
    )
    # 2. File inside subfolder INBOX_DROP_HERE/Кадры/ -> forced topic "Кадры" + shared IBAN & BG-Nr
    f_hr = drop_dir / "Кадры" / "bank_hr_note.txt"
    f_hr.write_text(
        "Справка для банка.\n"
        "BG-Nr: 12345BG0098765\n"
        "IBAN: DE89370400440532013000\n",
        encoding="utf-8",
    )

    st_before = mcp_server.get_harness_status()
    assert st_before["pending_inbox_files"] == 2
    assert st_before["auto_sort_by_keywords"] is True

    scan_res = mcp_server.scan_inboxes_now()
    assert scan_res["ok"] is True and scan_res["processed"] == 2
    assert not f_gov.exists() and not f_hr.exists()
    assert any((drop_dir / n).is_file() for n in ("_HOW_TO_UPLOAD.txt", "_КАК_ЗАГРУЖАТЬ.txt"))

    docs = {d.get("original_filename") or d["filename"]: d for d in mcp_server.list_documents(detail="standard")}
    assert docs["jobcenter_bescheid.txt"]["topic"] == "Госорганы_и_Справки"
    assert docs["jobcenter_bescheid.txt"]["quality_tier"] == "raw:no_llm"
    assert "Госорганы_и_Справки_jobcenter_bescheid.txt" in docs["jobcenter_bescheid.txt"]["filename"]
    assert (env.cfg.root_dir / docs["jobcenter_bescheid.txt"]["original_path"]).is_file()
    assert docs["bank_hr_note.txt"]["topic"] == "Кадры"

    gov_id = docs["jobcenter_bescheid.txt"]["doc_id"]
    hr_id = docs["bank_hr_note.txt"]["doc_id"]
    gov_tags = {(t["tag_type"], t["normalized_value"]) for t in env.db.list_tags(doc_id=gov_id)}
    assert ("iban", "de89370400440532013000") in gov_tags
    assert ("case_number", "12345bg0098765") in gov_tags
    assert ("tax_id_eu", "86095742719") in gov_tags
    for expected_amount in ("420", "442.50", "500", "1250.50", "120000", "1500", "99.90", "1200.00"):
        assert ("money", expected_amount) in gov_tags, f"Missing money tag {expected_amount} in {gov_tags}"

    rels = env.db.get_related_documents(gov_id)
    rel_types = {r["relation_type"] for r in rels if r["doc_id"] == hr_id}
    assert "shared_iban" in rel_types and "shared_case_number" in rel_types

    # 3. Export Obsidian vault (encrypted vault_bundle.enc by default; plain .md only when export_plain=True)
    obs_enc = mcp_server.export_obsidian_vault()
    assert obs_enc["ok"] is True and obs_enc["encrypted"] is True and obs_enc["documents_exported"] == 2
    vault_dir = Path(obs_enc["vault_dir"])
    assert (vault_dir / "vault_bundle.enc").is_file()
    assert not (vault_dir / "00_Index_Knowledge_Graph.md").exists()

    obs_res = mcp_server.export_obsidian_vault(export_plain=True)
    assert obs_res["ok"] is True and obs_res["documents_exported"] == 2
    assert (vault_dir / "00_Index_Knowledge_Graph.md").is_file()
    doc_notes = list((vault_dir / "Documents").glob("*.md"))
    assert len(doc_notes) == 2

    # 4. Web UI upload with explicit topic + /api/inbox/scan + /api/export/obsidian
    client = TestClient(web_ui.app)
    r_up = client.post(
        "/api/upload",
        files={"file": ("manual_topic.txt", b"Plain neutral body", "text/plain")},
        data={"topic": "Финансы"},
    )
    assert r_up.status_code == 200 and r_up.json()["topic"] == "Финансы"
    assert client.post("/api/inbox/scan").status_code == 200
    r_obs_ui = client.post("/api/export/obsidian?export_plain=true")
    assert r_obs_ui.status_code == 200 and r_obs_ui.json()["documents_exported"] == 3
    st_ui = client.get("/api/status").json()
    assert st_ui["stats"]["tag_types"] >= 21
    assert st_ui["pending_inbox_files"] == 0

    # Verify original file serving (?inline=1), nested subfolder + leaf filename mode
    r_orig = client.get(f"/api/documents/{gov_id}/original", params={"inline": 1})
    assert r_orig.status_code == 200 and b"Jobcenter Bescheid" in r_orig.content

    up_ext = mcp_server.update_document_analysis(
        gov_id,
        topic="Новые_дела/Налоги",
        summary="Проверенный Bescheid Jobcenter Berlin",
        doc_date="2026-09-01",
        canonical_name="Уведомление_Jobcenter",
        tags=[{"tag_type": "organization", "value": "Jobcenter Berlin"}],
    )
    assert up_ext["ok"] is True
    assert up_ext["topic"] == "Новые_дела/Налоги"
    assert up_ext["filename"] == "2026-09-01_Налоги_Уведомление_Jobcenter.txt"
    assert up_ext["tags_saved"] >= 1
    assert (env.cfg.root_dir / up_ext["archive_path"]).is_file()
    assert (env.cfg.archive_dir / "Новые_дела" / "Налоги").is_dir()
    assert "Новые_дела" in env.cfg.topic_categories
    assert any(f["path"] == "Новые_дела/Налоги" for f in env.db.list_folders_tree())

    # Real-time memory_save updates Obsidian encrypted bundle; explicit export_plain renders Memory/ and Entities/
    mem_res = mcp_server.memory_save(
        topic="Новые_дела/Налоги",
        fact="Пользователь подтвердил дедлайн подачи возражения до 2026-10-01.",
        doc_id=gov_id,
    )
    assert mem_res["ok"] is True
    assert mcp_server.export_obsidian_vault(export_plain=True)["ok"] is True
    assert list((vault_dir / "Memory").glob("*.md"))
    assert list((vault_dir / "Entities").glob("*.md"))

    # Two semantically close files -> semantic_similar created as 'proposed' (hidden in default graph, shown with include_proposed=True)
    sem_a = env.tmp_path / "sem_a.txt"
    sem_b = env.tmp_path / "sem_b.txt"
    sem_text = "Технический регламент обслуживания промышленного сервера резервного копирования PostgreSQL и мониторинга дисков NVMe."
    sem_a.write_text(sem_text + " Редакция А.", encoding="utf-8")
    sem_b.write_text(sem_text + " Редакция Б.", encoding="utf-8")
    res_sa = mcp_server.ingest_file_now(str(sem_a))
    res_sb = mcp_server.ingest_file_now(str(sem_b))
    assert any(
        r["relation_type"] == "semantic_similar" and r["doc_id"] == res_sa["doc_id"] and r["status"] == "proposed"
        for r in env.db.get_related_documents(res_sb["doc_id"], include_proposed=True)
    )

    r_reb = client.post("/api/relations/rebuild")
    assert r_reb.status_code == 200 and r_reb.json()["ok"] is True
    assert client.get("/api/connect-info").status_code == 200
    r_doc = client.get("/api/doctor")
    assert r_doc.status_code == 200 and r_doc.json()["ok"] is True and "mcp_clients" in r_doc.json()

    # Verify persistent structured logging in data/logs/harness.log and /api/logs
    log_file = env.cfg.logs_dir / "harness.log"
    assert log_file.is_file()
    log_text = log_file.read_text(encoding="utf-8")
    assert "stage:commit" in log_text and "obsidian_export_completed" in log_text
    r_logs = client.get("/api/logs", params={"file": "harness.log", "limit": 50})
    assert r_logs.status_code == 200 and len(r_logs.json()["lines"]) >= 3
    r_int = client.get("/api/integrity")
    assert r_int.status_code == 200
    integ = r_int.json()
    assert integ["ok"] is True and integ["missing_files"] == [] and integ["documents"] == 5

    # Default graph shows verified+auto only; include_proposed=true exposes semantic_similar drafts
    r_graph = client.get("/api/graph")
    assert r_graph.status_code == 200
    g = r_graph.json()
    assert g["node_count"] == 5 and g["edge_count"] >= 2
    g_types = {e["relation_type"] for e in g["edges"]}
    assert "shared_iban" in g_types and "shared_case_number" in g_types
    assert "semantic_similar" not in g_types

    r_graph_prop = client.get("/api/graph?include_proposed=true")
    assert r_graph_prop.status_code == 200
    assert "semantic_similar" in {e["relation_type"] for e in r_graph_prop.json()["edges"]}
    home_html = client.get("/").text
    assert "DocVault" in home_html and "/assets/" in home_html


def test_events_quick_notes_daily_brief_medical_tags_and_dhash_dedup(env):
    from datetime import date, timedelta

    # 1. Medical & everyday tag definitions (26 built-ins) + insurance_number extraction
    defs = {d["tag_type"]: d for d in env.db.list_tag_definitions()}
    for med_tag in ("doctor", "clinic", "medication", "address", "insurance_number"):
        assert med_tag in defs, f"Missing medical tag definition: {med_tag}"
    assert len(defs) >= 26

    # 2. Events, doctor visit, .ics calendar export, status update
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    ev_res = mcp_server.add_event(
        title="Визит к терапевту Dr. Müller",
        event_date=tomorrow,
        event_time="10:30",
        category="doctor",
        location="Praxis Berlin Mitte, Friedrichstr. 10",
        person_or_org="Dr. Müller",
        notes="Взять анализы крови и Versichertennummer",
    )
    assert ev_res["ok"] is True
    ev_id = ev_res["event"]["id"]
    upcoming = env.db.list_events(days_ahead=7, category="doctor", allow_local_only=True)
    assert any(e["id"] == ev_id for e in upcoming)

    client = TestClient(web_ui.app)
    r_ics = client.get("/api/events/calendar.ics")
    assert r_ics.status_code == 200
    assert "BEGIN:VCALENDAR" in r_ics.text and "BEGIN:VEVENT" in r_ics.text and "Dr. Müller" in r_ics.text

    # 3. Quick note without external file (Web UI) + insurance_number extraction
    qn = client.post(
        "/api/notes/quick",
        json={
            "title": "Приём у Dr. Müller",
            "content": "Versichertennummer: A123456789\nНазначение: курс витамина D3. Повторный визит завтра.",
            "topic": "Медицина/Врачи",
            "note_type": "doctor",
        },
    ).json()
    assert qn["ok"] is True and qn["doc_id"]
    client.post(f"/api/documents/{qn['doc_id']}/tags", json={"tag_type": "doctor", "value": "Dr. Müller"})
    qn_tags = {(t["tag_type"], t["normalized_value"]) for t in env.db.list_tags(doc_id=qn["doc_id"])}
    assert ("insurance_number", "a123456789") in qn_tags
    assert ("doctor", "dr. müller") in qn_tags

    r_qn_ui = client.post(
        "/api/notes/quick",
        json={"title": "Звонок в клинику", "content": "Запись подтверждена на 10:30", "topic": "Медицина/Врачи"},
    )
    assert r_qn_ui.status_code == 200 and r_qn_ui.json()["ok"] is True

    brief = mcp_server.get_daily_brief(days_ahead=7)
    assert any(e["id"] == ev_id for e in brief["upcoming_events"])
    assert client.get("/api/brief").status_code == 200

    assert client.post(f"/api/events/{ev_id}/status", json={"status": "done"}).status_code == 200
    assert not any(e["id"] == ev_id for e in env.db.list_events(days_ahead=7, status="planned", allow_local_only=True))

    # 4. Perceptual dHash near-duplicate scan linking (two different PNGs of the same document)
    img1 = Image.new("RGB", (600, 320), "white")
    d1 = ImageDraw.Draw(img1)
    d1.rectangle([30, 30, 560, 120], fill="black")
    d1.text((40, 160), "Rechnung Nr. 4412", fill="black")
    p1 = env.tmp_path / "scan_phone_1.png"
    img1.save(p1)

    img2 = img1.copy()
    img2.putpixel((5, 5), (250, 250, 250))  # tiny 1px change -> different SHA-256, identical visual dHash
    p2 = env.tmp_path / "scan_phone_2.png"
    img2.save(p2)

    res1 = ingest_file(p1, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    res2 = ingest_file(p2, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert res1["doc_id"] != res2["doc_id"]
    assert any(nd["doc_id"] == res1["doc_id"] for nd in res2["near_duplicates"])
    assert any(r["relation_type"] == "near_duplicate_scan" and r["doc_id"] == res1["doc_id"] for r in env.db.get_related_documents(res2["doc_id"], include_proposed=True))


def test_aes256_vault_encryption_and_free_originals(env, monkeypatch: pytest.MonkeyPatch):
    from src.crypto_vault import VaultKeyError, VaultSession, close_vault_sessions, is_encrypted_blob, resolve_runtime_db_path, seal_workspace

    client = TestClient(web_ui.app)

    for gh_file in (".gitignore", "LICENSE", ".github/dependabot.yml"):
        assert (REPO_ROOT / gh_file).is_file(), f"Missing GitHub readiness file: {gh_file}"

    secret = "TestMasterPassphrase_2026!"
    close_vault_sessions(seal=False)
    env.cfg.db_path.with_name(env.cfg.db_path.name + ".enc").unlink(missing_ok=True)
    monkeypatch.setenv("HARNESS_MASTER_KEY", secret)
    env.cfg.raw.setdefault("security", {})["encrypt_vault"] = True
    env.cfg.save()
    env.db = HarnessDB(resolve_runtime_db_path(env.cfg), embedding_dim=env.cfg.embedding_dimensions)
    monkeypatch.setattr(mcp_server, "_DB", env.db)

    # Ingest a document while encrypt_vault=True
    src = env.tmp_path / "secret_contract.txt"
    src.write_text("Секретный договор № 9988/2026.\nИНН 7707083893\nСумма 500 €.", encoding="utf-8")
    res = ingest_file(src, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    doc_id = res["doc_id"]

    # Originals & sorted archive copy must remain plain & readable
    arch_file = env.cfg.root_dir / res["archive_path"]
    orig_file = env.cfg.root_dir / res["original_path"]
    assert arch_file.is_file() and "Секретный договор" in arch_file.read_text(encoding="utf-8")
    assert orig_file.is_file() and "Секретный договор" in orig_file.read_text(encoding="utf-8")

    # Parsed .md / .json and Obsidian vault must be encrypted (no plain .md left)
    plain_md = env.cfg.parsed_dir / f"{doc_id}.md"
    enc_md = env.cfg.parsed_dir / f"{doc_id}.md.enc"
    assert not plain_md.exists() and enc_md.is_file()
    assert is_encrypted_blob(enc_md.read_bytes())

    bundle_enc = env.cfg.obsidian_export_dir / "vault_bundle.enc"
    assert bundle_enc.is_file() and is_encrypted_blob(bundle_enc.read_bytes())
    assert list(env.cfg.obsidian_export_dir.rglob("*.md")) == []

    # MCP get_document_markdown must transparently decrypt with HARNESS_MASTER_KEY
    md_res = mcp_server.get_document_markdown(doc_id)
    assert md_res["ok"] is True and "Секретный договор" in md_res["markdown"]

    # Encrypted backup check
    b_res = client.post("/api/backup").json()
    assert b_res["ok"] is True and b_res["encrypted"] is True
    assert b_res["backup_path"].endswith(".db.enc")
    assert is_encrypted_blob(Path(b_res["backup_path"]).read_bytes())

    # Seal workspace DB -> harness.db removed, harness.db.enc created
    seal_res = seal_workspace(env.cfg, secret)
    assert seal_res["ok"] is True and seal_res["db_sealed"] is True
    assert not env.cfg.db_path.exists()
    assert env.cfg.db_path.with_name("harness.db.enc").is_file()

    # Wrong or missing key must raise VaultKeyError
    with pytest.raises(VaultKeyError):
        VaultSession(env.cfg.db_path, "WrongPassphrase!")
    with pytest.raises(VaultKeyError):
        VaultSession(env.cfg.db_path, "")

    # Valid key restores full DB state in isolated VaultSession + live MCP & Web UI runtime
    vs = VaultSession(env.cfg.db_path, secret)
    try:
        restored_db = HarnessDB(vs.runtime_db_path, embedding_dim=env.cfg.embedding_dimensions)
        assert restored_db.get_document_passport(doc_id)["original_filename"] == "secret_contract.txt"
        assert len(restored_db.find_exact("7707083893")["entity_matches"]) >= 1
        seal_back = vs.seal(backups_dir=env.cfg.backups_dir, keep_count=2)
        assert seal_back["ok"] is True and Path(seal_back["backup_enc"]).is_file()
    finally:
        vs.cleanup()

    # Live MCP & Web UI runtime test with encrypted harness.db.enc (no plain harness.db on disk)
    close_vault_sessions(seal=False)
    monkeypatch.setattr(mcp_server, "_DB", None)
    monkeypatch.setattr(mcp_server, "_CFG", None)
    try:
        monkeypatch.setenv("HARNESS_MASTER_KEY", "WrongPassphrase!")
        st_bad = mcp_server.get_harness_status()
        assert st_bad.get("ok") is False and st_bad.get("vault_locked") is True

        monkeypatch.setenv("HARNESS_MASTER_KEY", secret)
        st_enc = mcp_server.get_harness_status()
        assert st_enc["stats"]["documents"] == 1
        assert mcp_server.get_document_passport(doc_id)["original_filename"] == "secret_contract.txt"
        assert not env.cfg.db_path.exists()

        client = TestClient(web_ui.app)
        r_st = client.get("/api/status")
        assert r_st.status_code == 200 and r_st.json()["stats"]["documents"] == 1
        assert not env.cfg.db_path.exists()
    finally:
        close_vault_sessions(seal=False)
        monkeypatch.setattr(mcp_server, "_DB", None)
        monkeypatch.setattr(mcp_server, "_CFG", None)


def test_parent_child_chunks_reranker_multilingual_dates_and_ttl(env, monkeypatch: pytest.MonkeyPatch):
    from datetime import date, timedelta
    import time
    from src.model_lifecycle import TTLLazyModel
    from src.parser import normalize_multilingual_date
    from src.reranker import LocalReranker

    # 1. Multilingual date normalization (RU / DE / EN -> YYYY-MM-DD)
    assert normalize_multilingual_date("15 мая 2026") == "2026-05-15"
    assert normalize_multilingual_date("3. März 2026") == "2026-03-03"
    assert normalize_multilingual_date("May 15, 2026") == "2026-05-15"
    assert normalize_multilingual_date("2026-12-01") == "2026-12-01"

    # 2. Direct .ics calendar ingestion -> auto events + doc_type="calendar"
    future_date = (date.today() + timedelta(days=3)).isoformat()
    d_ics = future_date.replace("-", "")
    ics_file = env.tmp_path / "doctor_visit.ics"
    ics_file.write_text(
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "BEGIN:VEVENT\r\n"
        f"DTSTART:{d_ics}T113000\r\n"
        "SUMMARY:Приём у кардиолога Dr. Weber\r\n"
        "LOCATION:Charité Berlin\r\n"
        "ORGANIZER:mailto:praxis@charite.de\r\n"
        "DESCRIPTION:Взять ЭКГ от 3. März 2026\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n",
        encoding="utf-8",
    )
    res_ics = ingest_file(ics_file, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert res_ics["status"] == "ingested"
    assert env.db.get_document_passport(res_ics["doc_id"])["doc_type"] == "calendar"
    assert any("Dr. Weber" in e["title"] for e in env.db.list_events(days_ahead=14, allow_local_only=True))

    # 3. Direct .eml & fallback .msg email headers indexed (sender / recipient / subject)
    eml_file = _make_sample_eml(
        env.tmp_path / "notice.eml",
        "info.txt",
        b"Billing attachment",
        subject="Invoice INV-2026-777",
        body="Please confirm billing details before May 15, 2026.",
    )
    res_eml = ingest_file(eml_file, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    p_eml = env.db.get_document_passport(res_eml["doc_id"])
    assert p_eml["doc_type"] == "email" and "INV-2026-777" in p_eml["subject"]
    assert any(m["doc_id"] == res_eml["doc_id"] for m in mcp_server.find_exact("INV-2026-777")["text_matches"])

    msg_file = env.tmp_path / "outlook_fallback.msg"
    msg_payload = "From: hr@acme-corp.de\nTo: user@example.com\nSubject: Contract Offer 991\nDate: 15.05.2026\nBody text."
    msg_file.write_bytes(msg_payload.encode("utf-16-le"))
    res_msg = ingest_file(msg_file, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert env.db.get_document_passport(res_msg["doc_id"])["doc_type"] == "email"

    # 4. Parent-Child chunks + contextual headers + search_documents with CrossEncoder reranker
    long_doc = env.tmp_path / "long_parent_child.txt"
    long_text = (
        ("Общая вводная информация о проекте оборудования.\n" * 35)
        + "\nКритическая спецификация турбины ТГ-900 и давление 42 бар.\n"
        + ("Заключительные примечания по логистике.\n" * 20)
    )
    long_doc.write_text(long_text, encoding="utf-8")
    res_long = ingest_file(long_doc, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert env.db.get_stats()["chunks"] >= 2

    fake_reranker = LocalReranker(enabled=True, backend="fastembed")

    def _fake_score(query: str, docs: list[str]) -> list[float]:
        return [1.0 if ("ТГ-900" in d or "турбины" in d) else 0.05 for d in docs]

    monkeypatch.setattr(fake_reranker, "_score_fastembed", _fake_score)
    monkeypatch.setattr(mcp_server, "_RERANKER", fake_reranker)
    hits = mcp_server.search_documents("давление турбины ТГ-900", limit=5, use_reranker=True, detail="full")
    assert hits and hits[0]["doc_id"] == res_long["doc_id"]
    assert hits[0].get("reranked") is True
    assert "parent_text" in hits[0] and "Критическая спецификация турбины" in hits[0]["parent_text"]
    assert "header" in hits[0] and "Файл:" in hits[0]["header"]

    # 5. TTLLazyModel lazy load + auto-unload
    unloaded_calls = {"loaded": 0}

    def _loader():
        unloaded_calls["loaded"] += 1
        return object()

    lazy = TTLLazyModel("test_dummy_ttl", _loader, ttl_seconds=0.05)
    assert lazy.is_loaded is False
    _ = lazy.get()
    assert lazy.is_loaded is True and unloaded_calls["loaded"] == 1
    time.sleep(0.08)
    assert lazy.unload_if_idle() is True
    assert lazy.is_loaded is False


def test_find_by_date_graph_context_wikilinks_and_on_demand_page_image(env):
    # Chain A <-> B (via Obsidian [[wikilink]]) <-> C (via shared ИНН)
    doc_a = env.tmp_path / "contract_alpha.txt"
    doc_a.write_text("Контракт Альфа от 2026-07-10.\nИНН 7707083893", encoding="utf-8")
    res_a = ingest_file(doc_a, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)

    doc_b = env.tmp_path / "obsidian_note_b.md"
    doc_b.write_text(
        "---\n"
        "date: 2026-07-10\n"
        "topic: Договоры\n"
        "---\n"
        "# Заметка по контракту\n"
        "См. [[contract_alpha]] и обсуждение от 15 мая 2026.\n",
        encoding="utf-8",
    )
    res_b = ingest_file(doc_b, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)

    doc_c = env.tmp_path / "invoice_c.txt"
    doc_c.write_text("Счёт № 88 от 15.05.2026.\nИНН 7707083893\nСумма 900 €.", encoding="utf-8")
    res_c = ingest_file(doc_c, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)

    # find_by_date finds documents & date mentions across multilingual dates
    by_d = mcp_server.find_by_date(exact_date="2026-05-15")
    hit_ids = {d["doc_id"] for d in by_d["documents"]} | {m["doc_id"] for m in by_d["date_mentions"]}
    assert res_b["doc_id"] in hit_ids and res_c["doc_id"] in hit_ids

    # get_graph_context traverses B -> A (wikilink) -> C (shared_inn) within depth=2
    ctx = mcp_server.get_graph_context(res_b["doc_id"], depth=2)
    assert ctx["ok"] is True
    node_ids = {n["doc_id"] for n in ctx["nodes"]}
    edge_types = {e["relation_type"] for e in ctx["edges"]}
    assert res_a["doc_id"] in node_ids and res_c["doc_id"] in node_ids
    assert "wikilink" in edge_types and "shared_inn" in edge_types

    # get_page_image renders any normal PDF page on demand via pypdfium2
    norm_pdf = _make_sample_pdf(
        env.tmp_path / "regular_two_pages.pdf",
        [
            "Page 1 regular readable text with enough characters for OCRia-nano.",
            "Page 2 regular readable text with enough characters for OCRia-nano.",
        ],
    )
    res_pdf = ingest_file(norm_pdf, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    img_res = mcp_server.get_page_image(res_pdf["doc_id"], page_num=2)
    assert img_res["ok"] is True and Path(img_res["image_path"]).is_file()


def test_two_zone_encrypted_core_and_open_originals(env):
    from datetime import date, timedelta
    from src.crypto_vault import is_encrypted_blob, seal_active_vault_session

    client = TestClient(web_ui.app)
    drop_dir = env.cfg.extra_inbox_dirs[0]
    assert drop_dir.is_dir()
    assert any((drop_dir / n).is_file() for n in ("_HOW_TO_UPLOAD.txt", "_КАК_ЗАГРУЖАТЬ.txt"))
    assert not (drop_dir / "_PRIVATE").exists()
    assert mcp_server.get_harness_status()["pending_inbox_files"] == 0

    # 1. Nested subfolder drop in INBOX_DROP_HERE/Письма/Jobcenter/ -> archived to data/archive/Письма/Jobcenter/
    nested_inbox = drop_dir / "Письма" / "Jobcenter"
    nested_inbox.mkdir(parents=True, exist_ok=True)
    doc_f = nested_inbox / "bescheid_2026.txt"
    doc_f.write_text("Уведомление Jobcenter BG-Nr: 555666BG777 от 2026-07-15. Контакт +7 (901) 777-88-99.", encoding="utf-8")

    scan_res = mcp_server.scan_inboxes_now()
    assert scan_res["processed"] == 1
    assert not doc_f.exists()
    # Temporary nested folder inside INBOX_DROP_HERE must be cleaned automatically after ingestion
    assert not nested_inbox.exists()

    docs = env.db.list_documents(topic="Письма", include_subfolders=True)
    assert len(docs) == 1
    did = docs[0]["doc_id"]
    assert docs[0]["topic"] == "Письма/Jobcenter"

    # 2. Verify TWO storage zones: open data/archive/ & data/originals/, encrypted core in data/db/, data/parsed/, data/obsidian_vault/
    arch_file = env.cfg.root_dir / docs[0]["archive_path"]
    orig_file = env.cfg.root_dir / docs[0]["original_path"]
    assert arch_file.is_file() and orig_file.is_file()
    assert not is_encrypted_blob(arch_file.read_bytes())
    assert not is_encrypted_blob(orig_file.read_bytes())

    seal_active_vault_session(env.cfg)
    assert (env.cfg.db_path.with_name(env.cfg.db_path.name + ".enc")).is_file()
    assert not env.cfg.db_path.exists()
    assert (env.cfg.parsed_dir / f"{did}.md.enc").is_file()
    assert not (env.cfg.parsed_dir / f"{did}.md").exists()
    assert (env.cfg.parsed_dir / f"{did}.json.enc").is_file()
    assert not (env.cfg.parsed_dir / f"{did}.json").exists()

    # Spotlight / Windows Search exclusion markers
    for core_dir in (env.cfg.db_path.parent, env.cfg.parsed_dir, env.cfg.obsidian_export_dir, env.cfg.backups_dir, env.cfg.logs_dir):
        assert (core_dir / ".metadata_never_index").is_file()

    # MCP exposes unlocked archive & memory cleanly alongside cloud notice
    st_mcp = mcp_server.get_harness_status()
    assert st_mcp["encrypt_vault"] is True and st_mcp["vault_locked"] is False
    notice_low = st_mcp["mcp_data_notice"].lower()
    assert ("облачной" in notice_low) or ("cloud" in notice_low)
    assert mcp_server.find_exact("555666BG777")["entity_matches"]

    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    assert mcp_server.memory_save(topic="Письма/Jobcenter", fact="Проверить BG-Nr 555666BG777", doc_id=did)["ok"] is True
    assert mcp_server.add_event(title="Срок ответа", event_date=tomorrow, doc_id=did)["ok"] is True

    # Default obsidian export is encrypted vault_bundle.enc; plain .md exported only when export_plain=True
    obs = mcp_server.export_obsidian_vault()
    assert obs["encrypted"] is True and obs["documents_exported"] == 1
    assert (Path(obs["vault_dir"]) / "vault_bundle.enc").is_file()
    assert not list(Path(obs["vault_dir"]).rglob("*.md"))
    assert client.get("/api/integrity").json()["ok"] is True


def test_mcp_evidence_links_and_webui_deeplink(env):
    from datetime import date, timedelta

    client = TestClient(web_ui.app)
    pdf_path = _make_sample_pdf(
        env.tmp_path / "evidence_contract.pdf",
        ["Contract 500-EV dated 2026-08-01 INN 7707083893 amount 1000 EUR.", ""],
    )
    res_pdf = ingest_file(pdf_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    pdf_id = res_pdf["doc_id"]

    docx_path = _make_sample_docx(env.tmp_path / "evidence_spec.docx")
    res_docx = ingest_file(docx_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    docx_id = res_docx["doc_id"]

    ev_date = (date.today() + timedelta(days=2)).isoformat()
    mcp_server.add_event(title="Сверка по договору", event_date=ev_date, doc_id=docx_id, notes="Проверить счёт")
    mcp_server.memory_save(topic="Договоры", fact="Подтверждён договор 500-EV на сумму 1000 EUR.", doc_id=pdf_id)

    def _assert_ev(ev: dict, expected_doc: str, *, visual: bool | None = None) -> None:
        assert ev["doc_id"] == expected_doc
        assert ev["filename"]
        assert ev["original_filename"]
        assert ev["page_num"] >= 1
        assert ev["archive_uri"].startswith("file://")
        assert ev["original_uri"].startswith("file://")
        assert f"/?doc={expected_doc}&page=" in ev["web_ui_url"]
        if visual is True:
            assert "get_page_image(" in ev["verify_tool"]
        elif visual is False:
            assert "get_document_markdown(" in ev["verify_tool"]

    # Check both compact default (ev) and full evidence modes
    passport_cmp = mcp_server.get_document_passport(pdf_id)
    assert passport_cmp["ev"]["d"] == pdf_id and passport_cmp["ev"]["u"] == f"/?doc={pdf_id}&page=1"

    passport_pdf = mcp_server.get_document_passport(pdf_id, detail="full")
    _assert_ev(passport_pdf["evidence"], pdf_id, visual=True)

    ex_hits = mcp_server.find_exact("7707083893", detail="full")
    assert ex_hits["entity_matches"]
    _assert_ev(ex_hits["entity_matches"][0]["evidence"], ex_hits["entity_matches"][0]["doc_id"])

    s_docs = mcp_server.search_documents("оборудование Сервер договор", limit=5, detail="full")
    assert s_docs and "evidence" in s_docs[0]
    _assert_ev(s_docs[0]["evidence"], s_docs[0]["doc_id"])

    s_hyb = mcp_server.search_documents("Contract 500-EV", limit=5, use_reranker=False, detail="full")
    assert s_hyb and "evidence" in s_hyb[0]

    by_d = mcp_server.find_by_date(exact_date="2026-08-01", detail="full")
    assert by_d["documents"] and "evidence" in by_d["documents"][0]
    assert by_d["date_mentions"] and "evidence" in by_d["date_mentions"][0]

    gctx = mcp_server.get_graph_context(docx_id, depth=1, detail="full")
    _assert_ev(gctx["center"]["evidence"], docx_id, visual=False)
    assert all("evidence" in n for n in gctx["nodes"])
    assert gctx["events"] and "evidence" in gctx["events"][0]

    tbls = mcp_server.get_document_tables(docx_id, detail="full")
    assert tbls and tbls[0]["evidence"]["table_idx"] >= 1
    _assert_ev(tbls[0]["evidence"], docx_id, visual=False)

    md_pages = mcp_server.get_document_markdown(docx_id, start_page=1, end_page=2, detail="full")
    assert md_pages["pages"] and "evidence" in md_pages["pages"][0]
    mems = mcp_server.memory_search("500-EV", detail="full")
    assert mems and mems[0]["evidence"]["doc_id"] == pdf_id
    evs = mcp_server.get_daily_brief(days_ahead=14, detail="full")["upcoming_events"]
    assert any(e.get("evidence", {}).get("doc_id") == docx_id for e in evs)

    # Built React Web UI check + encrypted PNG render & non-VLM screenshot pruning
    home_html = client.get("/").text
    assert "DocVault" in home_html and "/assets/" in home_html

    r_ren = client.get(f"/api/documents/{pdf_id}/pages/1/render")
    assert r_ren.status_code == 200 and r_ren.headers["content-type"] == "image/png"
    p1_enc = env.cfg.parsed_dir / f"{pdf_id}_p1.png.enc"
    p2_enc = env.cfg.parsed_dir / f"{pdf_id}_p2.png.enc"
    assert p1_enc.is_file() and p2_enc.is_file()
    assert not (env.cfg.parsed_dir / f"{pdf_id}_p1.png").exists()

    r_prune = client.post("/api/maintenance/prune-screenshots")
    assert r_prune.status_code == 200
    pr = r_prune.json()
    assert pr["ok"] is True and pr["deleted_files"] >= 1 and pr["kept_vlm_screenshots"] >= 1
    assert not p1_enc.exists() and p2_enc.is_file()
    assert client.get("/api/integrity").json()["ok"] is True


def test_vault_session_concurrent_refresh_and_lock(env, monkeypatch: pytest.MonkeyPatch):
    from src.crypto_vault import VaultSession, close_vault_sessions, resolve_runtime_db_path, seal_workspace

    secret = "MultiProcVaultKey_2026!"
    close_vault_sessions(seal=False)
    env.cfg.db_path.with_name(env.cfg.db_path.name + ".enc").unlink(missing_ok=True)
    monkeypatch.setenv("HARNESS_MASTER_KEY", secret)
    env.cfg.raw.setdefault("security", {})["encrypt_vault"] = True
    env.cfg.save()
    _ = HarnessDB(resolve_runtime_db_path(env.cfg), embedding_dim=env.cfg.embedding_dimensions)

    assert seal_workspace(env.cfg, secret)["ok"] is True
    assert not env.cfg.db_path.exists()

    sess_a = VaultSession(env.cfg.db_path, secret)
    sess_b = VaultSession(env.cfg.db_path, secret)
    sess_ro = VaultSession(env.cfg.db_path, secret)
    try:
        # Process A writes event/memory 1 and seals
        db_a = HarnessDB(sess_a.runtime_db_path, embedding_dim=env.cfg.embedding_dimensions)
        db_a.memory_save(topic="Sync", fact="Record from session A", author_agent="agent_a")
        sess_a.seal()

        # Process B hasn't refreshed yet -> refreshes -> sees A's write -> adds write B -> seals
        assert sess_b.refresh_if_changed() is True
        db_b = HarnessDB(sess_b.runtime_db_path, embedding_dim=env.cfg.embedding_dimensions)
        assert any("Record from session A" in m["fact"] for m in db_b.memory_search("Record from session A"))
        db_b.memory_save(topic="Sync", fact="Record from session B", author_agent="agent_b")
        sess_b.seal()

        # Read-only session C closing (force=False) must skip sealing and NOT overwrite session B's write
        _ = HarnessDB(sess_ro.runtime_db_path, embedding_dim=env.cfg.embedding_dimensions).get_stats()
        ro_res = sess_ro.seal(force=False)
        assert ro_res["skipped_unchanged"] is True

        # Session A refreshes and sees BOTH records
        assert sess_a.refresh_if_changed() is True
        facts = {m["fact"] for m in db_a.memory_search("", limit=20)}
        assert "Record from session A" in facts
        assert "Record from session B" in facts
    finally:
        sess_a.cleanup()
        sess_b.cleanup()
        sess_ro.cleanup()


def test_ingest_sensitive_path_guard_and_mcp_unregister(env, monkeypatch: pytest.MonkeyPatch):
    import json
    import setup as harness_setup

    for dangerous in (
        "~/.ssh/id_rsa",
        "/etc/passwd",
        str(env.tmp_path / ".env"),
        str(env.tmp_path / "mcp_config.json"),
        str(env.cfg.archive_dir / "internal.txt"),
    ):
        res = mcp_server.ingest_file_now(dangerous)
        assert res["ok"] is False and res["status"] == "blocked"

    out_dir = harness_setup.generate_mcp_configs(env.cfg)
    assert not (out_dir / "offline_local_mcp.json").exists()
    cursor_cfg = json.loads((out_dir / "cursor_mcp.json").read_text(encoding="utf-8"))
    assert cursor_cfg["mcpServers"]["portable-doc-harness"]["args"] == ["-m", "src.mcp_server"]

    target = env.tmp_path / "global_client_mcp.json"
    target.write_text(json.dumps({"mcpServers": {"keep-me": {"command": "echo"}}}, indent=2), encoding="utf-8")
    entry = cursor_cfg["mcpServers"]["portable-doc-harness"]
    harness_setup.register_mcp_in_file(target, entry)
    assert "portable-doc-harness" in json.loads(target.read_text(encoding="utf-8"))["mcpServers"]

    assert harness_setup.unregister_mcp_in_file(target) is True
    after = json.loads(target.read_text(encoding="utf-8"))["mcpServers"]
    assert "portable-doc-harness" not in after and "keep-me" in after
    assert harness_setup.unregister_mcp_in_file(target) is False

    client = TestClient(web_ui.app)
    monkeypatch.setattr(harness_setup, "client_mcp_paths", lambda: {"antigravity": target})
    harness_setup.register_mcp_in_file(target, entry)
    # Arbitrary path outside allowlist must be blocked with 403
    r_bad_reg = client.post("/api/connect-register", json={"client": "antigravity", "target_file": str(env.tmp_path / "evil.json")})
    assert r_bad_reg.status_code == 403
    r_unreg = client.post("/api/connect-unregister", json={"client": "antigravity", "target_file": str(target)})
    assert r_unreg.status_code == 200 and r_unreg.json()["removed"] is True

    doc_rep = harness_setup.run_doctor(env.cfg)
    assert doc_rep["ok"] is True
    assert "global_mcp_registered" in doc_rep and "latest_backup" in doc_rep


def test_docvault_ui_memory_crud_and_date_search(env):
    import re
    from fastapi.testclient import TestClient
    from src import web_ui
    from src.ingest import ingest_file

    client = TestClient(web_ui.app)

    # 1. Built React app HTML + static /assets/* bundle + /favicon.ico
    r_html = client.get("/")
    assert r_html.status_code == 200
    assert client.get("/favicon.ico").status_code == 200
    html = r_html.text
    assert "DocVault" in html
    assets = re.findall(r'(/assets/[^"\']+)', html)
    assert assets, "built React frontend/dist assets missing"
    for asset_url in assets:
        r_asset = client.get(asset_url)
        assert r_asset.status_code == 200, f"failed to serve {asset_url}"

    # 2. Seed two docs in different folders
    std_file = env.tmp_path / "contract_std.txt"
    std_file.write_text("Договор № DV-100 от 2026-05-10 на сумму 1200 EUR.", encoding="utf-8")
    res_std = ingest_file(std_file, env.cfg, env.db, env.parser, env.embedder, forced_topic="Договоры")
    std_id = res_std["doc_id"]

    med_file = env.tmp_path / "blood_med.txt"
    med_file.write_text("Результаты анализа крови от 2026-06-15. Врач: Dr. Weber.", encoding="utf-8")
    res_med = ingest_file(med_file, env.cfg, env.db, env.parser, env.embedder, forced_topic="Медицина")
    med_id = res_med["doc_id"]

    # 3. Folder filter via API
    r_docs_med = client.get("/api/documents?topic=Медицина")
    assert r_docs_med.status_code == 200
    med_ids = [d["doc_id"] for d in r_docs_med.json()]
    assert med_id in med_ids and std_id not in med_ids

    # 4. Memory CRUD with doc_id link
    r_mem_create = client.post(
        "/api/memory",
        json={"topic": "Медицина", "fact": "Витамин D ниже нормы", "doc_id": med_id},
    )
    assert r_mem_create.status_code == 200
    mem_id = r_mem_create.json()["memory_id"]

    r_mem_list = client.get("/api/memory")
    assert r_mem_list.status_code == 200
    assert any(m["id"] == mem_id and m["doc_id"] == med_id for m in r_mem_list.json())

    r_mem_upd = client.post(
        f"/api/memory/{mem_id}",
        json={"topic": "Медицина", "fact": "Витамин D нормализован"},
    )
    assert r_mem_upd.status_code == 200 and r_mem_upd.json()["ok"] is True
    assert any(m["id"] == mem_id and "нормализован" in m["fact"] for m in client.get("/api/memory").json())

    # 5. Events + Quick note + MCP find_by_date
    r_evt = client.post(
        "/api/events",
        json={"title": "Контроль анализов", "event_date": "2026-07-01", "doc_id": med_id},
    )
    assert r_evt.status_code == 200

    r_note = client.post(
        "/api/notes/quick",
        json={"title": "Заметка врача", "content": "Запись на приём 2026-07-02", "topic": "Медицина"},
    )
    assert r_note.status_code == 200 and r_note.json()["ok"] is True

    r_evts = client.get("/api/events?include_past=true")
    assert r_evts.status_code == 200
    assert any(e["title"] == "Контроль анализов" and e["doc_id"] == med_id for e in r_evts.json())

    # 6. Document detail cross-links (relations, memories, events) & Graph counts
    r_detail = client.get(f"/api/documents/{med_id}")
    assert r_detail.status_code == 200
    detail = r_detail.json()
    assert "relations" in detail and "memories" in detail and "events" in detail
    assert any(m["id"] == mem_id for m in detail["memories"])
    assert any(e["title"] == "Контроль анализов" for e in detail["events"])

    r_graph = client.get("/api/graph")
    assert r_graph.status_code == 200
    med_node = next(n for n in r_graph.json()["nodes"] if n["id"] == med_id)
    assert med_node["memory_count"] >= 1 and med_node["event_count"] >= 1

    # 7. Memory delete
    r_del = client.delete(f"/api/memory/{mem_id}")
    assert r_del.status_code == 200 and r_del.json()["ok"] is True
    assert all(m["id"] != mem_id for m in client.get("/api/memory").json())


def test_migrations_multilayer_graph_todos_notebooks_downloads_and_legacy_docs(env):
    import io
    import zipfile as _zf

    # 1. Verify PRAGMA user_version == 6 & folders/todos/notebooks/intake_log tables exist
    with env.db._connect() as conn:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 6
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {"todo_items", "notebooks", "folders", "intake_log"} <= tables

    # 2. Parse synthetic .odt + legacy .doc
    odt_path = env.tmp_path / "contract_partner.odt"
    content_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
        'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0">'
        '<office:body><office:text>'
        '<text:h text:outline-level="1">Договор поставки № ODT-99</text:h>'
        '<text:p>Контрагент ООО «Омега» ИНН 7707083893 телефон +7 (999) 555-44-33.</text:p>'
        '<table:table><table:table-row>'
        '<table:table-cell><text:p>Артикул</text:p></table:table-cell>'
        '<table:table-cell><text:p>Сумма</text:p></table:table-cell>'
        '</table:table-row><table:table-row>'
        '<table:table-cell><text:p>SKU-ODT-7</text:p></table:table-cell>'
        '<table:table-cell><text:p>45 000 руб.</text:p></table:table-cell>'
        '</table:table-row></table:table>'
        '</office:text></office:body></office:document-content>'
    )
    with _zf.ZipFile(odt_path, "w") as zf:
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        zf.writestr("content.xml", content_xml)

    doc_legacy_path = env.tmp_path / "partner_memo.doc"
    doc_legacy_path.write_text(
        r"{\rtf1\ansi\deff0 Памятка по контрагенту ООО «Омега» ИНН 7707083893 от 20.05.2026.}",
        encoding="utf-8",
    )

    r_odt = ingest_file(odt_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    r_doc = ingest_file(doc_legacy_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert r_odt["status"] == "ingested" and r_doc["status"] == "ingested"
    odt_id, doc_legacy_id = r_odt["doc_id"], r_doc["doc_id"]

    # 3. Verify unique_relations == get_graph_data edge_count (no double-counting) and multi-layer graph
    stats = env.db.get_stats()
    g_base = env.db.get_graph_data()
    assert stats["unique_relations"] == g_base["edge_count"]
    assert stats["relations"] >= stats["unique_relations"]

    g_layers = env.db.get_graph_data(include_entities=True, include_topics=True, hide_semantic=True)
    assert g_layers["entity_node_count"] >= 1
    assert g_layers["topic_node_count"] >= 1
    assert all(e["relation_type"] != "semantic_similar" for e in g_layers["edges"])

    # 4. Todos & Notebooks CRUD via REST API and MCP
    client = TestClient(web_ui.app)
    r_td = client.post("/api/todos", json={"title": "Проверить счёт SKU-ODT-7", "priority": "high", "doc_id": odt_id})
    assert r_td.status_code == 200 and r_td.json()["ok"] is True
    todo_id = r_td.json()["todo"]["id"]

    r_nb = client.post("/api/notebooks", json={"title": "Сводка Омега", "content": "# Итоги\nПервый пункт", "doc_id": odt_id})
    assert r_nb.status_code == 200 and r_nb.json()["ok"] is True
    nb_id = r_nb.json()["notebook"]["id"]

    mcp_todos = mcp_server.manage_todos(action="list")
    assert any(t["id"] == todo_id for t in mcp_todos["todos"])
    assert mcp_server.manage_todos(action="toggle", todo_id=todo_id)["todo"]["done"] == 1

    mcp_nb_upd = mcp_server.manage_notebooks(action="save", notebook_id=nb_id, content="Дополнение от агента", append=True)
    assert mcp_nb_upd["ok"] is True and "Первый пункт" in mcp_nb_upd["notebook"]["content"] and "Дополнение от агента" in mcp_nb_upd["notebook"]["content"]

    r_pass = client.get(f"/api/documents/{odt_id}")
    assert r_pass.status_code == 200
    pdata = r_pass.json()
    assert pdata["analysis_stages"]["tables_extracted"] >= 1
    assert any(t["id"] == todo_id for t in pdata["todos"])

    # 5. Single & batch ZIP downloads + system update/reanalyze endpoints
    r_dl_orig = client.get(f"/api/documents/{odt_id}/download?kind=original")
    assert r_dl_orig.status_code == 200 and "attachment" in r_dl_orig.headers.get("content-disposition", "")
    r_dl_md = client.get(f"/api/documents/{odt_id}/download?kind=markdown")
    assert r_dl_md.status_code == 200 and "SKU-ODT-7" in r_dl_md.text
    r_zip = client.post("/api/documents/download-zip", json={"doc_ids": [odt_id, doc_legacy_id], "include_markdown": True})
    assert r_zip.status_code == 200
    with _zf.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
        assert len(zf.namelist()) >= 4

    r_upd_chk = client.get("/api/system/update-check")
    assert r_upd_chk.status_code == 200 and "schema_version" in r_upd_chk.json()
    r_reanalyze = client.post("/api/system/reanalyze")
    assert r_reanalyze.status_code == 200 and r_reanalyze.json()["ok"] is True


# ---------------------------------------------------------------------------
# Phase 6 New Audit Regression Suite (Concurrency, Folders, Graph, Parsing, Security, Batch MCP)
# ---------------------------------------------------------------------------


def test_vault_two_process_concurrency_40_of_40(tmp_path: Path):
    import subprocess
    import sys

    cfg_path = tmp_path / "config.toml"
    shutil.copy2(REPO_ROOT / "config.default.toml", cfg_path)
    cfg = HarnessConfig.load(cfg_path)
    cfg.ensure_directories()

    worker_code = """
import os, sys
from pathlib import Path
os.environ['HARNESS_DISABLE_KEYRING'] = '1'
os.environ['HARNESS_MASTER_KEY'] = 'conc-key-2026'
from src.config import HarnessConfig
from src.crypto_vault import resolve_runtime_db_path, seal_active_vault_session, close_vault_sessions
from src.db import HarnessDB

cfg = HarnessConfig.load(Path(sys.argv[1]))
wid = sys.argv[2]
for i in range(20):
    db = HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions)
    db.memory_save(topic='Concurrency', fact=f'worker-{wid}-item-{i}', author_agent=f'w{wid}')
seal_active_vault_session(cfg)
close_vault_sessions(seal=False)
"""
    env_vars = {**os.environ, "HARNESS_DISABLE_KEYRING": "1", "HARNESS_MASTER_KEY": "conc-key-2026", "PYTHONPATH": str(REPO_ROOT)}
    p1 = subprocess.Popen([sys.executable, "-c", worker_code, str(cfg_path), "A"], cwd=str(REPO_ROOT), env=env_vars)
    p2 = subprocess.Popen([sys.executable, "-c", worker_code, str(cfg_path), "B"], cwd=str(REPO_ROOT), env=env_vars)
    assert p1.wait(timeout=60) == 0
    assert p2.wait(timeout=60) == 0

    from src.crypto_vault import close_vault_sessions, resolve_runtime_db_path

    os.environ["HARNESS_DISABLE_KEYRING"] = "1"
    os.environ["HARNESS_MASTER_KEY"] = "conc-key-2026"
    try:
        db = HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions)
        mems = db.memory_search("", limit=100)
        facts = {m["fact"] for m in mems}
        assert len(facts) == 40, f"Lost update detected: expected 40, got {len(facts)}"
    finally:
        close_vault_sessions(seal=False)


def test_nested_folders_case_rename_leaf_paths_and_locked_fields(env):
    env.db.ensure_folder("Письма/Jobcenter/2026")
    # Case-insensitive fold_key deduplication keeps canonical capitalization
    dedup = env.db.ensure_folder("письма/jobcenter/2026")
    assert dedup["path"] == "Письма/Jobcenter/2026"

    long_name = "long_doc_отчет_" * 11 + ".txt"
    f = env.tmp_path / long_name
    f.write_text("Уведомление Jobcenter от 2026-08-01 ИНН 7707083893", encoding="utf-8")
    res = ingest_file(f, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False, forced_topic="Письма/Jobcenter/2026")
    did = res["doc_id"]
    rel_arch = res["archive_path"]
    assert len(rel_arch) <= 185
    assert "Письма/Jobcenter/2026/" in rel_arch

    # 2-step case-only rename + nested rename updates documents & archive disk files cleanly
    rn = env.db.rename_folder("Письма/Jobcenter", "Письма/ДЦ", cfg=env.cfg)
    assert rn["ok"] is True and rn["updated_docs"] == 1
    pass_after = env.db.get_document_passport(did)
    assert pass_after["topic"] == "Письма/ДЦ/2026"
    assert (env.cfg.root_dir / pass_after["archive_path"]).is_file()

    # Web UI metadata move preserves raw status and locks edited fields against agent overwrite
    client = TestClient(web_ui.app)
    r_mv = client.patch(f"/api/documents/{did}/metadata", json={"topic": "Финансы/Налоги", "summary": "Закреплено пользователем"})
    assert r_mv.status_code == 200
    p_ui = env.db.get_document_passport(did)
    assert p_ui["analysis_status"] == "raw"
    assert {"topic", "summary"} <= set(p_ui["locked_fields"])

    # Agent update without force_overwrite_locked cannot overwrite locked topic or summary
    env.db.update_document_analysis(doc_id=did, topic="Другое", summary="Попытка перезаписи", actor="external_agent")
    p_after_ag = env.db.get_document_passport(did)
    assert p_after_ag["topic"] == "Финансы/Налоги"
    assert p_after_ag["summary"] == "Закреплено пользователем"
    assert p_after_ag["analysis_status"] == "verified_agent"

    # Recheck flags document back into get_review_queue
    rq = mcp_server.request_recheck(doc_id=did, reason="Проверить приложение")
    assert rq["ok"] is True and rq["flagged_count"] == 1
    q = mcp_server.get_review_queue(limit=10)
    assert any(it["doc_id"] == did and it["analysis_status"] == "needs_recheck" for it in q["items"])


def test_clean_ai_graph_iban_isolation_tombstones_and_email_threads(env):
    # 1. IBAN numbers must NOT generate false shared_phone hits; mtime_fallback must NOT create shared_event_date
    f1 = env.tmp_path / "iban_a.txt"
    f2 = env.tmp_path / "iban_b.txt"
    f1.write_text("Перевод на счёт IBAN: DE89 3704 0044 0532 0130 00.", encoding="utf-8")
    f2.write_text("Медицинская карта пациента: результаты анализа крови на витамин D за февраль.", encoding="utf-8")
    r1 = ingest_file(f1, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    r2 = ingest_file(f2, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    p1 = env.db.get_document_passport(r1["doc_id"])
    assert not any(t["tag_type"] == "phone" for t in p1["tags"])
    assert not any(r["relation_type"] == "shared_event_date" for r in p1["related_documents"])

    # 2. Rejected relation tombstone blocks auto-recreation on rebuild
    with env.db._connect() as _c:
        _c.execute(
            "DELETE FROM relations WHERE relation_type = 'semantic_similar' AND ((source_doc_id = ? AND target_doc_id = ?) OR (source_doc_id = ? AND target_doc_id = ?))",
            (r1["doc_id"], r2["doc_id"], r2["doc_id"], r1["doc_id"]),
        )
        _c.commit()
    rid = env.db.add_relation(
        source_doc_id=r1["doc_id"],
        target_doc_id=r2["doc_id"],
        relation_type="semantic_similar",
        shared_value="cosine:0.90",
        confidence=0.90,
        status="proposed",
        bidirectional=True,
    )
    assert rid >= 1
    props = env.db.get_related_documents(r1["doc_id"], include_proposed=True)
    rel_row = next(x for x in props if x["doc_id"] == r2["doc_id"])
    rev_res = mcp_server.review_graph_relations([{"relation_id": rel_row["relation_id"], "action": "reject"}])
    assert rev_res["ok"] is True
    # Attempting to re-add as proposed must be ignored due to rejected tombstone
    assert env.db.add_relation(source_doc_id=r1["doc_id"], target_doc_id=r2["doc_id"], relation_type="semantic_similar", shared_value="cosine:0.91", status="proposed") == 0

    # 3. Email threading (Message-ID <-> In-Reply-To)
    e1 = EmailMessage()
    e1["Subject"] = "Запрос счёта"
    e1["From"] = "alice@example.com"
    e1["To"] = "bob@example.com"
    e1["Message-ID"] = "<msg-100@example.com>"
    e1.set_content("Прошу прислать счёт № 100.")
    ep1 = env.tmp_path / "mail1.eml"
    ep1.write_bytes(e1.as_bytes())

    e2 = EmailMessage()
    e2["Subject"] = "Re: Запрос счёта"
    e2["From"] = "bob@example.com"
    e2["To"] = "alice@example.com"
    e2["Message-ID"] = "<msg-101@example.com>"
    e2["In-Reply-To"] = "<msg-100@example.com>"
    e2.set_content("Высылаем счёт в ответ.")
    ep2 = env.tmp_path / "mail2.eml"
    ep2.write_bytes(e2.as_bytes())

    re1 = ingest_file(ep1, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    re2 = ingest_file(ep2, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    assert any(r["relation_type"] == "email_thread" and r["doc_id"] == re1["doc_id"] for r in env.db.get_related_documents(re2["doc_id"]))


def test_encodings_zero_byte_zipbomb_cp866_and_rfc822(env):
    import zipfile as _zf
    from src.parser import decode_text_bytes

    assert "Привет мир" in decode_text_bytes("Привет мир!".encode("cp1251"))
    assert "Тест UTF16" in decode_text_bytes("Тест UTF16".encode("utf-16"))
    assert "€" in decode_text_bytes("Preis 100 €".encode("iso-8859-15"))

    # 0-byte file -> quarantined immediately before SHA-256 duplicate collision
    zfile = env.cfg.inbox_dir / "empty_zero.txt"
    zfile.write_bytes(b"")
    r_zero = ingest_file(zfile, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=True)
    assert r_zero["status"] == "quarantined"

    # Zip-bomb file count limit blocked safely
    bomb = env.tmp_path / "many_files.zip"
    with _zf.ZipFile(bomb, "w") as zf:
        for i in range(520):
            zf.writestr(f"f_{i}.txt", b"ok")
    with pytest.raises(ValueError):
        _extract_zip_safely(bomb, env.tmp_path / "out_bomb", max_files=500)

    # CP866 non-UTF8 Cyrillic filenames inside ZIP (write ASCII placeholder, then patch raw CP866 bytes without 0x800 flag)
    cp_zip = env.tmp_path / "cyr_cp866.zip"
    placeholder = "aaaaaaaaaaaa"
    raw_cp866 = "документ.txt".encode("cp866")
    assert len(raw_cp866) == len(placeholder)
    with _zf.ZipFile(cp_zip, "w") as zf:
        zf.writestr(placeholder, "Содержимое архива".encode("utf-8"))
    cp_zip.write_bytes(cp_zip.read_bytes().replace(placeholder.encode("ascii"), raw_cp866))
    extracted = _extract_zip_safely(cp_zip, env.tmp_path / "out_cp866")
    assert len(extracted) == 1 and extracted[0].name == "документ.txt"

    # Nested message/rfc822 attachment inside EML
    inner = EmailMessage()
    inner["Subject"] = "Вложенное письмо"
    inner.set_content("Текст вложенного письма: код RFC-822.")
    outer = EmailMessage()
    outer["Subject"] = "Пересылка письма"
    outer["From"] = "fwd@example.com"
    outer.set_content("См. пересланное сообщение.")
    outer.add_attachment(inner)
    outer_eml = env.tmp_path / "nested_rfc822.eml"
    outer_eml.write_bytes(outer.as_bytes())
    parsed_eml = env.parser.parse(outer_eml)
    assert "Вложенное письмо" in parsed_eml.pages[0]["text"] and "RFC-822" in parsed_eml.pages[0]["text"]


def test_webui_security_csrf_native_open_and_vault_423_unlock(env, monkeypatch: pytest.MonkeyPatch):
    from src.crypto_vault import clear_session_master_key, close_vault_sessions

    f = env.tmp_path / "native_doc.txt"
    f.write_text("Документ для открытия на ПК.", encoding="utf-8")
    res = ingest_file(f, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    did = res["doc_id"]

    opened: list[str] = []
    revealed: list[str] = []
    monkeypatch.setattr("src.web_ui.open_file_natively", lambda p: opened.append(str(p)))
    monkeypatch.setattr("src.web_ui.reveal_file_in_os", lambda p: revealed.append(str(p)))

    client = TestClient(web_ui.app)
    # CSRF Origin check
    r_csrf = client.post("/api/backup", headers={"origin": "https://evil.example"})
    assert r_csrf.status_code == 403

    r_open = client.post(f"/api/documents/{did}/open-native")
    assert r_open.status_code == 200 and r_open.json()["ok"] is True and len(opened) == 1
    r_rev = client.post(f"/api/documents/{did}/reveal")
    assert r_rev.status_code == 200 and r_rev.json()["ok"] is True and len(revealed) == 1

    # Vault lock -> 423 Locked -> unlock -> 200 OK
    r_lock = client.post("/api/vault/lock")
    assert r_lock.status_code == 200 and r_lock.json()["vault_locked"] is True
    monkeypatch.delenv("HARNESS_MASTER_KEY", raising=False)
    assert client.get("/api/documents").status_code == 423

    # Wrong passphrase rejected
    assert client.post("/api/vault/unlock", json={"passphrase": "wrong-password"}).status_code == 403
    # Correct passphrase unlocks
    r_un = client.post("/api/vault/unlock", json={"passphrase": "pytest-docvault-key-2026"})
    assert r_un.status_code == 200 and r_un.json()["vault_locked"] is False
    assert client.get("/api/documents").status_code == 200
    clear_session_master_key(env.cfg)
    close_vault_sessions(seal=False)


def test_batch_mcp_recovery_downgrade_guard_updater_and_model_manager(env, monkeypatch: pytest.MonkeyPatch):
    from src.model_lifecycle import _REGISTRY
    from src.runtime import get_model_manager
    from src.updater import check_github_updates

    # 1. Batch MCP tools: batch_get_passports + batch_update_document_analysis + manage_folders + get_daily_brief compact
    f1 = env.tmp_path / "batch1.txt"
    f2 = env.tmp_path / "batch2.txt"
    f1.write_text("Документ пакет 1: договор № Б-1", encoding="utf-8")
    f2.write_text("Документ пакет 2: договор № Б-2", encoding="utf-8")
    d1 = ingest_file(f1, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)["doc_id"]
    d2 = ingest_file(f2, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)["doc_id"]

    q_before = mcp_server.get_review_queue(limit=20)
    assert q_before["total_pending"] >= 2
    bp = mcp_server.batch_get_passports([d1, d2], detail="compact")
    assert bp["ok"] is True and bp["count"] == 2

    bu = mcp_server.batch_update_document_analysis(
        [
            {"doc_id": d1, "topic": "Договоры/Аренда", "summary": "Пакетно проверен 1"},
            {"doc_id": d2, "topic": "Договоры/Поставка", "summary": "Пакетно проверен 2"},
        ]
    )
    assert bu["ok"] is True and bu["updated_count"] == 2
    assert mcp_server.manage_folders(action="list")["count"] >= 2

    # 2. Backup & Restore + Reconcile
    bkp = env.db.checkpoint_and_backup(env.cfg.backups_dir, keep_count=2)
    env.db.memory_save(topic="Temp", fact="After backup only", author_agent="test")
    rest = env.db.restore_backup(bkp, cfg=env.cfg, passphrase="pytest-docvault-key-2026")
    assert rest["ok"] is True
    assert not any(m["fact"] == "After backup only" for m in env.db.memory_search("After backup only"))
    rec = env.db.reconcile_archive(env.cfg)
    assert rec["ok"] is True and rec["missing_archive"] == []

    # 3. Downgrade Guard refuses opening DB with higher user_version
    future_db = env.tmp_path / "future.db"
    with sqlite3.connect(str(future_db)) as fconn:
        fconn.execute("PRAGMA user_version = 99;")
    with pytest.raises(RuntimeError, match="newer than DocVault"):
        HarnessDB(future_db, embedding_dim=384)

    # 4. Updater non-git check verifies both configured release_zip slug and disabled ('none') mode
    upd = check_github_updates(env.cfg, fetch=False)
    assert upd["ok"] is True and upd["mode"] == "release_zip" and upd["github_repo"] == "01sinigma/DocVault"
    env.cfg.raw.setdefault("server", {})["github_repo"] = ""
    upd_none = check_github_updates(env.cfg, fetch=False)
    assert upd_none["ok"] is True and upd_none["mode"] == "none"

    # 5. ModelManager singletons do not accumulate duplicate registry entries
    mm = get_model_manager()
    before_len = len(_REGISTRY)
    _ = mm.get_embedder(env.cfg)
    _ = mm.get_embedder(env.cfg)
    _ = mm.get_parser(env.cfg)
    _ = mm.get_parser(env.cfg)
    assert len(_REGISTRY) - before_len <= 2


def test_ui_polish_upload_format_guard_md_images_and_extraction_stats(env):
    from src.parser import SUPPORTED_EXTENSIONS, _sanitize_broken_md_images

    # 1. Markdown broken local image tags are neutralized while /api/ and https:// links survive
    sample_md = (
        "Intro text\n"
        "![](img_p1_1.png)\n"
        "![Monetary Chart](sub/img_p3_2.JPG)\n"
        "![Rendered](/api/documents/abc/pages/1/render)\n"
        "![Remote](https://example.com/chart.png)\n"
    )
    sanitized = _sanitize_broken_md_images(sample_md)
    assert "![](img_p1_1.png)" not in sanitized
    assert "*[Image in original: img_p1_1.png]*" in sanitized
    assert "*[Image: Monetary Chart]*" in sanitized
    assert "![Rendered](/api/documents/abc/pages/1/render)" in sanitized
    assert "![Remote](https://example.com/chart.png)" in sanitized

    client = TestClient(web_ui.app)

    # 2. /api/status exposes exact SUPPORTED_EXTENSIONS list
    st = client.get("/api/status").json()
    assert st["supported_extensions"] == sorted(SUPPORTED_EXTENSIONS)

    # 3. /api/upload/preflight strictly classifies unsupported formats
    pre = client.post(
        "/api/upload/preflight",
        json={
            "files": [
                {"name": "clip.mp4", "size": 1024, "sha256": ""},
                {"name": "installer.exe", "size": 2048, "sha256": ""},
                {"name": "report.pdf", "size": 500, "sha256": ""},
            ]
        },
    ).json()
    assert pre["ok"] is True
    assert pre["items"][0]["status"] == "unsupported" and pre["items"][0]["supported"] is False
    assert pre["items"][1]["status"] == "unsupported" and pre["items"][1]["supported"] is False
    assert pre["items"][2]["status"] == "new" and pre["items"][2]["supported"] is True

    # 4. /api/upload rejects unsupported extensions cleanly with HTTP 400 and leaves quarantine/DB untouched
    before_docs = len(client.get("/api/documents").json())
    before_q = len(client.get("/api/quarantine").json())
    r_bad = client.post(
        "/api/upload",
        files={"file": ("clip.mp4", b"fake-video-bytes", "video/mp4")},
    )
    assert r_bad.status_code == 400
    assert len(client.get("/api/documents").json()) == before_docs
    assert len(client.get("/api/quarantine").json()) == before_q

    # 5. /api/documents/{id} returns extraction_stats for the rich inspector
    txt_file = env.tmp_path / "stats_check.txt"
    txt_file.write_text("Договор № Д-77 от 15.05.2026 на сумму 125000 руб.", encoding="utf-8")
    ing = ingest_file(txt_file, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    doc_id = ing["doc_id"]
    detail = client.get(f"/api/documents/{doc_id}").json()
    es = detail["extraction_stats"]
    assert es["chars_count"] > 10
    assert es["words_count"] >= 6
    assert es["chunks_count"] >= 1
    assert es["pages_count"] == 1
    assert es["entities_count"] >= 1
    assert es["archive_file_exists"] is True
    assert es["original_file_exists"] is True
    assert es["file_size_bytes"] > 0


def test_i18n_10_languages_parity_dates_folders_and_topics(env):
    from src.i18n import (
        BUILTIN_TOPICS_I18N,
        LOCALE_META,
        MESSAGES,
        SUPPORTED_LOCALES,
        list_supported_locales,
        parse_accept_language,
        resolve_locale,
        topic_display_name,
    )
    from src.parser import normalize_multilingual_date

    assert SUPPORTED_LOCALES == ("en", "ru", "de", "es", "fr", "zh", "ja", "pt", "ko", "it")
    assert len(list_supported_locales()) == 10

    assert len(MESSAGES) > 10
    for loc in SUPPORTED_LOCALES:
        assert loc in LOCALE_META
        for msg_key, tr_map in MESSAGES.items():
            assert loc in tr_map and str(tr_map[loc]).strip(), f"Missing MESSAGES[{msg_key}][{loc}]"
        for topic_key, label_map in BUILTIN_TOPICS_I18N.items():
            assert loc in label_map and label_map[loc].strip(), f"Missing topic translation {topic_key}[{loc}]"

    assert parse_accept_language("de-DE,de;q=0.9,en;q=0.8") == "de"
    assert parse_accept_language("ja,en-US;q=0.7") == "ja"
    assert resolve_locale("pt-BR") == "pt"

    # Multilingual dates across all 10 languages
    date_samples = [
        "15 May 2026",
        "15 мая 2026",
        "15. Mai 2026",
        "15 de mayo de 2026",
        "15 mai 2026",
        "15 de maio de 2026",
        "15 maggio 2026",
        "2026年5月15日",
        "2026년 5월 15일",
    ]
    for s in date_samples:
        assert normalize_multilingual_date(s) == "2026-05-15", f"Failed to parse date: {s}"

    # Built-in topic alias resolution preserves internal Cyrillic keys while accepting any UI language
    assert env.cfg.resolve_existing_topic("Verträge") == "Договоры"
    assert env.cfg.resolve_existing_topic("Contracts/Rent") == "Договоры/Rent"
    assert env.cfg.resolve_existing_topic("Medicina") == "Медицина"
    assert env.cfg.resolve_existing_topic("Santé") == "Медицина"
    assert env.cfg.resolve_existing_topic("Медицина") == "Медицина"
    assert topic_display_name("Договоры/Miete", "de") == "Verträge / Miete"
    assert topic_display_name("Финансы", "ja") == BUILTIN_TOPICS_I18N["Финансы"]["ja"]

    # Localized Web UI guide creation and HTTP Accept-Language + preferences persistence
    client = TestClient(web_ui.app)
    st_de = client.get("/api/status", headers={"Accept-Language": "de-DE,de;q=0.9"}).json()
    assert st_de["effective_language"] == "de"
    assert len(st_de["supported_locales"]) == 10

    client.post("/api/folders", json={"path": "Договоры"})
    folders_ja = client.get("/api/folders", headers={"Accept-Language": "ja"}).json()
    contracts_node = next(f for f in folders_ja if f["path"] == "Договоры")
    assert contracts_node["display_name"] == BUILTIN_TOPICS_I18N["Договоры"]["ja"]

    pref = client.patch("/api/system/preferences", json={"language": "es"}).json()
    assert pref["ok"] is True
    assert pref["ui_language"] == "es"
    assert pref["effective_language"] == "es"
    st_after = client.get("/api/status").json()
    assert st_after["ui_language"] == "es"
    assert st_after["effective_language"] == "es"
    client.patch("/api/system/preferences", json={"language": "auto"})


def test_bulk_actions_watched_folders_and_vault_reset(env):
    from src.ingest import sync_watched_folders, validate_watched_folder_path

    # 1. Ingest 2 documents and exercise bulk move / recheck / mark_verified / delete
    f1 = env.tmp_path / "bulk_a.txt"
    f2 = env.tmp_path / "bulk_b.txt"
    f1.write_text("Mietvertrag Nr. MV-99 vom 03.03.2026 uber 1200 EUR.", encoding="utf-8")
    f2.write_text("Contrat d'entretien n° CE-44 du 15 mai 2026 montant 350 EUR.", encoding="utf-8")
    d1 = ingest_file(f1, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)["doc_id"]
    d2 = ingest_file(f2, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)["doc_id"]

    client = TestClient(web_ui.app)
    r_move = client.post(
        "/api/documents/bulk-action",
        json={"doc_ids": [d1, d2], "action": "move", "topic": "Договоры/BulkTest"},
    ).json()
    assert r_move["ok"] is True and r_move["updated_count"] == 2
    assert r_move["topic"] == "Договоры/BulkTest"

    r_recheck = client.post(
        "/api/documents/bulk-action",
        json={"doc_ids": [d1, d2], "action": "recheck", "reason": "Manual QA"},
    ).json()
    assert r_recheck["ok"] is True and r_recheck["updated_count"] == 2
    d1_recheck = client.get(f"/api/documents/{d1}").json()
    assert d1_recheck["recheck_requested"] == 1
    assert d1_recheck["analysis_status"] == "needs_recheck"

    r_ver = client.post(
        "/api/documents/bulk-action",
        json={"doc_ids": [d1], "action": "mark_verified"},
    ).json()
    assert r_ver["ok"] is True and r_ver["updated_count"] == 1
    d1_detail = client.get(f"/api/documents/{d1}").json()
    assert d1_detail["analysis_status"] == "verified_agent"
    assert d1_detail["recheck_requested"] == 0

    d2_orig = Path(env.cfg.root_dir) / client.get(f"/api/documents/{d2}").json()["original_path"]
    assert d2_orig.is_file()
    r_del = client.post(
        "/api/documents/bulk-action",
        json={
            "doc_ids": [d2],
            "action": "delete",
            "permanent": True,
            "delete_archive_files": True,
            "delete_original_files": False,
        },
    ).json()
    assert r_del["ok"] is True and r_del["deleted_count"] == 1
    assert client.get(f"/api/documents/{d2}").status_code == 404
    assert d2_orig.is_file()

    # 2. Watched folders security checks
    for forbidden in (
        env.cfg.root_dir,
        env.cfg.root_dir.parent,
        env.cfg.archive_dir,
        env.cfg.inbox_dir,
        env.tmp_path / "does_not_exist",
    ):
        resolved, err = validate_watched_folder_path(str(forbidden), env.cfg)
        assert resolved is None and err

    sym_dir = env.tmp_path / "watch_sym"
    real_ext = env.tmp_path / "external_watch"
    real_ext.mkdir(parents=True, exist_ok=True)
    sub_ext = real_ext / "Invoices"
    sub_ext.mkdir(parents=True, exist_ok=True)
    try:
        sym_dir.symlink_to(real_ext)
        assert client.post("/api/watched-folders", json={"path": str(sym_dir)}).status_code == 400
    except OSError:
        pass

    ext_a = real_ext / "scan_jp.txt"
    ext_b = sub_ext / "re_es.txt"
    ext_a.write_text("領収書 2026年5月15日 ¥12,800 請求番号 INV-2026-10", encoding="utf-8")
    ext_b.write_text("Factura n° F-771 de 15 de mayo de 2026 total 480 EUR.", encoding="utf-8")

    # 3. Register watched folder with copy mode & immediate incremental sync
    add_res = client.post(
        "/api/watched-folders",
        json={
            "path": str(real_ext),
            "target_topic": "Финансы",
            "mode": "copy",
            "recursive": True,
            "sync_now": True,
        },
    ).json()
    assert add_res["ok"] is True
    assert add_res["sync"]["processed"] == 2
    assert ext_a.is_file() and ext_b.is_file()  # copy mode keeps source files untouched

    # Second sync via API skips unchanged files
    sync2 = client.post("/api/watched-folders/sync").json()
    assert sync2["folders_checked"] == 1
    assert sync2["processed"] == 0
    assert sync2["skipped_unchanged"] >= 2

    rule_id = add_res["rule"]["id"]
    upd_rule = client.patch(f"/api/watched-folders/{rule_id}", json={"enabled": False}).json()
    assert upd_rule["ok"] is True and upd_rule["rule"]["enabled"] is False
    del_rule = client.delete(f"/api/watched-folders/{rule_id}").json()
    assert del_rule["ok"] is True and del_rule["deleted"] == rule_id

    # 4. Vault reset requires exact confirmation and creates backup before purging vault
    bad_reset = client.post("/api/system/reset-vault", json={"confirm": "reset"})
    assert bad_reset.status_code == 400
    good_reset = client.post(
        "/api/system/reset-vault",
        json={"confirm": "RESET DOCVAULT", "create_backup_first": True},
    ).json()
    assert good_reset["ok"] is True
    assert good_reset["previous_documents"] >= 3
    assert good_reset["backup_path"] and Path(good_reset["backup_path"]).is_file()
    assert client.get("/api/documents").json() == []


def test_brand_icons_desktop_shortcut_and_auto_open_ui(env, monkeypatch):
    from PIL import Image
    from src import desktop_integration as di

    # 1. Unified SVG matches committed asset and generates PNG/ICO/ICNS formats cleanly
    asset_svg = (REPO_ROOT / "assets" / "docvault-icon.svg").read_text(encoding="utf-8").strip()
    assert asset_svg == di.DOCVAULT_ICON_SVG

    icons = di.ensure_brand_icons(env.cfg, force=True)
    with Image.open(icons["png"]) as im:
        assert im.size == (512, 512)
    assert icons["ico"].read_bytes()[:4] == b"\x00\x00\x01\x00"
    assert icons["icns"].read_bytes()[:4] == b"icns"

    # 2. Cross-platform Desktop shortcuts into isolated tmp Desktop (never real ~/Desktop)
    fake_desktop = env.tmp_path / "Desktop"
    mac_smart = di.create_desktop_shortcut(env.cfg, desktop_dir=fake_desktop, mode="smart", system_name="Darwin")
    assert mac_smart["ok"] is True and Path(mac_smart["path"]).name == "DocVault.app"
    assert (fake_desktop / "DocVault.app" / "Contents" / "Resources" / "DocVault.icns").is_file()
    assert (fake_desktop / "DocVault.app" / "Contents" / "MacOS" / "DocVault").is_file()

    mac_url = di.create_desktop_shortcut(env.cfg, desktop_dir=fake_desktop, mode="url", system_name="Darwin")
    assert mac_url["ok"] is True and (fake_desktop / "DocVault.webloc").is_file()
    assert not (fake_desktop / "DocVault.app").exists()

    lin_smart = di.create_desktop_shortcut(env.cfg, desktop_dir=fake_desktop, mode="smart", system_name="Linux")
    assert lin_smart["ok"] is True
    lin_txt = (fake_desktop / "DocVault.desktop").read_text(encoding="utf-8")
    assert "--launch" in lin_txt and str(icons["png"]) in lin_txt

    win_url = di.create_desktop_shortcut(env.cfg, desktop_dir=fake_desktop, mode="url", system_name="Windows")
    assert win_url["ok"] is True
    win_txt = (fake_desktop / "DocVault.url").read_text(encoding="utf-8")
    assert "http://127.0.0.1:" in win_txt and str(icons["ico"]) in win_txt

    # 3. Auto-open UI respects pytest headless guard, cooldown, force deep-link, and config toggle
    blocked = di.open_docvault_ui(env.cfg, force=False)
    assert blocked["opened"] is False and blocked["reason"] == "headless_or_test"

    opened_urls: list[str] = []
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOCVAULT_NO_BROWSER", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(di, "is_ui_server_running", lambda cfg, timeout=0.5: True)
    monkeypatch.setattr(di, "open_url_in_browser", lambda u: (opened_urls.append(u), True)[1])

    r1 = di.open_docvault_ui(env.cfg, force=False, respect_cooldown=True, start_server=False)
    assert r1["opened"] is True and r1["reason"] == "opened" and len(opened_urls) == 1

    r2 = di.open_docvault_ui(env.cfg, force=False, respect_cooldown=True, start_server=False)
    assert r2["opened"] is False and r2["reason"] == "cooldown_active" and len(opened_urls) == 1

    r3 = di.open_docvault_ui(env.cfg, doc_id="abc123", page_num=2, force=True, start_server=False)
    assert r3["opened"] is True and "doc=abc123" in opened_urls[-1] and "page=2" in opened_urls[-1]

    env.cfg.set_ui_behavior(auto_open_ui=False, cooldown_sec=600)
    r4 = di.open_docvault_ui(env.cfg, force=False, respect_cooldown=False, start_server=False)
    assert r4["opened"] is False and r4["reason"] == "disabled_in_config"
    env.cfg.set_ui_behavior(auto_open_ui=True, cooldown_sec=1800)

    # 4. Web UI endpoints (/favicon.ico, /api/icon.svg, /api/status, preferences, create-shortcut)
    monkeypatch.setattr(di, "resolve_desktop_dir", lambda override=None: (env.tmp_path / "WebDesktop").resolve())
    client = TestClient(web_ui.app)
    fav = client.get("/favicon.ico")
    ico = client.get("/api/icon.svg")
    assert fav.status_code == 200 and ico.status_code == 200
    assert fav.text == di.DOCVAULT_ICON_SVG and ico.text == di.DOCVAULT_ICON_SVG

    st = client.get("/api/status").json()
    assert "ui_url" in st and "auto_open_ui" in st and "desktop_shortcut" in st

    pref = client.patch("/api/system/preferences", json={"auto_open_ui": False, "auto_open_ui_cooldown_sec": 300}).json()
    assert pref["ok"] is True and pref["auto_open_ui"] is False and pref["auto_open_ui_cooldown_sec"] == 300
    client.patch("/api/system/preferences", json={"auto_open_ui": True, "auto_open_ui_cooldown_sec": 1800})

    sc = client.post("/api/system/create-shortcut", json={"mode": "smart"}).json()
    assert sc["ok"] is True and Path(sc["path"]).exists()


def test_clean_portable_install_and_updater_zip_rules(tmp_path: Path) -> None:
    """Verify clean portable first-run config bootstrap and safe Release ZIP extraction."""
    import hashlib
    from src import updater

    fresh_root = tmp_path / "fresh_clone"
    fresh_root.mkdir()
    shutil.copy2(REPO_ROOT / "config.default.toml", fresh_root / "config.default.toml")

    cfg = HarnessConfig.load(fresh_root / "config.toml")
    cfg.ensure_directories()

    assert (fresh_root / "config.toml").is_file()
    assert cfg.archive_dir.is_dir() and cfg.originals_dir.is_dir() and cfg.db_path.parent.is_dir()
    drop_dir = cfg.extra_inbox_dirs[0]
    inbox_dirs = {p.name for p in drop_dir.iterdir() if p.is_dir()}
    expected_drop_topics = {t for t in cfg.topic_categories if t != cfg.default_topic}
    assert inbox_dirs == expected_drop_topics

    # Protected user MCP & config files must never be overwritten by an update archive.
    original_cfg_text = (fresh_root / "config.toml").read_text(encoding="utf-8")
    (fresh_root / ".cursor").mkdir(parents=True, exist_ok=True)
    (fresh_root / ".vscode").mkdir(parents=True, exist_ok=True)
    (fresh_root / ".cursor" / "mcp.json").write_text('{"custom_cursor": true}\n', encoding="utf-8")
    (fresh_root / ".vscode" / "mcp.json").write_text('{"custom_vscode": true}\n', encoding="utf-8")

    rel_zip = tmp_path / "DocVault-v1.1.0.zip"
    with zipfile.ZipFile(rel_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("DocVault-v1.1.0/assets/docvault-icon.svg", "<svg>dv-updated</svg>")
        zf.writestr("DocVault-v1.1.0/CLAUDE.md", "# Updated CLAUDE\n")
        zf.writestr("DocVault-v1.1.0/GEMINI.md", "# Updated GEMINI\n")
        zf.writestr("DocVault-v1.1.0/.cursor/rules/docvault.mdc", "# Updated cursor rule\n")
        zf.writestr("DocVault-v1.1.0/.github/copilot-instructions.md", "# Updated copilot\n")
        zf.writestr("DocVault-v1.1.0/.cursor/mcp.json", '{"overwritten": true}\n')
        zf.writestr("DocVault-v1.1.0/.vscode/mcp.json", '{"overwritten": true}\n')
        zf.writestr("DocVault-v1.1.0/config.toml", "[paths]\nroot_dir = 'hacked'\n")

    zip_sha = hashlib.sha256(rel_zip.read_bytes()).hexdigest()
    extracted = updater._safe_extract_release_zip(rel_zip, fresh_root, zip_sha)
    assert extracted >= 5

    assert (fresh_root / "assets" / "docvault-icon.svg").read_text(encoding="utf-8") == "<svg>dv-updated</svg>"
    assert (fresh_root / "CLAUDE.md").read_text(encoding="utf-8") == "# Updated CLAUDE\n"
    assert (fresh_root / "GEMINI.md").read_text(encoding="utf-8") == "# Updated GEMINI\n"
    assert (fresh_root / ".cursor" / "rules" / "docvault.mdc").read_text(encoding="utf-8") == "# Updated cursor rule\n"
    assert (fresh_root / ".github" / "copilot-instructions.md").read_text(encoding="utf-8") == "# Updated copilot\n"
    assert (fresh_root / ".cursor" / "mcp.json").read_text(encoding="utf-8") == '{"custom_cursor": true}\n'
    assert (fresh_root / ".vscode" / "mcp.json").read_text(encoding="utf-8") == '{"custom_vscode": true}\n'
    assert (fresh_root / "config.toml").read_text(encoding="utf-8") == original_cfg_text


def test_vault_reset_reclaims_space_and_resets_custom_topics(env) -> None:
    """Verify vault reset wipes data, VACUUMs SQLite, removes empty custom folders, and restores default topics."""
    env.cfg.raw["topics"]["categories"].append("CustomTempTopic")
    env.cfg.save()
    env.cfg.ensure_directories()
    env.db.ensure_folder("CustomTempTopic/Nested", created_by="agent")
    assert "CustomTempTopic" in env.cfg.topic_categories
    drop_dir = env.cfg.extra_inbox_dirs[0]
    assert (drop_dir / "CustomTempTopic").is_dir()

    sample_file = drop_dir / "CustomTempTopic" / "reset_me.txt"
    sample_file.write_text("Temporary test content " * 200, encoding="utf-8")
    ingest_res = ingest_file(
        sample_file,
        cfg=env.cfg,
        db=env.db,
        parser=env.parser,
        embedder=env.embedder,
        forced_topic="CustomTempTopic",
    )
    assert ingest_res["status"] == "ingested"
    assert len(env.db.list_documents(limit=10)) == 1

    env.cfg.obsidian_export_dir.mkdir(parents=True, exist_ok=True)
    stale_obs = env.cfg.obsidian_export_dir / "stale.md"
    stale_obs.write_text("# Old Note\n", encoding="utf-8")

    reset_res = env.db.reset_all_vault_data(env.cfg, actor="pytest_reset", reset_custom_topics=True)
    assert reset_res["ok"] is True
    assert "CustomTempTopic" not in env.cfg.topic_categories
    assert not (drop_dir / "CustomTempTopic").exists()
    assert not stale_obs.exists()
    assert env.db.list_documents(limit=10) == []
    folder_paths = {f["path"] for f in env.db.list_folders_tree()}
    assert "CustomTempTopic" not in folder_paths
    assert "CustomTempTopic/Nested" not in folder_paths
    with env.db._connect() as conn:
        assert int(conn.execute("PRAGMA freelist_count;").fetchone()[0]) == 0




