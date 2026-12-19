"""Tests for hardware-aware compute planning, resource guards, recursive watching, and archive auto-drop."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from src import mcp_server, web_ui
from src.config import HarnessConfig
from src.db import HarnessDB
from src.embedder import LocalEmbedder
from src.hardware import (
    HardwareProfile,
    ResourceGuard,
    build_compute_plan,
)
from src.ingest import (
    ingest_pending_inbox,
    scan_all_sources,
    scan_archive_for_new_files,
    sync_watched_folders,
)
from src.parser import DocumentParser
from src.runtime import get_model_manager


def _make_hw(
    *,
    os_name: str = "Linux",
    arch: str = "x86_64",
    is_mac: bool = False,
    is_apple_silicon: bool = False,
    logical_cores: int = 12,
    physical_cores: int = 6,
    total_ram_mb: int = 32768,
    available_ram_mb: int = 24576,
    ort_providers: tuple[str, ...] = ("CPUExecutionProvider",),
    gpu_detected: bool = False,
    gpu_vendor: str = "none",
    gpu_name: str = "",
    vram_total_mb: int = 0,
    gpu_runtime_available: bool = False,
    gpu_provider: str = "",
    vram_tier: str = "cpu_only",
) -> HardwareProfile:
    return HardwareProfile(
        os_name=os_name,
        arch=arch,
        is_mac=is_mac,
        is_apple_silicon=is_apple_silicon,
        logical_cores=logical_cores,
        physical_cores=physical_cores,
        total_ram_mb=total_ram_mb,
        available_ram_mb=available_ram_mb,
        ort_providers=ort_providers,
        gpu_detected=gpu_detected,
        gpu_vendor=gpu_vendor,
        gpu_name=gpu_name,
        gpu_count=1 if gpu_detected else 0,
        vram_total_mb=vram_total_mb,
        vram_free_mb=vram_total_mb,
        gpu_runtime_available=gpu_runtime_available,
        gpu_provider=gpu_provider,
        gpu_detected_without_runtime=(gpu_detected and not gpu_runtime_available and vram_total_mb >= 2048),
        vram_tier=vram_tier,
    )


def _cfg_stub(**perf_overrides):
    perf = {"profile": "auto", "device": "auto", "ingest_sequential": False, "ocr_pool_size": 0}
    perf.update(perf_overrides)
    return SimpleNamespace(raw={"performance": perf})


def test_hardware_plan_macos_cpu_only_no_coreml(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    hw = _make_hw(
        os_name="Darwin",
        arch="arm64",
        is_mac=True,
        is_apple_silicon=True,
        logical_cores=10,
        physical_cores=10,
        total_ram_mb=16384,
        available_ram_mb=10240,
        ort_providers=("CoreMLExecutionProvider", "CPUExecutionProvider"),
        gpu_detected=True,
        gpu_vendor="apple",
        gpu_name="Apple Silicon GPU",
        vram_total_mb=0,
        gpu_runtime_available=False,
        gpu_provider="",
        vram_tier="mac_cpu_max",
    )
    plan = build_compute_plan(hw, _cfg_stub(profile="auto"), guard=ResourceGuard())
    assert plan.active_device == "cpu"
    assert plan.onnx_providers == ["CPUExecutionProvider"]
    assert "CoreMLExecutionProvider" not in str(plan.onnx_providers)
    assert plan.ingest_workers >= 2
    assert plan.ocr_pool_size * plan.ocr_workers <= plan.budget_cores
    assert plan.ner_on_gpu is False


def test_hardware_plan_vram_tiers_and_directml(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    plans = []
    for vram_mb, expected_tier in (
        (3072, "gpu_low"),
        (6144, "gpu_mid"),
        (12288, "gpu_high"),
        (24576, "gpu_ultra"),
    ):
        hw = _make_hw(
            os_name="Linux",
            logical_cores=16,
            physical_cores=8,
            total_ram_mb=32768,
            ort_providers=("CUDAExecutionProvider", "CPUExecutionProvider"),
            gpu_detected=True,
            gpu_vendor="nvidia",
            gpu_name=f"RTX Test {vram_mb}MB",
            vram_total_mb=vram_mb,
            gpu_runtime_available=True,
            gpu_provider="CUDAExecutionProvider",
            vram_tier=expected_tier,
        )
        p = build_compute_plan(hw, _cfg_stub(profile="auto"), guard=ResourceGuard())
        assert p.active_device == "gpu"
        assert p.vram_tier == expected_tier
        assert p.onnx_provider_name == "CUDAExecutionProvider"
        assert isinstance(p.onnx_providers[0], tuple)
        assert int(p.onnx_providers[0][1]["gpu_mem_limit"]) == p.vram_limit_mb * 1024 * 1024
        plans.append(p)

    # Monotonic batch sizes and VRAM caps across tiers
    assert [p.embed_batch_size for p in plans] == sorted(p.embed_batch_size for p in plans)
    assert plans[0].embed_batch_size < plans[-1].embed_batch_size
    assert plans[0].vram_limit_mb < plans[-1].vram_limit_mb
    assert plans[0].ner_on_gpu is False
    assert plans[2].ner_on_gpu is True and plans[3].ner_on_gpu is True

    # Windows DirectML enforces embed_concurrency == 1 for thread safety
    hw_dml = _make_hw(
        os_name="Windows",
        logical_cores=16,
        total_ram_mb=32768,
        ort_providers=("DmlExecutionProvider", "CPUExecutionProvider"),
        gpu_detected=True,
        gpu_vendor="amd",
        gpu_name="Radeon RX 7800 XT",
        vram_total_mb=16384,
        gpu_runtime_available=True,
        gpu_provider="DmlExecutionProvider",
        vram_tier="gpu_ultra",
    )
    p_dml = build_compute_plan(hw_dml, _cfg_stub(profile="max"), guard=ResourceGuard())
    assert p_dml.onnx_provider_name == "DmlExecutionProvider"
    assert p_dml.embed_concurrency == 1


def test_profiles_scaling_and_sequential_override(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    hw = _make_hw(logical_cores=16, total_ram_mb=32768)
    p_eco = build_compute_plan(hw, _cfg_stub(profile="eco"), guard=ResourceGuard())
    p_bal = build_compute_plan(hw, _cfg_stub(profile="balanced"), guard=ResourceGuard())
    p_auto = build_compute_plan(hw, _cfg_stub(profile="auto"), guard=ResourceGuard())
    p_max = build_compute_plan(hw, _cfg_stub(profile="max"), guard=ResourceGuard())
    p_seq = build_compute_plan(hw, _cfg_stub(profile="max", ingest_sequential=True), guard=ResourceGuard())

    assert p_eco.ingest_workers < p_bal.ingest_workers <= p_auto.ingest_workers <= p_max.ingest_workers
    assert p_eco.embed_batch_size < p_bal.embed_batch_size < p_auto.embed_batch_size < p_max.embed_batch_size
    assert p_eco.batch_cooldown_ms > 0 and p_max.batch_cooldown_ms == 0
    assert p_seq.ingest_workers == 1


def test_embedder_gpu_oom_batch_halving_and_cpu_fallback(tmp_path, monkeypatch):
    from src import embedder as emb_mod

    guard = ResourceGuard(gpu_oom_threshold=2, gpu_cooldown_sec=60.0)
    monkeypatch.setattr(emb_mod, "get_resource_guard", lambda: guard)

    calls: list[tuple[str, int]] = []
    state = {"provider": "CUDAExecutionProvider"}

    class _FakeModel:
        def __init__(self, providers=None, **_kw):
            first = providers[0] if providers else "CPUExecutionProvider"
            self.prov = first[0] if isinstance(first, tuple) else first
            state["provider"] = self.prov

        def embed(self, items, batch_size=32):
            calls.append((self.prov, batch_size))
            if self.prov == "CUDAExecutionProvider" and batch_size > 16:
                raise RuntimeError("CUDA out of memory while allocating BFCArena")
            return [np.ones((4,), dtype=np.float32) for _ in items]

    monkeypatch.setattr(
        LocalEmbedder,
        "_init_fastembed",
        staticmethod(lambda model_name, cache_dir, providers, threads: _FakeModel(providers=providers)),
    )

    emb = LocalEmbedder(
        "fake-model",
        tmp_path / "emb",
        providers=[("CUDAExecutionProvider", {"device_id": 0}), "CPUExecutionProvider"],
        batch_size=32,
        gpu_oom_fallback=True,
    )
    vecs = emb.embed_passages(["hello world", "second doc"])
    assert len(vecs) == 2
    assert calls[0] == ("CUDAExecutionProvider", 32)
    assert calls[1] == ("CUDAExecutionProvider", 16)

    # Force persistent CUDA OOM -> trips circuit breaker and falls back to CPU cleanly
    class _AlwaysOomModel:
        def __init__(self, providers=None, **_kw):
            first = providers[0] if providers else "CPUExecutionProvider"
            self.prov = first[0] if isinstance(first, tuple) else first

        def embed(self, items, batch_size=32):
            calls.append((self.prov, batch_size))
            if self.prov == "CUDAExecutionProvider":
                raise RuntimeError("CUDA out of memory")
            return [np.ones((4,), dtype=np.float32) for _ in items]

    monkeypatch.setattr(
        LocalEmbedder,
        "_init_fastembed",
        staticmethod(lambda model_name, cache_dir, providers, threads: _AlwaysOomModel(providers=providers)),
    )
    emb2 = LocalEmbedder(
        "fake-model-2",
        tmp_path / "emb2",
        providers=[("CUDAExecutionProvider", {"device_id": 0}), "CPUExecutionProvider"],
        batch_size=16,
        gpu_oom_fallback=True,
    )
    vecs2 = emb2.embed_passages(["a", "b"])
    assert len(vecs2) == 2
    assert guard.is_gpu_allowed() is False
    assert emb2._active_provider == "CPUExecutionProvider"


def test_resource_guard_ram_pressure_and_large_file_gate(monkeypatch):
    guard = ResourceGuard()
    monkeypatch.setattr("src.hardware.get_system_memory_mb", lambda: (8192, 512))
    under, avail = guard.check_ram_pressure(1024)
    assert under is True and avail == 512
    ok = guard.wait_for_ram_headroom(1024, max_wait_sec=0.2)
    assert ok is False
    assert guard.status()["ram_throttle_count"] >= 1

    active = 0
    max_active = 0
    lock = threading.Lock()

    def _work():
        nonlocal active, max_active
        with guard.large_file_gate(30 * 1024 * 1024, threshold_mb=25, concurrency=1):
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1

    threads = [threading.Thread(target=_work) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert max_active == 1


@pytest.fixture
def hw_env(tmp_path, monkeypatch):
    root = tmp_path / "dv"
    root.mkdir()
    tpl = Path(__file__).resolve().parent.parent / "config.default.toml"
    cfg_path = root / "config.toml"
    cfg_path.write_text(tpl.read_text(encoding="utf-8"), encoding="utf-8")
    cfg = HarnessConfig.load(cfg_path)
    cfg.raw.setdefault("security", {})["encrypt_vault"] = False
    cfg.raw.setdefault("reranker", {})["enabled"] = False
    cfg.raw.setdefault("performance", {})["max_workers"] = 3
    cfg.raw.setdefault("performance", {})["ingest_sequential"] = False
    cfg.save()
    cfg.ensure_directories()

    class _DummyEmbedder:
        def embed_passages(self, texts):
            return [np.full((384,), float((idx % 7) + 1) * 0.05, dtype=np.float32) for idx, _ in enumerate(texts)]

        def embed_query(self, q):
            return np.full((384,), 0.1, dtype=np.float32)

        def unload(self):
            return True

    db = HarnessDB(cfg.db_path, embedding_dim=384)
    parser = DocumentParser(backend="ocria-nano", cache_dir=cfg.ocria_cache_dir, max_pages=10, min_chars_per_page=20)
    embedder = _DummyEmbedder()

    mm = get_model_manager()
    monkeypatch.setattr(mm, "get_db", lambda _c: db)
    monkeypatch.setattr(mm, "get_parser", lambda _c: parser)
    monkeypatch.setattr(mm, "get_embedder", lambda _c: embedder)
    monkeypatch.setattr(HarnessConfig, "load", classmethod(lambda cls, path=None: HarnessConfig(raw=cfg.raw, config_path=cfg_path, root_dir=root) if path is None else HarnessConfig.__dict__["load"].__func__(cls, path)))
    monkeypatch.setattr(HarnessConfig, "load_cached", classmethod(lambda cls, config_path=None: HarnessConfig(raw=cfg.raw, config_path=cfg_path, root_dir=root)))
    monkeypatch.setattr(mcp_server, "_CFG", cfg)
    monkeypatch.setattr(mcp_server, "_DB", db)
    monkeypatch.setattr(mcp_server, "_EMBEDDER", embedder)
    monkeypatch.setattr(web_ui, "_ORIG_LOCAL_EMBEDDER", _DummyEmbedder)

    return SimpleNamespace(cfg=cfg, db=db, parser=parser, embedder=embedder, tmp_path=tmp_path)


def test_recursive_watch_auto_sort_archive_drop_and_parallel_ingest(hw_env):
    cfg = hw_env.cfg
    db = hw_env.db

    # 1. External watched folder with deeply nested dirs & ignored dirs (.git / node_modules)
    ext_root = hw_env.tmp_path / "ext_watch"
    nested = ext_root / "Sub1" / "Sub2"
    nested.mkdir(parents=True, exist_ok=True)
    (ext_root / "Sub1" / ".git").mkdir(parents=True, exist_ok=True)
    (ext_root / "Sub1" / "node_modules").mkdir(parents=True, exist_ok=True)
    (ext_root / "Sub1" / ".git" / "config.txt").write_text("git secret", encoding="utf-8")
    (ext_root / "Sub1" / "node_modules" / "pkg.txt").write_text("ignored node file", encoding="utf-8")
    inv_file = nested / "invoice_99.txt"
    inv_file.write_text("Rechnung Nr. RE-9921 Gesamtbetrag 250,00 EUR IBAN DE89370400440532013000", encoding="utf-8")

    cfg.save_watched_folders(
        [
            {
                "id": "wf_test",
                "path": str(ext_root),
                "target_topic": "",
                "mode": "copy",
                "recursive": True,
                "preserve_subfolders": False,
                "enabled": True,
            }
        ]
    )
    sync_res = sync_watched_folders(cfg)
    assert sync_res["processed"] == 1
    assert sync_res["results"][0]["topic"] == "Финансы"  # auto-sorted without Sub1/Sub2 mirroring

    # 2. Untracked file & duplicate dropped directly into data/archive/<RandomSub>/
    arch_drop_dir = cfg.archive_dir / "RandomDrop"
    arch_drop_dir.mkdir(parents=True, exist_ok=True)
    drop_gov = arch_drop_dir / "jobcenter_drop.txt"
    drop_gov.write_text("Jobcenter Bescheid BG-Nr: 99999BG0012345 Steuer-ID: 86095742719", encoding="utf-8")
    drop_dup = arch_drop_dir / "dup_invoice.txt"
    drop_dup.write_text(inv_file.read_text(encoding="utf-8"), encoding="utf-8")

    arch_res = scan_archive_for_new_files(cfg)
    assert arch_res["processed"] == 2
    assert any(r.get("status") == "ingested" and r.get("topic") == "Госорганы_и_Справки" for r in arch_res["results"])
    assert any(r.get("status") == "duplicate" for r in arch_res["results"])
    assert not drop_gov.exists()
    assert not drop_dup.exists()
    assert not arch_drop_dir.exists()  # empty unregistered drop folder removed cleanly

    # Second scan must process 0 files (zero self-trigger loop!)
    arch_res2 = scan_archive_for_new_files(cfg)
    assert arch_res2["processed"] == 0

    # 3. Parallel multi-file inbox ingest including a duplicate pair
    inbox = cfg.extra_inbox_dirs[0]
    for i in range(5):
        (inbox / f"doc_{i}.txt").write_text(f"Contract agreement #{i} value {100 + i} EUR", encoding="utf-8")
    (inbox / "doc_dup.txt").write_text("Contract agreement #0 value 100 EUR", encoding="utf-8")
    res_par = ingest_pending_inbox(cfg)
    assert len(res_par) == 6
    ingested_n = sum(1 for r in res_par if r.get("status") == "ingested")
    dup_n = sum(1 for r in res_par if r.get("status") == "duplicate")
    assert ingested_n == 5 and dup_n == 1
    assert db.get_stats()["documents"] == 7  # 1 watched + 1 archive drop + 5 unique inbox docs

    # 4. Unified scan API + MCP scan_inboxes_now + hardware API endpoints
    (cfg.archive_dir / "Incoming" / "medical_note.txt").parent.mkdir(parents=True, exist_ok=True)
    (cfg.archive_dir / "Incoming" / "medical_note.txt").write_text("Diagnose und Rezept Arztbrief 15.04.2026", encoding="utf-8")
    unified = scan_all_sources(cfg)
    assert unified["archive_processed"] == 1 and unified["processed"] == 1

    client = TestClient(web_ui.app)
    r_hw = client.get("/api/system/hardware")
    assert r_hw.status_code == 200
    hw_json = r_hw.json()
    assert hw_json["ok"] is True
    assert "hardware" in hw_json and "compute_plan" in hw_json and "guard_status" in hw_json

    r_pref = client.patch(
        "/api/system/preferences",
        json={
            "performance_profile": "eco",
            "auto_watch_archive": False,
            "fallback_scan_interval_sec": 60,
        },
    )
    assert r_pref.status_code == 200
    pj = r_pref.json()
    assert pj["compute_plan"]["profile"] == "eco"
    assert pj["auto_watch_archive"] is False
    assert pj["fallback_scan_interval_sec"] == 60

    r_scan = client.post("/api/inbox/scan")
    assert r_scan.status_code == 200 and r_scan.json()["ok"] is True

    mcp_res = mcp_server.scan_inboxes_now()
    assert mcp_res["ok"] is True and "archive_processed" in mcp_res and "watched_processed" in mcp_res


def test_non_recursive_watched_folder_ignores_subfolders(hw_env):
    cfg = hw_env.cfg
    nonrec_root = hw_env.tmp_path / "nonrec_watch"
    sub = nonrec_root / "NestedSub"
    sub.mkdir(parents=True, exist_ok=True)
    top_file = nonrec_root / "top_contract.txt"
    sub_file = sub / "nested_invoice.txt"
    top_file.write_text("Mietvertrag Nr. NR-100 vom 01.05.2026 uber 900 EUR.", encoding="utf-8")
    sub_file.write_text("Rechnung Nr. NR-SUB-200 Gesamt 450 EUR.", encoding="utf-8")

    cfg.save_watched_folders(
        [
            {
                "id": "wf_nonrec",
                "path": str(nonrec_root),
                "target_topic": "",
                "mode": "copy",
                "recursive": False,
                "preserve_subfolders": False,
                "enabled": True,
            }
        ]
    )
    res = sync_watched_folders(cfg)
    assert res["processed"] == 1
    assert res["results"][0]["filename"] == "top_contract.txt"
    assert top_file.is_file() and sub_file.is_file()
