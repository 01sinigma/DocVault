"""Stage 3 regression tests: OCR, tables, rotation, Vision TIFF, trash restore, refs, search/RAG, linter, modules."""

from __future__ import annotations

import io
import shutil
import struct
import sys
import time
import wave
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw

from src import archive_intel, doc_structure, ingest, mcp_server, ocr_quality, parser as parser_mod
from src import scan_ops, upgrade_engine, web_ui
from src.embedder import LocalEmbedder
from src.intake_channels import extract_reference_numbers, match_extraction_profile
from src.modules import audio_transcriber, orphan_triage
from src.runtime import ModelManager
from tests.eval_retrieval import _make_text_pdf
from tests.test_v15_ux_mcp_updater import _make_isolated_env
from tests.test_v16_modular_features import _seed_doc


def _write_wav(path: Path, duration_sec: float = 1.0, rate: int = 8000) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, int(rate * duration_sec))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(struct.pack("<" + "h" * n_frames, *([0] * n_frames)))
    return path.read_bytes()


def test_markdown_pipe_table_preserved_in_ocr_quality_and_choice() -> None:
    md_table = (
        "| Item | Quantity | Price |\n"
        "| --- | --- | --- |\n"
        "| Server Rack Alpha | 2 | 1200 EUR |\n"
        "| Network Switch Beta | 4 | 450 EUR |\n"
    )
    flat_native = "Item Quantity Price Server Rack Alpha 2 1200 EUR Network Switch Beta 4 450 EUR"

    assert ocr_quality.has_markdown_pipe_table(md_table) is True
    assert ocr_quality.has_markdown_pipe_table(flat_native) is False
    assert ocr_quality.has_markdown_pipe_table("| | | | | | |") is False

    tbl_score = ocr_quality.text_quality_score(md_table)
    assert tbl_score >= 75.0
    assert ocr_quality.text_quality_score("| | | | | | |") < 30.0

    best = ocr_quality.choose_best_page_text(flat_native, md_table, preserve_better_native=True)
    assert best["source"] == "ocr"
    assert "| --- | --- | --- |" in best["text"]


def test_runtime_get_parser_forwards_all_ocr_flags_and_single_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _db, _client = _make_isolated_env(tmp_path, monkeypatch)
    cfg.raw.setdefault("ocr", {})["apple_vision_enabled"] = True
    cfg.raw["ocr"]["preserve_better_native_text"] = False
    cfg.raw["ocr"]["detect_repetition_loops"] = False
    cfg.raw["ocr"]["extract_pdf_exhibits"] = False
    cfg.save()

    mm = ModelManager()
    dp = mm.get_parser(cfg)
    assert dp.apple_vision_enabled is True
    assert dp.preserve_better_native_text is False
    assert dp.detect_repetition_loops is False
    assert dp.extract_pdf_exhibits_enabled is False
    assert dp.logs_dir == cfg.logs_dir
    assert dp.parse_timeout is not None and dp.parse_timeout > 0

    # Single-worker timeout enforcement when pool is inactive
    dp_fast_timeout = parser_mod.DocumentParser(parse_timeout=0.1, pool_size=None)
    with pytest.raises(TimeoutError):
        dp_fast_timeout._run_with_parse_timeout(lambda: time.sleep(0.5))


def test_rotated_pdf_native_block_bbox_90_180_270(tmp_path: Path) -> None:
    import pypdfium2 as pdfium

    base_pdf = _make_text_pdf(tmp_path / "rot_base.pdf", [["TOP LEFT HEADER"]])
    for rot in (0, 90, 180, 270):
        pdf_path = tmp_path / f"rot_{rot}.pdf"
        shutil.copy2(base_pdf, pdf_path)
        if rot:
            scan_ops.rotate_pdf_pages(pdf_path, {1: rot})

        extracted = ocr_quality.extract_pdf_native_text_and_blocks(pdf_path)
        blocks = extracted[1]["blocks"]
        assert blocks, f"missing blocks for rot={rot}"
        bb = blocks[0]["bbox"]

        # Compare against rendered dark pixels on the rotated page
        doc = pdfium.PdfDocument(str(pdf_path))
        try:
            page = doc[0]
            try:
                pil = page.render(scale=0.5).to_pil().convert("L")
                w_img, h_img = pil.size
                px = pil.load()
                xs = [x / w_img for y in range(h_img) for x in range(w_img) if px[x, y] < 200]
                ys = [y / h_img for y in range(h_img) for x in range(w_img) if px[x, y] < 200]
                vis = [min(xs), min(ys), max(xs), max(ys)]
            finally:
                page.close()
        finally:
            doc.close()

        for i in range(4):
            assert abs(bb[i] - vis[i]) < 0.03, f"rot={rot} coord {i}: bbox={bb} vs vis={vis}"


