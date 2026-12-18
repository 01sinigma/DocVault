# DocVault — MCP Agent Protocol

Всегда следуйте единому протоколу работы с архивом, описанному в [AGENTS.md](../../AGENTS.md):
1. Начинайте сессию с `get_harness_status()`, `scan_inboxes_now()` и `get_daily_brief(detail="compact")`.
2. Для разбора новых или помеченных на перепроверку файлов используйте `get_review_queue()`, `batch_get_passports()` и `batch_update_document_analysis()`.
3. Все факты подтверждайте ссылками цитирования (`ev` / `evidence`: полный `doc_id`, страница, цитата, `/?doc=...&page=N`).
4. Сохраняйте важные решения, факты, задачи и события через `memory_save()`, `add_event()`, `manage_todos()` и `manage_notebooks()`.
5. Соблюдайте защиту путей: никогда не пытайтесь обходить блокировки системных секретов или `data/` внутри `ingest_file_now()`, а `export_obsidian_vault(export_plain=True)` вызывайте только по явному запросу пользователя.
