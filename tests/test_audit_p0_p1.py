"""Targeted regression tests for Wave 1 P0 (#1-#9) and P1 (#10-#16) audit fixes."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
import tomllib
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from src import (
    hardware,
    ingest as ingest_mod,
    mcp_server,
    upgrade_engine,
    vault_ipc,
    web_ui,
)
from src.config import HarnessConfig
from src.crypto_vault import (
    VaultKeyError,
    VaultSession,
    close_vault_sessions,
    decrypt_bytes,
    encrypt_bytes,
    is_manually_locked,
    rekey_vault,
    resolve_runtime_db_path,
    seal_active_vault_session,
    set_manual_lock,
)
from src.db import HarnessDB, serialize_f32
from src.embedder import LocalEmbedder
from src.hardware import (
    AdaptiveConcurrencyController,
    ComputePlan,
    HardwareProfile,
    LiveTelemetry,
    build_compute_plan,
    get_resource_guard,
    hardware_fingerprint,
    load_cached_calibration,
    run_hardware_calibration,
)
from src.ingest import ingest_file, retry_quarantine_file
from src.model_lifecycle import TTLLazyModel
from src.parser import (
    DocumentParser,
    ParsedDocument,
    _safe_pdf_render_scale,
    _validate_ooxml_zip,
    render_pdf_pages_to_bytes,
)
from src.reranker import LocalReranker
from src.runtime import get_model_manager
from src.upgrade_engine import compute_upgrade_plan, run_archive_upgrade
from src.web_events import cancel_scheduled_obsidian_exports
from src.web_jobs import JobManager

REPO_ROOT = Path(__file__).resolve().parent.parent


class _FakeEmbedder:
    """Fast deterministic embedder returning normalized float32 vectors without loading ONNX."""

    def __init__(self, dim: int = 384) -> None:
        self.dim = int(dim)

    def _vec(self, text: str) -> np.ndarray:
        digest = hashlib.sha256(str(text).encode("utf-8")).digest()
        raw = np.frombuffer((digest * ((self.dim * 4 // len(digest)) + 1))[: self.dim * 4], dtype=np.uint8)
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


def _make_hw(
    *,
    is_mac: bool = False,
    total_ram_mb: int = 16384,
    vram_total_mb: int = 8192,
    gpu_provider: str = "CUDAExecutionProvider",
    gpu_runtime_available: bool = True,
    logical_cores: int = 8,
    physical_cores: int = 4,
) -> HardwareProfile:
    return HardwareProfile(
        os_name="linux" if not is_mac else "darwin",
        arch="x86_64" if not is_mac else "arm64",
        is_mac=is_mac,
        is_apple_silicon=is_mac,
        logical_cores=logical_cores,
        physical_cores=physical_cores,
        total_ram_mb=total_ram_mb,
        available_ram_mb=max(1024, total_ram_mb // 2),
        ort_providers=(gpu_provider, "CPUExecutionProvider") if gpu_provider else ("CPUExecutionProvider",),
        gpu_detected=bool(gpu_provider),
        gpu_vendor="nvidia" if gpu_provider == "CUDAExecutionProvider" else "",
        gpu_name="Test GPU" if gpu_provider else "",
        gpu_count=1 if gpu_provider else 0,
        vram_total_mb=vram_total_mb,
        vram_free_mb=vram_total_mb,
        gpu_runtime_available=gpu_runtime_available,
        gpu_provider=gpu_provider,
        gpu_detected_without_runtime=False,
        vram_tier="gpu_high" if vram_total_mb >= 8192 else "cpu",
    )


def _make_plan(
    *,
    ingest_workers: int = 4,
    min_free_ram_mb: int = 1024,
    profile: str = "auto",
) -> ComputePlan:
    return ComputePlan(
        profile=profile,
        requested_device="auto",
        active_device="cpu",
        vram_tier="cpu",
        onnx_providers=["CPUExecutionProvider"],
        onnx_provider_name="CPUExecutionProvider",
        onnx_threads=4,
        ingest_workers=ingest_workers,
        ocr_pool_size=0,
        ocr_workers=4,
        embed_batch_size=32,
        rerank_batch_size=16,
        embed_concurrency=1,
        reranker_on_gpu=False,
        ner_on_gpu=False,
        vram_limit_ratio=0.0,
        vram_limit_mb=0,
        min_free_ram_mb=min_free_ram_mb,
        large_file_mb=25,
        large_file_concurrency=1,
        parse_timeout_sec=180.0,
        gpu_oom_fallback=True,
        batch_cooldown_ms=0,
        reserve_cores=2,
        budget_cores=6,
    )


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolated encrypted HarnessConfig + VaultSession + HarnessDB + fake embedder in tmp_path."""
    monkeypatch.setenv("HARNESS_DISABLE_KEYRING", "1")
    monkeypatch.setenv("HARNESS_MASTER_KEY", "pytest-audit-key-2026")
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
            seal_active_vault_session(cfg, force=False)
        except Exception:
            pass
        close_vault_sessions(seal=False)
        get_model_manager().clear()


# ---------------------------------------------------------------------------
# P0 #1: ZIP duplicate + new file without deadlock or leaked inflight ID
# ---------------------------------------------------------------------------


