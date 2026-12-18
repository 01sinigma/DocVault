"""Comprehensive end-to-end tests for Portable Document & Shared Memory Harness."""

from __future__ import annotations

import shutil
import sqlite3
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
    """Create an isolated HarnessConfig + DB + Parser + Embedder + LLMRouter inside tmp_path."""
    cfg_path = tmp_path / "config.toml"
    shutil.copy2(REPO_ROOT / "config.toml", cfg_path)
    cfg = HarnessConfig.load(cfg_path)
    cfg.raw["paths"]["ocria_cache_dir"] = str(REPO_ROOT / "models" / "ocria-nano")
    cfg.raw["paths"]["embedder_cache_dir"] = str(REPO_ROOT / "models" / "embedder")
    cfg.save()
    cfg.ensure_directories()

    db = HarnessDB(cfg.db_path, embedding_dim=cfg.embedding_dimensions)
    parser = DocumentParser(
        backend=cfg.ocr_backend,
        cache_dir=cfg.ocria_cache_dir,
        max_pages=cfg.max_pages,
        min_chars_per_page=cfg.min_chars_per_page,
    )

    # Isolate MCP and Web UI runtimes to this temporary HarnessConfig
    import tomllib

    def _load_isolated(cls, path: Path | None = None) -> HarnessConfig:
        target = path or cfg_path
        with target.open("rb") as fh:
            raw = tomllib.load(fh)
        return cls(raw=raw, config_path=target, root_dir=target.resolve().parent)

    monkeypatch.setenv("HARNESS_SKIP_AUTO_REGISTER", "1")
    monkeypatch.setattr(HarnessConfig, "load", classmethod(_load_isolated))
    monkeypatch.setattr(mcp_server, "_CFG", cfg)
    monkeypatch.setattr(mcp_server, "_DB", db)
    monkeypatch.setattr(mcp_server, "_EMBEDDER", shared_embedder)
    monkeypatch.setattr("src.ingest.LocalEmbedder", lambda *a, **kw: shared_embedder)
    monkeypatch.setattr("src.web_ui.LocalEmbedder", lambda *a, **kw: shared_embedder)

    return SimpleNamespace(
        cfg=cfg,
        db=db,
        parser=parser,
        embedder=shared_embedder,
        tmp_path=tmp_path,
    )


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
    shot = env.cfg.parsed_dir / f"{doc_id}_p2.png"
    assert shot.exists() and shot.stat().st_size > 0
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

    # Privacy: mark local_only via Web UI -> blocked in MCP, visible & toggleable in Web UI
    r_priv = client.post(f"/api/documents/{doc_id}/privacy", json={"privacy_level": "local_only"})
    assert r_priv.status_code == 200
    assert env.cfg.enforce_local_only_in_mcp is True

    # MCP must block reading
    assert mcp_server.get_document_passport(doc_id).get("blocked") is True
    assert mcp_server.get_document_markdown(doc_id, start_page=1, end_page=5).get("blocked") is True
    assert "error" in mcp_server.get_document_tables(doc_id)[0]
    assert not any(d["doc_id"] == doc_id for d in mcp_server.list_documents())

    # Web UI still sees local_only document and can unlock it
    assert any(d["doc_id"] == doc_id for d in client.get("/api/documents").json())
    assert client.get(f"/api/documents/{doc_id}").json()["privacy_level"] == "local_only"
    assert client.post(f"/api/documents/{doc_id}/privacy", json={"privacy_level": "standard"}).status_code == 200
    assert mcp_server.get_document_passport(doc_id).get("blocked") is None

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
    hist_db = env.db.get_history(limit=30, allow_local_only=True)
    event_types = {h["event_type"] for h in hist_db}
    assert {"document_ingested", "privacy_changed", "memory_saved"} <= event_types
    assert client.get("/api/history").status_code == 200
    assert client.get("/api/vlm-pages").status_code == 200

    # WAL checkpoint & backup rotation (keep_count=2)
    b1 = env.db.checkpoint_and_backup(env.cfg.backups_dir, keep_count=2)
    b2 = env.db.checkpoint_and_backup(env.cfg.backups_dir, keep_count=2)
    b3 = env.db.checkpoint_and_backup(env.cfg.backups_dir, keep_count=2)
    assert b3.exists()
    backups = list(env.cfg.backups_dir.glob("harness_*.db"))
    assert len(backups) == 2
    with sqlite3.connect(str(b3)) as bconn:
        cnt = bconn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        assert cnt >= 1
    assert client.post("/api/backup").json()["ok"] is True
    assert b1 != b2


