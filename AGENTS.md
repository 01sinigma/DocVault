# AGENTS.md — Unified DocVault Protocol for AI Agents

This file defines the architecture, security boundaries, and MCP operational protocol of **DocVault** for any connected AI agent (Antigravity, Claude Code, Cursor, Codex, etc.).

## 1. Architecture, Two Storage Zones & Agent Role

- **Open User Files (NOT encrypted):** documents sorted into nested folders inside `data/archive/` and unmodified copies in `data/originals/`. Users open these files directly or on double-click in the Web UI.
- **Encrypted Analytical Core (`encrypt_vault = true` by default, AES-256-GCM):** SQLite index `data/db/harness.db.enc` (FTS5 + trigram + sqlite-vec + bge-reranker, `relations` graph, memory, notebooks, todos, events), parsed files `data/parsed/` (`*.md.enc`, `*.json.enc`, `*.png.enc`), encrypted Obsidian graph bundle `data/obsidian_vault/vault_bundle.enc`, and encrypted backups `data/backups/`. The master key is stored in the OS `keyring` / `HARNESS_MASTER_KEY` and is **never** written to `.mcp.json`.
- **Local Harness:** runs CPU extraction (`LiteParse OCRia-nano`, `.docx`, `.doc`, `.odt`, `.xlsx`, `.xls`, `.rtf`, `.eml`, `.zip`), table parsing, and Regex/entity extraction. There is **no built-in LLM**: deep analysis, nested-folder classification, synthesis, and graph auditing are performed by the **external AI agent via MCP** (`src/mcp_server.py`, 28 tools).

## 2. Mandatory MCP Protocol (28 Tools)

1. **Session Startup:** call `get_harness_status()`, `scan_inboxes_now()`, and `get_daily_brief(detail="compact")`.
2. **Review Queue (Token-Efficient + Batch API):**
   - Fetch unreviewed or recheck-flagged documents via `get_review_queue(limit=20, detail="compact")` (or `list_documents(needs_review_only=True)`).
   - Fetch metadata batches via `batch_get_passports(doc_ids=[...], detail="compact")`; read text with `get_document_markdown(doc_id, start_page=1, end_page=5, max_chars=8000)` and tables via `get_document_tables(doc_id)` as needed.
   - Persist classifications and summaries in bulk via `batch_update_document_analysis(updates=[...])` (or per document via `update_document_analysis(...)`). Nested folders (e.g., `Договоры/Miete/` or `Медицина/Анализы/`) are created automatically without overwriting user-edited `locked_fields`. Always check `get_document_passport` / existing folder names (`manage_folders(action="list")`) to keep canonical folder keys consistent across UI languages.
3. **Folders, Recheck & Graph Auditing:**
   - Nested folders -> `manage_folders(action="list|create|rename|delete", ...)`.
   - Flag for recheck -> `request_recheck(doc_id=..., reason=...)`.
   - Audit graph links -> `review_graph_relations(reviews=[{relation_id, action: "verify|reject|reset"} | {action: "add", ...}])`. By default, graph queries return `verified` and `auto` edges; `proposed` drafts (including `semantic_similar`) are included when `include_proposed=True`.
4. **Complex Scans (VLM OCR):** when a page has `needs_vlm_ocr=True`, call `get_page_image(doc_id, page_num)`, inspect the PNG visually, and write the cleaned transcription back via `update_page_markdown(doc_id, page_num, markdown_text)`.
5. **Exact & Hybrid Search (`detail="compact"` by default):**
   - Phones, tax IDs, IBANs, contract numbers, exact phrases -> `find_exact(query)`.
   - Dates, appointments, deadlines (`YYYY-MM-DD`) -> `find_by_date(...)`.
   - Semantic + lexical hybrid search with cross-encoder reranking -> `search_documents(query, topic=..., include_subfolders=True, limit=10)`.
   - Bounded graph neighborhood -> `get_graph_context(doc_id, depth=2, max_nodes=25, max_edges=40)`.
   - Document versioning -> `mark_document_superseded(old_doc_id, new_doc_id)`.
6. **Evidence-First Responses:** every fact, date, monetary amount, or identifier cited to the user must link back to an evidence citation object `ev` (`d` = `doc_id`, `p` = page, `q` = quote, `u` = `/?doc=...&page=N`) or `evidence`.
7. **Memory, Notebooks, Todos & Events:** record durable decisions, contacts, and deadlines via `memory_save()`, `add_event()`, `manage_notebooks()`, and `manage_todos()`, checking `memory_search()` first.
8. **Obsidian Export:** refresh the encrypted snapshot with `export_obsidian_vault()`, and export plain `.md` files only with `export_plain=True` when explicitly requested by the user.

## 3. Security & Engineering Discipline

- **Cloud Model Privacy Notice:** any connected MCP agent can read all unlocked documents in the archive. When paired with a cloud-hosted model, data returned in MCP responses is transmitted to that model provider.
- **Sensitive Paths:** `ingest_file_now()` and watched-folder validation block `~/.ssh`, `~/.aws`, `~/.gnupg`, `.env`, `/etc`, `mcp_config.json`, symlinks, and the internal `data/` directory.
- **Tests:** run `.venv-mac/bin/pytest -v tests/test_harness.py` (macOS), `.venv-win\Scripts\python.exe -m pytest -v tests/test_harness.py` (Windows), or `.venv-linux/bin/pytest -v tests/test_harness.py` (Linux) after code edits. Never fabricate check results.
