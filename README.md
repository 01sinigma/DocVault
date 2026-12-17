# DocVault — Portable Document & Shared Memory Harness

Переносной локальный харнес **DocVault** в одной папке (готов к переносу на флешке) для разбора документов до 100 страниц (PDF, сканы, `.docx`, `.xlsx`, `.xls`, `.rtf`, `.eml`, `.zip`, `.txt`, `.md`, `.csv`) с тяжёлыми таблицами, точным поиском номеров/телефонов/ИНН, автоматическими связями, версионностью, общей памятью и подключением внешних AI-агентов по **MCP**.

## Что внутри

- **OCR и форматы:** `LiteParse` + `OCRia-nano` (CPU, кэш в `models/ocria-nano/`), нативные парсеры для `.docx` (таблицы + заголовки), `.xlsx` (листы как таблицы), `.eml` (письма + вложения) и безопасная распаковка `.zip`.
- **Карантин и VLM-эскалация:** битые/запароленные файлы не ломают вотчер, а попадают в `data/quarantine/` с файлом `.error.txt`. Плохие/рукописные страницы PDF автоматически рендерятся в PNG (`data/parsed/*_pN.png`) и помечаются `needs_vlm_ocr`, чтобы внешний агент мог посмотреть их глазами.
- **Единая база (1 файл):** `data/db/harness.db` — SQLite **FTS5 (`unicode61` + `trigram` для русской морфологии)** + **sqlite-vec** (`intfloat/multilingual-e5-small`), чанки Parent-Child, события, сущности, авто-связи между документами, версионность (`superseded_by`), герметичная политика приватности (`local_only` + папка `INBOX_DROP_HERE/_PRIVATE/`), общая память и история.
- **Подключение любых агентов и харнесов (Онлайн vs Оффлайн):** `FastMCP` (`src/mcp_server.py`, `37` инструментов с проверяемыми ссылками-доказательствами `evidence`) + регламент [AGENT_RULES.md](AGENT_RULES.md). Проектные конфиги (`.mcp.json`, `.cursor/mcp.json`, `.vscode/mcp.json`) скрывают `local_only` для облачных моделей; для 100% локальных оффлайн-моделей/харнесов есть `generated_mcp_configs/offline_local_mcp.json` (`--allow-local-only`). Важно: если используете онлайн-LLM, содержимое открытых (`standard`) документов уходит провайдеру модели.
- **Гибкие профили LLM:**
  - `external_agent` *(по умолчанию и рекомендуется)* — без локальной LLM (`raw:no_llm`), глубокую аналитику выполняют внешние агенты по MCP (`high:external_agent`).
  - `local_gguf` *(резерв «на всякий случай»)* — упрощённая `Qwen2.5-3B-Instruct` (GGUF) через `llama-server` с явной пометкой `draft:local_llm` и предупреждением.
  - `ollama` и `openai_api` — сменные профили в `config.toml`.

## Установка и подготовка флешки

> **Установка агентом по ссылке с GitHub:** отправьте AI-агенту ссылку на репозиторий и скажите: *«Установи и настрой проект по `AGENT_INSTALL.md`»* — см. [AGENT_INSTALL.md](AGENT_INSTALL.md). Диагностика и автопочинка: `setup.py --doctor` и `setup.py --sync`.

### 1. Первый запуск (macOS / Linux)
```bash
cd portable-doc-harness
chmod +x install.sh start.sh
./install.sh
```

### Windows
Запустите `install.bat`.

Скрипты создают отдельные окружения под ОС (`.venv-mac`, `.venv-linux`, `.venv-win`), поэтому macOS и Windows не конфликтуют на одной флешке.

### 2. Оффлайн-установка на другом ПК без интернета
При настройке можно выбрать подготовку `wheelhouse/` (или скачать весь оффлайн-комплект одной командой: модели + резервная `Qwen2.5-3B` GGUF + `llama-server` + `wheelhouse/`):
```bash
.venv-mac/bin/python setup.py --prepare-offline
# полный оффлайн-комплект сразу под macOS + Windows + Linux (uv, Python 3.11, ORT, llama-server, колёса):
.venv-mac/bin/python setup.py --prepare-all-os
# полный комплект + модели + GGUF:
.venv-mac/bin/python setup.py --download-all
```
На новом ПК без интернета (и даже без установленного Python) запустите `Install_Mac.command` / `./install.sh --offline` или `install.bat --offline`.

### 3. Рекомендации по флешке
- Форматируйте флешку в **exFAT** (поддерживает файлы > 4 ГБ и работает на macOS/Windows/Linux).
- Для шифрования архива и БД используйте контейнер **VeraCrypt** на флешке (особенно при одновременной работе Web UI и MCP). Для программного AES-256-GCM шифрования базы предусмотрен `encrypt_vault = true` (с межпроцессным lock-файлом `VaultSession`).
- Перед извлечением флешки останавливайте `./start.sh` штатно (`Ctrl+C`) или нажмите **«Извлечь флешку (Стоп)»** / **«Бэкап БД»** в шапке Web UI — это сбрасывает SQLite WAL и сохраняет ротируемую копию в `data/backups/`.
- Для очистки кэша PNG не-VLM страниц используйте `.venv-mac/bin/python setup.py --prune-screenshots`; для диагностики — `--doctor`; для удаления глобального дубля MCP — `--unregister-mcp antigravity`.

## Запуск

```bash
./start.sh        # macOS / Linux (или start.bat на Windows)
```
Откроется веб-интерфейс `http://127.0.0.1:8765` (с просмотром полного Markdown, таблиц CSV, VLM-страниц, динамических и международных тегов, логами в `data/logs/`, выгрузкой чистого графа Obsidian и вкладкой **«Подключить агента (MCP)»**), а папки `INBOX_DROP_HERE/` (с автосортировкой и подпапками тем) и `data/inbox/` начнут автоматически подхватывать новые файлы.

Полезные команды обслуживания:
- `.venv-mac/bin/python -m src.ingest --once` — разобрать `INBOX_DROP_HERE/` и `data/inbox/` один раз и выйти.
- `.venv-mac/bin/python -m src.ingest --export-obsidian` — выгрузить чистый граф связей Obsidian в `data/obsidian_vault/`.
- `.venv-mac/bin/python -m src.ingest --backup` — сбросить WAL и сделать резервную копию `harness.db`.
- `.venv-mac/bin/python -m src.ingest --quarantine` — посмотреть файлы в карантине.
- `.venv-mac/bin/python setup.py --models` — сменить профиль LLM, добавить модель или скачать веса.
- `.venv-mac/bin/pytest -v tests/test_harness.py` — прогнать полный набор тестов системы.