def test_rules_mcp_configs_and_tool_inventory(env):
    import asyncio
    import json
    import setup as harness_setup

    tools = asyncio.run(mcp_server.mcp.list_tools())
    tool_names = {t.name for t in tools}
    expected_tools = {
        "get_harness_status",
        "scan_inboxes_now",
        "ingest_file_now",
        "list_documents",
        "get_document_passport",
        "get_document_markdown",
        "get_document_tables",
        "get_page_image",
        "find_exact",
        "find_by_date",
        "search_documents",
        "get_graph_context",
        "update_document_analysis",
        "update_page_markdown",
        "mark_document_superseded",
        "memory_save",
        "memory_search",
        "add_event",
        "get_daily_brief",
        "export_obsidian_vault",
        "manage_todos",
        "manage_notebooks",
    }
    assert tool_names == expected_tools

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

    for rule_rel in ("AGENTS.md", "README.md", ".agents/rules/mcp-agent-protocol.md"):
        rule_file = REPO_ROOT / rule_rel
        assert rule_file.exists(), f"Missing rule file: {rule_rel}"
        raw_bytes = rule_file.read_bytes()
        assert 100 < len(raw_bytes) < 24_000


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

    # MCP get_document_markdown + local_only blocking
    md_mcp = mcp_server.get_document_markdown(doc_id)
    assert md_mcp["ok"] is True
    assert "Договор поставки оборудования" in md_mcp["markdown"]
    assert "| Товар | Кол-во | Цена |" in md_mcp["markdown"]

    env.db.set_privacy_level(doc_id, "local_only", actor="test")
    md_blocked = mcp_server.get_document_markdown(doc_id)
    assert md_blocked["ok"] is False and md_blocked["blocked"] is True
    env.db.set_privacy_level(doc_id, "standard", actor="test")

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


def test_vlm_page_markdown_writeback_xls_rtf_quarantine_and_registry(env):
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
    r_creg = client.post("/api/connect-register", json={"client": "antigravity", "target_file": str(custom_mcp_target)})
    assert r_creg.status_code == 200 and r_creg.json()["ok"] is True
    assert "portable-doc-harness" in json.loads(custom_mcp_target.read_text(encoding="utf-8"))["mcpServers"]

    r_bkp = client.post("/api/backup")
    assert r_bkp.status_code == 200 and r_bkp.json()["ok"] is True


