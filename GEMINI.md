# GEMINI.md — Unified DocVault Instructions for Gemini CLI & Antigravity

Read and follow [AGENTS.md](./AGENTS.md) as the canonical operational, security, and cross-platform protocol for **DocVault**.

## Quick Workspace & MCP Map
- **Canonical Protocol & Paths:** [AGENTS.md](./AGENTS.md) and skill [.agents/skills/docvault-mcp/SKILL.md](./.agents/skills/docvault-mcp/SKILL.md).
- **MCP Server (`portable-doc-harness`, 29 tools):** Auto-configured in `.mcp.json` / `.cursor/mcp.json` / `.vscode/mcp.json` and globally registerable via `python setup.py --register-mcp <client>`. Create OS Desktop shortcut via `python setup.py --create-shortcut`.
- **Workflow & Auto-Open UI:** On the user's first document query in a new chat, call `get_harness_status()` (auto-opens `http://127.0.0.1:8765/` with cooldown when `auto_open_ui=true`) -> `scan_inboxes_now()` -> `get_review_queue()` -> `batch_get_passports()` -> `get_document_markdown()` / `get_page_image()` -> `batch_update_document_analysis()` -> `review_graph_relations()` (or `open_web_ui(doc_id, page_num)`).
- **Cross-Platform Venvs:** `.venv-mac/` (macOS), `.venv-win/` (Windows), `.venv-linux/` (Linux). Never commit `data/`, `config.toml`, `.mcp.json`, or keys.
- **Verification:** Run `pytest -v tests/test_harness.py` in the active OS `.venv-*` after any code changes.
