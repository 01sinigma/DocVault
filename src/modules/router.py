"""FastAPI APIRouter exposing all optional DocVault modules cleanly outside core web_ui routes."""

from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..logging_utils import log_event
from ..web_events import event_bus
from . import get_modules_status
from .orphan_triage import analyze_orphan_documents
from .semantic_graph import build_modular_graph
from .smart_titles import backfill_missing_display_titles, rename_archive_copy


class ModulesUpdateRequest(BaseModel):
    modules: dict[str, bool] | None = None
    audio: dict[str, Any] | None = None
    ner_enabled: bool | None = None


class TitleRenameRequest(BaseModel):
    display_title: str | None = None
    new_stem: str | None = None
    rename_file: bool = False


class StandaloneToggleRequest(BaseModel):
    is_standalone: bool = True


def create_modules_router(
    *,
    load_cfg: Callable[[], Any],
    get_runtime: Callable[[], tuple[Any, Any, Any]],
    require_unlocked: Callable[[Any], None],
    seal_fn: Callable[[Any], None],
) -> APIRouter:
    """Create modular router bound dynamically to web_ui's runtime getters so tests can monkeypatch them."""
    router = APIRouter()

    @router.get("/api/system/modules")
    def api_get_modules() -> dict[str, Any]:
        cfg = load_cfg()
        require_unlocked(cfg)
        return get_modules_status(cfg)

    @router.patch("/api/system/modules")
    def api_update_modules(req: ModulesUpdateRequest) -> dict[str, Any]:
        cfg = load_cfg()
        require_unlocked(cfg)
        try:
            cfg.set_module_settings(
                modules=req.modules,
                audio=req.audio,
                ner_enabled=req.ner_enabled,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        log_event(cfg.logs_dir, "web_ui", "modules_updated", {"modules": cfg.modules_flags})
        event_bus.publish_sync("state_changed", {"kind": "modules"})
        return get_modules_status(cfg)

    @router.post("/api/modules/titles/{doc_id}/rename")
    def api_module_title_rename(doc_id: str, req: TitleRenameRequest) -> dict[str, Any]:
        cfg, db, _ = get_runtime()
        if not cfg.is_module_enabled("smart_titles"):
            raise HTTPException(status_code=409, detail="Module smart_titles is disabled")
        res = rename_archive_copy(
            cfg,
            db,
            doc_id,
            display_title=req.display_title,
            new_stem=req.new_stem,
            rename_file=bool(req.rename_file),
            actor="web_ui_user",
        )
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Rename failed"))
        seal_fn(cfg)
        event_bus.publish_sync("state_changed", {"kind": "document", "action": "rename", "doc_id": doc_id})
        return res

    @router.post("/api/modules/titles/auto-fill")
    def api_module_titles_autofill(limit: int = Query(default=500, ge=1, le=2000)) -> dict[str, Any]:
        cfg, db, _ = get_runtime()
        if not cfg.is_module_enabled("smart_titles"):
            raise HTTPException(status_code=409, detail="Module smart_titles is disabled")
        res = backfill_missing_display_titles(cfg, db, limit=limit)
        seal_fn(cfg)
        event_bus.publish_sync("state_changed", {"kind": "document", "action": "titles_autofill"})
        return res

    @router.get("/api/modules/orphans")
    def api_module_orphans(
        limit: int = Query(default=100, ge=1, le=500),
        include_standalone: int = Query(default=0),
        max_candidates: int = Query(default=3, ge=1, le=8),
    ) -> dict[str, Any]:
        cfg, db, _ = get_runtime()
        if not cfg.is_module_enabled("orphan_triage"):
            raise HTTPException(status_code=409, detail="Module orphan_triage is disabled")
        return analyze_orphan_documents(
            db,
            cfg,
            limit=limit,
            include_standalone=bool(include_standalone),
            max_candidates=max_candidates,
        )

    @router.post("/api/modules/orphans/{doc_id}/standalone")
    def api_module_orphan_standalone(doc_id: str, req: StandaloneToggleRequest) -> dict[str, Any]:
        cfg, db, _ = get_runtime()
        if not cfg.is_module_enabled("orphan_triage"):
            raise HTTPException(status_code=409, detail="Module orphan_triage is disabled")
        if not db.document_exists(doc_id):
            raise HTTPException(status_code=404, detail="Document not found")
        ok = db.set_document_standalone(doc_id, bool(req.is_standalone), actor="web_ui_user")
        seal_fn(cfg)
        event_bus.publish_sync("state_changed", {"kind": "document", "action": "standalone", "doc_id": doc_id})
        return {"ok": ok, "doc_id": doc_id, "is_standalone": bool(req.is_standalone)}

    @router.get("/api/modules/graph")
    def api_module_graph(
        preset: str = Query(default="documents"),
        topic: str | None = Query(default=None),
        include_subfolders: bool = Query(default=True),
        relation_type: str | None = Query(default=None),
        limit_nodes: int = Query(default=120, ge=10, le=400),
        include_entities: bool | None = Query(default=None),
        include_topics: bool | None = Query(default=None),
        hide_semantic: bool | None = Query(default=None),
        include_proposed: bool = Query(default=False),
        status_filter: str | None = Query(default=None),
    ) -> dict[str, Any]:
        cfg, db, _ = get_runtime()
        if not cfg.is_module_enabled("semantic_graph"):
            raise HTTPException(status_code=409, detail="Module semantic_graph is disabled")
        return build_modular_graph(
            db,
            cfg,
            preset=preset,
            topic=topic,
            include_subfolders=include_subfolders,
            relation_type=relation_type,
            limit_nodes=limit_nodes,
            include_entities=include_entities,
            include_topics=include_topics,
            hide_semantic=hide_semantic,
            include_proposed=include_proposed,
            status_filter=status_filter,
        )

    return router