def test_multi_inbox_autosort_intl_tags_and_obsidian_export(env):
    drop_dir = env.cfg.extra_inbox_dirs[0]
    assert drop_dir.is_dir()
    assert (drop_dir / "_КАК_ЗАГРУЖАТЬ.txt").is_file()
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
    assert (drop_dir / "_КАК_ЗАГРУЖАТЬ.txt").is_file()

    docs = {d.get("original_filename") or d["filename"]: d for d in mcp_server.list_documents()}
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

    # 3. Export clean Obsidian vault via MCP (and ensure local_only doc is excluded)
    assert env.db.set_privacy_level(hr_id, "local_only") is True
    obs_res = mcp_server.export_obsidian_vault()
    assert obs_res["ok"] is True and obs_res["documents_exported"] == 1
    vault_dir = Path(obs_res["vault_dir"])
    assert (vault_dir / "00_Index_Knowledge_Graph.md").is_file()
    doc_notes = list((vault_dir / "Documents").glob("*.md"))
    assert len(doc_notes) == 1 and "jobcenter_bescheid" in doc_notes[0].name

    # 4. Web UI upload with explicit topic + /api/inbox/scan + /api/export/obsidian
    client = TestClient(web_ui.app)
    r_up = client.post(
        "/api/upload",
        files={"file": ("manual_topic.txt", b"Plain neutral body", "text/plain")},
        data={"topic": "Финансы"},
    )
    assert r_up.status_code == 200 and r_up.json()["topic"] == "Финансы"
    assert client.post("/api/inbox/scan").status_code == 200
    r_obs_ui = client.post("/api/export/obsidian")
    assert r_obs_ui.status_code == 200 and r_obs_ui.json()["documents_exported"] == 2
    r_obs_ui_all = client.post("/api/export/obsidian", params={"include_local_only": "true"})
    assert r_obs_ui_all.status_code == 200 and r_obs_ui_all.json()["documents_exported"] == 3
    st_ui = client.get("/api/status").json()
    assert st_ui["stats"]["tag_types"] >= 21
    assert st_ui["pending_inbox_files"] == 0

    # Verify original file serving (?inline=1), extended update_document_analysis, semantic_similar, /api/relations/rebuild, and /api/doctor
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
    assert up_ext["filename"] == "2026-09-01_Новые_дела_Налоги_Уведомление_Jobcenter.txt"
    assert up_ext["tags_saved"] >= 1
    assert (env.cfg.root_dir / up_ext["archive_path"]).is_file()
    assert (env.cfg.archive_dir / "Новые_дела" / "Налоги").is_dir()
    assert "Новые_дела/Налоги" in env.cfg.topic_categories

    # Real-time memory_save during dialog must immediately update Obsidian Memory/ and Entities/
    mem_res = mcp_server.memory_save(
        topic="Новые_дела/Налоги",
        fact="Пользователь подтвердил дедлайн подачи возражения до 2026-10-01.",
        doc_id=gov_id,
    )
    assert mem_res["ok"] is True
    assert list((vault_dir / "Memory").glob("*.md"))
    assert list((vault_dir / "Entities").glob("*.md"))

    # Two semantically close files without shared IDs -> semantic_similar relation
    sem_a = env.tmp_path / "sem_a.txt"
    sem_b = env.tmp_path / "sem_b.txt"
    sem_text = "Технический регламент обслуживания промышленного сервера резервного копирования PostgreSQL и мониторинга дисков NVMe."
    sem_a.write_text(sem_text + " Редакция А.", encoding="utf-8")
    sem_b.write_text(sem_text + " Редакция Б.", encoding="utf-8")
    res_sa = mcp_server.ingest_file_now(str(sem_a))
    res_sb = mcp_server.ingest_file_now(str(sem_b))
    assert any(r["relation_type"] == "semantic_similar" and r["doc_id"] == res_sa["doc_id"] for r in env.db.get_related_documents(res_sb["doc_id"]))

    r_reb = client.post("/api/relations/rebuild")
    assert r_reb.status_code == 200 and r_reb.json()["ok"] is True
    assert client.get("/api/connect-info").status_code == 200
    r_doc = client.get("/api/doctor")
    assert r_doc.status_code == 200 and r_doc.json()["ok"] is True and "mcp_clients" in r_doc.json()

    # Verify persistent structured logging in data/logs/harness.log and /api/logs
    log_file = env.cfg.logs_dir / "harness.log"
    assert log_file.is_file()
    log_text = log_file.read_text(encoding="utf-8")
    assert "ingest_completed" in log_text and "obsidian_export_completed" in log_text
    r_logs = client.get("/api/logs", params={"file": "harness.log", "limit": 50})
    assert r_logs.status_code == 200 and len(r_logs.json()["lines"]) >= 3
    r_int = client.get("/api/integrity")
    assert r_int.status_code == 200
    integ = r_int.json()
    assert integ["ok"] is True and integ["missing_files"] == [] and integ["documents"] == 5

    # Verify interactive Web UI Graph endpoint and tab HTML
    r_graph = client.get("/api/graph")
    assert r_graph.status_code == 200
    g = r_graph.json()
    assert g["node_count"] == 5 and g["edge_count"] >= 3
    g_types = {e["relation_type"] for e in g["edges"]}
    assert "shared_iban" in g_types and "shared_case_number" in g_types and "semantic_similar" in g_types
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
    assert any(r["relation_type"] == "near_duplicate_scan" and r["doc_id"] == res1["doc_id"] for r in env.db.get_related_documents(res2["doc_id"]))


