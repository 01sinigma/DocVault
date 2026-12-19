"""Tests for schema v4->v5 migration, non-destructive archive upgrades, restart markers, Web API, and MCP tools."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src import mcp_server, updater, web_ui
from src.config import HarnessConfig
from src.db import HarnessDB
from src.embedder import LocalEmbedder
from src.ingest import ingest_file
from src.parser import (
    CHUNK_PIPELINE_VERSION,
    PARSE_PIPELINE_VERSION,
    TAG_RULES_VERSION,
    DocumentParser,
)
from src.upgrade_engine import compute_upgrade_plan, run_archive_upgrade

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


def test_schema_v4_to_v5_migration_and_downgrade_guard(tmp_path: Path):
    cfg_path = tmp_path / "config.toml"
    shutil.copy2(REPO_ROOT / "config.default.toml", cfg_path)
    cfg = HarnessConfig.load(cfg_path)
    cfg.ensure_directories()

    db_path = tmp_path / "legacy_v4.db"
    now = "2026-01-01T00:00:00+00:00"
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE documents (
                doc_id TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                source_path TEXT NOT NULL,
                archive_path TEXT NOT NULL,
                md_path TEXT NOT NULL,
                json_path TEXT NOT NULL,
                topic TEXT NOT NULL,
                summary TEXT DEFAULT '',
                outline_json TEXT DEFAULT '[]',
                page_count INTEGER DEFAULT 0,
                parser_backend TEXT DEFAULT 'ocria-nano',
                llm_profile TEXT DEFAULT 'external_agent',
                quality_tier TEXT DEFAULT 'raw:no_llm',
                quality_warning TEXT DEFAULT '',
                status TEXT DEFAULT 'indexed',
                parent_doc_id TEXT DEFAULT '',
                superseded_by TEXT DEFAULT '',
                is_active INTEGER DEFAULT 1,
                privacy_level TEXT DEFAULT 'standard',
                original_filename TEXT DEFAULT '',
                original_path TEXT DEFAULT '',
                doc_date TEXT DEFAULT '',
                doc_date_source TEXT DEFAULT 'extracted',
                visual_hash TEXT DEFAULT '',
                doc_type TEXT DEFAULT 'document',
                sender TEXT DEFAULT '',
                recipient TEXT DEFAULT '',
                subject TEXT DEFAULT '',
                email_message_id TEXT DEFAULT '',
                email_in_reply_to TEXT DEFAULT '',
                analysis_status TEXT DEFAULT 'raw',
                analysis_updated_at TEXT DEFAULT '',
                locked_fields_json TEXT DEFAULT '[]',
                centroid_blob BLOB,
                recheck_requested INTEGER DEFAULT 0,
                recheck_reason TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE pages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
                page_num INTEGER NOT NULL,
                text TEXT NOT NULL,
                blocks_json TEXT DEFAULT '[]',
                embedding_blob BLOB,
                needs_vlm_ocr INTEGER DEFAULT 0,
                screenshot_path TEXT DEFAULT '',
                UNIQUE(doc_id, page_num)
            );
            CREATE TABLE chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
                page_num INTEGER NOT NULL,
                chunk_idx INTEGER NOT NULL,
                header TEXT DEFAULT '',
                text TEXT NOT NULL,
                parent_text TEXT NOT NULL,
                embedding_blob BLOB,
                UNIQUE(doc_id, page_num, chunk_idx)
            );
            """
        )
        for doc_id, fname in (("doc_a", "alpha.txt"), ("doc_b", "beta.txt")):
            conn.execute(
                """
                INSERT INTO documents
                (doc_id, filename, source_path, archive_path, md_path, json_path, topic, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'Без_темы', ?, ?)
                """,
                (doc_id, fname, fname, f"data/archive/{fname}", f"data/parsed/{doc_id}.md", f"data/parsed/{doc_id}.json", now, now),
            )
        conn.execute("INSERT INTO pages (doc_id, page_num, text) VALUES ('doc_a', 1, 'Alpha page text')")
        conn.execute("INSERT INTO pages (doc_id, page_num, text) VALUES ('doc_b', 1, 'Beta page text')")
        conn.execute(
            "INSERT INTO chunks (doc_id, page_num, chunk_idx, header, text, parent_text) VALUES ('doc_a', 1, 0, 'Alpha', 'Alpha page text', 'Alpha page text')"
        )
        conn.execute("PRAGMA user_version = 4;")
        conn.commit()

    db = HarnessDB(db_path, embedding_dim=384)
    with db._connect() as conn:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 5
        page_sources = {r["doc_id"]: r["text_source"] for r in conn.execute("SELECT doc_id, text_source FROM pages").fetchall()}
        assert page_sources == {"doc_a": "parser", "doc_b": "parser"}

        docs = {
            r["doc_id"]: dict(r)
            for r in conn.execute(
                "SELECT doc_id, parse_version, chunk_version, tag_version, embed_signature FROM documents"
            ).fetchall()
        }
        assert docs["doc_a"] == {
            "doc_id": "doc_a",
            "parse_version": 1,
            "chunk_version": 1,
            "tag_version": 1,
            "embed_signature": "",
        }
        assert docs["doc_b"] == {
            "doc_id": "doc_b",
            "parse_version": 1,
            "chunk_version": 0,
            "tag_version": 1,
            "embed_signature": "",
        }

    plan = compute_upgrade_plan(cfg, db, check_parsed_files=False)
    assert plan["counts"]["missing_chunks"] == 1
    assert plan["affected_doc_ids"]["missing_chunks"] == ["doc_b"]

    future_db = tmp_path / "future_v99.db"
    with sqlite3.connect(str(future_db)) as fconn:
        fconn.execute("PRAGMA user_version = 99;")
    with pytest.raises(RuntimeError, match="newer than DocVault"):
        HarnessDB(future_db, embedding_dim=384)


