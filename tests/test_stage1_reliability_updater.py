"""Stage 1 regression tests: SSE shutdown/restart, port identity, GitHub updater hardening,
post-update resilience, backup isolation, pre-migration snapshots, and full ZIP backup/restore.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src import desktop_integration, launcher, setup_cli, updater, web_ui
from src.config import HarnessConfig
from src.crypto_vault import VaultKeyError, close_vault_sessions, resolve_runtime_db_path, seal_active_vault_session
from src.db import HarnessDB, SCHEMA_VERSION, create_full_archive_backup
from src.modules.release_manifest import compare_pipeline_manifests
from src.runtime import get_model_manager
from src.web_events import EventBus
from src.web_jobs import JobManager

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    encrypt: bool = False,
) -> tuple[HarnessConfig, HarnessDB, TestClient]:
    monkeypatch.setenv("HARNESS_DISABLE_KEYRING", "1")
    if encrypt:
        monkeypatch.setenv("HARNESS_MASTER_KEY", "stage1-test-master-key-2026")
    else:
        monkeypatch.delenv("HARNESS_MASTER_KEY", raising=False)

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
    monkeypatch.setattr(web_ui, "_load_cfg", lambda: cfg)
    monkeypatch.setattr(web_ui, "_runtime", lambda: (cfg, db, None))

    client = TestClient(web_ui.app)
    r_st = client.get("/api/status")
    assert r_st.status_code == 200
    tok = r_st.cookies.get("dv_token") or client.cookies.get("dv_token") or ""
    if tok:
        client.headers.update({"X-DocVault-Token": tok})
    return cfg, db, client


# ---------------------------------------------------------------------------
# 1. EventBus SSE auto-termination & POST /api/system/shutdown
# ---------------------------------------------------------------------------


def test_event_bus_terminates_sse_on_restart_shutdown_and_close_all() -> None:
    async def _run_terminal_kind(kind: str) -> list[str]:
        bus = EventBus()
        gen = bus.subscribe()

        async def _producer() -> None:
            await asyncio.sleep(0.02)
            bus.publish_sync("state_changed", {"kind": kind})

        prod = asyncio.create_task(_producer())
        frames: list[str] = []
        async for frame in gen:
            frames.append(frame)
        await prod
        return frames

    for terminal_kind in ("system_restarting", "system_shutting_down"):
        frames = asyncio.run(_run_terminal_kind(terminal_kind))
        assert len(frames) == 1
        assert terminal_kind in frames[0]

    async def _run_close_all() -> list[str]:
        bus = EventBus()
        gen = bus.subscribe()

        async def _closer() -> None:
            await asyncio.sleep(0.02)
            bus.close_all()

        task = asyncio.create_task(_closer())
        frames: list[str] = []
        async for frame in gen:
            frames.append(frame)
        await task
        bus.reset()
        return frames

    frames_closed = asyncio.run(_run_close_all())
    assert frames_closed == []


def test_shutdown_endpoint_guards_and_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _db, client = _make_env(tmp_path, monkeypatch, encrypt=True)

    # 1) Locked vault -> 423
    monkeypatch.setattr(web_ui, "is_manually_locked", lambda _c: True)
    r_locked = client.post("/api/system/shutdown", json={"force": False})
    assert r_locked.status_code == 423
    monkeypatch.setattr(web_ui, "is_manually_locked", lambda _c: False)

    # 2) Active background job with force=False -> 409
    gate = threading.Event()
    jm = JobManager()
    try:
        jm.submit("archive_upgrade", lambda _jid: gate.wait(2.0), total=5)
        monkeypatch.setattr(web_ui, "job_manager", jm)
        r_busy = client.post("/api/system/shutdown", json={"force": False})
        assert r_busy.status_code == 409
    finally:
        gate.set()

    # 3) No registered uvicorn server -> 202 manual mode
    jm_idle = JobManager()
    monkeypatch.setattr(web_ui, "job_manager", jm_idle)
    monkeypatch.setattr(launcher, "request_graceful_shutdown", lambda delay_sec=0.35: False)
    r_manual = client.post("/api/system/shutdown", json={"force": False})
    assert r_manual.status_code == 202
    assert r_manual.json()["shutting_down"] is False
    assert r_manual.json()["mode"] == "manual"

    # 4) Registered uvicorn server -> 202 graceful mode
    monkeypatch.setattr(launcher, "request_graceful_shutdown", lambda delay_sec=0.35: True)
    r_graceful = client.post("/api/system/shutdown", json={"force": False})
    assert r_graceful.status_code == 202
    assert r_graceful.json()["shutting_down"] is True
    assert r_graceful.json()["mode"] == "graceful"
    assert cfg.vault_id  # sanity


# ---------------------------------------------------------------------------
# 2. Port identity check (/api/health & desktop_integration)
# ---------------------------------------------------------------------------


def test_health_identity_and_port_conflict_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _db, client = _make_env(tmp_path, monkeypatch, encrypt=False)

    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    body = r_health.json()
    assert body["ok"] is True
    assert body["app"] == "docvault"
    assert body["brand"] == "DocVault"
    assert isinstance(body["pid"], int)
    assert body["vault_id"] == cfg.vault_id

    # Spin up a tiny loopback HTTP server simulating (a) foreign app, (b) mismatched vault_id, (c) matching DocVault
    state = {"payload": {"status": "ok", "service": "some-other-app"}}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            data = json.dumps(state["payload"]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:
            return

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg.raw.setdefault("server", {})["web_host"] = "127.0.0.1"
        cfg.raw["server"]["web_port"] = port

        # (a) Foreign HTTP 200 server -> rejected & port_conflict=True
        assert desktop_integration.is_ui_server_running(cfg, timeout=1.0) is False
        res_foreign = desktop_integration.ensure_ui_server_running(cfg, wait_timeout=1.0)
        assert res_foreign["running"] is False
        assert res_foreign["port_conflict"] is True

        # (b) DocVault server with different vault_id -> rejected & port_conflict=True
        state["payload"] = {"ok": True, "app": "docvault", "brand": "DocVault", "pid": 12345, "vault_id": "other-vault"}
        assert desktop_integration.is_ui_server_running(cfg, timeout=1.0) is False
        res_mismatch = desktop_integration.ensure_ui_server_running(cfg, wait_timeout=1.0)
        assert res_mismatch["running"] is False
        assert res_mismatch["port_conflict"] is True

        # (c) Matching DocVault server -> accepted
        state["payload"] = {"ok": True, "app": "docvault", "brand": "DocVault", "pid": 12345, "vault_id": cfg.vault_id}
        assert desktop_integration.is_ui_server_running(cfg, timeout=1.0) is True
        res_ok = desktop_integration.ensure_ui_server_running(cfg, wait_timeout=1.0)
        assert res_ok["running"] is True
        assert res_ok["started"] is False
        assert not res_ok.get("port_conflict")
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 3. GitHub updater hardening & pipeline manifest
# ---------------------------------------------------------------------------


def test_updater_version_redaction_deps_manifest_and_release_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # _read_app_version picks higher semver between pyproject.toml and .docvault_version.json
    proj = tmp_path / "repo"
    proj.mkdir()
    (proj / "pyproject.toml").write_text('[project]\nname = "docvault"\nversion = "1.4.1"\n', encoding="utf-8")
    (proj / ".docvault_version.json").write_text(json.dumps({"version": "1.4.2"}), encoding="utf-8")
    assert updater._read_app_version(proj) == "1.4.2"

    (proj / "pyproject.toml").write_text('[project]\nname = "docvault"\nversion = "1.5.0"\n', encoding="utf-8")
    assert updater._read_app_version(proj) == "1.5.0"

    # _redact_url_credentials strips tokens/passwords from both bare URLs and error strings
    redacted = updater._redact_url_credentials("fatal: unable to access 'https://ghp_secret123@github.com/u/r.git/'")
    assert "ghp_secret123" not in redacted
    assert "https://github.com/u/r.git/" in redacted
    assert updater._redact_url_credentials("https://user:pass@github.com/u/r.git") == "https://github.com/u/r.git"

    # _extract_pyproject_deps ignores version-only bumps
    p1 = tmp_path / "p1.toml"
    p2 = tmp_path / "p2.toml"
    p3 = tmp_path / "p3.toml"
    p1.write_text('[project]\nversion = "1.4.1"\ndependencies = ["fastapi>=0.115", "uvicorn"]\n', encoding="utf-8")
    p2.write_text('[project]\nversion = "1.4.2"\ndependencies = ["uvicorn", "fastapi>=0.115"]\n', encoding="utf-8")
    p3.write_text('[project]\nversion = "1.4.2"\ndependencies = ["fastapi>=0.115", "uvicorn", "httpx"]\n', encoding="utf-8")
    assert updater._extract_pyproject_deps(p1) == updater._extract_pyproject_deps(p2)
    assert updater._extract_pyproject_deps(p1) != updater._extract_pyproject_deps(p3)

    # compare_pipeline_manifests tracks schema_version without suggesting full reanalyze
    changes, update_kind, suggest_reanalyze = compare_pipeline_manifests(
        {"parse_version": 2, "chunk_version": 2, "tag_version": 2, "schema_version": 5},
        {"parse_version": 2, "chunk_version": 2, "tag_version": 2, "schema_version": 6},
        is_newer=True,
    )
    assert update_kind == "pipeline_upgrade"
    assert changes == ["schema_version: 5 -> 6"]
    assert suggest_reanalyze is False

    # _parse_github_release ignores unrelated CHANGELOG hashes and requires zip_name on same line
    unrelated_hash = "a" * 64
    real_hash = "b" * 64
    payload_box: dict[str, Any] = {}

    class _FakeResp:
        status_code = 200
        text = ""

        def json(self) -> dict[str, Any]:
            return payload_box["data"]

    class _FakeClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def __enter__(self) -> "_FakeClient":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def get(self, *_a: Any, **_kw: Any) -> _FakeResp:
            return _FakeResp()

    monkeypatch.setattr(updater.httpx, "Client", _FakeClient)

    payload_box["data"] = {
        "tag_name": "v1.4.2",
        "body": f"Changelog commit {unrelated_hash} fixed bug.\n",
        "assets": [
            {
                "name": "DocVault-v1.4.2.zip",
                "browser_download_url": "https://github.com/u/r/releases/download/v1.4.2/DocVault-v1.4.2.zip",
            }
        ],
    }
    rel_no_match = updater._parse_github_release("u/r")
    assert rel_no_match["sha256"] == ""

    payload_box["data"] = {
        "tag_name": "v1.4.2",
        "body": f"Changelog commit {unrelated_hash}\n`{real_hash}`  DocVault-v1.4.2.zip\n",
        "assets": [
            {
                "name": "DocVault-v1.4.2.zip",
                "browser_download_url": "https://github.com/u/r/releases/download/v1.4.2/DocVault-v1.4.2.zip",
            }
        ],
    }
    rel_match = updater._parse_github_release("u/r")
    assert rel_match["sha256"] == real_hash


def test_mode_b_fetch_error_caches_checked_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "release_install"
    root.mkdir()
    shutil.copy2(REPO_ROOT / "config.default.toml", root / "config.default.toml")
    (root / "pyproject.toml").write_text('[project]\nname = "docvault"\nversion = "1.4.1"\n', encoding="utf-8")
    cfg = HarnessConfig.load(root / "config.toml")
    cfg.raw.setdefault("server", {})["github_repo"] = "user/docvault"
    cfg.raw.setdefault("security", {})["encrypt_vault"] = False
    cfg.save()
    cfg = HarnessConfig.load(root / "config.toml")
    cfg.ensure_directories()

    monkeypatch.setattr(updater, "_has_working_git", lambda _repo: False)

    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("network offline https://ghp_topsecret@github.com/user/docvault")

    monkeypatch.setattr(updater, "_parse_github_release", _boom)

    res = updater.check_github_updates(cfg, fetch=True)
    assert res["ok"] is False
    assert "ghp_topsecret" not in str(res.get("error") or "")
    cached = json.loads((cfg.logs_dir / "update_check.json").read_text(encoding="utf-8"))
    assert cached.get("checked_at")


def test_git_untracked_collision_blocks_auto_and_succeeds_with_autostash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not installed")

    def _git(cwd: Path, *args: str) -> None:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"

    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", str(remote))

    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "test@docvault.local")
    _git(seed, "config", "user.name", "DocVault Test")
    shutil.copy2(REPO_ROOT / "config.default.toml", seed / "config.default.toml")
    (seed / "pyproject.toml").write_text('[project]\nname = "docvault"\nversion = "1.4.1"\ndependencies = []\n', encoding="utf-8")
    (seed / "src").mkdir()
    (seed / "src" / "a.py").write_text("X = 1\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "init")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "-u", "origin", "main")

    local = tmp_path / "local"
    _git(tmp_path, "clone", str(remote), str(local))
    _git(local, "config", "user.email", "test@docvault.local")
    _git(local, "config", "user.name", "DocVault Test")

    # Push a new commit adding src/new_mod.py to remote
    (seed / "src" / "new_mod.py").write_text("Y = 2\n", encoding="utf-8")
    _git(seed, "add", "src/new_mod.py")
    _git(seed, "commit", "-m", "add new_mod")
    _git(seed, "push", "origin", "main")

    # Create a colliding untracked file in local/src/new_mod.py
    (local / "src" / "new_mod.py").write_text("LOCAL_UNTRACKED = 99\n", encoding="utf-8")

    cfg = HarnessConfig.load(local / "config.toml")
    cfg.raw.setdefault("security", {})["encrypt_vault"] = False
    cfg.raw.setdefault("security", {})["use_system_keyring"] = False
    cfg.save()
    cfg = HarnessConfig.load(local / "config.toml")
    cfg.ensure_directories()

    chk = updater.check_github_updates(cfg, fetch=True)
    assert chk["update_available"] is True
    assert "src/new_mod.py" in chk["dirty_files"]
    assert "src/new_mod.py" in chk["conflicting_files"]
    assert chk["can_auto_update"] is False
    assert chk["can_autostash_update"] is True

    # Apply with autostash=True moves colliding untracked file aside and fast-forwards cleanly
    monkeypatch.setattr(updater, "_run_post_update_subprocess", lambda _cfg, **_kw: (True, "ok"))
    res = updater.apply_safe_github_update(cfg, autostash=True)
    assert res["ok"] is True
    assert res["updated"] is True
    assert (local / "src" / "new_mod.py").read_text(encoding="utf-8") == "Y = 2\n"


# ---------------------------------------------------------------------------
# 4. setup_cli.run_post_update locked & live-coordinator safety + doctor globs
# ---------------------------------------------------------------------------


def test_post_update_locked_and_coordinator_defer_and_doctor_backups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _db, _client = _make_env(tmp_path, monkeypatch, encrypt=False)

    # 1) Live coordinator responding to ping defers DB migration without error
    monkeypatch.setattr(setup_cli, "generate_mcp_configs", lambda _cfg: {})
    monkeypatch.setattr("src.vault_ipc._socket_call", lambda _d, _p, timeout=0.3: {"ok": True})
    res_defer = setup_cli.run_post_update(cfg, install_deps=False)
    assert res_defer["ok"] is True
    assert res_defer["schema_migration"] == "deferred_until_restart"

    # 2) VaultKeyError (vault locked) defers DB migration cleanly instead of crashing
    monkeypatch.setattr("src.vault_ipc._socket_call", lambda _d, _p, timeout=0.3: None)

    def _raise_locked(_cfg: Any) -> Path:
        raise VaultKeyError("Vault is locked")

    monkeypatch.setattr(setup_cli, "resolve_runtime_db_path", _raise_locked)
    res_locked = setup_cli.run_post_update(cfg, install_deps=False)
    assert res_locked["ok"] is True
    assert res_locked["vault_locked"] is True
    assert res_locked["schema_migration"] == "deferred_until_unlock"

    # 3) run_doctor recognizes full_backup_*.zip / shutdown_*.db* / pre_migrate_*.db*
    cfg.raw["paths"]["embedder_cache_dir"] = str(REPO_ROOT / "models" / "embedder")
    cfg.raw["paths"]["ocria_cache_dir"] = str(REPO_ROOT / "models" / "ocria-nano")
    cfg.raw.setdefault("reranker", {})["enabled"] = False
    zip_bak = cfg.backups_dir / "full_backup_20261226_120000.zip"
    zip_bak.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    doc = setup_cli.run_doctor(cfg)
    assert doc["latest_backup"] is not None
    assert Path(doc["latest_backup"]).name == zip_bak.name


# ---------------------------------------------------------------------------
# 5. Backup isolation, pre-migration snapshot, full ZIP backup/restore & download
# ---------------------------------------------------------------------------


def test_shutdown_backups_isolated_from_regular_harness_backups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Encrypted VaultSession isolation
    cfg_enc, db_enc, _ = _make_env(tmp_path / "enc", monkeypatch, encrypt=True)
    b1 = db_enc.checkpoint_and_backup(cfg_enc.backups_dir, keep_count=3)
    b2 = db_enc.checkpoint_and_backup(cfg_enc.backups_dir, keep_count=3)
    assert b1.name.startswith("harness_") and b2.name.startswith("harness_")

    s1 = seal_active_vault_session(cfg_enc, backups_dir=cfg_enc.backups_dir, keep_count=1, backup_prefix="shutdown")
    s2 = seal_active_vault_session(cfg_enc, backups_dir=cfg_enc.backups_dir, keep_count=1, backup_prefix="shutdown")
    assert s1 and Path(s1["backup_enc"]).name.startswith("shutdown_")
    assert s2 and Path(s2["backup_enc"]).name.startswith("shutdown_")
    # Both regular harness_* backups MUST survive shutdown_* rotation!
    assert len(list(cfg_enc.backups_dir.glob("harness_*.db.enc"))) == 2
    assert len(list(cfg_enc.backups_dir.glob("shutdown_*.db.enc"))) == 1
    close_vault_sessions(seal=False)

    # Plaintext DB isolation
    cfg_pl, db_pl, _ = _make_env(tmp_path / "plain", monkeypatch, encrypt=False)
    db_pl.checkpoint_and_backup(cfg_pl.backups_dir, keep_count=3)
    db_pl.checkpoint_and_backup(cfg_pl.backups_dir, keep_count=3)
    db_pl.checkpoint_and_backup(cfg_pl.backups_dir, keep_count=1, prefix="shutdown")
    db_pl.checkpoint_and_backup(cfg_pl.backups_dir, keep_count=1, prefix="shutdown")
    assert len(list(cfg_pl.backups_dir.glob("harness_*.db"))) == 2
    assert len(list(cfg_pl.backups_dir.glob("shutdown_*.db"))) == 1


def test_pre_migration_snapshot_created_on_v4_to_v6_upgrade(tmp_path: Path) -> None:
    db_dir = tmp_path / "data" / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / "harness.db"
    backups_dir = tmp_path / "data" / "backups"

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
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO documents (doc_id, filename, source_path, archive_path, md_path, json_path, topic, created_at, updated_at)
            VALUES ('legacy1', 'old.pdf', 'old.pdf', 'archive/old.pdf', 'parsed/old.md', 'parsed/old.json', 'Inbox', '2026-01-01', '2026-01-01');
            PRAGMA user_version = 4;
            """
        )

    db = HarnessDB(db_path, embedding_dim=384)
    assert db.schema_version == SCHEMA_VERSION
    migs = list(backups_dir.glob(f"pre_migrate_v4_to_v{SCHEMA_VERSION}_*.db"))
    assert len(migs) == 1
    with sqlite3.connect(str(migs[0])) as snap:
        assert int(snap.execute("PRAGMA user_version").fetchone()[0]) == 4
        assert int(snap.execute("SELECT COUNT(*) FROM documents").fetchone()[0]) == 1