def test_p0_1_zip_with_duplicate_and_new_file_no_deadlock(env) -> None:
    dup_src = env.tmp_path / "already.txt"
    dup_content = "Existing document payload 12345."
    dup_src.write_text(dup_content, encoding="utf-8")
    r_dup = ingest_file(dup_src, env.cfg, env.db, env.parser, env.embedder)
    assert r_dup["status"] == "ingested"

    zip_path = env.cfg.inbox_dir / "mixed_bundle.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("already.txt", dup_content)
        zf.writestr("fresh.txt", "Brand new document inside zip 67890.")

    res = ingest_file(zip_path, env.cfg, env.db, env.parser, env.embedder, move_from_inbox=True)
    assert res["status"] == "zip_unpacked"
    child_statuses = sorted(str(ch.get("status")) for ch in res["children"])
    assert child_statuses == ["duplicate", "ingested"]
    assert res["doc_id"] not in ingest_mod._INFLIGHT_DOC_IDS
    assert not ingest_mod._INFLIGHT_DOC_IDS


# ---------------------------------------------------------------------------
# P0 #2: Closed VaultSession / orphan .vault_mem_* fails closed
# ---------------------------------------------------------------------------


def test_p0_2_closed_vault_session_and_orphan_mem_path_raise_without_disk_db(env) -> None:
    mem_path = env.db.db_path
    assert mem_path.name.startswith(".vault_mem_")
    close_vault_sessions(seal=False)

    with pytest.raises(VaultKeyError):
        with env.db._connect():
            pass
    with pytest.raises(VaultKeyError):
        with env.db.batch_write():
            pass
    assert not mem_path.exists()

    orphan_path = env.tmp_path / ".vault_mem_orphan999.db"
    with pytest.raises(VaultKeyError):
        HarnessDB(orphan_path, embedding_dim=384)
    assert not orphan_path.exists()


# ---------------------------------------------------------------------------
# P0 #3: Upgrade lock busy guard + Stage 2 TOCTOU protect/delete handling
# ---------------------------------------------------------------------------


def test_p0_3_upgrade_lock_busy_returns_busy_payload(env) -> None:
    acquired = upgrade_engine._UPGRADE_LOCK.acquire(blocking=False)
    assert acquired is True
    try:
        res = run_archive_upgrade(env.cfg, env.db, env.parser, env.embedder, scope="missing_only")
    finally:
        upgrade_engine._UPGRADE_LOCK.release()
    assert res["ok"] is False
    assert res["busy"] is True
    assert res["error"] == "upgrade_already_running"


def test_p0_3_upgrade_stage2_toctou_preserves_mid_upgrade_protected_page(env, monkeypatch: pytest.MonkeyPatch) -> None:
    src = env.tmp_path / "toctou_prot.txt"
    src.write_text("Original parser text version one.", encoding="utf-8")
    r = ingest_file(src, env.cfg, env.db, env.parser, env.embedder)
    doc_id = r["doc_id"]
    env.db.stamp_document_pipeline_versions(doc_id, parse_version=0)

    orig_parse = env.parser.parse
    sentinel = "VLM_PROTECTED_MID_UPGRADE"

    def _parse_with_concurrent_vlm(path: Path, *args: Any, **kwargs: Any):
        parsed = orig_parse(path, *args, **kwargs)
        with env.db._connect() as conn:
            conn.execute(
                "UPDATE pages SET text = ?, text_source = 'vlm_agent', needs_vlm_ocr = 0 WHERE doc_id = ? AND page_num = 1",
                (sentinel, doc_id),
            )
            conn.commit()
        return parsed

    monkeypatch.setattr(env.parser, "parse", _parse_with_concurrent_vlm)
    res = run_archive_upgrade(
        env.cfg,
        env.db,
        env.parser,
        env.embedder,
        scope="missing_only",
        include_reparse=True,
        include_tags_relations=False,
        doc_ids=[doc_id],
    )
    assert res["ok"] is True
    assert res["errors"] == []
    with env.db._connect() as conn:
        row = conn.execute(
            "SELECT text, text_source FROM pages WHERE doc_id = ? AND page_num = 1",
            (doc_id,),
        ).fetchone()
    assert row is not None
    assert row["text"] == sentinel
    assert row["text_source"] == "vlm_agent"


