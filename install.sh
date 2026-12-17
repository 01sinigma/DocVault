#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

mkdir -p "$ROOT_DIR/data/logs"
INSTALL_LOG="$ROOT_DIR/data/logs/install.log"
log_step() {
  local msg="$1"
  local ts
  ts="$(date -u '+%Y-%m-%d %H:%M:%S UTC')"
  echo "$msg"
  echo "$ts | INFO | install.sh | $msg" >> "$INSTALL_LOG"
}

log_step "=== Portable Document Harness: Установка (Mac / Linux) ==="

OS_NAME="$(uname -s)"
ARCH_NAME="$(uname -m)"
if [ "$OS_NAME" = "Darwin" ]; then
  VENV_DIR=".venv-mac"
  if [ "$ARCH_NAME" = "arm64" ] || [ "$ARCH_NAME" = "aarch64" ]; then
    PLAT="mac-arm64"
  else
    PLAT="mac-x64"
  fi
else
  VENV_DIR=".venv-linux"
  if [ "$ARCH_NAME" = "aarch64" ] || [ "$ARCH_NAME" = "arm64" ]; then
    PLAT="linux-arm64"
  else
    PLAT="linux-x64"
  fi
fi

OFFLINE_MODE=0
PASS_ARGS=()
for arg in "$@"; do
  if [ "$arg" = "--offline" ]; then
    OFFLINE_MODE=1
    PASS_ARGS+=("--offline")
  else
    PASS_ARGS+=("$arg")
  fi
done

# 1. Locate or bootstrap portable uv (even on a clean OS without Python/uv)
log_step "[Шаг 1/5] Подготовка пакетного менеджера uv ($PLAT)..."
UV_BIN=""
if [ -x "$ROOT_DIR/vendor/uv/$PLAT/uv" ]; then
  UV_BIN="$ROOT_DIR/vendor/uv/$PLAT/uv"
elif command -v uv >/dev/null 2>&1; then
  UV_BIN="$(command -v uv)"
elif [ "$OFFLINE_MODE" -eq 0 ] && command -v curl >/dev/null 2>&1; then
  echo "[env] uv не найден — загружаю портативный uv для $PLAT ..."
  mkdir -p "$ROOT_DIR/vendor/uv/$PLAT"
  env UV_UNMANAGED_INSTALL="$ROOT_DIR/vendor/uv/$PLAT" bash -c 'curl -LsSf https://astral.sh/uv/install.sh | sh' || true
  if [ -x "$ROOT_DIR/vendor/uv/$PLAT/uv" ]; then
    UV_BIN="$ROOT_DIR/vendor/uv/$PLAT/uv"
  fi
fi

# 2. Locate or extract bundled standalone Python 3.11 (if present in vendor/python/)
log_step "[Шаг 2/5] Подготовка Python 3.11 (автономный архив или системный)..."
PY_TARGET="3.11"
PY_ARCHIVE="$ROOT_DIR/vendor/python/cpython-3.11-$PLAT.tar.gz"
if [ -f "$PY_ARCHIVE" ]; then
  PY_LOCAL_DIR="$ROOT_DIR/.python-$PLAT"
  if [ ! -x "$PY_LOCAL_DIR/python/bin/python3.11" ]; then
    echo "[env] Распаковка автономного Python 3.11 ($PLAT) ..."
    mkdir -p "$PY_LOCAL_DIR"
    if ! tar -xzf "$PY_ARCHIVE" -C "$PY_LOCAL_DIR" 2>/dev/null; then
      # Fallback when drive filesystem (e.g. exFAT) rejects symlinks inside archive
      PY_LOCAL_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/portable-doc-harness/python-$PLAT"
      mkdir -p "$PY_LOCAL_DIR"
      tar -xzf "$PY_ARCHIVE" -C "$PY_LOCAL_DIR"
    fi
  fi
  if [ -x "$PY_LOCAL_DIR/python/bin/python3.11" ]; then
    PY_TARGET="$PY_LOCAL_DIR/python/bin/python3.11"
  fi
fi

# 3. Create OS-specific virtual environment and install dependencies (offline-first when wheelhouse exists)
log_step "[Шаг 3/5] Создание окружения $VENV_DIR и установка зависимостей (offline=$OFFLINE_MODE)..."
if [ -n "$UV_BIN" ]; then
  echo "[env] Использую $UV_BIN для создания $VENV_DIR (Python: $PY_TARGET) ..."
  "$UV_BIN" venv --clear --seed --link-mode copy "$VENV_DIR" --python "$PY_TARGET" || "$UV_BIN" venv --clear --seed --link-mode copy "$VENV_DIR"
  # shellcheck disable=SC1091
  source "$VENV_DIR/bin/activate"
  if ls "$ROOT_DIR"/wheelhouse/*.whl >/dev/null 2>&1; then
    echo "[env] Установка пакетов из локального wheelhouse/ ..."
    if "$UV_BIN" pip install --link-mode copy --offline --find-links="$ROOT_DIR/wheelhouse" hatchling editables && \
       "$UV_BIN" pip install --link-mode copy --offline --find-links="$ROOT_DIR/wheelhouse" --no-build-isolation -e .; then
      log_step "[env] Оффлайн-установка из wheelhouse/ завершена."
    elif [ "$OFFLINE_MODE" -eq 0 ]; then
      echo "[env] В wheelhouse/ не хватило пакета под $PLAT — докачиваю недостающее из сети..."
      "$UV_BIN" pip install --link-mode copy -e .
    else
      exit 1
    fi
  else
    "$UV_BIN" pip install --link-mode copy -e .
  fi
else
  PYTHON_BIN="${PYTHON_BIN:-python3}"
  echo "[env] Использую $PYTHON_BIN -m venv $VENV_DIR ..."
  "$PYTHON_BIN" -m venv "$VENV_DIR"
  # shellcheck disable=SC1091
  source "$VENV_DIR/bin/activate"
  if [ "$OFFLINE_MODE" -eq 1 ] && ls "$ROOT_DIR"/wheelhouse/*.whl >/dev/null 2>&1; then
    echo "[env] Оффлайн-установка пакетов из wheelhouse/ ..."
    python -m pip install --no-index --find-links="$ROOT_DIR/wheelhouse" hatchling editables
    python -m pip install --no-index --find-links="$ROOT_DIR/wheelhouse" --no-build-isolation -e .
  else
    python -m pip install --upgrade pip
    python -m pip install -e .
  fi
fi

log_step "[Шаг 4/5] Настройка моделей, базы данных, папок INBOX_DROP_HERE/ и MCP-конфигов..."
export LITEPARSE_MODEL_DIR="$ROOT_DIR/models/ocria-nano"
if [ ${#PASS_ARGS[@]} -gt 0 ]; then
  python "$ROOT_DIR/setup.py" "${PASS_ARGS[@]}"
else
  python "$ROOT_DIR/setup.py"
fi
log_step "[Шаг 5/5] Установка полностью завершена! Лог сохранён: data/logs/install.log"