def test_full_zip_backup_reset_restore_download_and_malicious_zip_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, db, client = _make_env(tmp_path, monkeypatch, encrypt=True)

    # Create real files in archive/, originals/, parsed/ and index a document row
    arch_file = cfg.archive_dir / "Finance" / "invoice_2026.txt"
    orig_file = cfg.originals_dir / "invoice_2026.txt"
    parsed_md = cfg.parsed_dir / "doc001.md"
    arch_file.parent.mkdir(parents=True, exist_ok=True)
    arch_file.write_text("Invoice total 420 EUR", encoding="utf-8")
    orig_file.write_text("Invoice total 420 EUR", encoding="utf-8")
    parsed_md.write_text("# Invoice 2026\nTotal: 420 EUR", encoding="utf-8")

    with db._connect() as conn:
        conn.execute(
            """
            INSERT INTO documents
            (doc_id, filename, source_path, archive_path, md_path, json_path, topic, original_filename, original_path, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "doc001",
                "invoice_2026.txt",
                str(orig_file),
                str(arch_file),
                str(parsed_md),
                str(cfg.parsed_dir / "doc001.json"),
                "Finance",
                "invoice_2026.txt",
                str(orig_file),
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()

    # 1) Full ZIP backup API + listing + download endpoint
    r_full = client.post("/api/backups/full")
    assert r_full.status_code == 200
    full_data = r_full.json()
    assert full_data["ok"] is True
    full_zip = Path(full_data["bundle_path"])
    assert full_zip.is_file() and full_zip.name.startswith("full_backup_") and full_zip.suffix == ".zip"
    assert full_data["files_archived"] >= 4

    r_list = client.get("/api/backups")
    assert r_list.status_code == 200
    items = {b["name"]: b for b in r_list.json()}
    assert full_zip.name in items
    assert items[full_zip.name]["kind"] == "full_bundle"
    assert items[full_zip.name]["encrypted"] is True

    r_dl = client.get(f"/api/backups/{full_zip.name}/download")
    assert r_dl.status_code == 200
    assert r_dl.content[:2] == b"PK"

    # Path traversal blocked on download
    r_bad_dl = client.get("/api/backups/..%2Fconfig.toml/download")
    assert r_bad_dl.status_code in (400, 404)

    # 2) reset-vault creates pre_reset_*.zip AND wipes DB + files
    r_reset = client.post(
        "/api/system/reset-vault",
        json={"confirm": "RESET DOCVAULT", "create_backup_first": True},
    )
    assert r_reset.status_code == 200
    reset_data = r_reset.json()
    assert Path(reset_data["backup_path"]).is_file()
    pre_reset_zip = Path(reset_data["bundle_path"])
    assert pre_reset_zip.is_file() and pre_reset_zip.name.startswith("pre_reset_") and pre_reset_zip.suffix == ".zip"
    assert not arch_file.exists()
    assert not orig_file.exists()
    assert db.get_document_passport("doc001") is None

    # 3) Restore pre_reset_*.zip via API -> restores BOTH SQLite doc AND archive/originals files!
    r_restore = client.post("/api/backups/restore", json={"backup_name": pre_reset_zip.name})
    assert r_restore.status_code == 200
    rest_data = r_restore.json()
    assert rest_data["ok"] is True
    assert rest_data["bundle_restored"] is True
    assert rest_data["files_restored"] >= 3
    assert arch_file.is_file() and arch_file.read_text(encoding="utf-8") == "Invoice total 420 EUR"
    assert orig_file.is_file() and orig_file.read_text(encoding="utf-8") == "Invoice total 420 EUR"
    assert db.get_document_passport("doc001") is not None

    # 4) Malicious ZIP with path traversal is rejected cleanly without touching disk/DB
    evil_zip = cfg.backups_dir / "full_backup_evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", "pwned")
        zf.writestr("manifest.json", json.dumps({"format": "docvault_full_backup_v1", "db_member": "db/x.db"}))
    bad_res = db.restore_backup(evil_zip, cfg=cfg)
    assert bad_res["ok"] is False
    assert not (cfg.backups_dir.parent / "escape.txt").exists()

    # Cleanup
    close_vault_sessions(seal=False)
    get_model_manager().clear()
