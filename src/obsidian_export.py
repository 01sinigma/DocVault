"""Clean Obsidian Knowledge Graph exporter built strictly from real documents, tags, and relations."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .config import HarnessConfig, resolve_path
from .crypto_vault import encrypt_bytes, read_protected_text
from .db import HarnessDB
from .logging_utils import log_event


def _safe_note_name(raw: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\[\]#^]+', "_", str(raw or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._")
    return cleaned or "note"


def _doc_note_stem(filename: str, doc_id: str) -> str:
    stem = Path(filename or doc_id).stem
    return f"{_safe_note_name(stem)}_{doc_id[:8]}"


def export_obsidian_vault(
    cfg: HarnessConfig,
    db: HarnessDB,
    *,
    allow_local_only: bool | None = None,
) -> dict[str, Any]:
    """Generate a clean Markdown vault with [[wikilinks]] for Obsidian Ctrl+G graph view."""
    if allow_local_only is None:
        allow_local_only = bool(getattr(cfg, "export_local_only_to_obsidian", False))
    vault_dir = cfg.obsidian_export_dir
    topics_dir = vault_dir / "Topics"
    docs_dir = vault_dir / "Documents"
    entities_dir = vault_dir / "Entities"
    memory_dir = vault_dir / "Memory"
    notebooks_dir = vault_dir / "Notebooks"
    for d_sub in (topics_dir, docs_dir, entities_dir, memory_dir, notebooks_dir):
        d_sub.mkdir(parents=True, exist_ok=True)
        for old_md in d_sub.glob("*.md"):
            old_md.unlink(missing_ok=True)

    docs = db.list_documents(limit=5000, allow_local_only=allow_local_only)
    stems: dict[str, str] = {d["doc_id"]: _doc_note_stem(d["filename"], d["doc_id"]) for d in docs}
    by_topic: dict[str, list[dict[str, Any]]] = {}
    for d in docs:
        by_topic.setdefault(str(d.get("topic") or cfg.default_topic), []).append(d)

    links_written = 0
    entity_hubs: dict[tuple[str, str], dict[str, Any]] = {}
    entity_link_types = {"organization", "person", "project", "iban", "case_number", "inn", "counterparty"}
    for d in docs:
        did = d["doc_id"]
        topic = str(d.get("topic") or cfg.default_topic)
        topic_slug = _safe_note_name(topic)
        note_stem = stems[did]

        passport = db.get_document_passport(did, allow_local_only=allow_local_only) or {}
        rels = db.get_related_documents(did, allow_local_only=allow_local_only)
        tags = db.list_tags(doc_id=did, limit=100, allow_local_only=allow_local_only)

        md_rel = str(passport.get("md_path") or "")
        abs_md = resolve_path(md_rel, cfg.root_dir) if md_rel else (cfg.parsed_dir / f"{did}.md")
        passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
        try:
            body_md = read_protected_text(abs_md, encrypt=cfg.encrypt_vault, passphrase=passphrase)
        except FileNotFoundError:
            body_md = ""

        tag_lines: list[str] = []
        seen_tags: set[tuple[str, str]] = set()
        for t in tags:
            ttype = str(t["tag_type"])
            tval = str(t["value"])
            key = (ttype, tval)
            if key not in seen_tags and t.get("status") != "rejected":
                seen_tags.add(key)
                if ttype in entity_link_types and tval.strip():
                    ent_slug = _safe_note_name(f"{ttype}_{tval}")[:90]
                    hub = entity_hubs.setdefault(key, {"slug": ent_slug, "label": t.get("label") or ttype, "docs": []})
                    hub["docs"].append((did, d["filename"]))
                    tag_lines.append(f"- **{t.get('label') or ttype}**: [[Entities/{ent_slug}|{tval}]] (`{t.get('status', 'auto')}`)")
                    links_written += 1
                else:
                    tag_lines.append(f"- **{t.get('label') or t.get('tag_label') or ttype}**: `{tval}` ({t.get('status', 'auto')})")

        rel_lines: list[str] = []
        for r in rels:
            tid = r["doc_id"]
            if tid in stems:
                rel_lines.append(
                    f"- [[Documents/{stems[tid]}|{r['filename']}]] — `{r['relation_type']}` (`{r['shared_value']}`)"
                )
                links_written += 1

        safe_fn = str(d["filename"]).replace('"', "")
        content = [
            "---",
            f"doc_id: {did}",
            f'filename: "{safe_fn}"',
            f"topic: \"{topic}\"",
            f"quality_tier: \"{d.get('quality_tier', '')}\"",
            f"is_active: {str(bool(d.get('is_active', 1))).lower()}",
            f"privacy_level: \"{d.get('privacy_level', 'standard')}\"",
            "tags: [document]",
            "---",
            f"# {d['filename']}",
            "",
            f"**Раздел:** [[Topics/{topic_slug}|{topic}]] | **Качество:** `{d.get('quality_tier', '')}`",
            "",
            f"## Краткое содержание\n{d.get('summary') or 'Ожидает анализа.'}",
            "",
        ]
        if tag_lines:
            content.extend(["## Теги и реквизиты", *tag_lines, ""])
        if rel_lines:
            content.extend(["## Связанные документы", *rel_lines, ""])
        if body_md:
            content.extend(["## Разобранный текст (Markdown)", "", body_md[:60000]])

        (docs_dir / f"{note_stem}.md").write_text("\n".join(content), encoding="utf-8")
        links_written += 1

    topic_lines: list[str] = []
    for topic, t_docs in sorted(by_topic.items()):
        topic_slug = _safe_note_name(topic)
        doc_links = [
            f"- [[Documents/{stems[d['doc_id']]}|{d['filename']}]] — {d.get('summary') or ''}".strip()
            for d in t_docs
        ]
        hub_text = "\n".join(
            [
                "---",
                "type: topic-hub",
                "tags: [topic]",
                "---",
                f"# Раздел: {topic}",
                "",
                f"Назад к [[00_Index_Knowledge_Graph|общему графу]] | Документов: **{len(t_docs)}**",
                "",
                *doc_links,
            ]
        )
        (topics_dir / f"{topic_slug}.md").write_text(hub_text, encoding="utf-8")
        topic_lines.append(f"- [[Topics/{topic_slug}|{topic}]] — **{len(t_docs)}** док.")

    # Export entity hubs (Entities/)
    entities_exported = 0
    for (ttype, tval), hub in sorted(entity_hubs.items()):
        ent_slug = hub["slug"]
        doc_refs = [f"- [[Documents/{stems[did]}|{fn}]]" for did, fn in hub["docs"] if did in stems]
        ent_text = "\n".join(
            [
                "---",
                "type: entity-hub",
                f"entity_type: {ttype}",
                "tags: [entity]",
                "---",
                f"# {hub['label']}: {tval}",
                "",
                f"Назад к [[00_Index_Knowledge_Graph|общему графу]] | Упоминаний в документах: **{len(doc_refs)}**",
                "",
                *doc_refs,
            ]
        )
        (entities_dir / f"{ent_slug}.md").write_text(ent_text, encoding="utf-8")
        entities_exported += 1

    # Export shared dialog/research memory notes (Memory/)
    memories = db.memory_search("", limit=500, allow_local_only=allow_local_only)
    mem_by_topic: dict[str, list[dict[str, Any]]] = {}
    for m in memories:
        mem_by_topic.setdefault(str(m.get("topic") or cfg.default_topic), []).append(m)
    memory_lines: list[str] = []
    memories_exported = 0
    for m_topic, m_items in sorted(mem_by_topic.items()):
        m_slug = _safe_note_name(m_topic)
        entries: list[str] = []
        for m in m_items:
            did = str(m.get("doc_id") or "")
            doc_link = f" → [[Documents/{stems[did]}|Документ]]" if did and did in stems else ""
            entries.append(f"- **[{m.get('created_at', '')[:10]} | {m.get('author_agent', '')}]** {m.get('fact', '')}{doc_link}")
            memories_exported += 1
            if doc_link:
                links_written += 1
        mem_text = "\n".join(
            [
                "---",
                "type: memory-notes",
                "tags: [memory]",
                "---",
                f"# Память и факты: {m_topic}",
                "",
                f"Раздел: [[Topics/{m_slug}|{m_topic}]] | Записей: **{len(m_items)}**",
                "",
                *entries,
            ]
        )
        (memory_dir / f"{m_slug}.md").write_text(mem_text, encoding="utf-8")
        memory_lines.append(f"- [[Memory/{m_slug}|{m_topic}]] — **{len(m_items)}** фактов")

    # Export notebooks (Notebooks/) and checklists (01_Checklists_Todos.md)
    notebooks = db.list_notebooks(limit=500, allow_local_only=allow_local_only)
    todos = db.list_todos(limit=1000, allow_local_only=allow_local_only)
    todos_by_nb: dict[int, list[dict[str, Any]]] = {}
    for t in todos:
        nb_id = int(t.get("notebook_id") or 0)
        if nb_id:
            todos_by_nb.setdefault(nb_id, []).append(t)

    notebook_lines: list[str] = []
    for nb in notebooks:
        nb_slug = _safe_note_name(f"{nb['id']}_{nb['title']}")[:80]
        did = str(nb.get("doc_id") or "")
        doc_link = f"\n**Документ:** [[Documents/{stems[did]}|{nb.get('doc_filename') or did}]]\n" if did and did in stems else ""
        nb_todos = todos_by_nb.get(int(nb["id"]), [])
        todo_lines = [
            f"- [{'x' if t['done'] else ' '}] {t['title']}" + (f" (до {t['due_date']})" if t.get("due_date") else "")
            for t in nb_todos
        ]
        nb_text = "\n".join(
            [
                "---",
                "type: notebook",
                f"topic: \"{nb.get('topic', 'Заметки')}\"",
                f"privacy_level: \"{nb.get('privacy_level', 'standard')}\"",
                "tags: [notebook]",
                "---",
                f"# {nb['title']}",
                doc_link,
                str(nb.get("content") or "").strip(),
                *(["", "## Задачи блокнота", *todo_lines] if todo_lines else []),
            ]
        )
        (notebooks_dir / f"{nb_slug}.md").write_text(nb_text, encoding="utf-8")
        notebook_lines.append(f"- [[Notebooks/{nb_slug}|{nb['title']}]] ({nb.get('topic', 'Заметки')})")
        if doc_link:
            links_written += 1

    todo_md_lines = [
        "---",
        "type: checklists",
        "tags: [todos]",
        "---",
        "# Чек-листы и задачи (DocVault)",
        "",
    ]
    if todos:
        for t in todos:
            mark = "x" if t["done"] else " "
            did = str(t.get("doc_id") or "")
            dlink = f" — [[Documents/{stems[did]}|{t.get('doc_filename') or did}]]" if did and did in stems else ""
            due = f" (срок: {t['due_date']})" if t.get("due_date") else ""
            todo_md_lines.append(f"- [{mark}] **{t['title']}**{due} · `{t.get('topic', 'Задачи')}`{dlink}")
    else:
        todo_md_lines.append("- Задач пока нет.")
    (vault_dir / "01_Checklists_Todos.md").write_text("\n".join(todo_md_lines), encoding="utf-8")

    index_text = "\n".join(
        [
            "---",
            "type: dashboard",
            "tags: [dashboard, knowledge-graph]",
            "---",
            "# Чистый граф документов (Portable Document Harness)",
            "",
            f"- Документов в графе: **{len(docs)}**",
            f"- Тематических разделов: **{len(by_topic)}**",
            f"- Хабов сущностей (Entities): **{entities_exported}**",
            f"- Фактов памяти из диалогов (Memory): **{memories_exported}**",
            f"- Блокнотов: **{len(notebooks)}** | Задач: **{len(todos)}**",
            f"- Связей в графе: **{links_written}**",
            "",
            "## Разделы",
            *(topic_lines or ["- Пока нет документов в архиве."]),
            "",
            "## Блокноты и чек-листы",
            "- [[01_Checklists_Todos|Все задачи и чек-листы]]",
            *(notebook_lines or ["- Блокнотов пока нет."]),
            "",
            "## Память и решения из диалогов",
            *(memory_lines or ["- Пока нет сохранённых фактов памяти."]),
            "",
            "> [!TIP] Нажмите Ctrl+G / Cmd+G в Obsidian, чтобы открыть визуальный граф связей.",
        ]
    )
    (vault_dir / "00_Index_Knowledge_Graph.md").write_text(index_text, encoding="utf-8")

    encrypted = False
    bundle_file = vault_dir / "vault_bundle.enc"
    if cfg.encrypt_vault:
        passphrase = cfg.resolve_master_key()
        bundle: dict[str, str] = {}
        for md in sorted(vault_dir.rglob("*.md")):
            rel = str(md.relative_to(vault_dir))
            bundle[rel] = md.read_text(encoding="utf-8", errors="replace")
            md.unlink(missing_ok=True)
        bundle_file.write_bytes(encrypt_bytes(json.dumps(bundle, ensure_ascii=False).encode("utf-8"), passphrase))
        encrypted = True
    else:
        bundle_file.unlink(missing_ok=True)

    db.log_history(
        event_type="obsidian_exported",
        doc_id="",
        actor="system",
        details={
            "vault_dir": str(vault_dir),
            "documents_exported": len(docs),
            "topics_exported": len(by_topic),
            "entities_exported": entities_exported,
            "memories_exported": memories_exported,
            "links_written": links_written,
        },
    )
    log_event(
        cfg.logs_dir,
        "obsidian",
        "obsidian_export_completed",
        {
            "vault_dir": str(vault_dir),
            "documents_exported": len(docs),
            "topics_exported": len(by_topic),
            "entities_exported": entities_exported,
            "memories_exported": memories_exported,
            "links_written": links_written,
        },
    )
    return {
        "ok": True,
        "vault_dir": str(vault_dir),
        "documents_exported": len(docs),
        "topics_exported": len(by_topic),
        "entities_exported": entities_exported,
        "memories_exported": memories_exported,
        "links_written": links_written,
        "encrypted": encrypted,
    }
