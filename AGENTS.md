# AGENTS.md — Единый протокол DocVault для AI-агентов

Этот файл задаёт архитектуру, правила безопасности и регламент работы с **DocVault** для любого AI-агента (Antigravity, Claude Code, Cursor, Codex и др.).

## 1. Архитектура, две зоны хранения и роль агента

- **Открытые файлы пользователя (НЕ шифруются):** рассортированные документы с вложенными папками в `data/archive/` и неизменённые оригиналы в `data/originals/`. Пользователь открывает их напрямую или двойным кликом в Web UI.
- **Зашифрованное аналитическое ядро (`encrypt_vault = true` по умолчанию, AES-256-GCM):** SQLite-индекс `data/db/harness.db.enc` (FTS5 + trigram + sqlite-vec + bge-reranker, граф `relations`, память, блокноты, задачи, события), распарсенные файлы `data/parsed/` (`*.md.enc`, `*.json.enc`, `*.png.enc`), зашифрованный снимок Obsidian `data/obsidian_vault/vault_bundle.enc` и бэкапы `data/backups/`. Мастер-ключ хранится в системном `keyring` / `HARNESS_MASTER_KEY` и никогда не записывается в `.mcp.json`.
- **Локальный харнес** выполняет CPU-парсинг (`LiteParse OCRia-nano`, `.docx`, `.doc`, `.odt`, `.xlsx`, `.xls`, `.rtf`, `.eml`, `.zip`), извлечение таблиц и Regex/GLiNER-сущностей. Встроенной LLM нет: глубокий анализ, классификацию вложенных папок, ответы и аудит графа выполняет **внешний агент по MCP** (`src/mcp_server.py`, 28 инструментов).

## 2. Обязательный протокол работы по MCP (28 инструментов)

1. **Начало сессии:** вызови `get_harness_status()`, `scan_inboxes_now()` и `get_daily_brief(detail="compact")`.
2. **Очередь проверки (экономия токенов + Batch API):**
   - Получи список непроверенных и помеченных на перепроверку документов через `get_review_queue(limit=20, detail="compact")` (или `list_documents(needs_review_only=True)`).
   - Для пачки документов вызови `batch_get_passports(doc_ids=[...], detail="compact")`; при необходимости дочитай текст через `get_document_markdown(doc_id, start_page=1, end_page=5, max_chars=8000)` и таблицы через `get_document_tables(doc_id)`.
   - Сохраняй итог пакетно через `batch_update_document_analysis(updates=[...])` (или точечно через `update_document_analysis(...)`). Можно сразу задавать многоуровневую папку/подпапку (например, `Письма/Jobcenter/` или `Медицина/Анализы/`) — агент автоматически создаст недостающие подпапки и бережно не перезапишет поля из `locked_fields`.
3. **Управление папками, перепроверкой и графом:**
   - Вложенные папки → `manage_folders(action="list|create|rename|delete", ...)`.
   - Пометка на перепроверку → `request_recheck(doc_id=..., reason=...)`.
   - Аудит связей → `review_graph_relations(reviews=[{relation_id, action: "verify|reject|reset"} | {action: "add", ...}])`. По умолчанию в графе показываются связи `verified` и `auto`; черновики `proposed` (в т.ч. `semantic_similar`) включаются флагом `include_proposed=True`.
4. **Сложные сканы:** если страница помечена `needs_vlm_ocr`, вызови `get_page_image(doc_id, page_num)`, посмотри PNG визуально и запиши расшифровку через `update_page_markdown(doc_id, page_num, markdown_text)`.
5. **Точный поиск и гибрид (`detail="compact"` по умолчанию):**
   - Телефоны, ИНН, IBAN, номера договоров, морфология → `find_exact(query)`.
   - Даты, визиты, дедлайны (`YYYY-MM-DD`) → `find_by_date(...)`.
   - Смысловой + лексический поиск с реранкером → `search_documents(query, topic=..., include_subfolders=True, limit=10)`.
   - Контекст графа с лимитами узлов/рёбер → `get_graph_context(doc_id, depth=2, max_nodes=25, max_edges=40)`.
   - Версии документов → `mark_document_superseded(old_doc_id, new_doc_id)`.
6. **Evidence-First:** каждый факт, дата, сумма или реквизит в ответе пользователю обязан опираться на объект цитирования `ev` (`d` = `doc_id`, `p` = страница, `q` = цитата, `u` = `/?doc=...&page=N`) или `evidence`.
7. **Живая память, блокноты, задачи и события:** важные решения, контакты и дедлайны сохраняй через `memory_save()`, `add_event()`, `manage_notebooks()` и `manage_todos()`, проверяя `memory_search()`.
8. **Obsidian:** при необходимости обнови зашифрованный снимок графа через `export_obsidian_vault()`, а открытый экспорт `.md` делай только при `export_plain=True` по просьбе пользователя.

## 3. Безопасность и инженерная дисциплина

- **Приватность облачных моделей:** подключённый по MCP агент видит весь разблокированный архив; при работе с облачной моделью переданные из MCP ответы уходят провайдеру этой модели.
- **Чувствительные пути:** `ingest_file_now()` блокирует `~/.ssh`, `~/.aws`, `.env`, `/etc`, `mcp_config.json`, симлинки и внутренний каталог `data/`.
- **Тесты:** после правок кода запускай `.venv-mac/bin/pytest -v tests/test_harness.py` (на Windows `.venv-win\Scripts\python.exe -m pytest`, на Linux `.venv-linux/bin/pytest`). Не выдумывай результаты проверок.
