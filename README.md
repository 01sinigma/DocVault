# DocVault — Локальный архив документов и памяти для AI-агентов

**DocVault** — локальный инструмент для разбора, индексации и связывания документов (PDF, сканы, `.docx`, `.xlsx`, `.xls`, `.rtf`, `.eml`, `.zip`, `.txt`, `.md`, `.csv`) на CPU с единой базой SQLite (`FTS5 + trigram + sqlite-vec + bge-reranker`), графом Obsidian и подключением любого внешнего AI-агента по **MCP**.

Локальной LLM и встроенного чата/поиска в браузере нет: весь интеллектуальный анализ, поиск и ответы выполняет подключённый агент по MCP.

## Установка и запуск

```bash
chmod +x install.sh start.sh
./install.sh --verify
./start.sh
```

Web UI открывается на `http://127.0.0.1:8765`.

## 5 экранов Web UI

1. **Документы** — загрузка (drag-and-drop), скан `INBOX_DROP_HERE/`, карантин, фильтр по теме/имени/приватности и инспектор (оригинал, Markdown, страницы с PNG-сканами, таблицы/CSV, связанные факты памяти и события).
2. **Граф связей** — интерактивный граф (`Cytoscape.js`) с фильтрацией по темам и переходом в карточку документа.
3. **Память и события** — просмотр, редактирование и удаление фактов памяти, сохранённых агентом, а также календарь визитов и дедлайнов (`.ics`).
4. **Личное (`local_only`)** — изолированный раздел для приватных документов, заметок и событий.
5. **MCP и система** — статус БД, диагностика `--doctor`, экспорт графа Obsidian (`data/obsidian_vault/`), реестр CSV/XLSX и конфиги MCP.

## Приватность MCP (Cloud-Safe vs Offline)

- Проектные конфиги (`.mcp.json`, `.cursor/mcp.json`, `.vscode/mcp.json`) работают в режиме `cloud-safe`: файлы с `privacy_level = "local_only"` (и всё из `INBOX_DROP_HERE/_PRIVATE/`) полностью скрыты от облачных агентов.
- Для доверенных 100% локальных оффлайн-агентов есть `generated_mcp_configs/offline_local_mcp.json` с флагом `--allow-local-only`.
- При включении `encrypt_vault = true` в `config.toml` база, Markdown и бэкапы защищаются AES-256-GCM (`HARNESS_MASTER_KEY`).

## Команды

- Диагностика: `.venv-mac/bin/python setup.py --doctor` (или `.venv/bin/python`)
- Перегенерация MCP-конфигов: `.venv-mac/bin/python setup.py --mcp-configs`
- Ручной бэкап: `.venv-mac/bin/python -m src.ingest --backup`
- Тесты: `.venv-mac/bin/pytest -v tests/test_harness.py`
