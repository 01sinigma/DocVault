#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

if [ -x "$ROOT_DIR/.venv/bin/python" ]; then
  PY_BIN="$ROOT_DIR/.venv/bin/python"
elif [ -x "$ROOT_DIR/.venv-mac/bin/python" ]; then
  PY_BIN="$ROOT_DIR/.venv-mac/bin/python"
else
  echo "Окружение .venv не найдено. Сначала выполните ./install.sh"
  exit 1
fi

export PYTHONUTF8=1
export PYTHONPATH="$ROOT_DIR"
export LITEPARSE_MODEL_DIR="$ROOT_DIR/models/ocria-nano"

WATCH_PID=""
cleanup() {
  echo ""
  echo "[stop] Остановка сервисов DocVault и бэкап БД..."
  [ -n "$WATCH_PID" ] && kill "$WATCH_PID" 2>/dev/null || true
  "$PY_BIN" -m src.ingest --backup >/dev/null 2>&1 || true
  echo "[stop] Готово."
}
trap cleanup EXIT INT TERM

"$PY_BIN" -m src.ingest --watch &
WATCH_PID=$!

echo "DocVault Web UI: http://127.0.0.1:8765"
"$PY_BIN" -m uvicorn src.web_ui:app --host 127.0.0.1 --port 8765 --log-level warning
