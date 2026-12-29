"""Tests for modular v1.6 features: module toggles, smart_titles, orphan_triage, semantic_graph, audio_local, release_manifest."""

from __future__ import annotations

import hashlib
import json
import struct
import wave
from pathlib import Path
from typing import Any

import pytest

from src import archive_intel, updater
from src.modules import get_modules_status
from src.modules.audio_transcriber import transcribe_audio_file
from src.modules.release_manifest import (
    compare_pipeline_manifests,
    parse_pipeline_manifest_from_release,
)
from src.modules.smart_titles import generate_display_title
from src.parser import DocumentParser
from tests.test_v15_ux_mcp_updater import _make_isolated_env


def _write_wav(path: Path, duration_sec: float = 1.0, rate: int = 8000) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, int(rate * duration_sec))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(struct.pack("<" + "h" * n_frames, *([0] * n_frames)))
    return path.read_bytes()


def _seed_doc(
    cfg: Any,
    db: Any,
    *,
    doc_id: str,
    filename: str,
    topic: str = "General",
    text: str = "Sample document text with sufficient characters for testing.",
    doc_type: str = "document",
    summary: str = "",
    doc_date: str = "2026-03-10",
    display_title: str = "",
    original_bytes: bytes | None = None,
    entities: list[dict[str, Any]] | None = None,
    tags: list[dict[str, Any]] | None = None,
) -> tuple[Path, Path]:
    import numpy as np

    arch = cfg.archive_dir / topic / filename
    orig = cfg.originals_dir / filename
    md_path = cfg.parsed_dir / f"{doc_id}.md"
    json_path = cfg.parsed_dir / f"{doc_id}.json"
    arch.parent.mkdir(parents=True, exist_ok=True)
    orig.parent.mkdir(parents=True, exist_ok=True)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    payload = original_bytes if original_bytes is not None else text.encode("utf-8")
    arch.write_bytes(payload)
    orig.write_bytes(payload)
    md_path.write_text(f"<!-- Page 1 -->\n{text}\n", encoding="utf-8")
    json_path.write_text("{}", encoding="utf-8")

    arch_rel = arch.relative_to(cfg.root_dir).as_posix()
    orig_rel = orig.relative_to(cfg.root_dir).as_posix()
    db.upsert_document(
        doc_id=doc_id,
        filename=filename,
        source_path=orig_rel,
        archive_path=arch_rel,
        md_path=md_path.relative_to(cfg.root_dir).as_posix(),
        json_path=json_path.relative_to(cfg.root_dir).as_posix(),
        original_filename=filename,
        original_path=orig_rel,
        topic=topic,
        doc_type=doc_type,
        doc_date=doc_date,
        summary=summary,
        page_count=1,
        outline=[],
        parser_backend="test",
        llm_profile="raw",
        quality_tier="medium:raw",
        quality_warning="",
        display_title=display_title,
    )
    db.add_pages_and_tables(
        doc_id=doc_id,
        filename=filename,
        topic=topic,
        pages=[{"page_num": 1, "text": text, "blocks": [], "needs_vlm_ocr": False}],
        embeddings=[np.zeros(cfg.embedding_dimensions, dtype=np.float32)],
        tables=[],
        update_centroid=False,
    )
    if entities:
        db.add_entities_and_build_relations(doc_id, entities)
    if tags:
        db.upsert_manual_tags(doc_id, tags)
    return arch, orig


def test_modules_toggle_api_and_409_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, db, client = _make_isolated_env(tmp_path, monkeypatch)
    _seed_doc(cfg, db, doc_id="d1", filename="sample.txt", topic="Contracts")

    r = client.get("/api/system/modules")
    assert r.status_code == 200
    body = r.json()
    assert set(body["modules"].keys()) == {
        "smart_titles",
        "orphan_triage",
        "semantic_graph",
        "audio_local",
        "github_update_modal",
    }
    assert all(body["modules"].values())
    assert "audio" in body and "ner" in body

    # Disable 3 modular endpoints + update audio & ner settings
    rp = client.patch(
        "/api/system/modules",
        json={
            "modules": {"smart_titles": False, "orphan_triage": False, "semantic_graph": False},
            "audio": {"model_size": "base", "language": "ru"},
            "ner_enabled": True,
        },
    )
    assert rp.status_code == 200
    pdata = rp.json()
    assert pdata["modules"]["smart_titles"] is False
    assert pdata["modules"]["orphan_triage"] is False
    assert pdata["modules"]["semantic_graph"] is False
    assert pdata["audio"]["model_size"] == "base"
    assert pdata["audio"]["language"] == "ru"
    assert pdata["ner"]["enabled"] is True

    # Disabled modules return 409
    assert client.post("/api/modules/titles/d1/rename", json={"display_title": "New"}).status_code == 409
    assert client.post("/api/modules/titles/auto-fill").status_code == 409
    assert client.get("/api/modules/orphans").status_code == 409
    assert client.post("/api/modules/orphans/d1/standalone", json={"is_standalone": True}).status_code == 409
    assert client.get("/api/modules/graph?preset=entities").status_code == 409

    # Core APIs remain unaffected
    assert client.get("/api/graph").status_code == 200
    assert client.get("/api/documents").status_code == 200
    assert client.get("/api/status").json()["modules"]["orphan_triage"] is False

    # Re-enable and confirm validation rejects unknown module id
    assert client.patch("/api/system/modules", json={"modules": {"nonexistent": True}}).status_code == 400
    assert get_modules_status(cfg)["modules"]["audio_local"] is True