def test_non_destructive_missing_only_upgrade_preserves_user_and_vlm_data(env):
    f1 = env.tmp_path / "lease_contract.txt"
    f1.write_text("Договор аренды помещения № 10 от 14.03.2025. Арендодатель ООО Бета.", encoding="utf-8")
    f2 = env.tmp_path / "service_act.txt"
    f2.write_text("Акт оказанных услуг № 25 от 15.03.2025. Исполнитель ООО Гамма.", encoding="utf-8")

    r1 = ingest_file(f1, env.cfg, env.db, env.parser, env.embedder)
    r2 = ingest_file(f2, env.cfg, env.db, env.parser, env.embedder)
    doc1, doc2 = r1["doc_id"], r2["doc_id"]

    upd_res = mcp_server.update_document_analysis(
        doc_id=doc1,
        topic="Договоры/Аренда",
        summary="Уникальное описание AI",
        doc_date="2025-03-14",
        outline=[{"level": 1, "title": "Предмет аренды", "page": 1}],
    )
    assert upd_res["ok"] is True
    assert env.db.update_document_analysis(
        doc_id=doc1,
        locked_fields=["topic", "summary", "doc_date", "outline", "filename"],
        analysis_status="verified_agent",
        quality_tier="high:external_agent",
        actor="web_ui_user",
    )

    vlm_text = "VLM транскрипция ИНН 7707083893\n\n| Артикул | Сумма |\n| --- | --- |\n| VLM-99 | 50000 |"
    vlm_res = mcp_server.update_page_markdown(doc1, 1, vlm_text, clear_vlm_flag=True, actor="vlm_agent")
    assert vlm_res["ok"] is True

    tag_res = env.db.upsert_manual_tags(
        doc1,
        [{"tag_type": "custom_verified", "value": "VER-123", "status": "verified", "note": "Keep verified tag"}],
        actor="web_ui_user",
    )
    assert tag_res["ok"] is True
    verified_tag_id = int(tag_res["saved"][0]["id"])

    rel_added = env.db.add_relation(
        source_doc_id=doc1,
        target_doc_id=doc2,
        relation_type="agent_related",
        shared_value="verified-link-1",
        status="verified",
        source="agent",
        verified_by="web_ui_user",
    )
    assert rel_added >= 1

    with env.db._connect() as conn:
        conn.execute(
            "UPDATE documents SET parse_version = 0, chunk_version = 0, tag_version = 0 WHERE doc_id = ?",
            (doc1,),
        )
        conn.commit()
        snap_doc = dict(
            conn.execute(
                """
                SELECT archive_path, filename, topic, summary, doc_date,
                       outline_json, locked_fields_json, analysis_status
                FROM documents WHERE doc_id = ?
                """,
                (doc1,),
            ).fetchone()
        )
        snap_page = dict(
            conn.execute("SELECT text, text_source FROM pages WHERE doc_id = ? AND page_num = 1", (doc1,)).fetchone()
        )
        snap_tag = dict(conn.execute("SELECT status, value, note FROM document_tags WHERE id = ?", (verified_tag_id,)).fetchone())
        snap_rel = dict(
            conn.execute(
                """
                SELECT status, relation_type, shared_value
                FROM relations
                WHERE source_doc_id = ? AND target_doc_id = ? AND relation_type = 'agent_related' AND shared_value = 'verified-link-1'
                """,
                (doc1, doc2),
            ).fetchone()
        )
    assert snap_page["text_source"] == "vlm_agent"
    assert snap_tag["status"] == "verified"
    assert snap_rel["status"] == "verified"

    plan_before = compute_upgrade_plan(env.cfg, env.db)
    assert doc1 in plan_before["affected_doc_ids"]["stale_parse"]
    assert doc1 in plan_before["affected_doc_ids"]["missing_chunks"]
    assert doc1 in plan_before["affected_doc_ids"]["stale_tags"]
    assert doc2 not in plan_before["affected_doc_ids"]["stale_parse"]

    res = run_archive_upgrade(env.cfg, env.db, env.parser, env.embedder, scope="missing_only")
    assert res["ok"] is True
    assert res["reparsed"] == 1
    assert res["preserved_vlm_pages"] >= 1
    assert res["plan_after"]["needs_upgrade"] is False

    with env.db._connect() as conn:
        after_doc = dict(
            conn.execute(
                """
                SELECT archive_path, filename, topic, summary, doc_date,
                       outline_json, locked_fields_json, analysis_status
                FROM documents WHERE doc_id = ?
                """,
                (doc1,),
            ).fetchone()
        )
        after_versions = dict(
            conn.execute(
                "SELECT parse_version, chunk_version, tag_version, embed_signature FROM documents WHERE doc_id = ?",
                (doc1,),
            ).fetchone()
        )
        after_page = dict(
            conn.execute("SELECT text, text_source FROM pages WHERE doc_id = ? AND page_num = 1", (doc1,)).fetchone()
        )
        after_tag = dict(conn.execute("SELECT status, value, note FROM document_tags WHERE id = ?", (verified_tag_id,)).fetchone())
        after_rel = dict(
            conn.execute(
                """
                SELECT status, relation_type, shared_value
                FROM relations
                WHERE source_doc_id = ? AND target_doc_id = ? AND relation_type = 'agent_related' AND shared_value = 'verified-link-1'
                """,
                (doc1, doc2),
            ).fetchone()
        )

    assert after_doc == snap_doc
    assert json.loads(after_doc["locked_fields_json"]) == sorted(["topic", "summary", "doc_date", "outline", "filename"])
    assert after_page == snap_page
    assert after_page["text_source"] == "vlm_agent"
    assert after_tag == snap_tag
    assert after_rel == snap_rel
    assert after_versions == {
        "parse_version": PARSE_PIPELINE_VERSION,
        "chunk_version": CHUNK_PIPELINE_VERSION,
        "tag_version": TAG_RULES_VERSION,
        "embed_signature": env.cfg.embed_signature,
    }