def test_aes256_vault_encryption_and_free_originals(env, monkeypatch: pytest.MonkeyPatch):
    from src.crypto_vault import VaultKeyError, VaultSession, close_vault_sessions, is_encrypted_blob, seal_workspace

    client = TestClient(web_ui.app)

    for gh_file in (".gitignore", "LICENSE", ".github/dependabot.yml"):
        assert (REPO_ROOT / gh_file).is_file(), f"Missing GitHub readiness file: {gh_file}"

    secret = "TestMasterPassphrase_2026!"
    monkeypatch.setenv("HARNESS_MASTER_KEY", secret)
    env.cfg.raw.setdefault("security", {})["encrypt_vault"] = True
    env.cfg.save()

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
        with pytest.raises(VaultKeyError):
            mcp_server.get_harness_status()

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
    hits = mcp_server.search_documents("давление турбины ТГ-900", limit=5, use_reranker=True)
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


def test_local_only_zero_leak_and_offline_mcp_override(env, monkeypatch: pytest.MonkeyPatch):
    from datetime import date, timedelta

    client = TestClient(web_ui.app)
    drop_dir = env.cfg.extra_inbox_dirs[0]
    priv_dir = drop_dir / "_PRIVATE"
    assert priv_dir.is_dir()
    assert (priv_dir / "_README.txt").is_file()
    assert mcp_server.get_harness_status()["pending_inbox_files"] == 0

    # 1. Drop private file inside INBOX_DROP_HERE/_PRIVATE/Медицина/ + upload private file via Web UI + public file
    med_sub = priv_dir / "Медицина"
    med_sub.mkdir(parents=True, exist_ok=True)
    secret_med = med_sub / "secret_med.txt"
    secret_med.write_text(
        "Конфиденциальная выписка: Диагноз Kardio-X999, Код SEC-9999, PIN 482910.\n"
        "Дата осмотра: 2026-07-15. Врач: Dr. Geheime.\n"
        "Контакт: +7 (901) 777-88-99.\n",
        encoding="utf-8",
    )
    pub_file = drop_dir / "public_doc.txt"
    pub_file.write_text("Публичная инструкция по эксплуатации оборудования от 2026-07-16.", encoding="utf-8")

    scan_res = mcp_server.scan_inboxes_now()
    assert scan_res["processed"] == 2
    by_orig = {d["original_filename"]: d for d in env.db.list_documents(allow_local_only=True)}
    priv_doc_id = by_orig["secret_med.txt"]["doc_id"]
    pub_doc_id = by_orig["public_doc.txt"]["doc_id"]
    assert by_orig["secret_med.txt"]["privacy_level"] == "local_only"
    assert by_orig["secret_med.txt"]["topic"] == "Медицина"

    r_up_priv = client.post(
        "/api/upload",
        files={"file": ("private_pin.txt", "Код доступа SEC-8888 для банковского сейфа.".encode("utf-8"), "text/plain")},
        data={"privacy_level": "local_only"},
    )
    assert r_up_priv.status_code == 200 and r_up_priv.json()["privacy_level"] == "local_only"
    priv2_id = r_up_priv.json()["doc_id"]

    # Private memories & private upcoming event
    env.db.memory_save(
        topic="Медицина",
        fact="Секретный факт Kardio-X999 дозировка 50мг.",
        doc_id=priv_doc_id,
        author_agent="web_ui_user",
        privacy_level="local_only",
    )
    env.db.memory_save(
        topic="Личное",
        fact="StandaloneSecretPin 9911 код домофона.",
        doc_id="",
        author_agent="web_ui_user",
        privacy_level="local_only",
    )
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    env.db.add_event(
        title="Тайный визит Kardio-X999",
        event_date=tomorrow,
        category="doctor",
        notes="Взять выписку Kardio-X999",
        doc_id=priv_doc_id,
        privacy_level="local_only",
        created_by="web_ui_user",
    )

    # 2. Verify cloud-safe MCP exposes ZERO information about local_only docs, memories, tags, events, history, or Obsidian
    st_cloud = mcp_server.get_harness_status()
    assert st_cloud["mcp_access_mode"] == "cloud_safe_local_only_blocked"
    assert "cloud-safe" in st_cloud["privacy_notice"].lower()

    assert mcp_server.find_exact("Kardio-X999")["text_matches"] == []
    assert mcp_server.find_exact("79017778899")["entity_matches"] == []
    assert not any(h["doc_id"] in {priv_doc_id, priv2_id} for h in mcp_server.search_documents("Kardio-X999 дозировка"))
    assert not any(h["doc_id"] in {priv_doc_id, priv2_id} for h in mcp_server.search_documents("SEC-8888 сейф", use_reranker=False))

    by_d = mcp_server.find_by_date(date_from="2026-01-01", date_to="2028-12-31")
    assert all(d["doc_id"] not in {priv_doc_id, priv2_id} for d in by_d["documents"])
    assert all(m["doc_id"] not in {priv_doc_id, priv2_id} for m in by_d["date_mentions"])
    assert all("Kardio-X999" not in e["title"] for e in by_d["events"])

    assert mcp_server.get_graph_context(priv_doc_id)["blocked"] is True

    assert all("Kardio-X999" not in m["fact"] and "StandaloneSecretPin" not in m["fact"] for m in mcp_server.memory_search("Kardio-X999"))
    assert all("StandaloneSecretPin" not in m["fact"] for m in mcp_server.memory_search("StandaloneSecretPin"))
    hist_dump = str(env.db.get_history(limit=100, allow_local_only=False))
    assert "secret_med" not in hist_dump and "Kardio-X999" not in hist_dump and priv_doc_id not in hist_dump
    brief = mcp_server.get_daily_brief(days_ahead=30)
    assert all("Kardio-X999" not in e["title"] for e in brief["upcoming_events"])
    assert all("StandaloneSecretPin" not in m["fact"] for m in brief["recent_memories"])

    assert mcp_server.memory_save(topic="Медицина", fact="Нельзя привязать", doc_id=priv_doc_id)["blocked"] is True
    assert mcp_server.add_event(title="Блок", event_date=tomorrow, doc_id=priv_doc_id)["blocked"] is True

    obs = mcp_server.export_obsidian_vault()
    assert obs["documents_exported"] == 1
    vault_dump = "\n".join(p.read_text(encoding="utf-8") for p in Path(obs["vault_dir"]).rglob("*.md"))
    assert "public_doc" in vault_dump
    assert "Kardio-X999" not in vault_dump and "secret_med" not in vault_dump and "StandaloneSecretPin" not in vault_dump

    # 3. Trusted offline MCP override (--allow-local-only) allows reading private docs
    monkeypatch.setattr(mcp_server, "_TRUSTED_OFFLINE_MCP", True)
    assert mcp_server.get_harness_status()["mcp_access_mode"] == "trusted_offline_local_only_enabled"
    assert any(m["doc_id"] == priv_doc_id for m in mcp_server.find_exact("Kardio-X999")["text_matches"])
    assert mcp_server.get_document_passport(priv_doc_id).get("blocked") is None
    assert any("Kardio-X999" in m["fact"] for m in mcp_server.memory_search("Kardio-X999"))
    assert any("Kardio-X999" in e["title"] for e in mcp_server.get_daily_brief(days_ahead=30)["upcoming_events"])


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
            assert "read_document_pages(" in ev["verify_tool"]

    passport_pdf = mcp_server.get_document_passport(pdf_id)
    _assert_ev(passport_pdf["evidence"], pdf_id, visual=True)

    ex_hits = mcp_server.find_exact("7707083893")
    assert ex_hits["entity_matches"]
    _assert_ev(ex_hits["entity_matches"][0]["evidence"], ex_hits["entity_matches"][0]["doc_id"])

    s_docs = mcp_server.search_documents("оборудование Сервер договор", limit=5)
    assert s_docs and "evidence" in s_docs[0]
    _assert_ev(s_docs[0]["evidence"], s_docs[0]["doc_id"])

    s_hyb = mcp_server.search_documents("Contract 500-EV", limit=5, use_reranker=False)
    assert s_hyb and "evidence" in s_hyb[0]

    by_d = mcp_server.find_by_date(exact_date="2026-08-01")
    assert by_d["documents"] and "evidence" in by_d["documents"][0]
    assert by_d["date_mentions"] and "evidence" in by_d["date_mentions"][0]

    gctx = mcp_server.get_graph_context(docx_id, depth=1)
    _assert_ev(gctx["center"]["evidence"], docx_id, visual=False)
    assert all("evidence" in n for n in gctx["nodes"])
    assert gctx["events"] and "evidence" in gctx["events"][0]

    tbls = mcp_server.get_document_tables(docx_id)
    assert tbls and tbls[0]["evidence"]["table_idx"] >= 1
    _assert_ev(tbls[0]["evidence"], docx_id, visual=False)

    md_pages = mcp_server.get_document_markdown(docx_id, start_page=1, end_page=2)
    assert md_pages["pages"] and "evidence" in md_pages["pages"][0]
    mems = mcp_server.memory_search("500-EV")
    assert mems and mems[0]["evidence"]["doc_id"] == pdf_id
    evs = mcp_server.get_daily_brief(days_ahead=14)["upcoming_events"]
    assert any(e.get("evidence", {}).get("doc_id") == docx_id for e in evs)

    # Built React Web UI check + on-demand PNG render & non-VLM screenshot pruning
    home_html = client.get("/").text
    assert "DocVault" in home_html and "/assets/" in home_html

    r_ren = client.get(f"/api/documents/{pdf_id}/pages/1/render")
    assert r_ren.status_code == 200 and r_ren.headers["content-type"] == "image/png"
    p1_png = env.cfg.parsed_dir / f"{pdf_id}_p1.png"
    p2_png = env.cfg.parsed_dir / f"{pdf_id}_p2.png"
    assert p1_png.is_file() and p2_png.is_file()

    r_prune = client.post("/api/maintenance/prune-screenshots")
    assert r_prune.status_code == 200
    pr = r_prune.json()
    assert pr["ok"] is True and pr["deleted_files"] >= 1 and pr["kept_vlm_screenshots"] >= 1
    assert not p1_png.exists() and p2_png.is_file()
    assert client.get("/api/integrity").json()["ok"] is True


