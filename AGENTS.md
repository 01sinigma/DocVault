# AGENTS.md — Portable Document & Shared Memory Harness

Этот файл автоматически задаёт контекст, архитектуру, правила и инструкции для любого AI-агента (Antigravity, Claude Code, Cursor и др.), открывающего репозиторий `portable-doc-harness`.

---

## 1. Назначение проекта

**Portable Document & Shared Memory Harness** — переносимый в одной папке (готов к работе с флешки `exFAT` / `VeraCrypt`, без Docker и внешних БД) локальный харнес для разбора, индексации, связывания, верификации и долгосрочной памяти по документам (до `100` страниц).

### Ключевые задачи системы
1. **Качественный разбор документов на CPU:**
   - PDF, сканы, изображения → `LiteParse` (`ocr_backend="ocria-nano"`), кэш в `models/ocria-nano/` (через `LITEPARSE_MODEL_DIR`).
   - Офисные и почтовые форматы → нативные парсеры: `.docx` (заголовки + таблицы), `.xlsx` и `.xls` (каждый лист как таблица), `.rtf`, `.eml` (письма + авто-ингест вложений), `.zip` (безопасная распаковка), `.txt`, `.md`, `.csv`.
   - **Целые таблицы:** Markdown-таблицы не режутся пополам, извлекаются в `tables_data` в обоих форматах (`markdown` и `csv_text`).
   - **Сложные сканы / рукопись / формулы:** страницы PDF с малым объёмом текста или битыми символами помечаются `needs_vlm_ocr = 1`, их PNG-скриншоты сохраняются в `data/parsed/<doc_id>_pN.png` для визуального просмотра внешним VLM-агентом через `get_page_image_path()`.
2. **100% точный поиск номеров, телефонов, ИНН и русской морфологии:**
   - Детерминированный Regex-экстрактор (`src/parser.py`) нормализует телефоны (`+7`/`8`), `email`, `ИНН`, `КПП`, `ОГРН`, даты, номера договоров/счетов/УПД, денежные суммы.
   - Поиск `find_exact` работает по таблице `entities` + `SQLite FTS5` (`pages_fts`) + **русским триграммам** (`pages_fts_trigram`, `tokenize='trigram'`).
3. **Семантический поиск, авто-связи и версионность:**
   - Локальный ONNX-эмбеддер `intfloat/multilingual-e5-small` (384-dim, префиксы `"passage: "` и `"query: "`, кэш в `models/embedder/`) + `sqlite-vec` (с numpy-фолбэком) + RRF в `search_hybrid`.
   - Автоматические связи в `relations`: документы с общими телефонами, ИНН, КПП, ОГРН, email, номерами договоров или вложениями (`attachment_of` / `has_attachment`) связываются автоматически.
   - Версионность: старые редакции помечаются через `mark_document_superseded()` (`is_active = 0`, `superseded_by`), и `search_hybrid` по умолчанию возвращает только актуальные версии.
4. **Общая память и история между агентами:**
   - Единая база `data/db/harness.db` содержит `memory_log` (с векторным поиском) и `history_log` (аудит-лог всех ингестов, переклассификаций, карантина и записей памяти).
5. **Упор на подключение внешних сильных агентов по MCP + опциональный локальный резерв:**
   - Внешние агенты подключаются через `src/mcp_server.py` (`FastMCP`, 20 инструментов) и следуют регламенту [AGENT_RULES.md](AGENT_RULES.md).
   - Готовые MCP-конфиги генерируются в `generated_mcp_configs/`.
   - **Профили LLM (`config.toml`):**
     - `external_agent` *(по умолчанию и рекомендуется)*: локальная LLM не запускается при ингесте; документы помечаются `raw:no_llm`, затем сильный внешний агент по MCP анализирует их и вызывает `update_document_analysis()` → статус повышается до `high:external_agent`, а файл переносится в папку темы `data/archive/<topic>/`.
     - `local_gguf` *(резерв «на всякий случай»)*: упрощённая оффлайн-модель `Qwen/Qwen2.5-3B-Instruct-GGUF` (`qwen2.5-3b-instruct-q4_k_m.gguf`) через `llama-server`. **ОБЯЗАТЕЛЬНО** помечает результаты тегом `draft:local_llm` и предупреждением, что модель упрощённая и требует перепроверки внешним агентом.
     - `ollama` / `openai_api`: легко переключаемые профили в `config.toml` или `setup.py --models`.

---

## 2. Карта файлов проекта

