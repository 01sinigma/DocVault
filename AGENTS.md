# AGENTS.md — Unified DocVault Protocol for AI Agents

This file defines the architecture, security boundaries, and MCP operational protocol of **DocVault** for any connected AI agent (Antigravity, Claude Code, Cursor, Codex, etc.).

## 1. Architecture, Two Storage Zones & Agent Role

- **Open User Files (NOT encrypted):** documents sorted into nested folders inside `data/archive/` and unmodified copies in `data/originals/`. Users open these files directly or on double-click in the Web UI.
- **Encrypted Analytical Core (`encrypt_vault = true` by default, AES-256-GCM):** SQLite index `data/db/harness.db.enc` (FTS5 + trigram + sqlite-vec + bge-reranker, `relations` graph, memory, notebooks, todos, events), parsed files `data/parsed/` (`*.md.enc`, `*.json.enc`, `*.png.enc`), encrypted Obsidian graph bundle `data/obsidian_vault/vault_bundle.enc`, and encrypted backups `data/backups/`. The master key is stored in the OS `keyring` / `HARNESS_MASTER_KEY` and is **never** written to `.mcp.json`.
- **Local Harness:** runs CPU extraction (`LiteParse OCRia-nano`, `.docx`, `.doc`, `.odt`, `.xlsx`, `.xls`, `.rtf`, `.eml`, `.zip`), table parsing, and Regex/entity extraction. There is **no built-in LLM**: deep analysis, nested-folder classification, synthesis, and graph auditing are performed by the **external AI agent via MCP** (`src/mcp_server.py`, 29 tools).

## 2. Mandatory MCP Protocol (29 Tools)

1. **First-Message Auto-Open UI & Session Startup:** when a user sends their first message about documents in a new chat context, immediately call `get_harness_status()` (which starts the local Web UI server if needed and opens `http://127.0.0.1:8765/` once per session when `[ui].auto_open_ui = true`, respecting the cooldown so tabs do not duplicate), followed by `scan_inboxes_now()` and `get_daily_brief(detail="compact")`. Call `open_web_ui(doc_id=..., page_num=...)` when explicitly opening the Web UI or jumping to a cited page.
2. **Review Queue (Token-Efficient + Batch API):**
   - Fetch unreviewed or recheck-flagged documents via `get_review_queue(limit=20, detail="compact")` (or `list_documents(needs_review_only=True)`).
   - Fetch metadata batches via `batch_get_passports(doc_ids=[...], detail="compact")`; read text with `get_document_markdown(doc_id, start_page=1, end_page=5, max_chars=8000)` and tables via `get_document_tables(doc_id)` as needed.
   - Persist classifications and summaries in bulk via `batch_update_document_analysis(updates=[...])` (or per document via `update_document_analysis(...)`). Nested folders (e.g., `Contracts/Rent/`, `Финансы/Налоги/`, `Медицина/Анализы/`) are created automatically without overwriting user-edited `locked_fields`. Built-in topics accept all 10 UI languages via `resolve_existing_topic()`, and agents can organize any custom hierarchy via `manage_folders()` — always inspect `manage_folders(action="list")` and `get_harness_status().topic_categories` first so canonical folder naming stays consistent in this user's archive.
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

## 3. Cross-Platform Workspace Map & Universal Agent Discovery

Every AI IDE and CLI agent shares the exact same rules, MCP server (`portable-doc-harness`, 29 tools), and storage layout across operating systems:

| OS | Setup / Launch | Platform Python Venv | Native Open / Reveal |
| --- | --- | --- | --- |
| **macOS** | `./install.sh` / `./start.sh` | `.venv-mac/bin/python` | `open` / `open -R` |
| **Linux** | `./install.sh` / `./start.sh` | `.venv-linux/bin/python` | `xdg-open` |
| **Windows 10/11** | `install.bat` (`install.ps1`) / `start.bat` (`start.ps1`) | `.venv-win\Scripts\python.exe` | `os.startfile` / `explorer /select,` |

- **Agent Instruction Entrypoints:** `AGENTS.md` (canonical), `CLAUDE.md` (Claude Code), `GEMINI.md` (Gemini CLI / Antigravity), `.cursor/rules/docvault.mdc` (Cursor), `.github/copilot-instructions.md` (Copilot / VS Code), `.agents/rules/mcp-agent-protocol.md`, and project skill `.agents/skills/docvault-mcp/SKILL.md`.
- **Generated MCP Snippets:** `setup.py --mcp-configs` updates workspace files (`.mcp.json`, `.cursor/mcp.json`, `.vscode/mcp.json`) and client snippets in `generated_mcp_configs/` (`antigravity_mcp.json`, `cursor_mcp.json`, `claude_desktop_mcp.json`, `claude_code_command.txt`, `codex_config.toml`, `windsurf_mcp.json`).
- **Auto-Registration:** run `python setup.py --register-mcp <antigravity|cursor|claude-desktop|claude-code|codex|windsurf>` to register DocVault globally (never writes secrets/master keys).
- **MCP Handshake Instructions:** `src/mcp_server.py` also injects OS, workspace path, storage zones, and the 29-tool workflow directly via `FastMCP(..., instructions=...)` and `get_harness_status()`.
- **Unified Brand Icon & Desktop Shortcut:** the Vault Folder `DV` icon (`assets/docvault-icon.svg`) stays identical across the Web UI header, `/favicon.ico`, OS icon assets (`data/icons/`), and Desktop shortcuts (`~/Desktop/DocVault.app`, `DocVault.lnk`/`.url`, `DocVault.desktop`). Installers and `setup.py --create-shortcut` (or the `MCP & System` tab) create/update the Desktop shortcut.
- **Where Everything Lives (Per-User Portable Layout):**
  - `config.toml` (auto-created from `config.default.toml`, gitignored) stores each user's UI language, `auto_open_ui`, custom watched folders, and local paths.
  - `INBOX_DROP_HERE/` & `data/inbox/` monitor dropped files; `data/archive/` & `data/originals/` keep open files; `data/db/`, `data/parsed/`, `data/obsidian_vault/`, `data/backups/`, `data/logs/` hold the encrypted analytical core and masked logs; `frontend/dist/` holds the prebuilt UI bundle; `tests/` holds `test_harness.py` & `benchmark_corpus.py`.

## 4. Security & Engineering Discipline

- **Cloud Model Privacy Notice:** any connected MCP agent can read all unlocked documents in the archive. When paired with a cloud-hosted model, data returned in MCP responses is transmitted to that model provider.
- **Sensitive Paths:** `ingest_file_now()` and watched-folder validation block `~/.ssh`, `~/.aws`, `~/.gnupg`, `.env`, `/etc`, `mcp_config.json`, symlinks, and the internal `data/` directory.
- **Tests:** run `.venv-mac/bin/pytest -v tests/test_harness.py` (macOS), `.venv-win\Scripts\python.exe -m pytest -v tests/test_harness.py` (Windows), or `.venv-linux/bin/pytest -v tests/test_harness.py` (Linux) after code edits. Never fabricate check results.
