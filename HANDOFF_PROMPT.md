# Промпт для запуска, тестирования и доработки проекта после открытия папки

Скопируйте текст ниже и отправьте агенту, как только откроете `/Users/sinigma/portable-doc-harness` как рабочий Workspace:

```text
Ты работаешь в папке /Users/sinigma/portable-doc-harness — это переносной локальный Document & Shared Memory Harness (для флешки, без Docker).

Сначала обязательно прочитай AGENTS.md, AGENT_RULES.md, README.md, config.toml и pyproject.toml, чтобы полностью войти в контекст архитектуры, правил переносимости, профилей моделей и политики безопасности.

Твоя задача на эту сессию — поэтапно развернуть, проверить реальными тестами и довести систему до 100% рабочего состояния:

1. Проверка окружения и установка:
   - Проверь Python/uv в системе, сделай install.sh и start.sh исполняемыми и запусти неинтерактивную установку:
     chmod +x install.sh start.sh && ./install.sh --non-interactive
   - Убедись, что создалось ОС-окружение (.venv-mac), установились все зависимости, скачались веса OCRia-nano (в models/ocria-nano/) и ONNX-эмбеддер intfloat/multilingual-e5-small (в models/embedder/), инициализировалась data/db/harness.db (с FTS5, trigram и sqlite-vec), а в generated_mcp_configs/ создались готовые конфиги.
   - Проверь фактический Python API установленной версии пакета liteparse (методы models.pull, конструктор LiteParse, формат результата parse()) и сравни с src/parser.py и setup.py. Если есть расхождения в сигнатурах или полях — сразу исправь.

2. Написание и прогон комплексной проверки (pytest):
   - Добавь pytest (если нужно) и создай tests/test_harness.py, который проверяет на синтетических файлах во временной директории (не засоряя основную data/archive/):
     a) Разбор и индексацию: PDF (в т.ч. проверку лимита страниц и флага needs_vlm_ocr + рендер PNG-скриншота), .docx (заголовки + таблицы), .xlsx (несколько листов в таблицы), .eml (тело + вложение), .zip (обычная распаковка + защита от zip-slip), битый файл → data/quarantine/, повторный файл → _duplicates/.
     b) Точный поиск find_exact(): российские телефоны (+7 и 8), ИНН, номера договоров, падежи/подстроки русского языка через pages_fts_trigram.
     c) Гибридный поиск search_hybrid() с sqlite-vec и фильтрацией устаревших версий (is_active = 1).
     d) Автоматические связи get_related_documents() между документами с общим телефоном/ИНН и вложениями.
     e) Профили качества и роутинг: raw:no_llm по умолчанию (external_agent), тег draft:local_llm с предупреждением для local_gguf, повышение статуса до high:external_agent через update_document_analysis() с перемещением файла в папку темы.
     f) Версионность (mark_document_superseded), приватность (local_only блокируется в MCP при enforce_local_only_in_mcp=true, но виден и переключается в Web UI), общую память (memory_save / memory_search), историю (get_history), сброс WAL и ротацию бэкапов (checkpoint_and_backup).
     g) Работоспособность FastMCP-инструментов в src/mcp_server.py и эндпоинтов FastAPI в src/web_ui.py (через TestClient).
   - Запусти тесты, разбери и почини все ошибки, пока прогон не будет полностью зелёным без пропусков и ослабленных проверок.

3. Подготовка к подключению и использованию:
   - Проверь, что python setup.py --mcp-configs генерирует валидный MCP-конфиг с точным путём к .venv-mac/bin/python.
   - В ответе приведи:
     1) Фактический результат установки и точный вывод прогона тестов.
     2) Какие файлы/баги пришлось доправить (если были).
     3) Готовый JSON-блок MCP из generated_mcp_configs/antigravity_mcp.json, который я сразу скопирую агенту, и краткую инструкцию, как докачать резервную локальную Qwen2.5-3B (GGUF) и запустить Web UI + вотчер.
```
