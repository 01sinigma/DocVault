# CLAUDE.md — Unified DocVault Instructions for Claude Code

Read and follow [AGENTS.md](./AGENTS.md) as the canonical operational, security, and cross-platform protocol for **DocVault**.

## Essential Rules
- **MCP Server (`portable-doc-harness`, 29 tools):** On the user's first document message in a new chat, call `get_harness_status()` (auto-opens the Web UI when `auto_open_ui = true`, with cooldown), `scan_inboxes_now()`, and `get_daily_brief(detail="compact")`. Use `open_web_ui(doc_id=..., page_num=...)` to jump directly to a cited page.
- **Two Storage Zones:** Open user files stay unencrypted in `data/archive/` and `data/originals/`; analytical core (`data/db/harness.db.enc`, `data/parsed/*.enc`, `data/obsidian_vault/vault_bundle.enc`, `data/backups/*.enc`) is AES-256-GCM encrypted.
- **Batch & Token Efficiency:** Use `get_review_queue()`, `batch_get_passports()`, and `batch_update_document_analysis()` with `detail="compact"`. Inspect `needs_vlm_ocr` scans/charts via `get_page_image()` and write back via `update_page_markdown()`.
- **Evidence-First:** Cite `ev` (`d` = `doc_id`, `p` = page, `q` = quote, `u` = `/?doc=...&page=N`) for every stated fact, date, amount, or identifier.
- **Tests:** After code edits run `.venv-mac/bin/pytest -v tests/test_harness.py` (macOS), `.venv-win\Scripts\python.exe -m pytest -v tests/test_harness.py` (Windows), or `.venv-linux/bin/pytest -v tests/test_harness.py` (Linux).
