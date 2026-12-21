# Changelog — DocVault

All notable changes to this project will be documented in this file.

## [Unreleased]

### Added
- **Live Telemetry & Dynamic AIMD Throttling (`src/hardware.py`, `src/ingest.py`):** real-time RAM, CPU load, battery/Low Power Mode, and free VRAM sampling driving an adaptive `AdaptiveConcurrencyController` (`dynamic_slot`) that scales worker concurrency smoothly in real time without swap or GPU OOM.
- **On-Device Hardware Auto-Calibration (`src/hardware.py`, `src/setup_cli.py`, `src/web_ui.py`):** fast cached micro-benchmark (`setup.py --calibrate`, `POST /api/system/hardware/calibrate`, background one-shot calibration) selecting the fastest ONNX provider/thread/batch configuration for this exact machine fingerprint, with live load badge and Calibrate button in Diagnostics UI across all 10 locales.
- **Cross-Document Micro-Batching (`src/embedder.py`):** zero-daemon leader-follower coalescing window (`20 ms` when concurrent slots > 1, `0 ms` when single-threaded) combining passage embeddings across parallel workers while keeping query embedding latency at `0 ms`.
- **Dual-Lane Ingest, Parallel Upgrade & Multi-Chunk PDF OCR (`src/ingest.py`, `src/upgrade_engine.py`, `src/parser.py`):** fast-lane non-OCR files bypass heavy visual scans; `run_archive_upgrade()` runs across the adaptive worker pool with serialized SQLite commits; single large PDFs (`>= 12` pages) split across idle OCR pool workers with parallel PNG screenshot encoding.

## [1.3.0] — 2026-12-20

### Added
- **Non-Destructive Updates, Schema v5 & Incremental Archive Upgrade:** Added `src/upgrade_engine.py` (`compute_upgrade_plan`, `run_archive_upgrade`), forward-only `SCHEMA_VERSION = 5` migration (`documents.{parse_version,chunk_version,tag_version,embed_signature}`, `pages.text_source`), `config_version = 7` with `[updates]` section, `.pending_restart.json` persistence, graceful one-click restart (`POST /api/system/restart` + `start.sh`/`start.ps1` exit-code `42` supervised loop with POSIX `os.execv` and Windows detached spawn fallback), header update indicator pill, persistent restart banner with auto-reload, post-update upgrade banner (`missing_only` / `all` / `later`), 36 MCP tools (`get_upgrade_plan`, `run_archive_upgrade`, enriched `get_harness_status`), and updated IDE/agent rules (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `.cursor/rules/docvault.mdc`, `.github/copilot-instructions.md`, `.agents/`).
- **Hardware-Aware Compute Engine & Recursive Archive Auto-Watch:** Added `src/hardware.py` (GPU/RAM/VRAM profiling, OOM batch halving & CPU fallback circuit breaker, RAM pressure and large-file guards), `auto_watch_archive` (indexing direct drops in `data/archive/` without self-trigger loops), recursive `watched` folder subfolder preservation, and `GET /api/system/hardware` + Diagnostics Compute UI.
- **Web UI Overhaul, Security Hardening & Live SSE Jobs:** Added `src/web_events.py` and `src/web_jobs.py` (SSE live sync + cancellable background jobs), `GlobalSearchModal` (`Ctrl/Cmd+K`), accessible `<Modal>` dialogs replacing native `window.confirm`/`alert`, lazy-split Vite vendor/locale/tab chunks, 10-locale & security smoke tests (`frontend/tests/frontend_smoke.test.mjs`), ASGI security headers/CSP/CSRF session token, vault lock `423` + unlock rate-limiting `429` + vault rekey, expanded MCP surface (36 tools, 3 resources, 3 prompts), and 53 automated pytest + 3 frontend smoke tests.
- **Per-Format Parser Versioning:** Added extension-scoped parser tracking (`PARSE_FORMAT_VERSIONS`, `get_parse_version_for_ext`, `stale_parse_by_format`, `quarantine_retryable_by_format`) so parser version bumps reparse only affected file formats.
- **Lightweight Auto-Upgrade Runner:** Added opt-in `run_lightweight_upgrade_if_enabled` (`updates_auto_apply_lightweight`) to rebuild missing `data/parsed/` caches and recheck stale tags without running OCR or embeddings.
- **Sanitized Diagnostics Bundle & Upgrade History UI:** Added `GET /api/system/diagnostics-bundle` (`sanitize_diagnostics_payload`), `GET /api/system/upgrade-history`, update check interval selector (`updates_check_interval_hours`), and UI Copy diagnostics, upgrade history, and per-format breakdown views.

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