def test_p0_3_upgrade_stage2_toctou_delete_aborts_without_orphan_parsed_files(env, monkeypatch: pytest.MonkeyPatch) -> None:
    src = env.tmp_path / "toctou_del.txt"
    src.write_text("Document slated for mid-upgrade deletion.", encoding="utf-8")
    r = ingest_file(src, env.cfg, env.db, env.parser, env.embedder)
    doc_id = r["doc_id"]
    env.db.stamp_document_pipeline_versions(doc_id, parse_version=0)

    with env.db._connect() as conn:
        row = conn.execute("SELECT md_path, json_path FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
    md_base = env.cfg.root_dir / str(row["md_path"])
    json_base = env.cfg.root_dir / str(row["json_path"])
    for p in (md_base, md_base.with_name(md_base.name + ".enc"), json_base, json_base.with_name(json_base.name + ".enc")):
        p.unlink(missing_ok=True)

    orig_parse = env.parser.parse

    def _parse_then_delete(path: Path, *args: Any, **kwargs: Any):
        parsed = orig_parse(path, *args, **kwargs)
        with env.db._connect() as conn:
            conn.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
            conn.commit()
        return parsed

    monkeypatch.setattr(env.parser, "parse", _parse_then_delete)
    res = run_archive_upgrade(
        env.cfg,
        env.db,
        env.parser,
        env.embedder,
        scope="missing_only",
        include_reparse=True,
        include_tags_relations=False,
        doc_ids=[doc_id],
    )
    assert res["ok"] is True
    assert res["reparsed"] == 0
    assert res["errors"] == []
    for p in (md_base, md_base.with_name(md_base.name + ".enc"), json_base, json_base.with_name(json_base.name + ".enc")):
        assert not p.exists()


# ---------------------------------------------------------------------------
# P0 #4: embedding_dim migration, sig_mismatch/chunk mismatch, numpy fallbacks
# ---------------------------------------------------------------------------


def test_p0_4_vec_tables_recreated_on_embedding_dim_change(tmp_path: Path) -> None:
    db_path = tmp_path / "vec_dim.db"
    db4 = HarnessDB(db_path, embedding_dim=4)
    assert db4.vec_enabled is True
    with db4._connect() as conn:
        sqls4 = {
            r["name"]: str(r["sql"])
            for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name IN ('vec_pages','vec_chunks')")
        }
    assert "float[4]" in sqls4["vec_pages"].lower()
    assert "float[4]" in sqls4["vec_chunks"].lower()
    db4._close_thread_local_conn()

    db8 = HarnessDB(db_path, embedding_dim=8)
    assert db8.vec_enabled is True
    with db8._connect() as conn:
        sqls8 = {
            r["name"]: str(r["sql"])
            for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name IN ('vec_pages','vec_chunks')")
        }
    assert "float[8]" in sqls8["vec_pages"].lower()
    assert "float[8]" in sqls8["vec_chunks"].lower()
    db8._close_thread_local_conn()


def test_p0_4_upgrade_plan_flags_sig_and_chunk_mismatch_and_patch_rebuilds(env) -> None:
    f_sig = env.tmp_path / "sig_mismatch.txt"
    f_sig.write_text("Signature mismatch document body with enough content for chunks.", encoding="utf-8")
    r_sig = ingest_file(f_sig, env.cfg, env.db, env.parser, env.embedder)
    doc_sig = r_sig["doc_id"]

    f_chk = env.tmp_path / "chunk_mismatch.txt"
    f_chk.write_text("Chunk embedding mismatch document body with enough content for chunks.", encoding="utf-8")
    r_chk = ingest_file(f_chk, env.cfg, env.db, env.parser, env.embedder)
    doc_chk = r_chk["doc_id"]

    bad_blob = serialize_f32(np.ones(4, dtype=np.float32))
    env.db.stamp_document_pipeline_versions(doc_sig, embed_signature="legacy-model:384")
    with env.db._connect() as conn:
        conn.execute("UPDATE chunks SET embedding_blob = ? WHERE doc_id = ?", (bad_blob, doc_chk))
        conn.commit()

    plan = compute_upgrade_plan(env.cfg, env.db, check_parsed_files=False)
    assert doc_sig in plan["affected_doc_ids"]["stale_embeddings"]
    assert doc_sig in plan["affected_doc_ids"]["missing_chunks"]
    assert doc_chk in plan["affected_doc_ids"]["stale_embeddings"]
    assert doc_chk in plan["affected_doc_ids"]["missing_chunks"]

    res = run_archive_upgrade(
        env.cfg,
        env.db,
        env.parser,
        env.embedder,
        scope="missing_only",
        include_reparse=False,
        include_embeddings=True,
        include_chunks=True,
        include_tags_relations=False,
        doc_ids=[doc_sig],
    )
    assert res["ok"] is True
    assert res["errors"] == []
    assert res["chunks_updated"] == 1
    assert res["embeddings_updated"] == 1
    expected_bytes = env.cfg.embedding_dimensions * 4
    with env.db._connect() as conn:
        sig_val = conn.execute("SELECT embed_signature FROM documents WHERE doc_id = ?", (doc_sig,)).fetchone()[0]
        chunk_lens = [
            len(r["embedding_blob"])
            for r in conn.execute("SELECT embedding_blob FROM chunks WHERE doc_id = ?", (doc_sig,)).fetchall()
        ]
    assert sig_val == env.cfg.embed_signature
    assert chunk_lens and all(sz == expected_bytes for sz in chunk_lens)


def test_p0_4_centroids_and_search_hybrid_numpy_fallback_skip_mismatched_dims(tmp_path: Path) -> None:
    db = HarnessDB(tmp_path / "mismatch_np.db", embedding_dim=8)
    now = "2026-01-01T00:00:00+00:00"
    bad_vec_blob = serialize_f32(np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float32))
    with db._connect() as conn:
        conn.execute(
            """
            INSERT INTO documents
            (doc_id, filename, source_path, archive_path, md_path, json_path, topic, centroid_blob, is_active, created_at, updated_at)
            VALUES ('doc_bad', 'bad.txt', 'bad.txt', 'a', 'm', 'j', 'Docs', ?, 1, ?, ?)
            """,
            (bad_vec_blob, now, now),
        )
        conn.execute(
            "INSERT INTO pages (doc_id, page_num, text, embedding_blob) VALUES ('doc_bad', 1, 'alpha test page', ?)",
            (bad_vec_blob,),
        )
        conn.execute(
            "INSERT INTO chunks (doc_id, page_num, chunk_idx, header, text, parent_text, embedding_blob) VALUES ('doc_bad', 1, 0, 'H', 'alpha chunk text', 'alpha chunk text', ?)",
            (bad_vec_blob,),
        )
        conn.commit()
        ids, mat = db._collect_active_centroids_conn(conn)
    assert ids == []
    assert mat.shape == (0, 8)

    db.vec_enabled = False
    hits = db.search_hybrid("alpha", np.ones(8, dtype=np.float32), limit=5)
    assert isinstance(hits, list)
    db._close_thread_local_conn()


