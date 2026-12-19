# Security Policy — DocVault

## Two-Zone Security Architecture

DocVault separates storage into two distinct security zones:

1. **Open User Files (NOT encrypted):**
   - `data/archive/` — documents sorted into nested folders with canonical filenames;
   - `data/originals/` — byte-for-byte copies of originally ingested files.
   These folders remain standard OS files so you can open them natively on double-click in Finder, Explorer, Preview, Word, Excel, or LibreOffice.

2. **Encrypted Analytical Core (`encrypt_vault = true` by default, AES-256-GCM):**
   - The SQLite index (`data/db/harness.db.enc`), parsed Markdown pages, extracted tables, structured entities, rendered PNG page previews (`data/parsed/*.enc`), encrypted Obsidian graph bundle (`data/obsidian_vault/vault_bundle.enc`), and backups (`data/backups/*.db.enc`) are encrypted with **AES-256-GCM** using **PBKDF2-HMAC-SHA256** key derivation.
   - Internal service directories include `.metadata_never_index` markers so Spotlight, Windows Search, and disk indexers avoid indexing extracted text or database artifacts.

## Key Management & Local Server Hardening

- **Key resolution order:** `HARNESS_MASTER_KEY` environment variable -> OS credential store (`keyring`) -> interactive Web UI / IPC unlock (`423 Locked`). The master key is **never** written into `.mcp.json` or external AI client configuration files.
- **Loopback-only + CSRF protection:** The FastAPI Web UI binds strictly to `127.0.0.1:8765`, validates `Host`, `Origin`, and `Referer` headers on state-changing requests (`POST`, `PATCH`, `DELETE`), and constrains `/open-native` and `/reveal` strictly via `is_relative_to(root_dir)`.
- **Ingest, watched-folder & archive safety:** `ingest_file_now()` and watched-folder rules block `~/.ssh`, `~/.aws`, `~/.gnupg`, `/etc`, `.env`, `mcp_config.json`, symlinks, ancestor directories of `root_dir`, and direct access to `data/`. ZIP extraction enforces Zip-Slip path containment, symlink rejection, and Zip-Bomb limits (max files, decompressed size, compression ratio, and recursion depth).

## Important Operational Notices

- **External MCP AI Agents:** Any connected MCP client has access to all unlocked documents through DocVault's 29 MCP tools. When using a cloud-hosted model, data returned in MCP tool responses is transmitted to that model's provider.
- **Cloud Sync Folders (iCloud Drive / OneDrive / Dropbox / Google Drive):** Do not place the DocVault `data/` directory inside a cloud-synced folder. Concurrent runs across devices can corrupt file state, and open files in `data/archive/` and `data/originals/` will synchronize externally. Run `python setup.py --doctor` to detect synced workspace paths.

## Reporting a Vulnerability

If you discover a security vulnerability, **please do not open a public GitHub issue with exploit details**. Submit a private report through **Security -> Advisories** in `01sinigma/DocVault`.
