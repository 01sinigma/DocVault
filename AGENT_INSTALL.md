# AGENT_INSTALL.md — Установка и настройка DocVault (`portable-doc-harness`) агентом в 1 шаг

Если пользователь дал вам ссылку на этот репозиторий (или открытую папку проекта), выполните эти шаги автоматически и без лишних вопросов.

## Шаг 1. Клонирование (если проекта ещё нет локально)
```bash
git clone <URL_РЕПОЗИТОРИЯ> portable-doc-harness
cd portable-doc-harness
```

## Шаг 2. Установка под текущую ОС
Определите ОС и выберите режим:

### macOS / Linux
```bash
chmod +x install.sh start.sh
if ls wheelhouse/*.whl >/dev/null 2>&1; then
  ./install.sh --offline --non-interactive --verify
else
  ./install.sh --non-interactive --verify
fi
```

### Windows (PowerShell / CMD)
```bat
if exist wheelhouse\*.whl (
  install.bat --offline --non-interactive --verify
) else (
  install.bat --non-interactive --verify
)
```

> Скрипты сами используют автономный `uv` и `Python 3.11` из `vendor/` (если они есть), создают изолированное окружение (`.venv-mac` / `.venv-linux` / `.venv-win`), ставят пакеты, инициализируют `data/db/harness.db` и **встраивают проектный MCP прямо в папку проекта** (`.mcp.json`, `.cursor/mcp.json`, `.vscode/mcp.json`) — без изменения глобальных конфигов в `~/`.

## Шаг 3. Диагностика (`--doctor`) и донастройка (`--sync`)
Запустите Python из созданного окружения (`.venv-mac/bin/python`, `.venv-linux/bin/python` или `.venv-win\Scripts\python.exe`):
```bash
<VENV_PY> setup.py --doctor
```
Если в отчёте `"ok": false` или чего-то не хватает под текущую ОС (веса `OCRia-nano`, нативный ONNX Runtime, эмбеддер `intfloat/multilingual-e5-small`), выполните:
```bash
<VENV_PY> setup.py --sync
```
При желании (опционально) можно дополнительно прописать сервер и глобально:
```bash
<VENV_PY> setup.py --register-mcp antigravity   # или cursor / claude-desktop
```

## Шаг 4. Прогон автотестов (опционально, для проверки 100% готовности)
```bash
# На чистом GitHub-клоне сначала доустановите dev-зависимости (pytest, xlwt):
<VENV_PY> -m pip install -e ".[dev]"
<VENV_PY> -m pytest -v tests/test_harness.py
```

## Шаг 5. Обновление зависимостей (позже, при выходе новых версий LiteParse / FastMCP / sqlite-vec)
```bash
<VENV_PY> setup.py --upgrade
```

## Шаг 5. Прочитайте регламент работы с документами
Обязательно прочитайте [AGENT_RULES.md](AGENT_RULES.md) перед началом анализа документов.

## Шаг 6. Отчёт пользователю
Сообщите пользователю:
1. Статус `--doctor` (`ok`, ОС, найденные/подключённые MCP-клиенты).
2. Как запустить Web UI и фоновый вотчер: `./start.sh` (или `start.bat` на Windows) → `http://127.0.0.1:8765`.
3. Куда класть документы: папка `INBOX_DROP_HERE/` (или подпапки тем), `data/inbox/`, либо Drag-and-Drop в Web UI.
4. Напомните перезапустить клиент (если MCP был только что добавлен), чтобы 29 инструментов `portable-doc-harness` стали активны.