def test_smart_titles_generation_rename_and_autofill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, db, client = _make_isolated_env(tmp_path, monkeypatch)

    # Junk scan stem uses summary first sentence
    t_junk = generate_display_title(
        filename="IMG_001.jpg",
        summary="Electricity bill for March 2026. Paid in full.",
    )
    assert "Electricity bill for March 2026" in t_junk

    t_scan = generate_display_title(filename="scan_04.pdf", doc_type="receipt", topic="Finance")
    assert "Receipt" in t_scan

    # Invoice with tags/entities
    t_inv = generate_display_title(
        filename="scan_123.pdf",
        doc_type="invoice",
        tags=[{"tag_type": "doc_number", "value": "42"}, {"tag_type": "counterparty", "value": "Acme Corp"}],
    )
    assert "Invoice #42" in t_inv and "Acme Corp" in t_inv

    # Audio stem
    t_aud = generate_display_title(filename="2026-03-18_landlord_call.wav", doc_type="audio")
    assert t_aud.startswith("Audio") and "landlord call" in t_aud

    # Seed doc and test rename_archive_copy leaves data/originals/ untouched byte-for-byte
    orig_bytes = b"ORIGINAL-IMMUTABLE-CONTENT-123"
    arch_old, orig_path = _seed_doc(
        cfg,
        db,
        doc_id="d_ren",
        filename="2026-03-10_IMG_001.txt",
        topic="Finance",
        summary="Monthly utility receipt for gas heating.",
        original_bytes=orig_bytes,
    )
    assert orig_path.read_bytes() == orig_bytes

    rr = client.post(
        "/api/modules/titles/d_ren/rename",
        json={"display_title": "Gas Receipt March", "new_stem": "gas_receipt_march", "rename_file": True},
    )
    assert rr.status_code == 200
    rdata = rr.json()
    assert rdata["ok"] is True
    assert rdata["renamed"] is True
    assert rdata["display_title"] == "Gas Receipt March"
    assert "gas_receipt_march" in rdata["filename"]
    assert not arch_old.exists()
    assert (cfg.root_dir / rdata["archive_path"]).is_file()
    # Original copy is completely untouched
    assert orig_path.is_file()
    assert orig_path.read_bytes() == orig_bytes

    # Auto-fill populates missing display_title
    _seed_doc(cfg, db, doc_id="d_blank", filename="scan_04.txt", topic="Contracts", summary="Rental addendum terms.")
    ra = client.post("/api/modules/titles/auto-fill")
    assert ra.status_code == 200
    assert ra.json()["updated_count"] >= 1
    assert db.get_document_passport("d_blank")["display_title"] != ""


