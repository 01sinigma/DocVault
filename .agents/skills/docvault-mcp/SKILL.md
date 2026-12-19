---
name: docvault-mcp
description: Operate DocVault via MCP across macOS, Windows, and Linux: inspect archive status, triage review queues in batches, transcribe complex chart/scan pages with VLM OCR, audit knowledge graph edges, search with evidence citations, and manage memory/todos/events.
---

# DocVault MCP Agent Skill

Use this skill whenever interacting with the local **DocVault** archive (`portable-doc-harness`, 29 MCP tools). Canonical protocol: [AGENTS.md](../../../AGENTS.md).

## 1. Environment & Cross-Platform Topology
- Call `get_harness_status()` first to learn `os`, `machine`, `root_dir`, `archive_dir`, `originals_dir`, `inbox_dirs`, `topic_categories`, `ui_url`, `auto_open_ui`, `desktop_shortcut`, and live `stats`.
- Do NOT try to read encrypted `.enc` files directly on disk (`data/db/`, `data/parsed/`, `data/obsidian_vault/`, `data/backups/`) — always access them through the 29 MCP tools.
- Open user files live in `data/archive/` and `data/originals/` for native double-click opening.

## 2. Standard Operating Procedure
1. **First-Message Auto-Open UI & Session Startup:**
   - Calling `get_harness_status()` on the user's first document message automatically starts the local Web UI server if stopped and opens the browser UI once per session (respecting `[ui].auto_open_ui_cooldown_sec`).
   - Run `scan_inboxes_now()` and `get_daily_brief(detail="compact")`. Use `open_web_ui(doc_id=..., page_num=...)` whenever the user asks to open the archive or view a cited page visually.
2. **Batch Document Analysis (`detail="compact"`):**
   - Pull unreviewed or recheck-flagged documents via `get_review_queue(limit=20, detail="compact")`.
   - Fetch passports in bulk via `batch_get_passports(doc_ids=[...], detail="compact")`.
   - Read paginated text via `get_document_markdown(doc_id, start_page=1, end_page=5, max_chars=8000)` and extracted tables via `get_document_tables(doc_id)`.
   - Save classifications, summaries, dates, and nested folders (`Contracts/Rent`, `Finance/Taxes`, etc.) via `batch_update_document_analysis(updates=[...])`. Built-in topics map across all 10 UI languages (`resolve_existing_topic()`), or custom folders can be created freely — always check `manage_folders(action="list")` first so naming stays consistent in this user's archive, and never overwrite `locked_fields`.
3. **Charts, Diagrams & Complex Scans (VLM OCR):**
   - Whenever a passport or `get_daily_brief()` flags `needs_vlm_ocr=True`, call `get_page_image(doc_id, page_num)`, read the rendered PNG visually, extract chart values/series/table contents/headings, and write the enriched Markdown back via `update_page_markdown(doc_id, page_num, markdown_text)`.
4. **Graph Auditing & Relations:**
   - Inspect bounded graph neighborhoods via `get_graph_context(doc_id, depth=2, include_proposed=True)`.
   - Confirm valid relations, reject noise, or create explicit AI-verified links via `review_graph_relations(reviews=[...])`.
5. **Search & Evidence-First Answering:**
   - Exact identifiers (`INN`, `IBAN`, phone, contract ID) -> `find_exact(query)`.
   - Dates/deadlines -> `find_by_date(date_from=..., date_to=..., exact_date=...)`.
   - Semantic + lexical + cross-encoder reranked search -> `search_documents(query, topic=..., include_subfolders=True, limit=10)`.
   - Every fact, date, monetary value, or quote in user answers must cite `ev` (`doc_id`, `page`, `quote`, `/?doc=...&page=N`).
6. **Memory, Todos, Events & Obsidian:**
   - Persist durable facts via `memory_save()`, deadlines via `add_event()`, action items via `manage_todos()`, notes via `manage_notebooks()`, and refresh the encrypted graph snapshot via `export_obsidian_vault()` (plain export only when `export_plain=True` is explicitly requested).

## 3. Security Rules
- External MCP clients access all unlocked archive content; remind users when using cloud models that MCP responses go to the model provider.
- Never attempt to ingest `~/.ssh`, `~/.aws`, `~/.gnupg`, `.env`, `/etc`, symlinks, or internal `data/` paths.