def test_vault_session_concurrent_refresh_and_lock(env, monkeypatch: pytest.MonkeyPatch):
    from src.crypto_vault import VaultSession, seal_workspace

    secret = "MultiProcVaultKey_2026!"
    monkeypatch.setenv("HARNESS_MASTER_KEY", secret)
    env.cfg.raw.setdefault("security", {})["encrypt_vault"] = True
    env.cfg.save()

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


def test_ingest_sensitive_path_guard_and_mcp_unregister(env):
    import json
    import setup as harness_setup

    for dangerous in ("~/.ssh/id_rsa", "/etc/passwd", str(env.tmp_path / ".env"), str(env.tmp_path / "mcp_config.json")):
        res = mcp_server.ingest_file_now(dangerous)
        assert res["ok"] is False and res["status"] == "blocked"

    out_dir = harness_setup.generate_mcp_configs(env.cfg)
    off_cfg = json.loads((out_dir / "offline_local_mcp.json").read_text(encoding="utf-8"))
    assert off_cfg["mcpServers"]["portable-doc-harness"]["args"] == ["-m", "src.mcp_server", "--allow-local-only"]

    target = env.tmp_path / "global_client_mcp.json"
    target.write_text(json.dumps({"mcpServers": {"keep-me": {"command": "echo"}}}, indent=2), encoding="utf-8")
    entry = off_cfg["mcpServers"]["portable-doc-harness"]
    harness_setup.register_mcp_in_file(target, entry)
    assert "portable-doc-harness" in json.loads(target.read_text(encoding="utf-8"))["mcpServers"]

    assert harness_setup.unregister_mcp_in_file(target) is True
    after = json.loads(target.read_text(encoding="utf-8"))["mcpServers"]
    assert "portable-doc-harness" not in after and "keep-me" in after
    assert harness_setup.unregister_mcp_in_file(target) is False

    client = TestClient(web_ui.app)
    r_priv_cfg = client.post(
        "/api/security/mcp-privacy",
        json={"enforce_local_only_in_mcp": True, "allow_offline_mcp_override": False},
    )
    assert r_priv_cfg.status_code == 200 and r_priv_cfg.json()["allow_offline_mcp_override"] is False

    harness_setup.register_mcp_in_file(target, entry)
    r_unreg = client.post("/api/connect-unregister", json={"client": "antigravity", "target_file": str(target)})
    assert r_unreg.status_code == 200 and r_unreg.json()["removed"] is True

    doc_rep = harness_setup.run_doctor(env.cfg)
    assert doc_rep["ok"] is True
    assert "global_mcp_registered" in doc_rep and "latest_backup" in doc_rep


