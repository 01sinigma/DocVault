# DocVault — MCP Agent Protocol

Always follow the unified archive protocol defined in [AGENTS.md](../../AGENTS.md):
1. Start every session with `get_harness_status()`, `scan_inboxes_now()`, and `get_daily_brief(detail="compact")`.
2. For unreviewed or flagged documents, use `get_review_queue()`, `batch_get_passports()`, and `batch_update_document_analysis()`.
3. Back every stated fact with evidence citations (`ev` / `evidence`: full `doc_id`, page number, quote, `/?doc=...&page=N`).
4. Persist key decisions, contacts, tasks, notebooks, and calendar events using `memory_save()`, `add_event()`, `manage_todos()`, and `manage_notebooks()`.
5. Respect path isolation: never bypass system credential or `data/` blocks in `ingest_file_now()`, and call `export_obsidian_vault(export_plain=True)` only when explicitly requested by the user.
