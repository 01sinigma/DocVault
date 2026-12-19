---
name: docvault-mcp
description: Operate DocVault via MCP across macOS, Windows, and Linux: inspect archive status, triage review queues in batches, transcribe complex chart/scan pages with VLM OCR, audit knowledge graph edges and tags, compare revisions, search with evidence citations, and manage memory/todos/events.
---

# DocVault MCP Agent Skill

Use this skill whenever interacting with the local **DocVault** archive (`portable-doc-harness`, 36 MCP tools, 3 resources, 3 prompts). Canonical protocol: [AGENTS.md](../../../AGENTS.md).

## 1. Environment & Cross-Platform Topology
- Call `get_harness_status()` first to learn `os`, `machine`, `root_dir`, `archive_dir`, `originals_dir`, `inbox_dirs`, `topic_categories`, `topic_display_names`, `ui_language`, `ui_url`, `auto_open_ui`, `desktop_shortcut`, and live `stats` (or inspect resource `docvault://status`).
- Do NOT try to read encrypted `.enc` files directly on disk (`data/db/`, `data/parsed/`, `data/obsidian_vault/`, `data/backups/`) — always access them through the 36 MCP tools.
- Open user files live in `data/archive/` and `data/originals/` for native double-click opening.

## 2. Standard Operating Procedure
1. **First-Message Auto-Open UI & Session Startup:**
   - Calling `get_harness_status()` on the user's first document message automatically starts the local Web UI server if stopped and opens the browser UI once per session (respecting `[ui].auto_open_ui_cooldown_sec`).
   - Run `scan_inboxes_now()` and `get_daily_brief(detail="compact")` (returns up to `[:8]` preview entries per section). Inspect `list_quarantine()` if any dropped file failed parsing. Use `open_web_ui(doc_id=..., page_num=...)` whenever the user asks to open the archive or view a cited page visually.
2. **Batch Document Analysis (`detail="compact"`):**
   - Pull unreviewed or recheck-flagged documents via `get_review_queue(limit=20, detail="compact")` (or `triage_inbox` prompt).
   - Fetch passports in bulk via `batch_get_passports(doc_ids=[...], detail="compact")` (includes `needs_vlm_pages`, `table_count`, `status`, `parent_doc_id`).
   - Read paginated text via `get_document_markdown(doc_id, start_page=1, end_page=5, max_chars=8000)` and extracted tables via `get_document_tables(doc_id)`.
   - Save classifications, summaries, dates, and nested folders (`Contracts/Rent`, `Finance/Taxes`, etc.) via `batch_update_document_analysis(updates=[...])`. Built-in topics translate across all 10 UI languages while preserving canonical archive roots, or custom folders can be created freely — always check `manage_folders(action="list")` (or `docvault://folders`) first so naming stays consistent in this user's archive, and never overwrite `locked_fields`.
3. **Charts, Diagrams & Complex Scans (VLM OCR):**
   - Whenever `needs_vlm_pages` in a passport or `get_daily_brief()` flags `needs_vlm_ocr=True` (or run `vlm_ocr_queue` prompt), call `get_page_image(doc_id, page_num)` (pass `inline_image=True` to receive direct MCP `Image` content, or read `image_path`), inspect the PNG visually, extract chart values/series/table contents/headings, and write the enriched Markdown back via `update_page_markdown(doc_id, page_num, markdown_text)`.
4. **Graph, Tags & Revision Auditing:**
   - Inspect bounded graph neighborhoods via `get_graph_context(doc_id, depth=2, include_proposed=True)` (or run `audit_graph` prompt).
   - Compare document drafts or versions via `compare_documents(old_doc_id, new_doc_id, max_diff_chars=6000)` and link superseded copies via `mark_document_superseded(old_doc_id, new_doc_id, evidence_note=...)`.
   - Confirm valid relations, reject noise, or create explicit AI-verified links via `review_graph_relations(reviews=[...])`; verify or correct extracted tags via `review_document_tags(reviews=[...])`.
5. **Search & Evidence-First Answering:**
   - Exact identifiers (`INN`, `IBAN`, phone, contract ID) -> `find_exact(query)`.
   - Dates/deadlines -> `find_by_date(date_from=..., date_to=..., exact_date=...)`.
   - Semantic + lexical + cross-encoder reranked search -> `search_documents(query, topic=..., include_subfolders=True, limit=10)`.
   - Every fact, date, monetary value, or quote in user answers must cite `ev` (`doc_id`, `page`, `quote`, `/?doc=...&page=N`).
6. **Memory, Todos, Events & Obsidian:**
   - Persist and manage durable facts via `memory_save()`, `memory_search()`, `manage_memory()`; deadlines/appointments via `add_event()`, `manage_events()`; action items via `manage_todos()`; notes via `manage_notebooks()`; and refresh the encrypted graph snapshot via `export_obsidian_vault()` (plain export only when `export_plain=True` is explicitly requested).
7. **Non-Destructive Updates & Incremental Upgrades:**
   - `get_harness_status()` exposes `app_version`, `update_available`, `restart_required`, and `upgrade_pending`. Never run mass archive upgrades silently at startup — report the summary and offer `missing_only` (default), `all`, or later via `get_upgrade_plan()` / `run_archive_upgrade()`, preserving user/AI-owned files, metadata, locks, verified tags/relations, and `vlm_agent`/`user_edit` pages.

## 3. Security Rules
- External MCP clients access all unlocked archive content; remind users when using cloud models that MCP responses go to the model provider.
- Never attempt to ingest `~/.ssh`, `~/.aws`, `~/.gnupg`, `.env`, `/etc`, symlinks, or internal `data/` paths.