def test_docvault_ui_memory_crud_private_filters_and_date_search(env):
    import re
    from fastapi.testclient import TestClient
    from src import web_ui
    from src.ingest import ingest_file

    client = TestClient(web_ui.app)

    # 1. Built React app HTML + static /assets/* bundle
    r_html = client.get("/")
    assert r_html.status_code == 200
    html = r_html.text
    assert "DocVault" in html
    assets = re.findall(r'(/assets/[^"\']+)', html)
    assert assets, "built React frontend/dist assets missing"
    for asset_url in assets:
        r_asset = client.get(asset_url)
        assert r_asset.status_code == 200, f"failed to serve {asset_url}"

    # 2. Seed one standard doc and one local_only doc
    std_file = env.tmp_path / "contract_std.txt"
    std_file.write_text("Договор № DV-100 от 2026-05-10 на сумму 1200 EUR.", encoding="utf-8")
    res_std = ingest_file(std_file, env.cfg, env.db, env.parser, env.embedder, forced_topic="Договоры", privacy_level="standard")
    std_id = res_std["doc_id"]

    priv_file = env.tmp_path / "blood_priv.txt"
    priv_file.write_text("Результаты анализа крови от 2026-06-15. Врач: Dr. Weber.", encoding="utf-8")
    res_priv = ingest_file(priv_file, env.cfg, env.db, env.parser, env.embedder, forced_topic="Медицина", privacy_level="local_only")
    priv_id = res_priv["doc_id"]

    # 3. Document privacy filter
    r_docs_priv = client.get("/api/documents?privacy=local_only")
    assert r_docs_priv.status_code == 200
    priv_ids = [d["doc_id"] for d in r_docs_priv.json()]
    assert priv_id in priv_ids and std_id not in priv_ids

    # 4. Memory CRUD with privacy_level & doc_id link
    r_mem_create = client.post(
        "/api/memory",
        json={"topic": "Медицина", "fact": "Витамин D ниже нормы", "doc_id": priv_id, "privacy_level": "local_only"},
    )
    assert r_mem_create.status_code == 200
    mem_id = r_mem_create.json()["memory_id"]

    r_mem_list = client.get("/api/memory?privacy=local_only")
    assert r_mem_list.status_code == 200
    items = r_mem_list.json()
    assert any(m["id"] == mem_id and m["doc_id"] == priv_id and m["privacy_level"] == "local_only" for m in items)

    r_mem_upd = client.post(
        f"/api/memory/{mem_id}",
        json={"topic": "Медицина", "fact": "Витамин D нормализован", "privacy_level": "local_only"},
    )
    assert r_mem_upd.status_code == 200 and r_mem_upd.json()["ok"] is True
    assert any(
        m["id"] == mem_id and "нормализован" in m["fact"]
        for m in client.get("/api/memory?privacy=local_only").json()
    )

    # 5. Events + Quick note privacy + MCP find_by_date
    r_evt = client.post(
        "/api/events",
        json={"title": "Контроль анализов", "event_date": "2026-07-01", "doc_id": priv_id, "privacy_level": "local_only"},
    )
    assert r_evt.status_code == 200

    r_note = client.post(
        "/api/notes/quick",
        json={"title": "Личная заметка", "content": "Запись на приём 2026-07-02", "topic": "Медицина", "privacy_level": "local_only"},
    )
    assert r_note.status_code == 200
    assert r_note.json()["ok"] is True
    assert env.db.get_document_passport(r_note.json()["doc_id"], allow_local_only=True)["privacy_level"] == "local_only"

    r_evts_priv = client.get("/api/events?privacy=local_only&include_past=true")
    assert r_evts_priv.status_code == 200
    assert any(e["title"] == "Контроль анализов" and e["doc_id"] == priv_id for e in r_evts_priv.json())

    # 6. Document detail cross-links (relations, memories, events) & Graph counts
    r_detail = client.get(f"/api/documents/{priv_id}")
    assert r_detail.status_code == 200
    detail = r_detail.json()
    assert "relations" in detail and "memories" in detail and "events" in detail
    assert any(m["id"] == mem_id for m in detail["memories"])
    assert any(e["title"] == "Контроль анализов" for e in detail["events"])

    r_graph = client.get("/api/graph")
    assert r_graph.status_code == 200
    priv_node = next(n for n in r_graph.json()["nodes"] if n["id"] == priv_id)
    assert priv_node["memory_count"] >= 1 and priv_node["event_count"] >= 1

    # 7. Memory delete
    r_del = client.delete(f"/api/memory/{mem_id}")
    assert r_del.status_code == 200 and r_del.json()["ok"] is True
    assert all(m["id"] != mem_id for m in client.get("/api/memory").json())


