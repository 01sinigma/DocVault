"""Tests for workspace-only MCP, AI review diffs, Trash/Quarantine cleanup, anti-hang guards, and smart GitHub updater."""

from __future__ import annotations

import hashlib
import imaplib
import json
import os
import shutil
import subprocess
import tomllib
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src import ingest, setup_cli, updater, web_ui
from src.config import HarnessConfig
from src.crypto_vault import close_vault_sessions, resolve_runtime_db_path
from src.db import HarnessDB
from src.intake_channels import sync_imap_accounts
from src.web_jobs import JobManager


def _make_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[HarnessConfig, HarnessDB, TestClient]:
    root = tmp_path / "vault_root"
    root.mkdir(parents=True, exist_ok=True)
    shutil.copy2(Path(__file__).resolve().parent.parent / "config.default.toml", root / "config.default.toml")
    cfg = HarnessConfig.load(root / "config.toml")
    cfg.raw.setdefault("security", {})["encrypt_vault"] = False
    cfg.raw.setdefault("security", {})["use_system_keyring"] = False
    cfg.save()
    cfg = HarnessConfig.load(root / "config.toml")
    cfg.ensure_directories()
    db = HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions)

    monkeypatch.setattr(web_ui, "_load_cfg", lambda: cfg)
    monkeypatch.setattr(web_ui, "_runtime", lambda: (cfg, db, None))
    client = TestClient(web_ui.app)
    r_st = client.get("/api/status")
    assert r_st.status_code == 200
    tok = r_st.cookies.get("dv_token") or client.cookies.get("dv_token") or ""
    if tok:
        client.headers.update({"X-DocVault-Token": tok})
    return cfg, db, client