def test_orphan_triage_and_standalone_lint_exclusion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, db, client = _make_isolated_env(tmp_path, monkeypatch)

    _seed_doc(
        cfg,
        db,
        doc_id="d_empty",
        filename="blank_scan.txt",
        topic="Misc",
        text="tiny",
        summary="",
    )
    _seed_doc(
        cfg,
        db,
        doc_id="d_cand",
        filename="landlord_deposit_letter.txt",
        topic="Contracts",
        text="Discussion regarding rental agreement deposit refund from Acme Landlord Berlin.",
        summary="Rental agreement deposit refund Acme Landlord Berlin.",
    )
    _seed_doc(
        cfg,
        db,
        doc_id="d_anchor",
        filename="rental_agreement_acme.txt",
        topic="Contracts",
        text="Official rental agreement deposit schedule with Acme Landlord Berlin.",
        summary="Official rental agreement deposit Acme Landlord Berlin.",
    )

    r = client.get("/api/modules/orphans")
    assert r.status_code == 200
    data = r.json()
    by_id = {it["doc_id"]: it for it in data["items"]}
    assert by_id["d_empty"]["diagnosis"] == "empty_or_low_text"
    assert by_id["d_cand"]["diagnosis"] == "has_link_candidates"
    assert any(c["doc_id"] == "d_anchor" for c in by_id["d_cand"]["candidates"])

    # Mark empty doc standalone -> excluded from default orphans AND from lint_archive
    rs = client.post("/api/modules/orphans/d_empty/standalone", json={"is_standalone": True})
    assert rs.status_code == 200 and rs.json()["is_standalone"] is True

    r_after = client.get("/api/modules/orphans")
    assert r_after.status_code == 200
    assert all(it["doc_id"] != "d_empty" for it in r_after.json()["items"])
    assert r_after.json()["standalone_count"] == 1

    # Visible when include_standalone=1
    r_inc = client.get("/api/modules/orphans?include_standalone=1")
    assert any(it["doc_id"] == "d_empty" and it["is_standalone"] for it in r_inc.json()["items"])

    # Excluded from archive_intel.lint_archive orphan_documents
    lint = archive_intel.lint_archive(db, cfg, checks=["orphan_documents"])
    lint_doc_ids = {f.get("doc_id") for f in lint.get("findings", [])}
    assert "d_empty" not in lint_doc_ids


def test_semantic_graph_presets_entities_dossiers_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, db, client = _make_isolated_env(tmp_path, monkeypatch)

    _seed_doc(
        cfg,
        db,
        doc_id="d1",
        filename="scan_01.txt",
        topic="Contracts",
        summary="Service agreement with Acme GmbH.",
        entities=[{"entity_type": "organization", "value": "Acme GmbH", "normalized_value": "acme gmbh", "page_num": 1}],
    )
    _seed_doc(
        cfg,
        db,
        doc_id="d2",
        filename="scan_02.txt",
        topic="Finance",
        summary="Invoice from Acme GmbH.",
        entities=[{"entity_type": "organization", "value": "Acme GmbH", "normalized_value": "acme gmbh", "page_num": 1}],
    )
    db.upsert_dossier(
        entity_key="Acme GmbH",
        title="Acme GmbH Dossier",
        content="Consolidated summary of Acme GmbH contracts and invoices.",
        topic="Dossiers",
        source_doc_ids=["d1", "d2"],
        source_hash="abc123",
        created_by="test",
    )
    db.add_event(
        title="Contract Renewal",
        event_date="2026-06-01",
        event_time="10:00",
        category="deadline",
        doc_id="d1",
    )

    re_ent = client.get("/api/modules/graph?preset=entities")
    assert re_ent.status_code == 200
    g_ent = re_ent.json()
    assert g_ent["preset"] == "entities"
    ent_nodes = [n for n in g_ent["nodes"] if n.get("node_type") == "entity"]
    assert any(n["entity_key"] == "Acme GmbH" and n["can_compile_dossier"] is True for n in ent_nodes)
    assert all(str(n.get("display_title") or "").strip() for n in g_ent["nodes"] if n.get("node_type") == "document")

    re_mean = client.get("/api/modules/graph?preset=meanings")
    assert re_mean.status_code == 200
    g_mean = re_mean.json()
    assert g_mean["preset"] == "meanings"
    assert g_mean["dossier_node_count"] >= 1
    assert g_mean["event_node_count"] >= 1
    node_types = {n.get("node_type") for n in g_mean["nodes"]}
    assert {"document", "dossier", "event"}.issubset(node_types)


