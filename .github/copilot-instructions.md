# Copilot / Codex / GPT Instructions

Перед работой прочитайте `AGENTS.md` и `AGENT_RULES.md`.
- Проектный MCP настроен в `.vscode/mcp.json` и `.mcp.json`.
- При старте проверяйте `get_harness_status()`, `scan_inboxes_now()`, `list_needs_review()`.
- Анализ документов сохраняйте через `update_document_analysis(..., topic="Тема/Подтема", doc_date=..., canonical_name=..., tags=[...], related_doc_ids=[...])` (подпапки создаются автоматически).
- Важные факты и решения из диалога немедленно сохраняйте через `memory_save(...)` (сразу обновляется `data/obsidian_vault/`).
- Поиск по архиву делайте через 5 узких инструментов (`find_exact`, `find_by_date`, `search_documents`, `get_graph_context`, `get_page_image` + `list_tags`) и КАЖДЫЙ факт подтверждайте ссылкой из `evidence` (`archive_uri`/`original_uri`, `web_ui_url` `/?doc=...&page=N`, `doc_id`, страница, цитата; без домыслов).
- Приватность: при работе в облаке данные `standard` отправляются провайдеру модели; файлы `local_only` / `INBOX_DROP_HERE/_PRIVATE/` скрыты и запрещены к чтению с диска (для 100% оффлайн-моделей используйте `offline_local_mcp.json`). Перед `define_tag` проверяйте правило через `preview_tag_rule`; `list_needs_review()` разбирайте по 10–20 файлов.