| Путь | Назначение |
|---|---|
| [config.toml](config.toml) | Главная конфигурация: относительные пути, OCR, эмбеддинги, профили LLM, темы, `[security]`, порты. |
| [pyproject.toml](pyproject.toml) | Зависимости Python >= 3.10 (`liteparse`, `fastmcp`, `sqlite-vec`, `fastembed`, `fastapi`, `python-docx`, `openpyxl`, `pypdfium2` и др.). |
| [setup.py](setup.py) | Интерактивный мастер до скачивания моделей, загрузчик весов (`OCRia-nano`, `multilingual-e5-small`, опционально `Qwen2.5-3B` GGUF + портативный `llama-server`), менеджер моделей (`--models`), полная оффлайн-подготовка под все ОС (`--prepare-all-os`, `--download-all`, `--prepare-offline`), самопроверка (`--verify`), генератор MCP-конфигов (`--mcp-configs`, `--register-mcp`). |
| [install.sh](install.sh) / [install.bat](install.bat) | Создаёт ОС-зависимое окружение (`.venv-mac` / `.venv-linux` / `.venv-win`), поддерживает `--offline` из `wheelhouse/`, запускает `setup.py`. |
| [start.sh](start.sh) / [start.bat](start.bat) | Запускает (если активен `local_gguf`) `llama-server`, фоновый вотчер `data/inbox/` и Web UI (`127.0.0.1:8765`); при выходе сбрасывает WAL и делает бэкап. |
| [AGENT_RULES.md](AGENT_RULES.md) | Протокол работы для внешних AI-агентов, подключающихся к харнесу по MCP. |
| [README.md](README.md) | Документация для пользователя (установка, флешка `exFAT`/`VeraCrypt`, перенос, команды). |
| [src/config.py](src/config.py) | `HarnessConfig` — загрузка/сохранение `config.toml`, разрешение всех путей относительно `ROOT_DIR`. |
| [src/db.py](src/db.py) | `HarnessDB` — схема `harness.db`, миграции `_ensure_columns()`, FTS5 + триграммы, `sqlite-vec`, сущности, граф связей, версионность, приватность, память, история, `checkpoint_and_backup()`. |
| [src/parser.py](src/parser.py) | `DocumentParser` — `LiteParse (OCRia-nano)`, `.docx`, `.xlsx`, `.xls`, `.rtf`, `.eml`, Regex-сущности (в т.ч. `IBAN`, `BG-Nr/Aktenzeichen`, `Steuer-ID/VAT`), целые таблицы, эвристика `needs_vlm_ocr`, рендеринг PNG через `pypdfium2`. |
| [src/embedder.py](src/embedder.py) | `LocalEmbedder` — `fastembed` (`intfloat/multilingual-e5-small`, кэш в `models/embedder/`). |
| [src/llm_router.py](src/llm_router.py) | `LLMRouter` — маршрутизация на `external_agent`, `local_gguf`, `ollama`, `openai_api` и выставление тегов качества (`raw:no_llm`, `draft:local_llm`, `auto:*`). |
| [src/ingest.py](src/ingest.py) | `ingest_file()`, автосортировка по `[sorting.rules]` и подпапкам `INBOX_DROP_HERE/<тема>/`, распаковка `.zip` и вложений `.eml`, карантин (`data/quarantine/`), рекурсивный `watchdog`-наблюдатель за `data/inbox/` и `INBOX_DROP_HERE/`, CLI (`--once`, `--watch`, `--file`, `--backup`, `--quarantine`, `--export-obsidian`). |
| [src/obsidian_export.py](src/obsidian_export.py) | Экспорт чистого графа знаний Obsidian (`00_Index_Knowledge_Graph.md`, `Topics/`, `Documents/` с `[[wikilinks]]`) в `data/obsidian_vault/`. |
| [src/mcp_server.py](src/mcp_server.py) | `FastMCP` сервер (`37` инструментов: 5 узких инструментов поиска, доказательства `evidence`, события, заметки, Markdown + VLM-правка страниц, таблицы, динамические теги, превью правил, сканирование INBOX, экспорт Obsidian, память, история) с политикой `local_only` и оффлайн-режимом `--allow-local-only`. |
| [src/web_ui.py](src/web_ui.py) | Оффлайн FastAPI + встроенный HTML/JS UI (`http://127.0.0.1:8765`): Drag-and-Drop пачек с выбором темы или автосортировкой, кнопка сканирования `INBOX_DROP_HERE/`, просмотр и правка Markdown, таблицы/CSV, карантин с паролями PDF, экспорт реестра `.csv`/`.xlsx` и графа Obsidian, теги «по примеру», мастер подключения агента и безопасное извлечение флешки. |
| [CONNECT_AGENT.md](CONNECT_AGENT.md) | Универсальная памятка быстрого запуска и подключения агента на новом ПК / с флешки. |

---

## 3. Незыблемые архитектурные правила (обязательны при доработках)