def test_audio_local_fallback_whisper_mock_disabled_and_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, db, client = _make_isolated_env(tmp_path, monkeypatch)
    wav_path = tmp_path / "call_note.wav"
    wav_bytes = _write_wav(wav_path, duration_sec=2.0)

    # 1. Mocked transcriber_fn yields timestamped Markdown
    res_mock = transcribe_audio_file(
        wav_path,
        cfg=cfg,
        transcriber_fn=lambda _p: [
            {"start_sec": 0.0, "end_sec": 4.2, "text": "Hello regarding deposit refund"},
            {"start_sec": 15.0, "end_sec": 20.0, "text": "Payment scheduled Friday"},
        ],
    )
    assert res_mock["ok"] is True
    assert res_mock["backend"] == "custom"
    assert "**[00:00]** Hello regarding deposit refund" in res_mock["markdown"]
    assert "**[00:15]** Payment scheduled Friday" in res_mock["markdown"]

    # 2. Metadata-only fallback when Whisper packages absent
    res_fb = transcribe_audio_file(wav_path, cfg=cfg)
    assert res_fb["ok"] is True
    assert res_fb["duration_sec"] == pytest.approx(2.0, abs=0.2)
    assert res_fb["backend"] in {"metadata_only", "mlx_whisper", "faster_whisper"}

    # 3. Disabling modules.audio_local routes through DocumentParser(audio_cfg=cfg)
    cfg.set_module_settings(modules={"audio_local": False})
    parser_disabled = DocumentParser(audio_cfg=cfg)
    parsed_off = parser_disabled.parse(wav_path)
    assert parsed_off.doc_type == "audio"
    assert parsed_off.yaml_meta.get("audio_backend") == "disabled"
    cfg.set_module_settings(modules={"audio_local": True})

    # 4. Ingested audio transcript searchable + inline audio/wav stream
    _seed_doc(
        cfg,
        db,
        doc_id="d_aud",
        filename="2026-03-18_call_note.wav",
        topic="Calls",
        doc_type="audio",
        text=res_mock["markdown"],
        original_bytes=wav_bytes,
    )
    hits = db.find_exact("deposit refund")
    assert any(h["doc_id"] == "d_aud" for h in hits["text_matches"])

    r_stream = client.get("/api/documents/d_aud/original?inline=1")
    assert r_stream.status_code == 200
    assert r_stream.headers["content-type"].startswith("audio/wav")
    assert r_stream.content == wav_bytes


def test_release_manifest_comparison_and_github_release_zip_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Comment marker parsing
    body_sw = 'Release notes\n<!-- docvault-pipeline: {"schema_version": 6, "parse_version": 2, "chunk_version": 2, "tag_version": 2} -->'
    parsed_sw = parse_pipeline_manifest_from_release(body_sw)
    assert parsed_sw == {"schema_version": 6, "parse_version": 2, "chunk_version": 2, "tag_version": 2}

    local = {"schema_version": 6, "parse_version": 2, "chunk_version": 2, "tag_version": 2}
    assert compare_pipeline_manifests(local, parsed_sw, is_newer=True) == ([], "software_only", False)
    assert compare_pipeline_manifests(local, parsed_sw, is_newer=False) == ([], "up_to_date", False)
    assert compare_pipeline_manifests(local, {}, is_newer=True) == ([], "unknown_release", True)

    remote_pipe = {"schema_version": 6, "parse_version": 3, "chunk_version": 2, "tag_version": 3}
    changes, kind, suggest = compare_pipeline_manifests(local, remote_pipe, is_newer=True)
    assert kind == "pipeline_upgrade"
    assert suggest is True
    assert "parse_version: 2 -> 3" in changes
    assert "tag_version: 2 -> 3" in changes

    # Release ZIP branch of updater.check_github_updates (non-git root)
    cfg, _db, _client = _make_isolated_env(tmp_path, monkeypatch)
    src_dir = cfg.root_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "parser.py").write_text(
        "PARSE_PIPELINE_VERSION = 2\nCHUNK_PIPELINE_VERSION = 2\nTAG_RULES_VERSION = 2\n",
        encoding="utf-8",
    )
    (src_dir / "db.py").write_text("SCHEMA_VERSION = 6\n", encoding="utf-8")
    fake_release = {
        "tag_name": "v9.9.9",
        "html_url": "https://github.com/example/docvault/releases/tag/v9.9.9",
        "body": "Bug fixes\n" + body_sw,
        "assets": [
            {
                "name": "docvault-v9.9.9.zip",
                "browser_download_url": "https://github.com/example/docvault/releases/download/v9.9.9/docvault-v9.9.9.zip",
                "digest": "sha256:" + ("a" * 64),
            }
        ],
    }

    class _FakeResp:
        status_code = 200
        text = ""
        url = "https://api.github.com/repos/example/docvault/releases/latest"

        def json(self) -> dict[str, Any]:
            return fake_release

    class _FakeClient:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def get(self, *_a: Any, **_kw: Any) -> _FakeResp:
            return _FakeResp()

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_a: Any) -> bool:
            return False

    import httpx

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    cfg.raw.setdefault("server", {})["github_repo"] = "example/docvault"
    cfg.save()

    res = updater.check_github_updates(cfg, fetch=True)
    assert res["update_available"] is True
    assert res["update_kind"] == "software_only"
    assert res["suggest_reanalyze"] is False
    assert res["knowledge_base_protected"] is True
