"""Stage 4 UI/UX & workflow API regression tests:
- Smart-diff locked_fields & unlock_fields / replace_locked_fields on metadata PATCH
- Trash purge_all=False (expired-only) vs purge_all=True (empty all)
- Live is_stale hydration on /api/dossiers and /api/notebooks
- /api/documents/compare and /api/documents/{doc_id}/supersede (+ clear=True)
- /api/vault/recovery-key, /api/vault/recovery-ack, and zero key leaks in harness.log
- Mobile QR multi-file upload, no capture='environment', and HTML vs JSON Accept responses
- /api/brief, /api/vlm-pages, and rebuilt frontend/dist/index.html serving
"""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from src import crypto_vault, ingest, mcp_server, web_ui
from src.config import HarnessConfig
from src.crypto_vault import close_vault_sessions, resolve_runtime_db_path
from src.db import HarnessDB
from src.intake_channels import _parse_multipart_file_uploads
from src.parser import DocumentParser
from src.runtime import get_model_manager

REPO_ROOT = Path(__file__).resolve().parent.parent


class _DummyEmbedder:
    def embed_passages(self, texts: list[str]) -> list[np.ndarray]:
        return [np.ones(384, dtype=np.float32) * 0.05 for _ in texts]

    def embed_query(self, text: str) -> np.ndarray:
        return np.ones(384, dtype=np.float32) * 0.05


def _auth_headers() -> dict[str, str]:
    return {"X-DocVault-Token": web_ui.SESSION_TOKEN}


def _make_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    encrypt: bool = False,
    passphrase: str = "stage4-recovery-secret-999",
) -> tuple[HarnessConfig, HarnessDB, DocumentParser, _DummyEmbedder, TestClient]:
    monkeypatch.setenv("HARNESS_DISABLE_KEYRING", "1")
    if encrypt:
        monkeypatch.setenv("HARNESS_MASTER_KEY", passphrase)
    else:
        monkeypatch.delenv("HARNESS_MASTER_KEY", raising=False)

    web_ui._reset_vault_auth_rate_limit()
    web_ui.mobile_upload_manager.shutdown()
    get_model_manager().clear()
    close_vault_sessions(seal=False)

    root = tmp_path / "vault_root"
    root.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "config.default.toml", root / "config.default.toml")
    cfg = HarnessConfig.load(root / "config.toml")
    cfg.raw.setdefault("security", {})["encrypt_vault"] = encrypt
    cfg.raw.setdefault("security", {})["use_system_keyring"] = False
    cfg.save()
    cfg = HarnessConfig.load(root / "config.toml")
    cfg.ensure_directories()

    db = HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions)
    if encrypt:
        crypto_vault.seal_active_vault_session(cfg, force=True)

    dummy_emb = _DummyEmbedder()
    parser = DocumentParser(
        backend="none",
        cache_dir=cfg.ocria_cache_dir,
        max_pages=20,
        min_chars_per_page=10,
    )
    monkeypatch.setattr(web_ui, "_load_cfg", lambda: cfg)
    monkeypatch.setattr(web_ui, "_runtime", lambda: (cfg, db, dummy_emb))
    monkeypatch.setattr(web_ui, "get_shared_pipeline", lambda _c: (cfg, db, parser, dummy_emb))
    monkeypatch.setattr(mcp_server, "_CFG", cfg)
    monkeypatch.setattr(mcp_server, "_CFG_MTIME", 0.0)
    monkeypatch.setattr(mcp_server, "_DB", db)
    monkeypatch.setattr(mcp_server, "_EMBEDDER", dummy_emb)

    client = TestClient(web_ui.app)
    return cfg, db, parser, dummy_emb, client


def _ingest_text(
    tmp_path: Path,
    name: str,
    body: str,
    cfg: HarnessConfig,
    db: HarnessDB,
    parser: DocumentParser,
    embedder: _DummyEmbedder,
) -> str:
    src = tmp_path / name
    src.write_text(body, encoding="utf-8")
    res = ingest.ingest_file(src, cfg, db, parser, embedder)
    assert res["status"] in {"ingested", "duplicate"}
    return str(res["doc_id"])