def test_multipage_tiff_vision_exif_heic_and_searchable_pdf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Multi-frame TIFF via DocumentParser + Apple Vision
    tiff_path = tmp_path / "scan_multi.tiff"
    f1 = Image.new("RGB", (480, 160), "white")
    ImageDraw.Draw(f1).text((20, 60), "FRAME ONE ALPHA", fill="black")
    f2 = Image.new("RGB", (480, 160), "white")
    ImageDraw.Draw(f2).text((20, 60), "FRAME TWO BETA", fill="black")
    f1.save(tiff_path, save_all=True, append_images=[f2], format="TIFF")

    if sys.platform == "darwin" and shutil.which("swiftc"):
        vres = ocr_quality.run_apple_vision_ocr_frames(
            tiff_path.read_bytes(),
            max_frames=10,
            cache_dir=tmp_path / "vision_cache",
        )
        assert vres["ok"] is True
        assert vres["total_frames"] == 2
        assert len(vres["frames"]) == 2
        assert vres["truncated"] is False

    # Deterministic DocumentParser multi-page TIFF path
    monkeypatch.setattr(
        parser_mod,
        "run_apple_vision_ocr_frames",
        lambda *_a, **_kw: {
            "ok": True,
            "total_frames": 3,
            "truncated": True,
            "frames": [
                {"page_num": 1, "text": "Page one text sample", "blocks": []},
                {"page_num": 2, "text": "Page two text sample", "blocks": []},
            ],
        },
    )
    dp = parser_mod.DocumentParser(apple_vision_enabled=True, max_pages=2)
    parsed_tif = dp.parse(tiff_path)
    assert parsed_tif.page_count == 2
    assert parsed_tif.truncated is True
    assert parsed_tif.pages[0]["text"] == "Page one text sample"
    assert parsed_tif.pages[1]["text"] == "Page two text sample"

    # 2. EXIF orientation 6 transpose swaps width/height
    raw_im = Image.new("RGB", (60, 20), "white")
    exif = raw_im.getexif()
    exif[0x0112] = 6  # Rotate 90 CW
    buf = io.BytesIO()
    raw_im.save(buf, format="JPEG", exif=exif)
    norm_bytes = parser_mod.normalize_image_orientation_bytes(buf.getvalue())
    with Image.open(io.BytesIO(norm_bytes)) as transposed:
        assert transposed.size == (20, 60)

    # 3. MCP get_page_image handles .heic via convert_heic_to_png_bytes
    cfg, db, client = _make_isolated_env(tmp_path / "env", monkeypatch)
    fake_png_buf = io.BytesIO()
    Image.new("RGB", (16, 16), "blue").save(fake_png_buf, format="PNG")
    fake_png = fake_png_buf.getvalue()
    monkeypatch.setattr(mcp_server, "convert_heic_to_png_bytes", lambda _p: fake_png)
    monkeypatch.setattr(web_ui, "convert_heic_to_png_bytes", lambda _p: fake_png)
    monkeypatch.setattr(mcp_server, "_CFG", cfg)
    monkeypatch.setattr(mcp_server, "_DB", db)

    _seed_doc(cfg, db, doc_id="heic_1", filename="photo.heic", topic="General", original_bytes=b"fake-heic")
    inline_res = mcp_server.get_page_image("heic_1", 1, inline_image=True)
    assert getattr(inline_res, "data", None) == fake_png
    path_res = mcp_server.get_page_image("heic_1", 1, inline_image=False)
    assert path_res["ok"] is True
    tmp_out = Path(path_res["image_path"])
    assert tmp_out.is_file() and tmp_out.read_bytes() == fake_png
    tmp_out.unlink(missing_ok=True)

    # Web UI /screenshot delegates cleanly to render when no screenshot is stored
    r_shot = client.get("/api/documents/heic_1/pages/1/screenshot")
    assert r_shot.status_code == 200
    assert r_shot.content == fake_png

    # 4. write_searchable_pdf skips ocrmypdf when pages_data carries curated vlm_agent text
    pdf_path = tmp_path / "curated.pdf"
    _make_text_pdf(pdf_path, [[" "]])
    ocrmypdf_called = {"count": 0}
    monkeypatch.setattr(scan_ops.shutil, "which", lambda cmd: "/usr/bin/ocrmypdf" if cmd == "ocrmypdf" else None)

    def _fail_if_called(*_a: Any, **_kw: Any) -> Any:
        ocrmypdf_called["count"] += 1
        raise AssertionError("ocrmypdf must not overwrite curated vlm_agent text")

    monkeypatch.setattr(scan_ops.subprocess, "run", _fail_if_called)
    res_s = scan_ops.write_searchable_pdf(
        pdf_path,
        [{"page_num": 1, "text": "Verified VLM Transcription 2026", "text_source": "vlm_agent", "blocks": []}],
        pdf_path,
        use_ocrmypdf=True,
    )
    assert ocrmypdf_called["count"] == 0
    assert res_s["ok"] is True and res_s["backend"] == "pypdfium2" and res_s["verified_chars"] > 0


