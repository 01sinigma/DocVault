# Contributing to DocVault

Thank you for contributing to DocVault!

## Development Setup

### Backend (Python 3.11+)

```bash
# macOS / Linux
python3 -m venv .venv-dev
source .venv-dev/bin/activate
python -m pip install -e ".[dev]"

# Windows (PowerShell)
py -3 -m venv .venv-dev
.\.venv-dev\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

Run the test suite:

```bash
pytest -v tests/test_harness.py
```

### Frontend (React 19 + TypeScript + Vite)

```bash
cd frontend
npm ci
npm run build
```

Commit updated `frontend/dist/` assets only when intentionally changing UI behavior, or follow the PR review process so `frontend` CI checks stay green.

## Internationalization (10 Languages)

DocVault supports 10 UI/CLI languages: `en`, `ru`, `de`, `es`, `fr`, `zh`, `ja`, `pt`, `ko`, `it`.

- Backend translations live in `src/i18n.py` (`MESSAGES` and `BUILTIN_TOPICS_I18N`).
- Frontend translations live in `frontend/src/i18n/en.ts` (`TranslationDict`) and `frontend/src/i18n/locales/*.ts`.
- All 10 locales must stay in strict parity (`tsc -b` enforces key completeness on the frontend; `tests/test_harness.py` enforces parity on the backend).
- Keep internal root folder keys (`Договоры`, `Финансы`, `Без_темы`, etc.) backwards-compatible so existing encrypted archives never lose paths; expose localized names through `topic_display_name()` / `display_name` and `resolve_existing_topic()`.

## Repository Hygiene & Pull Requests

- Never commit personal documents, `data/`, `config.toml`, `.mcp.json`, `generated_mcp_configs/`, `models/`, or `.venv*`.
- Run `pytest -v tests/test_harness.py` and `cd frontend && npm run build` before opening a pull request.
- Keep pull requests focused, explain why a change is needed, and update documentation or tests where relevant.