def test_safe_full_rescan_all_scope(env):
    f1 = env.tmp_path / "memo_one.txt"
    f1.write_text("Служебная записка 1 от 01.04.2025. Проект Север.", encoding="utf-8")
    f2 = env.tmp_path / "memo_two.txt"
    f2.write_text("Служебная записка 2 от 02.04.2025. Проект Юг.", encoding="utf-8")

    doc1 = ingest_file(f1, env.cfg, env.db, env.parser, env.embedder)["doc_id"]
    ingest_file(f2, env.cfg, env.db, env.parser, env.embedder)

    assert env.db.update_document_analysis(
        doc_id=doc1,
        topic="Заметки/Проекты",
        summary="Проверенное резюме пользователя",
        locked_fields=["topic", "summary"],
        analysis_status="verified_agent",
        quality_tier="high:external_agent",
        actor="web_ui_user",
    )
    edited_text = "Ручная правка страницы 1 пользователем — сохранить без изменений."
    edit_res = mcp_server.update_page_markdown(doc1, 1, edited_text, clear_vlm_flag=True, actor="web_ui_user")
    assert edit_res["ok"] is True

    with env.db._connect() as conn:
        snap = dict(
            conn.execute(
                "SELECT archive_path, topic, summary, locked_fields_json, analysis_status FROM documents WHERE doc_id = ?",
                (doc1,),
            ).fetchone()
        )
        snap_page = dict(
            conn.execute("SELECT text, text_source FROM pages WHERE doc_id = ? AND page_num = 1", (doc1,)).fetchone()
        )
    assert snap_page == {"text": edited_text, "text_source": "user_edit"}

    res = run_archive_upgrade(env.cfg, env.db, env.parser, env.embedder, scope="all")
    assert res["ok"] is True
    assert res["documents_total"] == 2
    assert res["reparsed"] == 2
    assert res["preserved_vlm_pages"] >= 1

    with env.db._connect() as conn:
        after = dict(
            conn.execute(
                "SELECT archive_path, topic, summary, locked_fields_json, analysis_status FROM documents WHERE doc_id = ?",
                (doc1,),
            ).fetchone()
        )
        after_page = dict(
            conn.execute("SELECT text, text_source FROM pages WHERE doc_id = ? AND page_num = 1", (doc1,)).fetchone()
        )
    assert after == snap
    assert after_page == snap_page


