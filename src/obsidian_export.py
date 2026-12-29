"""Obsidian Knowledge Graph exporter using batch SQL queries and encrypted bundle by default."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
from pathlib import Path
from typing import Any

from . import crypto_vault
from .config import HarnessConfig, normalize_folder_path
from .crypto_vault import VaultKeyError, encrypt_bytes
from .db import HarnessDB
from .logging_utils import log_event

_ENTITY_LINK_TYPES = {
    "organization",
    "person",
    "project",
    "project_code",
    "iban",
    "case_number",
    "inn",
    "counterparty",
    "doc_number",
    "tax_id_eu",
    "cadastral_number",
}


def _safe_note_name(raw: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\[\]#^]+', "_", str(raw or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._")
    return cleaned or "note"


def _doc_note_stem(filename: str, doc_id: str) -> str:
    stem = Path(filename or doc_id).stem
    return f"{_safe_note_name(stem)}_{doc_id[:8]}"


def _topic_slug_path(topic: str) -> str:
    _, parts, _ = normalize_folder_path(topic or "Без_темы")
    return "/".join(_safe_note_name(p) for p in parts)


def _yaml_str(val: Any) -> str:
    return json.dumps(str(val if val is not None else ""), ensure_ascii=False)


def _encrypt_obsidian_bundle(raw_bytes: bytes, passphrase: str) -> bytes:
    if "fast_kdf" in inspect.signature(encrypt_bytes).parameters:
        return encrypt_bytes(raw_bytes, passphrase, kind="obsidian_bundle", fast_kdf=True)
    return encrypt_bytes(raw_bytes, passphrase, kind="obsidian_bundle")


def _atomic_write_bundle(bundle_file: Path, data: bytes) -> None:
    atomic_fn = getattr(crypto_vault, "_atomic_write_bytes", None)
    if callable(atomic_fn):
        atomic_fn(bundle_file, data)
        return
    bundle_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_b = bundle_file.with_suffix(bundle_file.suffix + f".{os.getpid()}.part")
    tmp_b.write_bytes(data)
    if os.name != "nt":
        try:
            os.chmod(tmp_b, 0o600)
        except OSError:
            pass
    tmp_b.replace(bundle_file)


def export_obsidian_vault(
    cfg: HarnessConfig,
    db: HarnessDB,
    *,
    allow_local_only: bool | None = None,  # Deprecated no-op
    export_plain: bool = False,
    max_docs: int | None = None,
) -> dict[str, Any]:
    """Generate clean Markdown Obsidian vault (encrypted vault_bundle.enc by default; plain .md on export_plain=True)."""
    _ = allow_local_only
    vault_dir = cfg.obsidian_export_dir
    vault_dir.mkdir(parents=True, exist_ok=True)

    bulk = db.get_bulk_export_data(limit=max_docs)
    docs: list[dict[str, Any]] = bulk["documents"]
    tags_by_doc: dict[str, list[dict[str, Any]]] = bulk["tags_by_doc"]
    rels_by_doc: dict[str, list[dict[str, Any]]] = bulk["rels_by_doc"]
    memories: list[dict[str, Any]] = bulk["memories"]
    notebooks: list[dict[str, Any]] = bulk["notebooks"]
    todos: list[dict[str, Any]] = bulk["todos"]

    pages_by_doc = db.get_bulk_pages_text([d["doc_id"] for d in docs])

    stems: dict[str, str] = {d["doc_id"]: _doc_note_stem(d["filename"], d["doc_id"]) for d in docs}
    by_topic: dict[str, list[dict[str, Any]]] = {}
    for d in docs:
        by_topic.setdefault(str(d.get("topic") or cfg.default_topic), []).append(d)

    passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
    if cfg.encrypt_vault and not export_plain and not passphrase:
        raise VaultKeyError(
            "Vault is locked: master key is required to export encrypted Obsidian bundle."
        )
    files_map: dict[str, str] = {}
    links_written = 0
    entity_hubs: dict[tuple[str, str], dict[str, Any]] = {}

    for d in docs:
        did = d["doc_id"]
        topic = str(d.get("topic") or cfg.default_topic)
        topic_rel = _topic_slug_path(topic)
        note_stem = stems[did]

        tags = tags_by_doc.get(did, [])
        rels = rels_by_doc.get(did, [])
        body_md = pages_by_doc.get(did, "")

        tag_lines: list[str] = []
        seen_tags: set[tuple[str, str]] = set()
        for t in tags:
            ttype = str(t["tag_type"])
            tval = str(t["value"])
            key = (ttype, tval)
            if key in seen_tags:
                continue
            seen_tags.add(key)
            if ttype in _ENTITY_LINK_TYPES and tval.strip():
                ent_hash = hashlib.sha256(f"{ttype}\x00{tval}".encode("utf-8")).hexdigest()[:6]
                ent_slug = f"{_safe_note_name(f'{ttype}_{tval}')[:82]}_{ent_hash}"
                hub = entity_hubs.setdefault(key, {"slug": ent_slug, "label": t.get("label") or ttype, "docs": []})
                hub["docs"].append((did, d["filename"]))
                tag_lines.append(f"- **{t.get('label') or ttype}**: [[Entities/{ent_slug}|{tval}]] (`{t.get('status', 'auto')}`)")
                links_written += 1
            else:
                tag_lines.append(f"- **{t.get('label') or ttype}**: `{tval}` ({t.get('status', 'auto')})")

        verified_rels: list[str] = []
        proposed_rels: list[str] = []
        for r in rels:
            tid = r["target_doc_id"]
            if tid not in stems:
                continue
            line = f"- [[Documents/{stems[tid]}|{r['target_filename']}]] — `{r['relation_type']}` (`{r['shared_value']}`)"
            if r.get("status") == "proposed":
                proposed_rels.append(line)
            else:
                verified_rels.append(line)
            links_written += 1

        a_status = str(d.get("analysis_status") or "raw")
        content = [
            "---",
            f"doc_id: {_yaml_str(did)}",
            f"filename: {_yaml_str(d['filename'])}",
            f"topic: {_yaml_str(topic)}",
            f"analysis_status: {_yaml_str(a_status)}",
            f"quality_tier: {_yaml_str(d.get('quality_tier', ''))}",
            f"is_active: {str(bool(d.get('is_active', 1))).lower()}",
            "tags: [document]",
            "---",
            f"# {d['filename']}",
            "",
            f"**Раздел:** [[Topics/{topic_rel}/_index|{topic}]] | **Статус AI:** `{a_status}` (`{d.get('quality_tier', '')}`)",
            "",
            f"## Краткое содержание\n{d.get('summary') or 'Ожидает анализа.'}",
            "",
        ]
        if tag_lines:
            content.extend(["## Теги и реквизиты", *tag_lines, ""])
        if verified_rels:
            content.extend(["## Связанные документы (подтверждённые / авто)", *verified_rels, ""])
        if proposed_rels:
            content.extend(["## Предложенные связи (черновик)", *proposed_rels, ""])
        if body_md:
            content.extend(["## Разобранный текст (Markdown)", "", body_md[:60000]])

        files_map[f"Documents/{note_stem}.md"] = "\n".join(content)
        links_written += 1

    # Hierarchical Topics/<Folder>/<Subfolder>/_index.md
    topic_lines: list[str] = []
    for topic, t_docs in sorted(by_topic.items()):
        topic_rel = _topic_slug_path(topic)
        doc_links = [f"- [[Documents/{stems[d['doc_id']]}|{d['filename']}]] — {d.get('summary') or ''}".strip() for d in t_docs]
        hub_text = "\n".join(
            [
                "---",
                "type: topic-hub",
                f"topic: {_yaml_str(topic)}",
                "tags: [topic]",
                "---",
                f"# Раздел: {topic}",
                "",
                f"Назад к [[00_Index_Knowledge_Graph|общему графу]] | Документов: **{len(t_docs)}**",
                "",
                *doc_links,
            ]
        )
        files_map[f"Topics/{topic_rel}/_index.md"] = hub_text
        topic_lines.append(f"- [[Topics/{topic_rel}/_index|{topic}]] — **{len(t_docs)}** док.")

    entities_exported = 0
    for (ttype, tval), hub in sorted(entity_hubs.items()):
        ent_slug = hub["slug"]
        doc_refs = [f"- [[Documents/{stems[did]}|{fn}]]" for did, fn in hub["docs"] if did in stems]
        files_map[f"Entities/{ent_slug}.md"] = "\n".join(
            [
                "---",
                "type: entity-hub",
                f"entity_type: {_yaml_str(ttype)}",
                "tags: [entity]",
                "---",
                f"# {hub['label']}: {tval}",
                "",
                f"Назад к [[00_Index_Knowledge_Graph|общему графу]] | Упоминаний в документах: **{len(doc_refs)}**",
                "",
                *doc_refs,
            ]
        )
        entities_exported += 1

    mem_by_topic: dict[str, list[dict[str, Any]]] = {}
    for m in memories:
        mem_by_topic.setdefault(str(m.get("topic") or cfg.default_topic), []).append(m)
    memory_lines: list[str] = []
    memories_exported = 0
    for m_topic, m_items in sorted(mem_by_topic.items()):
        m_slug = _safe_note_name(m_topic)
        t_rel = _topic_slug_path(m_topic)
        entries: list[str] = []
        for m in m_items:
            did = str(m.get("doc_id") or "")
            doc_link = f" → [[Documents/{stems[did]}|Документ]]" if did and did in stems else ""
            entries.append(f"- **[{m.get('created_at', '')[:10]} | {m.get('author_agent', '')}]** {m.get('fact', '')}{doc_link}")
            memories_exported += 1
            if doc_link:
                links_written += 1
        files_map[f"Memory/{m_slug}.md"] = "\n".join(
            [
                "---",
                "type: memory-notes",
                "tags: [memory]",
                "---",
                f"# Память и факты: {m_topic}",
                "",
                f"Раздел: [[Topics/{t_rel}/_index|{m_topic}]] | Записей: **{len(m_items)}**",
                "",
                *entries,
            ]
        )
        memory_lines.append(f"- [[Memory/{m_slug}|{m_topic}]] — **{len(m_items)}** фактов")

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
        files_map[f"Notebooks/{nb_slug}.md"] = "\n".join(
            [
                "---",
                "type: notebook",
                f"title: {_yaml_str(nb['title'])}",
                f"topic: {_yaml_str(nb.get('topic', 'Заметки'))}",
                "tags: [notebook]",
                "---",
                f"# {nb['title']}",
                doc_link,
                str(nb.get("content") or "").strip(),
                *(["", "## Задачи блокнота", *todo_lines] if todo_lines else []),
            ]
        )
        notebook_lines.append(f"- [[Notebooks/{nb_slug}|{nb['title']}]] ({nb.get('topic', 'Заметки')})")
        if doc_link:
            links_written += 1

    todo_md_lines = ["---", "type: checklists", "tags: [todos]", "---", "# Чек-листы и задачи (DocVault)", ""]
    if todos:
        for t in todos:
            mark = "x" if t["done"] else " "
            did = str(t.get("doc_id") or "")
            dlink = f" — [[Documents/{stems[did]}|{t.get('doc_filename') or did}]]" if did and did in stems else ""
            due = f" (срок: {t['due_date']})" if t.get("due_date") else ""
            todo_md_lines.append(f"- [{mark}] **{t['title']}**{due} · `{t.get('topic', 'Задачи')}`{dlink}")
    else:
        todo_md_lines.append("- Задач пока нет.")
    files_map["01_Checklists_Todos.md"] = "\n".join(todo_md_lines)

    files_map["00_Index_Knowledge_Graph.md"] = "\n".join(
        [
            "---",
            "type: dashboard",
            "tags: [dashboard, knowledge-graph]",
            "---",
            "# Чистый граф документов (DocVault)",
            "",
            f"- Документов в графе: **{len(docs)}**",
            f"- Тематических разделов: **{len(by_topic)}**",
            f"- Хабов сущностей (Entities): **{entities_exported}**",
            f"- Фактов памяти (Memory): **{memories_exported}**",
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
            "## Память и решения",
            *(memory_lines or ["- Пока нет сохранённых фактов памяти."]),
            "",
            "> [!TIP] Нажмите Ctrl+G / Cmd+G в Obsidian, чтобы открыть визуальный граф связей.",
        ]
    )

    bundle_file = vault_dir / "vault_bundle.enc"
    encrypted = False
    if cfg.encrypt_vault and not export_plain:
        if not passphrase:
            raise VaultKeyError(
                "Vault is locked: master key is required to export encrypted Obsidian bundle."
            )
        # Remove any stray plaintext .md files in obsidian_vault/ so no unencrypted index leaks
        for old_md in list(vault_dir.rglob("*.md")):
            old_md.unlink(missing_ok=True)
        for sub in ("Topics", "Documents", "Entities", "Memory", "Notebooks"):
            sub_d = vault_dir / sub
            if sub_d.is_dir():
                for d_empty in sorted(sub_d.rglob("*"), reverse=True):
                    if d_empty.is_dir() and not any(d_empty.iterdir()):
                        d_empty.rmdir()
                if not any(sub_d.iterdir()):
                    sub_d.rmdir()
        enc_blob = _encrypt_obsidian_bundle(
            json.dumps(files_map, ensure_ascii=False).encode("utf-8"),
            passphrase,
        )
        _atomic_write_bundle(bundle_file, enc_blob)
        encrypted = True
    else:
        vault_res = vault_dir.resolve()
        desired: set[Path] = set()
        for rel_p, body in files_map.items():
            dst = (vault_res / rel_p).resolve()
            if not dst.is_relative_to(vault_res):
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(body, encoding="utf-8")
            desired.add(dst)
        for existing_md in list(vault_dir.rglob("*.md")):
            if existing_md.resolve() not in desired:
                existing_md.unlink(missing_ok=True)
        if not cfg.encrypt_vault:
            bundle_file.unlink(missing_ok=True)

    db.log_history(
        event_type="obsidian_exported",
        actor="system",
        details={
            "vault_dir": str(vault_dir),
            "documents_exported": len(docs),
            "topics_exported": len(by_topic),
            "entities_exported": entities_exported,
            "memories_exported": memories_exported,
            "links_written": links_written,
            "encrypted": encrypted,
            "export_plain": export_plain,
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
            "encrypted": encrypted,
            "export_plain": export_plain,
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
        "export_plain": bool(export_plain),
    }