def test_workspace_only_mcp_configs_merge_and_global_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _db, client = _make_isolated_env(tmp_path, monkeypatch)

    # Pre-populate sibling keys in .gemini/settings.json and .codex/config.toml to ensure non-destructive merge
    gemini_cfg = cfg.root_dir / ".gemini" / "settings.json"
    gemini_cfg.parent.mkdir(parents=True, exist_ok=True)
    gemini_cfg.write_text(
        json.dumps({"theme": "dark", "mcpServers": {"other-srv": {"command": "echo"}}}, indent=2) + "\n",
        encoding="utf-8",
    )
    codex_cfg = cfg.root_dir / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg.write_text('model = "o3"\n[mcp_servers.other_srv]\ncommand = "echo"\n', encoding="utf-8")

    # Mock global OS paths inside tmp_path so real host configs are never touched
    fake_global_agy = tmp_path / "global" / "agy_mcp.json"
    fake_global_cursor = tmp_path / "global" / "cursor_mcp.json"
    monkeypatch.setattr(
        setup_cli,
        "client_mcp_paths",
        lambda: {"antigravity": fake_global_agy, "cursor": fake_global_cursor},
    )

    setup_cli.generate_mcp_configs(cfg)

    ws_paths = setup_cli.workspace_mcp_paths(cfg)
    assert set(ws_paths.keys()) == {"antigravity", "claude-code", "cursor", "vscode", "gemini-cli", "codex"}

    # Antigravity workspace plugin manifest + mcp_config.json
    plugin_manifest = ws_paths["antigravity"].parent / "plugin.json"
    assert plugin_manifest.is_file()
    assert json.loads(plugin_manifest.read_text(encoding="utf-8"))["name"] == "DocVault Workspace MCP"
    agy_ws = json.loads(ws_paths["antigravity"].read_text(encoding="utf-8"))
    assert agy_ws["mcpServers"]["portable-doc-harness"]["env"]["PYTHONPATH"] == str(cfg.root_dir)
    assert "cwd" not in agy_ws["mcpServers"]["portable-doc-harness"]

    # Non-destructive merges preserved sibling entries
    gemini_after = json.loads(gemini_cfg.read_text(encoding="utf-8"))
    assert gemini_after["theme"] == "dark"
    assert "other-srv" in gemini_after["mcpServers"]
    assert "portable-doc-harness" in gemini_after["mcpServers"]

    codex_after = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert codex_after["model"] == "o3"
    assert "other_srv" in codex_after["mcp_servers"]
    assert "portable-doc-harness" in codex_after["mcp_servers"]

    ws_status = setup_cli.get_workspace_mcp_status(cfg)
    assert all(v["registered"] and v["paths_current"] and v["plugin_manifest_ok"] for v in ws_status.values())

    # Register one global file, verify /api/connect-info detects it, then clean all globals via API
    setup_cli.register_mcp_in_file(fake_global_agy, setup_cli._build_mcp_server_entry(cfg))
    r_info = client.get("/api/connect-info")
    assert r_info.status_code == 200
    info = r_info.json()
    assert info["workspace_all_ready"] is True
    assert info["any_global_registered"] is True
    assert set(info["workspace_clients"].keys()) == set(ws_paths.keys())

    r_unreg = client.post("/api/connect-unregister-all")
    assert r_unreg.status_code == 200
    assert r_unreg.json()["removed_count"] == 1
    assert setup_cli.is_mcp_registered_in_file(fake_global_agy) is False
    # Workspace-local Antigravity plugin stays intact
    assert setup_cli.is_mcp_registered_in_file(ws_paths["antigravity"]) is True

    # Release ZIP extraction must NOT overwrite workspace plugin config or .gemini/.codex configs
    rel_zip = tmp_path / "DocVault-v1.5.0.zip"
    with zipfile.ZipFile(rel_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("DocVault-v1.5.0/.agents/plugins/docvault-workspace/mcp_config.json", '{"hacked": true}\n')
        zf.writestr("DocVault-v1.5.0/.gemini/settings.json", '{"hacked": true}\n')
        zf.writestr("DocVault-v1.5.0/.codex/config.toml", 'hacked = true\n')
        zf.writestr("DocVault-v1.5.0/README.md", "# Updated\n")
    sha = hashlib.sha256(rel_zip.read_bytes()).hexdigest()
    updater._safe_extract_release_zip(rel_zip, cfg.root_dir, sha)
    assert "hacked" not in ws_paths["antigravity"].read_text(encoding="utf-8")
    assert "hacked" not in gemini_cfg.read_text(encoding="utf-8")
    assert "hacked" not in codex_cfg.read_text(encoding="utf-8")
    close_vault_sessions(seal=False)


def _seed_doc(
    db: HarnessDB,
    cfg: HarnessConfig,
    *,
    doc_id: str,
    filename: str,
    topic: str = "Без_темы",
    summary: str = "",
    text: str = "Sample text",
    analysis_status: str = "raw",
) -> Path:
    arch_file = cfg.archive_dir / topic / filename
    arch_file.parent.mkdir(parents=True, exist_ok=True)
    arch_file.write_text(text, encoding="utf-8")
    rel_arch = f"data/archive/{topic}/{filename}"
    db.upsert_document(
        doc_id=doc_id,
        filename=filename,
        original_filename=filename,
        topic=topic,
        summary=summary,
        archive_path=rel_arch,
        source_path=rel_arch,
        md_path=f"data/parsed/{doc_id}.md",
        json_path=f"data/parsed/{doc_id}.json",
        outline=[],
        page_count=1,
        parser_backend="test",
        llm_profile="none",
        quality_tier="raw:no_llm",
        quality_warning="",
        analysis_status=analysis_status,
    )
    return arch_file


def test_ai_review_diff_recorded_and_exposed_in_detail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, db, client = _make_isolated_env(tmp_path, monkeypatch)

    doc_id = "doc_ai_diff_test_001"
    _seed_doc(
        db,
        cfg,
        doc_id=doc_id,
        filename="scan_001.txt",
        topic="Без_темы",
        summary="",
        text="Invoice from Acme GmbH total 500 EUR dated 2026-03-01.",
        analysis_status="raw",
    )

    ok = db.update_document_analysis(
        doc_id=doc_id,
        topic="Финансы/Счета",
        summary="Invoice from Acme GmbH for 500 EUR",
        doc_date="2026-03-01",
        quality_tier="high:external_agent",
        actor="external_agent",
    )
    assert ok is True

    r_det = client.get(f"/api/documents/{doc_id}?include_markdown=0&include_blocks=0")
    assert r_det.status_code == 200
    det = r_det.json()
    diff = det.get("last_ai_diff")
    assert isinstance(diff, dict)
    assert diff["prev_topic"] == "Без_темы"
    assert diff["topic"] == "Финансы/Счета"
    assert diff["prev_doc_date"] == ""
    assert diff["doc_date"] == "2026-03-01"
    assert diff["prev_analysis_status"] == "raw"
    assert diff["analysis_status"] == "verified_agent"
    assert set(diff["changed_fields"]) >= {"topic", "doc_date", "summary", "analysis_status"}
    close_vault_sessions(seal=False)


def test_quarantine_delete_trash_immediate_purge_and_empty_folder_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, db, client = _make_isolated_env(tmp_path, monkeypatch)

    # 1. Quarantine 0-byte empty file + another broken file -> delete single & clear all + block traversal
    q1 = cfg.quarantine_dir / "empty_zero.pdf"
    q1.write_bytes(b"")
    q1.with_name("empty_zero.pdf.error.txt").write_text("Пустой файл (0 байт)", encoding="utf-8")
    q2 = cfg.quarantine_dir / "corrupt_other.pdf"
    q2.write_bytes(b"bad")
    q2.with_name("corrupt_other.pdf.error.txt").write_text("Corrupt header", encoding="utf-8")

    r_qlist = client.get("/api/quarantine")
    assert r_qlist.status_code == 200
    assert len(r_qlist.json()) == 2

    # Path traversal blocked
    assert client.delete("/api/quarantine?filename=../config.toml").status_code == 400
    # Single delete removes file + .error.txt
    r_qdel = client.delete("/api/quarantine?filename=empty_zero.pdf")
    assert r_qdel.status_code == 200 and r_qdel.json()["deleted"] is True
    assert not q1.exists() and not q1.with_name("empty_zero.pdf.error.txt").exists()
    # Clear remaining
    r_qclr = client.delete("/api/quarantine?all=1")
    assert r_qclr.status_code == 200 and r_qclr.json()["deleted_count"] == 1
    assert client.get("/api/quarantine").json() == []

    # 2. Trash soft-delete -> immediate single doc_ids purge & purge_all (active doc stays untouched!)
    for idx in (1, 2, 3):
        did = f"trash_doc_{idx}"
        _seed_doc(db, cfg, doc_id=did, filename=f"doc_{idx}.txt", topic="Без_темы", summary=f"Summary {idx}", text=f"Document {idx}")

    db.soft_delete_documents(["trash_doc_1", "trash_doc_2"])
    assert len(db.list_trashed_documents()) == 2

    # Attempting to purge active doc via doc_ids must NOT delete it
    r_safe = client.post("/api/trash/purge", json={"doc_ids": ["trash_doc_3"]})
    assert r_safe.status_code == 200 and r_safe.json()["deleted_count"] == 0
    assert db.document_exists("trash_doc_3") is True

    # Single trashed item delete works immediately
    r_one = client.post("/api/trash/purge", json={"doc_ids": ["trash_doc_1"]})
    assert r_one.status_code == 200 and r_one.json()["deleted_count"] == 1
    assert len(db.list_trashed_documents()) == 1

    # Immediate Empty All Trash (purge_all=True) clears newly trashed docs right away
    r_all = client.post("/api/trash/purge", json={"purge_all": True})
    assert r_all.status_code == 200 and r_all.json()["deleted_count"] == 1
    assert db.list_trashed_documents() == []
    assert db.document_exists("trash_doc_3") is True

    # 3. Empty folder delete via API
    r_mk = client.post("/api/folders", json={"path": "EmptyTrashFolder"})
    assert r_mk.status_code == 200
    r_df = client.delete("/api/folders?path=EmptyTrashFolder")
    assert r_df.status_code == 200 and r_df.json()["ok"] is True
    close_vault_sessions(seal=False)


def test_antihang_imap_timeout_and_reset_stuck_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, db, client = _make_isolated_env(tmp_path, monkeypatch)

    # 1. Verify IMAP4_SSL receives explicit socket timeout=15.0 (no infinite hang)
    seen_timeouts: list[Any] = []

    class _TimeoutProbeIMAP:
        def __init__(self, host: str, port: int, timeout: Any = None) -> None:
            seen_timeouts.append(timeout)
            raise OSError("probe_stop")

    monkeypatch.setattr(imaplib, "IMAP4_SSL", _TimeoutProbeIMAP)
    monkeypatch.setenv("DOCVAULT_TEST_IMAP_PASS", "secret-pass")
    cfg.raw["imap"] = {
        "enabled": True,
        "accounts": [
            {
                "id": "acct1",
                "host": "imap.example.invalid",
                "port": 993,
                "username": "user@example.invalid",
                "password_env": "DOCVAULT_TEST_IMAP_PASS",
                "use_ssl": True,
                "mailbox": "INBOX",
            }
        ],
    }
    sync_imap_accounts(cfg, db, parser=None, embedder=None)
    assert seen_timeouts == [15.0]

    # 2. Verify JobManager stalled snapshot + /api/system/reset-stuck clears active jobs
    jm = JobManager(max_workers=1)
    with jm._lock:
        jm._jobs["stuck001"] = {
            "job_id": "stuck001",
            "kind": "archive_upgrade",
            "label": "Stuck job",
            "status": "running",
            "phase": "running",
            "current": 1,
            "total": 10,
            "detail": "",
            "error": None,
            "result": None,
            "created_at": "2020-01-01T00:00:00+00:00",
            "started_at": "2020-01-01T00:00:00+00:00",
            "updated_at": "2020-01-01T00:00:00+00:00",
        }
    snap = jm.get("stuck001")
    assert snap is not None and snap["stalled"] is True and snap["idle_sec"] > 180
    assert jm.force_reset_active(stalled_only=True) == 1
    assert jm.get("stuck001")["status"] == "cancelled"
    jm.shutdown(wait=False)

    r_rst = client.post("/api/system/reset-stuck")
    assert r_rst.status_code == 200 and r_rst.json()["ok"] is True
    close_vault_sessions(seal=False)


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_AUTHOR_NAME"] = "Test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    p = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=True, env=env)
    return p.stdout.strip()


