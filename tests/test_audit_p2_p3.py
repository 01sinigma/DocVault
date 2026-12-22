"""Targeted regression tests for Wave 2 P2 and P3 audit fixes."""

from __future__ import annotations

import asyncio
import email.message
try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
import tomllib
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src import (
    hardware,
    ingest as ingest_mod,
    mcp_server,
    parser as parser_mod,
    setup_cli,
    upgrade_engine,
    web_ui,
)
from src.config import HarnessConfig
from src.crypto_vault import (
    VaultSession,
    close_vault_sessions,
    resolve_runtime_db_path,
    seal_active_vault_session,
    set_manual_lock,
    vault_file_lock,
)
from src.db import HarnessDB
from src.embedder import LocalEmbedder
from src.hardware import get_resource_guard
from src.ingest import ingest_file
from src.logging_utils import _mask_string, sanitize_diagnostics_payload
from src.parser import DEFAULT_TAG_DEFINITIONS, DocumentParser, validate_tag_regex
from src.runtime import get_model_manager
from src.upgrade_engine import run_archive_upgrade
from src.web_events import EventBus, cancel_scheduled_obsidian_exports
from src.web_jobs import JobManager

REPO_ROOT = Path(__file__).resolve().parent.parent


class _FakeEmbedder:
    """Deterministic normalized float32 embedder avoiding ONNX downloads."""

    def __init__(self, dim: int = 384) -> None:
        self.dim = int(dim)

    def _vec(self, text: str) -> np.ndarray:
        digest = hashlib.sha256(str(text).encode("utf-8")).digest()
        raw = np.frombuffer(
            (digest * ((self.dim * 4 // len(digest)) + 1))[: self.dim * 4],
            dtype=np.uint8,
        )
        arr = (raw.astype(np.float32)[: self.dim] - 127.5) / 127.5
        norm = float(np.linalg.norm(arr))
        if norm < 1e-8:
            arr = np.ones(self.dim, dtype=np.float32)
            norm = float(np.linalg.norm(arr))
        return (arr / norm).astype(np.float32)

    def embed_passages(self, texts: Any) -> list[np.ndarray]:
        return [self._vec(t) for t in texts]

    def embed_query(self, query: str) -> np.ndarray:
        return self._vec(query)


def _clear_unlock_fails() -> None:
    with web_ui._UNLOCK_FAIL_LOCK:
        web_ui._UNLOCK_FAILS.clear()


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolated encrypted HarnessConfig + VaultSession + HarnessDB + fake embedder in tmp_path."""
    monkeypatch.setenv("HARNESS_DISABLE_KEYRING", "1")
    monkeypatch.setenv("HARNESS_MASTER_KEY", "pytest-audit-p2p3-key-2026")
    monkeypatch.setenv("HARNESS_SKIP_AUTO_REGISTER", "1")
    _clear_unlock_fails()
    get_model_manager().clear()
    get_resource_guard().reset_gpu_circuit()
    get_resource_guard().reset_controller()

    cfg_path = tmp_path / "config.toml"
    shutil.copy2(REPO_ROOT / "config.default.toml", cfg_path)
    cfg = HarnessConfig.load(cfg_path)
    cfg.raw.setdefault("paths", {})
    cfg.raw["paths"]["ocria_cache_dir"] = str(tmp_path / "models" / "ocria-nano")
    cfg.raw["paths"]["embedder_cache_dir"] = str(tmp_path / "models" / "embedder")
    cfg.raw["paths"]["reranker_cache_dir"] = str(tmp_path / "models" / "reranker")
    cfg.raw.setdefault("security", {})["use_system_keyring"] = False
    cfg.save()
    cfg.ensure_directories()

    fake_embedder = _FakeEmbedder(dim=cfg.embedding_dimensions)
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
    monkeypatch.setattr(mcp_server, "_EMBEDDER", fake_embedder)
    monkeypatch.setattr(mcp_server, "_RERANKER", None)
    monkeypatch.setattr("src.runtime.LocalEmbedder", lambda *a, **kw: fake_embedder)
    monkeypatch.setattr("src.ingest.LocalEmbedder", lambda *a, **kw: fake_embedder)
    monkeypatch.setattr("src.web_ui.LocalEmbedder", lambda *a, **kw: fake_embedder)
    monkeypatch.setattr("src.mcp_server.LocalEmbedder", lambda *a, **kw: fake_embedder)

    try:
        yield SimpleNamespace(
            cfg=cfg,
            db=db,
            parser=parser,
            embedder=fake_embedder,
            tmp_path=tmp_path,
        )
    finally:
        cancel_scheduled_obsidian_exports()
        _clear_unlock_fails()
        get_resource_guard().reset_gpu_circuit()
        get_resource_guard().reset_controller()
        try:
            set_manual_lock(cfg, False)
        except Exception:
            pass
        try:
            seal_active_vault_session(cfg, force=False)
        except Exception:
            pass
        close_vault_sessions(seal=False)
        get_model_manager().clear()


# ---------------------------------------------------------------------------
# 1. Microbatcher (src/embedder.py)
# ---------------------------------------------------------------------------


def _make_fake_guard(active_slots: int = 0) -> Any:
    return SimpleNamespace(
        active_ingest_slots=active_slots,
        status=lambda: {"pressure_level": "normal"},
        inference_slot=lambda _c: nullcontext(),
    )


def test_microbatcher_concurrent_leaders_no_serialization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.embedder.get_resource_guard", lambda: _make_fake_guard(active_slots=0))
    emb = LocalEmbedder(
        "test-plain",
        tmp_path / "emb",
        batch_size=32,
        concurrency=2,
        microbatch_window_ms=15.0,
    )
    t1_entered = threading.Event()
    t2_entered = threading.Event()
    release_t1 = threading.Event()
    concurrent_ok: list[bool] = []
    results: dict[str, list[np.ndarray]] = {}
    errors: list[BaseException] = []

    def _fake_run(items: list[str]) -> list[np.ndarray]:
        if items == ["doc1"]:
            t1_entered.set()
            concurrent_ok.append(release_t1.wait(timeout=2.0))
            return [np.array([1.0], dtype=np.float32)]
        t2_entered.set()
        release_t1.set()
        return [np.array([2.0], dtype=np.float32) for _ in items]

    monkeypatch.setattr(emb, "_run_embed_guarded", _fake_run)

    def _call(name: str, text: str) -> None:
        try:
            results[name] = emb.embed_passages([text])
        except BaseException as exc:
            errors.append(exc)

    th1 = threading.Thread(target=_call, args=("t1", "doc1"))
    th2 = threading.Thread(target=_call, args=("t2", "doc2"))
    th1.start()
    assert t1_entered.wait(timeout=1.0)
    th2.start()
    assert t2_entered.wait(timeout=1.0)
    th1.join(timeout=2.0)
    th2.join(timeout=2.0)

    assert not errors
    assert concurrent_ok == [True]
    assert len(results["t1"]) == 1 and float(results["t1"][0][0]) == 1.0
    assert len(results["t2"]) == 1 and float(results["t2"][0][0]) == 2.0


def test_microbatcher_leader_returns_without_draining_later_arrivals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("src.embedder.get_resource_guard", lambda: _make_fake_guard(active_slots=0))
    emb = LocalEmbedder(
        "test-plain",
        tmp_path / "emb",
        batch_size=32,
        concurrency=1,
        microbatch_window_ms=10.0,
    )
    t1_entered = threading.Event()
    t1_release = threading.Event()
    t2_entered = threading.Event()
    t2_release = threading.Event()
    results: dict[str, list[np.ndarray]] = {}
    errors: list[BaseException] = []

    def _fake_run(items: list[str]) -> list[np.ndarray]:
        if items == ["first"]:
            t1_entered.set()
            assert t1_release.wait(timeout=2.0)
            return [np.array([10.0], dtype=np.float32)]
        t2_entered.set()
        assert t2_release.wait(timeout=2.0)
        return [np.array([20.0], dtype=np.float32) for _ in items]

    monkeypatch.setattr(emb, "_run_embed_guarded", _fake_run)

    def _worker(name: str, text: str) -> None:
        try:
            results[name] = emb.embed_passages([text])
        except BaseException as exc:
            errors.append(exc)

    th1 = threading.Thread(target=_worker, args=("t1", "first"))
    th1.start()
    assert t1_entered.wait(timeout=1.0)

    th2 = threading.Thread(target=_worker, args=("t2", "second"))
    th2.start()
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        with emb._mb_cond:
            if len(emb._mb_pending) == 1:
                break
        time.sleep(0.005)
    assert len(emb._mb_pending) == 1

    # Release Leader 1 while Leader 2's batch remains blocked on t2_release.
    t1_release.set()
    th1.join(timeout=1.0)
    assert not th1.is_alive()
    assert len(results["t1"]) == 1 and float(results["t1"][0][0]) == 10.0
    assert th2.is_alive()
    assert t2_entered.wait(timeout=1.0)

    t2_release.set()
    th2.join(timeout=1.0)
    assert not th2.is_alive()
    assert not errors
    assert len(results["t2"]) == 1 and float(results["t2"][0][0]) == 20.0


def test_microbatcher_keyboard_interrupt_propagates_and_wakes_followers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("src.embedder.get_resource_guard", lambda: _make_fake_guard(active_slots=0))
    emb = LocalEmbedder(
        "test-plain",
        tmp_path / "emb",
        batch_size=32,
        concurrency=1,
        microbatch_window_ms=10.0,
    )
    t1_entered = threading.Event()
    raise_now = threading.Event()
    caught: dict[str, BaseException] = {}

    def _fake_run(items: list[str]) -> list[np.ndarray]:
        t1_entered.set()
        assert raise_now.wait(timeout=2.0)
        raise KeyboardInterrupt("simulated ctrl-c")

    monkeypatch.setattr(emb, "_run_embed_guarded", _fake_run)

    def _worker(name: str, text: str) -> None:
        try:
            emb.embed_passages([text])
        except BaseException as exc:
            caught[name] = exc

    th1 = threading.Thread(target=_worker, args=("leader", "item1"))
    th1.start()
    assert t1_entered.wait(timeout=1.0)

    th2 = threading.Thread(target=_worker, args=("follower", "item2"))
    th2.start()
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        with emb._mb_cond:
            if len(emb._mb_pending) == 1:
                break
        time.sleep(0.005)
    assert len(emb._mb_pending) == 1

    raise_now.set()
    th1.join(timeout=1.0)
    th2.join(timeout=1.0)
    assert not th1.is_alive()
    assert not th2.is_alive()
    assert isinstance(caught.get("leader"), KeyboardInterrupt)
    assert isinstance(caught.get("follower"), KeyboardInterrupt)


# ---------------------------------------------------------------------------
# 2. PDF chunking & Parser (src/parser.py)
# ---------------------------------------------------------------------------


def test_parser_pool_size_typeerror_disables_pool_supported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    class _FakeLiteParse:
        def __init__(self, **kwargs: Any) -> None:
            calls.append(dict(kwargs))
            if "pool_size" in kwargs:
                raise TypeError("unexpected keyword argument 'pool_size'")

        def parse(self, _path: Any) -> Any:
            return SimpleNamespace(pages=[SimpleNamespace(page_num=1, markdown="ok page", blocks=[])])

        def close(self) -> None:
            pass

    monkeypatch.setitem(sys.modules, "liteparse", SimpleNamespace(LiteParse=_FakeLiteParse))
    p = DocumentParser(cache_dir=tmp_path / "ocria", pool_size=2, parse_timeout=30.0)
    assert p._pool_supported is True
    try:
        lp = p._load_liteparse()
        assert lp is not None
        assert p._pool_supported is False
        assert any("pool_size" in c for c in calls)

        split_called = False

        def _should_not_split(*_a: Any, **_kw: Any):
            nonlocal split_called
            split_called = True
            return (12, [(0, b"a"), (6, b"b")])

        monkeypatch.setattr(parser_mod, "_split_pdf_bytes_chunks", _should_not_split)
        assert p._parse_pdf_parallel_chunks(tmp_path / "dummy.pdf") is None
        assert split_called is False
    finally:
        p.close()


def test_parse_pdf_parallel_chunks_mismatch_and_non_contiguous_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_pdf = tmp_path / "sample.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4 dummy")
    monkeypatch.setattr(parser_mod, "_split_pdf_bytes_chunks", lambda *_a: (12, [(0, b"a"), (6, b"b")]))
    monkeypatch.setattr(parser_mod, "get_resource_guard", lambda: _make_fake_guard(active_slots=0))

    class _MismatchLiteParse:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def parse(self, _data: bytes) -> Any:
            # 5 pages instead of expected 6
            return SimpleNamespace(pages=[SimpleNamespace(markdown="txt", blocks=[]) for _ in range(5)])

        def close(self) -> None:
            pass

    monkeypatch.setitem(sys.modules, "liteparse", SimpleNamespace(LiteParse=_MismatchLiteParse))
    p = DocumentParser(cache_dir=tmp_path / "ocria", pool_size=2)
    try:
        assert p._parse_pdf_parallel_chunks(fake_pdf) is None

        # Duplicate page numbers
        monkeypatch.setattr(
            p,
            "_extract_liteparse_pages",
            lambda _res, *, offset=0, is_visual=True, expected_pages=None: [
                {"page_num": i, "text": "x", "blocks": [], "needs_vlm_ocr": False} for i in range(1, 7)
            ],
        )
        assert p._parse_pdf_parallel_chunks(fake_pdf) is None

        # Non-contiguous page numbers (gap at page 7)
        def _gap_extract(_res: Any, *, offset: int = 0, is_visual: bool = True, expected_pages: int | None = None):
            start = 1 if offset == 0 else 8
            return [
                {"page_num": start + i, "text": "x", "blocks": [], "needs_vlm_ocr": False}
                for i in range(expected_pages or 0)
            ]

        monkeypatch.setattr(p, "_extract_liteparse_pages", _gap_extract)
        assert p._parse_pdf_parallel_chunks(fake_pdf) is None
    finally:
        p.close()


def test_extract_liteparse_pages_formfeed_preserves_empty_and_trims_trailing() -> None:
    p = DocumentParser(min_chars_per_page=10)

    res_empty_mid = SimpleNamespace(markdown="Page 1 text here\f\fPage 3 text here", blocks=[])
    pages_mid = p._extract_liteparse_pages(res_empty_mid, expected_pages=3)
    assert pages_mid is not None
    assert [pg["page_num"] for pg in pages_mid] == [1, 2, 3]
    assert pages_mid[0]["text"] == "Page 1 text here"
    assert pages_mid[1]["text"] == ""
    assert pages_mid[1]["needs_vlm_ocr"] is True
    assert pages_mid[2]["text"] == "Page 3 text here"

    res_trailing = SimpleNamespace(markdown="Page 1 text here\fPage 2 text here\f   ", blocks=[])
    pages_tr = p._extract_liteparse_pages(res_trailing, expected_pages=2)
    assert pages_tr is not None
    assert [pg["page_num"] for pg in pages_tr] == [1, 2]
    assert pages_tr[1]["text"] == "Page 2 text here"

    # Two trailing blanks cannot silently match expected_pages=1
    res_extra = SimpleNamespace(markdown="Only page\f\f", blocks=[])
    assert p._extract_liteparse_pages(res_extra, expected_pages=1) is None


def test_parse_pdf_parallel_chunks_fail_fast_cancels_pending_promptly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_pdf = tmp_path / "failfast.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4 dummy")
    monkeypatch.setattr(parser_mod, "_split_pdf_bytes_chunks", lambda *_a: (12, [(0, b"boom"), (6, b"slow")]))
    monkeypatch.setattr(parser_mod, "get_resource_guard", lambda: _make_fake_guard(active_slots=0))
    release_slow = threading.Event()

    class _FailFastLiteParse:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def parse(self, data: bytes) -> Any:
            if data == b"boom":
                raise RuntimeError("chunk error")
            release_slow.wait(timeout=5.0)
            return SimpleNamespace(pages=[SimpleNamespace(markdown="late", blocks=[]) for _ in range(6)])

        def close(self) -> None:
            pass

    monkeypatch.setitem(sys.modules, "liteparse", SimpleNamespace(LiteParse=_FailFastLiteParse))
    p = DocumentParser(cache_dir=tmp_path / "ocria", pool_size=2)
    try:
        t0 = time.monotonic()
        out = p._parse_pdf_parallel_chunks(fake_pdf)
        elapsed = time.monotonic() - t0
        assert out is None
        assert elapsed < 1.0
    finally:
        release_slow.set()
        p.close()


def test_parse_doc_with_warning_passes_resolved_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc_file = tmp_path / "-foo.doc"
    doc_file.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)
    monkeypatch.chdir(tmp_path)
    expected_abs = str(doc_file.resolve())

    recorded: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        recorded.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="extracted text")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    for target_tool in ("textutil", "antiword", "libreoffice"):
        recorded.clear()
        monkeypatch.setattr(shutil, "which", lambda name, t=target_tool: f"/usr/bin/{name}" if name == t else None)
        if target_tool == "libreoffice":
            def _lo_run(cmd: list[str], **_kwargs: Any) -> Any:
                recorded.append(list(cmd))
                out_dir = Path(cmd[cmd.index("--outdir") + 1])
                (out_dir / f"{doc_file.stem}.txt").write_text("lo extracted", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="")

            monkeypatch.setattr(subprocess, "run", _lo_run)
        else:
            monkeypatch.setattr(subprocess, "run", _fake_run)

        text, warn = DocumentParser._parse_doc_with_warning(Path("-foo.doc"))
        assert text
        assert warn == ""
        assert len(recorded) == 1
        arg_path = recorded[0][-1]
        assert arg_path == expected_abs
        assert Path(arg_path).is_absolute()
        assert not arg_path.startswith("-")


def test_parse_eml_and_msg_enforce_attachment_caps_and_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(parser_mod, "_MAX_EMAIL_ATTACHMENTS", 2)
    monkeypatch.setattr(parser_mod, "_MAX_EMAIL_ATTACHMENT_BYTES", 10)
    monkeypatch.setattr(parser_mod, "_MAX_EMAIL_TOTAL_ATTACHMENT_BYTES", 15)

    samples = [
        ("oversized.bin", b"x" * 11),
        ("ok1.bin", b"a" * 8),
        ("over_total.bin", b"b" * 8),
        ("ok2.bin", b"c" * 7),
        ("over_count.bin", b"d" * 1),
    ]

    eml = email.message.EmailMessage()
    eml["Subject"] = "Cap Test"
    eml["From"] = "alice@example.com"
    eml["To"] = "bob@example.com"
    eml["Date"] = "Mon, 20 Dec 2026 10:00:00 +0000"
    eml.set_content("Hello attachment caps")
    for name, data in samples:
        eml.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)

    eml_path = tmp_path / "caps.eml"
    eml_path.write_bytes(eml.as_bytes())
    _md_eml, atts_eml, meta_eml = DocumentParser._parse_eml(eml_path)
    assert [n for n, _ in atts_eml] == ["ok1.bin", "ok2.bin"]
    warn_eml = meta_eml.get("quality_warning", "")
    assert "oversized" in warn_eml
    assert "over total limit" in warn_eml
    assert "over count limit" in warn_eml

    class _FakeMsg:
        def __init__(self, _path: str) -> None:
            self.subject = "MSG Cap Test"
            self.sender = "alice@example.com"
            self.to = "bob@example.com"
            self.date = "2026-12-20"
            self.body = "Body text"
            self.attachments = [
                SimpleNamespace(longFilename=name, shortFilename=name, data=data)
                for name, data in samples
            ]

        def close(self) -> None:
            pass

    monkeypatch.setitem(sys.modules, "extract_msg", SimpleNamespace(Message=_FakeMsg))
    msg_path = tmp_path / "caps.msg"
    msg_path.write_bytes(b"fake msg")
    _md_msg, atts_msg, meta_msg = DocumentParser._parse_msg(msg_path)
    assert [n for n, _ in atts_msg] == ["ok1.bin", "ok2.bin"]
    warn_msg = meta_msg.get("quality_warning", "")
    assert "oversized" in warn_msg
    assert "over total limit" in warn_msg
    assert "over count limit" in warn_msg


def test_validate_tag_regex_redos_and_defaults() -> None:
    for bad in (r"(a|aa)+$", r"(\w|\d)+", r"(ab|a)+", r"(a|a)+"):
        with pytest.raises(ValueError):
            validate_tag_regex(bad)

    compiled = validate_tag_regex(r"(?:EUR|USD|RUB)+")
    assert compiled is not None
    assert compiled.search("EURUSD") is not None

    for defn in DEFAULT_TAG_DEFINITIONS:
        pat = str(defn.get("regex_pattern") or "")
        if pat:
            assert validate_tag_regex(pat) is not None, f"Builtin regex rejected: {defn.get('tag_type')}"


# ---------------------------------------------------------------------------
# 3. Vault, Logging, DB, Ingest & Upgrade
# ---------------------------------------------------------------------------


def test_vault_session_rollback_on_base_exception(tmp_path: Path) -> None:
    class _CustomAbort(BaseException):
        pass

    session = VaultSession(tmp_path / "harness.db", "test-vault-pass-2026")
    try:
        with session.connection_context() as conn:
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
            conn.execute("INSERT INTO items (val) VALUES ('initial')")
            conn.commit()
        enc_before = session.enc_db_path.read_bytes()

        for exc_cls in (_CustomAbort, KeyboardInterrupt):
            with pytest.raises(exc_cls):
                with session.connection_context() as conn:
                    conn.execute("INSERT INTO items (val) VALUES ('rolled_back_ctx')")
                    raise exc_cls("abort ctx")
            assert session.enc_db_path.read_bytes() == enc_before
            with session.connection_context() as conn:
                vals = [r[0] for r in conn.execute("SELECT val FROM items ORDER BY id").fetchall()]
            assert vals == ["initial"]

        with pytest.raises(_CustomAbort):
            with session.batch_write():
                with session.connection_context() as conn:
                    conn.execute("INSERT INTO items (val) VALUES ('rolled_back_batch')")
                    raise _CustomAbort("abort batch")
        assert session.enc_db_path.read_bytes() == enc_before
        with session.connection_context() as conn:
            vals = [r[0] for r in conn.execute("SELECT val FROM items ORDER BY id").fetchall()]
        assert vals == ["initial"]
    finally:
        session.cleanup()


@pytest.mark.skipif(os.name == "nt" or fcntl is None, reason="POSIX fcntl file lock test")
def test_vault_file_lock_posix_timeout(tmp_path: Path) -> None:
    assert os.name != "nt" and fcntl is not None
    lock_path = tmp_path / "busy.lock"
    with lock_path.open("a+b") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            t0 = time.monotonic()
            with pytest.raises(TimeoutError):
                with vault_file_lock(lock_path, timeout=0.05):
                    pass
            assert (time.monotonic() - t0) < 0.5
        finally:
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)


def test_mask_string_windows_user_paths() -> None:
    m1 = _mask_string(r"D:\Users\alice\doc.pdf")
    assert "alice" not in m1
    assert r"D:\Users\***" in m1

    m2 = _mask_string(r"C:\\Users\\bob\\cfg")
    assert "bob" not in m2
    assert r"C:\Users\***" in m2

    m3 = _mask_string("e:/Users/carol/x")
    assert "carol" not in m3
    assert r"e:\Users\***" in m3


def test_sanitize_diagnostics_payload_redacts_filenames() -> None:
    payload = {
        "path": "/Users/secretuser/DocVault/file",
        "quarantine_retryable_files": ["tax_return_2025.pdf", "secret_noext"],
        "missing_files": ["contract_alpha.docx"],
        "filename": "medical_report.pdf",
        "nested": {"filename": "passport.png"},
        "recent_logs": [
            '2026-01-01 | INFO | ingest | ok | {"filename":"bank_stmt.pdf","path":"/Users/alice/a"}',
            "2026-01-01 | INFO | web | ok | filename=invoice_42.pdf status=done",
            '2026-01-01 | INFO | web | ok | filename="salary slip.docx" status=done',
        ],
    }
    out = sanitize_diagnostics_payload(payload, redact_filenames=True)
    raw = json.dumps(out, ensure_ascii=False)
    for secret in (
        "secretuser",
        "alice",
        "tax_return_2025",
        "secret_noext",
        "contract_alpha",
        "medical_report",
        "passport",
        "bank_stmt",
        "invoice_42",
        "salary slip",
    ):
        assert secret not in raw
    assert out["path"] == "/Users/***/DocVault/file"
    assert out["quarantine_retryable_files"] == ["[REDACTED].pdf", "[REDACTED]"]
    assert out["missing_files"] == ["[REDACTED].docx"]
    assert out["filename"] == "[REDACTED].pdf"
    assert out["nested"]["filename"] == "[REDACTED].png"
    assert "/Users/***" in out["recent_logs"][0]
    assert '"filename":"[REDACTED].pdf"' in out["recent_logs"][0]
    assert "filename=[REDACTED].pdf" in out["recent_logs"][1]
    assert 'filename="[REDACTED].docx"' in out["recent_logs"][2]


def test_db_get_protected_pages_custom_text_source(tmp_path: Path) -> None:
    db = HarnessDB(tmp_path / "prot.db", embedding_dim=8)
    now = "2026-01-01T00:00:00+00:00"
    try:
        with db._connect() as conn:
            conn.execute(
                """
                INSERT INTO documents (doc_id, filename, source_path, archive_path, md_path, json_path, topic, is_active, created_at, updated_at)
                VALUES ('d1', 'a.pdf', 'a.pdf', 'a', 'm', 'j', 'Docs', 1, ?, ?)
                """,
                (now, now),
            )
            conn.executemany(
                "INSERT INTO pages (doc_id, page_num, text, text_source) VALUES ('d1', ?, ?, ?)",
                [
                    (1, "parser page", "parser"),
                    (2, "null source page", None),
                    (3, "custom imported text", "custom_import"),
                    (4, "vlm transcript", "vlm_agent"),
                ],
            )
            conn.commit()
        prot = db.get_protected_pages("d1")
        assert sorted(prot.keys()) == [3, 4]
        assert prot[3]["text_source"] == "custom_import"
        assert prot[4]["text_source"] == "vlm_agent"
    finally:
        db._close_thread_local_conn()


def test_run_archive_upgrade_cancel_check_in_tag_and_quarantine_loops(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc_ids: list[str] = []
    for idx in (1, 2):
        f = env.tmp_path / f"cancel_{idx}.txt"
        f.write_text(f"Document body for cancel test {idx}.", encoding="utf-8")
        doc_ids.append(ingest_file(f, env.cfg, env.db, env.parser, env.embedder)["doc_id"])

    cancel_flag = False
    tag_calls = 0
    orig_recheck = env.db.recheck_tags

    def _spy_recheck(*args: Any, **kwargs: Any):
        nonlocal tag_calls, cancel_flag
        tag_calls += 1
        cancel_flag = True
        return orig_recheck(*args, **kwargs)

    monkeypatch.setattr(env.db, "recheck_tags", _spy_recheck)
    res_tags = run_archive_upgrade(
        env.cfg,
        env.db,
        env.parser,
        env.embedder,
        scope="all",
        include_reparse=False,
        include_embeddings=False,
        include_chunks=False,
        include_tags_relations=True,
        doc_ids=doc_ids,
        cancel_check=lambda: cancel_flag,
    )
    assert tag_calls == 1
    assert res_tags["cancelled"] is True

    # Quarantine loop cancel check
    for name in ("q1.txt", "q2.txt"):
        (env.cfg.quarantine_dir / name).write_text(f"quarantine payload {name}", encoding="utf-8")
        (env.cfg.quarantine_dir / f"{name}.error.txt").write_text("err", encoding="utf-8")

    cancel_q = False
    q_calls = 0

    def _spy_retry(fn: str, *_a: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal q_calls, cancel_q
        q_calls += 1
        cancel_q = True
        return {"status": "ingested", "filename": fn}

    monkeypatch.setattr(upgrade_engine, "retry_quarantine_file", _spy_retry)
    res_q = run_archive_upgrade(
        env.cfg,
        env.db,
        env.parser,
        env.embedder,
        scope="missing_only",
        include_reparse=False,
        include_embeddings=False,
        include_chunks=False,
        include_tags_relations=False,
        include_quarantine=True,
        cancel_check=lambda: cancel_q,
    )
    assert q_calls == 1
    assert res_q["quarantine_retried"] == 1
    assert res_q["cancelled"] is True


def test_run_archive_upgrade_reparse_failure_falls_through_to_patch(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = env.tmp_path / "reparse_fail.txt"
    f.write_text("Existing content that must still be patched if reparse fails.", encoding="utf-8")
    doc_id = ingest_file(f, env.cfg, env.db, env.parser, env.embedder)["doc_id"]

    with env.db._connect() as conn:
        row = conn.execute("SELECT md_path, json_path FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
    md_base = env.cfg.root_dir / str(row["md_path"])
    json_base = env.cfg.root_dir / str(row["json_path"])
    for p in (md_base, md_base.with_name(md_base.name + ".enc"), json_base, json_base.with_name(json_base.name + ".enc")):
        p.unlink(missing_ok=True)
    env.db.stamp_document_pipeline_versions(
        doc_id,
        parse_version=0,
        chunk_version=0,
        embed_signature="old-embed:384",
    )

    monkeypatch.setattr(env.parser, "parse", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("corrupt file")))
    res = run_archive_upgrade(
        env.cfg,
        env.db,
        env.parser,
        env.embedder,
        scope="missing_only",
        include_reparse=True,
        include_embeddings=True,
        include_chunks=True,
        include_tags_relations=False,
        doc_ids=[doc_id],
    )
    assert res["reparsed"] == 0
    assert any(e.get("step") == "reparse" for e in res["errors"])
    assert res["embeddings_updated"] == 1
    assert res["chunks_updated"] == 1
    assert res["parsed_cache_rebuilt"] == 1
    assert env.db._artifact_exists(md_base, may_be_encrypted=True)
    assert env.db._artifact_exists(json_base, may_be_encrypted=True)


def test_ingest_stage2_commit_lock_and_vault_refresh(env, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = "Unique content for Stage 2 lock and duplicate check 776655."
    src = env.tmp_path / "orig_lock.txt"
    src.write_text(payload, encoding="utf-8")
    r1 = ingest_file(src, env.cfg, env.db, env.parser, env.embedder)
    assert r1["status"] == "ingested"

    lock_paths: list[Path] = []
    refresh_calls = 0
    orig_lock = ingest_mod.vault_file_lock
    orig_refresh = ingest_mod.refresh_active_vault_session

    def _spy_lock(path: Path, timeout: float = 60.0):
        lock_paths.append(Path(path))
        return orig_lock(path, timeout=timeout)

    def _spy_refresh(cfg: HarnessConfig):
        nonlocal refresh_calls
        refresh_calls += 1
        return orig_refresh(cfg)

    monkeypatch.setattr(ingest_mod, "vault_file_lock", _spy_lock)
    monkeypatch.setattr(ingest_mod, "refresh_active_vault_session", _spy_refresh)
    orig_exists = env.db.document_exists
    exists_calls = 0

    def _toctou_document_exists(doc_id: str) -> bool:
        nonlocal exists_calls
        exists_calls += 1
        # Simulate another worker inserting between Stage 1 pre-check and Stage 2 commit lock.
        if exists_calls == 1:
            return False
        return orig_exists(doc_id)

    monkeypatch.setattr(env.db, "document_exists", _toctou_document_exists)

    dup_in = env.cfg.inbox_dir / "dup_lock.txt"
    dup_in.write_text(payload, encoding="utf-8")
    r2 = ingest_file(dup_in, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=True)

    commit_lock = env.cfg.db_path.parent / ".ingest_commit.lock"
    assert commit_lock in lock_paths
    assert commit_lock.exists()
    assert refresh_calls >= 1
    assert exists_calls >= 2
    assert r2["status"] == "duplicate"
    archive_files = [
        p
        for p in env.cfg.archive_dir.rglob("*.txt")
        if "_duplicates" not in p.parts and not p.name.startswith("_")
    ]
    assert len(archive_files) == 1


# ---------------------------------------------------------------------------
# 4. Hardware, Setup CLI & Installers
# ---------------------------------------------------------------------------


def test_probe_windows_gpus_and_provider_device_id(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_cmds: list[list[str]] = []

    def _fake_cmd(cmd: list[str], **_kwargs: Any) -> str:
        captured_cmds.append(list(cmd))
        return "Microsoft Basic Display Adapter|1024\nIntel UHD Graphics|2048\nNVIDIA RTX 4090|24576\n"

    monkeypatch.setattr(hardware, "_run_cmd_text", _fake_cmd)
    info = hardware._probe_windows_gpus()
    assert info is not None
    assert info["device_id"] == 1
    assert info["name"] == "NVIDIA RTX 4090"
    assert info["count"] == 2
    assert info["vram_total_mb"] == 24576
    ps_script = captured_cmds[0][-1]
    assert "byte[]" in ps_script
    assert "ToUInt64" in ps_script
    assert "HardwareInformation.qwMemorySize" in ps_script

    for provider in ("CUDAExecutionProvider", "ROCMExecutionProvider", "DmlExecutionProvider"):
        entry = hardware._gpu_provider_entry(provider, 4096 if provider != "DmlExecutionProvider" else 0, device_id=1)
        assert entry[0][0] == provider
        assert entry[0][1]["device_id"] == 1
        assert entry[1] == "CPUExecutionProvider"


def test_run_cmd_text_windows_cwd_hijack_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hijack_exe = tmp_path / "probe_tool.exe"
    hijack_exe.write_bytes(b"MZ")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(hardware.os, "name", "nt")
    monkeypatch.setattr(hardware.shutil, "which", lambda _exe: str(hijack_exe))
    monkeypatch.setattr(
        hardware.subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("subprocess.run must not be called")),
    )
    assert hardware._run_cmd_text(["probe_tool"]) == ""


def test_register_mcp_in_file_private_mode(tmp_path: Path) -> None:
    new_json = tmp_path / "new_mcp.json"
    setup_cli.register_mcp_in_file(new_json, {"command": "python", "args": ["-m", "src.mcp_server"]})
    assert new_json.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(new_json.stat().st_mode) == 0o600

    existing_json = tmp_path / "existing_mcp.json"
    existing_json.write_text('{"mcpServers":{}}\n', encoding="utf-8")
    if os.name != "nt":
        os.chmod(existing_json, 0o600)
    setup_cli.register_mcp_in_file(existing_json, {"command": "python", "args": ["-m", "src.mcp_server"]})
    assert existing_json.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(existing_json.stat().st_mode) == 0o600

    new_toml = tmp_path / "codex_config.toml"
    setup_cli.register_mcp_in_file(new_toml, {"command": "python", "args": ["-m", "src.mcp_server"]})
    assert new_toml.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(new_toml.stat().st_mode) == 0o600


def test_setup_cli_install_gpu_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "config.toml"
    shutil.copy2(REPO_ROOT / "config.default.toml", cfg_path)
    monkeypatch.setattr(sys, "argv", ["setup.py", "--config", str(cfg_path), "--install-gpu"])

    monkeypatch.setattr(setup_cli, "install_gpu_runtime", lambda *_a, **_kw: {"ok": False, "error": "boom"})
    with pytest.raises(SystemExit) as exc_info:
        setup_cli.main()
    assert exc_info.value.code == 1

    monkeypatch.setattr(setup_cli, "install_gpu_runtime", lambda *_a, **_kw: {"ok": False, "skipped": True})
    setup_cli.main()

    monkeypatch.setattr(setup_cli, "install_gpu_runtime", lambda *_a, **_kw: {"ok": True})
    setup_cli.main()


def test_install_sh_syntax_and_offline_guard() -> None:
    install_sh = REPO_ROOT / "install.sh"
    if os.name != "nt" and shutil.which("bash"):
        proc = subprocess.run(["bash", "-n", str(install_sh)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr

    text = install_sh.read_text(encoding="utf-8")
    offline_pos = text.index('if [ "$OFFLINE_MODE" -eq 1 ]; then')
    uv_pos = text.index("uv pip install")
    pip_pos = text.index("pip install -e")
    gpu_pos = text.index("--install-gpu")
    assert offline_pos < uv_pos
    assert offline_pos < pip_pos
    assert 'elif command -v uv' in text[offline_pos:uv_pos]
    assert '"$OFFLINE_MODE" -eq 0' in text[:gpu_pos].splitlines()[-2]


# ---------------------------------------------------------------------------
# 5. Web Events, Jobs, Privacy & MCP
# ---------------------------------------------------------------------------


def test_sse_event_allowed_and_event_bus_filter_when_locked(env) -> None:
    set_manual_lock(env.cfg, True)
    try:
        assert web_ui._sse_event_allowed("job_progress", {"status": "running"}) is False
        assert web_ui._sse_event_allowed("navigate", {"doc_id": "d1"}) is False
        assert web_ui._sse_event_allowed("state_changed", {"kind": "documents"}) is False
        assert web_ui._sse_event_allowed("vault_locked", {}) is True
        assert web_ui._sse_event_allowed("state_changed", {"reason": "vault_unlocked"}) is True
        assert web_ui._sse_event_allowed("state_changed", {"kind": "system_restarting"}) is True

        async def _collect() -> list[str]:
            bus = EventBus(keepalive_sec=1.0)
            agen = bus.subscribe(event_filter=web_ui._sse_event_allowed)
            task = asyncio.create_task(agen.__anext__())
            await asyncio.sleep(0.02)
            bus.publish_sync("job_progress", {"status": "running"})
            bus.publish_sync("navigate", {"doc_id": "d1"})
            bus.publish_sync("state_changed", {"kind": "documents"})
            bus.publish_sync("vault_locked", {})
            bus.publish_sync("state_changed", {"reason": "vault_unlocked"})
            bus.publish_sync("state_changed", {"kind": "system_restarting"})
            frames = [await asyncio.wait_for(task, timeout=1.0)]
            frames.append(await asyncio.wait_for(agen.__anext__(), timeout=1.0))
            frames.append(await asyncio.wait_for(agen.__anext__(), timeout=1.0))
            await agen.aclose()
            return frames

        frames = asyncio.run(_collect())
        assert len(frames) == 3
        assert frames[0].startswith("event: vault_locked\n")
        assert '"vault_unlocked"' in frames[1]
        assert '"system_restarting"' in frames[2]
    finally:
        set_manual_lock(env.cfg, False)


def test_job_manager_cancel_queued_invokes_on_cancel_once_and_discards_when_running(tmp_path: Path) -> None:
    jm = JobManager(max_workers=1)
    try:
        blocker_started = threading.Event()
        blocker_release = threading.Event()
        jm.submit(
            "blocker",
            lambda _jid: (blocker_started.set(), blocker_release.wait(timeout=2.0)),
        )
        assert blocker_started.wait(timeout=1.0)

        staging = tmp_path / ".uploading" / "u12345678"
        staging.mkdir(parents=True)
        (staging / "upload.pdf").write_bytes(b"data")
        queued_calls = 0

        def _cleanup() -> None:
            nonlocal queued_calls
            queued_calls += 1
            shutil.rmtree(staging, ignore_errors=True)

        j_queued = jm.submit("upload", lambda _jid: "should-not-run", on_cancel=_cleanup)
        assert jm.cancel(j_queued) is True
        assert jm.cancel(j_queued) is False
        assert queued_calls == 1
        assert not staging.exists()
        assert (jm.get(j_queued) or {}).get("status") == "cancelled"

        blocker_release.set()
        run_started = threading.Event()
        run_release = threading.Event()
        run_cancel_calls = 0

        def _inc_run_cancel() -> None:
            nonlocal run_cancel_calls
            run_cancel_calls += 1

        j_run = jm.submit(
            "active",
            lambda _jid: (run_started.set(), run_release.wait(timeout=2.0)),
            on_cancel=_inc_run_cancel,
        )
        assert run_started.wait(timeout=1.0)
        assert jm.cancel(j_run) is True
        run_release.set()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if (jm.get(j_run) or {}).get("status") == "cancelled":
                break
            time.sleep(0.01)
        assert (jm.get(j_run) or {}).get("status") == "cancelled"
        assert run_cancel_calls == 0
    finally:
        jm.shutdown(wait=True)


def test_diagnostics_bundle_endpoint_redacts_quarantine_and_preserves_keys(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("src.embedder.LocalEmbedder", lambda *a, **kw: env.embedder)
    (env.cfg.quarantine_dir / "secret_client_tax_2026.pdf").write_bytes(b"%PDF-1.4 bad")
    (env.cfg.quarantine_dir / "secret_client_tax_2026.pdf.error.txt").write_text("parse error", encoding="utf-8")
    env.cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    (env.cfg.logs_dir / "harness.log").write_text(
        '2026-12-20 10:00:00 UTC | WARN | ingest | fail | {"filename":"bank_export_99.pdf","path":"/Users/privatebob/doc.pdf"}\n',
        encoding="utf-8",
    )

    client = TestClient(web_ui.app)
    resp = client.get("/api/system/diagnostics-bundle")
    assert resp.status_code == 200
    bundle = resp.json()
    for key in (
        "app_version",
        "schema_version",
        "pipeline_versions",
        "doctor",
        "hardware",
        "compute_plan",
        "guard_status",
        "upgrade_plan",
        "upgrade_history",
        "recent_logs",
    ):
        assert key in bundle

    raw = json.dumps(bundle, ensure_ascii=False)
    assert "secret_client_tax_2026" not in raw
    assert "bank_export_99" not in raw
    assert "privatebob" not in raw
    assert "/Users/***" in raw


def test_path_traversal_and_symlink_containment(env) -> None:
    outside_md = env.tmp_path / "outside.md"
    outside_md.write_text("secret", encoding="utf-8")
    outside_png = env.tmp_path / "outside.png"
    outside_png.write_bytes(b"\x89PNG\r\n\x1a\n")
    outside_arch = env.tmp_path / "outside.txt"
    outside_arch.write_text("secret", encoding="utf-8")

    sym_md = env.cfg.parsed_dir / "sym.md"
    sym_enc = env.cfg.parsed_dir / "sym2.md.enc"
    sym_png = env.cfg.parsed_dir / "sym.png"
    sym_arch = env.cfg.archive_dir / "sym.txt"
    try:
        sym_md.symlink_to(outside_md)
        sym_enc.symlink_to(outside_md)
        sym_png.symlink_to(outside_png)
        sym_arch.symlink_to(outside_arch)
        symlinks_ok = True
    except OSError:
        symlinks_ok = False

    assert web_ui._safe_parsed_path(env.cfg, "../outside.md") is None
    assert web_ui._safe_parsed_path(env.cfg, str(outside_md)) is None
    if symlinks_ok:
        assert web_ui._safe_parsed_path(env.cfg, str(sym_md)) is None
        assert web_ui._safe_parsed_path(env.cfg, str(env.cfg.parsed_dir / "sym2.md")) is None

    dummy_req = SimpleNamespace(headers={})
    bad_pngs = (outside_png, sym_png) if symlinks_ok else (outside_png,)
    for bad_png in bad_pngs:
        with pytest.raises(HTTPException) as exc_info:
            web_ui._serve_protected_png(dummy_req, env.cfg, bad_png)  # type: ignore[arg-type]
        assert exc_info.value.status_code == 404

    assert mcp_server._safe_contained_path("../outside.txt", env.cfg, env.cfg.archive_dir) is None
    if symlinks_ok:
        assert mcp_server._safe_contained_path(str(sym_arch), env.cfg, env.cfg.archive_dir) is None
        assert (
            mcp_server._safe_contained_path(
                str(env.cfg.parsed_dir / "sym2.md"),
                env.cfg,
                env.cfg.parsed_dir,
                check_enc_symlink=True,
            )
            is None
        )
    valid_path = env.cfg.parsed_dir / "ok.md"
    assert mcp_server._safe_contained_path(str(valid_path), env.cfg, env.cfg.parsed_dir) == valid_path.resolve()


def test_mcp_get_harness_status_includes_guard_and_calibration_fields(env) -> None:
    status = mcp_server.get_harness_status()
    assert "guard_status" in status
    assert "calibration" in status
    assert "calibration_running" in status
    assert isinstance(status["guard_status"], dict)
    assert isinstance(status["calibration_running"], bool)
