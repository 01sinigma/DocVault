"""Module: semantic_graph — multi-layer graph builder (documents, organizations/entities, meanings/dossiers/events)."""

from __future__ import annotations

import json
from typing import Any

from .smart_titles import generate_display_title

GRAPH_PRESETS = frozenset({"documents", "entities", "meanings"})
_ENTITY_HUB_TYPES = ("organization", "person", "clinic", "project", "counterparty", "doctor", "address")


def build_modular_graph(
    db: Any,
    cfg: Any,
    *,
    preset: str = "documents",
    topic: str | None = None,
    include_subfolders: bool = True,
    relation_type: str | None = None,
    limit_nodes: int = 120,
    include_entities: bool | None = None,
    include_topics: bool | None = None,
    include_dossiers: bool | None = None,
    include_events: bool | None = None,
    hide_semantic: bool | None = None,
    include_proposed: bool = False,
    status_filter: str | None = None,
) -> dict[str, Any]:
    """Extend core get_graph_data() with presets, raw entity hubs, dossiers, events, and display_title."""
    _ = cfg
    eff_preset = preset if preset in GRAPH_PRESETS else "documents"
    eff_ent = include_entities if include_entities is not None else (eff_preset == "entities")
    eff_top = include_topics if include_topics is not None else (eff_preset == "meanings")
    eff_dos = include_dossiers if include_dossiers is not None else (eff_preset == "meanings")
    eff_ev = include_events if include_events is not None else (eff_preset == "meanings")
    eff_hide_sem = hide_semantic if hide_semantic is not None else False

    data = db.get_graph_data(
        topic=topic or None,
        include_subfolders=include_subfolders,
        relation_type=relation_type or None,
        limit_nodes=limit_nodes,
        include_entities=bool(eff_ent),
        include_topics=bool(eff_top),
        hide_semantic=bool(eff_hide_sem),
        include_proposed=include_proposed,
        status_filter=status_filter or None,
    )

    nodes: list[dict[str, Any]] = list(data.get("nodes") or [])
    edges: list[dict[str, Any]] = list(data.get("edges") or [])
    edge_breakdown: dict[str, int] = dict(data.get("edge_breakdown") or {})
    existing_node_ids = {str(n.get("id") or "") for n in nodes}
    doc_ids = {str(n["id"]) for n in nodes if n.get("node_type", "document") == "document"}
    doc_name_by_id = {str(n["id"]): str(n.get("filename") or "") for n in nodes if n.get("node_type", "document") == "document"}

    # Ensure every document node has a concise display_title
    for n in nodes:
        if n.get("node_type", "document") == "document":
            if not str(n.get("display_title") or "").strip():
                n["display_title"] = generate_display_title(
                    filename=str(n.get("filename") or ""),
                    original_filename=str(n.get("original_filename") or ""),
                    doc_type=str(n.get("doc_type") or ""),
                    topic=str(n.get("topic") or ""),
                    summary=str(n.get("summary") or ""),
                )
        elif n.get("node_type") == "entity":
            n.setdefault("entity_key", str(n.get("filename") or n.get("label") or ""))
            n.setdefault("can_compile_dossier", True)

    extra_entities = 0
    extra_dossiers = 0
    extra_events = 0

    with db._connect() as conn:
        # 1. Enrich entity hubs from raw `entities` table (organizations, people, clinics, projects)
        if eff_ent and doc_ids:
            id_list = list(doc_ids)
            buckets: dict[tuple[str, str], dict[str, Any]] = {}
            t_ph = ",".join("?" for _ in _ENTITY_HUB_TYPES)
            for idx in range(0, len(id_list), 400):
                batch = id_list[idx : idx + 400]
                ph = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT doc_id, entity_type, value, normalized_value
                    FROM entities
                    WHERE doc_id IN ({ph}) AND LOWER(entity_type) IN ({t_ph})
                    """,
                    [*batch, *_ENTITY_HUB_TYPES],
                ).fetchall()
                for r in rows:
                    etype = str(r["entity_type"] or "").strip().lower()
                    norm = str(r["normalized_value"] or r["value"] or "").strip().casefold()
                    val = str(r["value"] or "").strip()
                    if not norm or len(norm) < 3:
                        continue
                    ent_id = f"ent:{etype}:{norm}"
                    if ent_id in existing_node_ids:
                        continue
                    b = buckets.setdefault((etype, norm), {"id": ent_id, "type": etype, "value": val, "docs": []})
                    did = str(r["doc_id"])
                    if did not in b["docs"]:
                        b["docs"].append(did)

            for b in sorted(buckets.values(), key=lambda x: (-len(x["docs"]), x["value"]))[:25]:
                nodes.append(
                    {
                        "id": b["id"],
                        "node_type": "entity",
                        "label": f"{b['value']}",
                        "display_title": f"{b['value']}",
                        "filename": b["value"],
                        "entity_key": b["value"],
                        "can_compile_dossier": True,
                        "original_filename": "",
                        "doc_date": "",
                        "doc_type": b["type"],
                        "updated_at": "",
                        "topic": b["type"].capitalize(),
                        "summary": f"{b['type'].capitalize()} mentioned in {len(b['docs'])} document(s).",
                        "page_count": 0,
                        "quality_tier": b["type"],
                        "analysis_status": "verified_agent",
                        "is_active": True,
                        "superseded_by": "",
                        "degree": len(b["docs"]),
                        "memory_count": 0,
                        "event_count": 0,
                        "entity_count": len(b["docs"]),
                        "tag_count": 0,
                        "table_count": 0,
                        "todo_count": 0,
                    }
                )
                existing_node_ids.add(b["id"])
                extra_entities += 1
                for did in b["docs"]:
                    edges.append(
                        {
                            "relation_id": 0,
                            "source": did,
                            "target": b["id"],
                            "source_filename": doc_name_by_id.get(did, did),
                            "target_filename": b["value"],
                            "relation_type": "entity_hub",
                            "relation_label": b["type"],
                            "category": "entity_hub",
                            "shared_value": b["value"],
                            "directed": False,
                            "confidence": 0.9,
                            "status": "auto",
                            "source_kind": "entity_hub",
                            "verified_by": "",
                            "evidence_note": "",
                        }
                    )
                    edge_breakdown["entity_hub"] = edge_breakdown.get("entity_hub", 0) + 1

        # 2. Add compiled dossier nodes in `meanings` preset
        if eff_dos and doc_ids:
            d_rows = conn.execute(
                """
                SELECT id, title, entity_key, topic, content, source_doc_ids_json, updated_at
                FROM notebooks
                WHERE kind = 'dossier'
                ORDER BY updated_at DESC
                LIMIT 20
                """
            ).fetchall()
            for r in d_rows:
                try:
                    src_ids = [str(x) for x in json.loads(str(r["source_doc_ids_json"] or "[]")) if str(x) in doc_ids]
                except Exception:
                    src_ids = []
                if not src_ids:
                    continue
                dos_id = f"dossier:{r['id']}"
                title = str(r["title"] or r["entity_key"] or "Dossier")
                nodes.append(
                    {
                        "id": dos_id,
                        "node_type": "dossier",
                        "label": title,
                        "display_title": title,
                        "filename": title,
                        "entity_key": str(r["entity_key"] or ""),
                        "original_filename": "",
                        "doc_date": "",
                        "doc_type": "dossier",
                        "updated_at": str(r["updated_at"] or ""),
                        "topic": str(r["topic"] or "Dossier"),
                        "summary": str(r["content"] or "")[:240],
                        "page_count": 0,
                        "quality_tier": "dossier",
                        "analysis_status": "verified_agent",
                        "is_active": True,
                        "superseded_by": "",
                        "degree": len(src_ids),
                        "memory_count": 0,
                        "event_count": 0,
                        "entity_count": 0,
                        "tag_count": 0,
                        "table_count": 0,
                        "todo_count": 0,
                    }
                )
                extra_dossiers += 1
                for did in src_ids:
                    edges.append(
                        {
                            "relation_id": 0,
                            "source": dos_id,
                            "target": did,
                            "source_filename": title,
                            "target_filename": doc_name_by_id.get(did, did),
                            "relation_type": "dossier_source",
                            "relation_label": "dossier",
                            "category": "dossier",
                            "shared_value": title,
                            "directed": True,
                            "confidence": 1.0,
                            "status": "verified",
                            "source_kind": "dossier",
                            "verified_by": "",
                            "evidence_note": "",
                        }
                    )
                    edge_breakdown["dossier_source"] = edge_breakdown.get("dossier_source", 0) + 1

        # 3. Add linked event / deadline nodes in `meanings` preset
        if eff_ev and doc_ids:
            ev_rows = conn.execute(
                """
                SELECT id, title, event_date, event_time, category, doc_id, status
                FROM events
                WHERE TRIM(COALESCE(doc_id, '')) != '' AND status != 'cancelled'
                ORDER BY event_date DESC
                LIMIT 25
                """
            ).fetchall()
            for r in ev_rows:
                did = str(r["doc_id"] or "")
                if did not in doc_ids:
                    continue
                ev_id = f"event:{r['id']}"
                title = str(r["title"] or "Event")
                edate = str(r["event_date"] or "")
                disp = f"{edate} · {title}" if edate else title
                nodes.append(
                    {
                        "id": ev_id,
                        "node_type": "event",
                        "label": disp,
                        "display_title": disp,
                        "filename": title,
                        "original_filename": "",
                        "doc_date": edate,
                        "doc_type": "event",
                        "updated_at": edate,
                        "topic": str(r["category"] or "Event"),
                        "summary": f"{edate} {r['event_time'] or ''} · {r['status'] or 'planned'}".strip(),
                        "page_count": 0,
                        "quality_tier": "event",
                        "analysis_status": "verified_agent",
                        "is_active": True,
                        "superseded_by": "",
                        "degree": 1,
                        "memory_count": 0,
                        "event_count": 1,
                        "entity_count": 0,
                        "tag_count": 0,
                        "table_count": 0,
                        "todo_count": 0,
                    }
                )
                extra_events += 1
                edges.append(
                    {
                        "relation_id": 0,
                        "source": ev_id,
                        "target": did,
                        "source_filename": title,
                        "target_filename": doc_name_by_id.get(did, did),
                        "relation_type": "event_link",
                        "relation_label": edate or "event",
                        "category": "event",
                        "shared_value": edate,
                        "directed": True,
                        "confidence": 1.0,
                        "status": "auto",
                        "source_kind": "event",
                        "verified_by": "",
                        "evidence_note": "",
                    }
                )
                edge_breakdown["event_link"] = edge_breakdown.get("event_link", 0) + 1

    data["preset"] = eff_preset
    data["nodes"] = nodes
    data["edges"] = edges
    data["edge_breakdown"] = edge_breakdown
    data["node_count"] = len(nodes)
    data["edge_count"] = len(edges)
    data["entity_node_count"] = int(data.get("entity_node_count") or 0) + extra_entities
    data["dossier_node_count"] = extra_dossiers
    data["event_node_count"] = extra_events
    return data