def test_trash_reupload_auto_restore_cross_process_lock_graph_and_upgrade_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, db, _client = _make_isolated_env(tmp_path, monkeypatch)

    class _StubEmbedder:
        def embed_passages(self, texts: Any) -> list[np.ndarray]:
            return [np.ones(cfg.embedding_dimensions, dtype=np.float32) for _ in texts]

        def embed_query(self, _q: str) -> np.ndarray:
            return np.ones(cfg.embedding_dimensions, dtype=np.float32)

    parser = parser_mod.DocumentParser()
    embedder = _StubEmbedder()

    # 1. Ingest two docs linked by shared IBAN, then soft-delete doc A
    f_a = cfg.inbox_dir / "contract_a.txt"
    f_b = cfg.inbox_dir / "contract_b.txt"
    payload_a = "Contract A\nIBAN: DE89 3704 0044 0532 0130 00\nInvoice # RE-2026-5555\n"
    payload_b = "Contract B\nIBAN: DE89 3704 0044 0532 0130 00\nInvoice # RE-2026-5555\n"
    f_a.write_text(payload_a, encoding="utf-8")
    f_b.write_text(payload_b, encoding="utf-8")

    ra = ingest.ingest_file(f_a, cfg, db, parser, embedder, forced_topic="Contracts", move_from_inbox=True)
    rb = ingest.ingest_file(f_b, cfg, db, parser, embedder, forced_topic="Contracts", move_from_inbox=True)
    id_a, id_b = ra["doc_id"], rb["doc_id"]
    assert any(r["target_doc_id"] == id_a for r in db.get_document_passport(id_b)["related_documents"])

    db.soft_delete_documents([id_a], actor="test")
    assert db.is_document_trashed(id_a) is True
    assert all(r["target_doc_id"] != id_a for r in db.get_document_passport(id_b)["related_documents"])
    assert all(r["doc_id"] != id_a for r in db.get_related_documents(id_b))
    g_ctx = db.get_graph_context(id_b, depth=1)
    assert all(n["doc_id"] != id_a for n in g_ctx["nodes"])

    # 2. Re-upload exact same content while trashed -> auto-restore instead of _duplicates/
    f_a_again = cfg.inbox_dir / "contract_a_reupload.txt"
    f_a_again.write_text(payload_a, encoding="utf-8")
    r_res = ingest.ingest_file(f_a_again, cfg, db, parser, embedder, forced_topic="Contracts", move_from_inbox=True)
    assert r_res["status"] == "restored"
    assert r_res["restored_from_trash"] is True
    assert r_res["doc_id"] == id_a
    assert db.is_document_trashed(id_a) is False
    assert not f_a_again.exists()
    dup_dir = cfg.archive_dir / "_duplicates"
    assert not dup_dir.exists() or not list(dup_dir.iterdir())

    # 3. Cross-process mark_archive_write marker inside <archive>/.uploading/.writes/
    sample_arch = cfg.archive_dir / "Contracts" / "managed.pdf"
    sample_arch.parent.mkdir(parents=True, exist_ok=True)
    with ingest.mark_archive_write(sample_arch, grace_sec=3.0):
        ingest._ACTIVE_ARCHIVE_WRITES.clear()
        assert ingest._is_active_archive_write(sample_arch) is True

    # 4. upgrade_engine._locate_source_file prefers archive_path over original_path
    arch_f = cfg.archive_dir / "Contracts" / "rotated_copy.pdf"
    orig_f = cfg.originals_dir / "rotated_copy.pdf"
    arch_f.write_bytes(b"ARCHIVE_ROTATED")
    orig_f.parent.mkdir(parents=True, exist_ok=True)
    orig_f.write_bytes(b"ORIGINAL_UNROTATED")
    found = upgrade_engine._locate_source_file(
        cfg.root_dir.resolve(),
        cfg.root_dir,
        orig_f.relative_to(cfg.root_dir).as_posix(),
        arch_f.relative_to(cfg.root_dir).as_posix(),
    )
    assert found == arch_f.resolve()
    arch_f.unlink()
    fallback = upgrade_engine._locate_source_file(
        cfg.root_dir.resolve(),
        cfg.root_dir,
        orig_f.relative_to(cfg.root_dir).as_posix(),
        arch_f.relative_to(cfg.root_dir).as_posix(),
    )
    assert fallback == orig_f.resolve()


