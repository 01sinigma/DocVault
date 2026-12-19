# GEMINI.md — Unified DocVault Instructions for Gemini CLI & Antigravity

Read and follow [AGENTS.md](./AGENTS.md) as the canonical operational, security, and cross-platform protocol for **DocVault**.

## Quick Workspace & MCP Map
- **Canonical Protocol & Paths:** [AGENTS.md](./AGENTS.md) and skill [.agents/skills/docvault-mcp/SKILL.md](./.agents/skills/docvault-mcp/SKILL.md).
- **MCP Server (`portable-doc-harness`, 36 tools, 3 resources, 3 prompts):** Auto-configured in `.mcp.json` / `.cursor/mcp.json` / `.vscode/mcp.json` and globally registerable via `python setup.py --register-mcp <client>`. Create OS Desktop shortcut via `python setup.py --create-shortcut`.
- **Workflow & Auto-Open UI:** On the user's first document query in a new chat, call `get_harness_status()` (auto-opens `http://127.0.0.1:8765/` with cooldown when `auto_open_ui=true`) -> `scan_inboxes_now()` -> `get_daily_brief(detail="compact")` (`[:8]` previews) -> `get_review_queue()` -> `batch_get_passports()` (`needs_vlm_pages`) -> `get_document_markdown()` / `get_page_image()` -> `batch_update_document_analysis()` -> `review_graph_relations()` / `review_document_tags()` / `compare_documents()` / `manage_events()` / `manage_memory()` / `list_quarantine()` (or `open_web_ui(doc_id, page_num)`).
- **Cross-Platform Venvs:** `.venv-mac/` (macOS), `.venv-win/` (Windows), `.venv-linux/` (Linux). Never commit `data/`, `config.toml`, `.mcp.json`, or keys.
- **Non-Destructive Updates & Upgrades:** Updates preserve user/AI-owned files, metadata, locks, verified tags/relations, and `vlm_agent`/`user_edit` pages (bump `PARSE_PIPELINE_VERSION`/`CHUNK_PIPELINE_VERSION`/`TAG_RULES_VERSION` on extractor edits). Never trigger mass upgrades silently — report `upgrade_pending` and offer `missing_only` (default), `all`, or later via `get_upgrade_plan()` / `run_archive_upgrade()`.
- **Verification:** Run `pytest -v tests/test_harness.py` in the active OS `.venv-*` after any code changes.
