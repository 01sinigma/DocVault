# CLAUDE.md — Единые правила проекта для Claude Code и совместимых агентов

Перед началом работы обязательно прочитайте [AGENTS.md](AGENTS.md) и [AGENT_RULES.md](AGENT_RULES.md).

## Ключевые правила (обязательны для всех агентов)
1. **Проектный MCP:** сервер `portable-doc-harness` уже настроен на уровне проекта (`.mcp.json`).
2. **Сессия и проверка дрейфа:** при старте вызывайте `get_harness_status()`, `scan_inboxes_now()`, `list_needs_review()`.
3. **Анализ файлов выполняет агент:** для новых/непроверенных документов читайте текст (`get_document_markdown`, `read_document_pages`, `get_document_tables`) и при `needs_vlm_ocr` смотрите PNG (`get_page_image_path`), затем вызывайте `update_document_analysis(doc_id, topic="Тема/Подтема", summary=..., outline=..., doc_date=..., canonical_name=..., tags=[...], related_doc_ids=[...])`. Новые темы/подпапки создаются автоматически.
4. **Живая память и граф Obsidian ВО ВРЕМЯ диалога:** как только пользователь сообщает важный факт, решение, дедлайн, контакт или уточнение — **немедленно в том же ходе** сохраняйте это через `memory_save(topic=..., fact=..., doc_id=...)`. Это сразу обновляет `data/obsidian_vault/` (`Documents/`, `Topics/`, `Entities/`, `Memory/`).
5. **Полнота и доказательства (Evidence-First):** комбинируйте 5 узких инструментов `find_exact` + `find_by_date` + `search_documents` + `get_graph_context` + `get_page_image` (и `list_tags`). Каждый факт в ответе ОБЯЗАТЕЛЬНО подтверждайте ссылкой из поля `evidence` (`archive_uri`/`original_uri`, `web_ui_url` `/?doc=...&page=N`, `doc_id`, страница, цитата); если данных нет — честно пишите «Подтверждение в архиве не найдено».
6. **Приватность (Онлайн vs Оффлайн) и безопасность пакетов:** если агент работает в облаке, данные `standard` уходят провайдеру LLM; документы `local_only` (и `INBOX_DROP_HERE/_PRIVATE/`) запрещено читать/обходить с диска напрямую (для 100% оффлайн-моделей есть `generated_mcp_configs/offline_local_mcp.json`). Перед `define_tag(..., rescan_existing=True)` проверяйте правило через `preview_tag_rule`, а `list_needs_review()` разбирайте пачками по 10–20 файлов.