def test_refs_case_insensitive_ref_link_profiles_dates_money_and_doc_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert parser_mod.PARSE_PIPELINE_VERSION == 3
    assert parser_mod.CHUNK_PIPELINE_VERSION == 3
    assert parser_mod.TAG_RULES_VERSION == 3

    # 1. Preposition guard in extract_reference_numbers
    refs_ru = extract_reference_numbers("Договор № 45-А/26 от 15.04.2026 на сумму 1000 руб.")
    refs_ru_short = extract_reference_numbers("Договор № 45-А от 15.04.2026 на сумму 1000 руб.")
    refs_de = extract_reference_numbers("Rechnung Nr. 1042 vom 12.03.2026")
    refs_en = extract_reference_numbers("Invoice # 8812 for 500 EUR")
    assert {r["normalized_value"] for r in refs_ru} == {"45-А/26"}
    assert refs_ru_short == []  # must NOT swallow "от 15" into "45-А ОТ 15"
    assert {r["normalized_value"] for r in refs_de} == {"1042"}
    assert {r["normalized_value"] for r in refs_en} == {"8812"}

    # 2. Case-insensitive link_exact_reference_relations (.UPPER() ref vs .lower() tag)
    cfg, db, _client = _make_isolated_env(tmp_path, monkeypatch)
    _seed_doc(
        cfg,
        db,
        doc_id="ref_a",
        filename="inv_a.txt",
        topic="Finance",
        tags=[{"tag_type": "doc_number", "value": "RE-2026-8812", "normalized_value": "re-2026-8812"}],
    )
    _seed_doc(cfg, db, doc_id="ref_b", filename="rem_b.txt", topic="Finance")
    added = db.link_exact_reference_relations(
        "ref_b",
        [{"tag_type": "invoice_no", "value": "RE-2026-8812", "normalized_value": "RE-2026-8812"}],
    )
    assert added >= 2
    assert any(
        r["doc_id"] == "ref_a" and r["relation_type"] == "ref_link"
        for r in db.get_related_documents("ref_b")
    )

    # 3. Word boundaries in match_extraction_profile
    assert match_extraction_profile(text="Please keep this private and обсудить later.") == ""
    assert match_extraction_profile(text="Commercial lease agreement signed by landlord.") == "contract_agreement"
    assert match_extraction_profile(text="Invoice total including VAT payable by Friday.") == "finance_invoice"

    # 4. Calendar-validated DATE_RE, 1-digit day/month, labeled 2-digit year, and DOC_NUM_RE bounds
    assert parser_mod.normalize_multilingual_date("31.02.2026") == ""
    assert parser_mod.normalize_multilingual_date("5.4.2026") == "2026-04-05"
    assert parser_mod.normalize_multilingual_date("15.04.26") == "2026-04-15"

    ents = parser_mod.extract_entities(
        "Версия v1.2.3 от 15.04.26., оплата 5.4.2026, Договор от 10.05.2026., неверно 31.02.2026.\n"
        "Счёт 40702810900000123456, Контакт 12345, Сумма 1.250 € и 500 € и 500 $ и 300 PLN.\n",
        1,
    )
    date_norms = {e["normalized_value"] for e in ents if e["entity_type"] == "date"}
    assert "2026-04-15" in date_norms
    assert "2026-04-05" in date_norms
    assert "2026-05-10" in date_norms
    assert "2026-02-31" not in date_norms
    assert "2003-02-01" not in date_norms

    doc_nums = {e["normalized_value"] for e in ents if e["entity_type"] == "doc_number"}
    assert "40702810900000123456" not in doc_nums

    money_vals = [(e["value"], e["normalized_value"]) for e in ents if e["entity_type"] == "money"]
    assert any(n == "1250" for _v, n in money_vals)
    assert any("500 €" in v and n == "500" for v, n in money_vals)
    assert any("500 $" in v and n == "500" for v, n in money_vals)
    assert any("300 PLN" in v and n == "300" for v, n in money_vals)

    # 5. Smart doc_date ignores browser print timestamp and prefers labeled date
    txt_print = (
        "12/31/2026, 10:15 AM https://bank.example/print Page 1 of 2\n"
        "Упоминание события 2023-08-01 без метки.\n"
        "Дата документа: 14.03.2025\n"
    )
    best_dt, src_tag = ingest.extract_best_doc_date_with_source(
        parser_mod.extract_entities(txt_print, 1),
        tmp_path / "print.pdf",
        first_pages_text=txt_print,
    )
    assert best_dt == "2025-03-14" and src_tag == "content"


