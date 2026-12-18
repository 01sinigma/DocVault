#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

echo "=== DocVault: Установка ==="

OS_NAME="$(uname -s)"
if [ "$OS_NAME" = "Darwin" ]; then
  VENV_DIR="$ROOT_DIR/.venv-mac"
else
  VENV_DIR="$ROOT_DIR/.venv-linux"
fi

# Fallback to legacy .venv if platform venv does not exist yet
if [ ! -x "$VENV_DIR/bin/python" ] && [ -x "$ROOT_DIR/.venv/bin/python" ]; then
  VENV_DIR="$ROOT_DIR/.venv"
fi

# Verify Python >= 3.10 when creating venv without uv
check_py() {
  local py_cmd="$1"
  "$py_cmd" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>/dev/null
}

if command -v uv >/dev/null 2>&1; then
  if [ ! -x "$VENV_DIR/bin/python" ]; then
    uv venv "$VENV_DIR" --python 3.11 || uv venv "$VENV_DIR" --python 3.10 || uv venv "$VENV_DIR"
  fi
  uv pip install -p "$VENV_DIR/bin/python" -e ".[dev]"
else
  PY_SYS="python3"
  if ! command -v "$PY_SYS" >/dev/null 2>&1 || ! check_py "$PY_SYS"; then
    echo "Требуется Python 3.10+ (или установите uv)."
    exit 1
  fi
  if [ ! -x "$VENV_DIR/bin/python" ]; then
    "$PY_SYS" -m venv "$VENV_DIR"
  fi
  "$VENV_DIR/bin/python" -m pip install --upgrade pip
  "$VENV_DIR/bin/python" -m pip install -e ".[dev]"
fi

if [ ! -f "$ROOT_DIR/frontend/dist/index.html" ] && [ -f "$ROOT_DIR/frontend/package.json" ] && command -v npm >/dev/null 2>&1; then
  echo "[UI] Сборка React-фронтенда..."
  (cd "$ROOT_DIR/frontend" && npm install && npm run build)
fi

export PYTHONUTF8=1
"$VENV_DIR/bin/python" "$ROOT_DIR/setup.py" --non-interactive "$@"