# ---------------------------------------------------------------------------
# P0 #5: Quarantine duplicate retry + zip_unpacked treated as success
# ---------------------------------------------------------------------------


def test_p0_5_quarantine_duplicate_retry_and_zip_unpacked_success(env) -> None:
    content = "Quarantined duplicate payload 998877."
    orig = env.tmp_path / "dup_q.txt"
    orig.write_text(content, encoding="utf-8")
    r_orig = ingest_file(orig, env.cfg, env.db, env.parser, env.embedder)
    assert r_orig["status"] == "ingested"

    q_dup = env.cfg.quarantine_dir / "dup_q.txt"
    q_dup.write_text(content, encoding="utf-8")
    q_dup_err = env.cfg.quarantine_dir / "dup_q.txt.error.txt"
    q_dup_err.write_text("previous error", encoding="utf-8")

    plan_before = compute_upgrade_plan(env.cfg, env.db, check_parsed_files=False)
    assert "dup_q.txt" in plan_before["quarantine_retryable_files"]

    res_dup = retry_quarantine_file("dup_q.txt", env.cfg, env.db, env.parser, env.embedder, force=False)
    assert res_dup["status"] == "duplicate"
    assert not q_dup.exists()
    assert not q_dup_err.exists()
    dup_files = list((env.cfg.archive_dir / "_duplicates").glob("*dup_q.txt"))
    assert len(dup_files) == 1

    plan_after_dup = compute_upgrade_plan(env.cfg, env.db, check_parsed_files=False)
    assert "dup_q.txt" not in plan_after_dup["quarantine_retryable_files"]
    assert plan_after_dup["counts"]["quarantine_retryable"] == 0

    q_zip = env.cfg.quarantine_dir / "batch_q.zip"
    with zipfile.ZipFile(q_zip, "w") as zf:
        zf.writestr("from_quarantine.txt", "Recovered content from quarantined zip.")
    q_zip_err = env.cfg.quarantine_dir / "batch_q.zip.error.txt"
    q_zip_err.write_text("transient zip error", encoding="utf-8")

    up_res = run_archive_upgrade(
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
    )
    assert up_res["ok"] is True
    assert up_res["quarantine_retried"] == 1
    assert up_res["quarantine_succeeded"] == 1
    assert up_res["errors"] == []
    assert not q_zip.exists()
    assert not q_zip_err.exists()


# ---------------------------------------------------------------------------
# P0 #6/#7/#11: Hardware calibration, silent CPU fallback, TTL lifecycle, HTTP 409
# ---------------------------------------------------------------------------


