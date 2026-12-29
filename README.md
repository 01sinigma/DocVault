# DocVault — Portable Local Document Archive & MCP Knowledge Vault

[![Cross-Platform CI](https://github.com/01sinigma/DocVault/actions/workflows/ci.yml/badge.svg)](https://github.com/01sinigma/DocVault/actions/workflows/ci.yml)
[![Security](https://github.com/01sinigma/DocVault/actions/workflows/security.yml/badge.svg)](https://github.com/01sinigma/DocVault/actions/workflows/security.yml)
[![Release](https://img.shields.io/github/v/release/01sinigma/DocVault)](https://github.com/01sinigma/DocVault/releases)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](./pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](./LICENSE)

DocVault is a portable, local-first document archive, hybrid search engine, entity/table extractor, and knowledge graph built on **SQLite** (`SCHEMA_VERSION = 6`, `FTS5` + `trigram` + `sqlite-vec` + `bge-reranker`), CPU/native OCR (`LiteParse OCRia-nano` + optional macOS Apple Vision), a **React 19 + FastAPI Web UI**, and a **FastMCP server (45 tools, 4 resources, 4 prompts)** over **stdio** or **Streamable HTTP**.

There is **no built-in local LLM or chat sidebar** inside the Web UI: deep reasoning, nested-folder classification, long-document map-reduce reading, graph verification, dossier compilation, and consistency linting are performed by the external AI agent you connect over MCP (Antigravity, Claude Code, Cursor, Codex, Claude Desktop, Windsurf).

---

## Core Architecture (Two Storage Zones)

DocVault separates storage so personal files remain normal OS documents while extracted text, indexes, embeddings, and logs stay encrypted and privacy-hardened:

1. **Open User Files (NOT encrypted):**
   - `data/archive/` — canonically renamed files sorted into nested topic folders (e.g., `Contracts/Rent/`, `Medical/Labs/`, `Finance/Taxes/`). Archive PDF operations and optional searchable PDF/A writeback touch **only** `data/archive/`.
   - `data/originals/` — byte-for-byte original copies of ingested files (never modified by OCR writeback or `scan_pdf_operation()`).
   - Double-click any document or graph node in the Web UI to open it natively in **Preview, Word, Excel, LibreOffice, Finder, or Windows Explorer**.

2. **Encrypted Analytical Core (`encrypt_vault = true` by default, AES-256-GCM):**
   - `data/db/harness.db.enc` — SQLite vault index (`FTS5`, trigram, `sqlite-vec`, `relations` graph, `intake_log`, `memory_log`, `todo_items`, `notebooks`/dossiers, `events`, `watched_sync_state`, Trash state).
   - `data/parsed/` — encrypted parsed Markdown pages, section trees, atomic table-preserving chunks, PDF exhibits (`exhibits_json`), structured entities, and page PNGs (`*.enc`).
   - `data/obsidian_vault/vault_bundle.enc` — encrypted Obsidian knowledge graph snapshot (plain `.md` export is strictly opt-in).
   - `data/backups/` — encrypted snapshots (`PBKDF2-HMAC-SHA256` + `AES-256-GCM`), plus `.metadata_never_index` markers so Spotlight and Windows Search skip private extracted text.

---

## Key Capabilities (`v1.5`)

- **36 Supported Formats & Smarter OCR:** Extends archive parsing with 8 local audio formats (`.aac`, `.flac`, `.m4a`, `.mp3`, `.ogg`, `.opus`, `.wav`, `.webm`) plus `.heic`/`.heif` (macOS `sips` / `pillow_heif`, added to `VISUAL_OCR_EXTENSIONS`), `.pptx`, `.odp`, `.html`, `.htm`, and `.epub` alongside existing `.pdf`, `.png`, `.jpg`, `.jpeg`, `.tif`, `.tiff`, `.bmp`, `.webp`, `.docx`, `.doc`, `.odt`, `.xlsx`, `.xls`, `.csv`, `.txt`, `.md`, `.rtf`, `.eml`, `.msg`, `.ics`, and `.zip`. Adds OCR quality scoring (`0..100`), repetition-loop detection (routes to VLM fallback without failing ingest), native-vs-OCR text preference, optional macOS **Apple Vision** OCR (`[ocr].apple_vision_enabled`), and optional **searchable PDF/A writeback** (`[ocr].write_searchable_pdf_on_ocr`, writes only to `data/archive/` using compact embedded `Verdana.ttf` / `ocrmypdf`).
- **Structural Reading, Exhibits & Extraction Profiles:** Builds PDF section trees (bookmarks -> font size -> markdown), atomic table-preserving chunks, PDF exhibits catalogs (`exhibits_json`), conservative exact `ref_link` relations (`confidence=1.0`), and domain profiles (`finance_invoice`, `contract_agreement`, `government_notice`, `medical_record`, `correspondence`). Long documents support map-reduce reading (`plan_read`, `read_section`, `read_chunk`) and token-budgeted deduplicated `context_pack`.
- **Hybrid Search, AST Filtering, `SearchTrace` & Visual `bbox` Citations:** Combines exact matching (`find_exact`), date lookup (`find_by_date`), inherited `folders.description` (`folder_context`), recursive metadata AST filtering (`and`/`or`/`not`/`eq`/`neq`/`prefix`/`contains`/`gt`/`gte`/`lt`/`lte`/`in`/`exists` on doc columns & `tag:<type>`), semantic KNN (`intfloat/multilingual-e5-small`), and `BAAI/bge-reranker-v2-m3`. Optional `include_trace=True` emits `SearchTrace` latency profiling. Citations include normalized `bbox` coordinates (`b` field + `&bbox=x0,y0,x1,y1` deep-link highlighted inside `DocumentPreviewPane`).
- **Archive Maintenance, Dossiers, Trash & Linting:** Archive-only `scan_pdf_operation()` (`rotate`, `split`, `merge`, `make_searchable`), 30-day soft-delete Trash (`manage_trash`), compiled entity/project dossiers with `source_hash` staleness detection (`manage_dossiers`), and `lint_archive()` (`contradicting_amounts`, `expired_active_contracts`, `overdue_invoices`, `orphan_documents`, `stale_memories`, `stale_dossiers`, `prompt_injection_flagged`). Strict taxonomy reuse (`[mcp].strict_taxonomy = true`) keeps canonical folder roots consistent across all 10 UI languages.
- **Multi-Channel Intake & Ledger:** Adds **IMAP auto-import** (`[imap]`, credentials strictly from OS keyring or env var — never plaintext `config.toml`) and ephemeral **Mobile QR upload** (`/mobile-upload/{token}`, pure-Python SVG QR, `[mobile].qr_upload_ttl_sec = 600`) alongside drag-and-drop manifests, `INBOX_DROP_HERE/`, and watched local folders. Unified `get_intake_log()` / `docvault://intake-log` records opaque `file_ref` events (`ingested|duplicate|skipped|error`).
- **Indirect Prompt Injection Defense & Privacy-Hardened Telemetry:** Injects `UNTRUSTED_DOCUMENT_DIRECTIVE` into `FastMCP` instructions, tags docs with `scan_prompt_injection()` risk (`""|low|medium|high`), and attaches `untrusted_content: True` + `security_notice` to text-returning tools. `data/logs/harness.log` (`[logging].strict_privacy_redaction = true`) records structured stage metrics (`stage`, `status`, `doc_id` prefix, `ext`, `duration_ms`, counts, `reason_code`) with zero filename/path/email/PII/text leaks (`[FILE:<hash>].ext`, `[META:<hash>]`, `[PATH_REDACTED]<ext>`, POSIX `0o700` dir / `0o600` log & lock files).
- **10-Language UI, Knowledge Graph & Auto-Open Desktop UX:** English, Russian, German, Spanish, French, Chinese, Japanese, Portuguese, Korean, and Italian (`LTR`). `Cytoscape.js` graph separates `verified`/`auto` edges from `proposed` drafts; bulk actions & safe `RESET DOCVAULT` flow; unified `DV` icon across navbar, favicon, and OS desktop shortcuts with session-aware auto-open (`[ui].auto_open_ui`).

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

Open **`http://127.0.0.1:8765/`** (or double-click the **DocVault** Desktop shortcut — **Smart Launcher** starts the server automatically). Refresh shortcuts anytime:

```bash
python setup.py --create-shortcut                      # smart launcher (auto-start + UI)
python setup.py --create-shortcut --shortcut-mode url  # direct URL bookmark
```

Isolated platform venvs live side-by-side: `.venv-mac/` (macOS), `.venv-win/` (Windows), `.venv-linux/` (Linux).

---

## Connecting Your AI Agent (stdio & Streamable HTTP MCP)

Every client on **macOS, Windows, and Linux** receives the exact same **45 MCP tools, 4 resources, 4 prompts**, `UNTRUSTED_DOCUMENT_DIRECTIVE`, and OS/path discovery:

1. **stdio (zero-config workspace files):** `.mcp.json`, `.cursor/mcp.json`, `.vscode/mcp.json`, plus snippets in `generated_mcp_configs/` (`antigravity_mcp.json`, `claude_desktop_mcp.json`, `claude_code_command.txt`, `codex_config.toml`, `cursor_mcp.json`, `windsurf_mcp.json`, `CONNECT_HERE.md`).
2. **Streamable HTTP (shared endpoint):** Web UI mounts `http://127.0.0.1:8765/mcp` (`[mcp].http_enabled = true`, loopback + optional Bearer token via `[mcp].http_require_token` / `DOCVAULT_MCP_HTTP_TOKEN`). Standalone server: `python -m src.mcp_server --transport streamable-http --port 8766`.
3. **Unified Agent Instructions & Skill:** [AGENTS.md](./AGENTS.md) (canonical) · [CLAUDE.md](./CLAUDE.md) · [GEMINI.md](./GEMINI.md) · [.cursor/rules/docvault.mdc](./.cursor/rules/docvault.mdc) · [.github/copilot-instructions.md](./.github/copilot-instructions.md) · [.agents/rules/mcp-agent-protocol.md](./.agents/rules/mcp-agent-protocol.md) · [.agents/skills/docvault-mcp/SKILL.md](./.agents/skills/docvault-mcp/SKILL.md).

```bash
python setup.py --register-mcp antigravity   # or cursor | claude-desktop | claude-code | codex | windsurf
python setup.py --doctor                     # verify OS venv, OCR runtime, encryption & MCP status
python setup.py --doctor --lang en           # override UI/CLI language (10 supported languages)
```

### 45 MCP Tools, 4 Resources & 4 Prompts Overview

| Category | MCP Tools & Primitives |
| --- | --- |
| **Session, Ingest & Ledger** | `get_harness_status`, `open_web_ui`, `scan_inboxes_now`, `ingest_file_now`, `list_quarantine`, `get_intake_log`, `get_daily_brief` |
| **Review Queue & Batch** | `get_review_queue`, `batch_get_passports`, `batch_update_document_analysis`, `request_recheck` |
| **Documents, OCR, Diffs & PDF Ops** | `list_documents`, `get_document_passport`, `get_document_markdown`, `get_document_tables`, `get_page_image`, `update_page_markdown`, `update_document_analysis`, `compare_documents`, `mark_document_superseded`, `scan_pdf_operation` |
| **Long-Doc Reading & Context Pack** | `plan_read`, `read_section`, `read_chunk`, `context_pack` |
| **Hybrid Search & AST Filtering** | `find_exact`, `find_by_date`, `search_documents` |
| **Folders, Tags, Graph, Trash & Lint** | `manage_folders`, `manage_trash`, `review_document_tags`, `get_graph_context`, `review_graph_relations`, `export_obsidian_vault`, `manage_dossiers`, `lint_archive` |
| **Memory, Events, Tasks & Notes** | `memory_save`, `memory_search`, `manage_memory`, `add_event`, `manage_events`, `manage_todos`, `manage_notebooks` |
| **Incremental Archive Upgrade** | `get_upgrade_plan`, `run_archive_upgrade` |
| **Resources (4) & Prompts (4)** | Resources: `docvault://status`, `docvault://folders`, `docvault://intake-log`, `docvault://doc/{doc_id}/passport` · Prompts: `triage_inbox`, `audit_graph`, `vlm_ocr_queue`, `lint_and_compile_dossiers` |

See [AGENTS.md](./AGENTS.md) for the complete cross-agent protocol.

---

## Security & Safe Updates

- **Security Model & Responsible Disclosure:** Read [SECURITY.md](./SECURITY.md). Connected MCP agents see unlocked archive contents; cloud LLM responses are sent to the model provider you select. All returned document text carries untrusted-data framing (`UNTRUSTED_DOCUMENT_DIRECTIVE`).
- **Safe Updates (`git pull --ff-only` / GitHub Releases ZIP):** Use **Check Updates -> Apply Update** in **MCP & System** or `python setup.py --apply-update`. Creates a pre-update encrypted backup, deep-merges `config.default.toml` (`config_version = 9`) into `config.toml`, validates SHA-256 checksums, guards against `SCHEMA_VERSION` (`6`) downgrades, and sets `.pending_restart.json` for graceful restart (`POST /api/system/restart`).
- **Non-Destructive Archive Upgrades:** After bumps to `PARSE_PIPELINE_VERSION` (`3`), `CHUNK_PIPELINE_VERSION` (`3`), or `TAG_RULES_VERSION` (`3`), inspect deltas with `get_upgrade_plan()` and apply `missing_only` (default) or `all` via `run_archive_upgrade()` without overwriting open files, user/AI metadata, locks, verified tags/relations, or `vlm_agent`/`user_edit` pages.
- **Third-Party Licenses:** See [LICENSE](./LICENSE) and [THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md).

---

## Development & Verification

```bash
# Core unit & integration suite (macOS example; use .venv-win / .venv-linux on Windows / Linux)
.venv-mac/bin/pytest -v tests/test_harness.py

# v1.4 end-to-end suite (incl. log privacy audit) & retrieval quality evaluation (Recall@5, MRR, nDCG@5, SearchTrace)
.venv-mac/bin/pytest -v tests/test_v14_upgrades.py
.venv-mac/bin/python tests/eval_retrieval.py

# 200-document multi-format & multilingual stress benchmark
.venv-mac/bin/python tests/benchmark_corpus.py --count 200

# Frontend production bundle & strict TypeScript i18n check
cd frontend && npm ci && npm run build
```

Contributions are welcome — see [CONTRIBUTING.md](./CONTRIBUTING.md).
