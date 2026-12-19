# DocVault — Portable Local Document Archive & MCP Knowledge Vault

[![Cross-Platform CI](https://github.com/01sinigma/DocVault/actions/workflows/ci.yml/badge.svg)](https://github.com/01sinigma/DocVault/actions/workflows/ci.yml)
[![Security](https://github.com/01sinigma/DocVault/actions/workflows/security.yml/badge.svg)](https://github.com/01sinigma/DocVault/actions/workflows/security.yml)
[![Release](https://img.shields.io/github/v/release/01sinigma/DocVault)](https://github.com/01sinigma/DocVault/releases)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](./pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](./LICENSE)

DocVault is a portable, local-first document archive, hybrid search engine, entity/table extractor, and knowledge graph built on **SQLite** (`FTS5` + `trigram` + `sqlite-vec` + `bge-reranker`), CPU OCR (`LiteParse OCRia-nano`), a **React 19 + FastAPI Web UI**, and a **FastMCP server (36 tools, 3 resources, 3 prompts)** for external AI agents.

There is **no built-in local LLM or chat sidebar** inside the Web UI: deep reasoning, nested-folder classification, multi-document synthesis, and graph verification are performed directly by the external AI agent you connect over MCP (Antigravity, Claude Code, Cursor, Codex, Claude Desktop, Windsurf).

---

## Core Architecture (Two Storage Zones)

DocVault splits storage cleanly so your personal files remain normal OS documents while all extracted text, embeddings, and indexes stay encrypted:

1. **Open User Files (NOT encrypted):**
   - `data/archive/` — canonically renamed files sorted into nested topic folders (e.g., `Contracts/Rent/`, `Medical/Labs/`, `Finance/Taxes/`).
   - `data/originals/` — byte-for-byte original copies of ingested files.
   - Double-click any document or graph node in the Web UI to open it natively in **Preview, Word, Excel, LibreOffice, Finder, or Windows Explorer**.

2. **Encrypted Analytical Core (`encrypt_vault = true` by default, AES-256-GCM):**
   - `data/db/harness.db.enc` — SQLite vault index (`FTS5`, trigram index, `sqlite-vec` embeddings, `relations` knowledge graph, `memory_log`, `todo_items`, `notebooks`, `events`, `watched_sync_state`).
   - `data/parsed/` — encrypted parsed Markdown pages, extracted tables, structured entities, and rendered page PNGs (`*.enc`).
   - `data/obsidian_vault/vault_bundle.enc` — encrypted Obsidian knowledge graph snapshot (plain `.md` export is strictly opt-in).
   - `data/backups/` — encrypted point-in-time vault snapshots (`PBKDF2-HMAC-SHA256` + `AES-256-GCM`), plus `.metadata_never_index` markers so Spotlight and Windows Search never index private extracted text.

---

## Key Capabilities (`v1.3.0`)

- **Full 10-Language UI, CLI & Document Parsing (`LTR`):** English, Russian, German, Spanish, French, Chinese, Japanese, Portuguese, Korean, and Italian (`en`, `ru`, `de`, `es`, `fr`, `zh`, `ja`, `pt`, `ko`, `it`). Runtime header language selector persists to `config.toml` (`[ui] language`), built-in folders translate cleanly while preserving existing internal archive paths, and deterministic date/sorting extractors support all 10 languages.
- **Interactive Upload Manifest & Format Guard:** Drag-and-drop multiple files or entire nested folders anywhere onto the window (`readEntries()`), paste screenshots with `Ctrl+V`, preview SHA-256 duplicate checks and format validation (`.pdf`, `.png`, `.jpg`, `.jpeg`, `.tiff`, `.bmp`, `.webp`, `.docx`, `.doc`, `.odt`, `.xlsx`, `.xls`, `.csv`, `.txt`, `.md`, `.rtf`, `.eml`, `.zip`), and pick destination subfolders before ingesting.
- **Bulk Document Actions & Safe Vault Reset:** Select multiple documents in the Web UI (`POST /api/documents/bulk-action`) to move folders, request AI recheck, mark manually verified, export multi-file ZIP bundles, or selectively remove index entries vs. open files. Explicit `RESET DOCVAULT` confirmation flow creates an optional encrypted backup before wiping.
- **Watched Local Folders Sync:** Subscribe external local folders (`copy` mode by default or `move`), recursively map subfolders, track file `mtime_ns` / `size_bytes` / `sha256` incrementally in SQLite, refresh live `watchdog` observers automatically, and enforce strict path security (blocks system credential dirs, symlinks, `data/`, and ancestors of `root_dir`).
- **Evidence-First Hybrid Search & Reranking:** Combines exact regex/entity matching (`find_exact` for IBANs, tax IDs, phone numbers, contract numbers), date lookup (`find_by_date`), semantic KNN (`intfloat/multilingual-e5-small`), and `BAAI/bge-reranker-v2-m3`. Every MCP response uses compact schemas (`detail="compact"`) and attaches compact evidence citations (`ev`: `doc_id`, `page`, `quote`, deep-link URL).
- **Audited Knowledge Graph (`Cytoscape.js`):** Connected subgraphs explorer, explicit separation of `verified` / `auto` links vs. `proposed` drafts, and batch auditing via `review_graph_relations()`.
- **Auto-Open UI & Branded Desktop Shortcut:** Unified `DV` Vault Folder icon across the Web UI navbar, browser favicon, and OS desktop launchers (`DocVault.app` on macOS, `DocVault.lnk` / `.url` on Windows, `DocVault.desktop` on Linux). On a user's first document message in a new AI chat, MCP tools automatically start the local server if needed and open the Web UI with configurable cooldown (`[ui].auto_open_ui`, toggleable in `MCP & System`).

---

## Screenshots

### Documents Inspector, Bulk Selection & Nested Folders (Light Theme)
![Documents Inspector](./docs/screenshots/documents-extracted-light.png)

### Drag-and-Drop Multi-File & Folder Upload Manifest (Light Theme)
![Upload Manifest Modal](./docs/screenshots/upload-manifest-light.png)

### Audited Knowledge Graph & Connected Subgraphs Explorer (Dark Theme)
![Knowledge Graph Subgraphs](./docs/screenshots/graph-subgraphs-dark.png)

---

## Quick Start

### macOS (Apple Silicon / Intel) & Linux

```bash
chmod +x install.sh start.sh
./install.sh
./start.sh
```

### Windows 10 / 11

Double-click **`install.bat`** (or run in PowerShell):

```powershell
.\install.ps1
.\start.ps1
```

Then open **`http://127.0.0.1:8765/`** in your browser (or double-click the **DocVault** Desktop shortcut created during setup — **Smart Launcher** starts the background server automatically if needed).

To create or refresh the Desktop shortcut anytime (or toggle automatic Web UI opening in the **MCP & System** tab):

```bash
python setup.py --create-shortcut          # smart launcher (auto-start + UI)
python setup.py --create-shortcut --shortcut-mode url  # direct URL bookmark
```

Platform virtual environments stay isolated side-by-side in the same portable directory:
- macOS: `.venv-mac/`
- Windows: `.venv-win/`
- Linux: `.venv-linux/`

---

## Connecting Your AI Agent (Universal MCP & All IDEs)

DocVault is built to work identically with **any external AI agent or IDE** on **macOS, Windows, and Linux**. Every client receives the same 36 MCP tools, 3 resources, 3 prompts, unified protocol, and OS/path discovery (`FastMCP` handshake instructions + `get_harness_status()`):

1. **Zero-config workspace configs** generated automatically by `setup.py` / `install.*`:
   - `.mcp.json` (Claude Code, Codex, generic MCP clients)
   - `.cursor/mcp.json` (Cursor)
   - `.vscode/mcp.json` (VS Code / Copilot MCP)
   - `generated_mcp_configs/` (`antigravity_mcp.json`, `claude_desktop_mcp.json`, `claude_code_command.txt`, `codex_config.toml`, `cursor_mcp.json`, `windsurf_mcp.json`, `CONNECT_HERE.md`)
2. **Unified Agent Instructions & Project Skill (synchronized across all IDEs):**
   - [AGENTS.md](./AGENTS.md) (canonical protocol & cross-platform workspace map)
   - [CLAUDE.md](./CLAUDE.md) (Claude Code) · [GEMINI.md](./GEMINI.md) (Gemini CLI / Antigravity) · [.cursor/rules/docvault.mdc](./.cursor/rules/docvault.mdc) (Cursor) · [.github/copilot-instructions.md](./.github/copilot-instructions.md) (GitHub Copilot) · [.agents/rules/mcp-agent-protocol.md](./.agents/rules/mcp-agent-protocol.md) & [.agents/skills/docvault-mcp/SKILL.md](./.agents/skills/docvault-mcp/SKILL.md)

```bash
# Auto-register DocVault globally for any supported AI client (supports JSON & Codex TOML)
python setup.py --register-mcp antigravity   # or cursor | claude-desktop | claude-code | codex | windsurf

# Run full cross-platform diagnostics (verifies OS venv, OCR runtime, encryption, and global MCP status)
python setup.py --doctor

# Override UI/CLI language (auto | en | ru | de | es | fr | zh | ja | pt | ko | it)
python setup.py --doctor --lang en
```

### 36 MCP Tools, 3 Resources & 3 Prompts Overview

| Category | MCP Tools & Primitives |
| --- | --- |
| **Session, Ingest & Quarantine** | `get_harness_status`, `open_web_ui`, `scan_inboxes_now`, `ingest_file_now`, `list_quarantine`, `get_daily_brief` |
| **Review Queue & Batch** | `get_review_queue`, `batch_get_passports`, `batch_update_document_analysis`, `request_recheck` |
| **Documents, OCR & Diffs** | `list_documents`, `get_document_passport`, `get_document_markdown`, `get_document_tables`, `get_page_image`, `update_page_markdown`, `update_document_analysis`, `compare_documents`, `mark_document_superseded` |
| **Hybrid Search** | `find_exact`, `find_by_date`, `search_documents` |
| **Folders, Tags & Graph** | `manage_folders`, `review_document_tags`, `get_graph_context`, `review_graph_relations`, `export_obsidian_vault` |
| **Memory, Events, Tasks & Notes** | `memory_save`, `memory_search`, `manage_memory`, `add_event`, `manage_events`, `manage_todos`, `manage_notebooks` |
| **Incremental Archive Upgrade** | `get_upgrade_plan`, `run_archive_upgrade` |
| **Resources & Prompts** | Resources: `docvault://status`, `docvault://folders`, `docvault://doc/{doc_id}/passport` · Prompts: `triage_inbox`, `audit_graph`, `vlm_ocr_queue` |

See [AGENTS.md](./AGENTS.md) for the complete cross-agent MCP protocol.

---

## Security & Safe Updates

- **Security Model & Responsible Disclosure:** Read [SECURITY.md](./SECURITY.md). Remember that any connected MCP agent sees unlocked archive contents, and cloud LLM responses are sent to the model provider you select.
- **Safe Updates (`git pull --ff-only` / GitHub Releases ZIP):** Click **Check Updates** -> **Apply Update** in the **MCP & System** tab or run `python setup.py --apply-update`. DocVault creates a pre-update encrypted backup, deep-merges new `config.default.toml` keys into `config.toml`, validates SHA-256 checksums, guards against schema downgrades, and sets a restart marker (`.pending_restart.json`) for graceful restart (`POST /api/system/restart`).
- **Non-Destructive Archive Upgrades:** After updates that bump `PARSE_PIPELINE_VERSION`, `CHUNK_PIPELINE_VERSION`, or `TAG_RULES_VERSION`, inspect the delta via `get_upgrade_plan()` and apply `missing_only` (default) or `all` via `run_archive_upgrade()` — open files, user/AI metadata, locks, verified tags/relations, and `vlm_agent`/`user_edit` pages are never overwritten.
- **Third-Party Licenses:** See [LICENSE](./LICENSE) and [THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md).

---

## Development & Verification

```bash
# Backend unit & integration tests (macOS example)
.venv-mac/bin/pytest -v tests/test_harness.py

# 200-document multi-format & multilingual stress benchmark
.venv-mac/bin/python tests/benchmark_corpus.py --count 200

# Frontend production bundle & strict TypeScript i18n check
cd frontend && npm ci && npm run build
```

Contributions are welcome — see [CONTRIBUTING.md](./CONTRIBUTING.md).