def test_p0_6_fingerprint_calibration_cache_and_compute_plan_rules(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    shutil.copy2(REPO_ROOT / "config.default.toml", cfg_path)
    cfg = HarnessConfig.load(cfg_path)
    cfg.ensure_directories()

    hw_base = _make_hw(total_ram_mb=16384, vram_total_mb=8192)
    fp_base = hardware_fingerprint(hw_base, cfg)
    assert fp_base != hardware_fingerprint(_make_hw(total_ram_mb=32768, vram_total_mb=8192), cfg)
    assert fp_base != hardware_fingerprint(_make_hw(total_ram_mb=16384, vram_total_mb=16384), cfg)
    cfg.raw.setdefault("performance", {})["profile"] = "eco"
    assert fp_base != hardware_fingerprint(hw_base, cfg)
    cfg.raw["performance"]["profile"] = "auto"

    cal_path = cfg.logs_dir / "hw_calibration.json"
    cal_valid = {
        "ok": True,
        "best_provider": "CUDAExecutionProvider",
        "best_onnx_threads": 2,
        "best_embed_batch_size": 256,
        "best_embed_concurrency": 3,
        "throughput_texts_per_sec": 120.0,
        "fingerprint": hardware_fingerprint(hw_base, cfg),
    }

    # Malformed JSON rejected
    cal_path.write_text("{not-valid-json", encoding="utf-8")
    assert load_cached_calibration(cfg, hw=hw_base) is None

    # Valid JSON cached, then invalidated on removal
    cal_path.write_text(json.dumps(cal_valid), encoding="utf-8")
    assert load_cached_calibration(cfg, hw=hw_base) is not None
    cal_path.unlink()
    assert load_cached_calibration(cfg, hw=hw_base) is None

    # Symlink rejected
    real_target = tmp_path / "real_cal.json"
    real_target.write_text(json.dumps(cal_valid), encoding="utf-8")
    try:
        cal_path.symlink_to(real_target)
    except OSError:
        pass
    else:
        assert load_cached_calibration(cfg, hw=hw_base) is None
        cal_path.unlink()

    # Provider mismatch ignored
    cfg.raw["performance"]["device"] = "auto"
    plan_default_gpu = build_compute_plan(hw_base, cfg, calibration={"ok": False})
    cal_mismatch = {**cal_valid, "best_provider": "DmlExecutionProvider"}
    plan_mismatch = build_compute_plan(hw_base, cfg, calibration=cal_mismatch)
    assert plan_mismatch.onnx_provider_name == "CUDAExecutionProvider"
    assert plan_mismatch.embed_batch_size == plan_default_gpu.embed_batch_size
    assert plan_mismatch.embed_concurrency == plan_default_gpu.embed_concurrency
    assert plan_mismatch.onnx_threads == plan_default_gpu.onnx_threads

    # Eco profile skips batch/concurrency calibration overrides
    cfg.raw["performance"]["profile"] = "eco"
    eco_default = build_compute_plan(hw_base, cfg, calibration={"ok": False})
    eco_cal = {
        **cal_valid,
        "fingerprint": hardware_fingerprint(hw_base, cfg),
        "best_embed_batch_size": 256,
        "best_embed_concurrency": 4,
    }
    eco_with_cal = build_compute_plan(hw_base, cfg, calibration=eco_cal)
    assert eco_with_cal.embed_batch_size == eco_default.embed_batch_size
    assert eco_with_cal.embed_concurrency == eco_default.embed_concurrency

    # GPU->CPU downgrade resets batch/rerank/concurrency to CPU defaults
    cfg.raw["performance"]["profile"] = "auto"
    cfg.raw["performance"]["device"] = "auto"
    cpu_cal = {
        **cal_valid,
        "best_provider": "CPUExecutionProvider",
        "best_embed_batch_size": 256,
        "best_embed_concurrency": 4,
    }
    downgraded = build_compute_plan(hw_base, cfg, calibration=cpu_cal)
    assert downgraded.active_device == "cpu"
    assert downgraded.onnx_provider_name == "CPUExecutionProvider"
    assert downgraded.reranker_on_gpu is False
    assert downgraded.ner_on_gpu is False
    assert downgraded.embed_batch_size == 256  # auto CPU matched calibration override
    # Without override fields, verify exact CPU defaults are restored
    cpu_cal_no_bs = {
        "ok": True,
        "best_provider": "CPUExecutionProvider",
        "fingerprint": hardware_fingerprint(hw_base, cfg),
    }
    downgraded_defaults = build_compute_plan(hw_base, cfg, calibration=cpu_cal_no_bs)
    assert downgraded_defaults.embed_batch_size == 48
    assert downgraded_defaults.rerank_batch_size == 16
    assert downgraded_defaults.embed_concurrency == 2


def test_p0_6_silent_cpu_fallback_opens_gpu_circuit_breaker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guard = get_resource_guard()
    guard.reset_gpu_circuit()

    class _FakeSess:
        def get_providers(self) -> list[str]:
            return ["CPUExecutionProvider"]

    class _FakeModel:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.model = _FakeSess()

        def close(self) -> None:
            pass

    try:
        emb = LocalEmbedder(
            model_name="intfloat/multilingual-e5-small",
            cache_dir=tmp_path / "emb",
            providers=["CUDAExecutionProvider"],
        )
        monkeypatch.setattr(emb, "_init_fastembed", lambda *a, **kw: _FakeModel())
        emb._load_model()
        assert emb._active_provider == "CPUExecutionProvider"
        assert guard.is_gpu_allowed() is False

        guard.reset_gpu_circuit()
        assert guard.is_gpu_allowed() is True

        rr = LocalReranker(
            enabled=True,
            cache_dir=tmp_path / "rr",
            providers=["CUDAExecutionProvider"],
        )
        monkeypatch.setattr(rr, "_has_cached_weights", lambda: True)
        monkeypatch.setattr(rr, "_init_cross_encoder", lambda *a, **kw: _FakeModel())
        rr._load_fastembed()
        assert rr._active_provider == "CPUExecutionProvider"
        assert guard.is_gpu_allowed() is False
    finally:
        guard.reset_gpu_circuit()


def test_p0_7_ttl_lazy_model_detach_and_retire_defer_while_in_use() -> None:
    unloaded: list[object] = []
    created: list[object] = []

    def _load() -> object:
        obj = object()
        created.append(obj)
        return obj

    m = TTLLazyModel("test-defer-detach", _load, ttl_seconds=60.0, on_unload=unloaded.append)
    with m.acquire() as inst1:
        assert m.detach() is False
        assert unloaded == []
        assert m.is_loaded is False
    assert len(unloaded) == 0  # detached instance stayed alive while in use

    assert m.detach() is True
    m2 = TTLLazyModel("test-defer-retire", _load, ttl_seconds=60.0, on_unload=unloaded.append)
    with m2.acquire() as inst2:
        assert m2.retire() is False
        assert unloaded == []
        assert m2.is_loaded is True
    assert unloaded == [inst2]
    assert m2.is_loaded is False
    assert inst1 is not inst2


def test_p0_11_calibrate_endpoint_returns_409_when_busy(env, monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(web_ui.app)
    hdrs = {"X-DocVault-Enforce-Token": "1", "X-DocVault-Token": web_ui.SESSION_TOKEN}

    monkeypatch.setattr(web_ui, "is_calibration_running", lambda: True)
    r1 = client.post("/api/system/hardware/calibrate", headers=hdrs)
    assert r1.status_code == 409

    monkeypatch.setattr(web_ui, "is_calibration_running", lambda: False)
    monkeypatch.setattr(web_ui.job_manager, "has_active_jobs", lambda: True)
    r2 = client.post("/api/system/hardware/calibrate", headers=hdrs)
    assert r2.status_code == 409


def test_p0_11_calibration_persist_oserror_returns_persisted_false(env, monkeypatch: pytest.MonkeyPatch) -> None:
    onnx_file = env.cfg.embedder_cache_dir / "dummy.onnx"
    onnx_file.parent.mkdir(parents=True, exist_ok=True)
    onnx_file.write_bytes(b"onnx")

    class _FakeTextEmbedding:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def embed(self, texts: Any, batch_size: int = 8):
            return [np.zeros(4, dtype=np.float32) for _ in texts]

    fake_fastembed = SimpleNamespace(TextEmbedding=_FakeTextEmbedding)
    monkeypatch.setitem(sys.modules, "fastembed", fake_fastembed)
    monkeypatch.setattr("src.embedder.ensure_model_registered", lambda *a, **kw: None)
    monkeypatch.setattr(hardware.os, "replace", lambda *a, **kw: (_ for _ in ()).throw(PermissionError("read-only")))

    res = run_hardware_calibration(env.cfg, force=True)
    assert res["ok"] is True
    assert res["persisted"] is False
    assert "persist_error" in res
    assert not list(env.cfg.logs_dir.glob(".hw_calibration.json*.tmp"))


# ---------------------------------------------------------------------------
# P0 #8: vault_ipc private dir & peer UID verification
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="POSIX private dir uid/mode checks")
def test_p0_8_ensure_private_dir_rejects_symlink_uid_and_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "real_dir"
    target.mkdir()
    link = tmp_path / "link_dir"
    link.symlink_to(target)
    with pytest.raises(PermissionError):
        vault_ipc._ensure_private_dir(link)

    uid_dir = tmp_path / "wrong_uid"
    uid_dir.mkdir(mode=0o700)
    monkeypatch.setattr(
        vault_ipc.os,
        "lstat",
        lambda p: SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=os.getuid() + 1),
    )
    with pytest.raises(PermissionError):
        vault_ipc._ensure_private_dir(uid_dir)

    mode_dir = tmp_path / "loose_mode"
    mode_dir.mkdir(mode=0o700)
    monkeypatch.setattr(
        vault_ipc.os,
        "lstat",
        lambda p: SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=os.getuid()),
    )
    monkeypatch.setattr(vault_ipc.os, "chmod", lambda p, m: None)
    with pytest.raises(PermissionError):
        vault_ipc._ensure_private_dir(mode_dir)


