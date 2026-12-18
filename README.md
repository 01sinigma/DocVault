# DocVault — Локальный архив документов и памяти для AI-агентов

**DocVault** — локальный инструмент для разбора, индексации и связывания документов (PDF, сканы, `.docx`, `.doc`, `.odt`, `.xlsx`, `.xls`, `.rtf`, `.eml`, `.zip`, `.txt`, `.md`, `.csv`) на CPU с единой базой SQLite (`FTS5 + trigram + sqlite-vec + bge-reranker`), графом Obsidian и подключением любого внешнего AI-агента по **MCP** (28 инструментов с компактным протоколом и Batch API).

Локальной LLM и встроенного чата/поиска в браузере нет: весь интеллектуальный анализ, классификацию по вложенным папкам и ответы выполняет подключённый агент по MCP.

## Установка и запуск (macOS / Linux / Windows)

```bash
git clone https://github.com/01sinigma/DocVault.git
cd DocVault
```

**macOS / Linux:**
```bash
chmod +x install.sh start.sh
./install.sh --verify
./start.sh
```

**Windows 10/11 (`install.bat` / `start.bat` или PowerShell):**
```bat
install.bat --verify
start.bat
```

Единый лаунчер (`python -m src.launcher`) запускает **Web UI (`http://127.0.0.1:8765`)**, наблюдатель `INBOX_DROP_HERE/` и локальный защищённый IPC-канал разблокировки в одном процессе.

## Две зоны хранения и защита от индексации

- **Открытые файлы пользователя:** `data/archive/` (рассортированные документы с многоуровневыми подпапками) и `data/originals/` — не шифруются и открываются по двойному клику на ПК прямо в родной программе (Word, Preview, Excel, Finder, Explorer).
- **Зашифрованное аналитическое ядро (`encrypt_vault = true` по умолчанию, AES-256-GCM):** SQLite-индекс `data/db/harness.db.enc`, распарсенный текст/таблицы/превью страниц `data/parsed/` (`*.enc`), граф `data/obsidian_vault/vault_bundle.enc` и бэкапы `data/backups/`, защищённые от системных индексаторов (`.metadata_never_index`) и управляемые через `HARNESS_MASTER_KEY`, системный `keyring` или экран разблокировки Web UI.
- **Облачная оговорка:** подключённый по MCP внешний AI-агент получает доступ ко всему разблокированному архиву; при работе с облачной моделью ответы MCP передаются её провайдеру.

## 5 экранов Web UI

1. **Документы** — дерево вложенных папок, прямая DropZone-панель для массового перетаскивания файлов и целых папок (плюс `Ctrl+V`) с жёсткой фильтрацией поддерживаемых форматов, перечнем предпросмотра (`UploadStageModal`) и проверкой дубликатов, инспектором **«Что извлечено»** (структура, сущности, теги, таблицы с CSV), двойным кликом и кнопками нативного открытия на ПК («Открыть на ПК», «Оригинал на ПК», «Показать в папке», «В браузере», «Скачать оригинал» и «Скачать .md»).
2. **Граф связей** — многослойный интерактивный граф (`Cytoscape.js`) со слоями документов, сущностей и тем, панелью **«Подграфы»** (связные компоненты и кластеры по папкам с изоляцией), двойным кликом открытия файла на ПК, переключателем черновиков (`proposed`), 1-hop фокусом, проверкой рёбер (`Подтвердить / Отклонить`) и быстрым переходом к карточке «Что извлечено».
3. **Задачи и блокноты** — чек-листы и Markdown-блокноты, синхронизированные с MCP и Obsidian.
4. **Память и события** — факты памяти AI-агентов и календарь дедлайнов/визитов (`.ics`).
5. **MCP и система** — предупреждение о передаче данных облачным MCP, статус и блокировка/разблокировка шифрованного ядра, восстановление из бэкапов, сверка целостности `--reconcile`, безопасное автообновление из GitHub / Releases (`Проверить GitHub` / `Обновить сейчас`), явный экспорт открытого Obsidian Vault, реестр CSV/XLSX и конфиги для Antigravity, Cursor, Windsurf, Codex, Claude Desktop/Code и VS Code.

## Полезные команды

- Диагностика: `.venv-mac/bin/python setup.py --doctor` (или `.venv-win\Scripts\python.exe setup.py --doctor`)
- Сверка файлов и БД: `.venv-mac/bin/python setup.py --reconcile`
- Перегенерация MCP-конфигов: `.venv-mac/bin/python setup.py --mcp-configs`
- Ручной бэкап: `.venv-mac/bin/python -m src.ingest --backup`
- Тесты: `.venv-mac/bin/pytest -v tests/test_harness.py`

## Используемые open-source проекты, модели и лицензии

Проект распространяется по лицензии **MIT** ([LICENSE](./LICENSE)). Полный перечень сторонних компонентов и их лицензий — в [THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md).

- **Парсинг и OCR:** [LiteParse](https://pypi.org/project/liteparse/) (`OCRia-nano`), `pypdfium2`, `python-docx`, `openpyxl`, `xlrd`, `striprtf`
- **Поиск и база данных:** SQLite FTS5 + `trigram`, [sqlite-vec](https://github.com/asg017/sqlite-vec), [FastEmbed](https://github.com/qdrant/fastembed) (`intfloat/multilingual-e5-small`, `BAAI/bge-reranker-v2-m3`)
- **MCP и Web UI:** [FastMCP](https://github.com/jlowin/fastmcp), [FastAPI](https://fastapi.tiangolo.com/), React, [Cytoscape.js](https://js.cytoscape.org/), Tailwind CSS, Lucide Icons
- **Криптография:** `cryptography` (AES-256-GCM + PBKDF2-HMAC-SHA256) и системный `keyring`
