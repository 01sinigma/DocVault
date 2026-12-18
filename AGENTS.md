# AGENTS.md — Единый протокол DocVault для AI-агентов

Этот файл задаёт архитектуру, правила безопасности и регламент работы с **DocVault** для любого AI-агента (Antigravity, Claude Code, Cursor, Codex и др.).

## 1. Архитектура и роль агента

- Локальный харнес отвечает за CPU-парсинг (`LiteParse OCRia-nano`, `.docx`, `.doc`, `.odt`, `.xlsx`, `.xls`, `.rtf`, `.eml`, `.zip`), извлечение таблиц и Regex-реквизитов, гибридные индексы (`SQLite FTS5 + trigram + sqlite-vec + bge-reranker`), граф связей, версионность, память, блокноты, задачи и события в `data/db/harness.db`.
- Встроенной локальной LLM нет: глубокий анализ, классификацию, ответы и поиск выполняет **подключённый внешний агент через MCP** (`src/mcp_server.py`).

## 2. Обязательный протокол работы по MCP (22 инструмента)

1. **Начало сессии:** вызови `get_harness_status()`, `scan_inboxes_now()` и `get_daily_brief()`.
2. **Непроверенные документы:** проверь `list_documents(needs_review_only=True)` → прочитай `get_document_passport(doc_id)`, `get_document_markdown(doc_id)` и `get_document_tables(doc_id)` → сохрани итог через `update_document_analysis()` (статус повышается с `raw:no_llm` до `high:external_agent`, файл переименовывается и переносится в папку темы).
3. **Сложные сканы:** если страница помечена `needs_vlm_ocr`, вызови `get_page_image(doc_id, page_num)`, посмотри PNG визуально и запиши расшифровку через `update_page_markdown(doc_id, page_num, markdown_text)`.
4. **Точный поиск и гибрид:**
   - Телефоны, ИНН, IBAN, номера договоров, морфология → `find_exact(query)`.
   - Даты, визиты, дедлайны (`YYYY-MM-DD`) → `find_by_date(...)`.
   - Смысловой + лексический поиск с реранкером → `search_documents(query, ...)`.
   - Связи по общим реквизитам, вложениям и `[[wikilinks]]` → `get_graph_context(doc_id)`.
   - Версии документов → `mark_document_superseded(old_doc_id, new_doc_id)`.
5. **Evidence-First:** каждый факт, дата, сумма или реквизит в ответе пользователю обязан опираться на объект `evidence` (`doc_id`, страница, цитата, `web_ui_url` вида `/?doc=...&page=N`).
6. **Живая память, блокноты, задачи и события:** важные решения, контакты, диагнозы и дедлайны сохраняй сразу по ходу диалога через `memory_save(topic, fact, doc_id)`, `add_event(...)`, `manage_notebooks(...)` и `manage_todos(...)`, а перед поиском проверяй `memory_search()`.
7. **Obsidian:** при необходимости обнови граф через `export_obsidian_vault()`.

## 3. Политика приватности и безопасности

- **Приватные файлы (`local_only` / `INBOX_DROP_HERE/_PRIVATE/`):** в стандартном `cloud-safe` режиме MCP полностью скрывает такие документы, их память и события. Никогда не обходи эту изоляцию прямым чтением файлов с диска.
- **Чувствительные пути:** `ingest_file_now()` блокирует `~/.ssh`, `~/.aws`, `.env`, `/etc`, `mcp_config.json`.
- **Инженерная дисциплина:** после правок кода запускай `.venv-mac/bin/pytest -v tests/test_harness.py` (или `.venv/bin/pytest`). Не выдумывай результаты проверок.