def test_p0_8_ensure_private_dir_rejects_regular_file(tmp_path: Path) -> None:
    reg_file = tmp_path / "not_a_dir"
    reg_file.write_text("x", encoding="utf-8")
    with pytest.raises(PermissionError):
        vault_ipc._ensure_private_dir(reg_file)


@pytest.mark.skipif(os.name == "nt", reason="AF_UNIX peer uid check is POSIX-only")
def test_p0_8_socket_call_aborts_before_send_on_peer_uid_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ipc_dir = tmp_path / ".ipc"
    ipc_dir.mkdir()
    sock_file = tmp_path / "vault.sock"
    sock_file.write_text("", encoding="utf-8")
    (ipc_dir / "ipc.json").write_text(json.dumps({"family": "AF_UNIX", "sock_path": str(sock_file)}), encoding="utf-8")
    (ipc_dir / "ipc.token").write_text("secret-token", encoding="utf-8")

    class _FakeSock:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.closed = False

        def settimeout(self, t: float) -> None:
            pass

        def connect(self, addr: str) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    send_called = False

    def _spy_send(*args: Any, **kwargs: Any) -> None:
        nonlocal send_called
        send_called = True

    monkeypatch.setattr(vault_ipc.socket, "socket", _FakeSock)
    monkeypatch.setattr(vault_ipc, "_verify_peer_uid", lambda conn: False)
    monkeypatch.setattr(vault_ipc, "_send_msg", _spy_send)

    assert vault_ipc._socket_call(ipc_dir, {"op": "ping"}, timeout=1.0) is None
    assert send_called is False


# ---------------------------------------------------------------------------
# P0 #9/#10: Linux cgroup clamps & AdaptiveConcurrencyController
# ---------------------------------------------------------------------------


def test_p0_9_linux_cgroup_memory_and_cpu_quota_clamps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hardware.platform, "system", lambda: "Linux")

    v2_files = {
        "/sys/fs/cgroup/memory.max": str(4096 * 1024 * 1024),
        "/sys/fs/cgroup/memory.current": str(1024 * 1024 * 1024),
        "/sys/fs/cgroup/cpu.max": "250000 100000",
    }
    monkeypatch.setattr(Path, "is_file", lambda self: self.as_posix() in v2_files)
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **kw: v2_files[self.as_posix()])

    assert hardware._clamp_linux_cgroup_memory_mb(16384, 12000) == (4096, 3072)
    assert hardware._apply_linux_cpu_quota(16) == 3

    v1_files = {
        "/sys/fs/cgroup/memory/memory.limit_in_bytes": str(2048 * 1024 * 1024),
        "/sys/fs/cgroup/memory/memory.usage_in_bytes": str(512 * 1024 * 1024),
        "/sys/fs/cgroup/cpu/cpu.cfs_quota_us": "200000",
        "/sys/fs/cgroup/cpu/cpu.cfs_period_us": "100000",
    }
    monkeypatch.setattr(Path, "is_file", lambda self: self.as_posix() in v1_files)
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **kw: v1_files[self.as_posix()])

    assert hardware._clamp_linux_cgroup_memory_mb(16384, 12000) == (2048, 1536)
    assert hardware._apply_linux_cpu_quota(16) == 2


