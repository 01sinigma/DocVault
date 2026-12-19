# GitHub Copilot Instructions — DocVault

Always follow the canonical rules in [AGENTS.md](../AGENTS.md):
- **Architecture:** Open user documents live in `data/archive/` and `data/originals/`. Analytical core (`data/db/harness.db.enc`, `data/parsed/*.enc`, `data/obsidian_vault/vault_bundle.enc`, `data/backups/*.enc`) is AES-256-GCM encrypted.
- **MCP Integration:** Use the `portable-doc-harness` MCP server (`.vscode/mcp.json` / `.mcp.json`, 29 tools) starting with `get_harness_status()` on the first document chat query (which also auto-opens the Web UI with cooldown; `open_web_ui()` opens on demand). Always ground answers in `ev` citations.
- **Cross-Platform Commands:** Use `./install.sh` + `./start.sh` (`.venv-mac` / `.venv-linux`) on macOS/Linux and `install.bat` + `start.bat` (`.venv-win`) on Windows.
- **Testing:** Run `pytest -v tests/test_harness.py` and `cd frontend && npm run build` after changes without fabricating check results.
