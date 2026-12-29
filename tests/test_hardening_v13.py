"""Hardening, ASGI security, vault lock/rekey, SSE/jobs, and v1.3 MCP coverage tests."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import threading
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import docx
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from src import mcp_server, vault_ipc, web_events, web_ui
from src.config import HarnessConfig
from src.crypto_vault import close_vault_sessions, resolve_runtime_db_path, seal_active_vault_session
from src.db import MAX_CLIQUE_DOCS, HarnessDB
from src.embedder import LocalEmbedder
from src.ingest import ingest_file
from src.parser import DocumentParser, build_parent_child_chunks, validate_tag_regex
from src.reranker import LocalReranker
from src.runtime import get_model_manager
from src.web_events import attach_ipc_bridge, cancel_scheduled_obsidian_exports
from src.web_jobs import JobManager

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def shared_embedder() -> LocalEmbedder:
    """Share the local ONNX embedder across tests without network downloads."""
    return LocalEmbedder(
        model_name="intfloat/multilingual-e5-small",
        cache_dir=(REPO_ROOT / "models" / "embedder").resolve(),
    )


def _clear_unlock_fails() -> None:
    with web_ui._UNLOCK_FAIL_LOCK:
        web_ui._UNLOCK_FAILS.clear()


def _cleanup_ipc_bridge(root_dir: Path) -> None:
    rk = str(root_dir.resolve())
    with web_events._BRIDGE_LOCK:
        web_events._ATTACHED_ROOTS.discard(rk)
    with vault_ipc._LISTENERS_LOCK:
        vault_ipc._IPC_EVENT_LISTENERS.pop(rk, None)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_embedder: LocalEmbedder):
    """Create an isolated encrypted DocVault environment with keyring disabled."""
    monkeypatch.setenv("HARNESS_DISABLE_KEYRING", "1")
    monkeypatch.setenv("HARNESS_MASTER_KEY", "pytest-hardening-key-2026")
    monkeypatch.setenv("HARNESS_SKIP_AUTO_REGISTER", "1")
    _clear_unlock_fails()
    get_model_manager().clear()

    cfg_path = tmp_path / "config.toml"
    shutil.copy2(REPO_ROOT / "config.default.toml", cfg_path)
    cfg = HarnessConfig.load(cfg_path)
    cfg.raw.setdefault("paths", {})
    cfg.raw["paths"]["ocria_cache_dir"] = str((REPO_ROOT / "models" / "ocria-nano").resolve())
    cfg.raw["paths"]["embedder_cache_dir"] = str((REPO_ROOT / "models" / "embedder").resolve())
    cfg.raw["paths"]["reranker_cache_dir"] = str((REPO_ROOT / "models" / "reranker").resolve())
    cfg.raw.setdefault("security", {})["use_system_keyring"] = False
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

    monkeypatch.setattr(HarnessConfig, "load", classmethod(_load_isolated))
    monkeypatch.setattr(mcp_server, "_CFG", cfg)
    monkeypatch.setattr(mcp_server, "_CFG_MTIME", 0.0)
    monkeypatch.setattr(mcp_server, "_DB", db)
    monkeypatch.setattr(mcp_server, "_EMBEDDER", shared_embedder)
    monkeypatch.setattr(mcp_server, "_RERANKER", None)
    monkeypatch.setattr("src.runtime.LocalEmbedder", lambda *a, **kw: shared_embedder)
    monkeypatch.setattr("src.ingest.LocalEmbedder", lambda *a, **kw: shared_embedder)
    monkeypatch.setattr("src.web_ui.LocalEmbedder", lambda *a, **kw: shared_embedder)
    monkeypatch.setattr("src.mcp_server.LocalEmbedder", lambda *a, **kw: shared_embedder)

    try:
        yield SimpleNamespace(
            cfg=cfg,
            db=db,
            parser=parser,
            embedder=shared_embedder,
            tmp_path=tmp_path,
        )
    finally:
        cancel_scheduled_obsidian_exports()
        _clear_unlock_fails()
        _cleanup_ipc_bridge(cfg.root_dir)
        try:
            seal_active_vault_session(cfg, force=False)
        except Exception:
            pass
        close_vault_sessions(seal=False)
        get_model_manager().clear()


def _make_sample_pdf(path: Path, lines: list[str]) -> Path:
    img = Image.new("RGB", (900, 420), "white")
    draw = ImageDraw.Draw(img)
    y = 40
    for line in lines:
        draw.text((40, y), line, fill="black")
        y += 28
    img.save(path, format="PDF")
    return path


def _make_formula_docx(path: Path) -> Path:
    doc = docx.Document()
    doc.add_heading("Spreadsheet Formula Check", level=1)
    doc.add_paragraph("Contract INN 7707083893 dated 10.05.2026.")
    tbl = doc.add_table(rows=2, cols=2)
    tbl.rows[0].cells[0].text = "Formula"
    tbl.rows[0].cells[1].text = "Amount"
    tbl.rows[1].cells[0].text = "=CMD('calc')"
    tbl.rows[1].cells[1].text = "12500"
    doc.save(str(path))
    return path


async def _call_asgi(
    method: str,
    path: str,
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
    scheme: str = "http",
    client: tuple[str, int] = ("127.0.0.1", 54321),
    body: bytes = b"",
    query_string: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": scheme,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query_string,
        "headers": headers or [(b"host", b"127.0.0.1:8765")],
        "client": client,
        "server": ("127.0.0.1", 8765),
    }
    sent_body = False
    status_code = 0
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def receive() -> dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code, resp_headers
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            resp_headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in (message.get("headers") or [])
            }
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body") or b"")

    await web_ui.app(scope, receive, send)
    return status_code, resp_headers, b"".join(chunks)


# ---------------------------------------------------------------------------
# 1. ReDoS, Parser, Clique Cap, Reranker SSRF & Parent-Child Chunking
# ---------------------------------------------------------------------------


def test_hardening_parser_redos_clique_reranker_ssrf_and_parent_chunks(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        validate_tag_regex(r"(a+)+$")
    with pytest.raises(ValueError):
        validate_tag_regex(r"a*")
    compiled = validate_tag_regex(r"INV-\d{4}")
    assert compiled is not None and compiled.search("Code INV-2026") is not None

    md_path = tmp_path / "sample.md"
    md_path.write_text("# Заголовок\n\nТекст документа для проверки full_markdown.\n", encoding="utf-8")
    parsed = DocumentParser().parse(md_path)
    assert "Заголовок" in parsed.full_markdown
    assert "full_markdown" in parsed.full_markdown

    assert MAX_CLIQUE_DOCS == 30

    ssrf_reranker = LocalReranker(llama_url="http://169.254.169.254/latest/meta-data", allow_remote=False)
    with pytest.raises(ValueError):
        ssrf_reranker._validate_llama_url()
    private_reranker = LocalReranker(llama_url="http://10.0.0.5:8080/v1/rerank", allow_remote=False)
    with pytest.raises(ValueError):
        private_reranker._validate_llama_url()
    bad_scheme = LocalReranker(llama_url="file:///etc/passwd", allow_remote=True)
    with pytest.raises(ValueError):
        bad_scheme._validate_llama_url()
    ok_reranker = LocalReranker(llama_url="http://127.0.0.1:8080/v1/rerank", allow_remote=False)
    assert ok_reranker._validate_llama_url() == "http://127.0.0.1:8080/v1/rerank"

    before = "BEFORE_CONTEXT_" * 55
    middle = "TARGET_SLICE_" * 25
    after = "AFTER_CONTEXT_" * 55
    long_text = before + middle + after
    chunks = build_parent_child_chunks(
        [{"page_num": 1, "text": long_text}],
        filename="spec.txt",
        topic="Docs",
        max_chars=400,
        overlap_chars=50,
    )
    assert len(chunks) >= 3
    mid_chunk = next(c for c in chunks if "TARGET_SLICE_" in c["text"])
    assert mid_chunk["text"] in mid_chunk["parent_text"]
    assert "BEFORE_CONTEXT_" in mid_chunk["parent_text"]
    assert "AFTER_CONTEXT_" in mid_chunk["parent_text"]
    assert len(mid_chunk["parent_text"]) > len(mid_chunk["text"])


# ---------------------------------------------------------------------------
# 2. ASGI Security Middleware, Cache Headers, CSP Sandbox & CSV Injection
# ---------------------------------------------------------------------------


def test_hardening_asgi_security_headers_csp_and_spreadsheet_sanitization(env) -> None:
    # Direct non-testclient ASGI checks
    st_evil_host, _, _ = asyncio.run(
        _call_asgi("GET", "/api/health", headers=[(b"host", b"evil.example:8765")])
    )
    assert st_evil_host == 403

    st_testserver_non_tc, _, _ = asyncio.run(
        _call_asgi("GET", "/api/health", headers=[(b"host", b"testserver")])
    )
    assert st_testserver_non_tc == 403

    st_bad_origin, _, _ = asyncio.run(
        _call_asgi(
            "GET",
            "/api/health",
            headers=[
                (b"host", b"127.0.0.1:8765"),
                (b"origin", b"https://127.0.0.1:8765"),
            ],
            scheme="http",
        )
    )
    assert st_bad_origin == 403

    st_evil_origin, _, _ = asyncio.run(
        _call_asgi(
            "POST",
            "/api/backup",
            headers=[
                (b"host", b"127.0.0.1:8765"),
                (b"origin", b"http://evil.example"),
                (b"x-docvault-token", web_ui.SESSION_TOKEN.encode("ascii")),
            ],
        )
    )
    assert st_evil_origin == 403

    st_bad_referer, _, _ = asyncio.run(
        _call_asgi(
            "POST",
            "/api/backup",
            headers=[
                (b"host", b"127.0.0.1:8765"),
                (b"referer", b"https://127.0.0.1:8765/"),
                (b"x-docvault-token", web_ui.SESSION_TOKEN.encode("ascii")),
            ],
            scheme="http",
        )
    )
    assert st_bad_referer == 403

    st_missing_tok, _, _ = asyncio.run(
        _call_asgi(
            "POST",
            "/api/backup",
            headers=[(b"host", b"127.0.0.1:8765")],
        )
    )
    assert st_missing_tok == 403

    client = TestClient(web_ui.app)
    r_enforce_fail = client.post("/api/backup", headers={"X-DocVault-Enforce-Token": "1"})
    assert r_enforce_fail.status_code == 403

    r_enforce_ok = client.post(
        "/api/backup",
        headers={
            "X-DocVault-Enforce-Token": "1",
            "X-DocVault-Token": web_ui.SESSION_TOKEN,
        },
    )
    assert r_enforce_ok.status_code == 200 and r_enforce_ok.json()["ok"] is True

    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "no-cache" in r_home.headers.get("cache-control", "")
    assert r_home.headers.get("x-content-type-options") == "nosniff"
    assert r_home.headers.get("x-frame-options") == "DENY"

    assets_dir = REPO_ROOT / "frontend" / "dist" / "assets"
    asset_files = sorted(assets_dir.glob("*")) if assets_dir.is_dir() else []
    assert asset_files, "Expected prebuilt assets in frontend/dist/assets"
    r_asset = client.get(f"/assets/{asset_files[0].name}")
    assert r_asset.status_code == 200
    assert "immutable" in r_asset.headers.get("cache-control", "")

    pdf_path = _make_sample_pdf(env.tmp_path / "inline_preview.pdf", ["Inline preview document", "INN 7707083893"])
    pdf_ing = ingest_file(pdf_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    pdf_doc_id = pdf_ing["doc_id"]
    r_orig = client.get(f"/api/documents/{pdf_doc_id}/original", params={"inline": 1})
    assert r_orig.status_code == 200
    assert r_orig.headers.get("content-disposition", "").startswith("inline")
    csp = r_orig.headers.get("content-security-policy", "").lower()
    assert "sandbox" in csp and "default-src 'none'" in csp
    assert r_orig.headers.get("x-content-type-options") == "nosniff"

    assert web_ui._sanitize_spreadsheet_cell("=CMD(...)") == "'=CMD(...)"
    assert web_ui._sanitize_spreadsheet_cell("+SUM(A1)") == "'+SUM(A1)"
    assert web_ui._sanitize_spreadsheet_cell("-1+1") == "'-1+1"
    assert web_ui._sanitize_spreadsheet_cell("@evil") == "'@evil"
    assert web_ui._sanitize_spreadsheet_cell("\t=1") == "'\t=1"
    assert web_ui._sanitize_spreadsheet_cell("\r=1") == "'\r=1"
    assert web_ui._sanitize_spreadsheet_cell("SafeText") == "SafeText"
    assert web_ui._sanitize_spreadsheet_cell(123) == 123

    formula_docx = _make_formula_docx(env.tmp_path / "formula.docx")
    f_ing = ingest_file(formula_docx, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    r_csv = client.get(f"/api/documents/{f_ing['doc_id']}/tables/1/csv")
    assert r_csv.status_code == 200
    assert "'=CMD('calc')" in r_csv.text


# ---------------------------------------------------------------------------
# 3. Vault Lock (423), Unlock Rate Limit (429), Recovery Status & Rekey
# ---------------------------------------------------------------------------


def test_hardening_vault_lock_423_rate_limit_429_recovery_and_rekey(env, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_store: dict[tuple[str, str], str] = {}
    fake_keyring = SimpleNamespace(
        get_password=lambda svc, key: fake_store.get((svc, key)),
        set_password=lambda svc, key, val: fake_store.__setitem__((svc, key), val),
    )
    monkeypatch.setitem(sys.modules, "keyring", fake_keyring)

    doc_file = env.tmp_path / "vault_secret.txt"
    doc_file.write_text("Секретный контракт № V-900 от 10.05.2026 ИНН 7707083893.", encoding="utf-8")
    ing = ingest_file(doc_file, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    doc_id = ing["doc_id"]

    client = TestClient(web_ui.app)
    r_bak = client.post("/api/backup")
    assert r_bak.status_code == 200 and r_bak.json()["ok"] is True

    monkeypatch.delenv("HARNESS_MASTER_KEY", raising=False)
    r_lock = client.post("/api/vault/lock")
    assert r_lock.status_code == 200 and r_lock.json()["vault_locked"] is True

    for locked_url in (
        "/api/logs",
        "/api/quarantine",
        "/api/system/update-check",
        "/api/search?q=test",
        "/api/jobs",
    ):
        resp = client.get(locked_url)
        assert resp.status_code == 423, f"Expected 423 for locked {locked_url}, got {resp.status_code}"

    r_rec = client.get("/api/vault/recovery-status")
    assert r_rec.status_code == 200
    rec_data = r_rec.json()
    assert rec_data["encrypt_vault"] is True
    assert rec_data["vault_locked"] is True
    assert rec_data["manual_lock"] is True
    assert rec_data["enc_db_exists"] is True
    assert rec_data["keyring_enabled"] is False
    assert fake_store == {}

    for _ in range(10):
        r_bad = client.post("/api/vault/unlock", json={"passphrase": "bad-password"})
        assert r_bad.status_code == 403
    r_rl = client.post("/api/vault/unlock", json={"passphrase": "bad-password"})
    assert r_rl.status_code == 429

    _clear_unlock_fails()
    r_unlock = client.post(
        "/api/vault/unlock",
        json={"passphrase": "pytest-hardening-key-2026", "remember_keyring": False},
    )
    assert r_unlock.status_code == 200 and r_unlock.json()["vault_locked"] is False

    r_rekey = client.post(
        "/api/vault/rekey",
        json={
            "old_passphrase": "pytest-hardening-key-2026",
            "new_passphrase": "rotated-hardening-key-999",
            "remember_keyring": False,
        },
    )
    assert r_rekey.status_code == 200
    rk = r_rekey.json()
    assert rk["ok"] is True
    assert rk["db_rekeyed"] is True
    assert rk["parsed_rekeyed"] >= 1
    assert rk["backups_rekeyed"] >= 1

    assert client.post("/api/vault/lock").status_code == 200
    assert client.post("/api/vault/unlock", json={"passphrase": "pytest-hardening-key-2026"}).status_code == 403
    assert client.post("/api/vault/unlock", json={"passphrase": "rotated-hardening-key-999"}).status_code == 200

    r_doc = client.get(f"/api/documents/{doc_id}")
    assert r_doc.status_code == 200
    assert "V-900" in r_doc.json()["full_markdown"]
    assert fake_store == {}


# ---------------------------------------------------------------------------
# 4. Health, Manifest, Search, Events PATCH/DELETE, ETag, SSE & Async Jobs
# ---------------------------------------------------------------------------


def test_hardening_endpoints_search_events_render_etag_sse_and_async_jobs(env) -> None:
    client = TestClient(web_ui.app)

    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["ok"] is True and isinstance(r_health.json()["pid"], int)

    r_manifest = client.get("/manifest.json")
    assert r_manifest.status_code == 200
    assert "DocVault" in r_manifest.json()["name"]

    txt_doc = env.tmp_path / "search_probe.txt"
    txt_doc.write_text(
        "Договор аренды холодильного склада от 10.05.2026. ИНН 7707083893. Артикул REF-8821.",
        encoding="utf-8",
    )
    ing_txt = ingest_file(txt_doc, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)
    txt_id = ing_txt["doc_id"]

    for mode, query in (
        ("hybrid", "аренда холодильного склада"),
        ("exact", "7707083893"),
        ("date", "2026-05-10"),
    ):
        r_s = client.get("/api/search", params={"q": query, "mode": mode})
        assert r_s.status_code == 200
        body = r_s.json()
        assert body["query"] == query and body["mode"] == mode
        assert body["total"] >= 1
        assert any(h["doc_id"] == txt_id for h in body["hits"])

    # Events CRUD: POST -> PATCH -> DELETE
    r_ev_create = client.post(
        "/api/events",
        json={"title": "Initial Meeting", "event_date": "2099-04-15", "doc_id": txt_id},
    )
    assert r_ev_create.status_code == 200
    ev_id = r_ev_create.json()["event"]["id"]

    r_ev_patch = client.patch(
        f"/api/events/{ev_id}",
        json={"title": "Updated Meeting", "status": "done", "notes": "Confirmed"},
    )
    assert r_ev_patch.status_code == 200 and r_ev_patch.json()["ok"] is True
    ev_list = client.get("/api/events", params={"include_past": True}).json()
    matched_ev = next(e for e in ev_list if e["id"] == ev_id)
    assert matched_ev["title"] == "Updated Meeting" and matched_ev["status"] == "done"

    r_ev_del = client.delete(f"/api/events/{ev_id}")
    assert r_ev_del.status_code == 200 and r_ev_del.json()["ok"] is True
    assert client.delete(f"/api/events/{ev_id}").status_code == 404

    # include_markdown=0&include_blocks=0 vs =1
    r_light = client.get(f"/api/documents/{txt_id}", params={"include_markdown": 0, "include_blocks": 0})
    assert r_light.status_code == 200
    light_data = r_light.json()
    assert "full_markdown" not in light_data
    assert "pages_preview" not in light_data
    assert "text" not in light_data["pages"][0]
    assert "blocks" not in light_data["pages"][0]

    r_full = client.get(f"/api/documents/{txt_id}", params={"include_markdown": 1, "include_blocks": 1})
    assert r_full.status_code == 200
    full_data = r_full.json()
    assert "REF-8821" in full_data["full_markdown"]
    assert "pages_preview" in full_data
    assert "text" in full_data["pages"][0] and "blocks" in full_data["pages"][0]

    # Render page ETag & 304 Not Modified
    pdf_path = _make_sample_pdf(env.tmp_path / "render_etag.pdf", ["Render ETag Page 1"])
    pdf_id = ingest_file(pdf_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)["doc_id"]
    r_render1 = client.get(f"/api/documents/{pdf_id}/pages/1/render")
    assert r_render1.status_code == 200
    assert r_render1.headers.get("content-type") == "image/png"
    etag = r_render1.headers.get("etag")
    assert etag
    r_render2 = client.get(f"/api/documents/{pdf_id}/pages/1/render", headers={"If-None-Match": etag})
    assert r_render2.status_code == 304

    # EventBus + attach_ipc_bridge + direct ASGI SSE stream (no httpx.ASGITransport!)
    assert web_ui.event_bus.subscriber_count() == 0
    attach_ipc_bridge(env.cfg)

    async def _run_sse_probe() -> tuple[int, str, list[bytes]]:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/events/stream",
            "raw_path": b"/api/events/stream",
            "query_string": b"",
            "headers": [
                (b"host", b"127.0.0.1:8765"),
                (b"cookie", f"dv_token={web_ui.SESSION_TOKEN}".encode("ascii")),
            ],
            "client": ("127.0.0.1", 54321),
            "server": ("127.0.0.1", 8765),
        }
        in_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        status_code = 0
        content_type = ""
        body_chunks: list[bytes] = []
        got_event = asyncio.Event()

        async def receive() -> dict[str, Any]:
            return await in_queue.get()

        async def send(msg: dict[str, Any]) -> None:
            nonlocal status_code, content_type
            if msg["type"] == "http.response.start":
                status_code = int(msg["status"])
                hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in (msg.get("headers") or [])}
                content_type = hdrs.get("content-type", "")
            elif msg["type"] == "http.response.body":
                chunk = msg.get("body") or b""
                if chunk:
                    body_chunks.append(chunk)
                    if b"event: state_changed" in chunk:
                        got_event.set()

        task = asyncio.create_task(web_ui.app(scope, receive, send))
        try:
            for _ in range(40):
                if web_ui.event_bus.subscriber_count() >= 1:
                    break
                await asyncio.sleep(0.01)
            assert web_ui.event_bus.subscriber_count() >= 1

            delivered = vault_ipc._emit_ipc_event(env.cfg, "change", {"probe": "sse_ok"})
            assert delivered >= 1
            await asyncio.wait_for(got_event.wait(), timeout=2.0)
        finally:
            await in_queue.put({"type": "http.disconnect"})
            await asyncio.wait_for(task, timeout=2.0)
        return status_code, content_type, body_chunks

    sse_status, sse_ct, sse_chunks = asyncio.run(_run_sse_probe())
    assert sse_status == 200 and "text/event-stream" in sse_ct
    sse_payload = b"".join(sse_chunks).decode("utf-8")
    assert "event: state_changed" in sse_payload and '"probe":"sse_ok"' in sse_payload
    assert web_ui.event_bus.subscriber_count() == 0

    # JobManager unit lifecycle + cancel
    jm = JobManager(max_workers=2)
    try:
        done_id = jm.submit(
            "unit",
            lambda jid: (jm.update(jid, phase="working", current=1, total=2, detail="step"), {"val": 42})[1],
            total=2,
            label="unit-ok",
        )
        for _ in range(50):
            snap = jm.get(done_id)
            if snap and snap["status"] == "done":
                break
            time.sleep(0.02)
        snap = jm.get(done_id)
        assert snap is not None and snap["status"] == "done" and snap["result"] == {"val": 42}

        started = threading.Event()
        release = threading.Event()

        def _cancellable(jid: str) -> str:
            started.set()
            release.wait(timeout=2.0)
            return "cancelled" if jm.is_cancelled(jid) else "finished"

        cancel_id = jm.submit("unit", _cancellable, total=1, label="unit-cancel")
        assert started.wait(timeout=2.0)
        assert jm.cancel(cancel_id) is True
        release.set()
        for _ in range(50):
            csnap = jm.get(cancel_id)
            if csnap and csnap["status"] == "cancelled":
                break
            time.sleep(0.02)
        csnap = jm.get(cancel_id)
        assert csnap is not None and csnap["status"] == "cancelled"
    finally:
        jm.shutdown(wait=True)

    # /api/upload?async=1 returns 202 + job_id and completes cleanly
    r_async = client.post(
        "/api/upload",
        params={"async": 1},
        files={"file": ("async_note.txt", "Асинхронная загрузка документа № A-77.".encode("utf-8"), "text/plain")},
    )
    assert r_async.status_code == 202
    async_body = r_async.json()
    assert async_body["queued"] is True and async_body["job_id"]
    job_id = async_body["job_id"]

    job_final: dict[str, Any] | None = None
    for _ in range(100):
        rj = client.get(f"/api/jobs/{job_id}")
        assert rj.status_code == 200
        job_final = rj.json()
        if job_final["status"] in {"done", "error", "cancelled"}:
            break
        time.sleep(0.05)
    assert job_final is not None and job_final["status"] == "done"
    assert any(j["job_id"] == job_id for j in client.get("/api/jobs").json())
    async_doc_id = job_final["result"]["doc_id"]
    assert any(d["doc_id"] == async_doc_id for d in client.get("/api/documents").json())


# ---------------------------------------------------------------------------
# 5. New v1.3 MCP Tools, Resources, ResourceTemplate & Prompts
# ---------------------------------------------------------------------------


def test_hardening_mcp_new_tools_resources_template_and_prompts(env) -> None:
    # 1. manage_events (past vs future filtering + CRUD)
    past_ev = mcp_server.manage_events(action="add", title="Past Audit", event_date="2020-01-15", category="deadline")
    fut_ev = mcp_server.manage_events(action="add", title="Future Audit", event_date="2099-06-01", category="deadline")
    assert past_ev["ok"] is True and fut_ev["ok"] is True
    past_id = past_ev["event"]["id"]
    fut_id = fut_ev["event"]["id"]

    future_only = mcp_server.manage_events(action="list", include_past=False)
    future_ids = {e["id"] for e in future_only["events"]}
    assert fut_id in future_ids and past_id not in future_ids

    with_past = mcp_server.manage_events(action="list", include_past=True)
    all_ids = {e["id"] for e in with_past["events"]}
    assert {past_id, fut_id} <= all_ids

    assert mcp_server.manage_events(action="update", event_id=fut_id, notes="Updated note")["ok"] is True
    assert mcp_server.manage_events(action="set_status", event_id=fut_id, status="done")["ok"] is True
    assert mcp_server.manage_events(action="delete", event_id=past_id)["ok"] is True

    # 2. manage_memory
    ms = mcp_server.manage_memory(action="save", topic="Contracts", content="Renewal notice is 30 days.")
    assert ms["ok"] is True
    mem_id = ms["memory_id"]
    ml = mcp_server.manage_memory(action="list", query="Renewal")
    assert ml["ok"] is True and any(m["id"] == mem_id for m in ml["memories"])
    assert mcp_server.manage_memory(action="update", memory_id=mem_id, content="Renewal notice is 45 days.")["ok"] is True
    assert mcp_server.manage_memory(action="delete", memory_id=mem_id)["ok"] is True

    # 3. review_document_tags + compare_documents
    v1_path = env.tmp_path / "contract_v1.txt"
    v1_path.write_text(
        "Договор № 10 от 10.01.2026.\nИНН 7707083893.\nСумма: 10000 руб.\nУсловия базовые.\n",
        encoding="utf-8",
    )
    v1_id = ingest_file(v1_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)["doc_id"]

    v2_path = env.tmp_path / "contract_v2.md"
    v2_path.write_text(
        "Договор № 10 от 20.02.2026.\nИНН 7707083893.\nСумма: 15000 руб.\nУсловия обновлённые.\n\n"
        "| Позиция | Цена |\n| --- | --- |\n| Лицензия | 15000 |\n",
        encoding="utf-8",
    )
    v2_id = ingest_file(v2_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=False)["doc_id"]

    v2_pass = mcp_server.get_document_passport(v2_id, detail="full")
    inn_tag = next(t for t in v2_pass["tags"] if t["tag_type"] == "inn")
    rev_res = mcp_server.review_document_tags(
        [{"tag_id": inn_tag["id"], "status": "verified", "note": "Checked in registry"}]
    )
    assert rev_res["ok"] is True and rev_res["processed"] == 1
    v2_pass_after = mcp_server.get_document_passport(v2_id, detail="full")
    updated_tag = next(t for t in v2_pass_after["tags"] if t["id"] == inn_tag["id"])
    assert updated_tag["status"] == "verified"

    cmp_res = mcp_server.compare_documents(v1_id, v2_id)
    assert cmp_res["ok"] is True
    assert cmp_res["doc_date_diff"]["changed"] is True
    assert cmp_res["table_count_diff"]["delta"] == 1
    assert cmp_res["money_tags_diff"]["added"] or cmp_res["money_tags_diff"]["removed"]
    assert "---" in cmp_res["diff"] and "+++" in cmp_res["diff"]
    assert cmp_res["ev_old"]["d"] == v1_id and cmp_res["ev_new"]["d"] == v2_id

    cmp_trunc = mcp_server.compare_documents(v1_id, v2_id, max_diff_chars=200)
    assert cmp_trunc["diff_truncated"] is True and len(cmp_trunc["diff"]) <= 200

    # 4. list_quarantine
    q_dir = env.cfg.quarantine_dir
    q_dir.mkdir(parents=True, exist_ok=True)
    (q_dir / "broken.pdf").write_bytes(b"%PDF-broken")
    (q_dir / "broken.pdf.error.txt").write_text("Encrypted PDF requires password", encoding="utf-8")
    (q_dir / "broken.pdf.meta.json").write_text('{"attempts": 2, "reason": "password"}', encoding="utf-8")

    q_res = mcp_server.list_quarantine()
    assert q_res["ok"] is True and q_res["count"] == 1
    q_item = q_res["items"][0]
    assert q_item["filename"] == "broken.pdf"
    assert "password" in q_item["error"]
    assert q_item["metadata"]["attempts"] == 2

    # 5. FastMCP Resources, ResourceTemplate & Prompts rendering
    async def _check_mcp_surfaces() -> None:
        r_status = await mcp_server.mcp.read_resource("docvault://status")
        status_json = json.loads(str(r_status.contents[0].content))
        assert status_json["name"] == "DocVault" and "stats" in status_json

        r_folders = await mcp_server.mcp.read_resource("docvault://folders")
        folders_json = json.loads(str(r_folders.contents[0].content))
        assert folders_json["ok"] is True and "folders" in folders_json

        r_pass = await mcp_server.mcp.read_resource(f"docvault://doc/{v2_id}/passport")
        pass_json = json.loads(str(r_pass.contents[0].content))
        assert pass_json["doc_id"] == v2_id

        p_triage = await mcp_server.mcp.render_prompt("triage_inbox", {"limit": 12})
        assert "12" in str(p_triage.messages[0].content)

        p_audit = await mcp_server.mcp.render_prompt("audit_graph", {"doc_id": v2_id, "include_proposed": True})
        assert v2_id in str(p_audit.messages[0].content)

        p_vlm = await mcp_server.mcp.render_prompt("vlm_ocr_queue", {"limit": 7})
        assert "7" in str(p_vlm.messages[0].content)

    asyncio.run(_check_mcp_surfaces())
