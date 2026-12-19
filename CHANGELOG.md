# Changelog — DocVault

All notable changes to this project will be documented in this file.

## [1.2.0] — 2026-12-19

### Added
- **Unified Brand Icon, Desktop Shortcut & First-Message Auto-Open UI:** Variant 1 Vault Folder `DV` logo with `#1e3a8a` padlock badge (`assets/docvault-icon.svg`, Web UI navbar, `/favicon.ico`, PNG/ICO/ICNS OS icons), smart/URL Desktop shortcut creator (`setup.py --create-shortcut`, installers, and `MCP & System` tab), `open_web_ui()` (29th MCP tool), and configurable first-message Web UI auto-open with cooldown (`[ui].auto_open_ui`).
- **Universal Cross-IDE Compatibility & Dynamic MCP Handshake:** dynamic `_build_mcp_instructions()` injecting live workspace, OS, Web UI URL, storage zones, and 10-language folder rules; unified IDE rule entrypoints (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `.cursor/rules/docvault.mdc`, `.github/copilot-instructions.md`, `.agents/skills/docvault-mcp/SKILL.md`); and Codex TOML registration (`~/.codex/config.toml`).

### Fixed & Improved
- **Vault Reset Compaction & Cleanup:** `reset_all_vault_data()` now runs FTS5 `VALUES('rebuild')` on `pages_fts`/`pages_fts_trigram`/`chunks_fts`, SQLite `VACUUM`, and `reset_topics_to_defaults()` to reclaim disk space and remove empty custom folders.
- **Release ZIP & Safe Updater:** packaged `assets/` in `.github/workflows/release.yml`, expanded `_safe_extract_release_zip()` to update `assets/` and IDE rules, and protected user `.cursor/mcp.json`, `.vscode/mcp.json`, `config.toml`, and `data/`.
- **Security & Dependency Hardening:** eliminated heading regex backtracking (`src/parser.py`), sanitized zip quarantine & HTTP error summaries (`src/ingest.py`, `src/web_ui.py`), and updated frontend dependencies (`lucide-react`, `typescript`, `@types/cytoscape`).
- **Portable Install & Reset Tests:** added clean first-run config bootstrap, Release ZIP extraction, and FTS5 `VACUUM` reset tests (`tests/test_harness.py`, 35 tests).

## [1.1.0] — 2026-12-19

### Added
- **Full 10-Language Support (`en`, `ru`, `de`, `es`, `fr`, `zh`, `ja`, `pt`, `ko`, `it`):**
  - Strictly typed React i18n dictionary (`frontend/src/i18n/`) with runtime language switcher in the header, persisted in `config.toml` (`[ui] language`) and browser storage.
  - Localized FastAPI errors/status messages (`Accept-Language` + `--lang`), localized Web UI guide files (`_HOW_TO_UPLOAD.txt`), and translated built-in folder labels while keeping internal category keys backward-compatible.
  - Expanded deterministic multilingual date parser (`normalize_multilingual_date`, including CJK/Korean/European formats), localized currency patterns, and 10-language auto-sorting rules (`config.default.toml`).
- **Bulk Document Actions:** multi-select toolbar in the Documents tab and `POST /api/documents/bulk-action` for batch moving, queueing rechecks, marking manually verified, selective deletion (with optional open file cleanup), and batch ZIP export.
- **Watched Local Folders Sync:** subscribe external local directories (`copy` mode by default or `move`), track unchanged files incrementally in `watched_sync_state`, refresh live filesystem watchers dynamically, and enforce security checks blocking system secret paths, symlinks, `data/`, and ancestors of `root_dir`.
- **Safe Vault Reset:** `POST /api/system/reset-vault` and Web UI confirmation modal (`RESET DOCVAULT`) with optional encrypted backup creation before clearing the archive, SQLite `VACUUM` compaction, and topic cleanup.
- **GitHub Engineering & Security Tooling:** CodeQL (`python`, `javascript-typescript`), `pip-audit`, `npm audit --audit-level=high`, multi-ecosystem Dependabot, issue/PR templates, and [CONTRIBUTING.md](./CONTRIBUTING.md).

### Changed
- Upgraded GitHub Actions workflows to Node 24 compatible floating tags (`@v7` / `@v6` / `@v4`).
- Updated `tests/benchmark_corpus.py` for the current compact/evidence MCP responses and multilingual date probes.
- Standardized repository documentation (`README.md`, `SECURITY.md`, `CHANGELOG.md`, `AGENTS.md`, `.agents/rules/mcp-agent-protocol.md`) in English.

## [1.0.0] — 2026-12-18

### Added
- **Two-Zone Storage Architecture:** open user files in `data/archive/` and `data/originals/` for double-click native opening (`Finder` / `Explorer` / default OS apps), alongside an AES-256-GCM encrypted analytical core (`data/db/harness.db.enc`, `data/parsed/*.enc`, `data/obsidian_vault/vault_bundle.enc`, `data/backups/*.enc`) with `.metadata_never_index`.
- **28 MCP Tools (`src/mcp_server.py`):** compact JSON responses by default (`detail="compact"`), batch endpoints (`batch_get_passports`, `batch_update_document_analysis`), explicit graph audit (`verified` / `auto` vs `proposed`), strict `ev` citations, dynamic nested folder management, and VLM page inspection (`get_page_image` / `update_page_markdown`).
- **Local Hybrid Retrieval & CPU Parsing:** SQLite FTS5 + trigram + `sqlite-vec` KNN (`intfloat/multilingual-e5-small`) + `BAAI/bge-reranker-v2-m3`, plus LiteParse `OCRia-nano` and native Office/EML/ZIP parsers.
- **Cross-Platform Installers & Launchers:** macOS / Linux (`install.sh`, `start.sh`) and Windows (`install.ps1`, `install.bat`, `start.ps1`, `start.bat`), isolated platform `.venv-*`, unified `src/launcher.py` (`web_ui` + `watch` + atomic vault locking), and GitHub Releases updater with SHA-256 verification and schema downgrade guard.
- **React 19 + Tailwind Web UI:** interactive Upload Stage modal with folder drag-and-drop and format guard, Subgraphs explorer, document Markdown/Table inspector, Graph Explorer (`Cytoscape.js`), Todos & Notebooks, Memory & Events, and MCP System console.