1. **100% переносимость (никаких захардкоженных абсолютных путей и Docker):**
   - Все пути внутри кода и `config.toml` вычисляются строго от `ROOT_DIR` (`Path(__file__).resolve().parent.parent`).
   - Окружения Python разделены по ОС (`.venv-mac`, `.venv-linux`, `.venv-win`), чтобы флешку `exFAT` можно было подключать к Mac, Windows и Linux по очереди.
2. **Один файл данных и безопасное извлечение флешки:**
   - Все индексы, таблицы, сущности, граф связей, память и история хранятся в `data/db/harness.db`.
   - При остановке и перед извлечением флешки обязательно выполняется `PRAGMA wal_checkpoint(TRUNCATE);` + ротируемый бэкап в `data/backups/` (`backup_keep_count = 3`).
3. **Честная маркировка качества анализа:**
   - Без LLM → `raw:no_llm`.
   - Простая локальная модель (`local_gguf`) → `draft:local_llm` + обязательное предупреждение.
   - Внешний агент по MCP (`update_document_analysis`) → `high:external_agent`.
4. **Безопасность, доказательства и приватность (Онлайн vs Оффлайн MCP):**
   - К системе по MCP может подключиться любой агент/харнес; при работе через онлайн-провайдера открытые (`standard`) документы отправляются в облако провайдера модели.
   - Документы с `privacy_level = "local_only"` (и всё из `INBOX_DROP_HERE/_PRIVATE/`) полностью скрыты от всех MCP-инструментов поиска/тегов/памяти/событий/истории/Obsidian (`enforce_local_only_in_mcp = true`, `export_local_only_to_obsidian = false`), снимается только вручную в Web UI. Для 100% локальных оффлайн-харнесов предусмотрен отдельный конфиг `offline_local_mcp.json` (`--allow-local-only`).
   - **Evidence-First:** все факты, суммы, даты и реквизиты в ответах агента должны сопровождаться проверяемой ссылкой из `evidence` (`archive_uri`/`original_uri`, `web_ui_url` `/?doc=...&page=N`, `doc_id`, страница, цитата `quote`).
   - `ingest_file_now` блокирует системные секретные пути (`~/.ssh`, `~/.aws`, `.env`, `/etc`, `mcp_config.json`). Никаких API-ключей в `config.toml`.
   - При `encrypt_vault = true` база и индексы защищены AES-256-GCM с межпроцессной блокировкой (`VaultSession` + `vault_file_lock`). В распаковке `.zip` строго сохранять защиту от zip-slip; битые файлы → `data/quarantine/`.
5. **Инженерная и тестовая дисциплина:**
   - Никогда не выдумывать результаты проверок. После любых правок реально запускать установку/тесты через `.venv-mac/bin/python` (или активное ОС-окружение) и фиксировать точный вывод.
   - При первом реальном запуске обязательно проверить фактический API установленной версии `liteparse` (аргументы конструктора `LiteParse(...)`, структуру объекта результата `parse()`, способ загрузки модели `ocria-nano`) и при расхождении поправить адаптер в `src/parser.py` и `setup.py`.

---

## 4. Как запускать, тестировать и подключаться

- **Первичная установка и скачивание моделей:**
  - Интерактивно: `./install.sh` (или `install.bat` на Windows)
  - Без вопросов (для автонастройки): `./install.sh --non-interactive`
- **Запуск вотчера + Web UI:** `./start.sh` (`http://127.0.0.1:8765`)
- **Самопроверка установки и перегенерация MCP-конфигов после переноса на другой ПК:** `.venv-mac/bin/python setup.py --mcp-configs --verify`
- **Авторегистрация в MCP-конфиге клиента:** `.venv-mac/bin/python setup.py --register-mcp antigravity` (или `cursor` / `claude-desktop`)
- **Скачивание всего стека (включая резервную Qwen2.5-3B GGUF, `llama-server` и `wheelhouse/`):** `.venv-mac/bin/python setup.py --download-all`
- **Смена/добавление/докачка моделей:** `.venv-mac/bin/python setup.py --models`
- **Запуск тестов:** `.venv-mac/bin/pytest -v tests/test_harness.py`
- **Проверка карантина и ручной бэкап:** `.venv-mac/bin/python -m src.ingest --quarantine` и `--backup`
- **Очистка кэша PNG и удаление глобального дубля MCP:** `.venv-mac/bin/python setup.py --prune-screenshots` и `--unregister-mcp antigravity` (см. `setup.py --doctor`).
- **Подключение внешнего агента:** проектные конфиги `.mcp.json`, `.cursor/mcp.json`, `.vscode/mcp.json` уже в корне (облачно-безопасный режим); шаблоны и оффлайн-профиль `offline_local_mcp.json` — в `generated_mcp_configs/`; регламент — [AGENT_RULES.md](AGENT_RULES.md) (также [.agents/rules/mcp-agent-protocol.md](.agents/rules/mcp-agent-protocol.md)).