def test_p0_10_adaptive_concurrency_clamps_max_w_1_and_recovers_additively() -> None:
    plan1 = _make_plan(ingest_workers=1, min_free_ram_mb=1024)
    for pressure, low_pow, bat in (
        ("normal", False, False),
        ("elevated", False, False),
        ("high", False, False),
        ("critical", False, False),
        ("normal", True, False),
        ("normal", False, True),
    ):
        tel = LiveTelemetry(16384, 12000, 0.2, bat, low_pow, 0, pressure, 1.0)
        assert AdaptiveConcurrencyController.recommended_limit(plan1, tel) == 1

    ctrl = AdaptiveConcurrencyController()
    plan8 = _make_plan(ingest_workers=8, min_free_ram_mb=1024)
    tel_high = LiveTelemetry(16384, 12000, 0.9, False, False, 0, "high", 10.0)
    tel_elev = LiveTelemetry(16384, 12000, 0.6, False, False, 0, "elevated", 12.5)
    assert ctrl.adjust(plan8, tel_high, now=10.0) == 4
    # Before cooldown elapses, no increase
    assert ctrl.adjust(plan8, tel_elev, now=11.0) == 4
    # After >= 2.0s cooldown, additive +1 recovery toward elevated target (6)
    assert ctrl.adjust(plan8, tel_elev, now=12.5) == 5
    assert ctrl.adjust(plan8, tel_elev, now=15.0) == 6


# ---------------------------------------------------------------------------
# P1 #12: rekey_vault rollback & VaultSession IPC reload lock gate
# ---------------------------------------------------------------------------


def test_p1_12_rekey_vault_rolls_back_on_second_replace_failure(env, monkeypatch: pytest.MonkeyPatch) -> None:
    old_key = "pytest-audit-key-2026"
    new_key = "new-rotated-key-9999"
    p1 = env.cfg.parsed_dir / "a.md.enc"
    p2 = env.cfg.parsed_dir / "b.md.enc"
    p1.write_bytes(encrypt_bytes(b"payload-one", old_key, kind="parsed_text", fast_kdf=True))
    p2.write_bytes(encrypt_bytes(b"payload-two", old_key, kind="parsed_text", fast_kdf=True))
    close_vault_sessions(seal=True)

    orig_replace = Path.replace
    part_replace_count = 0

    def _fail_second_replace(self: Path, target: Path):
        nonlocal part_replace_count
        if self.name.endswith(".rekey.part"):
            part_replace_count += 1
            if part_replace_count == 2:
                raise OSError("simulated rename failure")
        return orig_replace(self, target)

    monkeypatch.setattr(Path, "replace", _fail_second_replace)
    with pytest.raises(OSError, match="simulated rename failure"):
        rekey_vault(env.cfg, old_key, new_key)

    assert not list(env.cfg.root_dir.rglob("*.rekey.bak"))
    assert not list(env.cfg.root_dir.rglob("*.rekey.part"))
    assert decrypt_bytes(p1.read_bytes(), old_key, kind="parsed_text") == b"payload-one"
    assert decrypt_bytes(p2.read_bytes(), old_key, kind="parsed_text") == b"payload-two"
    enc_db = env.cfg.db_path.with_name(env.cfg.db_path.name + ".enc")
    if enc_db.is_file():
        assert decrypt_bytes(enc_db.read_bytes(), old_key, kind="sqlite_db")


def test_p1_12_vault_session_reload_ipc_respects_manual_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARNESS_DISABLE_KEYRING", "1")
    cfg_path = tmp_path / "config.toml"
    shutil.copy2(REPO_ROOT / "config.default.toml", cfg_path)
    cfg = HarnessConfig.load(cfg_path)
    cfg.raw.setdefault("security", {})["use_system_keyring"] = False
    cfg.ensure_directories()

    old_key = "old-key-ipc-1"
    new_key = "new-key-ipc-2"
    sess = VaultSession(cfg.db_path, old_key, cfg=cfg)
    try:
        sess.seal(force=True)
        raw_sqlite = sess._conn.serialize()
        re_enc = encrypt_bytes(raw_sqlite, new_key, kind="sqlite_db")
        sess.enc_db_path.write_bytes(re_enc)

        # Manual lock blocks IPC refresh
        set_manual_lock(cfg, True)
        assert is_manually_locked(cfg) is True
        ipc_calls: list[str] = []
        monkeypatch.setattr(vault_ipc, "get_manual_lock_from_coordinator", lambda _c: False)
        monkeypatch.setattr(vault_ipc, "fetch_key_from_coordinator", lambda _c: (ipc_calls.append("fetch"), new_key)[1])
        with pytest.raises(VaultKeyError):
            sess._reload_from_disk_locked()
        assert ipc_calls == []

        # Unlocked allows IPC refresh
        set_manual_lock(cfg, False)
        reloaded = sess._reload_from_disk_locked()
        assert reloaded is True
        assert ipc_calls == ["fetch"]
        assert sess.passphrase == new_key
    finally:
        set_manual_lock(cfg, False)
        close_vault_sessions(seal=False)


# ---------------------------------------------------------------------------
# P1 #14/#15: PDF render clamp/isolation, OOXML zip bomb, ingest rollback, PDF reparse
# ---------------------------------------------------------------------------