def test_search_yo_prefix_chunk_rrf_filtered_vec_multiwindow_bbox_linter_and_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, db, _client = _make_isolated_env(tmp_path, monkeypatch)
    dim = cfg.embedding_dimensions

    # 1. Russian ё/е + prefix matching in find_exact & search_hybrid
    _seed_doc(
        cfg,
        db,
        doc_id="yo_1",
        filename="schet.txt",
        topic="Finance",
        text="Счёт на оплату услуг и платёжное поручение по договору аренды.",
        summary="Счёт на оплату",
    )
    q_zero = np.ones(dim, dtype=np.float32) / np.sqrt(dim)
    exact_yo = db.find_exact("счет")
    assert any(m["doc_id"] == "yo_1" for m in exact_yo["text_matches"])
    exact_pay = db.find_exact("платеж")
    assert any(m["doc_id"] == "yo_1" for m in exact_pay["text_matches"])

    hyb_yo = db.search_hybrid("счет аренды", q_zero, limit=5)
    assert any(h["doc_id"] == "yo_1" for h in hyb_yo)

    # 2. Multi-chunk same-page RRF retrieval (chunk_idx 0 and 1 on one page)
    _seed_doc(cfg, db, doc_id="sheet_1", filename="budget.xlsx", topic="Finance/Sheets", text="Sheet overview")
    v_a = np.zeros(dim, dtype=np.float32)
    v_a[0] = 1.0
    db.add_chunks(
        doc_id="sheet_1",
        chunks=[
            {"page_num": 1, "chunk_idx": 0, "header": "Row 1", "text": "Quarterly budget alpha forecast 2026", "parent_text": "p0"},
            {"page_num": 1, "chunk_idx": 1, "header": "Row 2", "text": "Quarterly budget beta forecast 2026", "parent_text": "p1"},
        ],
        embeddings=[v_a, v_a],
    )
    hits_sheet = db.search_hybrid("Quarterly budget forecast", v_a, topic="Finance/Sheets", limit=5)
    sheet_chunks = {h.get("chunk_idx") for h in hits_sheet if h["doc_id"] == "sheet_1"}
    assert {0, 1}.issubset(sheet_chunks)

    # 3. Multi-window embed_passages for >1300-char Cyrillic passage
    emb = LocalEmbedder(model_name="intfloat/multilingual-e5-small", cache_dir=tmp_path / "emb_cache")
    seen_windows: list[str] = []

    def _fake_coalesced(items: list[str]) -> list[np.ndarray]:
        seen_windows.extend(items)
        out = []
        for idx, _t in enumerate(items):
            vec = np.zeros(8, dtype=np.float32)
            vec[idx % 8] = 1.0
            out.append(vec)
        return out

    monkeypatch.setattr(emb, "_embed_passages_coalesced", _fake_coalesced)
    long_cyr = ("Договор поставки серверного оборудования в Берлине. " * 60).strip()
    assert len(long_cyr) > 2000
    vecs = emb.embed_passages(["Короткий текст", long_cyr])
    assert len(vecs) == 2
    assert len(seen_windows) == 4  # 1 short + 3 overlapping windows for long text
    assert np.isclose(float(np.linalg.norm(vecs[1])), 1.0, atol=1e-5)

    # 4. Tight _match_block_bbox ignoring stop-word "на" on unrelated footer block
    blocks = [
        {"text": "Счет на оплату серверного оборудования", "bbox": [0.1, 0.10, 0.8, 0.14]},
        {"text": "Подпись на странице 10 внизу", "bbox": [0.1, 0.90, 0.8, 0.95]},
    ]
    tight_bb = doc_structure._match_block_bbox("Счет на оплату серверного оборудования", blocks)
    assert tight_bb[3] < 0.20, f"bbox expanded into footer: {tight_bb}"

    # 5. Archive intel: Unicode u_lower dossier, is_standalone in lint, currency-aware amounts, labeled dates
    _seed_doc(
        cfg,
        db,
        doc_id="rom_1",
        filename="romashka_inv.txt",
        topic="Finance",
        doc_type="invoice",
        text="Счёт № INV-9001\nПоставщик: ООО Ромашка\nПозиция 100 EUR, НДС 20 EUR, Итого 120 EUR.\nСрок оплаты: 2024-02-15\n",
        tags=[
            {"tag_type": "organization", "value": "ООО Ромашка", "normalized_value": "ооо ромашка"},
            {"tag_type": "doc_number", "value": "INV-9001", "normalized_value": "inv-9001"},
            {"tag_type": "money", "value": "100 EUR", "normalized_value": "100"},
            {"tag_type": "money", "value": "120 EUR", "normalized_value": "120"},
        ],
    )
    _seed_doc(
        cfg,
        db,
        doc_id="rom_2",
        filename="romashka_receipt.txt",
        topic="Finance",
        doc_type="receipt",
        text="Квитанция к Счёту INV-9001 на сумму 120 EUR (или 11000 RUB по курсу).",
        tags=[
            {"tag_type": "doc_number", "value": "INV-9001", "normalized_value": "inv-9001"},
            {"tag_type": "money", "value": "120 EUR", "normalized_value": "120"},
            {"tag_type": "money", "value": "11000 RUB", "normalized_value": "11000"},
        ],
    )
    _seed_doc(
        cfg,
        db,
        doc_id="exp_c1",
        filename="lease_old.txt",
        topic="Contracts",
        doc_type="contract",
        text="Договор аренды помещения. Действует до 2024-01-10.",
    )
    _seed_doc(cfg, db, doc_id="sa_1", filename="solo.txt", topic="General", text="Standalone verified document.")
    with db._connect() as conn:
        conn.execute("UPDATE documents SET analysis_status = 'verified_agent', is_standalone = 1 WHERE doc_id = 'sa_1'")
        conn.commit()

    dos = archive_intel.compile_dossier_context(db, cfg, entity_key="ООО РОМАШКА")
    assert "rom_1" in dos["source_doc_ids"]

    lint_res = archive_intel.lint_archive(
        db,
        cfg,
        checks=["contradicting_amounts", "expired_active_contracts", "overdue_invoices", "orphan_documents"],
    )
    findings = lint_res["findings"]
    assert not any(f["check"] == "contradicting_amounts" and f.get("shared_ref") == "INV-9001" for f in findings)
    assert any(f["check"] == "expired_active_contracts" and f.get("doc_id") == "exp_c1" for f in findings)
    assert any(f["check"] == "overdue_invoices" and f.get("doc_id") == "rom_1" for f in findings)
    assert not any(f["check"] == "orphan_documents" and f.get("doc_id") == "sa_1" for f in findings)

    # 6. orphan_triage accurate counts when limit=1
    triage = orphan_triage.analyze_orphan_documents(db, cfg, limit=1)
    assert len(triage["items"]) == 1
    assert triage["total_orphans"] >= 3
    assert triage["standalone_count"] == 1
    assert sum(triage["breakdown"].values()) == triage["total_orphans"]

    # 7. audio_transcriber clean metadata without pip install search pollution + cached offline Whisper
    wav_path = tmp_path / "voice.wav"
    _write_wav(wav_path, duration_sec=1.5)
    monkeypatch.setattr(
        audio_transcriber,
        "detect_audio_backend",
        lambda: {
            "preferred_backend": "metadata_only",
            "whisper_available": False,
            "mlx_whisper_installed": False,
            "faster_whisper_installed": False,
            "ffprobe_available": False,
            "afinfo_available": False,
        },
    )
    aud_res = audio_transcriber.transcribe_audio_file(wav_path, cfg=cfg)
    assert "pip install" not in aud_res["markdown"].lower()
    assert "faster-whisper" not in aud_res["markdown"].lower()
    assert "faster-whisper" in aud_res["warning"].lower()
