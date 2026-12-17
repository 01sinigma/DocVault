# DocVault — Быстрый старт и подключение на любом компьютере

Папка **DocVault** (`portable-doc-harness`) полностью автономна: её можно скопировать на флешку (`exFAT` / `VeraCrypt`) или на другой ПК (macOS, Linux, Windows).

> **Установка с GitHub одной фразой агенту:** дайте AI-агенту ссылку на репозиторий и попросите выполнить инструкцию из [AGENT_INSTALL.md](AGENT_INSTALL.md) — агент сам склонирует проект, поставит зависимости под вашу ОС, прогонит `--doctor` / `--sync` и подключит MCP.

## Шаг 1. Подготовка окружения на новом ПК
Откройте терминал в корне этой папки:

- **macOS / Linux:**
  - Двойным кликом `Install_Mac.command` (на Mac) или в терминале:
  - С интернетом: `./install.sh --non-interactive`
  - Без интернета (даже без установленного Python — из `vendor/` и `wheelhouse/`): `./install.sh --offline --non-interactive`
- **Windows:**
  - С интернетом: `install.bat --non-interactive`
  - Без интернета (автономный `uv` + Python 3.11 + `wheelhouse/`): `install.bat --offline --non-interactive`

Для самопроверки после установки выполните:
- macOS: `.venv-mac/bin/python setup.py --mcp-configs --verify`
- Linux: `.venv-linux/bin/python setup.py --mcp-configs --verify`
- Windows: `.venv-win\Scripts\python.exe setup.py --mcp-configs --verify`

## Шаг 2. Подключение к AI-агенту (проектный MCP + Онлайн vs Оффлайн)

> **Важно о приватности:** к системе по MCP может подключиться любой агент или харнес. Если вы используете **онлайн/облачную модель** (Claude, Gemini, GPT и др.), открытые документы (`standard`) передаются её провайдеру. Личные файлы кладите в **`INBOX_DROP_HERE/_PRIVATE/`** (или ставьте `local_only` в Web UI) — проектные конфиги их полностью скрывают. Для **100% локальных оффлайн-моделей/харнесов** (Ollama, LM Studio, llama.cpp и др.) в `generated_mcp_configs/` есть отдельный профиль `offline_local_mcp.json` (`--allow-local-only`).

При установке или запуске `setup.py --mcp-configs` **проектный MCP автоматически создаётся внутри этой папки** (`.mcp.json`, `.cursor/mcp.json`, `.vscode/mcp.json`) — глобальные настройки в `~/` не затрагиваются (убрать старый глобальный дубль можно командой `setup.py --unregister-mcp antigravity`). Достаточно открыть эту папку в Antigravity, Claude Code, Cursor, VS Code / Codex.

### Способ А — «Отправить агенту одно сообщение» (если открыли новый чат)
Откройте файл [generated_mcp_configs/PASTE_TO_AGENT_PROMPT.txt](generated_mcp_configs/PASTE_TO_AGENT_PROMPT.txt), скопируйте весь текст и отправьте вашему AI-агенту (Antigravity, Claude Code, Cursor и т.д.). Агент сам проверит установку, добавит MCP-сервер в ваш конфиг и прочитает регламент.

### Способ Б — Авторегистрация (опционально) или вставка вручную
- **Авторегистрация одной командой:**
  - Antigravity: `.venv-mac/bin/python setup.py --register-mcp antigravity` (на Windows/Linux используйте свой Python из `.venv-win` / `.venv-linux`)
  - Cursor: `... setup.py --register-mcp cursor`
  - Claude Desktop: `... setup.py --register-mcp claude-desktop`
  - Claude Code: команда из `generated_mcp_configs/claude_code_command.txt`
- **Вручную:** откройте `generated_mcp_configs/CONNECT_HERE.md` или вкладку **«Подключить агента (MCP)»** в Web UI — там указаны точные пути к конфигам вашей ОС, готовый JSON и оффлайн-профиль `offline_local_mcp.json`.

## Шаг 3. Работа с документами, автосортировкой, тегами и доказательствами
1. Запустите **Web UI + фоновый вотчер**: `./start.sh` (или `start.bat` на Windows) и откройте `http://127.0.0.1:8765`.
2. Складывайте файлы (`.pdf`, сканы, `.docx`, `.xlsx`, `.xls`, `.rtf`, `.eml`, `.zip`, `.txt`, `.md`, `.csv`) в:
   - **`INBOX_DROP_HERE/`** в корне (для автосортировки по ключевым словам) или сразу в её подпапку темы (`INBOX_DROP_HERE/Финансы/`, `Договоры/`, `Госорганы_и_Справки/` и др.);
   - **`INBOX_DROP_HERE/_PRIVATE/`** (или используйте галочку «Приватный `local_only`» при загрузке в Web UI) — чтобы файл с первой секунды был скрыт от облачного MCP;
   - **`data/inbox/`** или загружайте прямо в Web UI (Drag-and-Drop).
3. В каждом ответе MCP-агент прикладывает проверяемые **ссылки на доказательства (`evidence`)**: путь к файлу, короткую цитату и прямую ссылку вида `http://127.0.0.1:8765/?doc=<doc_id>&page=N`, открывающую нужную страницу и скан (PNG) в Web UI.
4. В карточке документа в Web UI доступен **просмотр всего разобранного Markdown** (форматированный / исходный `.md`, копирование, скачивание, постраничный просмотр, кнопка «Показать скан страницы (PNG)», таблицы в Markdown/CSV и VLM-страницы).
5. Встроенные теги охватывают РФ и международные/немецкие реквизиты (`Телефон`, `ИНН/КПП/ОГРН`, `IBAN`, `BG-Nr/Aktenzeichen`, `Steuer-ID/VAT`, `БИК`, `Артикул`, `НДС`), а новые типы тегов для документов и таблиц можно добавлять на вкладке **«Теги и правила»** или через MCP.
6. Кнопка **«Граф Obsidian»** в шапке Web UI (или MCP `export_obsidian_vault()`) выгружает чистый граф связей в `data/obsidian_vault/` (по умолчанию без `local_only` документов).