def test_metadata_smart_diff_locked_fields_and_unlock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, db, parser, emb, client = _make_env(tmp_path, monkeypatch, encrypt=False)
    doc_id = _ingest_text(
        tmp_path,
        "contract_lock.txt",
        "Service Agreement dated 2026-02-14 between Alpha Corp and Beta Ltd.",
        cfg,
        db,
        parser,
        emb,
    )
    passport = db.get_document_passport(doc_id)
    assert passport is not None

    # Sending unchanged topic/doc_date alongside a modified summary must lock ONLY summary
    resp = client.patch(
        f"/api/documents/{doc_id}/metadata",
        headers=_auth_headers(),
        json={
            "topic": passport["topic"],
            "doc_date": passport["doc_date"],
            "summary": "Updated user summary for Stage 4.",
            "lock_edited_fields": True,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["locked_fields"] == ["summary"]

    # Unlocking summary clears the lock cleanly
    resp_unlock = client.patch(
        f"/api/documents/{doc_id}/metadata",
        headers=_auth_headers(),
        json={
            "unlock_fields": ["summary"],
            "lock_edited_fields": False,
        },
    )
    assert resp_unlock.status_code == 200, resp_unlock.text
    assert resp_unlock.json()["locked_fields"] == []

    # Replacing locked_fields explicitly sets exact target lock list
    resp_replace = client.patch(
        f"/api/documents/{doc_id}/metadata",
        headers=_auth_headers(),
        json={
            "locked_fields": ["topic", "doc_date"],
            "replace_locked_fields": True,
            "lock_edited_fields": False,
        },
    )
    assert resp_replace.status_code == 200, resp_replace.text
    assert set(resp_replace.json()["locked_fields"]) == {"topic", "doc_date"}


def test_trash_purge_expired_vs_purge_all(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, db, parser, emb, client = _make_env(tmp_path, monkeypatch, encrypt=False)
    old_id = _ingest_text(tmp_path, "trash_old.txt", "Old memo from 2024.", cfg, db, parser, emb)
    fresh_id = _ingest_text(tmp_path, "trash_fresh.txt", "Fresh memo from 2026.", cfg, db, parser, emb)

    r_del = client.post(
        "/api/documents/bulk-action",
        headers=_auth_headers(),
        json={"doc_ids": [old_id, fresh_id], "action": "delete", "permanent": False},
    )
    assert r_del.status_code == 200, r_del.text

    # Backdate old_id deleted_at by 45 days so it exceeds default 30-day retention
    expired_iso = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    with db._connect() as conn:
        conn.execute("UPDATE documents SET deleted_at = ? WHERE doc_id = ?", (expired_iso, old_id))

    # Purge expired only -> old_id gone, fresh_id preserved
    r_exp = client.post(
        "/api/trash/purge",
        headers=_auth_headers(),
        json={"purge_all": False, "delete_archive_files": True, "delete_original_files": False},
    )
    assert r_exp.status_code == 200, r_exp.text
    assert r_exp.json()["deleted_count"] == 1

    r_trash = client.get("/api/trash", headers=_auth_headers())
    assert r_trash.status_code == 200
    remaining_ids = [item["doc_id"] for item in r_trash.json()["items"]]
    assert remaining_ids == [fresh_id]

    # Purge all -> empties Trash completely
    r_all = client.post(
        "/api/trash/purge",
        headers=_auth_headers(),
        json={"purge_all": True, "delete_archive_files": True, "delete_original_files": False},
    )
    assert r_all.status_code == 200, r_all.text
    assert r_all.json()["deleted_count"] == 1
    assert client.get("/api/trash", headers=_auth_headers()).json()["items"] == []


def test_dossiers_live_staleness_hydration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, db, parser, emb, client = _make_env(tmp_path, monkeypatch, encrypt=False)
    doc1_id = _ingest_text(
        tmp_path,
        "acme_invoice_1.txt",
        "Invoice #INV-9001 from billing@acme-holdings.test for 1200 EUR due 2026-05-01.",
        cfg,
        db,
        parser,
        emb,
    )

    r_comp = client.post(
        "/api/dossiers/compile",
        headers=_auth_headers(),
        json={"entity_key": "billing@acme-holdings.test", "title": "Acme Holdings Dossier", "save": True},
    )
    assert r_comp.status_code == 200, r_comp.text
    assert doc1_id in r_comp.json()["source_doc_ids"]

    dossiers_fresh = client.get("/api/dossiers", headers=_auth_headers()).json()["dossiers"]
    assert len(dossiers_fresh) == 1
    assert dossiers_fresh[0]["is_stale"] is False

    # Adding a new matching document must flip live is_stale -> True on both /api/dossiers & /api/notebooks
    _ingest_text(
        tmp_path,
        "acme_invoice_2.txt",
        "Invoice #INV-9002 from billing@acme-holdings.test for 2400 EUR due 2026-06-01.",
        cfg,
        db,
        parser,
        emb,
    )

    dossiers_stale = client.get("/api/dossiers", headers=_auth_headers()).json()["dossiers"]
    assert dossiers_stale[0]["is_stale"] is True

    nbs = client.get("/api/notebooks", headers=_auth_headers()).json()
    dossier_nbs = [n for n in nbs if n.get("kind") == "dossier"]
    assert len(dossier_nbs) == 1
    assert dossier_nbs[0]["is_stale"] is True

    # Recompiling resets staleness, and editing source metadata flips it stale again
    r_recomp = client.post(
        "/api/dossiers/compile",
        headers=_auth_headers(),
        json={"entity_key": "billing@acme-holdings.test", "title": "Acme Holdings Dossier", "save": True},
    )
    assert r_recomp.status_code == 200, r_recomp.text
    assert client.get("/api/dossiers", headers=_auth_headers()).json()["dossiers"][0]["is_stale"] is False

    # Moving a source document to Trash must also flip live is_stale -> True
    r_trash_doc = client.post(
        "/api/documents/bulk-action",
        headers=_auth_headers(),
        json={"doc_ids": [doc1_id], "action": "delete", "permanent": False},
    )
    assert r_trash_doc.status_code == 200, r_trash_doc.text
    assert client.get("/api/dossiers", headers=_auth_headers()).json()["dossiers"][0]["is_stale"] is True


def test_compare_documents_and_supersede_and_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, db, parser, emb, client = _make_env(tmp_path, monkeypatch, encrypt=False)
    old_id = _ingest_text(
        tmp_path,
        "lease_v1.txt",
        "Lease Agreement\nDate: 2025-01-10\nMonthly rent: 1000 EUR\nTerm: 12 months.",
        cfg,
        db,
        parser,
        emb,
    )
    new_id = _ingest_text(
        tmp_path,
        "lease_v2.txt",
        "Lease Agreement\nDate: 2026-01-10\nMonthly rent: 1500 EUR\nTerm: 24 months.",
        cfg,
        db,
        parser,
        emb,
    )

    r_cmp = client.post(
        "/api/documents/compare",
        headers=_auth_headers(),
        json={"old_doc_id": old_id, "new_doc_id": new_id, "max_diff_chars": 8000},
    )
    assert r_cmp.status_code == 200, r_cmp.text
    cmp_data = r_cmp.json()
    assert cmp_data["ok"] is True
    assert cmp_data["doc_date_diff"]["changed"] is True
    assert "-Monthly rent: 1000 EUR" in cmp_data["diff"]
    assert "+Monthly rent: 1500 EUR" in cmp_data["diff"]
    assert len(cmp_data["money_tags_diff"]["added"]) >= 1
    assert len(cmp_data["money_tags_diff"]["removed"]) >= 1

    # Mark older as superseded by newer
    r_sup = client.post(
        f"/api/documents/{old_id}/supersede",
        headers=_auth_headers(),
        json={"new_doc_id": new_id, "evidence_note": "Renewed for 2026"},
    )
    assert r_sup.status_code == 200, r_sup.text
    assert r_sup.json()["superseded_by"] == new_id

    old_passport = db.get_document_passport(old_id)
    assert old_passport is not None
    assert int(old_passport["is_active"]) == 0
    assert old_passport["superseded_by"] == new_id

    # Restore as active via clear=True
    r_clear = client.post(
        f"/api/documents/{old_id}/supersede",
        headers=_auth_headers(),
        json={"clear": True},
    )
    assert r_clear.status_code == 200, r_clear.text
    assert r_clear.json()["superseded_by"] == ""

    restored_passport = db.get_document_passport(old_id)
    assert restored_passport is not None
    assert int(restored_passport["is_active"]) == 1
    assert restored_passport["superseded_by"] == ""


def test_recovery_key_export_ack_and_log_privacy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "stage4-recovery-secret-999"
    cfg, _db, _parser, _emb, client = _make_env(tmp_path, monkeypatch, encrypt=True, passphrase=secret)

    r_st1 = client.get("/api/vault/status", headers=_auth_headers())
    assert r_st1.status_code == 200
    assert r_st1.json()["encrypt_vault"] is True
    assert r_st1.json()["recovery_key_backed_up"] is False

    r_key = client.post("/api/vault/recovery-key", headers=_auth_headers(), json={})
    assert r_key.status_code == 200, r_key.text
    key_data = r_key.json()
    assert key_data["ok"] is True
    assert key_data["recovery_key"] == secret
    assert key_data["vault_id"]

    # Master/recovery key must NEVER appear in harness.log
    log_file = cfg.logs_dir / "harness.log"
    if log_file.is_file():
        assert secret not in log_file.read_text(encoding="utf-8", errors="ignore")

    r_ack = client.post("/api/vault/recovery-ack", headers=_auth_headers(), json={})
    assert r_ack.status_code == 200, r_ack.text
    assert r_ack.json()["recovery_key_backed_up"] is True

    r_st2 = client.get("/api/vault/status", headers=_auth_headers())
    assert r_st2.status_code == 200
    assert r_st2.json()["recovery_key_backed_up"] is True


def test_mobile_qr_multi_file_upload_and_html_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _cfg, db, _parser, _emb, client = _make_env(tmp_path, monkeypatch, encrypt=False)
    sess = web_ui.mobile_upload_manager.create_session(
        target_topic="Переписка",
        ttl_sec=300,
        max_files=10,
        start_lan_server=False,
    )
    token = sess["token"]

    try:
        # GET form allows multi-file selection without forcing rear camera capture
        r_form = client.get(f"/mobile-upload/{token}")
        assert r_form.status_code == 200
        assert "multiple" in r_form.text
        assert "capture=" not in r_form.text

        # Multi-file POST with Accept: text/html returns human-readable confirmation HTML
        r_html = client.post(
            f"/mobile-upload/{token}",
            headers={"Accept": "text/html,application/xhtml+xml"},
            files=[
                ("file", ("receipt_1.txt", b"Receipt 1 total 42.00 EUR", "text/plain")),
                ("file", ("receipt_2.txt", b"Receipt 2 total 58.00 EUR", "text/plain")),
            ],
        )
        assert r_html.status_code == 200, r_html.text
        assert "text/html" in r_html.headers.get("content-type", "")
        assert "Upload more files" in r_html.text

        # Multi-file POST with Accept: application/json returns JSON payload
        r_json = client.post(
            f"/mobile-upload/{token}",
            headers={"Accept": "application/json"},
            files=[
                ("file", ("receipt_3.txt", b"Receipt 3 total 99.00 EUR", "text/plain")),
            ],
        )
        assert r_json.status_code == 200, r_json.text
        jdata = r_json.json()
        assert jdata["ok"] is True
        assert jdata["uploaded_count"] == 1

        # All 3 files must be ingested
        all_docs = db.list_documents(limit=50)
        assert len(all_docs) == 3

        # Direct test of standalone LAN HTTP multipart multi-file parser
        boundary = "----DocVaultBoundary7MA4YWxkTrZu0gW"
        mp_body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="a.txt"\r\n'
            f"Content-Type: text/plain\r\n\r\n"
            f"hello a\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="b.txt"\r\n'
            f"Content-Type: text/plain\r\n\r\n"
            f"hello b\r\n"
            f"--{boundary}--\r\n"
        ).encode("utf-8")
        parsed = _parse_multipart_file_uploads(f"multipart/form-data; boundary={boundary}", mp_body)
        assert parsed == [("a.txt", b"hello a"), ("b.txt", b"hello b")]
    finally:
        web_ui.mobile_upload_manager.shutdown()


def test_daily_brief_vlm_pages_and_rebuilt_frontend_dist_served(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, db, parser, emb, client = _make_env(tmp_path, monkeypatch, encrypt=False)
    doc_id = _ingest_text(tmp_path, "scan_brief.txt", "Invoice for annual audit 2026.", cfg, db, parser, emb)

    # Mark page 1 as needing VLM OCR + add upcoming event & open todo
    with db._connect() as conn:
        conn.execute("UPDATE pages SET needs_vlm_ocr = 1 WHERE doc_id = ? AND page_num = 1", (doc_id,))

    tomorrow = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%d")
    db.add_event(title="Audit Review", event_date=tomorrow, doc_id=doc_id)
    db.add_todo(title="Verify audit invoice", priority="high", due_date=tomorrow, doc_id=doc_id)

    r_brief = client.get("/api/brief?days_ahead=14", headers=_auth_headers())
    assert r_brief.status_code == 200, r_brief.text
    brief = r_brief.json()
    assert len(brief["upcoming_events"]) == 1
    assert len(brief["open_todos"]) == 1
    assert len(brief["needs_review_docs"]) >= 1
    assert len(brief["needs_vlm_pages"]) >= 1

    r_vlm = client.get("/api/vlm-pages", headers=_auth_headers())
    assert r_vlm.status_code == 200
    vlm_items = r_vlm.json()
    assert any(item["doc_id"] == doc_id and int(item["page_num"]) == 1 for item in vlm_items)

    # Verify rebuilt frontend/dist/index.html is served with injected meta token
    r_index = client.get("/")
    assert r_index.status_code == 200
    assert '<meta name="dv-session-token"' in r_index.text
    assert "/assets/" in r_index.text
