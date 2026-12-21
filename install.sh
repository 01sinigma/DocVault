#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

echo "=== DocVault: Setup ==="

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

# Parse installer flags while forwarding setup.py options cleanly
INSTALL_SPEC="."
NO_SHORTCUT=0
NO_GPU=0
OFFLINE_MODE=0
SETUP_ARGS=()
for arg in "$@"; do
  case "$arg" in
    --dev)
      INSTALL_SPEC=".[dev]"
      ;;
    --no-shortcut)
      NO_SHORTCUT=1
      SETUP_ARGS+=("$arg")
      ;;
    --no-gpu)
      NO_GPU=1
      SETUP_ARGS+=("$arg")
      ;;
    --offline)
      OFFLINE_MODE=1
      SETUP_ARGS+=("$arg")
      ;;
    *)
      SETUP_ARGS+=("$arg")
      ;;
  esac
done

# Verify Python >= 3.11 and SQLite extension loading support
check_py() {
  local py_cmd="$1"
  "$py_cmd" -c "import sqlite3, sys; c = sqlite3.connect(':memory:'); ok = sys.version_info >= (3, 11) and hasattr(c, 'enable_load_extension'); c.close(); raise SystemExit(0 if ok else 1)" 2>/dev/null
}

if [ "$OFFLINE_MODE" -eq 1 ]; then
  if [ ! -x "$VENV_DIR/bin/python" ]; then
    echo "Offline mode requires an existing virtual environment at $VENV_DIR." >&2
    exit 1
  fi
  if ! check_py "$VENV_DIR/bin/python"; then
    echo "Python 3.11+ with sqlite3.Connection.enable_load_extension support is required in $VENV_DIR." >&2
    exit 1
  fi
  if ! "$VENV_DIR/bin/python" -c "import src" >/dev/null 2>&1; then
    echo "Offline mode: package 'src' cannot be imported in $VENV_DIR. Run ./install.sh online first." >&2
    exit 1
  fi
  echo "[offline] Using existing environment at $VENV_DIR; skipping package installs."
elif command -v uv >/dev/null 2>&1; then
  if [ ! -x "$VENV_DIR/bin/python" ]; then
    uv venv "$VENV_DIR" --python 3.11 || uv venv "$VENV_DIR" --python 3.12 || uv venv "$VENV_DIR" --python ">=3.11" || uv venv "$VENV_DIR"
  fi
  if ! check_py "$VENV_DIR/bin/python"; then
    echo "Python 3.11+ with sqlite3.Connection.enable_load_extension support is required in $VENV_DIR."
    exit 1
  fi
  uv pip install -p "$VENV_DIR/bin/python" -e "$INSTALL_SPEC"
else
  PY_SYS=""
  for cand_py in python3.13 python3.12 python3.11 python3; do
    if command -v "$cand_py" >/dev/null 2>&1 && check_py "$cand_py"; then
      PY_SYS="$cand_py"
      break
    fi
  done
  if [ -z "$PY_SYS" ]; then
    echo "Python 3.11+ with sqlite3.Connection.enable_load_extension support is required (or install uv)."
    exit 1
  fi
  if [ ! -x "$VENV_DIR/bin/python" ]; then
    "$PY_SYS" -m venv "$VENV_DIR"
  fi
  if ! check_py "$VENV_DIR/bin/python"; then
    echo "Python 3.11+ with sqlite3.Connection.enable_load_extension support is required in $VENV_DIR."
    exit 1
  fi
  "$VENV_DIR/bin/python" -m pip install --upgrade pip
  "$VENV_DIR/bin/python" -m pip install -e "$INSTALL_SPEC"
fi

if [ "$OFFLINE_MODE" -eq 0 ] && [ ! -f "$ROOT_DIR/frontend/dist/index.html" ] && [ -f "$ROOT_DIR/frontend/package.json" ] && command -v npm >/dev/null 2>&1; then
  echo "[UI] Building React frontend..."
  (cd "$ROOT_DIR/frontend" && npm install && npm run build)
fi

export PYTHONUTF8=1
if [ "$OS_NAME" != "Darwin" ] && [ "$NO_GPU" -eq 0 ] && [ "$OFFLINE_MODE" -eq 0 ]; then
  if ! "$VENV_DIR/bin/python" "$ROOT_DIR/setup.py" --install-gpu; then
    echo "[WARN] GPU runtime setup skipped; using CPU." >&2
  fi
fi
"$VENV_DIR/bin/python" "$ROOT_DIR/setup.py" --non-interactive ${SETUP_ARGS[@]+"${SETUP_ARGS[@]}"}

if [ "$NO_SHORTCUT" -eq 0 ] && [ -z "${CI:-}" ]; then
  if ! "$VENV_DIR/bin/python" "$ROOT_DIR/setup.py" --create-shortcut; then
    echo "[WARN] Could not create Desktop shortcut automatically." >&2
  fi
fi