def test_migrations_multilayer_graph_todos_notebooks_downloads_and_legacy_docs(env):
    import io
    import zipfile as _zf

    # 1. Verify PRAGMA user_version == 2 & non-destructive migration
    with env.db._connect() as conn:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 2
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "todo_items" in tables and "notebooks" in tables

    # 2. Parse synthetic .odt (with heading + table + INN/phone) and legacy .doc (RTF-wrapped or OLE2)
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

    # Private doc should stay isolated from MCP even with multi-layer graph & todos/notebooks
    priv_txt = env.tmp_path / "secret_doc.txt"
    priv_txt.write_text("Закрытый ИНН 7707083893 и секретный протокол.", encoding="utf-8")
    r_priv = ingest_file(priv_txt, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False, privacy_level="local_only")
    priv_id = r_priv["doc_id"]

    # 3. Verify unique_relations == get_graph_data edge_count (no double-counting) and multi-layer graph
    stats = env.db.get_stats()
    g_base = env.db.get_graph_data(allow_local_only=True)
    assert stats["unique_relations"] == g_base["edge_count"]
    assert stats["relations"] >= stats["unique_relations"]

    g_layers = env.db.get_graph_data(include_entities=True, include_topics=True, hide_semantic=True, allow_local_only=True)
    assert g_layers["entity_node_count"] >= 1
    assert g_layers["topic_node_count"] >= 1
    assert all(e["relation_type"] != "semantic_similar" for e in g_layers["edges"])

    g_mcp_safe = env.db.get_graph_data(include_entities=True, include_topics=True, allow_local_only=False)
    assert all(n["id"] != priv_id and n["privacy_level"] != "local_only" for n in g_mcp_safe["nodes"])

    # 4. Todos & Notebooks CRUD via REST API and MCP (with local_only enforcement)
    client = TestClient(web_ui.app)
    r_td = client.post("/api/todos", json={"title": "Проверить счёт SKU-ODT-7", "priority": "high", "doc_id": odt_id})
    assert r_td.status_code == 200 and r_td.json()["ok"] is True
    todo_id = r_td.json()["todo"]["id"]

    r_td_priv = client.post("/api/todos", json={"title": "Секретная задача", "doc_id": priv_id, "privacy_level": "local_only"})
    assert r_td_priv.status_code == 200
    priv_todo_id = r_td_priv.json()["todo"]["id"]

    r_nb = client.post("/api/notebooks", json={"title": "Сводка Омега", "content": "# Итоги\nПервый пункт", "doc_id": odt_id})
    assert r_nb.status_code == 200 and r_nb.json()["ok"] is True
    nb_id = r_nb.json()["notebook"]["id"]

    # MCP manage_todos / manage_notebooks append & cloud-safe isolation
    mcp_todos = mcp_server.manage_todos(action="list")
    assert any(t["id"] == todo_id for t in mcp_todos["todos"])
    assert all(t["id"] != priv_todo_id for t in mcp_todos["todos"])
    assert mcp_server.manage_todos(action="toggle", todo_id=todo_id)["todo"]["done"] == 1
    assert mcp_server.manage_todos(action="toggle", todo_id=priv_todo_id)["ok"] is False

    mcp_nb_upd = mcp_server.manage_notebooks(action="save", notebook_id=nb_id, content="Дополнение от агента", append=True)
    assert mcp_nb_upd["ok"] is True and "Первый пункт" in mcp_nb_upd["notebook"]["content"] and "Дополнение от агента" in mcp_nb_upd["notebook"]["content"]

    # Passport includes analysis_stages & todos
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