def test_missing_parsed_cache_rebuild_and_quarantine_retry(env, monkeypatch: pytest.MonkeyPatch):
    f1 = env.tmp_path / "cached_doc.txt"
    f1.write_text("Документ для проверки пересборки кэша parsed/ без OCR.", encoding="utf-8")
    doc1 = ingest_file(f1, env.cfg, env.db, env.parser, env.embedder)["doc_id"]

    with env.db._connect() as conn:
        paths_row = conn.execute("SELECT md_path, json_path FROM documents WHERE doc_id = ?", (doc1,)).fetchone()
    md_rel, json_rel = str(paths_row["md_path"]), str(paths_row["json_path"])
    for rel in (md_rel, json_rel):
        base = (env.cfg.root_dir / rel).resolve()
        base.unlink(missing_ok=True)
        base.with_name(base.name + ".enc").unlink(missing_ok=True)

    plan_before = compute_upgrade_plan(env.cfg, env.db)
    assert plan_before["counts"]["missing_parsed_files"] == 1

    orig_parse = env.parser.parse

    def _guarded_parse(file_path, *args, **kwargs):
        if Path(file_path).name != "recovered.txt":
            raise AssertionError(f"parser.parse must not be called for cached doc: {file_path}")
        return orig_parse(file_path, *args, **kwargs)

    monkeypatch.setattr(env.parser, "parse", _guarded_parse)

    env.cfg.quarantine_dir.mkdir(parents=True, exist_ok=True)
    q_file = env.cfg.quarantine_dir / "recovered.txt"
    q_file.write_text("Восстановленный документ № 42", encoding="utf-8")
    q_err = env.cfg.quarantine_dir / "recovered.txt.error.txt"
    q_err.write_text("Transient test failure", encoding="utf-8")

    res = run_archive_upgrade(
        env.cfg,
        env.db,
        env.parser,
        env.embedder,
        scope="missing_only",
        include_quarantine=True,
    )
    assert res["ok"] is True
    assert res["parsed_cache_rebuilt"] == 1
    assert res["quarantine_retried"] == 1
    assert res["quarantine_succeeded"] == 1
    assert res["plan_after"]["needs_upgrade"] is False

    for rel in (md_rel, json_rel):
        base = (env.cfg.root_dir / rel).resolve()
        assert env.db._artifact_exists(base, may_be_encrypted=True)
    assert not q_file.exists()
    assert not q_err.exists()