def test_smart_github_updater_software_only_vs_pipeline_and_autostash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")

    upstream_work = tmp_path / "upstream_work"
    _git(tmp_path, "clone", str(bare), str(upstream_work))
    _git(upstream_work, "checkout", "-B", "main")

    # Seed minimal repo files
    (upstream_work / ".gitignore").write_text("data/\nconfig.toml\nconfig.toml.user_bak\n.mcp.json\n", encoding="utf-8")
    (upstream_work / "pyproject.toml").write_text('[project]\nname = "docvault"\nversion = "1.4.1"\n', encoding="utf-8")
    shutil.copy2(Path(__file__).resolve().parent.parent / "config.default.toml", upstream_work / "config.default.toml")
    (upstream_work / "src").mkdir()
    (upstream_work / "src" / "parser.py").write_text(
        "PARSE_PIPELINE_VERSION = 2\nCHUNK_PIPELINE_VERSION = 2\nTAG_RULES_VERSION = 2\n", encoding="utf-8"
    )
    (upstream_work / "src" / "db.py").write_text("SCHEMA_VERSION = 6\n# helper v1\n", encoding="utf-8")
    _git(upstream_work, "add", ".")
    _git(upstream_work, "commit", "-m", "init v1.4.1")
    _git(upstream_work, "push", "-u", "origin", "main")

    # Local clone acting as user's DocVault install with Knowledge Base data/
    local_repo = tmp_path / "local_docvault"
    _git(tmp_path, "clone", str(bare), str(local_repo))
    cfg = HarnessConfig.load(local_repo / "config.toml")
    cfg.raw.setdefault("security", {})["encrypt_vault"] = False
    cfg.raw.setdefault("security", {})["use_system_keyring"] = False
    cfg.save()
    cfg = HarnessConfig.load(local_repo / "config.toml")
    cfg.ensure_directories()
    db = HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions)
    kb_file = _seed_doc(
        db,
        cfg,
        doc_id="kb_doc_1",
        filename="my_contract.txt",
        topic="Без_темы",
        summary="Keep safe",
        text="Important user knowledge base document",
    )

    # Case A: Upstream edits src/db.py helper WITHOUT bumping pipeline constants -> software_only, suggest_reanalyze=False
    (upstream_work / "pyproject.toml").write_text('[project]\nname = "docvault"\nversion = "1.4.2"\n', encoding="utf-8")
    (upstream_work / "src" / "db.py").write_text("SCHEMA_VERSION = 6\n# helper v2 UI tweak\n", encoding="utf-8")
    _git(upstream_work, "add", ".")
    _git(upstream_work, "commit", "-m", "v1.4.2 ui and db helper only")
    _git(upstream_work, "push", "origin", "main")

    chk_soft = updater.check_github_updates(cfg, fetch=True, locale="en")
    assert chk_soft["ok"] is True
    assert chk_soft["update_available"] is True
    assert chk_soft["remote_version"] == "1.4.2"
    assert chk_soft["update_kind"] == "software_only"
    assert chk_soft["suggest_reanalyze"] is False
    assert chk_soft["knowledge_base_protected"] is True

    # Dirty local tracked file -> conflicts detected, default apply refuses, autostash=True succeeds & preserves KB!
    (local_repo / "src" / "db.py").write_text("SCHEMA_VERSION = 6\n# local dirty edit\n", encoding="utf-8")
    chk_dirty = updater.check_github_updates(cfg, fetch=True, locale="en")
    assert chk_dirty["dirty_tracked"] is True
    assert "src/db.py" in chk_dirty["dirty_files"]
    assert "src/db.py" in chk_dirty["conflicting_files"]
    assert chk_dirty["can_auto_update"] is False
    assert chk_dirty["can_autostash_update"] is True

    monkeypatch.setattr(updater, "_run_post_update_subprocess", lambda *_a, **_kw: (True, "ok"))
    res_refuse = updater.apply_safe_github_update(cfg, locale="en", autostash=False)
    assert res_refuse["ok"] is False

    res_ok = updater.apply_safe_github_update(cfg, locale="en", autostash=True)
    assert res_ok["ok"] is True and res_ok["updated"] is True
    assert res_ok["stashed_local_changes"] is True
    assert res_ok["suggest_reanalyze"] is False
    # Knowledge base file & DB record untouched
    assert kb_file.read_text(encoding="utf-8") == "Important user knowledge base document"
    assert HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions).document_exists("kb_doc_1")

    # Case B: Upstream bumps PARSE_PIPELINE_VERSION 2 -> 3 -> pipeline_upgrade, suggest_reanalyze=True
    (upstream_work / "pyproject.toml").write_text('[project]\nname = "docvault"\nversion = "1.5.0"\n', encoding="utf-8")
    (upstream_work / "src" / "parser.py").write_text(
        "PARSE_PIPELINE_VERSION = 3\nCHUNK_PIPELINE_VERSION = 2\nTAG_RULES_VERSION = 2\n", encoding="utf-8"
    )
    _git(upstream_work, "add", ".")
    _git(upstream_work, "commit", "-m", "v1.5.0 new OCR extractor")
    _git(upstream_work, "push", "origin", "main")

    chk_pipe = updater.check_github_updates(cfg, fetch=True, locale="en")
    assert chk_pipe["update_available"] is True
    assert chk_pipe["remote_version"] == "1.5.0"
    assert chk_pipe["update_kind"] == "pipeline_upgrade"
    assert chk_pipe["suggest_reanalyze"] is True
    assert "parse_version: 2 -> 3" in chk_pipe["pipeline_changes"]
    close_vault_sessions(seal=False)