def test_p1_14_safe_pdf_render_scale_and_ooxml_zip_bomb_guards(tmp_path: Path) -> None:
    huge_page = SimpleNamespace(get_size=lambda: (20000.0, 20000.0))
    scale = _safe_pdf_render_scale(huge_page, 4.0)
    assert 20000.0 * scale <= 4096.0 + 1e-6
    assert (20000.0 * scale) * (20000.0 * scale) <= 16_000_000.0 + 1e-2

    many_zip = tmp_path / "many.docx"
    with zipfile.ZipFile(many_zip, "w") as zf:
        for i in range(10):
            zf.writestr(f"part_{i}.xml", "<x/>")
    with pytest.raises(ValueError, match="max entry count"):
        _validate_ooxml_zip(many_zip, max_entries=5)

    big_zip = tmp_path / "big.docx"
    with zipfile.ZipFile(big_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", "A" * (2 * 1024 * 1024))
    with pytest.raises(ValueError, match="max uncompressed size"):
        _validate_ooxml_zip(big_zip, max_uncompressed_bytes=512 * 1024)
    with pytest.raises(ValueError, match="max compression ratio"):
        _validate_ooxml_zip(big_zip, max_ratio=10)


def test_p1_14_render_pdf_pages_to_bytes_isolates_bad_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import pypdfium2 as pdfium

    pdf_path = tmp_path / "two_pages.pdf"
    p1 = Image.new("RGB", (200, 200), "white")
    p2 = Image.new("RGB", (200, 200), "white")
    p1.save(pdf_path, format="PDF", save_all=True, append_images=[p2])

    orig_doc = pdfium.PdfDocument

    class _FlakyPdfDoc:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._inner = orig_doc(*args, **kwargs)

        def __len__(self) -> int:
            return len(self._inner)

        def __getitem__(self, idx: int):
            if idx == 1:
                raise RuntimeError("corrupt page 2")
            return self._inner[idx]

        def close(self) -> None:
            self._inner.close()

    monkeypatch.setattr(pdfium, "PdfDocument", _FlakyPdfDoc)
    images, blanks = render_pdf_pages_to_bytes(pdf_path, [1, 2], dpi=72)
    assert 1 in images and images[1]
    assert 1 in blanks
    assert 2 not in images


def test_p1_15_ingest_rolls_back_parsed_files_on_batch_write_failure(env, monkeypatch: pytest.MonkeyPatch) -> None:
    src = env.tmp_path / "rollback_me.txt"
    src.write_text("Rollback test payload inside batch_write.", encoding="utf-8")

    orig_write = ingest_mod.write_protected_text
    calls = 0

    def _fail_second_write(*args: Any, **kwargs: Any):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk full on json write")
        return orig_write(*args, **kwargs)

    monkeypatch.setattr(ingest_mod, "write_protected_text", _fail_second_write)
    with pytest.raises(OSError, match="disk full on json write"):
        ingest_file(src, env.cfg, env.db, env.parser, env.embedder)

    assert not list(env.cfg.parsed_dir.rglob("*.md*"))
    assert not list(env.cfg.parsed_dir.rglob("*.json*"))


def test_p1_15_pdf_reparse_preserves_screenshot_path_and_non_vlm_flag(env, monkeypatch: pytest.MonkeyPatch) -> None:
    pdf_path = env.tmp_path / "scan_sample.pdf"
    Image.new("RGB", (400, 300), "white").save(pdf_path, format="PDF")

    fixed_text = "Stable clean extracted PDF text with enough characters to stay valid."

    def _initial_parse(path: Path, *args: Any, **kwargs: Any) -> ParsedDocument:
        return ParsedDocument(
            filename=path.name,
            page_count=1,
            pages=[
                {
                    "page_num": 1,
                    "text": fixed_text,
                    "text_source": "parser",
                    "needs_vlm_ocr": False,
                    "screenshot_path": "data/parsed/existing_shot.png.enc",
                    "blocks": [],
                }
            ],
            tables=[],
            entities=[],
            outline=[],
            full_markdown=f"<!-- Page 1 -->\n{fixed_text}",
        )

    monkeypatch.setattr(env.parser, "parse", _initial_parse)
    r = ingest_file(pdf_path, env.cfg, env.db, env.parser, env.embedder)
    doc_id = r["doc_id"]
    with env.db._connect() as conn:
        conn.execute(
            "UPDATE pages SET screenshot_path = 'data/parsed/existing_shot.png.enc', needs_vlm_ocr = 0 WHERE doc_id = ? AND page_num = 1",
            (doc_id,),
        )
        conn.commit()
    env.db.stamp_document_pipeline_versions(doc_id, parse_version=0)

    def _reparse_with_false_positive_vlm(path: Path, *args: Any, **kwargs: Any) -> ParsedDocument:
        return ParsedDocument(
            filename=path.name,
            page_count=1,
            pages=[
                {
                    "page_num": 1,
                    "text": fixed_text,
                    "text_source": "parser",
                    "needs_vlm_ocr": True,
                    "screenshot_path": "",
                    "blocks": [],
                }
            ],
            tables=[],
            entities=[],
            outline=[],
            full_markdown=f"<!-- Page 1 -->\n{fixed_text}",
        )

    monkeypatch.setattr(env.parser, "parse", _reparse_with_false_positive_vlm)
    res = run_archive_upgrade(
        env.cfg,
        env.db,
        env.parser,
        env.embedder,
        scope="missing_only",
        include_reparse=True,
        include_tags_relations=False,
        doc_ids=[doc_id],
    )
    assert res["ok"] is True
    assert res["errors"] == []
    with env.db._connect() as conn:
        row = conn.execute(
            "SELECT screenshot_path, needs_vlm_ocr FROM pages WHERE doc_id = ? AND page_num = 1",
            (doc_id,),
        ).fetchone()
    assert row is not None
    assert row["screenshot_path"] == "data/parsed/existing_shot.png.enc"
    assert int(row["needs_vlm_ocr"]) == 0


# ---------------------------------------------------------------------------
# P1 #16: JobManager rejects new jobs during restart
# ---------------------------------------------------------------------------


def test_p1_16_job_manager_reject_new_jobs() -> None:
    jm = JobManager()
    try:
        jm.reject_new_jobs()
        with pytest.raises(RuntimeError, match="Server is restarting"):
            jm.submit("test_kind", lambda _jid: "ok")
    finally:
        jm.shutdown(wait=False)