def test_restart_marker_preferences_and_web_api_endpoints(env, monkeypatch: pytest.MonkeyPatch):
    client = TestClient(web_ui.app)

    r0 = client.get("/api/status")
    assert r0.status_code == 200
    assert r0.json()["restart_required"] is False

    updater.mark_restart_required(
        env.cfg,
        from_version="0.9.0",
        to_version="1.0.0",
        mode="release_zip",
        suggest_reanalyze=True,
    )
    r1 = client.get("/api/status")
    assert r1.status_code == 200
    st1 = r1.json()
    assert st1["restart_required"] is True
    for key in (
        "app_version",
        "update_available",
        "updates_auto_check",
        "updates_check_interval_hours",
        "upgrade_summary",
    ):
        assert key in st1

    updater.clear_pending_restart(env.cfg)
    r2 = client.get("/api/status")
    assert r2.status_code == 200
    assert r2.json()["restart_required"] is False

    r_pref = client.patch(
        "/api/system/preferences",
        json={"updates_auto_check": False, "updates_check_interval_hours": 12},
    )
    assert r_pref.status_code == 200
    pref_data = r_pref.json()
    assert pref_data["updates_auto_check"] is False
    assert pref_data["updates_check_interval_hours"] == 12

    st_after_pref = client.get("/api/status").json()
    assert st_after_pref["updates_auto_check"] is False
    assert st_after_pref["updates_check_interval_hours"] == 12

    r_plan = client.get("/api/system/upgrade-plan")
    assert r_plan.status_code == 200
    plan_data = r_plan.json()
    assert plan_data["ok"] is True
    assert "counts" in plan_data and "guarantees" in plan_data

    r_upg = client.post("/api/system/upgrade-archive?async=0", json={"scope": "missing_only"})
    assert r_upg.status_code == 200
    assert r_upg.json()["ok"] is True

    r_restart = client.post("/api/system/restart", json={"force": False})
    assert r_restart.status_code == 202
    restart_data = r_restart.json()
    assert restart_data["ok"] is True
    assert restart_data["restarting"] is False
    assert restart_data["mode"] == "manual"

    monkeypatch.delenv("HARNESS_MASTER_KEY", raising=False)
    r_lock = client.post("/api/vault/lock")
    assert r_lock.status_code == 200
    assert r_lock.json()["vault_locked"] is True

    assert client.get("/api/system/upgrade-plan").status_code == 423
    assert client.post("/api/system/upgrade-archive", json={"scope": "missing_only"}).status_code == 423
    assert client.post("/api/system/restart", json={"force": False}).status_code == 423


def test_mcp_upgrade_tools_and_status(env):
    f1 = env.tmp_path / "mcp_upgrade_sample.txt"
    f1.write_text("Тестовый документ для MCP upgrade инструментов № 77.", encoding="utf-8")
    doc1 = ingest_file(f1, env.cfg, env.db, env.parser, env.embedder)["doc_id"]

    with env.db._connect() as conn:
        conn.execute("UPDATE documents SET parse_version = 0 WHERE doc_id = ?", (doc1,))
        conn.commit()

    st = mcp_server.get_harness_status()
    assert "app_version" in st
    assert "restart_required" in st
    assert "update_available" in st
    assert st["upgrade_pending"]["needs_upgrade"] is True
    assert st["upgrade_pending"]["total_affected_docs"] >= 1

    plan = mcp_server.get_upgrade_plan()
    assert plan["ok"] is True
    assert plan["needs_upgrade"] is True
    assert "update_status" in plan
    assert "restart_required" in plan

    res = mcp_server.run_archive_upgrade(scope="missing_only")
    assert res["ok"] is True
    assert res["reparsed"] == 1
    assert res["plan_after"]["needs_upgrade"] is False
