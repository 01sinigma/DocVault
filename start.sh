#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

OS_NAME="$(uname -s)"
if [ "$OS_NAME" = "Darwin" ]; then
  CANDIDATES=("$ROOT_DIR/.venv-mac/bin/python" "$ROOT_DIR/.venv/bin/python")
else
  CANDIDATES=("$ROOT_DIR/.venv-linux/bin/python" "$ROOT_DIR/.venv/bin/python")
fi

PY_BIN=""
for cand in "${CANDIDATES[@]}"; do
  if [ -x "$cand" ]; then
    PY_BIN="$cand"
    break
  fi
done

if [ -z "$PY_BIN" ]; then
  echo "Virtual environment not found (.venv-mac / .venv-linux / .venv). Run ./install.sh first."
  exit 1
fi

export PYTHONUTF8=1
export PYTHONPATH="$ROOT_DIR"
export LITEPARSE_MODEL_DIR="$ROOT_DIR/models/ocria-nano"

echo "DocVault Web UI: http://127.0.0.1:8765"
export DOCVAULT_SUPERVISED=1
while true; do
  set +e
  "$PY_BIN" -m src.launcher "$@"
  RC=$?
  set -e
  if [ "$RC" -eq 42 ]; then
    echo "[DocVault] Restarting server..."
    sleep 0.5
    continue
  fi
  exit "$RC"
done
