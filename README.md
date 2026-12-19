# DocVault — Локальный архив документов, граф знаний и память для AI-агентов

[![DocVault Cross-Platform CI](https://github.com/01sinigma/DocVault/actions/workflows/ci.yml/badge.svg)](https://github.com/01sinigma/DocVault/actions/workflows/ci.yml)
[![GitHub Release](https://img.shields.io/github/v/release/01sinigma/DocVault)](https://github.com/01sinigma/DocVault/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776ab.svg)](./pyproject.toml)

**DocVault** — локальный инструмент для разбора, индексации и связывания документов (`.pdf`, сканы/фото OCR, `.docx`, `.doc`, `.odt`, `.xlsx`, `.xls`, `.rtf`, `.eml`, `.msg`, `.ics`, `.zip`, `.txt`, `.md`, `.csv`) на CPU с единой базой SQLite (`FTS5 + trigram + sqlite-vec + bge-reranker`), графом Obsidian и подключением любого внешнего AI-агента по **MCP** (28 инструментов с компактным протоколом и Batch API).

Встроенной локальной LLM и чата в браузере нет: весь интеллектуальный анализ, классификацию по многоуровневым папкам, аудит связей и ответы со ссылками на страницы (`Evidence-First`) выполняет подключённый внешний AI-агент по MCP.

---

## Интерфейс DocVault (Light & Dark)

| Документы и инспектор «Что извлечено» | Загрузка папок и фильтр форматов |
| :---: | :---: |
| ![Инспектор документа и Что извлечено](docs/screenshots/documents-extracted-light.png) | ![Предпросмотр загрузки и фильтр форматов](docs/screenshots/upload-manifest-light.png) |

| Интерактивный граф связей и подграфы (Dark) |
| :---: |
| ![Граф связей и изоляция подграфов](docs/screenshots/graph-subgraphs-dark.png) |

---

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

---

## Две зоны хранения и защита от индексации

```text
DocVault/
├── data/archive/         # Открыто для ОС: рассортированные файлы и подпапки (до 4 уровней)
├── data/originals/       # Открыто для ОС: неизменённые оригиналы (двойной клик / «Открыть на ПК»)
├── data/db/harness.db.enc# Зашифровано AES-256-GCM: FTS5 + trigram + sqlite-vec + граф + память + задачи
├── data/parsed/*.enc     # Зашифровано AES-256-GCM: Markdown, таблицы, превью страниц
└── data/obsidian_vault/  # Зашифрованный снимок графа (vault_bundle.enc); открытый .md-экспорт по запросу
```

- **Открытые файлы пользователя:** `data/archive/` и `data/originals/` не шифруются и открываются в родных программах (Preview, Word, Excel, Finder, Explorer).
- **Зашифрованное аналитическое ядро (`encrypt_vault = true` по умолчанию, AES-256-GCM):** база, распарсенные тексты, граф и бэкапы защищены от системных индексаторов (`.metadata_never_index`); ключ хранится в `HARNESS_MASTER_KEY`, системном `keyring` или вводится через Web UI (никогда не записывается в `.mcp.json`).
- **Облачная оговорка:** подключённый по MCP внешний AI-агент получает доступ ко всему разблокированному архиву; при выборе облачной модели ответы MCP передаются её провайдеру. Подробнее в [SECURITY.md](./SECURITY.md).

---

## Подключение внешнего AI-агента по MCP

Установщик автоматически генерирует готовые конфиги (без секретов) в `generated_mcp_configs/`, `.mcp.json`, `.cursor/mcp.json` и `.vscode/mcp.json`, а во вкладке **«MCP и система»** есть регистрация в 1 клик для Antigravity, Cursor, Windsurf, Codex CLI, Claude Desktop и Claude Code.

Пример записи для `.mcp.json` (macOS/Linux):
```json
{
  "mcpServers": {
    "portable-doc-harness": {
      "command": "/path/to/DocVault/.venv-mac/bin/python",
      "args": ["-m", "src.mcp_server"]
    }
  }
}
```

Регламент работы агента (пакетный разбор очереди, `detail="compact"`, вложенные папки, аудит графа и `Evidence-First`) описан в [AGENTS.md](./AGENTS.md).

---

## 5 экранов Web UI

1. **Документы** — дерево вложенных папок, прямая DropZone-панель для массового перетаскивания файлов и целых папок (плюс `Ctrl+V`) с жёсткой фильтрацией поддерживаемых форматов, перечнем предпросмотра (`UploadStageModal`) и проверкой дубликатов, инспектором **«Что извлечено»** (структура, сущности, теги, таблицы с CSV), двойным кликом и кнопками нативного открытия на ПК («Открыть на ПК», «Оригинал на ПК», «Показать в папке», «В браузере», «Скачать оригинал» и «Скачать .md»).
2. **Граф связей** — многослойный интерактивный граф (`Cytoscape.js`) со слоями документов, сущностей и тем, панелью **«Подграфы»** (связные компоненты и кластеры по папкам с изоляцией), двойным кликом открытия файла на ПК, переключателем черновиков (`proposed`), 1-hop фокусом, проверкой рёбер (`Подтвердить / Отклонить`) и быстрым переходом к карточке «Что извлечено».
3. **Задачи и блокноты** — чек-листы и Markdown-блокноты, синхронизированные с MCP и Obsidian.
4. **Память и события** — факты памяти AI-агентов и календарь дедлайнов/визитов (`.ics`).
5. **MCP и система** — предупреждение о передаче данных облачным MCP, статус и блокировка/разблокировка шифрованного ядра, восстановление из бэкапов, сверка целостности `--reconcile`, безопасное автообновление из GitHub / Releases (`Проверить GitHub` / `Обновить сейчас`), явный экспорт открытого Obsidian Vault, реестр CSV/XLSX и конфиги для AI-клиентов.

---

## Полезные команды

- Диагностика: `.venv-mac/bin/python setup.py --doctor` (Windows: `.venv-win\Scripts\python.exe setup.py --doctor`)
- Сверка файлов и БД: `.venv-mac/bin/python setup.py --reconcile`
- Перегенерация MCP-конфигов: `.venv-mac/bin/python setup.py --mcp-configs`
- Ручной бэкап: `.venv-mac/bin/python -m src.ingest --backup`
- Тесты: `.venv-mac/bin/pytest -v tests/test_harness.py`

## Документация, open-source проекты и лицензии

- Лицензия проекта: **MIT** ([LICENSE](./LICENSE))
- Список сторонних компонентов и копирайтов: [THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md)
- Политика безопасности: [SECURITY.md](./SECURITY.md)
- История изменений: [CHANGELOG.md](./CHANGELOG.md)

Используемые технологии:
- **Парсинг и OCR:** [LiteParse](https://pypi.org/project/liteparse/) (`OCRia-nano`), `pypdfium2`, `python-docx`, `openpyxl`, `xlrd`, `striprtf`
- **Поиск и база данных:** SQLite FTS5 + `trigram`, [sqlite-vec](https://github.com/asg017/sqlite-vec), [FastEmbed](https://github.com/qdrant/fastembed) (`intfloat/multilingual-e5-small`, `BAAI/bge-reranker-v2-m3`)
- **MCP и Web UI:** [FastMCP](https://github.com/jlowin/fastmcp), [FastAPI](https://fastapi.tiangolo.com/), React, [Cytoscape.js](https://js.cytoscape.org/), Tailwind CSS, Lucide Icons
- **Криптография:** `cryptography` (AES-256-GCM + PBKDF2-HMAC-SHA256) и системный `keyring`
